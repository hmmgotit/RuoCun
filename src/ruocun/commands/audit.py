"""根据会话和审计类别读取记录，再汇总并脱敏展示。"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from ..memory.memory_audit import (
    formatMemoryReport,
    formatReflectReport,
    summarizeMemoryTrace,
    summarizeReflectTrace,
)
from ..permissions.perm_audit import formatPermReport, summarizePermTrace
from ..session.cache_audit import formatCacheReport
from ..skills.skill_audit import (
    formatSkillReport,
    summarizeSkillTrace,
)
from ..tools.tool_audit import formatToolReport, summarizeToolTrace

_FILES = {
    "memory": "memory-trace.jsonl", "tools": "tool-trace.jsonl", "perms": "perm-trace.jsonl",
    "cache": "cache.jsonl", "skills": "skill-trace.jsonl",
}
_decode = json.JSONDecoder().decode


def _read(directory: Path, name: str) -> Iterator[Any]:
    try:
        file = (directory / name).resolve()
        if file.parent != directory:
            return
        # 先确认读取成功。只保留原始字节，逐行解码，避免同时复制全文与每行文本。
        with file.open("rb", buffering=0) as source:
            lines = io.BytesIO(source.read())
    except OSError:
        return
    for line in lines:
        try:
            event = _decode(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _finish_read(events: Iterator[Any]) -> None:
    """字段校验失败后，仍按正常汇总的调用深度查完 JSON，保留文件解析错误的优先级。"""
    for _ in events:
        pass


def _memory_reports(events: Iterable[Any]) -> tuple[str, str]:
    snapshot = list(events)
    return formatMemoryReport(summarizeMemoryTrace(snapshot)), formatReflectReport(summarizeReflectTrace(snapshot))


def auditCommand(args: Sequence[str], *, sessionsRoot: Path, currentId: str,
                 redact: Callable[[str], str]) -> str:
    if not args or args[0] not in {"all", "reflect"} and args[0] not in _FILES:
        return f"用法：/audit <memory|reflect|tools|perms|cache|skills|all> [会话 ID]\n省略 ID 时查看当前会话 {currentId}。"
    identity = args[1] if len(args) > 1 else currentId
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identity):
        return "无效会话ID，未读取其它目录。"
    resolved = (sessionsRoot / identity).resolve()
    if resolved.parent != sessionsRoot.resolve():
        return "无效会话路径，未读取其它目录。"
    selected = args[0]
    sections: list[str] = []
    for category in _FILES if selected == "all" else (selected,):
        events = _read(resolved, _FILES["memory" if category == "reflect" else category])
        try:
            if category == "memory" and selected == "all":
                sections.extend(_memory_reports(events))
            elif category == "memory":
                sections.append(formatMemoryReport(summarizeMemoryTrace(events)))
            elif category == "reflect":
                sections.append(formatReflectReport(summarizeReflectTrace(events)))
            elif category == "tools":
                sections.append(formatToolReport(summarizeToolTrace(events)))
            elif category == "perms":
                sections.append(formatPermReport(summarizePermTrace(events)))
            elif category == "cache":
                sections.append(formatCacheReport(events))
            else:
                sections.append(formatSkillReport(summarizeSkillTrace(events)))
        except Exception:
            _finish_read(events)
            raise
    return redact(f"审计 · 会话 {identity} · 目录 {sessionsRoot / identity}\n" + "\n\n".join(sections))
