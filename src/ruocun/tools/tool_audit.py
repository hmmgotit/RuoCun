"""在工具执行后尝试写入脱敏的逐行 JSON 记录。审计记录用于观察与汇总，写入失败不会影响已执行的工具结果。"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict

from ..permissions.secrets import redactSecrets
from ..trace import append_trace, audit_file, timestamp_ms
from ..utf16 import utf16_length, utf16_slice


class ToolTraceEvent(TypedDict):
    kind: Literal["call"]
    ts: int
    name: str
    cap: str
    ok: bool
    durationMs: int | float
    args: str
    sessionId: NotRequired[str]
    taskId: NotRequired[str]
    runId: NotRequired[str]
    toolCallId: NotRequired[str]


class ToolStat(TypedDict):
    name: str
    calls: int
    errors: int
    errorRate: float
    avgMs: float
    maxMs: int | float
    totalMs: int | float


class ToolAuditSink(Protocol):
    def call(self, name: str, cap: str, ok: bool, durationMs: int | float, args: str, *,
             metadata: Mapping[str, str] | None = None) -> None: ...


class _Sink:
    def __init__(self, file: Path | None, redact: Callable[[str], str] | None) -> None:
        self.file, self.redact = file, redact

    def _safe(self, text: str) -> str:
        return redactSecrets(self.redact(text) if self.redact is not None else text)

    def call(self, name: str, cap: str, ok: bool, durationMs: int | float, args: str, *,
             metadata: Mapping[str, str] | None = None) -> None:
        if self.file is None:
            return
        # 跟踪路径不可用或脱敏失败时放弃这条记录。工具已执行，不能重放。
        with suppress(Exception):
            # 对完整参数脱敏之后，再按 UTF-16 代码单元截取预览。
            # 先截取可能只留下凭据的前缀，导致脱敏规则漏掉它。
            preview = utf16_slice(self._safe(args), 120)
            event = {"kind": "call", "ts": timestamp_ms(), "name": self._safe(name),
                     "cap": self._safe(cap), "ok": ok, "durationMs": durationMs, "args": preview}
            if metadata is not None:
                for key in ("sessionId", "taskId", "runId", "toolCallId"):
                    if key in metadata:
                        event[key] = self._safe(metadata[key])
            append_trace(self.file, event)


def createToolAuditSink(sessionDir: str | Path, env: Mapping[str, str] | None = None, *,
                        redact: Callable[[str], str] | None = None) -> ToolAuditSink:
    return _Sink(audit_file(sessionDir, env, "tool"), redact)


def summarizeToolTrace(events: Iterable[Mapping[str, object]]) -> list[ToolStat]:
    groups: dict[str, ToolStat] = {}
    for event in events:
        name, duration = event.get("name"), event.get("durationMs")
        if (event.get("kind") != "call" or not isinstance(name, str)
                or (type(duration) is not int and type(duration) is not float)
                or not math.isfinite(duration)):
            continue
        if name not in groups:
            groups[name] = {"name": name, "calls": 0, "errors": 0, "errorRate": 0.,
                            "avgMs": 0., "maxMs": 0, "totalMs": 0}
        stat = groups[name]
        stat["calls"] += 1
        stat["errors"] += not bool(event.get("ok"))
        stat["totalMs"] += duration
        stat["maxMs"] = max(stat["maxMs"], duration)
    for stat in groups.values():
        stat["errorRate"] = stat["errors"] / stat["calls"]
        stat["avgMs"] = stat["totalMs"] / stat["calls"]
    return sorted(groups.values(), key=lambda stat: (-stat["errorRate"], -stat["calls"]))


def formatToolReport(stats: Iterable[ToolStat]) -> str:
    rows = []
    for stat in stats:
        name = stat["name"]
        name += " " * max(0, 18 - utf16_length(name))
        rate = str(math.floor(stat["errorRate"] * 100 + .5)).rjust(3)
        avg = math.floor(stat["avgMs"] + .5)
        peak = f"{stat['maxMs']:g}"
        rows.append(f"  {name} 调用 {stat['calls']:4} · 错误率 {rate}% · 均 {avg}ms · 峰 {peak}ms")
    return "\n".join(["工具调用审计(错误率高在前):", *rows]) if rows else "暂无工具调用记录。"
