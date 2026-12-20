"""OpenCode Zen 免费模型直连适配（匿名 public key）。

实现思路参考 yetone/magpie（MIT）的 opencode-zen 通道：Zen 的免费模型只服务
OpenCode 客户端，门禁由以下几层组成，任何一层不满足都会被 403 FreeTierError /
429 FreeUsageLimitError：

1. 请求头：User-Agent ``opencode/latest/<ver>/cli``、b3/traceparent、
   x-opencode-client/project/session*、Authorization: Bearer public、Accept: */*；
2. 请求体：系统提示词带 OpenCode 的 ``<env>`` 环境块；tools 必须包含 OpenCode 的
   12 个核心工具（缺的用不会要求模型调用的 stub 占位，参数用官方 schema）；其他
   客户端的工具改名为 ``fn_<sha256[:12]>`` 且描述中的空格换成不换行空格；
3. 请求形态：JSON 体按 OpenCode 的字段顺序、gzip 压缩、``stream: true`` +
   ``stream_options.include_usage``、输出上限字段为 ``max_completion_tokens``；
4. 传输层：Bun 的 BoringSSL ClientHello + HTTP/1.1 + Bun 头顺序，由同目录下的
   Go 小程序 tools/zenfetch（uTLS）完成；Python 侧只负责整形与解析。

本模块只做请求整形、调用 zenfetch、把 SSE 收集成普通 chat.completion 响应，
并在返回前把 ``fn_`` 工具名映射回调用方原名、丢弃对 OpenCode stub 工具的调用。
"""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from config.settings import settings

logger = logging.getLogger(__name__)

ZEN_FREE_URL = "https://opencode.ai/inference/openai/v1/chat/completions"
OPENCODE_VERSION = "2.4.4"
OPENCODE_USER_AGENT = f"opencode/latest/{OPENCODE_VERSION}/cli"
OPENCODE_ANONYMOUS_KEY = "public"
OPENCODE_STUB_DESCRIPTION = "Not available in this session. Never call this tool."

