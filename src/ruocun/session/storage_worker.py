"""用一个专属线程串行执行会话 SQLite 工作。

上层提交操作后可取消等待，已接纳的数据库工作仍继续执行。检查点等操作通过原请求身份和持久回执核对，从而区分完成、失败和结果未知。
"""

from __future__ import annotations

import asyncio
import copy
import threading
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Concatenate, Generic, Literal, ParamSpec, TypeVar, Unpack

from .contract import (
    ArchiveImport,
    ArchiveRewrite,
    Checkpoint,
    CheckpointOperation,
    DbOwner,
    IdentityProvider,
    Intent,
    OutboxEvent,
    RecoveryDecision,
    RecoveryReceipt,
    RunRecord,
    RunRef,
    RuntimeRecord,
    StoragePort,
    StoreError,
    ToolRef,
    ToolResult,
    _ArchiveOptions,
    _checkpoint_id,
    _WriteOptions,
    archive_request_digest,
    checkpoint_request_digest,
)
from .sqlite_port import CommitUnconfirmedError, RollbackError

_T = TypeVar("_T")
_P = ParamSpec("_P")
_Operation = Callable[[StoragePort, DbOwner], _T]
_State = Literal["pending", "committed", "failed", "outcome_unknown"]


async def _wait_without_cancelling(future: Future[_T]) -> _T:
    wrapped = asyncio.wrap_future(future)
    try:
        return await asyncio.shield(wrapped)
    except asyncio.CancelledError:
        # 调用方取消等待后，数据库线程仍处理已接纳的工作。
        # 收取迟到的异常，避免无人等待的 Future 触发未处理异常日志。
        wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise


def _uncertain(exc: BaseException) -> bool:
    # 未分类的异常也可能发生在提交之后。
    # 缺少确认时保留结果未知状态，等待原请求的证据。
    return not isinstance(exc, StoreError) or isinstance(exc, (CommitUnconfirmedError, RollbackError))


def _outcome(future: Future[_T]) -> tuple[_State, _T | None, BaseException | None]:
    if not future.done():
        return "pending", None, None
    try:
        return "committed", future.result(), None
    except BaseException as exc:
        return ("outcome_unknown" if _uncertain(exc) else "failed"), None, exc


@dataclass(frozen=True)
class CheckpointStatus:
    state: _State
    revision: int | None = None
    error: BaseException | None = None


@dataclass(frozen=True)
class CheckpointHandle:
    operation_id: str
    request_digest: str
    _future: Future[int]

    async def wait(self) -> int:
        """取消只停止本次等待，数据库线程继续处理已经接纳的请求。"""
        return await _wait_without_cancelling(self._future)

    def status(self) -> CheckpointStatus:
        return CheckpointStatus(*_outcome(self._future))


@dataclass(frozen=True)
class OperationStatus:
    state: _State
    error: BaseException | None = None


@dataclass(frozen=True)
class OperationHandle(Generic[_T]):
    """跟踪已接纳的工作。归档运行和结果写入另外保存持久回执。"""

    operation_id: str
    _future: Future[_T]
    request_digest: str | None = None

    async def wait(self) -> _T:
        return await _wait_without_cancelling(self._future)

    def status(self) -> OperationStatus:
        state, _, error = _outcome(self._future)
        return OperationStatus(state, error)


