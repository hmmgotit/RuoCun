"""管理后台任务和等待状态，并经已有的 SQLite 工作线程提交持久状态。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..json_codec import textJson
from ..session.contract import ArchiveImport, OutboxEvent, RunRecord, RunRef
from ..session.usage_scope import owner_fields, task_usage_owners
from ..tools.spill import spillOutput
from .background_types import (
    _SETTLED,
    BackgroundEvent,
    EventType,
    ExecutionEvent,
    ExecutionSnapshot,
    WaitHandle,
    WaitRequest,
    WaitTarget,
    isTerminal,
)

if TYPE_CHECKING:
    from ..session.conversation import Conversation

_WAKE_STATUSES = frozenset({"failed", "canceled", "interrupted", "unknown"})


def decode_snapshot(value: dict[str, Any]) -> ExecutionSnapshot:
    return ExecutionSnapshot(**value)


def _bound_snapshot(value: dict[str, Any], ref: RunRef, source: str) -> ExecutionSnapshot:
    snapshot = decode_snapshot(value)
    if snapshot.runId != ref.run_id or snapshot.taskId != ref.task_id:
        raise ValueError(f"后台{source}执行身份不匹配。")
    return snapshot


def decode_wait(value: dict[str, Any]) -> WaitHandle:
    raw = dict(value)
    raw["targets"] = tuple(WaitTarget(**target) for target in raw["targets"])
    return WaitHandle(**raw)


class BackgroundRuntime:
    def __init__(
        self, *, store: Conversation | None = None, workspaceRoot: str | Path = "."
    ) -> None:
        self.store, self.workspaceRoot = store, Path(workspaceRoot)
        self.sessionId = store.session_id if store is not None else str(uuid.uuid4())
        self.fault: BaseException | None = None
        self._materialFault: BaseException | None = None
        self.checkpointUnknown = False
        self.materialsVerified = store is None
        self._state = "idle"
        self._closed = False
        self._seq = 0
        self._runs: dict[str, ExecutionSnapshot] = {}
        self._usage_turns: dict[str, tuple[str, ...]] = {}
        self._latest: dict[str, str] = {}
        self._inbox: dict[str, BackgroundEvent] = {}
        self._waits: dict[str, WaitHandle] = {}
        self._ready: set[str] = set()
        self._readyResults: dict[str, tuple[str, dict[str, int]]] = {}
        self._consumed: set[str] = set()
        self._listeners: set[Callable[[], None]] = set()
        self._activated: set[str] = set()
        self._attachments: dict[str, str] = {}
        self._delivery: dict[str, tuple[str, ...]] = {}
        self.recoveredWait: WaitHandle | None = None
        self.counters = dict.fromkeys(
            [
                "waitsRegistered",
                "waitsReleased",
                "eventsDelivered",
                "eventsDeduplicated",
                "modelRequests",
                "modelRequestsWhileWaiting",
            ],
            0,
        )

    def _clear_runs(self) -> None:
        self._runs.clear()
        self._usage_turns.clear()
        self._latest.clear()
        self._inbox.clear()
        self._waits.clear()

    def _receive(self, event: BackgroundEvent, *, delivered: bool = False) -> None:
        if not delivered:
            self._inbox[event.eventId] = event
        self._seq = max(self._seq, event.seq)

    async def bind(self) -> dict[str, Any] | None:
        if self.store is None:
            return None
        view = await self.store.background_view()
        if view.missing_attachments:
            self._materialFault = self.fault = RuntimeError("后台结果附件缺失或变化，保留现场。")
            return None
        if self.fault is self._materialFault:
            self.fault = self._materialFault = None
        self._clear_runs()
        for record in view.runs:
            raw = record.snapshot.get("background_execution")
            if isinstance(raw, dict):
                snapshot = _bound_snapshot(raw, record.run_ref, "检查点")
                self._runs[snapshot.runId] = snapshot
                self._usage_turns[snapshot.runId] = task_usage_owners(record.snapshot)
                self._latest[snapshot.taskId] = snapshot.runId
        for event in view.pending_events:
            raw = event.snapshot
            snapshot = _bound_snapshot(raw["execution"], event.run_ref, "事件")
            self._receive(BackgroundEvent(
                self.sessionId, event.event_id, event.seq, cast(EventType, event.event_type),
                snapshot, raw.get("message"), bool(raw.get("requiresAttention")),
            ))
        saved = view.checkpoint.background if view.checkpoint is not None else None
        if saved:
            self._state = saved["state"]
            self._seq = max(self._seq, saved.get("seq", 0))
            if saved.get("wait"):
                handle = decode_wait(saved["wait"])
                if handle.sessionId != self.sessionId:
                    raise ValueError("等待会话身份不匹配。")
                self._waits[handle.waitId] = handle
                self.recoveredWait = handle
        self.materialsVerified = True
        self.store.bind_background(self)
        return saved

    def checkpoint(self) -> dict[str, Any]:
        wait = next(
            (handle for key, handle in self._waits.items() if key not in self._ready),
            None,
        )
        return {
            "sessionId": self.sessionId,
            "state": "waiting" if wait else self._state,
            "wait": asdict(wait) if wait else None,
            "seq": self._seq,
            "consumed": sorted(self._consumed),
        }

    def setState(self, state: str) -> None:
        self._state = state

    @property
    def consumed(self) -> tuple[str, ...]:
        return tuple(sorted(self._consumed))

    def stageConsumed(self, ids: list[str]) -> None:
        self._consumed.update(ids)

    def unstageConsumed(self, ids: list[str]) -> None:
        self._consumed.difference_update(ids)

    def stageDelivery(self, ids: list[str], message: dict[str, Any]) -> None:
        self.stageConsumed(ids)
        self._delivery[str(message["content"])] = tuple(ids)

    def consumedForMessages(self, messages: list[dict[str, Any]]) -> tuple[str, ...]:
        if not self._consumed:
            return ()
        represented: set[str] = set()
        # 先核对暂存的完整正文，避免重复解析此前已经交付的等待结果。
        pending = {body for body, _ in self._readyResults.values()} if self._readyResults else ()
        names = {
            call["id"]: call.get("function", {}).get("name")
            for message in messages
            for call in message.get("tool_calls", [])
        }
        for message in messages:
            content = message.get("content")
            if not isinstance(content, str):
                continue
            if message.get("role") == "user":
                represented.update(self._delivery.get(content, ()))
            elif (message.get("role") == "tool" and names.get(message.get("tool_call_id")) == "TaskWait"
                  and content in pending):
                try:
                    result = json.loads(content)
                    wait_id = result["waitId"]
                    body, events = self._readyResults[wait_id]
                    if wait_id not in self._ready or content != body or result["status"] != "ready":
                        continue
                    targets = self._waits[wait_id].targets
                    if [target["runId"] for target in result["targets"]] != [target.runId for target in targets]:
                        continue
                    represented.update(key for key, seq in events.items()
                                       if key in self._inbox and self._inbox[key].seq == seq)
                except (TypeError, ValueError, KeyError, AttributeError):
                    continue
        return tuple(sorted(represented & self._consumed))

    def renderResult(self, text: str) -> str:
        if self.store is None:
            return spillOutput(text, str(self.workspaceRoot), 24000)
        text = self.store.redact(text)
        if len(text.encode("utf-16-le")) // 2 <= 24000:
            return text
        from ..platform.windows.durable_file import atomic_publish, ensure_private_dir

        payload = text.encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        directory = self.store.directory / "results"
        ensure_private_dir(directory)
        file = directory / (digest + ".txt")
        atomic_publish(file, payload)
        self._attachments[str(file)] = digest
        return (
            spillOutput(text, str(self.workspaceRoot), 24000, persist=False)
            + f"\n[完整输出已持久保存：{file}]"
        )

    async def flushAttachments(self) -> None:
        if self.store is not None:
            for file, digest in tuple(self._attachments.items()):
                await self.store.register_background_attachment(file, digest)
                self._attachments.pop(file, None)

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def fail(self, error: BaseException) -> None:
        self.fault = error
        self._notify()

    async def attachFile(self, file: Path, expected: str) -> None:
        if self.store is None:
            return

        def verify() -> None:
            from ..platform.windows.durable_file import verify_private_file

            verify_private_file(file)
            digest = hashlib.sha256()
            with file.open("rb") as data:
                while chunk := data.read(65536):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise ValueError("后台结果附件与关闭收据摘要不符。")

        await asyncio.to_thread(verify)
        await self.store.register_background_attachment(str(file), expected)

    def _notify(self) -> None:
        for callback in tuple(self._listeners):
            callback()

    async def publish(
        self,
        event: ExecutionEvent,
        record: RunRecord | None = None,
        *,
        import_receipt: bool = False,
        require_commit: bool = False,
        archive_import: ArchiveImport | None = None,
    ) -> None:
        if self._closed or not event.snapshot.background:
            if require_commit:
                raise RuntimeError("后台事件通道不可用，未确认运行变更。")
            return
        snapshot = event.snapshot
        run_id = snapshot.runId
        old = self._runs.get(run_id)
        if import_receipt and (
            record is None
            or record.kind != "shell"
            or record.status != snapshot.status
            or event.type != snapshot.status
            or not record.snapshot.get("receipt_digest")
        ):
            raise ValueError("Shell终态导入缺少原运行关闭收据。")
        registering_monitor = snapshot.kind == "monitor" and snapshot.status == "launching" and event.type == "progress"
        if event.type != "started" and old is None and not import_receipt and not registering_monitor:
            if require_commit:
                raise RuntimeError("后台事件缺少已登记的同一运行。")
            return
        if old and old.status in _SETTLED and event.type != "unknown" and not import_receipt:
            self.counters["eventsDeduplicated"] += 1
            if require_commit:
                raise RuntimeError("后台运行已结算，拒绝新变更。")
            return
        if self.store is not None and snapshot.kind == "shell" and record is None:
            raise ValueError("持久Shell事件需要实际执行器的完整RunRecord。")
        produces = event.type not in {"started", "progress"} and (
            event.type != "message" or event.requiresAttention
        )
        try:
            snapshot = replace(snapshot, result=self.renderResult(snapshot.result) if snapshot.result is not None else None)
            message = self.renderResult(event.message) if event.message is not None else None
            seq = self._seq + 1
            data = record.snapshot if record is not None else {}
            owners = self._usage_turns.get(run_id, task_usage_owners(data))
            if not owners and event.type == "started":
                owners = task_usage_owners()
            if produces:
                event_id = event.eventId or (
                    run_id + ":terminal"
                    if event.type in _SETTLED
                    else run_id + ":" + event.type + ":" + uuid.uuid4().hex
                )
            saved = None
            if self.store is not None:
                execution = snapshot._projection()
                ref = RunRef(snapshot.taskId, run_id)
                output = OutboxEvent(
                    event_id, self.sessionId, ref, event.type,
                    {"execution": execution.copy(), "message": message, "requiresAttention": event.requiresAttention},
                    self.store.owner_epoch,
                ) if produces else None
                data = {**data, "background_execution": execution, **owner_fields(owners)}
                run = (replace(record, snapshot=data) if record is not None
                       else RunRecord(ref, snapshot.kind, snapshot.status, False, data))
                await self.flushAttachments()
                saved = await self.store.publish_background(run, output, archive_import=archive_import)
            self._runs[run_id] = snapshot
            self._usage_turns[run_id] = owners
            if event.type == "started" or snapshot.taskId not in self._latest:
                self._latest[snapshot.taskId] = run_id
            if produces:
                self._receive(BackgroundEvent(
                    self.sessionId, event_id, saved.seq if saved is not None else seq,
                    event.type, snapshot, message, event.requiresAttention,
                ), delivered=saved is not None and saved.delivered_revision is not None)
            self._gc()
            self._notify()
        except BaseException as error:
            self.fail(error)
            if require_commit or isinstance(error, asyncio.CancelledError):
                raise

    def snapshot(self, task_id: str) -> ExecutionSnapshot | None:
        if (snapshot := self._runs.get(self._latest.get(task_id, ""))) is not None:
            return snapshot
        alias = self._runs.get(task_id)
        return alias if alias is not None and alias.kind == "shell" else None

    def snapshots(self) -> list[ExecutionSnapshot]:
        return [snapshot for key in self._latest.values() if (snapshot := self._runs.get(key)) is not None]

    def running(self) -> list[ExecutionSnapshot]:
        return [
            snapshot
            for snapshot in self.snapshots()
            if snapshot.status in {"launching", "running", "canceling"}
        ]

    def events(self) -> list[BackgroundEvent]:
        return list(self._inbox.values())

    def pending_usage_turns(self) -> tuple[str | None, ...]:
        return tuple(dict.fromkeys(owner for event in self._inbox.values()
                                   for owner in self._usage_turns.get(event.snapshot.runId, ()) or (None,)))

    def acknowledge(self, ids: list[str]) -> None:
        self.unstageConsumed(ids)
        for event_id in ids:
            if self._inbox.pop(event_id, None) is not None:
                self.counters["eventsDelivered"] += 1
        self._delivery = {
            message: ids
            for message, ids in self._delivery.items()
            if not self._consumed.isdisjoint(ids)
        }
        self._gc()

    def prepare(self, request: WaitRequest) -> tuple[WaitHandle, bool]:
        ids = dict.fromkeys(request["ids"])
        if not ids or len(ids) > 32 or request["mode"] not in {"any", "all"}:
            raise ValueError("TaskWait 需要 1–32 个不同任务 ID及any/all模式。")
        targets: dict[WaitTarget, None] = {}
        for task_id in ids:
            snapshot = self.snapshot(task_id)
            if snapshot is None or not snapshot.background:
                raise ValueError(f"不可等待任务 {task_id}:不是当前会话的后台执行。")
            if snapshot.status in {"unknown", "interrupted"}:
                raise ValueError(f"任务 {task_id} 需要恢复核实，不能等待未知执行。")
            targets[WaitTarget(snapshot.taskId, snapshot.runId)] = None
        handle = WaitHandle(
            str(uuid.uuid4()),
            self.sessionId,
            tuple(targets),
            request["mode"],
            self._seq,
        )
        self._waits[handle.waitId] = handle
        self.counters["waitsRegistered"] += 1
        return handle, self.ready(handle)

    def ready(self, handle: WaitHandle) -> bool:
        if handle.waitId not in self._waits or handle.sessionId != self.sessionId:
            raise ValueError("等待已失效。")
        # 先核对所有运行身份。即使一个目标已失败，也不能跳过后续失效的目标。
        try:
            statuses = {self._runs[target.runId].status for target in handle.targets}
        except KeyError:
            raise ValueError("等待目标已失效。") from None
        if not statuses.isdisjoint(_WAKE_STATUSES):
            return True
        for event in self._inbox.values():
            if event.requiresAttention or event.type in {"failed", "canceled"}:
                return True
        return statuses <= {"completed"} if handle.mode == "all" else "completed" in statuses

    def result(self, handle: WaitHandle) -> list[ExecutionSnapshot]:
        return [self._runs[target.runId] for target in handle.targets]

    def resultEventIds(self, handle: WaitHandle) -> list[str]:
        if not self._inbox:
            return []
        targets = ((handle.targets[0].runId,) if len(handle.targets) == 1
                   else {target.runId for target in handle.targets})
        return [event.eventId for event in self._inbox.values()
                if event.type != "message" and event.snapshot.runId in targets]

    def markReady(self, handle: WaitHandle) -> None:
        self._ready.add(handle.waitId)

    def rememberReadyResult(
        self, handle: WaitHandle, body: str, ids: list[str]
    ) -> None:
        self._readyResults[handle.waitId] = (
            body,
            {event_id: self._inbox[event_id].seq for event_id in ids},
        )

    def activate(self, handle: WaitHandle) -> None:
        if handle.waitId not in self._waits:
            raise ValueError("等待已失效。")
        self._activated.add(handle.waitId)

    def modelRequested(self) -> None:
        self.counters["modelRequests"] += 1
        if self._activated:
            self.counters["modelRequestsWhileWaiting"] += 1

    def release(self, handle: WaitHandle) -> None:
        self._ready.discard(handle.waitId)
        self._readyResults.pop(handle.waitId, None)
        self._activated.discard(handle.waitId)
        if self._waits.pop(handle.waitId, None) is not None:
            self.counters["waitsReleased"] += 1
        self._gc()

    @property
    def activeWaits(self) -> int:
        return len(self._waits)

    def _gc(self) -> None:
        if len(self._runs) <= 200:
            return
        pinned = {
            target.runId for wait in self._waits.values() for target in wait.targets
        }
        pinned.update(event.snapshot.runId for event in self._inbox.values())
        finished = [
            snapshot
            for snapshot in self._runs.values()
            if isTerminal(snapshot.status) and snapshot.runId not in pinned
        ]
        for snapshot in finished[:-200]:
            self._runs.pop(snapshot.runId, None)
            if self._latest.get(snapshot.taskId) == snapshot.runId:
                self._latest.pop(snapshot.taskId, None)

    def reset(self) -> None:
        # 后面会清空所有运行，不需要为每个等待都重新筛选可回收任务。
        self.counters["waitsReleased"] += len(self._waits)
        self._readyResults.clear()
        self._consumed.clear()
        self._ready.clear()
        self._activated.clear()
        self._clear_runs()
        self._notify()

    def dispose(self) -> None:
        self._closed = True
        self.reset()
        self._listeners.clear()


class WaitControl:
    def __init__(self, runtime: BackgroundRuntime) -> None:
        self.runtime = runtime
        self.handle: WaitHandle | None = None
        self._ready = False
        self._consumed: list[str] = []

    def request(self, request: WaitRequest) -> str:
        self.rollback()
        self.handle, self._ready = self.runtime.prepare(request)
        if self._ready:
            self._consumed = self.runtime.resultEventIds(self.handle)
            self.runtime.markReady(self.handle)
            self.runtime.stageConsumed(self._consumed)
        body = textJson({
            "status": "ready" if self._ready else "waiting",
            "waitId": self.handle.waitId,
            "mode": self.handle.mode,
            "targets": [
                snapshot._projection() for snapshot in self.runtime.result(self.handle)
            ],
        })
        if self._ready:
            self.runtime.rememberReadyResult(self.handle, body, self._consumed)
        return body

    def commit(self) -> WaitHandle | None:
        if self.runtime.store is not None and not self.runtime._inbox.keys().isdisjoint(self._consumed):
            raise RuntimeError("TaskWait结果尚未获得已保存消息确认。")
        handle, self.handle = self.handle, None
        self.runtime.acknowledge(self._consumed)
        self._consumed = []
        if handle is not None and self._ready:
            self.runtime.release(handle)
            return None
        return handle

    def rollback(self) -> None:
        self.runtime.unstageConsumed(self._consumed)
        if self.handle is not None:
            self.runtime.release(self.handle)
        self.handle = None
        self._consumed = []

    @property
    def pending(self) -> bool:
        return self.handle is not None


_current: ContextVar[WaitControl | None] = ContextVar("ruocun-task-wait", default=None)


def currentWaitControl() -> WaitControl | None:
    return _current.get()


@contextmanager
def wait_scope(runtime: BackgroundRuntime) -> Iterator[WaitControl]:
    control = WaitControl(runtime)
    token = _current.set(control)
    try:
        yield control
    finally:
        if not runtime.checkpointUnknown:
            control.rollback()
        _current.reset(token)
