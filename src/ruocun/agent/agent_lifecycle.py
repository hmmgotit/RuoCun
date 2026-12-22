"""统一子代理的检查点、工具意图及钩子。后台运行进一步持有任务准入和事件交付权。"""

from __future__ import annotations

import asyncio
import copy
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from time import time_ns
from typing import TYPE_CHECKING, Any, Literal, cast

from ..hooks.journal import HookOutcomeUnknown, hookIntentId
from ..memory.project_projection import mark_derived, memory_versions
from ..session.contract import ToolRef, task_inbox_messages
from .agent_hooks import startAgentHooks, stopAgentHooks
from .background_types import EventType, ExecutionEvent, ExecutionStatus, isTerminal
from .resume_agent import agentOutputMessages, agentRecoveryMaterial
from .worktree import GitMutationUnknown, finishAgentWorktree

if TYPE_CHECKING:
    from ..client.types import ChatMessage, ImageData
    from ..session.contract import ArchiveImport, ArchiveRewrite, RunRecord, ToolResult
    from ..session.conversation import Conversation
    from ..session.session import Session
    from .agent_handoff import Handoff
    from .loop import Request, TurnResult
    from .run_agent import PreparedAgentRun
    from .tasks import BgTask, ForegroundAgent, TaskManager
    from .worktree import Worktree