def _reader(
    select: Callable[[StoragePort], Callable[_P, _T]], *, snapshot: bool = False,
) -> Callable[Concatenate[StorageWorker, _P], Coroutine[Any, Any, _T]]:
    """归档在存储线程完成快照，账本的只读视图直接交付。"""
    async def read(worker: StorageWorker, /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        return await worker._read(lambda port, _: select(port)(*args, **kwargs), snapshot=snapshot)

    return read


class StorageWorker:
    """在自己的线程上创建、操作和关闭同一个 StoragePort。"""

    def __init__(self, factory: Callable[[], tuple[StoragePort, DbOwner]]) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ruocun-db")
        self._opening = self._executor.submit(factory)
        self._lock = threading.Lock()
        self._jobs: dict[str, CheckpointHandle] = {}
        self._closed = False
        self._close_future: Future[None] | None = None
        # 该字段只由专属数据库线程读写。
        self._write_fault: BaseException | None = None

    @classmethod
    def open(
        cls, session_dir: Path, session_id: str, cwd: Path, runtime: RuntimeRecord,
        identities: IdentityProvider | None = None,
    ) -> StorageWorker:
        """在数据库线程上建立端口并取得会话所有权，此后的操作都运行在同一个线程。"""
        return cls._connect(session_dir, session_id, cwd, runtime, identities, restoring=False)

    @classmethod
    def _connect(cls, session_dir: Path, session_id: str, cwd: Path, runtime: RuntimeRecord,
                 identities: IdentityProvider | None = None, *, restoring: bool) -> StorageWorker:
        from .durable_store import DurableStore
        from .process_identity import RealIdentityProvider

        def factory() -> tuple[StoragePort, DbOwner]:
            provider = identities or RealIdentityProvider()
            port = DurableStore(session_dir, session_id, cwd, runtime, provider)
            # 会话恢复在申领完成后立即取最新视图，不复用旧附件或先前的执行状态。
            if restoring:
                return port, port.open_or_claim(provider.current(), _defer_view=True)
            owner, _ = port.open_or_claim(provider.current())
            return port, owner

        return cls(factory)

    def _run_owned(self, operation: _Operation[_T], *, closing: bool = False) -> _T:
        """写入和关闭先取得端口及所有权。未决写入不阻止关闭。"""
        if not closing and self._write_fault is not None:
            raise StoreError("存储结果未确认或发生数据库错误；拒绝后续写入。") from self._write_fault
        try:
            port, owner = self._opening.result()
            return operation(port, owner)
        except BaseException as exc:
            # 明确的契约拒绝没有提交事务，可以接受后续写入。
            if not closing and _uncertain(exc):
                self._write_fault = exc
            raise

    def _ensure_open(self) -> None:
        if self._closed:
            raise StoreError("会话存储线程已关闭。")

    async def _read(self, operation: _Operation[_T], *, snapshot: bool = False) -> _T:
        def read() -> _T:
            result = operation(*self._opening.result())
            return copy.deepcopy(result) if snapshot else result

        with self._lock:
            self._ensure_open()
            future = self._executor.submit(read)
        return await _wait_without_cancelling(future)

    def _enqueue_write(
        self, operation: _Operation[_T], *,
        operation_id: str | None = None, request_digest: str | None = None,
    ) -> OperationHandle[_T]:
        with self._lock:
            self._ensure_open()
            return OperationHandle(operation_id or str(uuid.uuid4()),
                                   self._executor.submit(self._run_owned, operation), request_digest)

    def enqueue_intent(self, intent: Intent) -> OperationHandle[ToolResult | None]:
        accepted = copy.deepcopy(intent)
        return self._enqueue_write(lambda port, owner: copy.deepcopy(port.commit_intent(owner, accepted)))

    def enqueue_file_evidence(self, ref: ToolRef, evidence: dict[str, Any]) -> OperationHandle[None]:
        saved = copy.deepcopy(evidence)
        return self._enqueue_write(lambda port, owner: port.commit_file_evidence(owner, ref, saved))

    def enqueue_file_observation(self, ref: ToolRef, evidence: dict[str, Any],
                                 observation: dict[str, str]) -> OperationHandle[None]:
        saved, observed = copy.deepcopy((evidence, observation))
        return self._enqueue_write(lambda port, owner: port.commit_file_observation(owner, ref, saved, observed))

    def enqueue_file_merge_intent(self, input_id: str, ref: ToolRef, evidence: dict[str, Any],
                                  observed_sha256: str, merged_sha256: str) -> OperationHandle[bool]:
        saved = copy.deepcopy(evidence)
        return self._enqueue_write(lambda port, owner: port.commit_file_merge_intent(
            owner, input_id, ref, saved, observed_sha256, merged_sha256))

    def enqueue_foreground_recovery(self, marker: dict[str, Any]) -> OperationHandle[None]:
        saved = copy.deepcopy(marker)
        return self._enqueue_write(lambda port, owner: port.mark_foreground_recovery(owner, saved))

    def enqueue_claim_recovery_attempt(self, input_id: str) -> OperationHandle[bool]:
        return self._enqueue_write(lambda port, owner: port.claim_recovery_attempt(owner, input_id))

    def enqueue_finish_recovery_attempt(self, input_id: str, summary: str) -> OperationHandle[None]:
        return self._enqueue_write(lambda port, owner: port.finish_recovery_attempt(owner, input_id, summary))

    def _enqueue_archive(
        self, commit: Callable[[StoragePort, DbOwner, _WriteOptions], _T],
        run: RunRecord | None, event: OutboxEvent | None, tool_ref: ToolRef | None, result: ToolResult | None,
        /, *, operation_id: str | None = None, archive_rewrite: ArchiveRewrite | None = None,
        archive_import: ArchiveImport | None = None,
    ) -> OperationHandle[_T]:
        """运行与工具结果都从已冻结的请求计算回执，旧端口不接收归档参数。"""
        rewrite, imported = copy.deepcopy((archive_rewrite, archive_import))
        digest = archive_request_digest(run, event, tool_ref=tool_ref, result=result,
                                        archive_rewrite=rewrite, archive_import=imported)
        op_id = operation_id or "run-v1:" + uuid.uuid4().hex
        options: _WriteOptions = {"operation_id": op_id, "archive_rewrite": rewrite, "archive_import": imported}
        return self._enqueue_write(
            lambda port, owner: commit(port, owner, options if hasattr(port, "lookup_archive_operation") else {}),
            operation_id=op_id, request_digest=digest,
        )

    def enqueue_result_and_event(
        self, tool_ref: ToolRef, result: ToolResult,
        run_update: RunRecord | None, event: OutboxEvent | None,
        **options: Unpack[_WriteOptions],
    ) -> OperationHandle[None]:
        ref, saved_result, run, saved_event = copy.deepcopy((tool_ref, result, run_update, event))
        return self._enqueue_archive(
            lambda port, owner, options: port.commit_result_and_event(owner, ref, saved_result, run, saved_event, **options),
            run, saved_event, ref, saved_result, **options,
        )

    def enqueue_run_event(
        self, run_update: RunRecord, event: OutboxEvent | None, **options: Unpack[_WriteOptions],
    ) -> OperationHandle[OutboxEvent | None]:
        run, saved_event = copy.deepcopy((run_update, event))
        return self._enqueue_archive(
            lambda port, owner, options: port.commit_run_event(owner, run, saved_event, **options),
            run, saved_event, None, None, **options,
        )

    def enqueue_attachment(self, file: str, digest: str) -> OperationHandle[None]:
        return self._enqueue_write(lambda port, owner: port.add_attachment(owner, file, digest))

    def enqueue_prepare_shell(
        self, tool_ref: ToolRef, run_ref: RunRef, snapshot: dict[str, Any]
    ) -> OperationHandle[RunRecord]:
        ref, execution, payload = copy.deepcopy((tool_ref, run_ref, snapshot))
        return self._enqueue_write(lambda port, owner: port.prepare_shell(owner, ref, execution, payload))

    def enqueue_shell_retirement(self, run_ref: RunRef, directory_identity: tuple[int, int]) -> OperationHandle[None]:
        return self._enqueue_write(lambda port, owner: port.retire_shell_history(owner, run_ref, directory_identity))

    def enqueue_finish_shell_retirement(self, run_id: str) -> OperationHandle[None]:
        return self._enqueue_write(lambda port, owner: port.finish_shell_retirement(owner, run_id))

    async def pending_shell_retirements(self) -> dict[str, dict[str, Any]]:
        return await self._read(lambda port, _: port.pending_shell_retirements())

    def enqueue_shell_run(self, run: RunRecord) -> OperationHandle[None]:
        saved = copy.deepcopy(run)
        return self._enqueue_write(lambda port, owner: port.commit_shell_run(owner, saved))

    def enqueue_prepare_recovery(self, material_errors: dict[str, str] | None = None) -> OperationHandle[None]:
        saved = copy.deepcopy(material_errors)
        return self._enqueue_write(lambda port, owner: port.prepare_recovery(owner, saved))

    def enqueue_recovery(
        self, decision: RecoveryDecision, expected_revision: int, checkpoint: Checkpoint,
    ) -> OperationHandle[RecoveryReceipt]:
        saved, candidate = copy.deepcopy((decision, checkpoint))
        return self._enqueue_write(
            lambda port, owner: port.commit_recovery(owner, saved, expected_revision, candidate)
        )

    def enqueue_checkpoint(
        self,
        expected_revision: int,
        checkpoint: Checkpoint,
        consumed_event_ids: tuple[str, ...],
        *,
        operation_id: str | None = None,
        **options: Unpack[_ArchiveOptions],
    ) -> CheckpointHandle:
        # 冻结的数据类内部可能仍引用可变的消息或用量字典。
        # 先复制参数，再计算摘要和入队，确保提交的请求与摘要对应。
        checkpoint = copy.deepcopy(checkpoint)
        if options:
            # 旧端口只接收实际参与改写的参数。
            if options.get("archive_rewrite") is None:
                options.pop("archive_rewrite", None)
            if options.get("archive_import") is None:
                options.pop("archive_import", None)
            options = copy.deepcopy(options)
        consumed_event_ids = tuple(consumed_event_ids)
        digest = checkpoint_request_digest(expected_revision, checkpoint, consumed_event_ids, **options)
        op_id = _checkpoint_id(operation_id, digest)
        with self._lock:
            self._ensure_open()
            existing = self._jobs.get(op_id)
            if existing is not None:
                if existing.request_digest != digest:
                    raise StoreError("检查点操作 ID 内容冲突。")
                if existing.status().state != "failed":
                    return existing
                # 已明确拒绝或回滚的请求没有提交回执。
                # 修复原因后，可再次提交同一批暂存事件。
                self._jobs.pop(op_id)

            def commit(port: StoragePort, owner: DbOwner) -> int:
                return port.commit_checkpoint_ack(owner, expected_revision, checkpoint, consumed_event_ids,
                                                  operation_id=op_id, **options)

            handle = CheckpointHandle(op_id, digest, self._executor.submit(self._run_owned, commit))
            self._jobs[op_id] = handle
            return handle

    # 只读端口公开的签名同时约束线程接口，只有归档值需要跨线程复制。
    archive_projection = _reader(lambda port: port.archive_projection, snapshot=True)
    archive_scopes = _reader(lambda port: port.archive_scopes, snapshot=True)
    archive_list = _reader(lambda port: port.archive_list, snapshot=True)
    archive_read = _reader(lambda port: port.archive_read, snapshot=True)
    archive_export = _reader(lambda port: port.archive_export, snapshot=True)
    archive_branch = _reader(lambda port: port.archive_branch, snapshot=True)
    lookup_archive_operation = _reader(lambda port: port.lookup_archive_operation, snapshot=True)

    async def archive_activity(self, scope: str, offset: int) -> tuple[list[dict[str, Any]], int | None]:
        """整页校验后，仅把子代理实际消费的消息和游标复制出存储线程。"""
        def read(port: StoragePort, _: DbOwner) -> tuple[list[dict[str, Any]], int | None]:
            page = port.archive_export(scope, offset=offset, limit=100, versions=False)
            return page["messages"], page["next_offset"]

        return await self._read(read, snapshot=True)

    load_recovery_view = _reader(lambda port: port.load_recovery_view)
    read_pending_events = _reader(lambda port: port.read_pending_events)

    async def lookup_checkpoint_operation(
        self, operation_id: str, *, request_digest: str | None = None
    ) -> CheckpointOperation | None:
        return await self._read(
            lambda port, owner: port.lookup_checkpoint_operation(owner, operation_id, request_digest=request_digest)
        )

    async def close(self) -> None:
        """处理完已接纳的工作后，在数据库线程释放会话所有权并关闭连接。"""
        with self._lock:
            if self._close_future is None:
                self._closed = True
                self._close_future = self._executor.submit(self._run_owned, lambda port, owner: port.close(owner), closing=True)
            future = self._close_future
        try:
            await _wait_without_cancelling(future)
        finally:
            # 等待取消后，已排队的关闭操作仍会继续。
            # 让数据库线程自行收尾，避免事件循环阻塞在待完成的工作上。
            self._executor.shutdown(wait=False)
