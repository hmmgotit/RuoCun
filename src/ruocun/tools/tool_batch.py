"""协调同一模型回复发出的工具调用。

已知文件操作按目标等待，公开网页读取与本地文件可分别获批。作用范围不明或带钩子的调用保留原有顺序。
通过校验和审批后先记录执行意图，以便中断后核实结果。
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, field, replace
from itertools import groupby
from pathlib import Path
from typing import Any, Protocol

from ..approval.types import BatchDecisions, approvalChanged, currentApproval
from ..client.types import ChatMessage, ImageData
from ..hooks.hooks import HookDecision, HookOutcome, HookRuntime, HookSpec, RunCtx
from ..hooks.journal import HookOutcomeUnknown, hookJSON, runJournaledHooks
from ..obs.backend import getObsMeta, getObsSession, observationScope
from ..obs.wrap import wrapToolHandler
from ..session.contract import ToolResult
from ..session.messages import projectToolResult
from .edit_file import editFileTool
from .execute import Approval, Registry, ShellToolOutput, looksFailed, permitted
from .fetch_url import fetchUrlTool
from .paths import approvedPath, fileIOSlots
from .read_file import readFileTool
from .test_action import test_command_args
from .types import Tool, ToolContext, ToolRejected, allowedInPlan
from .web_search import webSearchTool
from .write_file import writeFileTool

_MAX_CONCURRENCY = 8
_EFFECTS = {"write", "exec"}
_CANCELLED = "Error: 本轮已取消，工具未执行。"
_PLAN_DENIED = "Error: 当前为只读规划模式，工具未执行。"
_APPROVAL_INCOMPLETE = "Error: 权限确认未完成，此调用未执行。"
_BARRIER_SKIPPED = "已跳过:本批前一个命令失败，为避免连锁错误未执行。请先处理上一个错误再重试。"


@dataclass(frozen=True)
class BatchCall:
    call_id: str
    tool: Tool
    raw_args: str
    hook_decision: HookDecision | None = None


BatchAuthorize = Callable[[Sequence[BatchCall]], Awaitable[dict[str, bool]]]
CallScope = Callable[[], AbstractContextManager[None]]
Authorize = Callable[[Tool, str], Awaitable[bool]]


class ToolJournal(Protocol):
    async def intent(self, call_id: str, name: str, args: str, effect: bool) -> ToolResult | None: ...
    async def result(self, call_id: str, text: str, image_data: ImageData | None = None) -> None: ...


class UnknownToolOutcome(RuntimeError):
    """有副作用的工具已进入处理器，调用结果仍缺少可确认的证据。"""


class _ApprovalIncomplete(RuntimeError):
    pass


@dataclass
class BatchOutcome:
    messages: list[ChatMessage]
    approval_incomplete: bool
    shell_failures: dict[str, bool] = field(default_factory=dict)

    def failure_messages(self) -> list[str]:
        failures = []
        for message in self.messages:
            content = message["content"]
            failed = self.shell_failures.get(message["tool_call_id"])
            if failed is None:
                failed = looksFailed(content)
            if failed:
                failures.append(content)
        return failures


def _message(call_id: str, text: str, image: ImageData | None = None) -> ChatMessage:
    message: ChatMessage = {"role": "tool", "tool_call_id": call_id, "content": text}
    if image is not None:
        message["imageData"] = copy.deepcopy(image)
    return message


def _has_persistent_effect(tool: Tool) -> bool:
    return tool.persistentEffect or tool.capability in _EFFECTS


async def _invoke_tool_hook(
    hooks: HookRuntime, event: str, call_id: str, context: RunCtx, signal: threading.Event,
    selected: Sequence[HookSpec], journal: ToolJournal | None,
) -> HookOutcome:
    if journal is None:
        raise ToolRejected("Hook 缺少工具执行日志，命令未启动。")
    try:
        return await runJournaledHooks(hooks, event, call_id, context, signal, journal, selected=selected)
    except HookOutcomeUnknown as error:
        raise UnknownToolOutcome(str(error)) from error


async def executeToolBatch(
    calls: list[tuple[str, str, str]], registry: Registry, ctx: ToolContext, *,
    approve: Approval | None, journal: ToolJournal | None,
    authorize: Authorize | None, authorize_batch: BatchAuthorize | None,
    call_scope: CallScope | None, permission_mode: Callable[[], str] | None,
) -> BatchOutcome:
    # TaskWait 登记的是整个回合的等待。混合调用只执行同批的其余工具。
    if ctx.subagentDepth == 0 and len(calls) > 1 and any(name == "TaskWait" for _, name, _ in calls):
        from ..agent.background_runtime import currentWaitControl
        control = currentWaitControl()
        if control is not None:
            control.rollback()
        if ctx.rollbackTaskWait is not None:
            ctx.rollbackTaskWait()
        others = [call for call in calls if call[1] != "TaskWait"]
        completed = await executeToolBatch(others, registry, ctx, approve=approve, journal=journal,
                                           authorize=authorize, authorize_batch=authorize_batch,
                                           call_scope=call_scope, permission_mode=permission_mode) if others else BatchOutcome([], False)
        by_id = {message["tool_call_id"]: message for message in completed.messages}
        return BatchOutcome([by_id.get(call_id, _message(call_id, "Error: TaskWait 必须单独调用,本批未登记等待。"))
                             for call_id, _, _ in calls], completed.approval_incomplete, completed.shell_failures)
    ctx.currentImageData = None
    todo_missing = False
    if ctx.headless and ctx.todoWriteRequired and not ctx.todoWriteRequired.get("done"):
        if any(name == "TodoWrite" for _, name, _ in calls):
            ctx.todoWriteRequired["done"] = True
        else:
            todo_missing = True

    def stop_reason(tool: Tool) -> str | None:
        if tool.name.startswith("mcp__") and registry.get(tool.name) is not tool:
            return "Error: MCP 工具定义已改变，请按当前连接重新申请。"
        if ctx.signal.is_set():
            return _CANCELLED
        if (permission_mode is not None and permission_mode() == "plan"
                and not allowedInPlan(tool.name, tool.capability)):
            return _PLAN_DENIED
        return None

    results: dict[str, ChatMessage] = {}
    ready: dict[str, BatchCall] = {}
    approval_checks: dict[str, Callable[[], bool]] = {}
    arguments: dict[str, dict[str, Any]] = {}
    invalid_exec: set[str] = set()
    failed_exec: set[str] = set()
    shell_failures: dict[str, bool] = {}
    hooks = ctx.toolHooks
    pre_hooks: dict[str, HookOutcome] = {}
    post_hooks: dict[str, tuple[HookSpec, ...]] = {}
    hook_cwd = ctx.workspaceRoot

    def hook_denied(call: BatchCall) -> str:
        if call.hook_decision != "deny":
            return "Error: 权限拒绝此操作，工具未执行。"
        assert hooks is not None
        reason = hooks.redacted(pre_hooks[call.call_id].reason) or "权限被 hook 拒绝(deny)。"
        return f"[被 hook 阻止] {reason}"

    async def audit(call: BatchCall, status: str) -> None:
        if hooks is not None and (call.call_id in pre_hooks or call.call_id in post_hooks):
            await hooks.audit("ToolUse", call.tool.name, call.raw_args, status)
    for call_id, name, raw in calls:
        if ctx.signal.is_set():
            results[call_id] = _message(call_id, _CANCELLED)
            continue
        if todo_missing:
            results[call_id] = _message(
                call_id, "[操作被拒绝] 无人值守会话需要先用 TodoWrite 记录计划。"
                "当前操作尚未执行，请列出具体步骤后再继续。",
            )
            continue
        tool = registry.get(name)
        if tool is not None and (reason := stop_reason(tool)):
            results[call_id] = _message(call_id, reason)
            continue
        decision: HookDecision | None = None
        try:
            if tool is not None and hooks is not None:
                if name == "Bash":
                    try:
                        hook_args = json.loads(raw)
                    except ValueError:
                        hook_args = None
                    if isinstance(hook_args, dict) and "test" in hook_args:
                        raw = json.dumps(test_command_args(hook_args), ensure_ascii=False)
                hook_ctx = RunCtx(hook_cwd, tool_name=name, args_json=raw, payload={"tool": name, "args": raw})
                selected = hooks.matching("PreToolUse", hook_ctx)
                if selected:
                    outcome = await _invoke_tool_hook(hooks, "PreToolUse", call_id, hook_ctx, ctx.signal, selected, journal)
                    pre_hooks[call_id] = outcome
                    decision = "deny" if outcome.block else outcome.permission_decision
                    if outcome.updated_input is not None:
                        raw = hookJSON(outcome.updated_input)
                if ctx.signal.is_set():
                    results[call_id] = _message(call_id, _CANCELLED)
                    continue
            args = registry.validate(name, raw)
            if name == "Bash" and "test" in args:
                args = test_command_args(args)
                raw = json.dumps(args, ensure_ascii=False)
            if tool is not None and hooks is not None:
                post = hooks.matching("PostToolUse", RunCtx(hook_cwd, tool_name=name, args_json=raw))
                if post:
                    if journal is None:
                        raise ToolRejected("Hook 缺少工具执行日志，命令和工具均未启动。")
                    post_hooks[call_id] = post
        except (ValueError, TypeError, KeyError) as exc:
            if tool is not None and decision == "deny":
                denied_call = BatchCall(call_id, tool, raw, decision)
                results[call_id] = _message(call_id, hook_denied(denied_call))
                await audit(denied_call, "hook-deny")
                continue
            results[call_id] = _message(call_id, f"Error: 工具参数无效：{exc}")
            if tool is not None:
                await audit(BatchCall(call_id, tool, raw, decision), "invalid")
                if tool.capability == "exec":
                    invalid_exec.add(call_id)
            continue
        if tool is None:
            results[call_id] = _message(call_id, "Error: 未注册的工具。")
        else:
            ready[call_id] = BatchCall(call_id, tool, raw, decision)
            arguments[call_id] = args

    journal_lock = asyncio.Lock()

    async def dispatch(call: BatchCall) -> ChatMessage:
        call_id, tool, raw = call.call_id, call.tool, call.raw_args
        async with AsyncExitStack() as execution:
            token = currentApproval.set(approval_checks.get(call_id))
            execution.callback(currentApproval.reset, token)
            execution.enter_context(call_scope() if call_scope is not None else nullcontext())
            if reason := stop_reason(tool):
                return _message(call_id, reason)
            if call.hook_decision == "deny":
                await audit(call, "hook-deny")
                return _message(call_id, hook_denied(call))
            if authorize_batch is None:
                try:
                    if approve is None:
                        raise _ApprovalIncomplete
                    allowed = await (authorize(tool, raw) if authorize is not None
                                     else permitted(tool, arguments[call_id], approve))
                    if allowed and call.hook_decision == "ask":
                        allowed = await approve(tool.name, arguments[call_id])
                except Exception as exc:
                    raise _ApprovalIncomplete from exc
                if reason := stop_reason(tool):
                    return _message(call_id, reason)
                if not allowed:
                    kind = "权限" if authorize is not None else "用户"
                    await audit(call, "denied")
                    return _message(call_id, f"Error: {kind}拒绝此操作，工具未执行。")

            dispatch_ctx = ctx
            if journal is not None and call_id in file_targets:
                # 耐久存储要求副作用开始前所有旧意图已经结算。区外审批在排队之前完成。
                target = file_targets[call_id]
                try:
                    absolute = await approvedPath(ctx, arguments[call_id]["path"], write=tool.capability == "write")
                    if Path(absolute).resolve() != target:
                        raise ToolRejected("文件审批期间目标已改变，工具未执行。")
                except (OSError, ValueError, RuntimeError) as exc:
                    return _message(call_id, f"Error: {exc}")

                async def same_approved_file(current: str) -> bool:
                    return Path(current) == Path(absolute) and Path(current).resolve() == target

                if call_scope is None:
                    # 独立工具调用方没有本次授权缓存，绑定已批准的对象及读写动作。
                    dispatch_ctx = (replace(ctx, approveExternalWrite=same_approved_file) if tool.capability == "write"
                                    else replace(ctx, approveExternalRead=same_approved_file))
                await execution.enter_async_context(journal_lock)
                if reason := stop_reason(tool):
                    return _message(call_id, reason)
                if Path(absolute).resolve() != target:
                    return _message(call_id, "Error: 等待执行期间文件目标已改变，工具未执行。")
            elif journal is not None and call_id in journaled_remote_reads:
                await execution.enter_async_context(journal_lock)
                if reason := stop_reason(tool):
                    return _message(call_id, reason)
            effect = _has_persistent_effect(tool)
            if journal is not None:
                cached = await journal.intent(call_id, tool.name, raw, effect)
                if cached is not None:
                    shell_failed = cached.get("shellFailed") if isinstance(cached, dict) else None
                    if isinstance(cached, ShellToolOutput):
                        shell_failed = cached.failed
                    if type(shell_failed) is bool:
                        shell_failures[call_id] = shell_failed
                    message = projectToolResult(cached, call_id)
                    if tool.capability == "exec" and (
                        shell_failed if type(shell_failed) is bool else looksFailed(message["content"])
                    ):
                        failed_exec.add(call_id)
                    return message
                file_evidence: Callable[[str, dict[str, Any]], Awaitable[None]] | None = getattr(
                    journal, "file_evidence", None,
                )
                if file_evidence is not None and tool.handler in (writeFileTool.handler, editFileTool.handler):
                    async def persist_file_evidence(evidence: dict[str, Any]) -> None:
                        await file_evidence(call_id, evidence)

                    dispatch_ctx = replace(dispatch_ctx, persistFileRecoveryEvidence=persist_file_evidence)
            image = None
            finished_handler = False
            if reason := stop_reason(tool) or ("Error: 审批期间权限已收紧，工具未执行。" if approvalChanged() else None):
                # 执行意图已经落盘，此时仍可在进入处理器前停止。
                result = reason
                failed = True
            else:
                # 给每次 Read 单独留出图片结果槽，避免并行读取串用结果。
                # 读取基线、取消信号和技能回调继续使用业务循环的共享上下文。
                call_ctx = replace(dispatch_ctx, currentImageData=None, toolCallId=call_id) if tool.name == "Read" else dispatch_ctx
                if tool.name in {"Grep", "Bash", "RemoteCheck"}:
                    call_ctx = replace(call_ctx, toolCallId=call_id)
                if tool.name in {"Bash", "Monitor", "FetchLockedWheels", "PushBranch"}:
                    call_ctx = replace(call_ctx, sandboxEnabled=ctx.currentSandboxEnabled(), sessionSandboxEnabled=None)
                started_at, trace_ok = time.monotonic(), False
                try:
                    with observationScope(toolCallId=call_id):
                        result = await wrapToolHandler(registry.dispatch, tool.name, raw)(tool.name, raw, call_ctx)
                    finished_handler = True
                    if isinstance(result, ShellToolOutput):
                        shell_failures[call_id] = result.failed
                        result = str(result)
                    if hooks is not None and (pre := pre_hooks.get(call_id)) is not None and pre.additional_context:
                        result += "\n[hook 提示] " + hooks.redacted(pre.additional_context)
                    if tool.name == "Read":
                        image = call_ctx.currentImageData
                    if call_id in shell_failures:
                        failed = shell_failures[call_id]
                        trace_ok = not failed
                    else:
                        failed = looksFailed(result)
                        trace_ok = not failed and "被 hook 阻止" not in result
                except ToolRejected as exc:
                    result = f"Error: {exc}"
                    failed = True
                except Exception as exc:
                    if effect:
                        if isinstance(exc, UnknownToolOutcome):
                            raise
                        raise UnknownToolOutcome(
                            f"工具执行结果未确认（{type(exc).__name__}），已停止；请检查工作目录。"
                        ) from exc
                    result = f"Error: 工具读取失败（{type(exc).__name__}）。"
                    failed = True
                finally:
                    if ctx.toolAudit is not None:
                        try:
                            ctx.toolAudit.call(tool.name, tool.capability, trace_ok,
                                (time.monotonic() - started_at) * 1000, raw,
                                metadata={**getObsMeta(), "sessionId": getObsSession() or "", "toolCallId": call_id})
                        except Exception:
                            pass  # 审计失败时保留已经取得的工具结果，避免重放。
                if tool.capability == "exec" and failed:
                    failed_exec.add(call_id)
            if journal is not None:
                try:
                    if image is None:
                        saved = (ShellToolOutput(result, failed=shell_failures[call_id])
                                 if call_id in shell_failures else result)
                        await journal.result(call_id, saved)
                    else:
                        await journal.result(call_id, result, image)
                except Exception as exc:
                    if not effect:
                        raise
                    raise UnknownToolOutcome(
                        f"工具结果保存未确认（{type(exc).__name__}），已停止；请核实原操作。"
                    ) from exc
            if finished_handler and hooks is not None and call_id in post_hooks and not ctx.signal.is_set():
                post_ctx = RunCtx(hook_cwd, tool_name=tool.name, args_json=raw,
                                  payload={"tool": tool.name, "args": raw, "result": result})
                await _invoke_tool_hook(hooks, "PostToolUse", call_id, post_ctx, ctx.signal, post_hooks[call_id], journal)
            await audit(call, "failed" if failed else "completed")
            return _message(call_id, result, image)

    async def authorize_group(group: Sequence[BatchCall]) -> None:
        if authorize_batch is None or not group:
            return
        try:
            approved = await authorize_batch(group)
        except Exception as exc:
            raise _ApprovalIncomplete from exc
        if isinstance(approved, BatchDecisions):
            approval_checks.update(approved.checks)
        for call in group:
            if ctx.signal.is_set():
                results[call.call_id] = _message(call.call_id, _CANCELLED)
            elif not approved.get(call.call_id, False) or call.hook_decision == "deny":
                reason = approved.reasons.get(call.call_id) if isinstance(approved, BatchDecisions) else None
                text = f"Error: 工具未执行。{reason}" if reason and call.hook_decision != "deny" else hook_denied(call)
                results[call.call_id] = _message(call.call_id, text)
                await audit(call, "hook-deny" if call.hook_decision == "deny" else "denied")

    async def settle(groups: Sequence[Sequence[BatchCall]], *, authorize_each: bool = False) -> None:
        failed = False
        pending = iter(groups)

        async def worker() -> None:
            nonlocal failed
            while not failed:
                group = next(pending, None)
                if group is None:
                    return
                try:
                    change_failed = False
                    for call in group:
                        if failed:
                            return
                        if change_failed:
                            results[call.call_id] = _message(call.call_id, "已跳过:前一个文件改动未完成，此操作依赖同一目标。")
                            continue
                        if authorize_each:
                            await authorize_group((call,))
                        if call.call_id not in results:
                            results[call.call_id] = await dispatch(call)
                        change_failed = (authorize_each and call.tool.capability == "write"
                                         and results[call.call_id]["content"].startswith("Error:"))
                except BaseException:
                    failed = True
                    raise

        if not groups:
            return
        workers = len(groups) if authorize_each else min(_MAX_CONCURRENCY, len(groups))
        tasks = asyncio.gather(*(worker() for _ in range(workers)),
                               return_exceptions=True)
        try:
            settled = await asyncio.shield(tasks)
        except asyncio.CancelledError:
            ctx.signal.set()
            # 取消后仍需等待已开始的工具及其存储回执，以便确认副作用。
            while not tasks.done():
                try:
                    await asyncio.shield(tasks)
                except asyncio.CancelledError:
                    pass
            raise
        errors = [outcome for outcome in settled if isinstance(outcome, BaseException)]
        # 审批失败只证明对应调用未开始，其他并行调用仍以各自结果为准。
        for error in errors:
            if not isinstance(error, _ApprovalIncomplete):
                raise error
        if errors:
            raise errors[0]

    barrier_aborted = False

    async def run_ordered(ids: list[str]) -> None:
        nonlocal barrier_aborted
        await authorize_group([ready[key] for key in ids if key in ready])
        group: list[BatchCall] = []
        for call_id in ids:
            if call_id in invalid_exec:
                barrier_aborted = True
            if call_id not in ready or call_id in results:
                continue
            call = ready[call_id]
            if not _has_persistent_effect(call.tool) and call_id not in post_hooks:
                group.append(call)
                continue
            # 先等待前面的并行工具全部收尾，再单独执行含持久副作用或事后钩子的调用。
            await settle([(item,) for item in group])
            group.clear()
            if reason := stop_reason(call.tool):
                results[call_id] = _message(call_id, reason)
            elif barrier_aborted and call.tool.capability in _EFFECTS:
                results[call_id] = _message(call_id, _BARRIER_SKIPPED)
            else:
                await settle([(call,)])
                barrier_aborted = barrier_aborted or call_id in failed_exec
        await settle([(item,) for item in group])

    file_targets: dict[str, Path] = {}
    remote_reads: set[str] = set()
    if len(calls) > 1 and not (pre_hooks or post_hooks):
        for call in ready.values():
            # 这两个内置读取只接收模型已给出的查询/URL。可选的模型提取回调保留原有顺序。
            if (call.tool is webSearchTool or call.tool is fetchUrlTool and not arguments[call.call_id].get("prompt")):
                remote_reads.add(call.call_id)
                continue
            if call.tool.handler not in (readFileTool.handler, writeFileTool.handler, editFileTool.handler):
                continue
            path = Path(arguments[call.call_id]["path"])
            if path.drive.startswith("\\\\"):
                continue
            try:
                target = (Path(ctx.cwd or ctx.workspaceRoot) / path).resolve()
            except (OSError, ValueError, RuntimeError):
                continue
            if not {".ruocun", ".git"}.intersection(part.casefold() for part in target.parts):
                file_targets[call.call_id] = target

    incomplete = False
    independent = file_targets.keys() | remote_reads
    journaled_remote_reads: set[str] = set()
    try:
        for bounded, sequence in groupby((key for key, _, _ in calls), key=independent.__contains__):
            ids = list(sequence)
            if not bounded or not any(key in file_targets for key in ids):
                await run_ordered(ids)
                continue
            journaled_remote_reads.update(remote_reads.intersection(ids))
            targets = {file_targets[key] for key in ids if key in file_targets}
            groups: dict[Path | None, list[BatchCall]] = {}
            for key in ids:
                call = ready[key]
                if barrier_aborted and _has_persistent_effect(call.tool):
                    results[key] = _message(key, _BARRIER_SKIPPED)
                    continue
                if key in remote_reads:
                    # 共同的远端读取按提交顺序处理；其审批与本地文件分开。
                    groups.setdefault(None, []).append(call)
                    continue
                target = file_targets[key]
                # 相同目标及其父子路径按原顺序处理；不透明工具两侧保持整体顺序。
                root = next((parent for parent in reversed(target.parents) if parent in targets), target)
                groups.setdefault(root, []).append(call)
            # 只给实际文件 I/O 分配并发名额，等待终端回答的路径不占它。
            token = fileIOSlots.set(asyncio.Semaphore(_MAX_CONCURRENCY))
            try:
                await settle(tuple(groups.values()), authorize_each=True)
            finally:
                fileIOSlots.reset(token)
    except _ApprovalIncomplete:
        incomplete = True
        for call_id, _, _ in calls:
            results.setdefault(call_id, _message(call_id, _APPROVAL_INCOMPLETE))

    return BatchOutcome([results[call_id] for call_id, _, _ in calls], incomplete, shell_failures)
