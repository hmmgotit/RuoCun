"""定义审批请求、审批结果和提供审批能力的接口。"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Awaitable, Callable, Literal, NotRequired, TypedDict

ApprovalDecision = Literal["once", "session", "always", "deny"]
GateDecision = Literal["allow", "ask", "deny"]


class ApprovalRequest(TypedDict):
    id: str
    toolName: str
    capability: str
    summary: str
    executionCwd: NotRequired[str]
    argsJson: NotRequired[str]
    sensitive: NotRequired[bool]
    dangerous: NotRequired[bool]
    noPersist: NotRequired[bool]
    onceOnly: NotRequired[bool]
    approvalScope: NotRequired[str | None]


currentApproval: ContextVar[Callable[[], bool] | None] = ContextVar("current_approval", default=None)


def approvalChanged() -> bool:
    check = currentApproval.get()
    return check is not None and not check()


class BatchDecisions(dict[str, bool]):
    """批准结果保持布尔映射，工具返回可携带每次拒绝的独立原因。"""

    def __init__(self) -> None:
        super().__init__()
        self.reasons: dict[str, str] = {}
        self.checks: dict[str, Callable[[], bool]] = {}


ApprovalPrompt = Callable[[list[ApprovalRequest]], Awaitable[dict[str, ApprovalDecision]]]
