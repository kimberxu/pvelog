#!/usr/bin/env python3
"""SIGILL 定位探针：在 controller 镜像内分段重放日志分析链路。

在部署机的 compose 文件所在目录执行（-i 让脚本从 stdin 进入容器，无需改镜像）：

  docker run --rm -i --entrypoint python \
    -v "$PWD/data:/var/lib/pve-aiops:ro" \
    ghcr.io/kimberxu/pvelog/controller:latest -u - < scripts/diagnose_sigill.py

SIGILL 会直接杀死进程，Python 的 try/except 接不住；最后打印的 [STEP]
就是崩溃点。faulthandler 会额外打印崩溃瞬间的 Python 调用栈。
本脚本不发送任何 LLM/Agent 请求，也不写数据库。
"""
import faulthandler

faulthandler.enable()


def guard(name, fn):
    """普通 Python 异常只记录不中断，避免掩盖真正要找的 SIGILL。"""
    print(f"[STEP] {name}", flush=True)
    try:
        result = fn()
        print(f"       ok: {result}", flush=True)
        return result
    except Exception as exc:  # noqa: BLE001 - 诊断脚本刻意宽捕获
        print(f"       python-exception (NOT SIGILL): {type(exc).__name__}: {exc}", flush=True)
        return None


logs_text = ""


def stdlib():
    import json, re, sqlite3, ssl, uuid, hashlib  # noqa: F401
    return "json / re / sqlite3 / ssl / hashlib"


def third_party():
    import numpy, matplotlib, httpx, pydantic_core, langgraph  # noqa: F401
    from core.analyzer import analyzer  # noqa: F401
    from services import llm_client  # noqa: F401
    from scheduler import tasks  # noqa: F401
    return f"numpy={numpy.__version__} matplotlib={matplotlib.__version__}"


def numeric():
    import io
    import numpy as np
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    total = np.arange(1000).sum()
    fig = Figure(figsize=(3, 2))
    fig.add_subplot(111).bar([0, 1], [1, 2])
    buf = io.BytesIO()
    FigureCanvasAgg(fig).print_png(buf)
    return f"ufunc sum={total}, png={len(buf.getvalue())}B"


def load_logs():
    """优先用真实未分析日志复现；DB 缺失/只读挂载打不开时退化为合成日志。"""
    global logs_text
    import os
    import sqlite3

    db = "/var/lib/pve-aiops/pve_aiops.db"
    rows = []
    source = "real DB"
    if os.path.exists(db):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                rows = con.execute(
                    "SELECT e.timestamp, e.priority, e.unit, e.message "
                    "FROM log_entries e JOIN log_batches b ON e.batch_id = b.batch_id "
                    "WHERE b.analyzed = 0 LIMIT 200"
                ).fetchall()
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            print(f"       DB read failed ({type(exc).__name__}: {exc}); using synthetic logs", flush=True)
            source = "synthetic (DB read failed)"
    else:
        source = "synthetic (DB not mounted)"

    lines = [f"[{t}] <{p}> {u}: {m}" for t, p, u, m in rows]
    if not lines:
        lines = [
            f"[2026-11-05T09:00:{i:02d}] <6> cron: routine log line {i} ok"
            for i in range(44)
        ]
    logs_text = "\n".join(lines)
    return f"{source}: {len(rows)} rows, {len(logs_text)} chars"


def log_filter():
    from scheduler.tasks import log_filter

    class Entry:
        def __init__(self, priority, message):
            self.priority = priority
            self.message = message

    entries = [Entry(6, line) for line in logs_text.splitlines()[:100]]
    return f"is_all_routine={log_filter.is_all_routine(entries)}"


def analyzer_init():
    from core.analyzer import initialize_analysis

    state = initialize_analysis({
        "logs": logs_text,
        "node_id": "h110",
        "agent_url": "http://127.0.0.1:1",
        "iterations": 0,
        "messages": [],
        "final_report": "",
        "severity": "",
    })
    return f"system prompt chars={len(state['messages'][0]['content'])}"


def adapter_path():
    """昨天上线的 json_tools 适配层：大文本正则 + json.dumps（C 扩展）。"""
    import json
    import re
    from config.prompts import SYSTEM_PROMPT
    from services.llm_client import rewrite_messages, adapt_response, parse_tool_calls

    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(logs=logs_text)}]
    tools = [{
        "type": "function",
        "function": {
            "name": "diagnose_ping",
            "parameters": {"type": "object", "properties": {"target_ip": {"type": "string"}}},
        },
    }]
    rewritten = rewrite_messages(messages, "json_tools", tools, 0)
    payload = {"model": "probe", "messages": rewritten}
    size = len(json.dumps(payload, ensure_ascii=False))
    parse_tool_calls('{"tool_calls": [{"name": "diagnose_ping", "arguments": {"target_ip": "127.0.0.1"}}]}')
    fake = {"choices": [{"message": {"content": "SEVERITY: INFO\nall good"}}], "usage": {"total_tokens": 1}}
    adapted = adapt_response(fake, "json_tools")
    return f"payload={size} chars, adapted={adapted['choices'][0]['finish_reason']}, re={re.__name__}"


def langgraph_invoke():
    """走完整 LangGraph ainvoke（输入校验 / 节点调度 / 状态传递），
    但把 LLM 换成假响应，不发网络请求。崩溃若发生在第一个节点日志之前，
    最可疑的就是图入口的输入校验（pydantic-core / jiter 等 Rust 扩展）。
    """
    import asyncio
    from core.analyzer import analyzer
    from services import llm_client

    async def fake_chat(messages, tools=None, max_retries=3):
        return {
            "choices": [{"message": {"role": "assistant", "content": "SEVERITY: INFO\nprobe ok"}}],
            "usage": {"total_tokens": 1},
        }

    client = llm_client.llm_client
    original = client.chat_completion
    client.chat_completion = fake_chat
    try:
        state = {
            "logs": logs_text,
            "node_id": "h110",
            "agent_url": "http://127.0.0.1:1",
            "iterations": 0,
            "messages": [],
            "final_report": "",
            "severity": "",
            "tokens_used": 0,
        }
        result = asyncio.run(analyzer.ainvoke(state))
        return f"iterations={result.get('iterations')} severity={result.get('severity')}"
    finally:
        client.chat_completion = original


async def network_stack():
    import ssl
    import httpx

    ctx = ssl.create_default_context()
    async with httpx.AsyncClient(timeout=5.0, verify=ctx) as client:
        return f"httpx client + ssl ctx ok (base={client.base_url})"


def async_steps():
    import asyncio
    return asyncio.run(network_stack())


def charts():
    """日报图表链路，确认 matplotlib 的 C 扩展在实际绘图时也不崩。"""
    from services.report_chart import generate_charts
    result = generate_charts({"h110": {"INFO": 1, "WARNING": 2}}, 10, 9, 1)
    return f"charts={sorted(result)} bytes={sum(len(v) for v in result.values())}"


guard("stdlib C extensions", stdlib)
guard("third-party imports (analyzer / llm_client / tasks)", third_party)
guard("numpy ufunc + matplotlib PNG render", numeric)
guard("load unanalyzed logs", load_logs)
guard("log_filter.is_all_routine", log_filter)
guard("analyzer initialize (SYSTEM_PROMPT.format)", analyzer_init)
guard("json_tools adapter (rewrite / json.dumps / parse)", adapter_path)
guard("LangGraph ainvoke (fake LLM, no network)", langgraph_invoke)
guard("httpx AsyncClient + ssl.create_default_context", async_steps)
guard("daily report chart generation", charts)

print("[DONE] no SIGILL in this probe", flush=True)
