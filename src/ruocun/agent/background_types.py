"""定义后台执行、等待和结果交付共用的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Literal, TypedDict, get_args

_Settled = Literal["completed", "failed", "canceled"]
_Recovery = Literal["interrupted", "unknown"]
_SETTLED = frozenset(get_args(_Settled))

ExecutionStatus = Literal["launching", "running", "canceling", _Settled, _Recovery]
EventType = Literal["started", "progress", _Settled, "message", _Recovery]


@dataclass(frozen=True)
class ExecutionSnapshot:
    taskId: str
    runId: str
    kind: Literal["agent", "fork", "shell", "monitor"]
    background: bool
    description: str
    status: ExecutionStatus
    result: str | None = None
    recovery: str | None = None
    runnerDir: str | None = None
    progress: str | None = None

    def _projection(self) -> dict[str, Any]:
        # 执行快照的契约字段均为不可变标量，只按声明顺序投影。
        return {field.name: getattr(self, field.name) for field in fields(self)}


@dataclass(frozen=True)
class ExecutionEvent:
    type: EventType
    snapshot: ExecutionSnapshot
    message: str | None = None
    requiresAttention: bool = False
    eventId: str | None = None


@dataclass(frozen=True)
class BackgroundEvent:
    sessionId: str
    eventId: str
    seq: int
    type: EventType
    snapshot: ExecutionSnapshot
    message: str | None = None
    requiresAttention: bool = False


class WaitRequest(TypedDict):
    ids: list[str]
    mode: Literal["any", "all"]


@dataclass(frozen=True)
class WaitTarget:
    taskId: str
    runId: str


@dataclass(frozen=True)
class WaitHandle:
    waitId: str
    sessionId: str
    targets: tuple[WaitTarget, ...]
    mode: Literal["any", "all"]
    observedSeq: int


def isTerminal(status: str) -> bool:
    return status in _SETTLED or status == "interrupted"
