"""选择 Shell 方言，过滤子进程环境中的敏感项，并监督前台进程树。

Windows 用 Job 管理整棵树，POSIX 用独立进程组。取消和超限的回收在这里统一处理。
"""

from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal

if TYPE_CHECKING:
    from .shell_plan import ShellExecutionPlan

_SENSITIVE_ENV = re.compile(
    r"API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|DEEPSEEK|ANTHROPIC|OPENAI|"
    r"AWS_(ACCESS|SECRET|SESSION)|GH_TOKEN|GITHUB_TOKEN|NPM_TOKEN|PRIVATE_KEY", re.I
)
OUT_CAP = 10 * 1024 * 1024
OutputCallback = Callable[[Literal["stdout", "stderr"], str], None]
ChunkCallback = Callable[[int, bytes], None]


_PSEC_DENIED = (b'{"error":{"code":"backend_error","message":"failed to create the process security environment: '
                b'CreateProcessSecurityEnvironment failed (HRESULT = 0x80070005)"}}')
MXC_PSEC_HINT = (
    "MXC 报告 Windows 拒绝创建进程隔离环境（CreateProcessSecurityEnvironment，0x80070005）。"
    "请先核对任务现场，勿重复执行。可在普通 Windows 终端运行 ruocun --sandbox-check 检查宿主。"
)


class ShellLaunchUnconfirmed(RuntimeError):
    """沙箱没有确认原始命令进程已创建。诊断不构成可重放凭证。"""

    def __init__(self, message: str = "", *, mxc_psec_denied: bool = False) -> None:
        self.mxc_psec_denied = mxc_psec_denied
        super().__init__(message + MXC_PSEC_HINT if mxc_psec_denied else message)


class ShellLaunchRejected(RuntimeError):
    """可信后端证据表明原始命令未启动。"""


class ShellOutputDenied(ShellLaunchRejected):
    """原生沙箱在命令启动前拒绝独占创建指定输出，且宿主目录已复核。"""


class ShellGroupExitUnconfirmed(RuntimeError):
    """监管者仍持有组长身份，当前不能确认进程树已经退出。"""


@dataclass(frozen=True)
class ForegroundResult:
    stdout: str
    stderr: str
    code: int
    aborted: bool
    elapsedMs: int
    stdoutRaw: bytes = b""
    stderrRaw: bytes = b""
    decodingDiagnostics: tuple[str, ...] = ()
    outputCapped: bool = False
    timedOut: bool = False


class _Deadline(threading.Event):
    def __init__(self, parent: threading.Event, milliseconds: int) -> None:
        super().__init__()
        self.parent = parent
        self.deadline = time.monotonic() + milliseconds / 1000
        self.expired = False

    def is_set(self) -> bool:
        if self.parent.is_set() or super().is_set():
            return True
        self.expired = time.monotonic() >= self.deadline
        return self.expired


def scrubbed_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    values = os.environ if environ is None else environ
    return {key: value for key, value in values.items() if not _SENSITIVE_ENV.search(key)}


def _write_process_input(stream: BinaryIO, payload: bytes, errors: list[BaseException]) -> None:
    try:
        with stream:
            remaining = memoryview(payload)
            while remaining:
                count = stream.write(remaining)
                if not count:
                    raise OSError("进程输入未完整发送。")
                remaining = remaining[count:]
    except BrokenPipeError:
        pass  # Hook 可能不读输入就关闭 stdin，此时发送端结束写入即可。
    except BaseException as error:
        errors.append(error)


