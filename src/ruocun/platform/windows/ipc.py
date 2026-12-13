"""由受监督的辅助进程执行 Windows 具名管道 I/O。

父进程通过私有标准流提供启动信息并验证实际对端。原生操作超时后需要确认已撤销或结束，缓冲区的生命周期至少覆盖该操作。
"""

from __future__ import annotations

import ctypes as C
import hashlib
import hmac
import importlib
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes as W
from dataclasses import asdict, dataclass
from typing import IO, Any, Protocol, cast

from ...json_codec import canonical as canonicalJson
from ...json_codec import jsonReader
from ...session.contract import ProcessIdentity
from ...session.process_identity import _start, process_identity
from ..process_tree import scrubbed_env
from .durable_file import _advapi32, _kernel
from .durable_file import _bind as bind
from .durable_file import _current_user_sid as sid
from .durable_file import _SecurityAttributes as SecurityAttributes

VERSION = 1
MAX_FRAME = 262144
HANDSHAKE_SECONDS = 3.0
CLEANUP_RESERVE = .5
K = _kernel()
A = _advapi32()
INVALID = C.c_void_p(-1).value
_HELPER_MODE = False
_BOOT_HINT: tuple[str, str] | None = None


def new_pipe(name: str) -> Any:
    security = descriptor(f"D:P(A;;FA;;;{sid()})")
    attributes = SecurityAttributes(C.sizeof(SecurityAttributes), security, False)
    try:
        handle = K.CreateNamedPipeW(name, 0x40080003, 8, 1, 8192, 8192, 0, C.byref(attributes))
        if handle == INVALID:
            raise C.WinError(C.get_last_error())
        return handle
    finally:
        K.LocalFree(security)


class _Transfer(Protocol):
    event: int
    error: int
    pending: bool

    def ConnectNamedPipe(self, handle: int, /) -> bool: ...
    def ReadFile(self, handle: int, size: int, /) -> None: ...
    def WriteFile(self, handle: int, data: bytes, /) -> None: ...
    def cancel(self) -> None: ...
    def getresult(self) -> bytes | int: ...


# 固定 CPython 3.11。原生对象持有事件和读写缓冲区，直到操作结束。
_new_transfer: Callable[[], _Transfer] = importlib.import_module("_overlapped").Overlapped
PENDING_IO: list[tuple[int, _Transfer]] = []


class PendingIoUnconfirmed(BaseException):
    """挂起的原生操作仍未确认结束。信号绕过普通的超时和断连处理，停止后续管道操作。"""


def stop_pending_process() -> None:
    if PENDING_IO:
        # 跳过解释器清理流程，避免在原生操作未完成时释放其资源。
        K.TerminateProcess(K.GetCurrentProcess(), 96)
        os._exit(96)


def close_pipe(handle: Any) -> None:
    if not any(pipe == handle for pipe, _ in PENDING_IO):
        checked(K.CloseHandle(handle))


def pipe_io(handle: Any, operation: str, data: bytes | int, deadline: float) -> bytes | int:
    if not _HELPER_MODE:
        raise IPCError("原生管道I/O仅允许在受监督helper中执行")
    if PENDING_IO:
        raise PendingIoUnconfirmed("process owns unconfirmed pending I/O")
    if time.monotonic() >= deadline:
        raise TimeoutError(operation)
    io = _new_transfer()
    PENDING_IO.append((handle, io))
    complete = timed_out = False
    try:
        try:
            if operation == "connect":
                if io.ConnectNamedPipe(handle):  # 对端先于 ConnectNamedPipe 接入。
                    complete = True
                    return b""
            elif operation == "read":
                io.ReadFile(handle, cast(int, data))
            else:
                io.WriteFile(handle, cast(bytes, data))
        except OSError:
            complete = not io.pending
            raise
        if io.error == 997:
            remaining = max(0, int((deadline - time.monotonic() - .25) * 1000))
            status = K.WaitForSingleObject(io.event, remaining)
            if status == 258:
                timed_out = True
                io.cancel()
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                if K.WaitForSingleObject(io.event, remaining) != 0:
                    raise RuntimeError("cancelled overlapped I/O did not complete before deadline")
            elif status != 0:
                raise C.WinError(C.get_last_error())
        try:
            value = io.getresult()
        except OSError as exc:
            if timed_out and exc.winerror == 995:
                raise TimeoutError(operation) from None
            raise
        finally:
            complete = not io.pending
        # 断管可能由 getresult 通过 error 报告。取消与真实失败同到时保留后者。
        if io.error and not (timed_out and io.error == 995):
            raise C.WinError(io.error)
        if timed_out:
            raise TimeoutError(operation)
        if operation == "read" and not value:
            raise C.WinError(109)
        return value
    finally:
        if not complete:
            reason = sys.exc_info()[1]
            raise PendingIoUnconfirmed(f"{operation}: completion unconfirmed; {reason}") from reason
        PENDING_IO.pop()
        del io