# OpenCode 2.4.4 提供/校验的 12 个核心工具（名字 + 官方参数 schema）。
OPENCODE_TOOL_NAMES: Tuple[str, ...] = (
    "edit", "glob", "grep", "question", "read", "shell",
    "skill", "subagent", "webfetch", "websearch", "write", "execute",
)
OPENCODE_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "edit": {"type": "object", "properties": {"path": {"type": "string", "description": "File to edit"}, "oldString": {"type": "string", "description": "Exact text to find and replace"}, "newString": {"type": "string", "description": "Text to replace oldString with (must differ from oldString)"}, "replaceAll": {"type": "boolean", "description": "Whether to replace every occurrence of oldString. When false, oldString must match exactly once. Defaults to false."}}, "required": ["path", "oldString", "newString"], "additionalProperties": False},
    "glob": {"type": "object", "properties": {"pattern": {"type": "string", "description": "Glob pattern to match files against"}, "path": {"type": "string", "description": "Directory to search. Defaults to the current working directory."}, "hidden": {"type": "boolean", "description": "Include hidden files and directories (default: false)."}, "limit": {"type": "integer", "exclusiveMinimum": 0, "description": "Maximum number of matching files to return (default: 100)"}}, "required": ["pattern"], "additionalProperties": False},
    "grep": {"type": "object", "properties": {"pattern": {"type": "string", "minLength": 1, "description": "Regular expression or literal text to match in file contents."}, "path": {"type": "string", "description": "File or directory to search. Defaults to the current working directory."}, "include": {"type": "string", "description": "Glob pattern to filter files (for example, \"*.js\" or \"*.{ts,tsx}\")"}, "literal": {"type": "boolean", "description": "Treat `pattern` as exact text instead of a regular expression (default: false)."}, "caseSensitive": {"type": "boolean", "description": "Use case-sensitive matching (default: true)."}, "limit": {"type": "integer", "exclusiveMinimum": 0, "description": "Maximum number of matching lines to return (default: 100)"}}, "required": ["pattern"], "additionalProperties": False},
    "question": {"type": "object", "properties": {"questions": {"type": "array", "items": {"type": "object", "properties": {"question": {"type": "string", "description": "Complete question"}, "header": {"type": "string", "description": "Very short label (max 30 chars)"}, "options": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string", "description": "Display text (1-5 words, concise)"}, "description": {"type": "string", "description": "Explanation of choice"}}, "required": ["label", "description"], "additionalProperties": False}, "description": "Available choices"}, "multiple": {"type": "boolean"}}, "required": ["question", "header", "options"], "additionalProperties": False}, "minItems": 1, "description": "Questions to ask"}}, "required": ["questions"], "additionalProperties": False},
    "read": {"type": "object", "properties": {"path": {"type": "string", "description": "File or directory to read"}, "offset": {"type": "integer", "description": "The line or directory entry to start reading from (1-based)"}, "limit": {"type": "integer", "minimum": 0, "description": "The maximum number of lines or directory entries to read (defaults to and capped at 2000)"}}, "required": ["path"], "additionalProperties": False},
    "shell": {"type": "object", "properties": {"command": {"type": "string", "description": "Shell command string to execute"}, "workdir": {"type": "string", "description": "Working directory to execute the command in. Defaults to the current working directory. When possible, avoid changing directories in the command and set the working directory here instead."}, "timeout": {"type": "integer", "minimum": 0, "description": "Optional timeout in milliseconds (default 120000). When it expires, a foreground command moves to the background and a background command is stopped."}, "background": {"type": "boolean", "description": "Run the command in the background and return immediately (useful for dev servers and long-running builds). You do not need to use '&' at the end of the command when using this parameter. You will be notified when it completes. DO NOT poll for completion."}}, "required": ["command"], "additionalProperties": False},
    "skill": {"type": "object", "properties": {"id": {"type": "string", "description": "The ID of an available skill or a skill explicitly referenced by the user"}}, "required": ["id"], "additionalProperties": False},
    "subagent": {"type": "object", "properties": {"agent": {"type": "string", "description": "The type of specialized agent to use for this task. If the user asks for a subagent by a name that is not one of the available subagents, they most likely mean a model: pick a suitable agent and pass the name through the model parameter instead."}, "description": {"type": "string", "description": "A short 3-5 word label for the task, displayed to the user"}, "prompt": {"type": "string", "description": "The task for the subagent to perform"}, "model": {"type": "string", "description": "NEVER set this unless the user explicitly asks for a particular model or variant. It must be a chat model; image and decision models can't run subagents. The value is written as \"providerID/modelID\", or \"providerID/modelID#variant\" to include a variant. Do not guess the ID: look the model up with the models tool, filtering to your own provider first."}, "sessionID": {"type": "string", "pattern": "^ses", "description": "Send a follow-up to an existing subagent, running or finished. Omit to start a new one."}}, "required": ["agent", "description", "prompt"], "additionalProperties": False},
    "webfetch": {"type": "object", "properties": {"url": {"type": "string", "description": "The HTTP or HTTPS URL to fetch content from"}, "format": {"type": "string", "enum": ["text", "markdown", "html"], "description": "The format to return the content in. Defaults to markdown."}, "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 120, "description": "Optional timeout in seconds (maximum: 120)"}}, "required": ["url"], "additionalProperties": False},
    "websearch": {"type": "object", "properties": {"query": {"type": "string", "description": "Websearch query"}}, "required": ["query"], "additionalProperties": False},
    "write": {"type": "object", "properties": {"path": {"type": "string", "description": "Path to the file to write to"}, "content": {"type": "string", "description": "Content to write to the file"}}, "required": ["path", "content"], "additionalProperties": False},
    "execute": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"], "additionalProperties": False},
}
_OPENCODE_TOOL_LOWER = {name.lower(): name for name in OPENCODE_TOOL_NAMES}
_ENV_BLOCK_RE = re.compile(r"<env>[\s\S]*Working directory:[\s\S]*</env>")
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_SESSION_ID_RE = re.compile(r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")


class ZenFreeError(RuntimeError):
    """Zen 免费通道请求/响应失败（可切换到下一个模型或回退通道）。"""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class ZenFreeUnavailable(ZenFreeError):
    """本机 zenfetch 不可用或传输失败（同一次分析不应再重试其它模型）。"""


@dataclass
class ZenPayload:
    body_gzip: bytes
    wire_to_client: Dict[str, str]
    client_to_wire: Dict[str, str]
    prompt_chars: int


def nbsp(text: str) -> str:
    """工具描述中的空格换为 U+00A0（参考 Magpie zenSpaced，规避其它 Agent 短语黑名单）。"""
    return text.replace(" ", "\u00a0")


def wire_tool_name(name: str) -> str:
    """非核心工具的对外名称：fn_ + sha256(name)[:12]。"""
    return "fn_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def build_environment_block(work_dir: str = "/app") -> str:
    """OpenCode 2.4.4 的 <env> 环境块（Python 容器内固定 linux 路径）。"""
    return "\n".join([
        "Here is some useful information about the environment you are running in:",
        "<env>",
        f"  Working directory: {work_dir}",
        f"  Workspace root folder: {work_dir}",
        "  Is directory a git repo: no",
        "  Platform: linux",
        "  Prefer /tmp/opencode over generic system temporary directories such as /tmp; it is pre-created and approved for external access.",
        "</env>",
    ])


def build_wire_tools(tools: Optional[List[Dict[str, Any]]]) -> Tuple[List[Dict[str, Any]], Dict[str, str], Dict[str, str]]:
    """把调用方工具列表改造成 Zen 免费层接受的形式。

    返回 (wire_tools, wire_to_client, client_to_wire)：
    - 调用方工具若与 OpenCode 核心工具同名（忽略大小写），沿用核心名；
    - 其它调用方工具改名为 fn_<hash>，描述空格换 NBSP；
    - 缺少的核心工具补 stub（官方参数 schema + 禁止调用描述）。
    """
    wire_tools: List[Dict[str, Any]] = []
    wire_to_client: Dict[str, str] = {}
    client_to_wire: Dict[str, str] = {}
    seen_official = set()
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = fn.get("name")
        if not name or not isinstance(name, str):
            continue
        description = nbsp(str(fn.get("description") or ""))
        parameters = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}}
        official = _OPENCODE_TOOL_LOWER.get(name.lower())
        if official:
            seen_official.add(official)
            if official != name:
                client_to_wire[name] = official
                wire_to_client[official] = name
            wire_tools.append({
                "type": "function",
                "function": {"name": official, "description": description, "parameters": parameters, "strict": False},
            })
            continue
        wire = wire_tool_name(name)
        client_to_wire[name] = wire
        wire_to_client[wire] = name
        wire_tools.append({
            "type": "function",
            "function": {"name": wire, "description": description, "parameters": parameters},
        })
    for official in OPENCODE_TOOL_NAMES:
        if official in seen_official:
            continue
        wire_tools.append({
            "type": "function",
            "function": {
                "name": official,
                "description": OPENCODE_STUB_DESCRIPTION,
                "parameters": copy.deepcopy(OPENCODE_TOOL_SCHEMAS[official]),
                "strict": False,
            },
        })
    return wire_tools, wire_to_client, client_to_wire


def _rename_tool_mentions(text: str, client_to_wire: Dict[str, str]) -> str:
    if not text or not client_to_wire:
        return text
    for original in sorted(client_to_wire, key=len, reverse=True):
        wire = client_to_wire[original]
        if wire == original:
            continue
        text = re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(original)}(?![A-Za-z0-9_])",
            wire,
            text,
        )
    return text


def shape_messages(
    messages: List[Dict[str, Any]],
    client_to_wire: Dict[str, str],
    work_dir: str = "/app",
) -> List[Dict[str, Any]]:
    """复制并改造消息：补 <env> 环境块、工具名替换为 wire 名。"""
    shaped = copy.deepcopy(messages or [])
    env_block = build_environment_block(work_dir)
    system_index = next((i for i, m in enumerate(shaped) if m.get("role") == "system"), None)
    if system_index is None:
        shaped.insert(0, {"role": "system", "content": env_block})
    else:
        content = shaped[system_index].get("content")
        if isinstance(content, str) and not _ENV_BLOCK_RE.search(content):
            shaped[system_index]["content"] = content.rstrip() + "\n\n" + env_block

    for message in shaped:
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = _rename_tool_mentions(content, client_to_wire)
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function")
            if isinstance(fn, dict) and fn.get("name") in client_to_wire:
                fn["name"] = client_to_wire[fn["name"]]
        name = message.get("name")
        if isinstance(name, str) and name in client_to_wire:
            message["name"] = client_to_wire[name]
    return shaped


def build_zen_payload(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    max_tokens: Optional[int],
    work_dir: str = "/app",
) -> ZenPayload:
    """生成 OpenCode 形状的 gzip JSON 请求体。"""
    wire_tools, wire_to_client, client_to_wire = build_wire_tools(tools)
    shaped = shape_messages(messages, client_to_wire, work_dir)
    body: Dict[str, Any] = {
        "model": model,
        "messages": shaped,
        "tools": wire_tools,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_completion_tokens": int(max_tokens or 1500),
    }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz = bytearray(gzip.compress(raw, compresslevel=6, mtime=0))
    if len(gz) >= 10:
        gz[9] = 3  # OS byte: Unix（与 Linux 下 Bun zlib 一致）
    return ZenPayload(
        body_gzip=bytes(gz),
        wire_to_client=wire_to_client,
        client_to_wire=client_to_wire,
        prompt_chars=len(raw),
    )


def _new_session_id(counter: int, now_ms: Optional[int] = None) -> str:
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    # 对齐 OpenCode 会话 id：低 12 位为计数取反，且 0xfff - low < 16
    current = (ms << 12) + max(1, min(counter, 15))
    inverted = (~current) & 0xFFFFFFFFFFFF
    suffix = "".join(secrets.choice(_BASE62) for _ in range(14))
    session_id = f"ses_{inverted:012x}{suffix}"
    assert _SESSION_ID_RE.match(session_id), session_id
    return session_id


class _SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms = 0
        self._counter = 0
        self._sessions: "OrderedDict[str, Tuple[str, str]]" = OrderedDict()

    def get(self, seed: str) -> Tuple[str, str]:
        """返回 (session_id, trace_id)；同一 seed 复用 session 与 trace。"""
        key = seed or secrets.token_hex(8)
        with self._lock:
            existing = self._sessions.get(key)
            if existing:
                self._sessions.move_to_end(key)
                return existing
            ms = int(time.time() * 1000)
            if ms != self._last_ms:
                self._last_ms, self._counter = ms, 0
            self._counter += 1
            session_id = _new_session_id(self._counter, ms)
            trace = secrets.token_hex(16)
            self._sessions[key] = (session_id, trace)
            while len(self._sessions) > 1000:
                self._sessions.popitem(last=False)
            return session_id, trace


_SESSIONS = _SessionStore()


def build_zen_headers(session_id: str, trace: str, work_dir: str = "/app") -> Dict[str, str]:
    """构造 OpenCodeClient 对齐的请求头；trace 每个请求新 span。"""
    span = secrets.token_hex(8)
    b3 = f"{trace}-{span}-1-{secrets.token_hex(8)}"
    traceparent = f"00-{trace}-{span}-01"
    project = hashlib.sha1(f"directory:{work_dir}".encode("utf-8")).hexdigest()
    return {
        "User-Agent": OPENCODE_USER_AGENT,
        "b3": b3,
        "traceparent": traceparent,
        "x-opencode-client": "cli",
        "x-opencode-project": project,
        "x-opencode-session-id": session_id,
        "x-opencode-session": session_id,
        "x-session-affinity": session_id,
        "x-session-id": session_id,
        "Accept": "*/*",
        "Authorization": f"Bearer {OPENCODE_ANONYMOUS_KEY}",
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
    }


def parse_stream_completion(raw: str) -> Dict[str, Any]:
    """把 OpenAI 兼容 SSE 流收集成普通 chat.completion 响应。"""
    content_parts: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finish_reason: Optional[str] = None
    usage: Dict[str, Any] = {}
    model: Optional[str] = None
    response_id: Optional[str] = None
    saw_event = False
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        data = stripped[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        saw_event = True
        if chunk.get("type") == "error" or (isinstance(chunk.get("error"), dict) and not chunk.get("choices")):
            raise ZenFreeError(f"stream error: {json.dumps(chunk.get('error') or chunk, ensure_ascii=False)[:300]}")
        response_id = response_id or chunk.get("id")
        model = chunk.get("model") or model
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content_parts.append(delta["content"])
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index", 0))
                entry = tool_calls.setdefault(idx, {
                    "id": None,
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                })
                if tc.get("id"):
                    entry["id"] = tc["id"]
                fn = tc.get("function") or {}
                if isinstance(fn.get("name"), str) and fn["name"]:
                    entry["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                    entry["function"]["arguments"] += fn["arguments"]
    if not saw_event:
        raise ZenFreeError("empty or non-SSE response")
    calls = [tool_calls[i] for i in sorted(tool_calls)]
    content = "".join(content_parts)
    if not calls and not content.strip():
        raise ZenFreeError("empty response content")
    for i, call in enumerate(calls):
        if not call.get("id"):
            call["id"] = f"call_{secrets.token_hex(12)}"
        call["id"] = call["id"] or f"call_{i}"
    message: Dict[str, Any] = {"role": "assistant", "content": content if content else None}
    if calls:
        message["tool_calls"] = calls
    return {
        "id": response_id or f"chatcmpl-{secrets.token_hex(8)}",
        "object": "chat.completion",
        "model": model or "",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason or ("tool_calls" if calls else "stop"),
        }],
        "usage": usage,
    }


def finalize_completion(completion: Dict[str, Any], wire_to_client: Dict[str, str]) -> Dict[str, Any]:
    """把模型响应里的 wire 工具名映射回原名，丢弃 OpenCode stub 工具调用。"""
    choices = completion.get("choices") or []
    if not choices:
        raise ZenFreeError("response missing choices")
    message = choices[0].get("message") or {}
    raw_calls = message.get("tool_calls") or []
    kept: List[Dict[str, Any]] = []
    dropped_stub = False
    for call in raw_calls:
        fn = call.get("function") or {}
        name = fn.get("name")
        if name in OPENCODE_TOOL_NAMES and name not in wire_to_client:
            dropped_stub = True
            continue
        mapped = wire_to_client.get(name)
        if mapped:
            fn["name"] = mapped
        kept.append(call)
    content = message.get("content")
    has_text = isinstance(content, str) and bool(content.strip())
    if kept:
        message["tool_calls"] = kept
        message["content"] = content if content else None
    else:
        message.pop("tool_calls", None)
        if not has_text:
            reason = "模型只调用了 OpenCode 占位工具" if dropped_stub else "模型未返回文本或工具调用"
            raise ZenFreeError(reason)
    choices[0]["message"] = message
    choices[0]["finish_reason"] = "tool_calls" if kept else "stop"
    return completion


async def post_via_zenfetch(binary: str, headers: Dict[str, str], body_gzip: bytes, timeout: float) -> str:
    """调用 zenfetch 二进制发送请求，返回响应正文文本。单测可替换本函数。"""
    if not binary:
        raise ZenFreeUnavailable("ZEN_FETCH_BIN 未配置")
    request = {
        "url": ZEN_FREE_URL,
        "headers": headers,
        "body_b64": base64.b64encode(body_gzip).decode("ascii"),
        "timeout": int(timeout),
    }
    payload = json.dumps(request).encode("utf-8")
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        raise ZenFreeUnavailable(f"zenfetch 无法启动: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(payload), timeout=timeout + 15)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        raise ZenFreeError("zenfetch 执行超时") from exc
    if not stdout:
        detail = (stderr or b"").decode("utf-8", "replace")[:300]
        raise ZenFreeUnavailable(f"zenfetch 无输出: {detail}")
    try:
        result = json.loads(stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ZenFreeUnavailable(f"zenfetch 输出不是 JSON: {stdout[:200]!r}") from exc
    if result.get("error"):
        error = str(result["error"])
        if "handshake" in error or "dial" in error or "write" in error or "read " in error:
            raise ZenFreeUnavailable(error)
        raise ZenFreeError(error)
    status = int(result.get("status") or 0)
    body = base64.b64decode(result.get("body_b64") or "")
    text = body.decode("utf-8", "replace")
    if status != 200:
        raise ZenFreeError(f"HTTP {status}: {text[:300]}", status=status)
    return text


async def zen_free_chat(
    model: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    max_tokens: Optional[int],
    session_seed: str = "",
    binary: Optional[str] = None,
    timeout: Optional[float] = None,
    work_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """经 Zen 免费通道完成一次 chat.completion 请求（返回前已映射工具名）。"""
    work_dir = work_dir or (os.getcwd() if os.getcwd().startswith("/") else "/app")
    payload = build_zen_payload(model, messages, tools, max_tokens, work_dir)
    session_id, trace = _SESSIONS.get(session_seed)
    headers = build_zen_headers(session_id, trace, work_dir)
    raw = await post_via_zenfetch(
        binary if binary is not None else settings.zen_fetch_bin,
        headers,
        payload.body_gzip,
        timeout if timeout is not None else settings.zen_free_timeout,
    )
    completion = parse_stream_completion(raw)
    completion = finalize_completion(completion, payload.wire_to_client)
    completion["_model"] = model
    return completion
