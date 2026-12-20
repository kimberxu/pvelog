import json
import logging
import uuid
from langgraph.graph import StateGraph, END
# langgraph 首次 ainvoke 会用 uuid-utils 的 Rust 扩展生成 run_id，
# 在不支持 x86-64-v2 的老 CPU 上会 SIGILL。导入即打补丁，详见模块注释。
import core.compat_uuid  # noqa: F401
from typing import TypedDict, List, Dict, Any, Optional
from services.llm_client import llm_client
from config.prompts import SYSTEM_PROMPT, TOOL_CALL_SYSTEM_PROMPT
from config.settings import settings
from config.allowed_actions import ALLOWED_ACTIONS
from core.tool_dispatcher import tool_dispatcher

logger = logging.getLogger(__name__)

class AnalyzerState(TypedDict):
    logs: str
    node_id: str
    agent_url: str
    iterations: int
    messages: List[Dict[str, str]]
    final_report: Optional[str]
    severity: Optional[str]
    tokens_used: int
    providers: List[str]
    provider_tokens: Dict[str, int]
    session_seed: str
    allow_fallback: bool

def initialize_analysis(state: AnalyzerState) -> AnalyzerState:
    logger.info(f"[Analyzer] Initializing analysis for node: {state['node_id']}")
    logs = state["logs"] or ""
    # 兜底硬上限：即使调用方绕过 log_digest，也不允许把超大日志原文塞进 prompt
    max_chars = settings.max_prompt_log_chars
    if max_chars and max_chars > 0 and len(logs) > max_chars:
        logs = logs[:max_chars] + "\n...[TRUNCATED]"
    system_message = {"role": "system", "content": SYSTEM_PROMPT.format(logs=logs)}
    state["messages"] = [system_message]
    state["iterations"] = 0
    state["tokens_used"] = 0
    state.setdefault("providers", [])
    state.setdefault("provider_tokens", {})
    if not state.get("session_seed"):
        state["session_seed"] = str(uuid.uuid4())
    state.setdefault("allow_fallback", True)
    return state

async def analyze_logs(state: AnalyzerState) -> AnalyzerState:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "diagnose_ping",
                "description": "Ping 目标 IP 地址以检查网络连通性。【警告】请勿对正常运行的定时任务(cron)或已知状态的服务使用。仅在遇到需要深入排查的真实网络错误时调用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_ip": {"type": "string", "description": "要 Ping 的 IP 地址。"}
                    },
                    "required": ["target_ip"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "diagnose_smart",
                "description": "检查特定磁盘设备的 SMART 状态。device 只传设备名（如 sdc、nvme0n1），不要带 /dev/ 前缀。【警告】请勿对常规定时监控脚本日志使用，仅在日志中发现明确的磁盘 I/O 错误或 CRITICAL 报错时调用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "device": {"type": "string", "description": "设备名称 (例如: sda, nvme0n1)。"}
                    },
                    "required": ["device"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_detailed_journal",
                "description": "获取特定服务的最新 N 行详细 systemd journal 日志。【警告】请勿对正常运行的定时任务(cron)或单节点正常集群服务使用。仅在遇到严重且具体的服务崩溃时调用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "service": {"type": "string", "description": "服务名称 (例如: corosync.service)。"},
                        "lines": {"type": "integer", "description": "要获取的日志行数 (建议 50-200，最大 500)。"}
                    },
                    "required": ["service"]
                }
            }
        }
    ]
    
    logger.info(f"[Analyzer] Calling LLM to analyze logs (node: {state['node_id']}, iteration: {state['iterations'] + 1})")
    response = await llm_client.chat_completion(
        state["messages"],
        tools=tools,
        fallback_allowed=state.get("allow_fallback", True),
        session_seed=state.get("session_seed"),
    )
    
    if response:
        usage = response.get("usage", {}) or {}
        tokens = int(usage.get("total_tokens", 0) or 0)
        state["tokens_used"] = state.get("tokens_used", 0) + tokens
        provider = response.get("_provider") or "fallback"
        providers = list(state.get("providers") or [])
        if provider not in providers:
            providers.append(provider)
        state["providers"] = providers
        provider_tokens = dict(state.get("provider_tokens") or {})
        provider_tokens[provider] = provider_tokens.get(provider, 0) + tokens
        state["provider_tokens"] = provider_tokens
        
    if response and "choices" in response and len(response["choices"]) > 0:
        message = response["choices"][0]["message"]
        
        # Clean up message to remove provider-specific fields that cause 400 Bad Request
        cleaned_message = {
            "role": message.get("role", "assistant"),
            "content": message.get("content")
        }
        if "tool_calls" in message:
            cleaned_message["tool_calls"] = message["tool_calls"]
            
        state["messages"].append(cleaned_message)
        
        if message.get("tool_calls"):
            tool_names = [tc["function"]["name"] for tc in message["tool_calls"]]
            logger.info(f"[Analyzer] LLM requested tool execution: {tool_names}")
        else:
            content = message.get("content", "")
            state["final_report"] = content
            
            severity = "WARNING" 
            for line in content.split("\n"):
                if line.startswith("SEVERITY:"):
                    sev_str = line.split(":", 1)[1].strip().upper()
                    if sev_str in ["INFO", "WARNING", "ERROR", "CRITICAL"]:
                        severity = sev_str
                    break
            state["severity"] = severity 
            logger.info(f"[Analyzer] LLM analysis completed. Severity: {severity}. Tokens used so far: {state['tokens_used']}")
            
    state["iterations"] += 1
    return state

async def execute_tools(state: AnalyzerState) -> AnalyzerState:
    last_message = state["messages"][-1]
    tool_calls = last_message.get("tool_calls", [])
    
    for tool_call in tool_calls:
        func = tool_call["function"]
        action = func["name"]
        params = json.loads(func.get("arguments", "{}"))
        
        logger.info(f"[Analyzer] Dispatching tool '{action}' on node '{state['node_id']}' with parameters: {params}")
        try:
            result = await tool_dispatcher.dispatch(state["node_id"], state["agent_url"], action, params)
            tool_res = json.dumps(result.get("result", {}))
            logger.info(f"[Analyzer] Tool '{action}' completed with status: {result.get('status', 'success')}")
        except Exception as e:
            logger.error(f"[Analyzer] Tool '{action}' failed: {e}", exc_info=True)
            tool_res = str(e)
            
        state["messages"].append({
            "role": "tool",
            "tool_call_id": tool_call["id"],
            "name": action,
            "content": tool_res
        })
        
    return state

def route_next_step(state: AnalyzerState) -> str:
    if state["iterations"] >= 3:
        return END
        
    last_message = state["messages"][-1]
    if last_message.get("tool_calls"):
        return "execute"
        
    return END

graph = StateGraph(AnalyzerState)
graph.add_node("init", initialize_analysis)
graph.add_node("analyze", analyze_logs)
graph.add_node("execute", execute_tools)

graph.set_entry_point("init")
graph.add_edge("init", "analyze")
graph.add_conditional_edges("analyze", route_next_step)
graph.add_edge("execute", "analyze")

analyzer = graph.compile()
