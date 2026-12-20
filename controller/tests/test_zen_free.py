"""OpenCode Zen 免费通道整形、SSE 解析与 LLMClient 回退逻辑单测（全程离线）。"""
import asyncio
import gzip
import json

import pytest

from services import zen_free
from services.zen_free import (
    OPENCODE_TOOL_NAMES,
    OPENCODE_TOOL_SCHEMAS,
    ZenFreeError,
    ZenFreeUnavailable,
    build_environment_block,
    build_wire_tools,
    build_zen_payload,
    finalize_completion,
    parse_stream_completion,
)

TOOLS = [
    {"type": "function", "function": {
        "name": "diagnose_ping",
        "description": "Ping target IP",
        "parameters": {"type": "object", "properties": {"target_ip": {"type": "string"}}, "required": ["target_ip"]},
    }},
    {"type": "function", "function": {
        "name": "diagnose_smart",
        "description": "Check SMART",
        "parameters": {"type": "object", "properties": {"device": {"type": "string"}}, "required": ["device"]},
    }},
]


def _sse(chunks):
    lines = []
    for chunk in chunks:
        lines.append("data: " + (chunk if isinstance(chunk, str) else json.dumps(chunk, ensure_ascii=False)))
        lines.append("")
    lines.append("data: [DONE]")
    return "\n".join(lines)


def test_wire_tools_keep_official_stubs_and_rename_client_tools():
    wire_tools, wire_to_client, client_to_wire = build_wire_tools(TOOLS)
    names = [t["function"]["name"] for t in wire_tools]
    for official in OPENCODE_TOOL_NAMES:
        assert official in names
        assert OPENCODE_TOOL_SCHEMAS[official]["type"] == "object"
    # 调用方工具被改名并保留映射
    ping_wire = client_to_wire["diagnose_ping"]
    assert ping_wire.startswith("fn_") and len(ping_wire) == 15
    assert wire_to_client[ping_wire] == "diagnose_ping"
    ping = next(t for t in wire_tools if t["function"]["name"] == ping_wire)
    assert "\u00a0" in ping["function"]["description"]
    # 缺少的核心工具是 stub
    stub = next(t for t in wire_tools if t["function"]["name"] == "edit")
    assert stub["function"]["description"] == zen_free.OPENCODE_STUB_DESCRIPTION
    assert stub["function"]["strict"] is False


def test_payload_adds_env_block_renames_names_and_is_gzipped_in_order():
    messages = [
        {"role": "system", "content": "分析日志，必要时调用 diagnose_ping 或 diagnose_smart。"},
        {"role": "user", "content": "看看日志"},
    ]
    payload = build_zen_payload("deepseek-v4.1-flash-free", messages, TOOLS, 1500, work_dir="/app")
    raw = gzip.decompress(payload.body_gzip)
    body = json.loads(raw.decode("utf-8"))
    assert list(body.keys()) == [
        "model", "messages", "tools", "stream", "stream_options", "max_completion_tokens",
    ]
    assert body["model"] == "deepseek-v4.1-flash-free"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["max_completion_tokens"] == 1500
    system = body["messages"][0]["content"]
    assert build_environment_block("/app") in system
    # 系统提示词里的工具名也替换成 wire 名
    assert payload.client_to_wire["diagnose_ping"] in system
    assert "diagnose_ping" not in system
    # gzip OS byte 设为 Unix(3)
    assert payload.body_gzip[9] == 3


def test_shape_messages_renames_history_tool_calls_and_skips_existing_env():
    payload = build_zen_payload(
        "deepseek-v4.1-flash-free",
        [
            {"role": "system", "content": "已有环境块\n\n" + build_environment_block("/app")},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "diagnose_ping", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "name": "diagnose_ping", "content": "ok"},
        ],
        TOOLS,
        800,
    )
    body = json.loads(gzip.decompress(payload.body_gzip))
    system = body["messages"][0]["content"]
    assert system.count("<env>") == 1
    wire = payload.client_to_wire["diagnose_ping"]
    assert body["messages"][1]["tool_calls"][0]["function"]["name"] == wire
    assert body["messages"][2]["name"] == wire