class _PipeCapture:
    """共用 stdout/stderr 的限额与错误传播；各平台仍单独负责进程树回收。"""

    def __init__(self, cap: int, capture: bool, per_stream: bool, on_chunk: ChunkCallback | None,
                 stdout_filter: Callable[[bytes], bytes] | None) -> None:
        self.output = [bytearray(), bytearray()]
        self.errors: list[BaseException] = []
        self.capped = threading.Event()
        self.lock = threading.Lock()
        self.cap, self.capture, self.per_stream = cap, capture, per_stream
        self.on_chunk, self.stdout_filter = on_chunk, stdout_filter

    def drain(self, source: BinaryIO | int, index: int) -> None:
        try:
            # Windows 的管道由读线程接管；POSIX 复用 Popen 的流并按原方式无缓冲读取。
            with os.fdopen(source, "rb", buffering=0) if isinstance(source, int) else source as stream:
                read = stream.read if isinstance(source, int) else partial(os.read, stream.fileno())
                while chunk := read(65536):
                    if index == 0 and self.stdout_filter is not None:
                        chunk = self.stdout_filter(chunk)
                        if not chunk:
                            continue
                    if self.capture:
                        with self.lock:
                            used = len(self.output[index])
                            if not self.per_stream:
                                used += len(self.output[1 - index])
                            remaining = self.cap - used
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                                self.capped.set()
                            self.output[index].extend(chunk)
                    if chunk and self.on_chunk is not None:
                        self.on_chunk(index, chunk)
        except BaseException as error:
            self.errors.append(error)

    def finish(self, readers: list[threading.Thread], code: int, aborted: bool) -> tuple[bytes, bytes, int, bool, bool]:
        for reader in readers:
            reader.join(10)
            if reader.is_alive():
                raise RuntimeError("Shell输出管道退出未确认。")
        for error in self.errors:
            if isinstance(error, ShellLaunchUnconfirmed):
                raise error
        if self.errors:
            raise RuntimeError("无法读取Shell输出。") from self.errors[0]
        return bytes(self.output[0]), bytes(self.output[1]), code, aborted, self.capped.is_set()


def _run_posix(
    argv: list[str], cwd: str, env: dict[str, str], signal: threading.Event,
    onChunk: ChunkCallback | None = None, *, captureOutput: bool = True,
    stdinData: bytes | None = None, cap: int = OUT_CAP, perStreamLimit: bool = False,
    onStarted: Callable[[], None] | None = None, stdoutFilter: Callable[[bytes], bytes] | None = None,
    stdoutStream: BinaryIO | None = None,
) -> tuple[bytes, bytes, int, bool, bool]:
    darwin_group = None
    if sys.platform == "darwin" and len(argv) >= 3 and argv[:2] == ["/usr/bin/sandbox-exec", "-p"]:
        from .darwin_process_group import DarwinProcessGroup
        darwin_group = DarwinProcessGroup()
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL if stdinData is None else subprocess.PIPE,
            stdout=subprocess.PIPE if stdoutStream is None else stdoutStream,
            stderr=subprocess.PIPE, start_new_session=True,
        )
    except OSError as error:
        if onStarted is None:
            raise
        raise ShellLaunchRejected("Shell 启动文件或工作目录不可用，命令未执行。") from error
    # 以独立进程组启动，后续可一次终止 Shell 和同组子进程。
    signals = importlib.import_module("signal")
    killpg = getattr(os, "killpg")
    capture = _PipeCapture(cap, captureOutput, perStreamLimit, onChunk, stdoutFilter)

    def stop_group() -> None:
        try:
            killpg(process.pid, signals.SIGKILL)
        except ProcessLookupError:
            pass

    readers = [threading.Thread(target=capture.drain, args=(stream, index), daemon=True)
               for index, stream in enumerate((process.stdout, process.stderr)) if stream is not None]
    if stdinData is not None:
        assert process.stdin is not None
        readers.append(threading.Thread(target=_write_process_input, args=(process.stdin, stdinData, capture.errors), daemon=True))
    aborted = False
    try:
        if onStarted is not None:
            onStarted()
        for reader in readers:
            reader.start()
        while not (darwin_group.leader_exited(process.pid) if darwin_group else process.poll() is not None):
            if signal.is_set() or capture.capped.is_set() or capture.errors:
                aborted = signal.is_set()
                break
            time.sleep(.02)
    finally:
        # 所有组信号都先于最终 wait。可撤回的 Seatbelt 授权还需确认组内工作已结束。
        if darwin_group:
            try:
                darwin_group.stop(process.pid)
            except (OSError, RuntimeError) as error:
                raise ShellGroupExitUnconfirmed("Seatbelt 进程组退出未确认，目录授权的回收仍待核实。") from error
        else:
            stop_group()
        code = process.wait()
    return capture.finish(readers, code, aborted)


