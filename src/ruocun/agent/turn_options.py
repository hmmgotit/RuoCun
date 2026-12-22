"""按职责定义单个模型回合所需的配置与回调。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..client.types import ChatMessage, StreamChatOptions, StreamDelta
from ..tools.execute import Approval, ToolObserver
from ..tools.tool_batch import Authorize, BatchAuthorize, CallScope

if TYPE_CHECKING:
    from ..permissions.runtime import PermissionRuntime
    from ..tools.types import ToolContext


def bind_tool_permissions(ctx: ToolContext, permit: PermissionRuntime, *, plan_only: bool = False) -> None:
    """主代理和子代理各自绑定自己的授权者。子代理不能继承父级的文件和 Shell 授权。"""
    ctx.setMode = None if plan_only else permit.setMode
    ctx.planExitMode = permit.planExitMode
    ctx.approveExternalRead = permit.approveExternalRead
    ctx.approveExternalWrite = permit.approveExternalWrite
    ctx.onFileWritten = permit.recordFileWrite
    ctx.getShellPlan = permit.getShellPlan
    ctx.getLinuxShellPlan = permit.getLinuxShellPlan
    ctx.protectedSettings = permit.protectedSettings
    ctx.authorizeSandboxShell = permit.authorizeSandboxShell
    ctx.shellTask = permit.shellTask
    ctx.hostRetry = permit.hostRetry


@dataclass(frozen=True, kw_only=True)
class ToolAuthorization:
    """选择单次授权或整批授权，并提供工具派发所需的权限状态。"""

    approve: Approval | None = None
    authorize: Authorize | None = None
    authorize_batch: BatchAuthorize | None = None
    call_scope: CallScope | None = None
    permission_mode: Callable[[], str] | None = None

    @classmethod
    def for_run(cls, ctx: ToolContext, permit: PermissionRuntime, *, cwd: Path | None = None) -> ToolAuthorization:
        # 工具可能在运行中切换工作树，每次审批时读取实际路径。
        return cls(
            authorize_batch=lambda calls: permit.authorizeBatch(
                calls, executionCwd=Path(ctx.cwd or cwd or ctx.executionRoot), workspaceRoot=Path(ctx.executionRoot)),
            call_scope=permit.callScope, permission_mode=permit.getMode,
        )

    def __post_init__(self) -> None:
        if self.authorize_batch is not None:
            if self.approve is not None or self.authorize is not None:
                raise ValueError("工具授权必须选择单次或整批模式。")
        elif self.approve is None:
            raise ValueError("单次授权必须提供确认回调。")


@dataclass(frozen=True, kw_only=True)
class TurnEvents:
    """流式输出、消息保存和工具结果的回调。"""

    on_delta: Callable[[StreamDelta], None] | None = None
    accepts_delta: Callable[[], bool] | None = None
    prepare_assistant: Callable[[ChatMessage], None] | None = None
    prepare_tool: Callable[[ChatMessage], None] | None = None
    on_assistant_saved: Callable[[ChatMessage], None] | None = None
    on_tool_message: Callable[[ChatMessage, ChatMessage], None] | None = None
    on_tool_result: Callable[[str, str], None] | None = None
    on_tool_status: ToolObserver | None = None
    notice: Callable[[str], None] | None = None
    on_generation: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    human_input_id: Callable[[], str] | None = None
    recovery_notice: Callable[[str], None] | None = None
    on_tool_batch_saved: Callable[[int, list[str]], Awaitable[None]] | None = None


@dataclass(frozen=True, kw_only=True)
class ContextHooks:
    """发送请求前的上下文检查与上下文压缩。"""

    request_preflight: Callable[[StreamChatOptions], Awaitable[StreamChatOptions]] | None = None
    compact: Callable[[], Awaitable[Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class TurnPolicy:
    """本轮的运行限制与模型输出设置。"""

    max_turns: float = float("inf")
    budget_hard: bool = False
    reasoning_effort: str = "max"
    empty_max_retries: float = 2
    empty_retry_max_tokens: float = 256000
    completed_tool_batches: int = 0
    resume_generation: dict[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class ModelRecoveryHooks:
    """模型故障后运行时可以执行的动作。"""

    list_other_accounts: Callable[[], Sequence[str]] | None = None
    switch_account_and_wait: Callable[[str], Awaitable[bool]] | None = None
    on_model_unavailable: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True, kw_only=True)
class ToolFeedbackOptions:
    """工具批提交后的进度提示和反思。"""

    reflect: Callable[[str], Awaitable[str | None]] | None = None
    self_challenge: bool = False
    long_task: bool = False
    progress_advice: bool = False
    interactive: bool = True
    has_running_background: Callable[[], bool] | None = None