def test_session_id_shape_reused_and_headers():
    first = zen_free._SESSIONS.get("seed-a")
    again = zen_free._SESSIONS.get("seed-a")
    other = zen_free._SESSIONS.get("seed-b")
    assert first == again
    assert first != other
    session_id, trace = first
    assert zen_free._SESSION_ID_RE.match(session_id)
    low = int(session_id[13:16], 16)
    assert 0xFFF - low < 16
    headers = zen_free.build_zen_headers(session_id, trace, "/app")
    assert headers["User-Agent"].startswith("opencode/latest/") and headers["User-Agent"].endswith("/cli")
    assert headers["Authorization"] == "Bearer public"
    assert headers["x-opencode-session-id"] == session_id
    assert headers["x-opencode-session"] == session_id
    assert headers["x-session-affinity"] == session_id
    assert headers["x-session-id"] == session_id
    assert headers["x-opencode-client"] == "cli"
    assert len(headers["x-opencode-project"]) == 40
    assert headers["Accept"] == "*/*"
    assert headers["Content-Encoding"] == "gzip"
    b3_parts = headers["b3"].split("-")
    assert len(b3_parts) == 4 and b3_parts[2] == "1"
    assert headers["traceparent"].startswith("00-")


def test_parse_stream_collects_content_tool_calls_and_usage():
    raw = _sse([
        {"choices": [{"delta": {"role": "assistant", "content": ""}, "finish_reason": None}], "usage": None},
        {"choices": [{"delta": {"content": "SEVERITY: OK"}, "finish_reason": None}], "usage": None},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                 "function": {"name": "fn_abc", "arguments": "{\"t"}}]}, "finish_reason": None}], "usage": None},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "arget_ip\":\"1.2.3.4\"}"}}]}, "finish_reason": "tool_calls"}], "usage": None},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}},
    ])
    completion = parse_stream_completion(raw)
    message = completion["choices"][0]["message"]
    assert message["content"] == "SEVERITY: OK"
    call = message["tool_calls"][0]
    assert call["id"] == "call_1"
    assert call["function"]["name"] == "fn_abc"
    assert json.loads(call["function"]["arguments"]) == {"target_ip": "1.2.3.4"}
    assert completion["usage"]["total_tokens"] == 13
    assert completion["choices"][0]["finish_reason"] == "tool_calls"


def test_parse_stream_empty_or_error_raises():
    with pytest.raises(ZenFreeError):
        parse_stream_completion("")
    with pytest.raises(ZenFreeError):
        parse_stream_completion('{"error":{"message":"boom"}}')


def test_finalize_maps_wire_names_and_drops_stub_calls():
    completion = {
        "choices": [{
            "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "fn_xxx", "arguments": "{}"}},
                {"id": "c2", "type": "function", "function": {"name": "edit", "arguments": "{}"}},
            ]},
            "finish_reason": "tool_calls",
        }],
        "usage": {},
    }
    result = finalize_completion(completion, {"fn_xxx": "diagnose_ping"})
    calls = result["choices"][0]["message"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["diagnose_ping"]
    # 只调用 stub 且无文本 -> 视为失败，交由上层回退
    only_stub = {
        "choices": [{
            "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "edit", "arguments": "{}"}},
            ]},
            "finish_reason": "tool_calls",
        }],
        "usage": {},
    }
    with pytest.raises(ZenFreeError):
        finalize_completion(only_stub, {})


def test_post_via_zenfetch_missing_binary_is_unavailable():
    with pytest.raises(ZenFreeUnavailable):
        asyncio.run(zen_free.post_via_zenfetch(
            "C:/definitely/not/exist/zenfetch", {}, b"{}", 5,
        ))


# ---------- LLMClient 首选/回退 ----------

