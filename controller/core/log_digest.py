"""把一批日志压缩成给 LLM 的摘要文本。

目标：
1. 模板归并：时间、IP、ID、数字等变量归一后按 (unit, priority, template) 聚合，
   开机重启这类重复日志从数千条压缩成数十个模板；
2. 分级：告警（priority <= 4）、未知模板、高频常规模板需要 LLM；
   其余已知常规日志只保留折叠统计，不再逐条外发；
3. 硬上限：无论输入多大，输出文本严格不超过 max_chars。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.log_filter import log_filter

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_HEX_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{8,}\b")
_NUM_RE = re.compile(r"\d+")
_WS_RE = re.compile(r"\s+")

_MAX_TEMPLATE_CHARS = 300
_MAX_SAMPLE_CHARS = 220


def normalize_template(message: str) -> str:
    """把日志正文中的可变字段归一，作为模板归并的 key。"""
    if not message:
        return "(empty)"
    text = _WS_RE.sub(" ", message).strip()
    text = _UUID_RE.sub("<uuid>", text)
    text = _IP_RE.sub("<ip>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("#", text)
    return text[:_MAX_TEMPLATE_CHARS]


@dataclass
class DigestResult:
    text: str
    total_entries: int = 0
    total_groups: int = 0
    alert_groups: int = 0
    alert_entries: int = 0
    unknown_groups: int = 0
    unknown_entries: int = 0
    routine_groups: int = 0
    routine_entries: int = 0
    frequency_groups: int = 0
    min_priority: Optional[int] = None
    truncated: bool = False

    @property
    def needs_llm(self) -> bool:
        """告警、未知模板、高频常规模板任一出现才升级给 LLM。"""
        return bool(self.alert_entries or self.unknown_entries or self.frequency_groups)


class _Group:
    __slots__ = (
        "unit", "priority", "template", "count", "sample",
        "first_ts", "last_ts", "category", "frequency",
    )

    def __init__(self, unit: str, priority: int, template: str, sample: str,
                 timestamp: str, category: str):
        self.unit = unit
        self.priority = priority
        self.template = template
        self.sample = sample
        self.count = 1
        self.first_ts = timestamp
        self.last_ts = timestamp
        self.category = category
        self.frequency = False


def _clean_sample(message: str) -> str:
    text = _WS_RE.sub(" ", message or "").strip()
    if len(text) > _MAX_SAMPLE_CHARS:
        text = text[: _MAX_SAMPLE_CHARS - 3] + "..."
    return text


def build_log_digest(
    entries: List[Any],
    max_chars: int = 12000,
    frequency_threshold: int = 200,
) -> DigestResult:
    """聚合日志并生成严格不超过 max_chars 的摘要文本。"""
    groups: Dict[Tuple[str, int, str], _Group] = {}

    for entry in entries:
        priority = log_filter.priority_of(entry)
        unit = str(getattr(entry, "unit", "") or "unknown")
        message = str(getattr(entry, "message", "") or "")
        template = normalize_template(message)
        key = (unit, priority, template)

        group = groups.get(key)
        if group is None:
            if log_filter.is_always_benign_message(message):
                category = "routine"
            elif log_filter.is_alert_priority(priority):
                category = "alert"
            elif log_filter.is_benign_message(message):
                category = "routine"
            else:
                category = "unknown"
            group = _Group(
                unit=unit,
                priority=priority,
                template=template,
                sample=message,
                timestamp=str(getattr(entry, "timestamp", "") or ""),
                category=category,
            )
            groups[key] = group
        else:
            group.count += 1
            ts = str(getattr(entry, "timestamp", "") or "")
            if ts:
                if not group.first_ts or ts < group.first_ts:
                    group.first_ts = ts
                if not group.last_ts or ts > group.last_ts:
                    group.last_ts = ts

    if frequency_threshold and frequency_threshold > 0:
        for group in groups.values():
            if group.category == "routine" and group.count >= frequency_threshold:
                group.frequency = True

    result = DigestResult(text="", total_entries=len(entries), total_groups=len(groups))
    for group in groups.values():
        if group.category == "alert":
            if result.min_priority is None or group.priority < result.min_priority:
                result.min_priority = group.priority
            result.alert_groups += 1
            result.alert_entries += group.count
        elif group.category == "unknown":
            result.unknown_groups += 1
            result.unknown_entries += group.count
        else:
            result.routine_groups += 1
            result.routine_entries += group.count
            if group.frequency:
                result.frequency_groups += 1

    limit = max(int(max_chars), 64)
    header = (
        f"日志摘要：共 {result.total_entries} 条，归并为 {result.total_groups} 个模板"
        f"（告警 {result.alert_entries} 条/{result.alert_groups} 模板，"
        f"未知 {result.unknown_entries} 条/{result.unknown_groups} 模板，"
        f"常规 {result.routine_entries} 条/{result.routine_groups} 模板）。"
    )

    # 需要 LLM 关注的明细：告警优先，其次未知模板，再次高频常规模板
    detail_groups = [
        g for g in groups.values()
        if g.category in ("alert", "unknown") or g.frequency
    ]
    category_rank = {"alert": 0, "unknown": 1, "routine": 2}
    detail_groups.sort(
        key=lambda g: (
            category_rank[g.category],
            0 if g.frequency else 1,
            g.priority,
            -g.count,
            g.unit,
            g.template,
        )
    )

    lines: List[str] = [header]
    used = len(header) + 1
    omitted_groups = 0
    omitted_entries = 0

    def _label(group: _Group) -> str:
        if group.category == "unknown":
            return "[未知] "
        if group.category == "routine" and group.frequency:
            return "[高频常规] "
        return ""

    for group in detail_groups:
        line = f"- [x{group.count}] {_label(group)}<{group.priority}> {group.unit}: {_clean_sample(group.sample)}"
        if used + len(line) + 1 <= limit:
            lines.append(line)
            used += len(line) + 1
        else:
            omitted_groups += 1
            omitted_entries += group.count

    routine_folded = sum(
        g.count for g in groups.values()
        if g.category == "routine" and not g.frequency
    )
    routine_folded_groups = sum(
        1 for g in groups.values() if g.category == "routine" and not g.frequency
    )
    if routine_folded_groups:
        summary = f"- 常规日志已折叠：{routine_folded} 条 / {routine_folded_groups} 个已知常规模板未逐条列出。"
        if used + len(summary) + 1 <= limit:
            lines.append(summary)
            used += len(summary) + 1
        else:
            omitted_groups += routine_folded_groups
            omitted_entries += routine_folded

    if omitted_groups:
        marker = f"...[已省略 {omitted_groups} 个模板 / {omitted_entries} 条日志]"
        if used + len(marker) + 1 <= limit:
            lines.append(marker)
        elif lines:
            # 给标记腾位置：只截掉上一条明细行尾
            lines.pop()
            lines.append(marker[: max(1, limit - 1)])
        result.truncated = True

    text = "\n".join(lines)
    if len(text) > limit:
        text = text[: max(0, limit - 3)] + "..."
        result.truncated = True
    result.text = text
    return result
