"""显示带稳定定位的工作区历史原文。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, TypeAlias, Union

from .project_projection import mark_history

if TYPE_CHECKING:
    from .history_search import HistoryHit
    from .history_store import HistoryExcerpt

HistoryDisplay: TypeAlias = Union["HistoryHit", "HistoryExcerpt"]

_REFERENCE = re.compile(r"hr-[0-9a-f]{64}\.[A-Za-z0-9_-]+\.[0-9a-f]{32}")


def is_history_reference(value: str) -> bool:
    return _REFERENCE.fullmatch(value) is not None


def _focus(text: str, query: str) -> int:
    terms = sorted(re.findall(r"[\w.:-]{2,}", query), key=len, reverse=True)
    for term in dict.fromkeys([query, *terms]):
        match = re.search(re.escape(term), text, flags=re.IGNORECASE) if term else None
        if match:
            return match.start()
    return 0


def render_history(hit: HistoryDisplay, *, max_chars: int = 6000, protected: bool = True,
                   query: str = "", anchor: int | None = None) -> str:
    start, end = hit.start, hit.end
    prefix = (f"[历史原文] 工作区 {hit.workspace} · 会话 {hit.session_id} · 消息 {hit.message_id}"
              f" · 角色 {hit.role}\n引用 {hit.ref}\n")
    if hit.superseded_by:
        prefix += f"历史讨论，已被 {hit.superseded_by} 取代。\n"

    def render(count: int, focus: int = 0) -> str:
        label = f"字符 [{start}, {end})"
        offset = 0
        if count < len(hit.text):
            offset = min(max(0, focus - count // 3), len(hit.text) - count)
            label += f" · 显示 [{start + offset}, {start + offset + count})"
        body = f"{prefix}{label}\n{hit.text[offset:offset + count]}"
        return mark_history(hit.ref, body, superseded_by=hit.superseded_by) if protected else body

    if len(hit.text) + len(prefix) <= max_chars:
        body = render(len(hit.text))
        if len(body) <= max_chars:
            return body
    count = max_chars - len(render(0))
    focus = _focus(hit.text, query) if anchor is None else anchor - start
    while count > 0:
        body = render(count, focus)
        if len(body) <= max_chars:
            return body
        count -= len(body) - max_chars
    return ""


def render_history_hits(hits: Sequence[HistoryDisplay], *, max_chars: int = 6000, protected: bool = True,
                        query: str = "") -> str:
    parts = []
    remaining = max_chars
    for index, hit in enumerate(hits):
        share = min(remaining, max(1200, remaining // (len(hits) - index)))
        body = render_history(hit, max_chars=share, protected=protected, query=query)
        if body:
            parts.append(body)
            remaining -= len(body) + 2
    return "\n\n".join(parts)