def run_foreground_argv(
    argv: list[str], cwd: str, signal: threading.Event, *, environ: Mapping[str, str] | None = None,
    commandLine: str | None = None, codec: str = "utf-8", onOutput: OutputCallback | None = None,
    decodeClixml: bool = False, onRawOutput: ChunkCallback | None = None, captureOutput: bool = True,
    onLogOutput: OutputCallback | None = None, stdinData: bytes | None = None, outputLimit: int | None = None,
    stdoutFilter: Callable[[bytes], bytes] | None = None,
    onStarted: Callable[[], None] | None = None,
    stdoutStream: BinaryIO | None = None,
) -> ForegroundResult:
    """用已解析的可执行文件绝对路径和参数启动受控前台进程树。"""
    start = time.monotonic()
    if signal.is_set():
        return ForegroundResult("", "", 1, True, 0)
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError("前台参数入口需要绝对可执行文件路径。")
    from .shell_output import ShellOutputDecoder
    decoders = [ShellOutputDecoder(codec), ShellOutputDecoder(codec, clixml=decodeClixml or Path(argv[0]).name.casefold() in {"powershell.exe", "pwsh.exe"}, clixmlLimit=OUT_CAP if not captureOutput else None)]
    decoded: list[list[str]] = [[], []]
    observer_errors: list[str] = []
    names: tuple[Literal["stdout", "stderr"], ...] = ("stdout", "stderr")

    def emit(index: int, text: str) -> None:
        if onLogOutput is not None:
            onLogOutput(names[index], text)
        if onOutput is not None and not signal.is_set():
            try:
                onOutput(names[index], text)
            except Exception as error:
                message = f"实时输出回调不可用（{type(error).__name__}）；完整结果仍保留"
                if message not in observer_errors:
                    observer_errors.append(message)

    def chunk(index: int, raw: bytes) -> None:
        if onRawOutput is not None:
            onRawOutput(index, raw)
        text = decoders[index].feed(raw)
        if text:
            if captureOutput:
                decoded[index].append(text)
            emit(index, text)

    env = scrubbed_env(environ)
    cap = OUT_CAP if outputLimit is None else outputLimit
    if os.name == "nt":
        from .windows.process_tree import run_managed

        stdout, stderr, code, aborted, capped = run_managed(
            argv, cwd, env, signal, cap, commandLine=commandLine, onChunk=chunk, captureOutput=captureOutput,
            stdinData=stdinData, perStreamLimit=outputLimit is not None, stdoutFilter=stdoutFilter, onStarted=onStarted,
            stdoutStream=stdoutStream,
        )
    else:
        stdout, stderr, code, aborted, capped = _run_posix(
            argv, cwd, env, signal, onChunk=chunk, captureOutput=captureOutput,
            stdinData=stdinData, cap=cap, perStreamLimit=outputLimit is not None, onStarted=onStarted,
            stdoutFilter=stdoutFilter, stdoutStream=stdoutStream,
        )
    for index, decoder in enumerate(decoders):
        tail = decoder.finish()
        if tail:
            if captureOutput:
                decoded[index].append(tail)
            emit(index, tail)
    diagnostics = [f"{names[index]}: {note}" for index, decoder in enumerate(decoders) for note in decoder.diagnostics]
    diagnostics.extend(observer_errors)
    out, err = "".join(decoded[0]), "".join(decoded[1])
    if diagnostics:
        note = "\n[输出解码] " + "；".join(diagnostics)
        err += note
        emit(1, note)
    emit(0, "")
    emit(1, "")
    if capped and outputLimit is None:
        err += "\n[输出超过 10MB 上限被截断,请用更精确的命令或重定向到文件后再 Grep/Read]"
    return ForegroundResult(out, err, code, aborted, round((time.monotonic() - start) * 1000),
                            stdout, stderr, tuple(diagnostics), capped)