def _read_exact(read: Callable[[int], bytes], length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        part = read(length - len(data))
        if not part:
            raise EOFError("IPC helper管道已关闭")
        if len(part) == length:
            return part
        data.extend(part)
    return bytes(data)


def exact(handle: Any, length: int, deadline: float) -> bytes:
    return _read_exact(lambda n: cast(bytes, pipe_io(handle, "read", n, deadline)), length)


def send(handle: Any, data: bytes, deadline: float) -> None:
    frame = struct.pack("<I", len(data)) + data
    offset = 0
    while offset < len(frame):
        offset += cast(int, pipe_io(handle, "write", frame[offset:], deadline))


def receive(handle: Any, deadline: float, maximum: int = MAX_FRAME) -> bytes:
    size = struct.unpack("<I", exact(handle, 4, deadline))[0]
    if size == 0 or size > maximum:
        raise ValueError("too_large")
    return exact(handle, size, deadline)


def checked(result: Any) -> Any:
    if not result:
        raise C.WinError(C.get_last_error())
    return result


bind(K, "CreateNamedPipeW", [W.LPCWSTR, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD,
                           W.DWORD, C.POINTER(SecurityAttributes)], W.HANDLE)
bind(K, "DisconnectNamedPipe", [W.HANDLE])
bind(K, "WaitForSingleObject", [W.HANDLE, W.DWORD], W.DWORD)
bind(K, "OpenProcess", [W.DWORD, W.BOOL, W.DWORD], W.HANDLE)
bind(K, "TerminateProcess", [W.HANDLE, W.UINT])
bind(K, "GetCurrentProcess", [], W.HANDLE)
bind(K, "GetNamedPipeClientProcessId", [W.HANDLE, C.POINTER(W.DWORD)])
bind(K, "GetNamedPipeServerProcessId", [W.HANDLE, C.POINTER(W.DWORD)])
bind(K, "LocalFree", [C.c_void_p], C.c_void_p)


class IPCError(RuntimeError):
    """管道传输失败。调用方应保留执行状态，沿原运行身份查询结果。"""


class CleanupUnconfirmed(IPCError):
    """辅助进程尚未确认退出。保留句柄，防止新的传输与它争用端点。"""


def descriptor(sddl: str) -> Any:
    value = C.c_void_p()
    checked(A.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, C.byref(value), None))
    return value


def _pipe_acl(handle: Any) -> str:
    security, dacl = C.c_void_p(), C.c_void_p()
    error = A.GetSecurityInfo(handle, 6, 4, None, None, C.byref(dacl), None, C.byref(security))
    if error:
        raise C.WinError(error)
    text = W.LPWSTR()
    try:
        checked(A.ConvertSecurityDescriptorToStringSecurityDescriptorW(security, 1, 4, C.byref(text), None))
        result = text.value
        if not dacl or result != f"D:P(A;;FA;;;{sid()})":
            raise IPCError("管道DACL读回与当前用户私有ACL不一致")
        return result
    finally:
        if text:
            K.LocalFree(C.cast(text, C.c_void_p))
        K.LocalFree(security)