@dataclass
class AgentJournal:
    """前后台共用一次运行的归档、工具结果和投影更新，提交与准入由各自的所有者负责。"""

    conversation: Conversation
    record: RunRecord
    parent: ToolRef
    prepared: PreparedAgentRun
    request: Request | None
    foreground: ForegroundAgent | None = field(init=False, default=None)

    async def intent(self, call_id: str, name: str, args: str, effect: bool) -> ToolResult | None:
        run = self.record.run_ref
        return await self.conversation.scoped_intent(ToolRef(run.run_id, call_id), name, args, effect,
                                                     agent_run=run, parent_tool_ref=self.parent)

    def redact(self, text: str) -> str:
        return self.conversation.redact(text)

    async def archive_read(self, identity: str, offset: int, limit: int) -> dict[str, Any]:
        return await self.conversation.worker.archive_read(identity, self.record.run_ref.run_id, offset=offset, limit=limit)

    async def result(self, call_id: str, text: str, image_data: ImageData | None = None) -> None:
        await self.conversation.scoped_result(ToolRef(self.record.run_ref.run_id, call_id), text, image_data)

    async def replace_context(self, session: Session, messages: list[ChatMessage], *, reset_prompt: bool = True) -> None:
        await self._change_context(session, messages, reset_prompt, None)

    async def compact_context(self, session: Session, messages: list[ChatMessage], *, rewrite: ArchiveRewrite) -> None:
        await self._change_context(session, messages, True, rewrite)

    async def _change_context(self, session: Session, messages: list[ChatMessage], reset_prompt: bool,
                              rewrite: ArchiveRewrite | None) -> None:
        await self._save_messages(messages, archive_rewrite=rewrite)
        session.apply_context(messages, reset_prompt=reset_prompt)

    @property
    def recoverable(self) -> bool:
        return self.record.kind == "agent" and self.prepared.definition.agent_type not in {"explore", "plan"}

    async def turn(self, boundary: Callable[[], Awaitable[None]]) -> TurnResult:
        from .run_agent import runPreparedAgent

        p, run = self.prepared, self.record.run_ref
        batches = self.conversation.agent_tool_batches
        if p.lifecycle_hooks is not None and self.record.snapshot.get("foreground_handoff") is None:
            async with batches:
                await startAgentHooks(p.lifecycle_hooks, p.session, run, p.definition.agent_type,
                                      p.ctx.workspaceRoot, p.ctx.signal, self)
        return await runPreparedAgent(p, journal=self, request=self.request, tool_batch_scope=batches, on_boundary=boundary)

    async def stop_hooks(self) -> None:
        p = self.prepared
        if p.lifecycle_hooks is not None and not self.conversation.blocked:
            source = self.record.snapshot.get("foreground_handoff")
            async with self.conversation.agent_tool_batches:
                await stopAgentHooks(p.lifecycle_hooks, self.record.run_ref, p.definition.agent_type,
                                     p.ctx.workspaceRoot, self, agent_id=source["task_id"] if isinstance(source, dict) else None)

    async def review(self, handoff: Handoff | None, result: str) -> str:
        p = self.prepared
        if handoff is not None and p.parent_mode == "auto" and not p.ctx.signal.is_set():
            warning = await handoff(self.conversation.redacted_messages(p.session.messages), p.definition.agent_type)
            if warning:
                return warning + "\n\n" + result
        return result

    async def save_generation(self, state: dict[str, Any]) -> None:
        from .foreground_recovery import recoveryBinding

        p = self.prepared
        if (not self.recoverable or not p.ctx.recoveryInput or p.ctx.signal.is_set()
                or p.lifecycle_hooks or p.exact_tools or not p.options.get("apiKey")):
            return
        state["text"] = self.redact(state["text"])
        signature = recoveryBinding(p.options["apiKey"], p.ctx.recoveryInput, self.record.run_ref.run_id, state)
        await self._save_messages(p.session.messages, generation={"state": state, "signature": signature})

    async def save(self, session: Session) -> None:
        await self._save_messages(session.messages, session=session)

    async def boundary(self) -> None:
        session = self.prepared.session
        await self._save_messages(session.messages, session=session, decrement=True, deliver=True)

    async def finish(self, session: Session, status: str, result: str | None = None) -> None:
        await self._save_messages(session.messages, status=status, usage=dict(session.usage),
                                  endedAt=time_ns() // 1_000_000, result=result)

    async def _save_messages(
        self, messages: list[dict[str, Any]], *, status: str | None = None, decrement: bool = False,
        deliver: bool = False, archive_rewrite: ArchiveRewrite | None = None,
        archive_import: ArchiveImport | None = None, session: Session | None = None, **metadata: Any,
    ) -> None:
        """锁内从最新记录生成候选，只有持久化成功才能交付收件箱、更新预算和可见活动。"""
        bg = self if isinstance(self, _Execution) else None
        fg, p = self.foreground, self.prepared
        if not bg and session is not None:
            metadata["usage"] = dict(session.usage)
        lock = bg.owner._lock if bg else fg.checkpoint_lock if fg else nullcontext()
        async with lock:
            current = fg.record if fg else self.record
            if bg and (bg.owner._runs.get(bg.task.runId) is not bg or bg.task.status not in {"running", "canceling"}
                       or decrement and (bg.task.status != "running" or p.ctx.signal.is_set())):
                raise _AgentStopped()
            pending = task_inbox_messages(current.snapshot.get("task_inbox", [])) if deliver else []
            block_on_error = bg is None
            try:
                if archive_rewrite is not None and list(archive_rewrite.expected_messages) != p.session.messages:
                    if bg:
                        raise RuntimeError("后台子代理压缩期间上下文已变化，原检查点保留。")
                    raise RuntimeError("子代理压缩期间上下文已变化，保留原检查点。")
                data = current.snapshot.copy()
                if "generation" in metadata:
                    data["generation"] = metadata.pop("generation")
                else:
                    data.pop("generation", None)
                candidate = [*messages, *pending] if pending else messages
                if bg:
                    candidate = self.conversation.redacted_messages(candidate)
                else:
                    data.update(metadata, archive_scope=current.run_ref.run_id)
                label = "后台" if bg else "同步"
                remaining = bg.material["turnsRemaining"] if bg else data.get("turnsRemaining", p.max_turns)
                if decrement and remaining <= 0:
                    raise RuntimeError(f"{label}代理剩余轮次已耗尽。")
                remaining -= int(decrement)
                if not bg:
                    data.update(turnsRemaining=remaining, permissionMode=p.permission.getMode())
                    if fg:
                        data["description"] = fg.task.description
                if bg or self.recoverable:
                    material = agentRecoveryMaterial(p, candidate)
                    previous = bg.material if bg else data.get("recovery_material", material)
                    keys = ("worktreeIdentity", "workspaceIdentity") if bg else (
                        "worktree", "worktreeIdentity", "workspaceRoot", "workspaceIdentity")
                    if any(material[k] != previous[k] for k in keys):
                        raise RuntimeError(f"{label}代理工作区身份已变化，停止执行并保留原检查点。")
                    if bg:
                        material["turnLimit"] = previous["turnLimit"]
                    material["turnsRemaining"] = remaining
                    if isinstance(data.get("archive_scope"), str):
                        material["archive_scope"] = data["archive_scope"]
                    if type(data.get("output_raw_offset")) is int:
                        material["output_raw_offset"] = data["output_raw_offset"]
                    data.update(messages=candidate if bg else material["messages"], recovery_material=material)
                else:
                    data["messages"] = copy.deepcopy(candidate)
                if pending:
                    data["task_inbox"] = []
                updated = replace(current, status=status or current.status, snapshot=data)
                # 读取失败时也只能保留已确认的记录。后台压缩同样需要先核验原活动页。
                if bg:
                    progress = await bg.progress(updated, archive_rewrite is None)
                if bg and archive_rewrite is None:
                    await bg.publish("progress", bg.task.status, candidate=updated, summary=progress)
                else:
                    operation = ("agent-compact-" if bg else "agent-save-") + uuid.uuid4().hex
                    data["archive_operation_id"] = operation
                    if not bg and "recovery_material" in data:
                        data["recovery_material"]["archive_operation_id"] = operation
                    block_on_error = True
                    handle = self.conversation.stage_background(updated, None, operation_id=operation,
                        archive_rewrite=archive_rewrite, archive_import=archive_import)
                    await handle.wait()
                    self.record = updated
            except BaseException:
                if block_on_error:
                    self.conversation.blocked = True
                raise
            if bg:
                bg.material = material
            messages.extend(pending)
            if entry := bg or fg:
                entry.record = self.record
                entry.task.messages[:] = await agentOutputMessages(self.conversation, self.record)


@dataclass
class _Execution(AgentJournal):
    owner: TaskManager
    task: BgTask
    material: dict[str, Any]
    executor: asyncio.Task[None] | None = None
    worktree: Worktree | None = None
    task_send: ToolRef | None = None
    archive_import: ArchiveImport | None = None

    async def _message_parent(self, message: str, kind: Literal["progress", "attention"]) -> bool:
        return await self.owner.emitFromTask(self.record.run_ref, message, requires_attention=kind == "attention",
                                             sender=self.conversation.current_tool_ref())

    async def intent(self, call_id: str, name: str, args: str, effect: bool) -> ToolResult | None:
        async with self.owner._lock:
            run = self.record.run_ref
            stopping = name == "SubagentStop" and effect and call_id == hookIntentId(name, run.run_id)
            if not stopping and (self.task.status != "running" or self.prepared.ctx.signal.is_set()):
                if name == "SubagentStart" and effect and call_id == hookIntentId(name, run.run_id):
                    raise _StartHookNotAdmitted()
                raise _AgentStopped()
            return await super().intent(call_id, name, args, effect)

    async def _await_task_send_result(self) -> None:
        source = self.task_send
        if source is None:
            return
        async with asyncio.timeout(5):
            while not self.prepared.ctx.signal.is_set() and not self.conversation.blocked:
                view = await self.conversation.background_view()
                tool = next((tool for tool in view.tool_records if tool.tool_ref == source), None)
                if tool is None or tool.state == "outcome_unknown":
                    break
                if tool.state == "result_committed":
                    return
                await asyncio.sleep(.05)
        if self.prepared.ctx.signal.is_set():
            raise _AgentStopped()
        raise RuntimeError("父 TaskSend 结果未确认，未调用新模型或工具。")

    async def publish(self, event: EventType, status: ExecutionStatus, *,
                      result: str | None = None, summary: str | None = None, attention: str | None = None,
                      event_id: str | None = None, candidate: RunRecord | None = None) -> None:
        task, previous = self.task, candidate or self.record
        snapshot = task._agent_snapshot(status, result=result, summary=summary)
        record = replace(previous, status=status, cancel_requested=previous.cancel_requested or status == "canceling",
                         snapshot={**previous.snapshot, "endedAt": time_ns() // 1_000_000} if isTerminal(status) else previous.snapshot)
        notification = ExecutionEvent(event, snapshot, attention, attention is not None, event_id)
        await self.owner.background.publish(notification, record, require_commit=True, archive_import=self.archive_import)
        self.archive_import = None
        self.record = record
        task.summary = snapshot.progress
        ended = record.snapshot.get("endedAt")
        if status in {"completed", "canceled", "failed", "unknown"}:
            task.finish(status, ended, result)
            self.owner._notify_agent(task, record)
        else:
            task.status, task.endedAt = status, ended

    async def progress(self, candidate: RunRecord, append: bool) -> str | None:
        activity = await agentOutputMessages(self.conversation, self.record)
        if append:
            activity.extend(candidate.snapshot["messages"][len(self.record.snapshot.get("messages", [])):])
            return next((m["content"][:180] for m in reversed(activity)
                         if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"]), None)
        return None

    async def run(self) -> None:
        from . import run_agent

        prepared, task = self.prepared, self.task
        prepared.ctx.messageParent = self._message_parent
        lifecycle_started = False
        status: ExecutionStatus
        owner = run_agent.agentApprovalSignal.set(prepared.ctx.signal)
        try:
            await self._await_task_send_result()
            lifecycle_started = True
            outcome = await self.turn(self.boundary)
            status, result = settleAgentTurn(await agentOutputMessages(self.conversation, self.record), outcome)
            if status == "completed":
                result = await self.review(self.owner.handoff, result)
        except (_AgentStopped, HookOutcomeUnknown) as error:
            if isinstance(error, _AgentStopped) or isinstance(error.__cause__, _StartHookNotAdmitted):
                status, result = "canceled", "执行器已确认停止。"
            else:
                self.conversation.blocked = True
                status, result = "unknown", str(error)
        except BaseException as error:
            status, result = "unknown", f"子代理执行结果未确认（{type(error).__name__}），保留现场。"
        finally:
            run_agent.agentApprovalSignal.reset(owner)
        try:
            if lifecycle_started and status != "unknown":
                try:
                    await self.stop_hooks()
                except HookOutcomeUnknown as error:
                    self.conversation.blocked = True
                    status, result = "unknown", str(error)
            # 子代理检查点和停止钩子均已完成。
            # Windows 上要先释放 MCP 服务的工作目录，再移除干净的隔离工作树。
            await run_agent.closePreparedAgentMcp(prepared)
            async with self.owner._lock:
                if self.owner._runs.get(task.runId) is self:
                    if prepared.ctx.signal.is_set() and status in {"completed", "failed"}:
                        status = "canceled"
                    if (tree := self.worktree) is not None:
                        if status == "completed":
                            try:
                                result = await finishAgentWorktree(tree, result + "\n[remote 在同机 Git 工作树执行。]")
                            except GitMutationUnknown as error:
                                status, result = "unknown", str(error)
                        else:
                            result += f"\n[隔离目录保留：{tree.root}。]"
                    event = cast(EventType, status)
                    await self.publish(event, status, result=self.conversation.redact(result))
        except BaseException as error:
            self.conversation.blocked = True
            self.owner.background.fail(error)
        finally:
            try:
                await run_agent.closePreparedAgentMcp(prepared)
            finally:
                self.owner._runs.pop(task.runId, None)
                self.owner._gc()


class _AgentStopped(RuntimeError):
    """已准入的任务在派发下一次工具调用前到达取消边界。"""


class _StartHookNotAdmitted(_AgentStopped):
    """启动钩子的意图尚未记录时，已经观察到取消。"""


def protectHistoryText(text: str, message: ChatMessage) -> str:
    return mark_derived(text, memory_versions([message]))


def finalAgentText(messages: Sequence[ChatMessage]) -> str:
    for message in reversed(messages):
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, str) and content:
            return protectHistoryText(content, message)
    return ""


def settleAgentTurn(messages: Sequence[ChatMessage], outcome: TurnResult) -> tuple[ExecutionStatus, str]:
    last = finalAgentText(messages)
    if outcome.status == "complete":
        return "completed", last or "(子代理无最终输出)"
    if outcome.status == "cancelled":
        return "canceled", last or outcome.error or "子代理已停止。"
    if outcome.status == "outcome_unknown":
        return "unknown", outcome.error or "子代理工具结果未确认，保留现场。"
    return "failed", (outcome.error or "子代理未完成。") + ("\n\n(部分输出)\n" + last if last else "")
