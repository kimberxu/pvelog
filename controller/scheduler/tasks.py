import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
from db.database import AsyncSessionLocal
from db.models import Node, LogBatch, LogEntry, AnalysisRecord, AuditLog
from sqlalchemy import select, delete, text, func, or_
from config.settings import settings
from core.analyzer import analyzer
from core.alert_manager import alert_manager
from core.log_digest import build_log_digest, DigestResult
from services.report_chart import SEVERITY_COLORS, SEVERITY_ORDER

logger = logging.getLogger(__name__)

def format_log_entries(entries):
    lines = []
    for e in entries:
        lines.append(f"[{e.timestamp}] <{e.priority}> {e.unit}: {e.message}")
    return "\n".join(lines)

def build_fallback_report(reason: str) -> str:
    """LLM 未产出有效报告时的静态兜底，避免空报告落库。"""
    return (
        "SEVERITY: WARNING\n\n"
        f"本次巡检未能产出有效分析报告（原因：{reason}），已降级为静态告警。\n"
        "请检查 Controller 日志与 LLM 响应内容；如需纯文本基线，可将 LLM_ADAPTER_MODE 设为 plain。"
    )

def normalize_report(
    report: Optional[str], severity: Optional[str], node_id: str = ""
) -> Tuple[str, str]:
    """保证落库报告非空且带 SEVERITY 行，异常时降级为 WARNING。"""
    text = (report or "").strip()
    level = severity or "WARNING"
    if not text:
        logger.warning(f"[Scheduler] Node {node_id} returned an empty report, using degraded report.")
        return build_fallback_report("LLM 返回空报告"), "WARNING"
    if not any(line.startswith("SEVERITY:") for line in text.splitlines()):
        logger.warning(f"[Scheduler] Node {node_id} report lacks SEVERITY line, downgrading severity.")
        return "SEVERITY: WARNING\n（原响应缺少 SEVERITY 首行，已降级标记）\n\n" + text, "WARNING"
    return text, level

def build_budget_report(digest: DigestResult, used_tokens: int, budget: int) -> str:
    """回退通道预算不足且 Zen 免费通道未成功时的本地降级报告（不调用计费 LLM）。"""
    level = "ERROR" if (digest.min_priority is not None and digest.min_priority <= 2) else "WARNING"
    return (
        f"SEVERITY: {level}\n\n"
        f"今日回退通道 LLM token 预算已用尽（已用 {used_tokens} / 预算 {budget}），"
        "且首选 Zen 免费通道未成功，本轮未调用回退 LLM，已降级为本地日志摘要。\n"
        "如需恢复智能分析，请等待次日额度重置或调高 DAILY_TOKEN_BUDGET。\n\n"
        f"{digest.text}"
    )


def _today_start_utc() -> datetime:
    return datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )


def _estimate_llm_tokens(digest_text: str) -> int:
    """保守估算单次调用 token：字符数按 1:1 计，并加上输出上限与提示词开销。"""
    return len(digest_text) + 500 + max(0, settings.llm_max_tokens)


async def _get_today_llm_tokens(session) -> int:
    """今日已消耗的计费通道 token；Zen 免费通道的成功记录不计入预算。"""
    result = await session.execute(
        select(func.coalesce(func.sum(AnalysisRecord.llm_tokens_used), 0)).where(
            AnalysisRecord.created_at >= _today_start_utc(),
            or_(AnalysisRecord.llm_provider.is_(None), AnalysisRecord.llm_provider != "zen-free"),
        )
    )
    return int(result.scalar() or 0)


