"""按会话选择执行位置，固定打开的工作区和本次授权的额外目录。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..platform.file_contract import AtomicFileError
from ..platform.sandbox import SandboxUnavailable, sandboxExecutionPlan
from ..platform.sandbox_policy import createSandboxPolicy, sandboxEnvironment
from ..platform.shell_lifetime import ShellLease
from ..platform.shell_plan import ShellExecutionPlan
from ..platform.windows.sandbox import WindowsSandboxError
from .types import ToolContext, ToolRejected


def shellSandboxLabel(enabled: bool | None, lang: str = "zh") -> str:
    if enabled is None:
        return "Sandbox status unknown" if lang == "en" else "沙箱状态未知"
    if enabled:
        return "System sandbox" if lang == "en" else "系统沙箱"
    return "No system sandbox" if lang == "en" else "无系统沙箱"


def directoryLease(args: dict[str, Any], ctx: ToolContext, *, background: bool) -> ShellLease | None:
    scope = args.get("writeScope", "once")
    roots = args.get("additionalWriteDirectories")
    if scope not in ("once", "task", "background") or scope != "once" and not roots:
        raise ToolRejected("额外目录授权的范围或目标无效。")
    if scope == "background" and not background:
        raise ToolRejected("独立后台目录授权只适用于明确启动的后台命令。")
    needs_task = (roots and scope != "background") or "stdoutFile" in args
    if needs_task and ctx.shellTask is not None:
        try:
            return ctx.shellTask().acquire(ctx.signal)
        except ValueError as error:
            raise ToolRejected(str(error)) from error
    if roots and (scope == "task" or (background or ctx.managedShell is not None) and scope != "background"):
        raise ToolRejected("未绑定可撤销授权的任务生命周期，命令未执行。")
    return None


async def prepareShellExecutionPlan(
    plan: ShellExecutionPlan, ctx: ToolContext, *, options: dict[str, Any] | None = None, toolName: str = "Bash",
) -> ShellExecutionPlan:
    """Bash 与 Monitor 按相同规则绑定审批内容，内部命令不附加目录或网络授权。"""
    args = options or {}
    requested = args.get("additionalWriteDirectories")
    privateLoopback = args.get("privateLoopback", False)
    description = args["description"] if toolName == "Monitor" else args.get("description", "")
    try:
        if not ctx.sandboxEnabled:
            if requested or privateLoopback:
                raise ToolRejected("额外可写目录和私有回环用于系统沙箱。当前选择在宿主执行。")
            if plan.wslDistribution is not None:
                from ..platform.windows.wsl import hostWslPlan
                return hostWslPlan(plan)
            return replace(plan, sandbox=None)
        plan = await prepareSandboxPlan(
            plan, ctx, requested, scope=args.get("writeScope", "once"), toolName=toolName, description=description,
        )
        return sandboxExecutionPlan(replace(plan, privateLoopback=privateLoopback), monitor=toolName == "Monitor")
    except SandboxUnavailable as error:
        raise ToolRejected(str(error)) from error


async def prepareSandboxPlan(plan: ShellExecutionPlan, ctx: ToolContext, requested: Any = None,
                             *, scope: str = "once", toolName: str = "Bash", description: str = "") -> ShellExecutionPlan:
    roots = [] if requested is None else requested
    if not isinstance(roots, list) or len(roots) > 8 or not all(isinstance(root, str) and root for root in roots):
        raise ToolRejected("additionalWriteDirectories 必须是最多8个绝对目录的列表。")
    try:
        policy = None if plan.wslDistribution else plan.sandbox or createSandboxPolicy(ctx.executionRoot, dict(plan.environment))
        environment = tuple(sorted(sandboxEnvironment(dict(plan.environment), policy).items()))
    except (OSError, ValueError, AtomicFileError, WindowsSandboxError) as error:
        raise ToolRejected(f"沙箱环境准备失败，命令未执行：{error}") from error
    settings = tuple(sorted(set(plan.protectedSettings) | set(ctx.protectedSettings)))
    prepared = replace(plan, sandbox=policy, environment=environment, protectedSettings=settings,
                       workspaceRoot=str(Path(ctx.executionRoot).resolve()))
    if roots:
        if ctx.authorizeSandboxShell is None:
            raise ToolRejected("未绑定本次额外目录的用户审批入口，命令未执行。")
        return await ctx.authorizeSandboxShell(prepared, roots, scope, toolName=toolName, description=description)
    return prepared