canonical: Callable[[dict[str, Any]], bytes] = canonicalJson


def _encode_body(value: dict[str, Any]) -> bytes:
    body = canonical(value)
    if not body or len(body) > MAX_FRAME:
        raise ValueError("IPC帧超过UTF8字节上限")
    return body


def encode_frame(value: dict[str, Any]) -> bytes:
    body = _encode_body(value)
    return struct.pack("<I", len(body)) + body


_readJson = jsonReader("IPC不接受非法JSON数值")


def _decode(body: bytes) -> dict[str, Any]:
    result = _readJson(body.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("IPC帧必须为对象")
    return result


def read_frame(stream: IO[bytes]) -> dict[str, Any]:
    size = struct.unpack("<I", _read_exact(stream.read, 4))[0]
    if size == 0 or size > MAX_FRAME:
        raise ValueError("IPC帧长度无效")
    return _decode(_read_exact(stream.read, size))


def _stdio_send(value: dict[str, Any]) -> None:
    sys.stdout.buffer.write(encode_frame(value))
    sys.stdout.buffer.flush()


class _ProcessInfo(C.Structure):
    _fields_ = [("status", W.LONG), ("peb", C.c_void_p), ("affinity", C.c_size_t),
                ("priority", W.LONG), ("pid", C.c_size_t), ("parent", C.c_size_t)]


_query_process = bind(C.WinDLL("ntdll"), "NtQueryInformationProcess",
                      [W.HANDLE, W.ULONG, C.POINTER(_ProcessInfo), W.ULONG, C.POINTER(W.ULONG)], W.LONG)


def _parent_pid(pid: int) -> int:
    handle = K.OpenProcess(0x101000, False, pid)
    if not handle:
        raise IPCError("无法核实helper父进程")
    try:
        info, length = _ProcessInfo(), W.ULONG()
        if (_query_process(handle, 0, C.byref(info), C.sizeof(info), C.byref(length)) != 0
                or length.value != C.sizeof(info) or info.pid != pid
                or K.WaitForSingleObject(handle, 0) != 258):
            raise IPCError("无法核实helper父进程")
        return int(info.parent)
    finally:
        checked(K.CloseHandle(handle))


@dataclass(frozen=True)
class PeerIdentity:
    helper_pid: int
    parent_pid: int
    owner_pid: int
    helper_identity: ProcessIdentity
    owner_identity: ProcessIdentity


def _peer(pid: int, owner: int) -> PeerIdentity:
    parent = _parent_pid(pid)
    # 虚拟环境启动器可能转发一次，此处最多向上核验这一层。
    if parent != owner and _parent_pid(parent) != owner:
        raise IPCError("helper与控制进程身份不匹配")
    identity, owner_identity = _identity(pid), _identity(owner)
    if identity is None or owner_identity is None:
        raise IPCError("helper或控制进程已退出")
    return PeerIdentity(pid, parent, owner, identity, owner_identity)


def _identity(pid: int) -> ProcessIdentity | None:
    if _BOOT_HINT is None:
        return process_identity(pid)
    handle = checked(K.OpenProcess(0x101000, False, pid))
    try:
        status = K.WaitForSingleObject(handle, 0)
        if status == 0:
            return None
        if status != 258:
            raise IPCError("无法核实进程存活身份")
        return ProcessIdentity(_BOOT_HINT[0], _BOOT_HINT[1], pid, _start(handle))
    finally:
        checked(K.CloseHandle(handle))


def _endpoint(name: str) -> None:
    if not re.fullmatch(r"\\\\\.\\pipe\\ruocun-[a-zA-Z0-9-]{16,120}", name):
        raise ValueError("仅支持本机随机RuoCun具名管道")


def _mac(capability: bytes, challenge: bytes, value: dict[str, Any]) -> str:
    return hmac.new(capability, challenge + canonical(value), hashlib.sha256).hexdigest()


def _receive_object(handle: Any, deadline: float) -> dict[str, Any]:
    return _decode(receive(handle, deadline))


def _send_object(handle: Any, value: dict[str, Any], deadline: float) -> None:
    send(handle, _encode_body(value), deadline)


def _server(config: dict[str, Any], owner_handle: Any) -> None:
    capability = bytes.fromhex(config["capability"])
    handle = new_pipe(config["endpoint"])
    try:
        _stdio_send({"kind": "ready", "pid": os.getpid(), "private_sid": sid(), "pipe_acl": _pipe_acl(handle)})
        while True:
            owner_status = K.WaitForSingleObject(owner_handle, 0)
            if owner_status == 0:
                return
            if owner_status != 258:
                raise IPCError("无法确认runner owner存活状态")
            try:
                pipe_io(handle, "connect", 0, time.monotonic() + .5)
            except TimeoutError:
                continue
            deadline = time.monotonic() + HANDSHAKE_SECONDS
            try:
                challenge = os.urandom(32)
                _send_object(handle, {"version": VERSION, "challenge": challenge.hex()}, deadline)
                envelope = _receive_object(handle, deadline)
                request_body = {"version": envelope.get("version"), "owner_pid": envelope.get("owner_pid"),
                                "payload": envelope.get("payload")}
                if type(envelope.get("version")) is not int or envelope["version"] != VERSION:
                    raise IPCError("IPC协议版本不匹配")
                if not isinstance(envelope.get("mac"), str) or not hmac.compare_digest(
                    envelope["mac"], _mac(capability, challenge, request_body),
                ):
                    raise IPCError("IPC认证失败")
                client = W.DWORD()
                checked(K.GetNamedPipeClientProcessId(handle, C.byref(client)))
                peer = _peer(int(client.value), int(envelope["owner_pid"]))
                if not isinstance(envelope.get("payload"), dict):
                    raise ValueError("IPC请求必须为对象")
                _stdio_send({"kind": "request", "payload": envelope["payload"], "peer": asdict(peer)})
                response = read_frame(sys.stdin.buffer)
                response_body = {"version": VERSION, "response": response["payload"]}
                _send_object(handle, {**response_body, "mac": _mac(capability, challenge, response_body)}, deadline)
                if exact(handle, 1, deadline) != b"a":
                    raise IPCError("IPC确认无效")
            except (OSError, TimeoutError, ValueError, TypeError, KeyError, IPCError):
                pass
            finally:
                if not PENDING_IO:
                    K.DisconnectNamedPipe(handle)
    finally:
        close_pipe(handle)


def _client(config: dict[str, Any]) -> dict[str, Any]:
    deadline = float(config["deadline"])
    capability = bytes.fromhex(config["capability"])
    while True:
        handle = K.CreateFileW(config["endpoint"], 0x12019b, 0, None, 3, 0x40000000, None)
        if handle != INVALID:
            break
        error = C.get_last_error()
        if error not in {2, 231} or time.monotonic() >= deadline:
            raise C.WinError(error)
        time.sleep(min(.01, max(0, deadline - time.monotonic())))
    try:
        server = W.DWORD()
        checked(K.GetNamedPipeServerProcessId(handle, C.byref(server)))
        if server.value != config["expected_server_pid"]:
            raise IPCError("管道server helper身份不匹配")
        greeting = _receive_object(handle, deadline)
        if type(greeting.get("version")) is not int or greeting["version"] != VERSION:
            raise IPCError("IPC协议版本不匹配")
        challenge = bytes.fromhex(greeting["challenge"])
        if len(challenge) != 32:
            raise IPCError("IPC挑战无效")
        body = {"version": VERSION, "owner_pid": config["owner_pid"], "payload": config["payload"]}
        _send_object(handle, {**body, "mac": _mac(capability, challenge, body)}, deadline)
        envelope = _receive_object(handle, deadline)
        signed = {"version": envelope.get("version"), "response": envelope.get("response")}
        if type(envelope.get("version")) is not int or envelope["version"] != VERSION:
            raise IPCError("IPC响应版本不匹配")
        if not isinstance(envelope.get("mac"), str) or not hmac.compare_digest(
            envelope["mac"], _mac(capability, challenge, signed),
        ):
            raise IPCError("IPC响应认证失败")
        if not isinstance(envelope.get("response"), dict):
            raise ValueError("IPC响应必须为对象")
        pipe_io(handle, "write", b"a", deadline)
        return cast(dict[str, Any], envelope["response"])
    finally:
        close_pipe(handle)


def helper_main() -> int:
    global _HELPER_MODE, _BOOT_HINT
    _HELPER_MODE = True
    owner_handle: Any = None
    try:
        _stdio_send({"kind": "identity", "pid": os.getpid(), "start": _start(K.GetCurrentProcess())})
        config = read_frame(sys.stdin.buffer)
        if config["host"] != socket.gethostname() or not isinstance(config["boot"], str):
            raise IPCError("helper启动身份缓存无效")
        # 由父进程把已核验的启动身份通过私有标准流传给子进程，管道请求不能自报该身份。
        _BOOT_HINT = (config["host"], config["boot"])
        _endpoint(config["endpoint"])
        peer = _peer(os.getpid(), config["owner_pid"])
        owner_handle = checked(K.OpenProcess(0x101000, False, peer.owner_pid))
        if _start(owner_handle) != peer.owner_identity.start:
            raise IPCError("IPC owner进程创建身份已变化")
        if len(bytes.fromhex(config["capability"])) != 32:
            raise ValueError("capability必须为32字节")
        if config["mode"] == "server":
            _server(config, owner_handle)
        elif config["mode"] == "client":
            _stdio_send({"kind": "result", "payload": _client(config)})
        else:
            raise ValueError("未知helper角色")
        return 0
    except Exception as exc:
        _stdio_send({"kind": "error", "type": type(exc).__name__, "winerror": getattr(exc, "winerror", None)})
        return 1
    finally:
        try:
            if owner_handle is not None:
                checked(K.CloseHandle(owner_handle))
        finally:
            stop_pending_process()


_UNCONFIRMED_HELPERS: list[_Helper] = []


class _Helper:
    def __init__(self, command: Sequence[str] | None, environ: Mapping[str, str] | None, deadline: float) -> None:
        for previous in tuple(_UNCONFIRMED_HELPERS):
            previous.close(deadline)
        argv = list(command) if command is not None else [
            sys.executable, "-I", "-X", "utf8", "-m", "ruocun", "--ruocun-ipc-helper",
        ]
        self._messages: queue.Queue[dict[str, Any] | BaseException] = queue.Queue(maxsize=4)
        self._closed = threading.Event()
        self._send_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._finished = False
        self._writers: list[threading.Thread] = []
        self._handle: Any = None
        self.identity: ProcessIdentity | None = None
        self.process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=scrubbed_env(environ), creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True,
        )
        self._reader = threading.Thread(target=self._read, name="ruocun-ipc-stdio", daemon=True)
        self._reader.start()
        try:
            message = self.take(deadline)
            if message.get("kind") != "identity":
                raise IPCError("IPC helper身份握手失败")
            pid = message["pid"]
            self._handle = checked(K.OpenProcess(0x101001, False, pid))
            actual_start = _start(self._handle)
            actual = _peer(pid, os.getpid()).helper_identity
            if actual_start != actual.start or message["start"] != actual.start:
                raise IPCError("IPC helper实际进程身份不匹配")
            self.identity = actual
        except BaseException:
            self.close(deadline)
            raise

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            while not self._closed.is_set():
                value = read_frame(self.process.stdout)
                self._messages.put(value, timeout=HANDSHAKE_SECONDS)
        except BaseException as exc:
            try:
                self._messages.put_nowait(exc)
            except queue.Full:
                pass

    def take(self, deadline: float | None) -> dict[str, Any]:
        while not self._closed.is_set():
            remaining = HANDSHAKE_SECONDS if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("IPC helper总期限已到")
            try:
                value = self._messages.get(timeout=min(.1, remaining))
            except queue.Empty:
                continue
            if isinstance(value, BaseException):
                raise IPCError("IPC helper传输已停止") from value
            if value.get("kind") == "error":
                raise IPCError(f"IPC helper拒绝请求（{value.get('type')}，Win32 {value.get('winerror')}）")
            return value
        raise IPCError("IPC helper已关闭")

    def send(self, value: dict[str, Any], deadline: float) -> None:
        data = encode_frame(value)
        result: queue.Queue[Exception | None] = queue.Queue(maxsize=1)
        if not self._send_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("IPC helper发送队列超时")
        try:
            if self._closed.is_set():
                raise IPCError("IPC helper已关闭")

            def write() -> None:
                try:
                    assert self.process.stdin is not None
                    self.process.stdin.write(data)
                    self.process.stdin.flush()
                    result.put(None)
                except Exception as exc:
                    result.put(exc)

            worker = threading.Thread(target=write, name="ruocun-ipc-write", daemon=True)
            self._writers.append(worker)
            worker.start()
            try:
                error = result.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as exc:
                raise TimeoutError("IPC helper发送超时") from exc
            if error is not None:
                raise IPCError("IPC helper发送失败") from error
            worker.join(timeout=max(0, deadline - time.monotonic()))
            if worker.is_alive():
                raise CleanupUnconfirmed("IPC helper写入线程收尾未确认")
            self._writers.remove(worker)
        finally:
            self._send_lock.release()

    def configure(self, config: dict[str, Any], deadline: float) -> None:
        assert self.identity is not None
        self.send({**config, "owner_pid": os.getpid(), "host": self.identity.host,
                   "boot": self.identity.boot}, deadline)

    def close(self, deadline: float) -> None:
        if not self._close_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise CleanupUnconfirmed("IPC helper收尾正在进行，尚未确认完成")
        try:
            if self._finished:
                return
            self._close(deadline)
            if self in _UNCONFIRMED_HELPERS:
                _UNCONFIRMED_HELPERS.remove(self)
            self._finished = True
        finally:
            self._close_lock.release()

    def _close(self, deadline: float) -> None:
        self._closed.set()
        try:
            if self._handle is not None:
                status = K.WaitForSingleObject(self._handle, 0)
                if status == 258:
                    # 进程可能已自行退出，此时 TerminateProcess 返回拒绝访问。仍须通过同一句柄确认。
                    if not K.TerminateProcess(self._handle, 97) and (error := C.get_last_error()) != 5:
                        raise C.WinError(error)
                    remaining = max(0, int((deadline - time.monotonic()) * 1000))
                    if K.WaitForSingleObject(self._handle, remaining) != 0:
                        raise CleanupUnconfirmed("IPC helper退出未确认")
                elif status != 0:
                    raise C.WinError(C.get_last_error())
            elif self.process.poll() is None:
                # 配置尚未发送时辅助进程还不能创建端点，关闭 stdin 可结束启动等待。
                assert self.process.stdin is not None
                self.process.stdin.close()
            self.process.wait(timeout=max(.001, deadline - time.monotonic()))
            self._reader.join(timeout=max(0, deadline - time.monotonic()))
            for writer in self._writers:
                writer.join(timeout=max(0, deadline - time.monotonic()))
            if self._reader.is_alive() or any(writer.is_alive() for writer in self._writers):
                raise CleanupUnconfirmed("IPC helper stdio收口未确认")
        except BaseException as exc:
            if self not in _UNCONFIRMED_HELPERS:
                _UNCONFIRMED_HELPERS.append(self)
            raise CleanupUnconfirmed("IPC helper退出/资源收口尚未确认，句柄已保留") from exc
        if self._handle is not None:
            checked(K.CloseHandle(self._handle))
            self._handle = None
        if self.process.stdin is not None:
            self.process.stdin.close()
        if self.process.stdout is not None:
            self.process.stdout.close()