async def _inspect_node(node_id: str, agent_url: str):
    """分析单个节点的未处理日志。每个节点独立 session，供 asyncio.gather 并行调用。"""
    async with AsyncSessionLocal() as session:
        unanalyzed = (await session.execute(
            select(LogBatch).where(
                LogBatch.node_id == node_id,
                LogBatch.analyzed == False
            )
        )).scalars().all()

        if not unanalyzed:
            logger.info(f"[Scheduler] Node {node_id}: no new logs to analyze, skipping")
            return

        batch_ids = [b.batch_id for b in unanalyzed]
        entries = (await session.execute(
            select(LogEntry).where(LogEntry.batch_id.in_(batch_ids))
        )).scalars().all()

        if not entries:
            for batch in unanalyzed:
                batch.analyzed = True
            await session.commit()
            return

        digest = build_log_digest(
            entries,
            max_chars=settings.max_prompt_log_chars,
            frequency_threshold=settings.frequency_alert_threshold,
        )
        logger.info(
            f"[Scheduler] Node {node_id}: {digest.total_entries} logs -> {digest.total_groups} templates "
            f"(alert={digest.alert_entries}/{digest.alert_groups}, "
            f"unknown={digest.unknown_entries}/{digest.unknown_groups}, "
            f"routine={digest.routine_entries}/{digest.routine_groups}, "
            f"freq_groups={digest.frequency_groups}, "
            f"digest_chars={len(digest.text)}, truncated={digest.truncated})"
        )

        if not digest.needs_llm:
            logger.info(
                f"[Scheduler] All {len(entries)} logs for Node {node_id} are routine. "
                "Skipping LLM analysis."
            )
            final_state = {
                "iterations": 0,
                "tokens_used": 0,
                "final_report": "SEVERITY: INFO\nNo anomalies detected. All logs are routine background tasks or expected statuses.",
                "severity": "INFO"
            }
        else:
            final_state = None
            used_tokens = 0
            allow_fallback = True
            if settings.daily_token_budget and settings.daily_token_budget > 0:
                used_tokens = await _get_today_llm_tokens(session)
                remaining = settings.daily_token_budget - used_tokens
                estimate = _estimate_llm_tokens(digest.text)
                if remaining < estimate:
                    allow_fallback = False
                    logger.warning(
                        f"[Scheduler] Daily fallback token budget low for Node {node_id}: "
                        f"used={used_tokens}, budget={settings.daily_token_budget}, estimated={estimate}; "
                        "fallback disabled, Zen free still allowed"
                    )
            state = {
                "logs": digest.text,
                "node_id": node_id,
                "agent_url": agent_url,
                "iterations": 0,
                "messages": [],
                "final_report": "",
                "severity": "",
                "providers": [],
                "provider_tokens": {},
                "session_seed": str(uuid.uuid4()),
                "allow_fallback": allow_fallback,
            }
            try:
                final_state = await analyzer.ainvoke(state)
            except Exception as e:
                if not allow_fallback:
                    # 首选 Zen 免费通道失败，回退又被预算禁用：本地降级并标记已分析，避免死循环重试
                    logger.warning(
                        f"[Scheduler] Zen free unavailable and fallback blocked by budget for Node {node_id}, "
                        f"degrading locally: {e}"
                    )
                    final_state = {
                        "iterations": 0,
                        "tokens_used": 0,
                        "final_report": build_budget_report(
                            digest, used_tokens, settings.daily_token_budget
                        ),
                        "severity": (
                            "ERROR"
                            if digest.min_priority is not None and digest.min_priority <= 2
                            else "WARNING"
                        ),
                        "providers": ["local"],
                        "provider_tokens": {},
                    }
                else:
                    # 单节点 LLM 失败只跳过该节点；日志批次保持未分析，下一轮重试。
                    logger.error(
                        f"[Scheduler] LLM analysis failed for Node {node_id}, "
                        f"keeping its log batches unanalyzed for retry: {e}",
                        exc_info=True,
                    )
                    return

        report, severity = normalize_report(
            final_state.get("final_report"), final_state.get("severity"), node_id
        )

        analysis_id = str(uuid.uuid4())
        providers = final_state.get("providers") or []
        llm_provider = ",".join(sorted(str(p) for p in providers)) if providers else "local"
        record = AnalysisRecord(
            id=analysis_id,
            node_id=node_id,
            severity=severity,
            report=report,
            tool_calls_count=final_state.get("iterations", 0),
            llm_tokens_used=final_state.get("tokens_used", 0),
            llm_provider=llm_provider,
            alert_sent=False
        )

        if severity in ["ERROR", "CRITICAL"]:
            # 冷却检查基于 DB 最近告警记录（持久化，重启不丢）
            cooldown_start = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=alert_manager.cooldown_minutes)
            recent_alert = (await session.execute(
                select(AnalysisRecord).where(
                    AnalysisRecord.node_id == node_id,
                    AnalysisRecord.alert_sent == True,
                    AnalysisRecord.created_at >= cooldown_start
                ).limit(1)
            )).scalars().first()
            if not recent_alert:
                await asyncio.to_thread(alert_manager.send_alert, node_id, report, severity)
                record.alert_sent = True

        session.add(record)

        for batch in unanalyzed:
            batch.analyzed = True
            batch.analysis_id = analysis_id

        await session.commit()

