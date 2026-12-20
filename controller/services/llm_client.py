"""LLM 客户端与工具协议适配层。

对外始终返回 OpenAI chat.completion 形态，使 core/analyzer.py 无需感知后端差异：

- native      : 原生 tools / tool_choice，响应原样透传。
- json_tools  : 不发送 tools，改由提示词约定一行 JSON；本模块把它翻译成标准 tool_calls。
- plain       : 不发送工具、不使用 JSON 协议，只返回纯文本报告。

设计约束见 docs/llm-adapter-impl-plan.md。
"""
import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx

from config.allowed_actions import ALLOWED_ACTIONS
from config.prompts import (
    DEGRADED_REPORT,
    JSON_TOOL_PROTOCOL_PROMPT,
    LAST_ROUND_RULE,
    NATIVE_TOOLS_PROMPT,
    PLAIN_REPORT_PROMPT,
    PROTOCOL_END,
    PROTOCOL_START,
)
from config.settings import settings
from services import zen_free

logger = logging.getLogger(__name__)


class LLMUnavailable(RuntimeError):
    """首选与回退通道均不可用，或回退通道因每日预算被禁用。"""

VALID_ADAPTER_MODES = ("native", "json_tools", "plain")
MAX_TOOL_RESULT_CHARS = 4000
MAX_TOOL_CALLS_PER_RESPONSE = 1

# 该端点基于 ChatGPT 网页端逆向，输出里可能混入网页组件标签。
# 只剥白名单标签并保留内文：日志正文本身带 <err> / <warning> / <info>，不能被宽泛正则吃掉。
_RICH_TAG_RE = re.compile(
    r"</?(?:box|row|col|card|badge|text|title|icon|divider|Cite|image|button|escape)\b[^>]*>",
    re.IGNORECASE,
)
_ESCAPE_RE = re.compile(r"</?escape>", re.IGNORECASE)
_FENCE_LINE_RE = re.compile(r"^\s*```(?:json)?[ \t]*$", re.MULTILINE)
_PROTOCOL_BLOCK_RE = re.compile(
    re.escape(PROTOCOL_START) + r".*?" + re.escape(PROTOCOL_END),
    re.DOTALL,
)
_SAMPLE_ARGUMENTS: Dict[str, str] = {
    "device": "sda",
    "target_ip": "192.168.1.10",
    "service": "corosync.service",
}


def _truncate(text: str, limit: int) -> str:
    if len(text) > limit:
        return text[:limit] + "...[TRUNCATED]"
    return text


def render_tool_list(tools: Optional[List[Dict[str, Any]]]) -> str:
    """把 OpenAI function schema 渲染成实测通过的紧凑签名清单。"""
    lines: List[str] = []
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        func = item.get("function") or {}
        name = func.get("name")
        if not name:
            continue
        properties = (func.get("parameters") or {}).get("properties") or {}
        parts = [
            f"{key}: {(spec.get('type') if isinstance(spec, dict) else 'any') or 'any'}"
            for key, spec in properties.items()
        ]
        description = (func.get("description") or "").split("。")[0].strip()
        lines.append(f"- {name}({', '.join(parts)})  # {description}")
    return "\n".join(lines)