class PipeServer:
    def __init__(
        self, pipe_name: str, capability: bytes,
        handler: Callable[[dict[str, Any], PeerIdentity], dict[str, Any]], *,
        helper_command: Sequence[str] | None = None, environ: Mapping[str, str] | None = None,
    ) -> None:
        _endpoint(pipe_name)
        if len(capability) != 32:
            raise ValueError("capability必须为32字节")
        self.pipe_name, self._capability, self._handler = pipe_name, capability, handler
        self._command, self._environment = helper_command, environ
        self._helper: _Helper | None = None
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self.error: BaseException | None = None
        self.helper_identity: ProcessIdentity | None = None
        self.helper_pid = 0
        self.private_sid = ""
        self.pipe_acl = ""

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stopped.is_set() and self.error is None

    def start(self, deadline: float) -> PipeServer:
        if self._helper is not None:
            raise IPCError("IPC server已经启动，故障后需新nonce端点")
        helper = self._helper = _Helper(self._command, self._environment, deadline)
        try:
            helper.configure({"mode": "server", "endpoint": self.pipe_name,
                              "capability": self._capability.hex()}, deadline)
            ready = helper.take(deadline)
            if ready.get("kind") != "ready" or helper.identity is None or ready.get("pid") != helper.identity.pid:
                raise IPCError("IPC server就绪身份不匹配")
            self.helper_identity = helper.identity
            self.helper_pid = helper.identity.pid
            self.private_sid = ready["private_sid"]
            self.pipe_acl = ready["pipe_acl"]
            self._thread = threading.Thread(target=self._pump, name="ruocun-ipc-server", daemon=True)
            self._thread.start()
            return self
        except BaseException:
            helper.close(deadline)
            raise

    def _pump(self) -> None:
        assert self._helper is not None
        try:
            while not self._stopped.is_set():
                message = self._helper.take(None)
                if message.get("kind") != "request":
                    raise IPCError("IPC helper请求类型无效")
                data = message["peer"]
                peer = _peer(data["helper_pid"], data["owner_pid"])
                if asdict(peer) != data:
                    raise IPCError("IPC客户端进程身份已变化")
                response = self._handler(message["payload"], peer)
                self._helper.send({"payload": response}, time.monotonic() + HANDSHAKE_SECONDS - CLEANUP_RESERVE)
        except BaseException as exc:
            if not self._stopped.is_set():
                self.error = exc
        finally:
            self._helper.close(time.monotonic() + HANDSHAKE_SECONDS)

    def close(self) -> None:
        self._stopped.set()
        deadline = time.monotonic() + HANDSHAKE_SECONDS
        if self._helper is not None:
            self._helper.close(deadline)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=max(0, deadline - time.monotonic()))
            if self._thread.is_alive():
                raise CleanupUnconfirmed("IPC server处理线程收口未确认")


def request(
    pipe_name: str, capability: bytes, payload: dict[str, Any], *, expected_server_pid: int,
    deadline: float, helper_command: Sequence[str] | None = None, environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    _endpoint(pipe_name)
    if len(capability) != 32:
        raise ValueError("capability必须为32字节")
    operation_deadline = deadline - CLEANUP_RESERVE
    if operation_deadline <= time.monotonic():
        raise TimeoutError("IPC请求没有足够期限")
    helper = _Helper(helper_command, environ, operation_deadline)
    try:
        helper.configure({"mode": "client", "endpoint": pipe_name, "capability": capability.hex(),
                          "payload": payload, "expected_server_pid": expected_server_pid,
                          "deadline": operation_deadline}, operation_deadline)
        value = helper.take(operation_deadline)
        if value.get("kind") != "result" or not isinstance(value.get("payload"), dict):
            raise IPCError("IPC helper响应无效")
        return cast(dict[str, Any], value["payload"])
    finally:
        helper.close(deadline)


