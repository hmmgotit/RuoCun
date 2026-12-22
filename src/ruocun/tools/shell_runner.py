"""独立运行 Shell 命令，持有命令的 Windows 作业对象和输出文件，并发布签名状态。

传输辅助进程转发控制消息，执行进程确认实际结果，上层控制器维护会话数据库。
"""
from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import signal
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from ..json_codec import canonical as canonical
from ..platform.process_tree import (
    ForegroundResult,
    ShellLaunchRejected,
    ShellLaunchUnconfirmed,
    ShellOutputDenied,
    run_foreground_plan,
)
from ..platform.shell_plan import ShellAnalysis, ShellExecutionPlan
from ..platform.windows.durable_file import (
    AtomicPublishPreReplaceError,
    PrivateDirectory,
    atomic_publish,
    ensure_private_dir,
    local_path,
    sync_directory,
    verify_private_file,
)
from ..platform.windows.sandbox import windowsSandboxWaitsForWorkload
from ..session.contract import SHELL_LOG_FILES as LOGS
from ..session.contract import ProcessIdentity
from ..session.process_identity import identity_alive, process_identity
from ..version import __version__

if TYPE_CHECKING:
    from ..platform.windows.ipc import PeerIdentity, PipeServer

PROTOCOL_VERSION = 1
LOG_BLOCK = 65536
CONTROL_FIELDS = ("version", "session_id", "run_id", "launch_id", "plan_digest")
EXECUTION_FIELDS = ("version", "session_id", "task_id", "run_id", "launch_id", "plan_digest")
TERMINAL = {"completed", "failed", "canceled"}


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def write_signed(path: Path, payload: dict[str, Any], capability: bytes) -> None:
    mac = hmac.new(capability, canonical(payload), hashlib.sha256).hexdigest()
    data = canonical({"payload": payload, "mac": mac})
    deadline = time.monotonic() + .6
    while True:
        try:
            atomic_publish(path, data)
            return
        except AtomicPublishPreReplaceError as error:
            cause = error.__cause__
            # Windows 上，其他进程短暂读旧文件时可能导致替换被拒绝。
            # 仅对替换操作本身返回的共享或访问拒绝重试，其他发布错误交由上层处理。
            if (not error.replacement_uncertain or error.cleanup_error is not None
                    or error.retained_path is not None or not isinstance(cause, OSError)
                    or getattr(cause, "winerror", None) not in (5, 32)
                    or time.monotonic() >= deadline):
                raise
            time.sleep(.02)


def read_document(path: Path) -> bytes:
    """有界读取，保留签名文件的原始字节，包括非规范化的空格与编码。"""
    # 目录本身可能仍是普通路径，加上文件名后才超过 Windows 长度限制。
    path = local_path(path)
    try:
        stream = path.open("rb", buffering=0)
    except PermissionError as error:
        # Windows 替换状态文件后，旧句柄有时尚未释放。CRT 可能只返回 EACCES。
        # 只重新核验并打开一次状态文件，不重发执行许可或命令。
        if (os.name != "nt" or path.name != "runner-state.json" or error.errno != errno.EACCES
                or getattr(error, "winerror", None) not in (None, 32)):
            raise
        verify_private_file(path)
        stream = path.open("rb", buffering=0)
    with stream:
        size = os.fstat(stream.fileno()).st_size
        if size > 2 * 1024 * 1024:
            raise ValueError("runner收据或清单超过允许大小。")
        raw = stream.read(size + 1)
        if len(raw) != size:
            raise ValueError("runner收据或清单在读取时发生变化。")
        return raw


