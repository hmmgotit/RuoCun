"""组织后台代理的运行、停止、等待和结果交付，复用持久运行记录与事件流。恢复阶段先绑定已有记录，再由正常调度决定后续动作。"""

from __future__ import annotations

import asyncio
import copy
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from time import time_ns
from typing import TYPE_CHECKING, Any, Literal, cast

from ..platform.process_tree import (
    MXC_PSEC_HINT,
    ShellLaunchRejected,
    ShellLaunchUnconfirmed,
)
from ..platform.sandbox import SandboxUnavailable
from ..session.contract import RunRecord, RunRef, ToolRef
from ..session.recovery import AgentContinuation, repairToolPairs
from ..session.storage_worker import _uncertain
from ..session.usage_scope import (
    original_task_turn,
    owner_fields,
    task_usage_owners,
    track_model_task,
)
from ..tools.agent import AgentFailure
from ..tools.types import ToolRejected
from .agent_lifecycle import _Execution
from .background_types import (
    EventType,
    ExecutionEvent,
    ExecutionSnapshot,
    ExecutionStatus,
    isTerminal,
)
from .monitor import runMonitor
from .resume_agent import (
    agentOutputMessages,
    agentOutputOffset,
    agentRecoveryMaterial,
    prepareAgentArchive,
    validatePreparedContinuation,
)
from .worktree import Worktree

if TYPE_CHECKING:
    from threading import Event

    from ..platform.shell_lifetime import ShellLease
    from ..platform.shell_plan import ShellExecutionPlan
    from ..session.conversation import Conversation
    from .background_runtime import BackgroundRuntime
    from .loop import Request
    from .run_agent import PreparedAgentRun


@dataclass(eq=False)
class BgTask:
    id: str
    runId: str
    kind: Literal["agent", "fork", "manual", "monitor"]
    description: str
    status: ExecutionStatus
    result: str | None = None
    error: str | None = None
    summary: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    agentType: str | None = None
    startedAt: int | None = None
    endedAt: int | None = None

    def finish(self, status: ExecutionStatus, ended: int | None, result: str | None) -> None:
        self.status, self.endedAt = status, ended
        if status == "completed":
            self.result = result
        else:
            self.error = result

    def _agent_snapshot(self, status: ExecutionStatus, *, result: str | None = None,
                        summary: str | None = None) -> ExecutionSnapshot:
        kind: Literal["agent", "fork"] = "fork" if self.kind == "fork" else "agent"
        return ExecutionSnapshot(self.id, self.runId, kind, True, self.description, status, result=result,
                                 progress=self.summary if summary is None else summary)


@dataclass
class ForegroundAgent:
    task: BgTask
    signal: Event
    eligible: bool
    checkpoint_lock: asyncio.Lock
    record: RunRecord
    requested: asyncio.Future[bool] | None = None
    claimed: bool = False

    def handoff_requested(self) -> bool:
        return self.eligible and self.requested is not None and not self.requested.done() and not self.signal.is_set()

    def claim_handoff(self) -> bool:
        if not self.handoff_requested():
            return False
        self.claimed = True
        self.signal.set()
        return True


@dataclass
class _MonitorExecution:
    task: BgTask
    record: RunRecord
    plan: ShellExecutionPlan
    signal: Event
    sandbox_enabled: bool
    lease: ShellLease | None = None
    executor: asyncio.Task[None] | None = None


