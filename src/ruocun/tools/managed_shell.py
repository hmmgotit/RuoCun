"""控制器管理命令的启动、转后台和取消。

运行记录保存执行意图、控制权和用户决定。runner 执行实际命令、保存输出，
并发布签名状态和终态收据供控制器核实。
"""
from __future__ import annotations

import asyncio
import codecs
import hashlib
import os
import secrets
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, cast

from ..platform.process_tree import (
    ForegroundResult,
    OutputCallback,
    ShellLaunchUnconfirmed,
    ShellOutputDenied,
    scrubbed_env,
)
from ..platform.sandbox import SandboxUnavailable, sandboxExecutionPlan
from ..platform.shell_lifetime import ShellLease
from ..platform.shell_plan import ShellExecutionPlan
from ..platform.windows.durable_file import (
    PrivateDirectory,
    atomic_publish,
    ensure_private_dir,
    local_path,
    sync_directory,
    verify_private_file,
)
from ..platform.windows.sandbox import windowsSandboxWaitsForWorkload
from ..session.contract import SHELL_LOG_FILES, RunRecord, RunRef
from ..session.process_identity import identity_alive, process_identity
from ..version import __version__
from .shell_runner import (
    CONTROL_FIELDS,
    EXECUTION_FIELDS,
    LOG_BLOCK,
    PROTOCOL_VERSION,
    TERMINAL,
    digest,
    identity,
    package_files,
    parse_plan,
    plan_payload,
    read_document,
    read_signed,
    require_match,
    validate_manifest,
    validate_terminal,
    write_signed,
)
from .types import ToolRejected

if TYPE_CHECKING:
    from ..agent.background_runtime import BackgroundRuntime

_T = TypeVar("_T")
_READ_LIMIT = 16000
_RUN_ERRORS = (OSError, ValueError, RuntimeError)
_FINISHED = TERMINAL | {"failed-before-grant"}
_CONFIRMABLE = TERMINAL | {"running", "canceling"}
_RUN_FILES = (*SHELL_LOG_FILES, "runner.log", "runner-state.json", "manifest.json", "terminal.json",
              "grant.json", "start.claim", "cancel.json", "capability")
_STREAMS: tuple[Literal["stdout", "stderr"], ...] = ("stdout", "stderr")


class ShellRunStore(Protocol):
    def redact(self, text: str) -> str: ...
    async def prepare(self, run_ref: RunRef, snapshot: dict[str, Any]) -> RunRecord: ...
    async def commit(self, record: RunRecord) -> None: ...
    async def recover(self) -> tuple[RunRecord, ...]: ...
    async def pending_shell_retirements(self) -> dict[str, dict[str, Any]]: ...
    async def finish_shell_retirement(self, run_id: str) -> None: ...


class _Terminal(dict[str, Any]):
    """与原回执保持相同的映射内容，校验凭据独立于签名字段。"""

    __slots__ = ("fingerprint", "blocks")

    def __init__(self, receipt: dict[str, Any], fingerprint: str, blocks: dict[str, bytes]) -> None:
        super().__init__(receipt)
        self.fingerprint = fingerprint
        self.blocks = blocks


@dataclass(slots=True)
class _Run:
    record: RunRecord
    manifest: dict[str, Any]
    capability: bytes
    terminal: _Terminal | None = None
    window: tuple[int, int] = (0, 0)
    live: tuple[int, int] = (0, 0)
    poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    publication_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    foreground_control: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def directory(self) -> Path:
        return local_path(Path(self.record.snapshot["run_dir"]))

    def control(self, action: str | None = None) -> dict[str, Any]:
        """启动许可绑定完整运行身份，后续控制消息只绑定协议规定的控制字段。"""
        snapshot = self.record.snapshot
        fields = EXECUTION_FIELDS if action is None else CONTROL_FIELDS
        payload = {key: self.manifest[key] for key in fields}
        if action is not None:
            payload["action"] = action
        return {**payload, "control_epoch": snapshot["control_epoch"], "owner_identity": snapshot["owner_identity"]}


@dataclass(frozen=True)
class BackgroundShellStatus:
    run_id: str
    status: str
    description: str
    sandbox_enabled: bool | None