def run_foreground_plan(plan: "ShellExecutionPlan", signal: threading.Event, *, onOutput: OutputCallback | None = None,
                        onRawOutput: ChunkCallback | None = None, captureOutput: bool = True,
                        onLogOutput: OutputCallback | None = None,
                        onStarted: Callable[[], None] | None = None) -> ForegroundResult:
    from .shell_plan import _words
    words = _words(plan.command) or []
    powershell = {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
    decode_clixml = bool(words and Path(words[0]).name.casefold() in powershell) or any(
        Path(wrapper.partition("\n")[0]).name.casefold() in powershell for wrapper in plan.analysis.wrappers)
    deadline = _Deadline(signal, plan.timeoutMs) if plan.timeoutMs is not None else None
    execution_signal = deadline or signal
    markers: tuple[bytes, ...] | None = None
    confirmed = rejected = blocked = False
    received = bytearray()
    backend_name = "MXC" if os.name == "nt" else "POSIX 沙箱"

    def accept_start(chunk: bytes) -> bytes:
        nonlocal confirmed, rejected, blocked
        assert markers is not None
        started_marker, refused_marker = markers[:2]
        if confirmed:
            return chunk
        if rejected or blocked:
            raise ShellLaunchUnconfirmed(f"{backend_name} 拒绝帧后出现额外输出，原命令执行结果未确认。")
        needed = len(started_marker) - len(received)
        received.extend(chunk[:needed])
        if not any(marker.startswith(received) for marker in markers):
            raise ShellLaunchUnconfirmed(f"{backend_name} 启动确认不匹配，原命令执行结果未确认。")
        if len(received) != len(started_marker):
            return b""
        if received != started_marker:
            if chunk[needed:]:
                raise ShellLaunchUnconfirmed(f"{backend_name} 拒绝帧与后续输出冲突，原命令执行结果未确认。")
            rejected = received == refused_marker
            blocked = not rejected
            return b""
        confirmed = True
        if onStarted is not None:
            onStarted()
        return chunk[needed:]

    with ExitStack() as resources:
        stdout_stream = None
        argv = list(plan.argv)
        posix_parent = None
        if os.name == "nt":
            from .file_contract import AtomicFileError
            from .windows.mxc_bridge import create_stdout_file
            from .windows.sandbox import (
                WindowsSandboxError,
                discardWindowsSandboxRequest,
                pinStdoutParent,
                probeWindowsSandboxRequest,
                stdoutTargetMissing,
                windowsSandboxLaunchMarkers,
            )
            try:
                markers = windowsSandboxLaunchMarkers(plan)
                if markers is not None:
                    resources.callback(discardWindowsSandboxRequest, plan)
                    if not execution_signal.is_set():
                        probeWindowsSandboxRequest(plan, execution_signal)
            except (OSError, ValueError, AtomicFileError, WindowsSandboxError) as error:
                raise ShellLaunchRejected("MXC 无法准备或应用沙箱策略，命令未执行。") from error
            try:
                if plan.stdoutFile is not None and not execution_signal.is_set():
                    if plan.wslDistribution is not None or (plan.sandbox is not None and markers is None):
                        raise WindowsSandboxError("当前执行后端不支持可信的标准输出文件。")
                    resources.enter_context(pinStdoutParent(plan))
                    if markers is None and not execution_signal.is_set():
                        stdout_stream = resources.enter_context(create_stdout_file(plan.stdoutFile))
            except (OSError, ValueError, AtomicFileError, WindowsSandboxError) as error:
                raise ShellLaunchRejected("标准输出目标已存在或无法安全创建，命令未执行。") from error
        elif sys.platform in {"linux", "darwin"} and plan.stdoutFile is not None and not execution_signal.is_set():
            from .posix_output import (
                createOutput,
                pinParent,
                policyBlocked,
                sandboxOutput,
            )
            try:
                posix_parent = resources.enter_context(pinParent(plan))
                if plan.argv == ("/bin/sh", "-c", plan.command) and plan.sandbox is None:
                    stdout_stream = resources.enter_context(createOutput(posix_parent, Path(plan.stdoutFile).name))
                else:
                    argv, markers = sandboxOutput(plan)
            except (OSError, ValueError) as error:
                raise ShellLaunchRejected("标准输出路径、目录身份或原生后端不可用，命令未执行。") from error
        elif plan.stdoutFile is not None and not execution_signal.is_set():
            raise ShellLaunchRejected("当前执行后端不支持可信的标准输出文件，命令未执行。")
        raw_output = onRawOutput
        startup_error = bytearray()
        if os.name == "nt" and markers is not None and not captureOutput:
            # 受管命令按块落盘。只在启动帧前暂存一条固定长度的诊断，不复制完整日志。
            def observe(index: int, data: bytes) -> None:
                if index == 1 and not confirmed and len(startup_error) < 256:
                    startup_error.extend(data[:256 - len(startup_error)])
                if onRawOutput is not None:
                    onRawOutput(index, data)

            raw_output = observe
        result = run_foreground_argv(
            argv, plan.cwd, execution_signal, environ=dict(plan.environment), commandLine=plan.commandLine,
            codec=plan.codec, onOutput=onOutput, decodeClixml=decode_clixml, onRawOutput=raw_output,
            captureOutput=captureOutput, onLogOutput=onLogOutput, stdoutFilter=accept_start if markers is not None else None,
            onStarted=onStarted if markers is None else None, stdoutStream=stdout_stream,
        )
        if not result.aborted and not execution_signal.is_set():
            if markers is not None and not (confirmed or rejected or blocked):
                # stderr 只为用户提供诊断，永远不能作为启动拒绝或允许重放的证据。
                error_bytes = result.stderrRaw if captureOutput else startup_error
                psec = (os.name == "nt" and not received and result.code != 0
                        and len(error_bytes) < 256 and error_bytes.strip() == _PSEC_DENIED)
                raise ShellLaunchUnconfirmed(
                    f"{backend_name} 执行器退出（exit={result.code}），原命令启动未确认。", mxc_psec_denied=psec)
            if sys.platform in {"linux", "darwin"} and blocked and posix_parent is not None and result.code == 1:
                try:
                    if policyBlocked(plan, posix_parent):
                        raise ShellOutputDenied("原生沙箱拒绝在写入范围外创建标准输出文件，用户程序尚未启动。")
                except (OSError, ValueError):
                    pass  # 无法复核目标时只保留普通拒绝。
            if os.name == "nt" and blocked and plan.stdoutFile is not None and plan.sandbox is not None and result.code == 1:
                if (not plan.sandbox.allowsWrite(plan.stdoutFile) and not plan.sandbox.isProtected(plan.stdoutFile)
                        and stdoutTargetMissing(Path(plan.stdoutFile))):
                    raise ShellOutputDenied("MXC 在启动命令前拒绝创建沙箱写入范围外的标准输出文件。")
            if rejected or blocked:
                raise ShellLaunchRejected(f"{backend_name} 内无法创建输出文件或原始 Shell 进程，命令未执行。")
        elif not confirmed and not result.aborted:
            result = replace(result, aborted=True)
    return replace(result, timedOut=True) if deadline is not None and deadline.expired and result.aborted else result