class TaskManager:
    def __init__(self, conversation: Conversation, background: BackgroundRuntime, *,
                 handoff: Callable[[list[dict[str, Any]], str], Awaitable[str | None]] | None = None) -> None:
        if background.store is not conversation or background.sessionId != conversation.session_id:
            raise ValueError("任务管理器需绑定同一会话的持久后台事件流。")
        self.conversation, self.background, self.handoff = conversation, background, handoff
        self._lock = asyncio.Lock()
        self._runs: dict[str, _Execution] = {}
        self._monitors: dict[str, _MonitorExecution] = {}
        self._foreground: dict[str, ForegroundAgent] = {}
        self._tasks: dict[str, BgTask] = {}
        self._manual_counter = 0
        self._closed = False
        self.on_agent: Callable[[BgTask, str, bool], None] | None = None

    def _notify_agent(self, task: BgTask, record: RunRecord, *, sender: dict[str, Any] | None = None) -> None:
        if self.on_agent is None:
            return
        source = sender or record.snapshot.get("task_send_ref") or record.snapshot.get("parent_tool_ref")
        if isinstance(source, dict) and source.get("scope") == "main" and isinstance(source.get("tool_call_id"), str):
            with suppress(Exception):  # 展示回调不参与任务准入和持久提交。
                self.on_agent(task, source["tool_call_id"], sender is not None)

    @asynccontextmanager
    async def _admit(self, prepared: PreparedAgentRun) -> AsyncIterator[AsyncExitStack]:
        """准入锁外开关服务。登记成功后移交所有权，否则由准入流程关闭。"""
        async with AsyncExitStack() as cleanup:
            if prepared.mcp_runtime is not None:
                cleanup.push_async_callback(prepared.mcp_runtime.close)
                await prepared.mcp_runtime.open()
            async with self._lock:
                yield cleanup

    async def bind(self) -> None:
        """绑定恢复出来的记录。执行仍由后续调度决定。"""
        async with self._lock:
            latest: dict[str, RunRecord] = {}
            for record in (await self.conversation.background_view()).runs:
                task_id = record.run_ref.task_id
                if record.kind == "manual":
                    suffix = task_id.removeprefix("task-")
                    if task_id.startswith("task-") and suffix.isascii() and suffix.isdecimal():
                        self._manual_counter = max(self._manual_counter, int(suffix))
                elif record.kind not in {"agent", "fork", "monitor"} or (
                    record.snapshot.get("foreground") is not True
                    and not isinstance(record.snapshot.get("background_execution"), dict)
                ):
                    continue
                latest[task_id] = record
            for task_id, record in latest.items():
                run_id = record.run_ref.run_id
                if run_id in self._runs or run_id in self._foreground or run_id in self._monitors:
                    continue
                old = self._tasks.get(task_id)
                if old is not None and old.runId == run_id and old.status == record.status:
                    continue
                data = record.snapshot
                raw = data.get("background_execution") or {}
                if record.kind in {"agent", "fork"}:
                    visible = await agentOutputMessages(self.conversation, record)
                else:
                    messages = data.get("messages")
                    start = data.get("output_start", 0)
                    visible = (messages[start:] if record.kind == "monitor" and isinstance(messages, list)
                               and isinstance(start, int) and 0 <= start <= len(messages) else [])
                result = raw.get("result", data.get("result"))
                kind = cast(Literal["agent", "fork", "manual", "monitor"], record.kind)
                self._tasks[task_id] = BgTask(task_id, run_id, kind,
                    str(raw.get("description", data.get("description", task_id))),
                    cast(ExecutionStatus, record.status), result if record.status == "completed" else None,
                    result if record.status != "completed" else None, raw.get("progress"),
                    visible, data.get("agentType"),
                    data.get("startedAt"), data.get("endedAt"))
            self._gc()

    async def _publish_monitor(self, execution: _MonitorExecution, status: ExecutionStatus, *, text: str | None = None) -> None:
        task, record = execution.task, execution.record
        seq = record.snapshot.get("monitor_output_seq", 0) + int(text is not None)
        terminal = status in {"completed", "canceled", "failed", "unknown"}
        data = {**record.snapshot, "monitor_output_seq": seq}
        started = status == "running" and task.status == "launching"
        if started:
            data["startedAt"] = time_ns() // 1_000_000
        if terminal:
            data["endedAt"] = time_ns() // 1_000_000
        updated = replace(record, status=status, cancel_requested=record.cancel_requested or status == "canceling", snapshot=data)
        event: EventType = cast(EventType, status) if terminal else "message" if text is not None else "started" if started else "progress"
        event_id = f"{task.runId}:monitor-output:{seq}" if text is not None and not terminal else None
        safe = self.conversation.redact(text) if text is not None else None
        snapshot = ExecutionSnapshot(task.id, task.runId, "monitor", True, task.description, status,
                                     result=safe if terminal else None)
        await self.background.publish(ExecutionEvent(event, snapshot, safe if not terminal else None,
                                                     text is not None and not terminal, event_id), updated, require_commit=True)
        execution.record = updated
        if terminal:
            task.finish(status, data["endedAt"], safe)
        else:
            task.status = status
            if started:
                task.startedAt = data["startedAt"]

    async def launch_monitor(self, plan: ShellExecutionPlan, description: str, *, timeout_ms: int | None,
                             parent: ToolRef, parent_signal: Event, sandbox_enabled: bool, lease: ShellLease | None = None) -> BgTask:
        async with self._lock:
            if self._closed or self.conversation.blocked or parent_signal.is_set():
                raise ToolRejected("当前会话不能启动监控，命令未执行。")
            ref = RunRef(f"monitor-{uuid.uuid4().hex}", str(uuid.uuid4()))
            safe = self.conversation.redact(description)
            task = BgTask(ref.task_id, ref.run_id, "monitor", safe, "launching")
            record = RunRecord(ref, "monitor", "launching", False, {
                "monitor_epoch": self.conversation.owner_epoch, "parent_tool_ref": asdict(parent), "description": safe,
                "command": plan.command, "cwd": plan.cwd, "timeout_ms": timeout_ms, "persistent": timeout_ms is None,
            })
            execution = _MonitorExecution(task, record, plan, lease or threading.Event(), sandbox_enabled, lease)
            await self._publish_monitor(execution, "launching")
            self._monitors[ref.run_id] = execution
            self._tasks[task.id] = task
            execution.executor = asyncio.create_task(self._execute_monitor(execution), name="ruocun-monitor-" + ref.run_id)
            if lease is not None:
                lease.transfer()
            return task

    async def _execute_monitor(self, execution: _MonitorExecution) -> None:
        task = execution.task

        async def emit(text: str | None = None) -> None:
            """启动确认不带文本，取消后迟到的确认不能重启监控。"""
            async with self._lock:
                if self._monitors.get(task.runId) is execution and (text is not None or task.status == "launching"):
                    await self._publish_monitor(execution, "running" if text is None else task.status, text=text)

        try:
            async with asyncio.timeout(5):
                while True:
                    view = await self.conversation.background_view()
                    parent = execution.record.snapshot["parent_tool_ref"]
                    tool = next((tool for tool in view.tool_records if asdict(tool.tool_ref) == parent), None)
                    if execution.signal.is_set():
                        break
                    if self.conversation.blocked or tool is None or tool.state == "outcome_unknown":
                        raise RuntimeError("监控启动结果未确认，保留现场。")
                    if tool.state == "result_committed":
                        break
                    await asyncio.sleep(.05)
            result = await runMonitor(execution.plan, task.description, execution.signal,
                                      timeout_ms=execution.record.snapshot["timeout_ms"], emit=emit,
                                      onStarted=emit, sandbox_enabled=execution.sandbox_enabled)
            revoked = execution.lease is not None and (execution.lease.revoked or execution.lease.parent.is_set())
            status: ExecutionStatus = "canceled" if task.status == "canceling" or revoked else "completed"
        except (SandboxUnavailable, ShellLaunchRejected) as error:
            status, result = "failed", str(error)
        except BaseException as error:
            status, result = "unknown", f"监控停止或输出结果未确认（{type(error).__name__}），保留现场。"
            if isinstance(error, ShellLaunchUnconfirmed) and error.mxc_psec_denied:
                result += MXC_PSEC_HINT
        try:
            async with self._lock:
                await self._publish_monitor(execution, status, text=result)
        except BaseException as error:
            self.conversation.blocked = True
            self.background.fail(error)
        finally:
            if execution.lease is not None:
                if status == "unknown":
                    execution.lease.fail(RuntimeError(result))
                else:
                    execution.lease.finish()
            self._monitors.pop(task.runId, None)
            self._gc()

    def get(self, task_id: str) -> BgTask | None:
        return self._tasks.get(task_id)

    def all(self) -> list[BgTask]:
        return list(self._tasks.values())

    def running(self) -> list[BgTask]:
        return [task for task in self._tasks.values() if task.status in {"launching", "running", "canceling"}]

    def _gc(self) -> None:
        if len(self._tasks) <= 200:
            return
        finished = sorted((task for task in self._tasks.values() if isTerminal(task.status)), key=lambda task: task.endedAt or 0)
        for task in finished[:-200]:
            self._tasks.pop(task.id, None)

    def track_foreground(self, record: RunRecord, signal: Event, *, eligible: bool) -> ForegroundAgent:
        if record.kind not in {"agent", "fork"} or self._closed:
            raise AgentFailure("当前任务管理器不能登记前台子代理。")
        task = BgTask(record.run_ref.task_id, record.run_ref.run_id, record.kind, record.snapshot["description"], "running",
                      agentType=record.snapshot["agentType"], startedAt=record.snapshot["startedAt"])
        entry = ForegroundAgent(task, signal, eligible, self._lock, record)
        self._foreground[task.runId] = entry
        self._tasks[task.id] = task
        self._notify_agent(task, record)
        return entry

    def finish_foreground(self, entry: ForegroundAgent, status: ExecutionStatus, *, result: str | None = None,
                          ended_at: int | None = None, transferred: bool = False) -> None:
        self._foreground.pop(entry.task.runId, None)
        entry.task.finish(status, ended_at, result)
        self._notify_agent(entry.task, entry.record)
        if entry.requested is not None and not entry.requested.done():
            entry.requested.set_result(transferred)
        self._gc()

    async def convert_foreground(self) -> int:
        if self._closed or self.conversation.blocked:
            return 0
        requests: dict[asyncio.Future[bool], ForegroundAgent] = {}
        for entry in self._foreground.values():
            if not entry.eligible or entry.signal.is_set() or (entry.requested is not None and not entry.requested.done()):
                continue
            future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            entry.requested = future
            requests[future] = entry
        if not requests:
            return 0
        try:
            await asyncio.wait(requests, timeout=5)
        finally:
            for future, entry in requests.items():
                if not entry.claimed and not future.done():
                    future.set_result(False)  # 工具或模型还没有到达可交回控制权的边界。
        return sum(await asyncio.gather(*map(asyncio.shield, requests)))

    async def _persist_task(self, record: RunRecord) -> None:
        if self.conversation.blocked:
            raise ToolRejected("当前会话有结果未确认的操作，未更改任务记录。")
        try:
            await self.conversation.publish_background(record, None)
        except BaseException as exc:
            if not _uncertain(exc):
                raise ToolRejected("任务记录保存被拒绝，未应用本次更改。") from exc
            self.conversation.blocked = True
            raise
        if record.kind != "manual":
            run_id = record.run_ref.run_id
            for owner in (self._runs.get(run_id), self._foreground.get(run_id), self._monitors.get(run_id)):
                if owner is not None:
                    owner.record = record

    async def _task_record(self, task: BgTask) -> RunRecord:
        ref = RunRef(task.id, task.runId)
        runs = (await self.conversation.background_view()).runs
        record = next((run for run in runs if run.run_ref == ref), None)
        if record is None or record.kind != task.kind or record.status != task.status:
            raise ToolRejected("任务持久身份或状态已变化，保留原记录。")
        return record

    async def send(self, task_id: str, message: str) -> bool:
        async with self._lock:
            task = self._tasks.get(task_id)
            if self._closed or task is None or task.kind == "manual" or task.status != "running":
                return False
            background = self._runs.get(task.runId)
            foreground = self._foreground.get(task.runId)
            if not ((background is not None and background.executor is not None and not background.prepared.ctx.signal.is_set())
                    or (foreground is not None and not foreground.signal.is_set())):
                return False
            record = await self._task_record(task)
            sender = asdict(self.conversation.current_tool_ref())
            inbox = record.snapshot.get("task_inbox", [])
            safe = self.conversation.redact(message)
            existing = next((entry for entry in inbox if entry["sender"] == sender), None)
            if existing is not None:
                if existing["message"] != safe:
                    raise ToolRejected("同一 TaskSend 身份的追加指令发生变化。")
                return True
            updated = replace(record, snapshot={**record.snapshot, "task_inbox": [*inbox, {"sender": sender, "message": safe}]})
            await self._persist_task(updated)
            self._notify_agent(task, updated, sender=sender)
            return True

    async def create(self, description: str) -> str:
        async with self._lock:
            if self._closed or not description:
                raise ToolRejected("任务管理器已关闭或缺少任务描述。")
            safe = self.conversation.redact(description)
            self._manual_counter += 1
            ref = RunRef(f"task-{self._manual_counter}", str(uuid.uuid4()))
            started = time_ns() // 1_000_000
            await self._persist_task(RunRecord(ref, "manual", "running", False, {"description": safe, "startedAt": started}))
            self._tasks[ref.task_id] = BgTask(ref.task_id, ref.run_id, "manual", safe, "running", startedAt=started)
            return ref.task_id

    async def update(self, task_id: str, *, description: str | None = None,
                     status: Literal["completed", "failed", "canceled"] | None = None,
                     result: str | None = None) -> bool:
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None or (status is not None and task.kind != "manual"):
                return False
            if self._closed:
                raise ToolRejected("任务管理器已关闭，未更改任务记录。")
            transition = status if task.status == "running" else None
            renamed = self.conversation.redact(description) if description is not None else task.description
            if transition is None and renamed == task.description:
                return status is None
            record = await self._task_record(task)
            snapshot = record._renamed_snapshot(renamed)
            safe_result = self.conversation.redact(result) if result is not None else None
            if transition is not None:
                ended = time_ns() // 1_000_000
                snapshot.update(endedAt=ended, result=safe_result)
            updated = replace(record, snapshot=snapshot, status=transition if transition is not None else record.status)
            await self._persist_task(updated)
            task.description = renamed
            if transition is not None:
                task.finish(transition, ended, safe_result)
                self._gc()
            return status is None or transition is not None

    async def _prepare_execution(
        self, prepared: PreparedAgentRun, description: str, parent: ToolRef, request: Request | None = None,
        *, kind: Literal["agent", "fork"] = "agent", continuation: AgentContinuation | None = None,
        task_send: ToolRef | None = None, handoff: RunRecord | None = None, worktree: Worktree | None = None,
    ) -> _Execution:
        """出具执行记录和归档边界。启动回执与用户确认的恢复决定由各自的入口提交。"""
        decision = continuation if task_send is None else None
        ref = continuation.new_run if continuation is not None else RunRef(f"agent-{uuid.uuid4().hex}", str(uuid.uuid4()))
        if decision is None and prepared.exact_tools is None:
            prepared.registry.restoreDeferredVisibility(["MessageParent"])
        material = agentRecoveryMaterial(prepared)
        material["archive_scope"] = ref.run_id
        if decision is not None:
            validatePreparedContinuation(prepared, decision)
        task = BgTask(ref.task_id, ref.run_id, kind, self.conversation.redact(description), "running",
                      agentType=prepared.definition.agent_type, startedAt=time_ns() // 1_000_000)
        owners = task_usage_owners() or (task_usage_owners(decision.previous.snapshot) if decision else ())
        data: dict[str, Any] = {
            "parent_tool_ref": asdict(parent), "background_agent_epoch": self.conversation.owner_epoch,
            "background_by_definition": prepared.definition.background,
            "description": task.description, "model": prepared.session.model, "agentType": task.agentType,
            "startedAt": task.startedAt, "archive_scope": ref.run_id, "output_start": len(prepared.session.messages),
            # 继续执行对外返回的记录需要独立消息，普通运行沿用已隔离的副本。
            "messages": copy.deepcopy(prepared.session.messages) if decision is not None else material["messages"],
            "recovery_material": material, "background_execution": asdict(task._agent_snapshot("running")),
        }
        data.update(owner_fields(owners))
        source = continuation.previous if continuation else handoff
        if source is not None:
            prepared = replace(prepared, archive_source_scope=source.run_ref.run_id, archive_source_indices=None)
        inherited = await prepareAgentArchive(self.conversation, prepared)
        if handoff is not None:
            prior = handoff.snapshot
            data.update(foreground_handoff=asdict(handoff.run_ref), isolation=prior.get("isolation"),
                        isolation_tree=prior.get("isolation_tree"), output_start=prior["output_start"])
            material["turnsRemaining"] = prior["turnsRemaining"]
            data["output_raw_offset"] = prior.get("output_raw_offset", prior["output_start"])
        else:
            data["output_raw_offset"] = agentOutputOffset(prepared.session.messages, inherited)
        if continuation is not None:
            material["turnsRemaining"] = continuation.material["turnsRemaining"]
            if task_send is None:
                data.update(decision_ref=continuation.decision_id, continuation_of=asdict(continuation.previous.run_ref),
                            phase="continuation-running")
            else:
                data.update(task_send_ref=asdict(task_send), resumed_from=asdict(continuation.previous.run_ref))
        if source is not None:
            prepared = replace(prepared, max_turns=material["turnsRemaining"])
            material["output_raw_offset"] = data["output_raw_offset"]
        return _Execution(self.conversation, RunRecord(ref, kind, "running", False, data), parent, prepared, request,
                          self, task, material, worktree=worktree, task_send=task_send, archive_import=inherited)

    async def launch(self, prepared: PreparedAgentRun, *, description: str, parent: ToolRef,
                     request: Request | None = None, parent_signal: Event | None = None,
                     kind: Literal["agent", "fork"] = "agent") -> BgTask:
        async with self._admit(prepared) as admission:
            if (self._closed or self.conversation.blocked or prepared.ctx.signal.is_set()
                    or parent_signal is not None and parent_signal.is_set()):
                raise AgentFailure("后台执行入口当前不能启动新的子代理。")
            execution = await self._prepare_execution(prepared, description, parent, request, kind=kind)
            await execution.publish("started", "running")
            self._start(execution)
            admission.pop_all()
            return execution.task

    async def launch_handoff(self, entry: ForegroundAgent, source: RunRecord, prepared: PreparedAgentRun,
                             parent: ToolRef, parent_signal: Event, request: Request | None, *,
                             worktree: Worktree | None = None) -> BgTask | None:
        async with self._admit(prepared) as admission:
            if (self._closed or self.conversation.blocked or parent_signal.is_set() or not entry.claimed
                    or self._foreground.get(entry.task.runId) is not entry):
                return None
            execution = await self._prepare_execution(prepared, entry.task.description, parent, request,
                kind="fork" if source.kind == "fork" else "agent", handoff=source, worktree=worktree)
            await execution.publish("started", "running")
            execution.task.messages[:] = await agentOutputMessages(self.conversation, execution.record)
            self._start(execution)
            admission.pop_all()
            return execution.task

    @staticmethod
    def _resume_parent(prior: RunRecord, error: str) -> ToolRef:
        parent = prior.snapshot.get("parent_tool_ref")
        if not isinstance(parent, dict) or parent.get("scope") != "main" or not isinstance(parent.get("tool_call_id"), str):
            raise ValueError(error)
        return ToolRef("main", parent["tool_call_id"])

    async def resume_ended(self, task_id: str, instruction: str, *,
                           prepare: Callable[[AgentContinuation], Awaitable[PreparedAgentRun]], parent_signal: Event) -> None:
        from . import run_agent

        async with self._lock:
            if self._closed or self.conversation.blocked or parent_signal.is_set():
                raise ValueError("当前会话尚有未决结果、已取消或已关闭，未恢复任务。")
            task = self._tasks.get(task_id)
            if task is None or task.kind != "agent":
                raise ValueError("只支持继续具有完整记录的普通代理。")
            if task.status == "interrupted":
                raise ValueError("中断代理须由用户 /recovery continue 明确继续。")
            if task.status not in {"completed", "failed", "canceled"}:
                raise ValueError("原代理尚未结算，或执行结果未确认。")
            source = self.conversation.current_tool_ref()
            if source.scope != "main":
                raise ValueError("只有父会话能恢复任务。")
            prior = await self._task_record(task)
            material = prior.snapshot.get("recovery_material")
            if not isinstance(material, dict) or prior.snapshot.get("handoff_to") is not None:
                raise ValueError("原代理缺少可继续的现场，或已交接给另一个任务。")
            if material.get("agentType") in {"explore", "plan"}:
                raise ValueError("一次性 agent 不支持恢复。")
            view = await self.conversation.background_view()
            messages = material.get("messages")
            if (not isinstance(messages, list) or not messages or repairToolPairs(messages) != messages
                    or view.missing_attachments or any(run.status == "unknown" for run in view.runs)
                    or any(record.state != "result_committed" for record in view.tool_records if record.tool_ref != source)):
                raise ValueError("原会话存在未决操作、缺失附件或未配对工具，未恢复任务。")
            parent = self._resume_parent(prior, "原代理缺少可信父Agent身份。")
            key = f"{self.conversation.session_id}:task-send:{source.tool_call_id}"
            ref = RunRef(task_id, str(uuid.uuid5(uuid.NAMESPACE_URL, key)))
            continuation = AgentContinuation(key, prior, ref, self.conversation.redact(instruction), copy.deepcopy(material))
            candidate = await prepare(continuation)
            prepared = None
            accepted = False
            try:
                validatePreparedContinuation(candidate, continuation)
                if parent_signal.is_set() or self.conversation.blocked:
                    raise ValueError("恢复请求已取消或会话需核实，未启动任务。")
                prepared = run_agent._background_prepared(candidate)
                await run_agent.openPreparedAgentMcp(prepared)
                execution = await self._prepare_execution(prepared, task.description, parent,
                    continuation=replace(continuation, material=material), task_send=source)
                await execution.publish("started", "running")
                self._start(execution)
                accepted = True
            finally:
                await run_agent.closePreparedAgentMcp(candidate)
                if prepared is not None and not accepted:
                    await run_agent.closePreparedAgentMcp(prepared)

    async def continue_run(self, prepared: PreparedAgentRun, continuation: AgentContinuation, *,
                           request: Request | None = None) -> RunRecord:
        async with self._admit(prepared) as admission:
            ref = continuation.new_run
            if self._closed or ref.run_id in self._runs or prepared.ctx.signal.is_set():
                raise ValueError("继续执行器身份已经使用或不可用。")
            parent = self._resume_parent(continuation.previous, "原代理缺少可信父工具身份。")
            description = str(continuation.previous.snapshot.get("description", "(恢复)"))
            execution = await self._prepare_execution(prepared, description, parent, request, continuation=continuation)
            operation_id = "agent-continue-" + uuid.uuid4().hex
            execution.record.snapshot["archive_operation_id"] = operation_id
            handle = self.conversation.stage_background(execution.record, None, operation_id=operation_id,
                                                        archive_import=execution.archive_import)
            try:
                await handle.wait()
            except BaseException:
                self.conversation.blocked = True
                raise
            execution.archive_import = None
            self._runs[ref.run_id] = execution
            admission.pop_all()
            return execution.record

    async def activate_continuation(self, ref: RunRef, *, wait: bool = False) -> None:
        async with self._lock:
            execution = self._runs.get(ref.run_id)
            if (self._closed or execution is None or execution.record.run_ref != ref
                    or execution.executor is not None or self.conversation.blocked):
                raise ValueError("继续执行未获本次确认，禁止启动。")
            view = await self.conversation.background_view()
            persisted = next((run for run in view.runs if run.run_ref == ref), None)
            if (persisted is None or persisted.status != "running"
                    or persisted.snapshot.get("decision_ref") != execution.record.snapshot.get("decision_ref")
                    or persisted.snapshot.get("background_agent_epoch") != self.conversation.owner_epoch):
                raise ValueError("继续执行缺少本次许可与运行回执。")
            self._start(execution)
            executor = execution.executor
        if wait and executor is not None:
            await asyncio.shield(executor)

    def _start(self, execution: _Execution) -> None:
        task = execution.task
        self._tasks[task.id] = task
        self._runs[task.runId] = execution
        with original_task_turn(task_usage_owners(execution.record.snapshot)):
            execution.executor = asyncio.create_task(execution.run(), name="ruocun-agent-" + task.runId)
            track_model_task(execution.executor)
        if execution.task_send is not None:
            self._notify_agent(task, execution.record, sender=asdict(execution.task_send))
        self._notify_agent(task, execution.record)

    async def cancel(self, task_id: str, *, run_id: str | None = None) -> Literal["canceling", "canceled"] | None:
        async with self._lock:
            task = self._tasks.get(task_id)
            if (task is None or run_id is not None and task.runId != run_id
                    or task.status not in {"launching", "running"}):
                return None
            if task.kind == "manual":
                record = await self._task_record(task)
                ended = time_ns() // 1_000_000
                await self._persist_task(replace(record, status="canceled", cancel_requested=True,
                                                 snapshot={**record.snapshot, "endedAt": ended}))
                task.status, task.endedAt = "canceled", ended
                self._gc()
                return "canceled"
            if monitor := self._monitors.get(task.runId):
                await self._publish_monitor(monitor, "canceling")
                monitor.signal.set()
                return "canceling"
            execution = self._runs.get(task.runId)
            if execution is None or execution.task is not task or execution.executor is None:
                return None
            await execution.publish("progress", "canceling")
            execution.prepared.ctx.signal.set()
            return "canceling"

    async def emitFromTask(self, ref: RunRef, message: str, *, requires_attention: bool = True,
                           sender: ToolRef | None = None) -> bool:
        async with self._lock:
            execution = self._runs.get(ref.run_id)
            if (execution is None or execution.record.run_ref != ref or execution.task.status != "running"
                    or execution.prepared.ctx.signal.is_set() or sender is not None and sender.scope != ref.run_id):
                return False
            safe = self.conversation.redact(message)
            await execution.publish("message" if requires_attention else "progress", "running",
                                attention=safe if requires_attention else None, summary=None if requires_attention else safe,
                                event_id=f"{ref.run_id}:message-parent:{sender.tool_call_id}" if sender is not None else None)
            return True

    @property
    def executors_idle(self) -> bool:
        return not (self._foreground or self._runs or self._monitors)

    async def wait_executors(self, previous: set[str]) -> None:
        """等待本轮代理和监控完成停止钩子及资源回收，保留任务管理器供下一轮使用。"""
        active = [item.executor for group in (self._monitors, self._runs)
                  for key, item in group.items() if key not in previous and item.executor is not None]
        if active:
            await asyncio.gather(*(asyncio.shield(task) for task in active))

    async def close(self, *, preserve_manual: bool = False) -> None:
        from .run_agent import closePreparedAgentMcp

        self._closed = True
        # 先停止并等待所有监控，再快照仍活跃的执行器，保持原有关闭顺序。
        groups: tuple[Mapping[str, _MonitorExecution | _Execution], ...] = (self._monitors, self._runs)
        for group in groups:
            active = tuple(group.values())
            for execution in active:
                if isinstance(execution, _Execution) and execution.executor is None:
                    await closePreparedAgentMcp(execution.prepared)
                    continue
                try:
                    await self.cancel(execution.task.id)
                except Exception as error:
                    self.conversation.blocked = True
                    self.background.fail(error)
                    signal = execution.signal if isinstance(execution, _MonitorExecution) else execution.prepared.ctx.signal
                    signal.set()
            await asyncio.gather(*(item.executor for item in active if item.executor is not None))
        if not self.conversation.blocked and not preserve_manual:
            for task in self.running():
                if task.kind == "manual":
                    await self.cancel(task.id)