def _tool_call_example(tools: Optional[List[Dict[str, Any]]]) -> str:
    """按真实工具定义生成 JSON 示例，避免手写示例与 schema 漂移。"""
    functions = [
        item.get("function") or {}
        for item in (tools or [])
        if isinstance(item, dict) and item.get("function")
    ]
    func = next(
        (f for f in functions if f.get("name") == "diagnose_smart"),
        functions[0] if functions else {},
    )
    name = func.get("name") or "diagnose_smart"
    properties = (func.get("parameters") or {}).get("properties") or {}
    first_param = next(iter(properties), "device")
    sample = _SAMPLE_ARGUMENTS.get(first_param, "value")
    return json.dumps(
        {"tool_calls": [{"name": name, "arguments": {first_param: sample}}]},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _protocol_text(
    mode: str,
    tools: Optional[List[Dict[str, Any]]],
    tool_rounds: int,
) -> str:
    if mode == "native":
        return NATIVE_TOOLS_PROMPT
    if mode == "plain":
        return PLAIN_REPORT_PROMPT
    round_rule = LAST_ROUND_RULE if tool_rounds >= 2 else ""
    return JSON_TOOL_PROTOCOL_PROMPT.format(
        tools=render_tool_list(tools),
        json_example=_tool_call_example(tools),
        round_rule=round_rule,
    )


def count_tool_rounds(messages: List[Dict[str, Any]]) -> int:
    """按规范化前带 tool_calls 的 assistant 消息条数推断已完成工具轮次。

    不能用工具结果行数计数：折叠回传会把多轮结果合并成单条 user 消息。
    """
    return sum(
        1
        for message in messages
        if isinstance(message, dict)
        and message.get("role") == "assistant"
        and message.get("tool_calls")
    )


def _strip_protocol_block(content: str) -> str:
    return _PROTOCOL_BLOCK_RE.sub("", content).rstrip()


def _ensure_user_turn(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """保证请求里至少有一条 user 消息。

    部分 OpenAI 兼容网关（实测 newapi 上的 @cf/qwen 渠道）会拒绝只有 system
    消息的请求，并对外返回 500 get_channel_failed。补一条 user 指令即可，
    不改变日志内容和工具协议。
    """
    if not any(message.get("role") == "user" for message in messages):
        messages.append({
            "role": "user",
            "content": "请按上述协议分析日志并给出最终报告。",
        })
    return messages


def rewrite_messages(
    messages: List[Dict[str, Any]],
    mode: str,
    tools: Optional[List[Dict[str, Any]]],
    tool_rounds: int,
) -> List[Dict[str, Any]]:
    """构造发往上游的消息列表，绝不修改调用方传入的 LangGraph state。"""
    rewritten: List[Dict[str, Any]] = [
        dict(message) if isinstance(message, dict) else {"role": "user", "content": str(message)}
        for message in messages
    ]
    block = f"{PROTOCOL_START}\n{_protocol_text(mode, tools, tool_rounds)}\n{PROTOCOL_END}"

    if rewritten and rewritten[0].get("role") == "system":
        base = _strip_protocol_block(rewritten[0].get("content") or "")
        head = rewritten[0]
        head["content"] = f"{base}\n{block}".strip()
        rest = rewritten[1:]
    else:
        head = {"role": "system", "content": block}
        rest = rewritten

    if mode == "native":
        return _ensure_user_turn([head] + rest)

    # json_tools / plain：丢弃带 tool_calls 的 assistant 消息，把工具结果折叠成单条 user。
    tool_meta: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for message in rest:
        if message.get("role") == "assistant" and message.get("tool_calls"):
            for tool_call in message.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                func = tool_call.get("function") or {}
                try:
                    arguments = json.loads(func.get("arguments") or "{}")
                except (ValueError, TypeError):
                    arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                tool_meta[str(tool_call.get("id"))] = (
                    str(func.get("name") or "tool"),
                    arguments,
                )

    folded: List[Dict[str, Any]] = [head]
    tool_lines: List[str] = []
    for message in rest:
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            continue
        if role == "tool":
            name, arguments = tool_meta.get(
                str(message.get("tool_call_id")),
                (str(message.get("name") or "tool"), {}),
            )
            args_text = ", ".join(f"{key}={value}" for key, value in arguments.items())
            label = f"{name}({args_text})" if args_text else name
            content = message.get("content")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            tool_lines.append(
                f"[工具执行结果] {label} 返回: {_truncate(content, MAX_TOOL_RESULT_CHARS)}"
            )
            continue
        folded.append({"role": role, "content": message.get("content") or ""})

    if tool_lines:
        folded.append({
            "role": "user",
            "content": "\n".join(tool_lines) + "\n请结合以上结果给出最终报告。",
        })
    return _ensure_user_turn(folded)


def clean_report(content: str) -> str:
    """剥掉网页组件标签，保留标签内文字与 Markdown。"""
    return _RICH_TAG_RE.sub("", content).strip()


def _strip_wrappers(content: str) -> str:
    stripped = _ESCAPE_RE.sub("", content).strip()
    stripped = _FENCE_LINE_RE.sub("", stripped).strip()
    stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
    stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def parse_tool_calls(content: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """严格整段解析 JSON 工具协议。

    返回 (calls, error)。calls 为 None 且 error 为 None 表示这是普通文本报告；
    error 非空表示「看起来想请求工具但格式/内容不合法」，需要降级。
    绝不从任意文本中截取子串当工具调用，避免不可信日志内容触发主机命令。
    """
    stripped = _strip_wrappers(content)
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None, None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None, "工具调用 JSON 解析失败"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("tool_calls"), list):
        return None, "工具调用 JSON 结构不合法"
    raw_calls = parsed["tool_calls"]
    if not raw_calls:
        return None, "工具调用列表为空"

    calls: List[Dict[str, Any]] = []
    for call in raw_calls:
        if not isinstance(call, dict):
            return None, "工具调用项不是对象"
        name = call.get("name")
        arguments = call.get("arguments")
        if name not in ALLOWED_ACTIONS:
            return None, f"非法工具名 {name}"
        if not isinstance(arguments, dict):
            return None, f"工具 {name} 的 arguments 不是对象"
        calls.append({"name": name, "arguments": arguments})
    return calls, None


def _build_response(
    content: Optional[str],
    tool_calls: Optional[List[Dict[str, Any]]],
    usage: Dict[str, Any],
) -> Dict[str, Any]:
    message: Dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{
            "message": message,
            "finish_reason": "tool_calls" if tool_calls else "stop",
        }],
        "usage": usage,
    }