def _make_client(monkeypatch, zen_chat):
    from services import llm_client as llm_module
    monkeypatch.setattr(llm_module.zen_free, "zen_free_chat", zen_chat)
    client = llm_module.LLMClient()
    client.zen_models = ["deepseek-v4.1-flash-free", "hy4-flash-free"]
    client.adapter_mode = "native"
    return client


def _completion(text="SEVERITY: INFO\nok"):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 20},
    }


def test_llm_client_tries_next_zen_model_then_succeeds(monkeypatch):
    calls = []

    async def fake_zen(**kwargs):
        calls.append(kwargs)
        if kwargs["model"] == "deepseek-v4.1-flash-free":
            raise ZenFreeError("HTTP 429: rate limited", status=429)
        return _completion()

    client = _make_client(monkeypatch, fake_zen)
    result = asyncio.run(client.chat_completion(
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=TOOLS, session_seed="seed-1",
    ))
    assert result["_provider"] == "zen-free"
    assert [c["model"] for c in calls] == ["deepseek-v4.1-flash-free", "hy4-flash-free"]
    assert calls[0]["session_seed"] == "seed-1"
    # Zen 通道固定走原生协议：消息已被改写并带 NATIVE 协议块
    system = calls[1]["messages"][0]["content"]
    assert "仅使用提供的工具" in system
    assert [m["role"] for m in calls[1]["messages"]] == ["system", "user"]


def test_llm_client_falls_back_to_http_when_zen_fails(monkeypatch):
    import httpx
    seen = {}

    async def fake_zen(**kwargs):
        raise ZenFreeUnavailable("zenfetch 无法启动")

    def handler(request: httpx.Request) -> httpx.Response:
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json=_completion("SEVERITY: WARNING\nfallback"))

    real_client = httpx.AsyncClient

    class PatchedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    client = _make_client(monkeypatch, fake_zen)
    from unittest.mock import patch
    with patch.object(httpx, "AsyncClient", PatchedClient):
        result = asyncio.run(client.chat_completion(
            [{"role": "system", "content": "sys"}], tools=TOOLS,
        ))
    assert result["_provider"] == "fallback"
    assert result["choices"][0]["message"]["content"].startswith("SEVERITY: WARNING")
    assert seen["payload"]["model"] == client.model


def test_llm_client_budget_blocks_fallback_but_allows_zen(monkeypatch):
    import httpx
    from services.llm_client import LLMUnavailable

    async def fake_zen_fail(**kwargs):
        raise ZenFreeError("HTTP 429: rate limited", status=429)

    called = {"http": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["http"] += 1
        return httpx.Response(200, json=_completion())

    real_client = httpx.AsyncClient

    class PatchedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    client = _make_client(monkeypatch, fake_zen_fail)
    from unittest.mock import patch
    with patch.object(httpx, "AsyncClient", PatchedClient):
        with pytest.raises(LLMUnavailable):
            asyncio.run(client.chat_completion(
                [{"role": "system", "content": "sys"}], tools=TOOLS, fallback_allowed=False,
            ))
    assert called["http"] == 0

    async def fake_zen_ok(**kwargs):
        return _completion()

    client = _make_client(monkeypatch, fake_zen_ok)
    result = asyncio.run(client.chat_completion(
        [{"role": "system", "content": "sys"}], tools=TOOLS, fallback_allowed=False,
    ))
    assert result["_provider"] == "zen-free"


def test_budget_query_excludes_zen_free_records():
    pytest.importorskip("sqlalchemy")
    import scheduler.tasks as tasks_module

    captured = {}

    class FakeResult:
        def scalar(self):
            return 0

    class FakeSession:
        async def execute(self, stmt):
            captured["sql"] = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            return FakeResult()

    asyncio.run(tasks_module._get_today_llm_tokens(FakeSession()))
    assert "llm_provider" in captured["sql"]
    assert "zen-free" in captured["sql"]
