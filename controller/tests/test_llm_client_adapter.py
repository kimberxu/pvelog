"""LLMClient JSON 工具协议适配层单测。

全程 mock httpx，不联网、不使用密钥。涉及真实端点响应形态的用例使用
D:/tmp/adapter_probe_v2_results.json 里录制的样本，文件不存在时自动跳过。
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from config.allowed_actions import ALLOWED_ACTIONS
from config.prompts import (
    JSON_TOOL_PROTOCOL_PROMPT,
    LAST_ROUND_RULE,
    NATIVE_TOOLS_PROMPT,
    PLAIN_REPORT_PROMPT,
    PROTOCOL_START,
    SYSTEM_PROMPT,
)
from services.llm_client import (
    LLMClient,
    adapt_response,
    clean_report,
    count_tool_rounds,
    parse_tool_calls,
    render_tool_list,
    rewrite_messages,
    _tool_call_example,
)

LOGS_SAMPLE = "[2026-11-04T10:12:03+08:00] <err> kernel: blk_update_request: I/O error, dev sda"
SYSTEM_MESSAGE = {"role": "system", "content": SYSTEM_PROMPT.format(logs=LOGS_SAMPLE)}

TOOLS = [
    {"type": "function", "function": {
        "name": "diagnose_ping",
        "description": "Ping 目标 IP 地址以检查网络连通性。【警告】请勿对正常运行的定时任务(cron)或已知状态的服务使用。仅在遇到需要深入排查的真实网络错误时调用。",
        "parameters": {"type": "object", "properties": {"target_ip": {"type": "string"}}, "required": ["target_ip"]},
    }},
    {"type": "function", "function": {
        "name": "diagnose_smart",
        "description": "检查特定磁盘设备的 SMART 状态。【警告】请勿对常规定时监控脚本日志使用，仅在日志中发现明确的磁盘 I/O 错误或 CRITICAL 报错时调用。",
        "parameters": {"type": "object", "properties": {"device": {"type": "string"}}, "required": ["device"]},
    }},
    {"type": "function", "function": {
        "name": "get_detailed_journal",
        "description": "获取特定服务的最新 N 行详细 systemd journal 日志。【警告】请勿对正常运行的定时任务(cron)使用。仅在遇到严重且具体的服务崩溃时调用。",
        "parameters": {"type": "object", "properties": {"service": {"type": "string"}, "lines": {"type": "integer"}}, "required": ["service"]},
    }},
]

S5_CONTENT = '<escape>{"tool_calls":[{"name":"diagnose_smart","arguments":{"device":"sda"}}]}</escape>'
PROBE_RESULTS = Path("D:/tmp/adapter_probe_v2_results.json")


def upstream(content, usage=None):
    return {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": usage or {"total_tokens": 42},
    }


def run_chat(messages, mode, response, tools=TOOLS):
    """用 MockTransport 拦截请求，返回 (适配后响应, 实际发出的 payload)。"""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json=response)

    real_client = httpx.AsyncClient

    class PatchedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    client = LLMClient()
    client.adapter_mode = mode
    # 该文件只单测原有 HTTP 回退通道；Zen 免费通道由 test_zen_free.py 单独覆盖
    client.zen_models = []
    with patch.object(httpx, "AsyncClient", PatchedClient):
        result = asyncio.run(client.chat_completion(messages, tools=tools))
    return result, seen["payload"]


def assistant_tool_call(call_id="c1", name="diagnose_smart", arguments='{"device":"sda"}'):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}],
    }


# ---------- 提示词与工具清单 ----------

def test_system_prompt_format_only_uses_logs_placeholder():
    rendered = SYSTEM_PROMPT.format(logs=LOGS_SAMPLE)
    assert LOGS_SAMPLE in rendered
    assert "SEVERITY:" in rendered
    assert "仅使用提供的工具" not in rendered  # 工具规则已迁到模式协议块


def test_generated_tool_list_and_example_match_probe_shape():
    rendered = render_tool_list(TOOLS)
    # 形态与实测通过的 D:/tmp/adapter_probe_v2.py 生成的协议块一致：
    # 类型名直接取自真实 JSON schema（string / integer），不是手写的 str / int。
    assert rendered == (
        "- diagnose_ping(target_ip: string)  # Ping 目标 IP 地址以检查网络连通性\n"
        "- diagnose_smart(device: string)  # 检查特定磁盘设备的 SMART 状态\n"
        "- get_detailed_journal(service: string, lines: integer)  # 获取特定服务的最新 N 行详细 systemd journal 日志"
    )
    assert _tool_call_example(TOOLS) == (
        '{"tool_calls":[{"name":"diagnose_smart","arguments":{"device":"sda"}}]}'
    )
    for action in ALLOWED_ACTIONS:
        assert action in rendered


def test_protocol_template_has_no_unescaped_braces():
    rendered = JSON_TOOL_PROTOCOL_PROMPT.format(
        tools=render_tool_list(TOOLS),
        json_example=_tool_call_example(TOOLS),
        round_rule="",
    )
    assert "diagnose_smart(device: string)" in rendered
    assert '"tool_calls"' in rendered
    assert LAST_ROUND_RULE not in rendered


# ---------- 请求改写 ----------

def test_json_tools_request_omits_tools_and_synthesizes_tool_calls():
    result, payload = run_chat([dict(SYSTEM_MESSAGE)], "json_tools", upstream(S5_CONTENT))
    assert "tools" not in payload and "tool_choice" not in payload
    system = payload["messages"][0]["content"]
    assert system.count(PROTOCOL_START) == 1
    assert "diagnose_smart(device: string)" in system
    assert LAST_ROUND_RULE not in system

    message = result["choices"][0]["message"]
    assert message["content"] is None
    tool_call = message["tool_calls"][0]
    assert tool_call["id"].startswith("call_")
    assert tool_call["type"] == "function"
    assert tool_call["function"]["name"] == "diagnose_smart"
    assert json.loads(tool_call["function"]["arguments"]) == {"device": "sda"}
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert result["usage"] == {"total_tokens": 42}


def test_system_only_request_gets_user_turn():
    # 部分网关拒绝只有 system 消息的请求（newapi @cf/qwen 会 500 get_channel_failed），
    # 适配层必须补齐 user 轮次，三种模式都覆盖。
    for mode in ("json_tools", "native", "plain"):
        rewritten = rewrite_messages([dict(SYSTEM_MESSAGE)], mode, TOOLS, 0)
        assert [m["role"] for m in rewritten] == ["system", "user"]
        assert rewritten[1]["content"].strip()
        assert LOGS_SAMPLE in rewritten[0]["content"]


def test_existing_user_message_is_not_duplicated():
    messages = [dict(SYSTEM_MESSAGE), {"role": "user", "content": "已有指令"}]
    for mode in ("json_tools", "native", "plain"):
        rewritten = rewrite_messages([dict(m) for m in messages], mode, TOOLS, 0)
        assert [m["role"] for m in rewritten] == ["system", "user"]
        assert rewritten[1]["content"] == "已有指令"


def test_chat_payload_always_contains_user_turn():
    _, payload = run_chat([dict(SYSTEM_MESSAGE)], "json_tools", upstream("SEVERITY: INFO\n一切正常"))
    assert [m["role"] for m in payload["messages"]] == ["system", "user"]


def test_chat_payload_carries_max_tokens_cap():
    from config.settings import settings
    _, payload = run_chat([dict(SYSTEM_MESSAGE)], "json_tools", upstream("SEVERITY: INFO\n一切正常"))
    assert settings.llm_max_tokens > 0
    assert payload["max_tokens"] == settings.llm_max_tokens


def test_native_mode_sends_tools_and_passes_response_through():
    native_upstream = {
        "choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_x", "type": "function", "function": {
                "name": "diagnose_smart", "arguments": '{"device":"sda"}'}}],
        }, "finish_reason": "tool_calls"}],
        "usage": {"total_tokens": 7},
    }
    result, payload = run_chat([dict(SYSTEM_MESSAGE)], "native", native_upstream)
    assert payload["tools"] == TOOLS
    assert payload["tool_choice"] == "auto"
    assert NATIVE_TOOLS_PROMPT.strip() in payload["messages"][0]["content"]
    assert result.get("_provider") == "fallback"
    assert {k: v for k, v in result.items() if k != "_provider"} == native_upstream


def test_plain_mode_returns_clean_report_only():
    content = "SEVERITY: INFO\n<badge>一切正常</badge> **粗体** <err>"
    result, payload = run_chat([dict(SYSTEM_MESSAGE)], "plain", upstream(content))
    assert "tools" not in payload and "tool_choice" not in payload
    assert PLAIN_REPORT_PROMPT.strip() in payload["messages"][0]["content"]
    message = result["choices"][0]["message"]
    assert message["content"] == "SEVERITY: INFO\n一切正常 **粗体** <err>"
    assert "tool_calls" not in message


def test_protocol_block_is_idempotent_and_never_mutates_input():
    messages = [dict(SYSTEM_MESSAGE)]
    first = rewrite_messages(messages, "json_tools", TOOLS, 0)
    assert messages[0]["content"] == SYSTEM_MESSAGE["content"]

    second = rewrite_messages([dict(m) for m in first], "json_tools", TOOLS, 0)
    assert second[0]["content"].count(PROTOCOL_START) == 1

    switched = rewrite_messages([dict(m) for m in first], "plain", TOOLS, 0)
    assert switched[0]["content"].count(PROTOCOL_START) == 1
    assert PLAIN_REPORT_PROMPT.strip() in switched[0]["content"]
    assert "可用工具（严格白名单）" not in switched[0]["content"]


def test_round_count_uses_assistant_tool_call_messages():
    messages = [dict(SYSTEM_MESSAGE), assistant_tool_call(), assistant_tool_call("c2")]
    assert count_tool_rounds(messages) == 2
    protocol = rewrite_messages(messages, "json_tools", TOOLS, 2)[0]["content"]
    assert LAST_ROUND_RULE in protocol


# ---------- 历史消息折叠 ----------

def test_folded_history_is_exactly_one_user_message():
    messages = [
        dict(SYSTEM_MESSAGE),
        assistant_tool_call(),
        {"role": "tool", "tool_call_id": "c1", "name": "diagnose_smart", "content": '{"status":"success"}'},
    ]
    rewritten = rewrite_messages(messages, "json_tools", TOOLS, 1)
    assert [m["role"] for m in rewritten] == ["system", "user"]
    content = rewritten[1]["content"]
    assert "[工具执行结果] diagnose_smart(device=sda) 返回:" in content
    assert "请结合以上结果给出最终报告。" in content
    assert all(m.get("role") != "tool" for m in rewritten)
    assert all("tool_calls" not in m for m in rewritten)


def test_folded_history_merges_multiple_rounds_and_truncates():
    messages = [
        dict(SYSTEM_MESSAGE),
        assistant_tool_call("c1"),
        {"role": "tool", "tool_call_id": "c1", "name": "diagnose_smart", "content": "x" * 5000},
        assistant_tool_call("c2", "get_detailed_journal", '{"service":"pve-ha-lrm.service","lines":100}'),
        {"role": "tool", "tool_call_id": "c2", "name": "get_detailed_journal", "content": '{"status":"success"}'},
    ]
    rewritten = rewrite_messages(messages, "json_tools", TOOLS, 2)
    assert [m["role"] for m in rewritten] == ["system", "user"]
    content = rewritten[1]["content"]
    assert content.count("[工具执行结果]") == 2
    assert "get_detailed_journal(service=pve-ha-lrm.service, lines=100)" in content
    assert "...[TRUNCATED]" in content


# ---------- 响应解析与降级 ----------

def test_strict_parse_rejects_prose_with_prefix():
    calls, error = parse_tool_calls("好的，我来查一下：" + _tool_call_example(TOOLS))
    assert calls is None and error is None


def test_strict_parse_accepts_escape_and_code_fence_wrappers():
    expected = [{"name": "diagnose_smart", "arguments": {"device": "sda"}}]
    calls, error = parse_tool_calls(S5_CONTENT)
    assert calls == expected and error is None
    fenced = "```json\n" + _tool_call_example(TOOLS) + "\n```"
    calls, error = parse_tool_calls(fenced)
    assert calls == expected and error is None


def test_illegal_action_or_broken_json_degrades_to_static_report():
    bad_contents = [
        '{"tool_calls":[{"name":"rm_rf","arguments":{}}]}',
        '{"tool_calls":[{"name":"diagnose_smart","arguments":{"device":',
        '{"foo":1}',
        '{"tool_calls":[]}',
    ]
    for content in bad_contents:
        message = adapt_response(upstream(content), "json_tools")["choices"][0]["message"]
        assert "tool_calls" not in message
        assert message["content"].startswith("SEVERITY: WARNING")
        assert "降级" in message["content"]


def test_multiple_tool_calls_are_truncated_to_first():
    content = json.dumps({"tool_calls": [
        {"name": "diagnose_smart", "arguments": {"device": "sda"}},
        {"name": "diagnose_ping", "arguments": {"target_ip": "10.0.0.1"}},
    ]})
    calls = adapt_response(upstream(content), "json_tools")["choices"][0]["message"]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "diagnose_smart"


def test_empty_content_and_missing_choices_degrade():
    responses = [upstream(""), {"choices": []}, {"choices": [{"message": {}}]}]
    for response in responses:
        result = adapt_response(response, "json_tools")
        message = result["choices"][0]["message"]
        assert message["content"].startswith("SEVERITY: WARNING")
        assert "tool_calls" not in message
        assert "usage" in result


def test_report_with_json_fragment_is_not_treated_as_tool_call():
    content = 'SEVERITY: WARNING\n<box padding={3}>组件</box> 日志片段 {"foo": 1} 不是工具调用'
    message = adapt_response(upstream(content), "json_tools")["choices"][0]["message"]
    assert "tool_calls" not in message
    assert "SEVERITY: WARNING" in message["content"]
    assert "<box" not in message["content"]


def test_upstream_native_tool_calls_are_passed_through():
    native = {"choices": [{"message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "call_x", "type": "function", "function": {
            "name": "diagnose_smart", "arguments": '{"device":"sda"}'}}],
    }}], "usage": {"total_tokens": 3}}
    assert adapt_response(native, "json_tools") == native


def test_clean_report_keeps_log_priority_tags_and_markdown():
    raw = (
        'SEVERITY: ERROR\n<box border padding={3}><text color="danger">磁盘故障</text></box>\n'
        "引用 <err> kernel 日志，**加粗**保留"
    )
    cleaned = clean_report(raw)
    assert "磁盘故障" in cleaned
    assert "<box" not in cleaned and "<text" not in cleaned and "</box>" not in cleaned
    assert "<err>" in cleaned and "**加粗**" in cleaned


# ---------- tasks.py 兜底 ----------

def test_tasks_report_normalization():
    pytest.importorskip("langgraph")
    pytest.importorskip("sqlalchemy")
    from scheduler.tasks import build_fallback_report, normalize_report

    report = build_fallback_report("LLM 返回空报告")
    assert report.startswith("SEVERITY: WARNING")
    assert "LLM 返回空报告" in report

    # 常规日志分支（跳过 LLM）不能被误判成降级：severity 应保持 INFO。
    routine = "SEVERITY: INFO\nNo anomalies detected. All logs are routine background tasks."
    text, level = normalize_report(routine, "INFO", "node-1")
    assert text == routine and level == "INFO"

    # 空报告 / 缺 SEVERITY 的情况必须降级为 WARNING 且不丢原文。
    text, level = normalize_report("", "", "node-1")
    assert text.startswith("SEVERITY: WARNING") and level == "WARNING"
    text, level = normalize_report("磁盘异常但没写首行", "ERROR", "node-1")
    assert text.startswith("SEVERITY: WARNING") and "磁盘异常但没写首行" in text
    assert level == "WARNING"


# ---------- 与 LangGraph 的端到端离线回归 ----------

def test_full_analyzer_loop_with_synthesized_tool_calls(monkeypatch):
    """真实 analyzer + 真实 llm_client 适配层，只 mock 网络与工具下发。"""
    pytest.importorskip("langgraph")
    pytest.importorskip("sqlalchemy")
    from core.analyzer import analyzer
    from services.llm_client import llm_client as shared_client
    import core.tool_dispatcher as dispatcher_module

    responses = [
        upstream(S5_CONTENT, usage={"total_tokens": 100}),
        upstream("SEVERITY: CRITICAL\n磁盘 sda 健康检查失败，依据 SMART 结果。", usage={"total_tokens": 200}),
    ]
    seen_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=responses.pop(0))

    real_client = httpx.AsyncClient

    class PatchedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    dispatched = []

    async def fake_dispatch(node_id, agent_url, action, params):
        dispatched.append((action, params))
        return {"status": "success", "result": {"raw": "SMART overall-health: FAILED"}}

    monkeypatch.setattr(httpx, "AsyncClient", PatchedClient)
    monkeypatch.setattr(shared_client, "adapter_mode", "json_tools")
    monkeypatch.setattr(dispatcher_module.tool_dispatcher, "dispatch", fake_dispatch)

    state = {
        "logs": LOGS_SAMPLE,
        "node_id": "node-1",
        "agent_url": "http://agent:8080",
        "iterations": 0,
        "messages": [],
        "final_report": "",
        "severity": "",
        "tokens_used": 0,
    }
    final_state = asyncio.run(analyzer.ainvoke(state))

    assert final_state["final_report"].startswith("SEVERITY: CRITICAL")
    assert final_state["severity"] == "CRITICAL"
    assert final_state["iterations"] == 2
    assert final_state["tokens_used"] == 300
    assert dispatched == [("diagnose_smart", {"device": "sda"})]
    # 第 2 轮请求里 role:tool 已被折叠成单条 user，且不再出现原生 tools 字段。
    second = seen_payloads[1]
    assert "tools" not in second
    roles = [m["role"] for m in second["messages"]]
    assert roles == ["system", "user"]
    assert "[工具执行结果] diagnose_smart(device=sda)" in second["messages"][1]["content"]


# ---------- 远端 main 的 _inspect_node 并行结构 ----------

class _FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items

    def first(self):
        return self._items[0] if self._items else None


class _FakeResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _FakeScalars(self._items)


class _FakeScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class _FakeSession:
    def __init__(self, results):
        self._results = iter(results)
        self.added = []
        self.committed = False
        self.ainvoke_calls = 0

    async def execute(self, stmt):
        return next(self._results)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


class _FakeSessionContext:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *args):
        return False


class _FakeEntry:
    def __init__(self, message="blk_update_request: I/O error, dev sda", priority=3,
                 unit="kernel", timestamp="2026-11-04T10:12:03"):
        self.timestamp = timestamp
        self.priority = priority
        self.unit = unit
        self.message = message


def _run_inspect_node(
    monkeypatch,
    final_state=None,
    raise_error=False,
    entries=None,
    today_tokens=0,
    query_today_tokens=True,
):
    """用假 session 驱动 _inspect_node，返回 (session, batch)。"""
    pytest.importorskip("langgraph")
    pytest.importorskip("sqlalchemy")
    import scheduler.tasks as tasks_module

    class FakeBatch:
        batch_id = "b1"
        analyzed = False
        analysis_id = None

    batch = FakeBatch()
    if entries is None:
        entries = [_FakeEntry()]
    results = [
        _FakeResult([batch]),      # LogBatch 查询
        _FakeResult(entries),      # LogEntry 查询
    ]
    if query_today_tokens:
        results.append(_FakeScalarResult(today_tokens))
    session = _FakeSession(results)
    monkeypatch.setattr(tasks_module, "AsyncSessionLocal", lambda: _FakeSessionContext(session))

    async def fake_ainvoke(state):
        session.ainvoke_calls += 1
        session.last_state = state
        if raise_error:
            raise RuntimeError("LLM unavailable")
        return final_state

    monkeypatch.setattr(tasks_module.analyzer, "ainvoke", fake_ainvoke)
    asyncio.run(tasks_module._inspect_node("node-1", "http://agent:8080"))
    return session, batch


def test_inspect_node_llm_failure_keeps_batches_unanalyzed(monkeypatch):
    session, batch = _run_inspect_node(monkeypatch, raise_error=True)
    assert session.added == []
    assert session.committed is False
    assert batch.analyzed is False


def test_inspect_node_empty_report_is_degraded_and_persisted(monkeypatch):
    session, batch = _run_inspect_node(monkeypatch, final_state={
        "iterations": 1,
        "tokens_used": 5,
        "final_report": "",
        "severity": "",
    })
    assert len(session.added) == 1
    record = session.added[0]
    assert record.report.startswith("SEVERITY: WARNING")
    assert record.severity == "WARNING"
    assert session.committed is True
    assert batch.analyzed is True


def test_inspect_node_budget_guard_blocks_fallback_but_keeps_zen(monkeypatch):
    from config.settings import settings
    session, batch = _run_inspect_node(
        monkeypatch,
        today_tokens=settings.daily_token_budget,
        final_state={
            "iterations": 1,
            "tokens_used": 120,
            "final_report": "SEVERITY: INFO\nNo anomalies detected.",
            "severity": "INFO",
            "providers": ["zen-free"],
            "provider_tokens": {"zen-free": 120},
        },
    )
    assert session.ainvoke_calls == 1
    assert session.last_state["allow_fallback"] is False
    record = session.added[0]
    assert record.llm_tokens_used == 120
    assert record.llm_provider == "zen-free"
    assert record.report.startswith("SEVERITY: INFO")
    assert session.committed is True and batch.analyzed is True


def test_inspect_node_budget_exhausted_zen_failure_degrades_locally(monkeypatch):
    from config.settings import settings
    session, batch = _run_inspect_node(
        monkeypatch,
        raise_error=True,
        today_tokens=settings.daily_token_budget,
    )
    assert session.ainvoke_calls == 1
    assert len(session.added) == 1
    record = session.added[0]
    assert record.llm_tokens_used == 0
    assert record.llm_provider == "local"
    assert record.report.startswith("SEVERITY: WARNING")
    assert "预算已用尽" in record.report
    assert session.committed is True and batch.analyzed is True


def test_inspect_node_routine_logs_skip_llm(monkeypatch):
    entries = [
        _FakeEntry(message="run-parts /etc/cron.hourly", priority=6, unit="CRON"),
        _FakeEntry(message="sshd[123]: Accepted publickey for root from 10.0.0.1", priority=6, unit="sshd"),
        _FakeEntry(message="Started nginx.service", priority=6, unit="systemd"),
    ]
    session, batch = _run_inspect_node(
        monkeypatch,
        entries=entries,
        query_today_tokens=False,
    )
    assert session.ainvoke_calls == 0
    assert len(session.added) == 1
    record = session.added[0]
    assert record.report.startswith("SEVERITY: INFO")
    assert record.llm_tokens_used == 0
    assert batch.analyzed is True


# ---------- 真实端点录制样本 ----------

@pytest.mark.skipif(not PROBE_RESULTS.exists(), reason="real endpoint probe results not available")
def test_recorded_endpoint_responses_are_adapted_correctly():
    results = {
        item["test"]: item
        for item in json.loads(PROBE_RESULTS.read_text(encoding="utf-8"))
    }
    v1 = results["V1_generated_protocol_httpxUA"]
    assert v1["http"] == "200"
    adapted = adapt_response(upstream(v1["content"], usage=v1["usage"]), "json_tools")
    tool_call = adapted["choices"][0]["message"]["tool_calls"][0]
    assert tool_call["function"]["name"] == "diagnose_smart"
    assert json.loads(tool_call["function"]["arguments"]) == {"device": "sda"}
    assert adapted["usage"]["total_tokens"] == v1["usage"]["total_tokens"]

    v2 = results["V2_folded_round2"]
    message = adapt_response(upstream(v2["content"], usage=v2["usage"]), "json_tools")["choices"][0]["message"]
    assert message["content"].startswith("SEVERITY: CRITICAL")
    assert "tool_calls" not in message