def _degraded_response(reason: str, usage: Dict[str, Any]) -> Dict[str, Any]:
    return _build_response(DEGRADED_REPORT.format(reason=reason), None, usage)


def adapt_response(result: Dict[str, Any], mode: str) -> Dict[str, Any]:
    """把上游纯文本响应规范化成 analyzer.py 可直接消费的结构。"""
    usage = result.get("usage") if isinstance(result, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    choices = result.get("choices") if isinstance(result, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        logger.warning("[LLMClient] response has no choices, degrading to static report.")
        return _degraded_response("响应缺少 choices", usage)

    message = choices[0].get("message")
    message = message if isinstance(message, dict) else {}
    if message.get("tool_calls"):
        # 上游意外返回了原生 tool_calls，原样透传即可。
        return result

    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        logger.warning("[LLMClient] response content is empty, degrading to static report.")
        return _degraded_response("响应 content 为空", usage)

    if mode == "plain":
        return _build_response(clean_report(content), None, usage)

    calls, error = parse_tool_calls(content)
    if calls:
        if len(calls) > MAX_TOOL_CALLS_PER_RESPONSE:
            logger.warning(
                "[LLMClient] %d tool calls in one response, keeping the first one.",
                len(calls),
            )
            calls = calls[:MAX_TOOL_CALLS_PER_RESPONSE]
        call = calls[0]
        synthesized = [{
            "id": f"call_{uuid.uuid4().hex}",
            "type": "function",
            "function": {
                "name": call["name"],
                "arguments": json.dumps(call["arguments"], ensure_ascii=False),
            },
        }]
        logger.info(f"[LLMClient] adapted JSON tool call: {call['name']}")
        return _build_response(None, synthesized, usage)

    if error or '"tool_calls"' in content:
        reason = error or "响应夹带工具调用内容但不符合协议"
        logger.warning(f"[LLMClient] invalid tool-call response ({reason}), degrading.")
        return _degraded_response(reason, usage)

    return _build_response(clean_report(content), None, usage)


class LLMClient:
    def __init__(self):
        self.base_url = settings.llm_base_url
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model
        self.timeout = settings.llm_timeout
        configured_mode = settings.llm_adapter_mode
        if configured_mode not in VALID_ADAPTER_MODES:
            logger.warning(
                "Invalid LLM_ADAPTER_MODE=%s, falling back to native.", configured_mode
            )
            configured_mode = "native"
        self.adapter_mode: str = configured_mode

        # 首选：OpenCode Zen 免费通道（无 key，经 zenfetch 走 Bun 等价 TLS 指纹）
        self.zen_models: List[str] = []
        if settings.llm_zen_free_enabled:
            self.zen_models = [
                model.strip()
                for model in (settings.llm_zen_free_models or "").split(",")
                if model.strip()
            ]
        self.zen_binary = settings.zen_fetch_bin
        self.zen_timeout = settings.zen_free_timeout
        try:
            concurrency = max(1, int(settings.llm_max_concurrency))
        except (TypeError, ValueError):
            concurrency = 2
        self._zen_sem = asyncio.Semaphore(concurrency)

    async def _chat_zen_free(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]],
        max_tokens: int,
        session_seed: Optional[str],
    ) -> Dict[str, Any]:
        """按顺序尝试 Zen 免费模型；始终使用原生工具协议（与回退通道模式无关）。"""
        errors: List[str] = []
        for model in list(self.zen_models):
            try:
                rewritten = rewrite_messages(messages, "native", tools, count_tool_rounds(messages))
                async with self._zen_sem:
                    result = await zen_free.zen_free_chat(
                        model=model,
                        messages=rewritten,
                        tools=tools,
                        max_tokens=max_tokens,
                        session_seed=session_seed or "",
                        binary=self.zen_binary,
                        timeout=self.zen_timeout,
                    )
                logger.info(
                    f"LLM request succeeded via zen-free (model: {model}, "
                    f"prompt_chars: {len(json.dumps(rewritten, ensure_ascii=False))})"
                )
                return result
            except zen_free.ZenFreeUnavailable as exc:
                # 本机 zenfetch 缺失/启动失败或传输失败：换模型也无意义，直接回退
                logger.warning(f"[LLMClient] zen-free transport unavailable: {exc}")
                errors.append(f"{model}: {exc}")
                break
            except zen_free.ZenFreeError as exc:
                logger.warning(f"[LLMClient] zen-free model {model} failed: {exc}")
                errors.append(f"{model}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - 单模型异常不应中断回退链
                logger.warning(f"[LLMClient] zen-free model {model} unexpected error: {exc}")
                errors.append(f"{model}: {exc}")
                continue
        raise zen_free.ZenFreeError("; ".join(errors) or "zen-free 未配置可用模型")

    async def _chat_fallback(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]],
        max_tokens: int,
        max_retries: int,
        mode: str,
    ) -> Dict[str, Any]:
        """原有 HTTP 端点（newapi / CF）实现，保持不变的重试与适配逻辑。"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        tool_rounds = count_tool_rounds(messages)
        payload = {
            "model": self.model,
            "messages": rewrite_messages(messages, mode, tools, tool_rounds),
        }
        if mode == "native" and tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # 输出长度硬上限：防止模型（尤其中文/推理模型）超长输出把额度打穿
        if max_tokens and max_tokens > 0:
            payload["max_tokens"] = max_tokens

        logger.info(f"Sending request to LLM (model: {self.model}, mode: {mode})")
        logger.debug(f"LLM Request Payload: {json.dumps(payload, ensure_ascii=False)}")
        start_time = time.time()
        for attempt in range(max_retries):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(
                        f"{self.base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                    )
                    response.raise_for_status()
                    result = response.json()
                elapsed = time.time() - start_time
                logger.info(f"LLM request succeeded in {elapsed:.2f}s")
                logger.debug(f"LLM Response: {json.dumps(result, ensure_ascii=False)}")
                if mode == "native":
                    return result
                return adapt_response(result, mode)
            except (httpx.HTTPError, ValueError) as e:
                error_body = getattr(e, "response", None)
                body_text = error_body.text if error_body else ""
                logger.warning(
                    f"LLM request attempt {attempt + 1} failed: {e}. Body: {body_text}"
                )
                if attempt == max_retries - 1:
                    logger.error(f"LLM request failed after {max_retries} attempts: {e}")
                    raise e
                await asyncio.sleep(2 ** attempt)  # Exponential backoff
        return {}

    async def chat_completion(
        self,
        messages: List[Dict[str, str]],
        tools: Optional[List[Dict[str, Any]]] = None,
        max_retries: int = 3,
        fallback_allowed: bool = True,
        session_seed: Optional[str] = None,
    ) -> Dict[str, Any]:
        """首选 Zen 免费模型（依次尝试），失败且允许回退时再走原有 HTTP 端点。"""
        max_tokens = settings.llm_max_tokens
        errors: List[str] = []
        if self.zen_models:
            try:
                result = await self._chat_zen_free(messages, tools, max_tokens, session_seed)
                result["_provider"] = "zen-free"
                return result
            except Exception as exc:  # noqa: BLE001 - 记录后决定回退
                errors.append(f"zen-free: {exc}")
                logger.warning(f"[LLMClient] zen-free channels failed: {exc}")
        if not fallback_allowed:
            raise LLMUnavailable(
                "Zen 免费通道失败且回退通道因每日预算被禁用："
                + ("; ".join(errors) if errors else "未配置 Zen 免费模型")
            )
        result = await self._chat_fallback(messages, tools, max_tokens, max_retries, self.adapter_mode)
        if isinstance(result, dict):
            result["_provider"] = "fallback"
        return result


llm_client = LLMClient()