async def periodic_inspection():
    while True:
        await asyncio.sleep(settings.inspect_interval_sec)
        try:
            async with AsyncSessionLocal() as session:
                result = await session.execute(select(Node))
                nodes = result.scalars().all()

            # 并行分析各节点（每节点独立 session）；单节点失败只记日志，不影响其他节点
            active_nodes = [node for node in nodes if node.agent_url]
            if not nodes:
                logger.warning("[Scheduler] No nodes registered, skipping inspection")
            for node in nodes:
                if not node.agent_url:
                    logger.warning(f"[Scheduler] Node {node.id} has no agent_url, skipping analysis.")
            if active_nodes:
                outcomes = await asyncio.gather(
                    *(_inspect_node(node.id, node.agent_url) for node in active_nodes),
                    return_exceptions=True,
                )
                for node, outcome in zip(active_nodes, outcomes):
                    if isinstance(outcome, BaseException):
                        # 日志批次保持未分析，下一轮巡检会重试。
                        logger.error(
                            f"[Scheduler] Node {node.id} inspection failed, "
                            f"batches kept unanalyzed for retry: {outcome}",
                            exc_info=outcome,
                        )
        except Exception as e:
            logger.error(f"[Scheduler] Error during inspection: {e}", exc_info=True)

async def cleanup_old_data():
    while True:
        await asyncio.sleep(86400) # 24 hours
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
            async with AsyncSessionLocal() as session:
                await session.execute(
                    delete(LogEntry).where(LogEntry.received_at < cutoff)
                )
                await session.execute(
                    delete(LogBatch).where(LogBatch.received_at < cutoff, LogBatch.analyzed == True)
                )
                await session.commit()
                logger.info(f"[Scheduler] Cleanup completed. Removed logs older than {cutoff}")

                # WAL checkpoint：合并 WAL 回主库，避免 -wal 文件无限增长
                try:
                    await session.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
                except Exception as e:
                    logger.warning(f"[Scheduler] wal_checkpoint failed: {e}")

            # 每周日执行 VACUUM，回收删除释放的磁盘空间（SQLite 删除后文件不会自动缩小）
            if datetime.now(timezone.utc).weekday() == 6:
                try:
                    async with AsyncSessionLocal() as session:
                        await session.execute(text("VACUUM"))
                    logger.info("[Scheduler] VACUUM completed")
                except Exception as e:
                    logger.error(f"[Scheduler] VACUUM failed: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"[Scheduler] Error during cleanup: {e}", exc_info=True)

async def generate_daily_report():
    try:
        local_now = datetime.now().astimezone()
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        end_local = start_local + timedelta(days=1, microseconds=-1)
        start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)

        async with AsyncSessionLocal() as session:
            # Nodes
            nodes_result = await session.execute(select(Node))
            nodes = nodes_result.scalars().all()
            
            # Analysis Records
            analysis_result = await session.execute(
                select(AnalysisRecord).where(
                    AnalysisRecord.created_at >= start_utc,
                    AnalysisRecord.created_at <= end_utc
                )
            )
            records = analysis_result.scalars().all()
            
            # Audit Logs
            audit_result = await session.execute(
                select(AuditLog).where(
                    AuditLog.timestamp >= start_utc,
                    AuditLog.timestamp <= end_utc
                )
            )
            audit_logs = audit_result.scalars().all()

            # Aggregate analysis
            severity_counts_per_node = {}
            total_tokens = 0
            total_llm_calls = 0
            for r in records:
                node_id = r.node_id
                if node_id not in severity_counts_per_node:
                    severity_counts_per_node[node_id] = {}
                severity_counts_per_node[node_id][r.severity] = severity_counts_per_node[node_id].get(r.severity, 0) + 1
                total_tokens += (r.llm_tokens_used or 0)
                total_llm_calls += (r.tool_calls_count or 0)
                
            # Aggregate audit
            api_calls = len(audit_logs)
            success_calls = sum(1 for a in audit_logs if a.result_status and a.result_status.lower() == "success")
            failed_calls = api_calls - success_calls

            date_str = start_local.strftime("%Y-%m-%d")

            # 生成图表
            from services.report_chart import generate_charts
            charts = generate_charts(severity_counts_per_node, api_calls, success_calls, failed_calls)

            # 构造 HTML 邮件正文
            node_rows = "".join(
                f"""<tr style="border-bottom:1px solid #e0e0e0;">
<td style="padding:6px 10px;font-size:13px;">{n.id}</td>
<td style="padding:6px 10px;font-size:13px;">{n.hostname}</td>
<td style="padding:6px 10px;font-size:13px;color:{'#4caf50' if n.is_online else '#f44336'};font-weight:bold;">{'在线' if n.is_online else '离线'}</td>
<td style="padding:6px 10px;font-size:13px;">{n.agent_version}</td>
<td style="padding:6px 10px;font-size:13px;">{n.last_heartbeat or '-'}</td>
</tr>"""
                for n in nodes
            ) if nodes else "<tr><td colspan='5' style='padding:12px;color:#999;text-align:center;'>无节点</td></tr>"

            # 严重程度 HTML 汇总
            sev_items = []
            for node_id, counts in severity_counts_per_node.items():
                badges = "".join(
                    f"""<span style="display:inline-block;padding:1px 8px;margin:1px 2px;border-radius:3px;
font-size:12px;color:#fff;background:{SEVERITY_COLORS.get(k, '#999')};">{k}: {v}次</span>"""
                    for k, v in sorted(counts.items(), key=lambda x: list(SEVERITY_ORDER).index(x[0]) if x[0] in SEVERITY_ORDER else 99)
                )
                sev_items.append(f"<div style='margin:4px 0;'><b>节点 [{node_id}]:</b> {badges}</div>")
            sev_html = "".join(sev_items) if sev_items else "<div style='color:#999;'>无记录</div>"

            # 图表嵌入 HTML
            charts_html = ""
            if "chart_severity" in charts:
                charts_html += f"""<div style="text-align:center;margin:15px 0;">
<img src="cid:chart_severity" style="max-width:100%;height:auto;border:1px solid #e0e0e0;border-radius:4px;">
</div>"""
            if "chart_api" in charts:
                charts_html += f"""<div style="text-align:center;margin:15px 0;">
<img src="cid:chart_api" style="max-width:100%;height:auto;border:1px solid #e0e0e0;border-radius:4px;">
</div>"""

            html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:'Noto Sans CJK SC','Microsoft YaHei',sans-serif;color:#333;max-width:720px;margin:0 auto;padding:20px;">