def read_signed(path: Path, capability: bytes, *, capture: Callable[[bytes], None] | None = None) -> dict[str, Any]:
    verify_private_file(path)
    raw = read_document(path)
    value = json.loads(raw)
    if not isinstance(value, dict) or not isinstance(value.get("payload"), dict) or not isinstance(value.get("mac"), str):
        raise ValueError("runner收据格式无效。")
    expected = hmac.new(capability, canonical(value["payload"]), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(value["mac"], expected):
        raise ValueError("runner收据认证失败。")
    if capture is not None:
        capture(raw)
    return cast(dict[str, Any], value["payload"])


def identity(value: Any) -> ProcessIdentity:
    if (not isinstance(value, dict) or set(value) != {"host", "boot", "pid", "start"}
            or not all(isinstance(value[name], str) and value[name] for name in ("host", "boot", "start"))
            or not isinstance(value.get("pid"), int) or isinstance(value["pid"], bool) or value["pid"] <= 0):
        raise ValueError("runner进程身份无效。")
    return ProcessIdentity(**value)


def package_files() -> dict[str, str]:
    root = os.fspath(Path(__file__).resolve().parents[1])
    names = ("tools/shell_runner.py", "platform/process_tree.py", "platform/windows/process_tree.py",
             "platform/windows/ipc.py", "platform/shell_output.py", "platform/sandbox.py",
             "platform/sandbox_policy.py", "platform/windows/sandbox.py", "platform/windows/mxc_bridge.py",
             "platform/windows/durable_file.py", "platform/shell_plan.py", "json_codec.py", "version.py")
    digests = {}
    for name in names:
        with open(os.path.join(root, name.replace("/", os.sep)), "rb", buffering=0) as source:
            digests[name] = hashlib.sha256(source.read()).hexdigest()
    return digests


def plan_payload(plan: ShellExecutionPlan) -> dict[str, Any]:
    return asdict(plan)


def parse_plan(value: dict[str, Any]) -> ShellExecutionPlan:
    data = dict(value)
    raw_analysis = dict(data.pop("analysis"))
    for key in ("commands", "wrappers", "bashPayloads"):
        raw_analysis[key] = tuple(raw_analysis.get(key, ()))
    data["analysis"] = ShellAnalysis(**raw_analysis)
    data["argv"] = tuple(data["argv"])
    data["environment"] = tuple(tuple(pair) for pair in data["environment"])
    for key, label in (("protectedSettings", "规则文件"), ("additionalWriteDirectories", "额外目录")):
        paths = data.get(key, ())
        if (not isinstance(paths, (tuple, list)) or key == "additionalWriteDirectories" and len(paths) > 8
                or not all(isinstance(path, str) and Path(path).is_absolute() for path in paths)):
            raise ValueError(f"runner执行计划中的{label}无效。")
        data[key] = tuple(paths)
    stdout = data.get("stdoutFile")
    parent = data.get("stdoutParentIdentity")
    if stdout is not None and (not isinstance(stdout, str) or not Path(stdout).is_absolute()):
        raise ValueError("runner 输出文件须为绝对路径。")
    if parent is not None:
        if not isinstance(parent, (list, tuple)) or len(parent) != 2 or any(type(v) is not int for v in parent):
            raise ValueError("runner 输出目录身份无效。")
        data["stdoutParentIdentity"] = tuple(parent)
    if data.get("sandbox") is not None:
        from ..platform.sandbox_policy import parseSandboxPolicy
        data["sandbox"] = parseSandboxPolicy(data["sandbox"])
    plan = ShellExecutionPlan(**data)
    if not Path(plan.argv[0]).is_absolute() or not Path(plan.cwd).is_absolute():
        raise ValueError("runner执行计划缺少绝对路径。")
    return plan


def validate_manifest(manifest: dict[str, Any], *, session_id: str, run_id: str, task_id: str,
                      launch_id: str, plan_digest: str) -> None:
    expected = {"version": PROTOCOL_VERSION, "session_id": session_id, "run_id": run_id,
                "task_id": task_id, "launch_id": launch_id, "plan_digest": plan_digest}
    if any(manifest.get(name) != value for name, value in expected.items()):
        raise ValueError("runner清单执行身份不匹配。")
    if digest(manifest.get("plan")) != plan_digest:
        raise ValueError("runner清单执行计划摘要不匹配。")


def log_facts(directory: Path, blocks: dict[str, bytes] | None = None) -> dict[str, dict[str, Any]]:
    facts: dict[str, dict[str, Any]] = {}
    block = memoryview(bytearray(LOG_BLOCK))
    for name in LOGS:
        file = directory / name
        verify_private_file(file)
        sha = hashlib.sha256()
        count = 0
        checks = bytearray() if blocks is not None and name.endswith(".txt") else None
        with file.open("rb") as data:
            while used := data.readinto(block):
                chunk = block[:used]
                sha.update(chunk)
                if checks is not None:
                    checks.extend(hashlib.sha256(chunk).digest())
                count += used
        if checks is not None and blocks is not None:
            blocks[name] = bytes(checks)
        facts[name] = {"bytes": count, "sha256": sha.hexdigest()}
    return facts


def require_match(actual: dict[str, Any], expected: dict[str, Any], fields: tuple[str, ...], message: str) -> None:
    for name in fields:
        if actual.get(name) != expected.get(name):
            raise ValueError(message)


def validate_terminal(receipt: dict[str, Any], manifest: dict[str, Any], directory: Path,
                      runner_identity: dict[str, Any], blocks: dict[str, bytes] | None = None) -> None:
    require_match(receipt, manifest, EXECUTION_FIELDS, "runner终态收据身份不匹配。")
    if (receipt.get("phase") != "terminal" or receipt.get("status") not in TERMINAL
            or receipt.get("runner_identity") != runner_identity):
        raise ValueError("runner终态缺少原执行器身份或真实终态。")
    if receipt.get("logs") != log_facts(directory, blocks):
        raise ValueError("runner终态输出附件缺失或摘要不匹配。")
    if receipt.get("closed") is not True:
        raise ValueError("runner终态尚未确认进程树和输出关闭。")
    code = receipt.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        raise ValueError("runner终态退出码无效。")
    if (receipt["status"] == "completed" and code != 0) or (receipt["status"] == "failed" and code == 0):
        raise ValueError("runner终态与退出码冲突。")
    if receipt.get("output_denied") is True:
        plan = parse_plan(manifest["plan"])
        if (receipt.get("launch_rejected") is not True or not plan.stdoutFile
                or not windowsSandboxWaitsForWorkload(plan) or plan.sandbox is None):
            raise ValueError("输出拒绝必须来自绑定该文件的沙箱启动。")
    if receipt.get("launch_rejected") is True:
        if receipt["status"] != "failed" or receipt.get("started") is not False:
            raise ValueError("runner启动拒绝收据状态冲突。")
    elif (receipt["status"] != "canceled" and receipt.get("started") is not True
          and windowsSandboxWaitsForWorkload(parse_plan(manifest["plan"]))):
        raise ValueError("runner终态缺少实际命令启动确认。")


class Runner:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        verify_private_file(directory / "capability")
        self.capability = (directory / "capability").read_bytes()
        if len(self.capability) != 32:
            raise ValueError("runner capability格式无效。")
        self.manifest = read_signed(directory / "manifest.json", self.capability)
        if self.manifest.get("version") != PROTOCOL_VERSION or self.manifest.get("package_version") != __version__:
            raise ValueError("runner协议或包版本不匹配。")
        if self.manifest.get("package_files") != package_files():
            raise ValueError("runner与controller未使用同一包代码。")
        previous = ("runner-state.json", "start.claim", "terminal.json", "grant.json")
        if any(local_path(directory / name).exists() for name in previous):
            raise ValueError("旧runner材料已存在，拒绝再次启动执行器。")
        self.plan = parse_plan(self.manifest["plan"])
        validate_manifest(self.manifest, session_id=self.manifest["session_id"], run_id=self.manifest["run_id"],
                          task_id=self.manifest["task_id"], launch_id=self.manifest["launch_id"],
                          plan_digest=self.manifest["plan_digest"])
        current = process_identity()
        if current is None:
            raise ValueError("runner真实身份不可用。")
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.done = threading.Event()
        self.worker: threading.Thread | None = None
        self.files: list[BinaryIO] = []
        self.server: PipeServer | None = None
        self.transport_poisoned = False
        self.state: dict[str, Any] = {
            **{name: self.manifest[name] for name in EXECUTION_FIELDS},
            "runner_identity": asdict(current), "owner_identity": self.manifest["owner_identity"],
            "control_epoch": 0, "endpoint": self.manifest["endpoint"], "server_helper_identity": None,
            "phase": "bootstrap", "status": "launching", "started": False, "cancel_requested": False,
            "detached": False, "closed": False,
        }

    def persist(self) -> None:
        write_signed(self.directory / "runner-state.json", self.state, self.capability)

    def open_logs(self) -> None:
        for name in LOGS:
            file = self.directory / name
            self.files.append(file.open("xb", buffering=0))
            verify_private_file(file)

    def close_logs(self) -> None:
        errors: list[BaseException] = []
        for file in self.files:
            if file.closed:
                continue
            try:
                file.flush()
                os.fsync(file.fileno())
            except BaseException as error:
                errors.append(error)
            finally:
                file.close()
        if errors:
            raise RuntimeError("runner输出持久关闭未确认。") from errors[0]
        sync_directory(self.directory)

    def _write_log(self, index: int, chunk: bytes, failure: str) -> None:
        view = memoryview(chunk)
        while view:
            count = self.files[index].write(view)
            if count is None or count <= 0:
                raise OSError(failure)
            if count == len(view):
                return
            view = view[count:]

    def raw_output(self, index: int, chunk: bytes) -> None:
        self._write_log(index, chunk, "runner输出写入未完成。")

    def text_output(self, stream: str, text: str) -> None:
        if text:
            data = text.encode("utf-8", errors="backslashreplace")
            self._write_log(2 if stream == "stdout" else 3, data, "runner解码输出写入未完成。")

    def finish(self, result: ForegroundResult, *, launch_rejected: bool = False, output_denied: bool = False) -> None:
        self.close_logs()
        if any(note.startswith("实时输出回调不可用") for note in result.decodingDiagnostics):
            raise RuntimeError("runner解码日志未能完整保存。")
        with self.lock:
            status = "canceled" if result.aborted else "completed" if result.code == 0 else "failed"
            if result.timedOut:
                self.state["timed_out"] = True
            if launch_rejected:
                self.state["launch_rejected"] = True
            if output_denied:
                self.state["output_denied"] = True
            self.state.update(status=status, phase="terminal", closed=True, code=result.code,
                              elapsed_ms=result.elapsedMs, decoding_diagnostics=list(result.decodingDiagnostics),
                              logs=log_facts(self.directory))
            write_signed(self.directory / "terminal.json", self.state, self.capability)
            self.persist()
        self.done.set()

    def execute(self) -> None:
        try:
            try:
                result = run_foreground_plan(self.plan, self.stop, onLogOutput=self.text_output,
                                             onRawOutput=self.raw_output, captureOutput=False,
                                             onStarted=self.confirm_start)
            except ShellLaunchRejected as error:
                diagnostic = f"{error}\n"
                self.text_output("stderr", diagnostic)
                self.raw_output(1, diagnostic.encode("utf-8"))
                self.finish(ForegroundResult("", diagnostic, 1, False, 0), launch_rejected=True,
                            output_denied=isinstance(error, ShellOutputDenied))
            else:
                self.finish(result)
        except BaseException as error:
            with suppress(BaseException):
                self.close_logs()
            with self.lock:
                self.state.update(status="unknown", phase="execution-unconfirmed", error_type=type(error).__name__)
                if type(error) is ShellLaunchUnconfirmed and error.mxc_psec_denied is True:
                    self.state["mxc_psec_denied"] = True
                with suppress(BaseException):
                    self.persist()
            self.done.set()

    def confirm_start(self) -> None:
        with self.lock:
            confirmed = {**self.state, "started": True}
            if not self.stop.is_set():
                confirmed.update(phase="started", status="running")
            write_signed(self.directory / "runner-state.json", confirmed, self.capability)
            self.state = confirmed

    def start(self) -> None:
        if self.worker is not None or self.state["started"] or self.done.is_set():
            return
        grant = read_signed(self.directory / "grant.json", self.capability)
        require_match(grant, self.state, (*EXECUTION_FIELDS, "control_epoch", "owner_identity"), "runner启动许可已经过期或身份不匹配。")
        # 以独占方式认领启动。即使已写出认领、尚未更新签名状态，也能挡住重复执行。
        claim = self.directory / "start.claim"
        with claim.open("xb") as data:
            payload = {k: self.state[k] for k in ("run_id", "launch_id", "plan_digest", "control_epoch")}
            data.write(canonical(payload))
            data.flush()
            os.fsync(data.fileno())
        verify_private_file(claim)
        sync_directory(self.directory)
        self.state.update(phase="start-claimed", status="launching")
        self.persist()
        worker = threading.Thread(target=self.execute, name="ruocun-shell-executor")
        self.worker = worker
        try:
            worker.start()
        except BaseException:
            self.worker = None
            raise

    def control(self, payload: dict[str, Any], owner: ProcessIdentity) -> dict[str, Any]:
        with self.lock:
            require_match(payload, self.state, CONTROL_FIELDS, "runner控制身份不匹配。")
            claimed = identity(payload.get("owner_identity"))
            if owner != claimed:
                raise ValueError("runner控制方OS身份与声明不匹配。")
            epoch = payload.get("control_epoch")
            if not isinstance(epoch, int) or isinstance(epoch, bool) or not 0 <= epoch <= 9007199254740991:
                raise ValueError("runner控制租约无效。")
            current = self.state["control_epoch"]
            action = payload.get("action")
            if epoch < current or (epoch == current and payload["owner_identity"] != self.state["owner_identity"]):
                raise ValueError("runner控制租约已过期。")
            if epoch > current:
                if action != "adopt":
                    raise ValueError("新控制租约必须先显式接管。")
                self.state.update(control_epoch=epoch, owner_identity=payload["owner_identity"])
                self.persist()
            if action == "start":
                try:
                    self.start()
                except BaseException:
                    if self.worker is None:
                        self.state.update(status="unknown", phase="start-unconfirmed")
                        try:
                            self.close_logs()
                            self.persist()
                        finally:
                            self.done.set()
                    raise
            elif action == "cancel":
                self.state["cancel_requested"] = True
                if not self.done.is_set():
                    self.state.update(status="canceling", phase="canceling")
                    try:
                        self.persist()
                    finally:
                        self.stop.set()
                if self.worker is None and not self.done.is_set():
                    self.finish(ForegroundResult("", "", 1, True, 0))
            elif action == "detach":
                self.state["detached"] = True
                self.persist()
            elif action not in ("status", "adopt"):
                raise ValueError("runner控制动作无效。")
            return dict(self.state)

    def rpc(self, payload: dict[str, Any], peer: PeerIdentity) -> dict[str, Any]:
        try:
            return self.control(payload, peer.owner_identity)
        except BaseException as error:
            # 过期请求只收到错误回包，传输辅助进程继续服务其他请求。
            return {"error": type(error).__name__}

    def serve(self) -> None:
        from ..platform.windows.ipc import PipeServer
        self.server = PipeServer(self.state["endpoint"], self.capability, self.rpc,
                                 helper_command=self.manifest.get("helper_command"))
        self.server.start(time.monotonic() + 3)
        if self.server.helper_identity is None:
            raise RuntimeError("transport helper真实身份不可用。")
        with self.lock:
            self.state.pop("transport_error", None)
            self.state["server_helper_identity"] = asdict(self.server.helper_identity)
            self.state["private_sid"] = self.server.private_sid
            self.persist()

    def run(self) -> int:
        with PrivateDirectory(self.directory):
            self.open_logs()
            try:
                self.serve()
                deadline = time.monotonic() + 30
                while not self.done.wait(.05):
                    if self.manifest.get("task_bound") and not identity_alive(identity(self.manifest["owner_identity"])):
                        self.stop.set()
                    cancel = self.directory / "cancel.json"
                    if cancel.exists():
                        try:
                            value = read_signed(cancel, self.capability)
                            owner = identity(value.get("owner_identity"))
                            if identity_alive(owner):
                                if value.get("control_epoch", -1) > self.state["control_epoch"]:
                                    self.control({**value, "action": "adopt"}, owner)
                                self.control(value, owner)
                        except Exception:
                            pass
                    if not self.state["started"] and (self.stop.is_set() or time.monotonic() >= deadline):
                        self.stop.set()
                        if self.worker is None:
                            self.finish(ForegroundResult("", "", 1, True, 0))
                            break
                    if self.server is not None and not self.server.alive and not self.transport_poisoned:
                        try:
                            self.server.close()
                            with self.lock:
                                self.state["control_epoch"] += 1
                                self.state["endpoint"] = r"\\.\pipe\ruocun-shell-" + uuid.uuid4().hex
                            self.serve()
                        except BaseException as error:
                            self.transport_poisoned = True
                            with self.lock:
                                self.state["transport_error"] = type(error).__name__
                                with suppress(BaseException):
                                    self.persist()
                if self.worker is not None:
                    self.worker.join()
            finally:
                if self.server is not None:
                    self.server.close()
                self.close_logs()
        return 0 if self.state["status"] in TERMINAL else 74


def main(directory: Path) -> int:
    if os.name != "nt":
        return 78
    try:
        directory = local_path(directory)
        ensure_private_dir(directory)
        runner = Runner(directory)
        signal.signal(signal.SIGTERM, lambda *_: runner.stop.set())
        signal.signal(signal.SIGINT, lambda *_: runner.stop.set())
        return runner.run()
    except BaseException as error:
        # 错误提示只使用异常类型，防止命令参数、控制凭据或底层 I/O 信息进入日志。
        print(f"Shell runner停止（{type(error).__name__}），请保留运行目录核实。", flush=True)
        return 74