class ManagedShellManager:
    def __init__(
        self, session_dir: Path, session_id: str, store: ShellRunStore, *,
        runner_command: Sequence[str] | None = None, helper_command: Sequence[str] | None = None,
    ) -> None:
        self.directory, self.session_id, self.store = local_path(session_dir), session_id, store
        self.runner_command = tuple(runner_command) if runner_command is not None else (
            sys.executable, "-I", "-X", "utf8", "-m", "ruocun", "--ruocun-shell-runner")
        self.helper_command = tuple(helper_command) if helper_command is not None else None
        self._runs: dict[str, _Run] = {}
        self._leases: dict[str, ShellLease] = {}
        self._launchers: dict[str, subprocess.Popen[bytes]] = {}
        self._ports: set[asyncio.Task[Any]] = set()
        self._foreground: str | None = None
        self._closed = False
        self._background: BackgroundRuntime | None = None
        self.recovery_errors: dict[str, str] = {}
        self.retirement_errors: dict[str, str] = {}
        self._recovery_unconfirmed = False

    @asynccontextmanager
    async def recovery_decision_scope(self) -> AsyncIterator[None]:
        """用户确认恢复决定时，阻止同一运行的观察者并发更新。确认记录与执行进程签发的终态收据各自独立。"""
        entries = tuple(self._runs.values())
        acquired: list[_Run] = []
        try:
            for entry in entries:
                await entry.publication_lock.acquire()
                acquired.append(entry)
            yield
        finally:
            try:
                by_id = {record.run_ref.run_id: record for record in await self.store.recover()}
                for entry in entries:
                    record = by_id.get(entry.record.run_ref.run_id)
                    if record is not None and record.snapshot.get("resolved_by_user"):
                        entry.record = record
            except BaseException:
                self._recovery_unconfirmed = True
                raise
            finally:
                for entry in reversed(acquired):
                    entry.publication_lock.release()

    async def _port(
        self, operation: Callable[..., _T], *args: Any,
        on_success: Callable[[_T], None] | None = None, **kwargs: Any,
    ) -> _T:
        task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        self._ports.add(task)

        def done(future: asyncio.Task[_T]) -> None:
            self._ports.discard(future)
            # 调用方取消等待后，仍须接收成功启动的进程句柄或取走异常。
            if not future.cancelled() and future.exception() is None and on_success is not None:
                on_success(future.result())

        task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _commit(self, entry: _Run, *, status: str | None = None, **snapshot: Any) -> None:
        # 先推进内存中的运行记录。已接收的数据库写入可能在协程取消后完成。
        entry.record = replace(entry.record, status=status or entry.record.status,
                               snapshot={**entry.record.snapshot, **snapshot})
        await self.store.commit(entry.record)

    def _validate_state(self, entry: _Run, state: dict[str, Any]) -> None:
        require_match(state, entry.manifest, EXECUTION_FIELDS, "runner响应执行身份不匹配。")
        current = state.get("runner_identity")
        identity(current)
        recorded = entry.record.snapshot.get("runner_identity")
        if recorded is not None and current != recorded:
            raise ValueError("runner身份已改变，拒绝接管新进程。")
        epoch = state.get("control_epoch")
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < entry.record.snapshot["control_epoch"]:
            raise ValueError("runner响应控制租约已过期。")

    def _state(self, entry: _Run) -> dict[str, Any]:
        state = read_signed(entry.directory / "runner-state.json", entry.capability)
        self._validate_state(entry, state)
        return state

    def _terminal(self, entry: _Run) -> _Terminal | None:
        if entry.terminal is not None:
            return entry.terminal
        directory = entry.directory
        file = local_path(directory / "terminal.json")
        if not file.exists():
            return None
        source = hashlib.sha256()
        receipt = read_signed(file, entry.capability, capture=source.update)
        known_identity = entry.record.snapshot.get("runner_identity")
        if known_identity is None:
            known_identity = self._state(entry)["runner_identity"]
        blocks: dict[str, bytes] = {}
        validate_terminal(receipt, entry.manifest, directory, known_identity, blocks)
        published = read_signed(directory / "runner-state.json", entry.capability)
        if published.get("phase") != "terminal":
            if identity_alive(identity(receipt["runner_identity"])):
                return None
            # runner 可能在签发收据后、更新状态镜像前退出。核实原执行及控制身份，
            # 再同步目录，确认原子替换可持久恢复，即使发布端来不及同步。
            self._validate_state(entry, published)
            if any(published.get(name) != receipt.get(name)
                   for name in ("runner_identity", "owner_identity", "control_epoch")):
                raise RuntimeError("runner终态收据与原控制状态不匹配。")
            with PrivateDirectory(directory):
                sync_directory(directory)
        elif (published.get("status") != receipt.get("status")
                or published.get("logs") != receipt.get("logs") or published.get("closed") is not True):
            raise RuntimeError("runner终态收据发布确认不匹配。")
        return _Terminal(receipt, source.hexdigest(), blocks)

    async def _load_terminal(self, entry: _Run, *, recover: bool = False) -> dict[str, Any] | None:
        """读取并验证签名收据，存在时提交终态。验证或提交失败均向调用者传播。"""
        terminal = await self._port(self._terminal, entry)
        if terminal is None:
            return None
        await self._accept_terminal(entry, terminal, recover=recover)
        return terminal

    async def _accept_terminal(self, entry: _Run, terminal: _Terminal, *, recover: bool = False) -> None:
        receipt, fingerprint = terminal, terminal.fingerprint
        # 认证、控制状态核验和提交之间不得将另一份文件的摘要记到这个结果上。
        if (entry.record.snapshot.get("receipt_digest", fingerprint) != fingerprint
                or hashlib.sha256(read_document(entry.directory / "terminal.json")).hexdigest() != fingerprint):
            raise ValueError("runner终态收据在核验后发生变化。")
        if lease := self._leases.pop(entry.record.run_ref.run_id, None):
            lease.finish()
        entry.terminal = terminal
        metadata: dict[str, Any] = {
            "phase": "terminal", "receipt_digest": fingerprint,
            "runner_identity": receipt["runner_identity"], "code": receipt.get("code"), "closed": True,
        }
        if "tool_result" not in entry.record.snapshot:
            if entry.record.snapshot.get("retire_unsandboxed") is True:
                metadata["tool_result"] = "旧无沙箱命令已退出，未重新执行。"
            elif recover:
                status = {"completed": "完成", "failed": "失败", "canceled": "取消"}[receipt["status"]]
                metadata["tool_result"] = (
                    f"原Shell执行已{status}（退出码 {receipt['code']}），任务id: {entry.record.run_ref.run_id}。"
                    "使用BashOutput读取输出；未重新执行命令。"
                )
        await self._commit(entry, status=receipt["status"], **metadata)

    @staticmethod
    def _recovery_ack(run_id: str) -> str:
        return f"原Shell执行已恢复，任务id: {run_id}。使用BashOutput读取输出；未重新执行命令。"

    async def _unknown(self, entry: _Run, error: BaseException) -> None:
        if entry.record.status in _FINISHED:
            return
        await self._commit(entry, status="unknown", phase="outcome-unconfirmed", error_type=type(error).__name__)

    async def _rpc(self, entry: _Run, action: str) -> dict[str, Any]:
        from ..platform.windows.ipc import request
        await self.store.commit(entry.record)  # 发出控制请求前，先在数据库确认自己仍有控制权。
        snapshot = entry.record.snapshot
        helper = identity(snapshot["server_helper_identity"])
        if not identity_alive(helper):
            raise RuntimeError("runner transport helper不存在，等待同run重连。")
        payload = entry.control(action)
        result = await self._port(request, snapshot["endpoint"], entry.capability, payload,
                                  expected_server_pid=helper.pid, deadline=time.monotonic() + 3,
                                  helper_command=self.helper_command)
        self._validate_state(entry, result)
        return result

    async def _connect(self, entry: _Run, *, adopt: bool = False) -> dict[str, Any]:
        state = await self._port(self._state, entry)
        if not identity_alive(identity(state["runner_identity"])):
            raise RuntimeError("runner不存在；已有启动许可的命令不会重新执行。")
        helper = identity(state["server_helper_identity"])
        owner = process_identity()
        if owner is None:
            raise RuntimeError("controller真实身份不可用。")
        owner_identity = asdict(owner)
        changed = adopt or state["owner_identity"] != owner_identity or state["control_epoch"] > entry.record.snapshot["control_epoch"]
        epoch = max(state["control_epoch"], entry.record.snapshot["control_epoch"]) + (1 if changed else 0)
        await self._commit(entry, runner_identity=state["runner_identity"],
                           server_helper_identity=asdict(helper), endpoint=state["endpoint"],
                           control_epoch=epoch, owner_identity=owner_identity, phase=state["phase"])
        reply = await self._rpc(entry, "adopt" if changed else "status")
        if reply["status"] in TERMINAL:
            if await self._load_terminal(entry) is None:
                raise RuntimeError("runner报告终态但缺少可信收据。")
        else:
            await self._commit(entry, status=reply["status"], phase=reply["phase"],
                               detached=bool(reply.get("detached", False)))
        return reply

    async def _start_or_status(self, entry: _Run, action: Literal["start", "status"]) -> dict[str, Any]:
        try:
            return await self._rpc(entry, action)
        except _RUN_ERRORS:
            # 负载可能已结束并先于回包发布签名收据。重连时只查同一个运行。
            receipt = await self._load_terminal(entry)
            return receipt if receipt is not None else await self._connect(entry)

    async def _confirm_start(
        self, entry: _Run, response: dict[str, Any], signal: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """启动和恢复共用实际负载确认。只有新启动提供取消信号，接管只查原执行。"""
        restoring = signal is None
        deadline = time.monotonic() + 30
        wait = not restoring or response.get("started") is not True
        while wait and (
            response.get("phase") == "start-claimed" and response.get("status") == "launching"
            or response.get("status") == "canceling"
        ):
            expired = time.monotonic() >= deadline
            if (expired or (signal is not None and signal.is_set())) and not entry.record.cancel_requested:
                await self.cancel(entry.record.run_ref.run_id)
            if entry.terminal is not None:
                return None
            if expired:
                raise RuntimeError("原Shell的启动结果未确认，拒绝重新启动。")
            await asyncio.sleep(.05)
            response = await self._start_or_status(entry, "status")
        status = response["status"] if restoring else response.get("status")
        if status in TERMINAL:
            if entry.terminal is None and await self._load_terminal(entry) is None:
                raise RuntimeError("原Shell报告终态但缺少可信收据。")
            return None
        if restoring:
            if not response.get("started"):
                raise RuntimeError("runner未完成启动认领，恢复不重发start。")
        elif response.get("started") is not True or status != "running":
            raise RuntimeError("原Shell未能确认实际负载启动，拒绝重新执行。")
        elif entry.record.status != "running":
            await self._commit(entry, status="running", phase="started")
        return response

    def _create_files(self, entry: _Run) -> None:
        runs = self.directory / "runs"
        ensure_private_dir(runs)
        directory = entry.directory
        if directory.exists():
            raise ValueError("runner目录已存在，拒绝覆盖。")
        with PrivateDirectory(directory):
            atomic_publish(directory / "capability", entry.capability)
            write_signed(directory / "manifest.json", entry.manifest, entry.capability)

    async def _spawn(self, entry: _Run) -> None:
        def spawn() -> subprocess.Popen[bytes]:
            with (entry.directory / "runner.log").open("ab", buffering=0) as log:
                return subprocess.Popen(
                    [*self.runner_command, str(entry.directory)], cwd=entry.manifest["plan"]["cwd"],
                    env=scrubbed_env(), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    # 用无窗口标志启动执行进程，也避免 Windows 虚拟环境启动器为子进程弹出控制台。
                    close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                )

        def bind(launcher: subprocess.Popen[bytes]) -> None:
            self._launchers[entry.record.run_ref.run_id] = launcher

        await self._port(spawn, on_success=bind)

    def _track_lease(self, entry: _Run, lease: ShellLease) -> None:
        run_id = entry.record.run_ref.run_id
        self._leases[run_id] = lease

        async def stop_tree() -> None:
            await self.cancel(run_id)
            async with asyncio.timeout(20):
                while entry.terminal is None:
                    if await self._load_terminal(entry) is None:
                        await asyncio.sleep(.05)

        lease.transfer(stop_tree)

    async def _start(self, plan: ShellExecutionPlan, signal: threading.Event, *, sandbox_enabled: bool,
                     lease: ShellLease | None) -> _Run:
        if self._closed or os.name != "nt":
            raise ToolRejected("当前环境未提供可恢复Shell执行后端，命令未执行。")
        run_id = str(uuid.uuid4())
        reference = RunRef("proc-" + run_id[:8], run_id)
        run_dir = local_path(self.directory / "runs" / run_id)
        plan_data = plan_payload(plan)
        owner = process_identity()
        if owner is None:
            raise ToolRejected("controller真实身份不可用，命令未执行。")
        owner_identity = asdict(owner)
        manifest = {
            "version": PROTOCOL_VERSION, "package_version": __version__, "package_files": package_files(),
            "session_id": self.session_id, "task_id": reference.task_id, "run_id": run_id,
            "launch_id": uuid.uuid4().hex, "plan_digest": digest(plan_data), "plan": plan_data,
            "task_bound": lease is not None,
            "execution_location": "sandbox" if sandbox_enabled else "host",
            "endpoint": r"\\.\pipe\ruocun-shell-" + uuid.uuid4().hex, "owner_identity": owner_identity,
        }
        if self.helper_command is not None:
            manifest["helper_command"] = list(self.helper_command)
        snapshot = {
            "version": PROTOCOL_VERSION, "phase": "intent", "launch_id": manifest["launch_id"],
            "plan_digest": manifest["plan_digest"], "run_dir": str(run_dir), "endpoint": None,
            "control_epoch": 0, "owner_identity": owner_identity.copy(), "detached": False,
        }
        record = await self.store.prepare(reference, snapshot)
        entry = _Run(record, manifest, secrets.token_bytes(32))
        self._runs[run_id] = entry
        try:
            await self._port(self._create_files, entry)
            if signal.is_set():
                raise ToolRejected("启动前已取消，命令未执行。")
            await self._spawn(entry)
            deadline = time.monotonic() + 10
            state_file = local_path(run_dir / "runner-state.json")
            while not state_file.exists():
                if signal.is_set():
                    raise ToolRejected("runner启动等待已取消，命令未执行。")
                launcher = self._launchers.get(run_id)
                if launcher is not None and launcher.poll() is not None:
                    raise RuntimeError(f"runner bootstrap退出（exit={launcher.returncode}）。")
                if time.monotonic() >= deadline:
                    raise TimeoutError("runner bootstrap超时。")
                await asyncio.sleep(.025)
            await self._connect(entry)
            if signal.is_set():
                raise ToolRejected("授予执行许可前已取消，命令未执行。")
            await self._commit(entry, phase="grant-possible")
            if lease is not None:
                self._track_lease(entry, lease)
            await self._port(write_signed, run_dir / "grant.json", entry.control(), entry.capability)
            await self._confirm_start(entry, await self._start_or_status(entry, "start"), signal)
            return entry
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                signal.set()
            try:
                terminal = await self._port(self._terminal, entry)
            except _RUN_ERRORS:
                terminal = None
            if terminal is not None:
                await self._accept_terminal(entry, terminal)
                return entry
            if (entry.record.snapshot.get("phase") not in ("grant-possible", "started", "canceling", "terminal")
                    and not (run_dir / "grant.json").exists() and not (run_dir / "start.claim").exists()):
                log = run_dir / "runner.log"
                diagnostic = f"诊断位于 {log}" if log.is_file() else "runner日志尚未创建，请保留运行目录核实"
                message = f"命令未执行：runner启动失败（{type(error).__name__}）；{diagnostic}。"
                await self._commit(entry, status="failed-before-grant", phase="failed-before-grant",
                                   tool_result="Error: " + message)
                raise ToolRejected(message) from error
            await self._unknown(entry, error)
            message = "Shell启动结果未确认，已保留现场，拒绝重新启动。"
            if sandbox_enabled and isinstance(error, Exception):
                # runner 可能已退出。只读已验签且仍属于本次控制租约的诊断，不从日志推断执行结果。
                try:
                    state = await self._port(self._state, entry)
                except (OSError, ValueError, TypeError, RuntimeError):
                    state = {}
                if (state.get("mxc_psec_denied") is True and state.get("started") is False
                        and state.get("status") == "unknown" and state.get("phase") == "execution-unconfirmed"
                        and state.get("error_type") == "ShellLaunchUnconfirmed"
                        and state.get("control_epoch") == entry.record.snapshot["control_epoch"]
                        and state.get("owner_identity") == entry.record.snapshot["owner_identity"]):
                    raise ShellLaunchUnconfirmed(message, mxc_psec_denied=True) from error
            raise RuntimeError(message) from error

    @staticmethod
    def _read_window(entry: _Run, name: str, cursor: int, incremental: bool = False) -> tuple[str, int]:
        path = entry.directory / name
        verify_private_file(path)
        with path.open("rb") as data:
            proof = entry.terminal
            end = os.fstat(data.fileno()).st_size if proof is not None or not incremental else cursor + _READ_LIMIT
            if proof is not None and end != proof["logs"][name]["bytes"]:
                raise ValueError("runner终态日志大小已变化。")
            remaining = window_bytes = min(end - cursor, _READ_LIMIT) if incremental else end - cursor
            # 运行中可以停在不完整的 UTF-8 序列前。终态只交付已核对的字节块。
            skip = cursor % LOG_BLOCK if proof is not None else 0
            data.seek(cursor - skip)
            consumed = cursor
            decoder = codecs.getincrementaldecoder("utf-8")()
            head = tail = b""
            small = ""
            total = 0
            while remaining > 0:
                raw = data.read(min(LOG_BLOCK, end - consumed + skip + 1 if proof is not None else remaining))
                if proof is not None:
                    i = (consumed // LOG_BLOCK) * 32
                    if hashlib.sha256(raw).digest() != proof.blocks[name][i:i + 32]:
                        raise ValueError("runner终态日志内容已变化。")
                    raw = raw[skip:skip + remaining]
                    skip = 0
                if not raw:
                    break
                remaining -= len(raw)
                consumed += len(raw)
                text = decoder.decode(raw, final=proof is not None and consumed == end)
                if not total and not remaining and window_bytes <= 20000:
                    return text, consumed - len(decoder.getstate()[0])
                units = text.encode("utf-16-le")
                total += len(units) // 2
                if len(head) < 24000:
                    head += units[:24000 - len(head)]
                tail = (tail + units[-16000:])[-16000:]
                small = small + text if total <= 20000 else ""
                del units, text
            consumed -= len(decoder.getstate()[0])
        if total <= 20000:
            return small, consumed
        # 跨块时先固定窗口，再丢弃边界上的半个代理对，不能拿下一块的首字符补位。
        if 0xD8 <= head[-1] <= 0xDB:
            head = head[:-2]
        if 0xDC <= tail[1] <= 0xDF:
            tail = tail[2:]
        omitted = total - (len(head) + len(tail)) // 2
        first, last = head.decode("utf-16-le"), tail.decode("utf-16-le")
        label = "stdout" if name.startswith("stdout") else "stderr"
        return f"{first}\n…[{label}共 {total} 字符,已截断,中间省略 {omitted} 字符]…\n{last}", consumed

    async def poll(self, run_id: str, *, incremental: bool = False) -> dict[str, Any]:
        entry = self._runs.get(run_id)
        if entry is None:
            return {"id": run_id, "status": "not-found", "stdout": "", "stderr": ""}
        if entry.record.snapshot.get("resolved_by_user"):
            return {"id": run_id, "status": "resolved-by-user", "stdout": "[用户核实，非runner收据] " + str(entry.record.snapshot.get("user_evidence", "")), "stderr": ""}
        if entry.record.status == "unknown" and not entry.manifest:
            return {"id": run_id, "status": "unknown", "stdout": "", "stderr": "", "sandboxEnabled": None}
        async with entry.poll_lock:
            return await self._poll(run_id, incremental=incremental)

    async def _refresh(self, entry: _Run, *, verify_owner: bool = True) -> None:
        if await self._load_terminal(entry) is not None or entry.record.status in _FINISHED:
            return
        last_error: BaseException
        for attempt in range(3):
            try:
                response = await self._port(self._state, entry)
                cached = entry.record.snapshot
                if (response["control_epoch"] != cached["control_epoch"]
                        or response.get("server_helper_identity") != cached.get("server_helper_identity")):
                    response = await self._connect(entry)
                elif not identity_alive(identity(response["runner_identity"])):
                    raise RuntimeError("runner执行器不存在。")
                elif verify_owner:
                    await self.store.commit(entry.record)
                if response.get("status") == "unknown" or response.get("transport_error"):
                    raise RuntimeError("runner执行结果未确认。")
                return
            except _RUN_ERRORS as error:
                last_error = error
                await asyncio.sleep(.05 * (attempt + 1))
        # 执行进程正常收尾时先发布终态收据，再退出。
        # 先再查一次收据，避免把先前尚未写出的终态判成未知。
        if await self._load_terminal(entry) is None:
            await self._unknown(entry, last_error)

    async def _poll(self, run_id: str, *, incremental: bool = False) -> dict[str, Any]:
        entry = self._runs.get(run_id)
        if entry is None:
            return {"id": run_id, "status": "not-found", "stdout": "", "stderr": ""}
        await self._refresh(entry)
        directory = entry.directory
        # 两路都可交付后再推进。若其他观察者刚确认终态，重新按收据从原位置读取。
        while True:
            sealed = entry.terminal is not None
            if not sealed and entry.record.status in TERMINAL:
                raise RuntimeError("已完成的运行缺少可信关闭收据。")
            cursors = list(entry.live if incremental else entry.window)
            output = ["", ""]
            for i, name in enumerate(_STREAMS):
                filename = name + ".txt"
                if sealed or (directory / filename).exists():
                    output[i], cursors[i] = await self._port(self._read_window, entry, filename, cursors[i], incremental)
            if sealed or entry.terminal is None:
                break
        sandbox = self._sandbox_enabled(entry)
        if incremental:
            entry.live = cursors[0], cursors[1]
        else:
            entry.window = cursors[0], cursors[1]
        return {"id": run_id, "status": entry.record.status, "stdout": output[0], "stderr": output[1],
                "exitCode": entry.record.snapshot.get("code"), "runnerDir": str(directory),
                "timedOut": bool(entry.terminal and entry.terminal.get("timed_out")),
                "sandboxEnabled": sandbox,
                "stdout_cursor": entry.window[0], "stderr_cursor": entry.window[1]}

    @property
    def executors_idle(self) -> bool:
        # 未决的 runner 不能单凭不在前台断言已停。启动器及进行中的控制调用也须退出。
        return (self._foreground is None and not self._ports
                and all(process.poll() is not None for process in self._launchers.values())
                and all(run.record.status in _FINISHED or run.record.snapshot.get("resolved_by_user")
                        for run in self._runs.values()))

    def background_tasks(self) -> tuple[BackgroundShellStatus, ...]:
        tasks: list[BackgroundShellStatus] = []
        for entry in self._runs.values():
            record = entry.record
            if (not record.snapshot.get("detached") or record.snapshot.get("resolved_by_user")
                    or record.status not in {"launching", "running", "canceling", "unknown"}):
                continue
            plan = entry.manifest.get("plan")
            command = plan.get("command") if isinstance(plan, dict) else None
            description = self.store.redact(str(entry.manifest.get("description") or command or "Shell"))
            tasks.append(BackgroundShellStatus(record.run_ref.run_id, record.status, description, self._sandbox_enabled(entry)))
        return tuple(tasks)

    def bind_background(self, runtime: BackgroundRuntime) -> None:
        if runtime.sessionId != self.session_id or runtime.store is not self.store:
            raise ValueError("后台收件箱与Shell会话存储不匹配。")
        self._background = runtime

    async def _publish_background(self, entry: _Run) -> None:
        from ..agent.background_types import (
            ExecutionEvent,
            ExecutionSnapshot,
            ExecutionStatus,
        )
        runtime = self._background
        if runtime is None:
            return
        async with entry.publication_lock:
            if entry.record.snapshot.get("resolved_by_user") or self._recovery_unconfirmed:
                return
            if runtime.fault is not None:
                raise RuntimeError("后台运行登记未确认，保留原run。") from runtime.fault
            await self._refresh(entry, verify_owner=False)
            status, run_id = entry.record.status, entry.record.run_ref.run_id
            if status not in _CONFIRMABLE and status != "unknown":
                raise RuntimeError("后台运行尚未确认可等待状态。")
            cached = runtime.snapshot(run_id)
            if cached is not None and cached.status == status:
                return
            text = None
            if status in TERMINAL:
                receipt = entry.terminal
                if receipt is None:
                    raise RuntimeError("后台完成缺少可信关闭收据。")
                for name, facts in receipt["logs"].items():
                    await runtime.attachFile(entry.directory / name, facts["sha256"])
                stdout, _ = await self._port(self._read_window, entry, "stdout.txt", 0)
                stderr, _ = await self._port(self._read_window, entry, "stderr.txt", 0)
                text = stdout + ("\n[stderr]\n" + stderr if stderr else "")
                text += f"\n[exit {receipt['code']}; 完整日志:{entry.directory}]"
            elif status == "unknown":
                text = "执行结果未确认，原run与日志保留；未重新启动命令。"
            snapshot = ExecutionSnapshot(entry.record.run_ref.task_id, run_id, "shell", True,
                str(entry.manifest.get("description") or entry.manifest["plan"]["command"]),
                cast(ExecutionStatus, status), text, "runner", str(entry.directory))
            if status in TERMINAL:
                await runtime.publish(ExecutionEvent(cast(Any, status), snapshot), entry.record, import_receipt=True)
            elif status == "unknown":
                if cached is None:
                    await runtime.publish(ExecutionEvent("started", snapshot), entry.record)
                await runtime.publish(ExecutionEvent("unknown", snapshot, requiresAttention=True,
                                                     eventId=run_id+":recovery-unknown"), entry.record)
            else:
                await runtime.publish(ExecutionEvent("progress" if cached else "started", snapshot), entry.record)
            if runtime.fault is not None:
                raise RuntimeError("后台运行登记未确认，保留原run。") from runtime.fault

    async def _confirm_background_ack(self, entry: _Run) -> None:
        await self._publish_background(entry)
        if entry.record.status not in _CONFIRMABLE:
            raise RuntimeError("Shell执行结果未确认，原run与事件已保留，不生成普通成功回执。")

    async def observe_background(self, runtime: BackgroundRuntime, stop: asyncio.Event | None = None) -> None:
        self.bind_background(runtime)
        while not self._closed and (stop is None or not stop.is_set()):
            if runtime.fault is not None:
                return
            for entry in tuple(self._runs.values()):
                if not entry.record.snapshot.get("detached"):
                    continue
                try:
                    await self._publish_background(entry)
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    runtime.fail(error)
                    return
            if stop is None:
                await asyncio.sleep(.25)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), .25)

    async def detach(self, run_id: str) -> dict[str, Any]:
        entry = self._runs[run_id]
        if await self._load_terminal(entry) is not None:
            await self._commit(entry, detached=True, detach_requested=True)
            return {"id": run_id, "status": entry.record.status, "detached": True}
        # 先持久保存转后台的决定，再交出前台取消责任。
        await self._commit(entry, detach_requested=True)
        try:
            result = await self._rpc(entry, "detach")
        except _RUN_ERRORS:
            if await self._load_terminal(entry) is None:
                raise
            result = {"detached": True}
        if result.get("detached") is not True:
            raise RuntimeError("runner未确认保留许可。")
        await self._commit(entry, detached=True)
        return {"id": run_id, "status": entry.record.status, "detached": True}

    async def detach_foreground(self) -> bool:
        run_id = self._foreground
        if run_id is None:
            return False
        entry = self._runs[run_id]
        async with entry.foreground_control:
            if (self._foreground != run_id or entry.record.status != "running"
                    or entry.record.cancel_requested or entry.record.snapshot.get("detach_requested")):
                return False
            try:
                await self.detach(run_id)
                await self._confirm_background_ack(entry)
            except _RUN_ERRORS as error:
                await self._unknown(entry, error)
                raise
            return True

    async def _cancel_foreground(self, entry: _Run) -> bool:
        async with entry.foreground_control:
            if entry.record.snapshot.get("detach_requested"):
                return False
            await self.cancel(entry.record.run_ref.run_id)
            return True

    def _read_identity(
        self, record: RunRecord, directory: Path, expected: bytes | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        """重连与未知任务控制必须从原目录重新读取并核对同一套材料。"""
        verify_private_file(directory / "capability")
        capability = (directory / "capability").read_bytes()
        if expected is not None and not secrets.compare_digest(capability, expected):
            raise ValueError("执行控制材料已经变化。")
        manifest = read_signed(directory / "manifest.json", capability)
        validate_manifest(manifest, session_id=self.session_id, run_id=record.run_ref.run_id,
                          task_id=record.run_ref.task_id, launch_id=record.snapshot["launch_id"],
                          plan_digest=record.snapshot["plan_digest"])
        return manifest, capability

    def _authenticated_control_state(self, entry: _Run) -> dict[str, Any]:
        if not entry.manifest or len(entry.capability) != 32:
            raise ValueError("未知执行缺少已认证控制材料。")
        manifest, _ = self._read_identity(entry.record, entry.directory, entry.capability)
        if manifest != entry.manifest or entry.record.snapshot.get("runner_identity") is None:
            raise ValueError("未知执行缺少原执行器身份。")
        state = self._state(entry)
        current = process_identity()
        if current is None or not identity_alive(identity(state["runner_identity"])):
            raise RuntimeError("原执行器或当前控制器身份未确认。")
        owner = asdict(current)
        if (state["owner_identity"] != owner or entry.record.snapshot["owner_identity"] != owner
                or state["control_epoch"] != entry.record.snapshot["control_epoch"]):
            raise RuntimeError("未知执行尚未确认当前控制租约。")
        return state

    async def cancel(self, run_id: str) -> dict[str, Any]:
        entry = self._runs.get(run_id)
        if entry is None:
            return {"id": run_id, "status": "not-found"}
        if entry.record.snapshot.get("resolved_by_user"):
            return {"id": run_id, "status": "resolved-by-user", "reason": "用户已核实处理，未向原执行发送取消。"}
        if self._recovery_unconfirmed:
            return {"id": run_id, "status": "unknown", "reason": "恢复提交未确认，保留现场，未发出控制。"}
        if entry.record.status in _FINISHED:
            return {"id": run_id, "status": entry.record.status}
        try:
            if not entry.manifest or len(entry.capability) != 32:
                raise ValueError("未知执行缺少已认证控制材料。")
            if await self._load_terminal(entry) is not None:
                return {"id": run_id, "status": entry.record.status}
            if entry.record.status == "unknown":
                await self._port(self._authenticated_control_state, entry)
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            if entry.record.status != "unknown":
                await self._unknown(entry, error)
            return {"id": run_id, "status": entry.record.status,
                    "reason": "原执行或控制材料未确认，保留现场，未发出取消控制。"}
        entry.record = replace(entry.record, cancel_requested=True)
        await self._commit(entry, status="canceling", phase="canceling")
        payload = entry.control("cancel")
        await self._port(write_signed, entry.directory / "cancel.json", payload, entry.capability)
        try:
            await self._rpc(entry, "cancel")
        except _RUN_ERRORS as error:
            if await self._load_terminal(entry) is None:
                await self._unknown(entry, error)
        return {"id": run_id, "status": entry.record.status}

    async def _wait_for_exit(self, run_id: str, *, recovering: _Run | None = None) -> bool:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            # 恢复时只能读签名收据，不能像前台轮询一样消费输出游标。
            if recovering is not None:
                if await self._load_terminal(recovering) is not None:
                    return True
            elif (await self.poll(run_id))["status"] in TERMINAL:
                return True
            await asyncio.sleep(.1)
        return False

    async def execute(
        self, plan: ShellExecutionPlan, signal: threading.Event, *, background: bool = False,
        onOutput: OutputCallback | None = None, disableSandbox: bool = False, sandbox_enabled: bool = True,
        lease: ShellLease | None = None, prepared: bool = False,
    ) -> ForegroundResult | str:
        try:
            if prepared and sandbox_enabled and (plan.sandbox is None or not windowsSandboxWaitsForWorkload(plan)):
                raise ToolRejected("已选系统沙箱，计划中缺少已冻结的原生沙箱启动请求。")
            if disableSandbox or sandbox_enabled and not prepared:
                plan = sandboxExecutionPlan(plan, disableSandbox)
            elif not sandbox_enabled and plan.sandbox is not None:
                raise ToolRejected("宿主执行计划与已选择的沙箱位置冲突。")
        except SandboxUnavailable as error:
            raise ToolRejected(str(error)) from error
        entry = await self._start(plan, signal, sandbox_enabled=sandbox_enabled, lease=lease)
        if entry.terminal is not None and entry.terminal.get("started") is False:
            if entry.terminal.get("timed_out") is True:
                return ForegroundResult("", "", entry.terminal["code"], True, entry.terminal["elapsed_ms"],
                                        timedOut=True)
            if entry.terminal.get("launch_rejected") is True and self._sandbox_enabled(entry) is True:
                if entry.terminal.get("output_denied") is True and plan.stdoutFile:
                    raise ShellOutputDenied("原生沙箱拒绝创建标准输出文件，原命令未启动。")
                raise ToolRejected("Windows MXC 拒绝启动原始 Shell 进程，命令未执行。")
            raise ToolRejected("Shell 进程未启动，命令未执行。")
        run_id = entry.record.run_ref.run_id
        if background:
            await self.detach(run_id)
            await self._confirm_background_ack(entry)
            return f"后台Shell已登记，id: {run_id}。用BashOutput读取新输出，用KillShell请求停止。"
        self._foreground = run_id
        collected: list[list[str]] = [[], []]
        size = [0, 0]
        total = [0, 0]
        started = time.monotonic()
        requested = False
        observer_error: str | None = None

        def emit(stream: Literal["stdout", "stderr"], text: str) -> None:
            nonlocal onOutput, observer_error
            if onOutput is not None and not signal.is_set():
                try:
                    onOutput(stream, text)
                except Exception as error:
                    observer_error = type(error).__name__
                    onOutput = None

        try:
            while True:
                if entry.record.snapshot.get("detached"):
                    await self._confirm_background_ack(entry)
                    emit("stdout", "")
                    emit("stderr", "")
                    return f"原Shell已转后台，id: {run_id}。原运行继续；用BashOutput读取输出。"
                if signal.is_set() and not requested:
                    requested = True
                    if not await self._cancel_foreground(entry):
                        if entry.record.snapshot.get("detached"):
                            continue
                        raise RuntimeError("Shell后台交接未确认，保留原run，不发出取消控制。")
                view = await self.poll(run_id, incremental=True)
                for index, name in enumerate(_STREAMS):
                    text = view[name]
                    total[index] += len(text)
                    if size[index] < 10 * 1024 * 1024:
                        saved = text[:10 * 1024 * 1024 - size[index]]
                        collected[index].append(saved)
                        size[index] += len(saved)
                    if text:
                        emit(name, text)
                if view["status"] in TERMINAL:
                    # 进入终态后继续读取剩余日志，确认展示游标到达两个输出文件的末尾。
                    if any(entry.live[i] < (entry.directory / (name + ".txt")).stat().st_size
                           for i, name in enumerate(_STREAMS)):
                        continue
                    emit("stdout", "")
                    emit("stderr", "")
                    for index, name in enumerate(_STREAMS):
                        if total[index] > size[index]:
                            collected[index].append(f"\n[前台响应只保留前 {size[index]} 字符，完整输出 {total[index]} 字符在 {entry.directory / (name + '.txt')}；可用BashOutput读取。]")
                    if observer_error is not None:
                        collected[1].append(f"\n[实时输出不可用（{observer_error}）；完整工具结果已保留。]")
                    return ForegroundResult("".join(collected[0]), "".join(collected[1]),
                                            int(view.get("exitCode") or 0), view["status"] == "canceled",
                                            round((time.monotonic() - started) * 1000),
                                            timedOut=bool(entry.terminal and entry.terminal.get("timed_out")))
                if view["status"] == "unknown":
                    raise RuntimeError("Shell执行结果未确认，保留原run，不自动重放。")
                await asyncio.sleep(.1)
        except asyncio.CancelledError:
            signal.set()
            if await self._cancel_foreground(entry):
                await self._wait_for_exit(run_id)
            raise
        finally:
            if self._foreground == run_id:
                self._foreground = None

    @staticmethod
    def _sandbox_enabled(entry: _Run) -> bool | None:
        try:
            plan = parse_plan(entry.manifest["plan"])
        except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError):
            return None
        if (plan.sandbox is not None and windowsSandboxWaitsForWorkload(plan)
                and len(plan.argv) == 2 and plan.commandLine is None
                and os.path.normcase(plan.argv[0]) == os.path.normcase(plan.sandbox.executable)):
            return True
        if (
            plan.sandbox is None and plan.dialect == "cmd"
            and Path(plan.argv[0]).name.casefold() == "cmd.exe"
            and plan.argv[1:] == ("/d", "/s", "/c", plan.command)
            and plan.commandLine == f'"{plan.argv[0]}" /d /s /c "{plan.command}"'
        ):
            return False
        return None

    @staticmethod
    def _run_directory_identity(path: Path) -> tuple[int, int]:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("旧Shell运行目录不是可核验的普通目录。")
        return info.st_dev, info.st_ino

    def _remove_retired_files(self, run_id: str, pending: dict[str, Any]) -> None:
        if str(uuid.UUID(run_id)) != run_id:
            raise ValueError("旧Shell的运行标识无效。")
        directory = local_path(self.directory / "runs" / run_id)
        expected = tuple(pending["directory_identity"])
        try:
            actual = self._run_directory_identity(directory)
        except FileNotFoundError:
            return
        if actual != expected:
            raise ValueError("旧Shell的运行目录已更换，保留现场。")
        with PrivateDirectory(directory):
            if self._run_directory_identity(directory) != expected:
                raise ValueError("旧Shell的运行目录已更换，保留现场。")
            removable = [local_path(directory / name) for name in _RUN_FILES if name not in pending["retained"]]
            for path in removable:
                try:
                    verify_private_file(path)
                except FileNotFoundError:
                    continue
                path.unlink()
        # 已归档的文件和无法证明归属的文件仍留在原址。
        if not any(directory.iterdir()) and self._run_directory_identity(directory) == expected:
            directory.rmdir()

    async def _complete_retired_files(self) -> None:
        for run_id, pending in (await self.store.pending_shell_retirements()).items():
            try:
                await self._port(self._remove_retired_files, run_id, pending)
                await self.store.finish_shell_retirement(run_id)
            except _RUN_ERRORS as error:
                self.retirement_errors[run_id] = type(error).__name__
            else:
                self.retirement_errors.pop(run_id, None)

    async def restore(self, *, report_errors: bool = False) -> tuple[RunRecord, ...]:
        for record in await self.store.recover():
            if record.snapshot.get("storage_link_version") != 1:
                continue
            if record.snapshot.get("resolved_by_user") or (record.status in TERMINAL and record.snapshot.get("recovery_material_accepted")):
                # 已人工处置的运行和已验收恢复材料的终态都可跳过重连。人工证据仍单独保存。
                continue
            directory = local_path(Path(record.snapshot["run_dir"]))
            if record.status == "failed-before-grant":
                self._runs[record.run_ref.run_id] = _Run(record, {}, b"")
                continue
            entry: _Run | None = None
            if (record.snapshot.get("phase") in {"intent", "bootstrap"}
                    and not (directory / "grant.json").exists() and not (directory / "start.claim").exists()):
                entry = _Run(record, {}, b"")
                self._runs[record.run_ref.run_id] = entry
                await self._commit(entry, status="failed-before-grant", phase="failed-before-grant",
                                   bootstrap_cleanup_unconfirmed=True,
                                   tool_result="Error: 原Shell启动从未获得执行许可，命令未执行；未重启。")
                continue
            try:
                if local_path(directory.parent) != local_path(self.directory / "runs") or directory.name != record.run_ref.run_id:
                    raise ValueError("runner目录与会话关联不符。")
                entry = _Run(record, *self._read_identity(record, directory))
                self._runs[record.run_ref.run_id] = entry
                if record.status == "failed-before-grant":
                    continue
                if await self._load_terminal(entry, recover=True) is not None:
                    continue
                state = await self._confirm_start(entry, await self._connect(entry, adopt=True))
                if state is None:
                    continue
                if self._sandbox_enabled(entry) is False and entry.manifest.get("execution_location") != "host":
                    await self._commit(entry, retire_unsandboxed=True)
                    await self.cancel(record.run_ref.run_id)
                    continue
                if not entry.record.snapshot.get("detached"):
                    await self.cancel(record.run_ref.run_id)
                    if not await self._wait_for_exit(record.run_ref.run_id, recovering=entry):
                        raise RuntimeError("未保留前台执行的取消仍未确认。")
                    if "tool_result" not in entry.record.snapshot:
                        await self._commit(entry, tool_result=f"原前台Shell已停止，任务id: {record.run_ref.run_id}；输出保留，未重启命令。")
                    continue
                metadata: dict[str, Any] = {}
                if "tool_result" not in entry.record.snapshot:
                    metadata["tool_result"] = self._recovery_ack(record.run_ref.run_id)
                await self._commit(entry, status=state["status"], **metadata)
            except _RUN_ERRORS as error:
                if record.status in TERMINAL:
                    if report_errors:
                        self.recovery_errors[record.run_ref.run_id] = type(error).__name__
                        self._runs.pop(record.run_ref.run_id, None)
                        continue
                    raise RuntimeError("已完成执行的收据或输出附件未能核验，保留现场并停止恢复。") from error
                if entry is None:
                    self._runs[record.run_ref.run_id] = _Run(record, {}, b"")
                await self._unknown(self._runs[record.run_ref.run_id], error)
        # 旧版已经提交数据库退役事务的记录，按原有保留清单完成文件收尾。
        await self._complete_retired_files()
        return tuple(entry.record for entry in self._runs.values())

    async def _close_bootstrap(self, entry: _Run, launcher: subprocess.Popen[bytes]) -> None:
        # 上层停止等待后，启动器仍可能报告就绪。继续跟踪它并确认结果。
        deadline = time.monotonic() + 35
        cancel_sent = False
        while launcher.poll() is None and time.monotonic() < deadline:
            if not cancel_sent and local_path(entry.directory / "runner-state.json").exists():
                try:
                    state = await self._port(self._state, entry)
                    current = process_identity()
                    if current is None:
                        raise RuntimeError("清理controller身份不可用。")
                    epoch = max(state["control_epoch"], entry.record.snapshot["control_epoch"]) + 1
                    await self._commit(entry, control_epoch=epoch, endpoint=state["endpoint"],
                                       runner_identity=state["runner_identity"], server_helper_identity=state["server_helper_identity"],
                                       owner_identity=asdict(current))
                    await self._rpc(entry, "adopt")
                    await self._rpc(entry, "cancel")
                    cancel_sent = True
                except _RUN_ERRORS:
                    pass
            await asyncio.sleep(.05)
        if launcher.poll() is None:
            raise RuntimeError("未授权runner bootstrap退出未确认，保留实际进程句柄。")
        await self._port(launcher.wait)

    async def close(self, *, keep_background: bool = False) -> tuple[str, ...]:
        self._closed = True
        notices: list[str] = []
        for run_id, entry in tuple(self._runs.items()):
            if entry.record.snapshot.get("resolved_by_user") or self._recovery_unconfirmed:
                notices.append(f"Shell任务 {run_id} 的人工核实或恢复提交保留；未重新控制原执行。")
                continue
            if entry.record.status in TERMINAL and entry.terminal is None:
                notices.append(f"Shell任务 {run_id} 已保存终态的附件未确认；保留现场，未发出控制。")
            if entry.record.status == "unknown" and entry.record.snapshot.get("detached"):
                notices.append(f"Shell任务 {run_id} 执行未确认；保留已许可后台与现场，未发出控制。")
                continue
            if keep_background and entry.record.status not in _FINISHED and entry.record.status != "unknown":
                await self.detach(run_id)
            if entry.record.snapshot.get("detached") or entry.record.status in _FINISHED:
                continue
            requested = await self.cancel(run_id)
            if requested.get("reason"):
                notices.append(f"Shell任务 {run_id} 执行未确认；{requested['reason']}")
                continue
            try:
                if await self._wait_for_exit(run_id):
                    continue
            except _RUN_ERRORS as error:
                await self._unknown(entry, error)
                notices.append(f"Shell任务 {run_id} 关闭或输出附件未确认；保留现场。")
            else:
                await self._unknown(entry, TimeoutError("runner关闭未确认。"))
                notices.append(f"Shell任务 {run_id} 关闭未确认；保留现场，不视为已停止。")
        if self._ports:
            await asyncio.gather(*tuple(self._ports), return_exceptions=True)
        for run_id, launcher in tuple(self._launchers.items()):
            entry = self._runs[run_id]
            if entry.record.snapshot.get("detached"):
                continue
            if entry.record.status == "failed-before-grant" and launcher.poll() is None:
                await self._close_bootstrap(entry, launcher)
            elif launcher.poll() is None and entry.record.status in TERMINAL:
                try:
                    await self._port(launcher.wait, timeout=5)
                except subprocess.TimeoutExpired as error:
                    raise RuntimeError("Shell已关闭但runner资源收尾未确认。") from error
        return tuple(notices)