<h2 style="color:#1565c0;border-bottom:2px solid #1565c0;padding-bottom:8px;">PVE AIOps 每日运行状态汇报 ({date_str})</h2>

<h3 style="color:#37474f;margin-top:20px;">1. PVE 节点状态</h3>
<table style="border-collapse:collapse;width:100%;margin:8px 0;border-radius:4px;overflow:hidden;">
<thead>
<tr style="background:#1565c0;color:#fff;">
<th style="padding:6px 10px;text-align:left;font-size:13px;">节点</th>
<th style="padding:6px 10px;text-align:left;font-size:13px;">主机名</th>
<th style="padding:6px 10px;text-align:left;font-size:13px;">状态</th>
<th style="padding:6px 10px;text-align:left;font-size:13px;">版本</th>
<th style="padding:6px 10px;text-align:left;font-size:13px;">上次心跳</th>
</tr>
</thead>
<tbody>
{node_rows}
</tbody>
</table>

<h3 style="color:#37474f;margin-top:25px;">2. 日志分析汇总</h3>
<div style="background:#f5f5f5;padding:12px 16px;border-radius:4px;margin:8px 0;">
<div style="margin:4px 0;font-size:14px;">总分析次数: <b>{len(records)}</b></div>
<div style="margin:4px 0;font-size:14px;">严重程度分布:</div>
{sev_html}
</div>

{charts_html}

<h3 style="color:#37474f;margin-top:25px;">3. 资源与调用消耗</h3>
<table style="border-collapse:collapse;width:100%;margin:8px 0;font-size:14px;">
<tr><td style="padding:4px 12px;color:#666;width:180px;">LLM API 调用次数</td><td style="padding:4px 12px;font-weight:bold;">{total_llm_calls}</td></tr>
<tr><td style="padding:4px 12px;color:#666;">分析工具调用</td><td style="padding:4px 12px;font-weight:bold;">{api_calls} (成功: {success_calls}, 失败: {failed_calls})</td></tr>
<tr><td style="padding:4px 12px;color:#666;">消耗总 Token 数</td><td style="padding:4px 12px;font-weight:bold;">{total_tokens:,}</td></tr>
</table>

<div style="margin-top:25px;padding-top:12px;border-top:1px solid #e0e0e0;color:#999;font-size:12px;text-align:center;">
本邮件由 PVE AIOps Controller 自动生成。
</div>
</body>
</html>"""

            from services.email_service import send_html_email
            await asyncio.to_thread(
                send_html_email,
                f"[PVE AIOps] 每日运行状态汇报 ({date_str})",
                html_body,
                images=charts if charts else None,
            )
            logger.info(f"[Scheduler] Daily report generated and sent for {date_str}")
    except Exception as e:
        logger.error(f"[Scheduler] Error generating daily report: {e}", exc_info=True)

async def daily_report_loop():
    while True:
        try:
            local_now = datetime.now().astimezone()
            target = local_now.replace(hour=8, minute=40, second=0, microsecond=0)
            if local_now >= target:
                target += timedelta(days=1)
            
            sleep_seconds = (target - local_now).total_seconds()
            logger.info(f"[Scheduler] Daily report loop sleeping for {sleep_seconds} seconds until {target}")
            await asyncio.sleep(sleep_seconds)
            
            await generate_daily_report()
        except Exception as e:
            logger.error(f"[Scheduler] Error in daily_report_loop: {e}", exc_info=True)
            await asyncio.sleep(60)
