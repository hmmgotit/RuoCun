"""用 Windows Job 持有并回收整个前台命令进程树。

先挂起创建主进程，把它加入 Job 后再恢复，避免子进程在 Job 建立前跑出管理边界。返回前确认进程树已回收。
"""

from __future__ import annotations

import ctypes as C
import importlib
import os
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as W
from functools import cache
from typing import Any, BinaryIO

from .durable_file import _bind


@cache
def _kernel() -> Any:
    k = C.WinDLL("kernel32", use_last_error=True)
    _bind(k, "CreateJobObjectW", [C.c_void_p, W.LPCWSTR], W.HANDLE)
    _bind(k, "AssignProcessToJobObject", [W.HANDLE, W.HANDLE])
    _bind(k, "TerminateJobObject", [W.HANDLE, W.UINT])
    _bind(k, "ResumeThread", [W.HANDLE], W.DWORD)
    _bind(k, "CloseHandle", [W.HANDLE])
    _bind(k, "OpenProcess", [W.DWORD, W.BOOL, W.DWORD], W.HANDLE)
    return k


def _check(value: Any) -> Any:
    if not value:
        raise C.WinError(C.get_last_error())
    return value


class OwnedJob:
    """先持有匿名 Job，再接收挂起的进程。分别确认 Job 清空和成员真正退出。"""

    def __init__(self) -> None:
        self.native = importlib.import_module("_winapi")
        self.jobs = importlib.import_module("win32job")
        self.kernel = _kernel()
        self.handle = _check(self.kernel.CreateJobObjectW(None, None))
        self.stopped = False
        try:
            limits = self._query(self.jobs.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= self.jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            self.jobs.SetInformationJobObject(self.handle, self.jobs.JobObjectExtendedLimitInformation, limits)
        except BaseException as error:
            self.kernel.CloseHandle(self.handle)
            if isinstance(error, self.jobs.error):
                raise C.WinError(error.winerror) from error
            raise

    def _query(self, kind: int) -> Any:
        try:
            return self.jobs.QueryInformationJobObject(self.handle, kind)
        except self.jobs.error as error:
            raise C.WinError(error.winerror) from error

    def _active(self) -> bool:
        return bool(self._query(self.jobs.JobObjectBasicAccountingInformation)["ActiveProcesses"])

    def stop(self, *, lsp: bool = False) -> None:
        if self.stopped:
            return
        handles: list[int] = []
        k = self.kernel
        try:
            for pid in self._query(self.jobs.JobObjectBasicProcessIdList):
                handle = k.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE，仅供等待。
                if handle:
                    handles.append(handle)
                elif C.get_last_error() != 87:  # PID 已不存在。
                    raise C.WinError(C.get_last_error())
            if self._active():
                _check(k.TerminateJobObject(self.handle, 1))
            deadline = time.monotonic() + 10
            while self._active():
                if time.monotonic() >= deadline:
                    raise RuntimeError("LSP owned Job进程树退出未确认。" if lsp else "Shell进程树退出未确认，不能报告已取消。")
                time.sleep(.01)
            for handle in handles:
                timeout = max(1, int((deadline - time.monotonic()) * 1000)) if lsp else 10000
                if self.native.WaitForSingleObject(handle, timeout) != self.native.WAIT_OBJECT_0:
                    raise RuntimeError("LSP子进程句柄退出未确认。" if lsp else "Shell子孙进程退出未确认，不能报告已取消。")
            self.stopped = True
        finally:
            for handle in handles:
                k.CloseHandle(handle)

    def close(self, *, lsp: bool = True) -> None:
        if self.handle is not None:
            try:
                self.stop(lsp=lsp)
            finally:
                self.kernel.CloseHandle(self.handle)
                self.handle = None


def run_managed(
    argv: list[str], cwd: str, env: dict[str, str], signal: threading.Event, cap: int,
    *, commandLine: str | None = None, onChunk: Callable[[int, bytes], None] | None = None,
    captureOutput: bool = True, stdinData: bytes | None = None, perStreamLimit: bool = False,
    stdoutFilter: Callable[[bytes], bytes] | None = None,
    onStarted: Callable[[], None] | None = None,
    stdoutStream: BinaryIO | None = None,
) -> tuple[bytes, bytes, int, bool, bool]:
    """返回 stdout、stderr、退出码和取消、超量状态，执行异常继续向上抛出。"""
    import msvcrt

    from ..process_tree import ShellLaunchRejected, _PipeCapture, _write_process_input

    capture = _PipeCapture(cap, captureOutput, perStreamLimit, onChunk, stdoutFilter)
    pipes: set[int] = set()
    readers: list[threading.Thread] = []

    def pipe() -> tuple[int, int]:
        pair = os.pipe()
        pipes.update(pair)
        return pair

    process: Any = None
    job = OwnedJob()
    k, native = job.kernel, job.native
    try:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags = subprocess.STARTF_USESHOWWINDOW | subprocess.STARTF_USESTDHANDLES
        startup.wShowWindow = subprocess.SW_HIDE
        out, stdout = pipe() if stdoutStream is None else (None, stdoutStream.fileno())
        err, err_write = pipe()
        input_fd = None
        if stdinData is None:
            stdin = os.open(os.devnull, os.O_RDONLY | os.O_BINARY)
            pipes.add(stdin)
        else:
            stdin, input_fd = pipe()
        handles: list[int] = []
        current = native.GetCurrentProcess()
        with ExitStack() as inherited:
            # 仅短暂持有允许子进程继承的副本，调用方重定向的原句柄保持不变。
            for fd in (stdin, stdout, err_write):
                handles.append(native.DuplicateHandle(current, msvcrt.get_osfhandle(fd), current, 0, True,
                                                      native.DUPLICATE_SAME_ACCESS))
                inherited.callback(native.CloseHandle, handles[-1])
            startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
            startup.lpAttributeList = {"handle_list": handles}
            try:
                process, thread, _, _ = native.CreateProcess(
                    argv[0], commandLine if commandLine is not None else subprocess.list2cmdline(argv), None, None, True,
                    0x4 | subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                    env, cwd, startup,
                )
            except OSError as error:
                if onStarted is None:
                    raise
                raise ShellLaunchRejected("Shell 启动文件或工作目录不可用，命令未执行。") from error
            inherited.callback(native.CloseHandle, thread)
            try:
                _check(k.AssignProcessToJobObject(job.handle, process))
                if k.ResumeThread(thread) == 0xFFFFFFFF:
                    raise C.WinError(C.get_last_error())
            except BaseException:
                native.TerminateProcess(process, 1)
                native.WaitForSingleObject(process, 10000)
                raise
        if onStarted is not None:
            onStarted()
        for fd in (stdin, stdout, err_write):
            if fd in pipes:
                pipes.remove(fd)
                os.close(fd)
        for index, source in enumerate((out, err)):
            if source is None:
                continue
            reader = threading.Thread(target=capture.drain, args=(source, index), daemon=True)
            reader.start()
            pipes.remove(source)
            readers.append(reader)
        if input_fd is not None:
            stream = os.fdopen(input_fd, "wb", buffering=0)
            pipes.remove(input_fd)
            try:
                writer = threading.Thread(target=_write_process_input, args=(stream, stdinData, capture.errors), daemon=True)
                writer.start()
            except BaseException:
                stream.close()
                raise
            readers.append(writer)
        aborted = False
        while native.WaitForSingleObject(process, 20) != native.WAIT_OBJECT_0:
            if signal.is_set() or capture.capped.is_set() or capture.errors:
                aborted = signal.is_set()
                break
        # 主进程先退出时，仍须确认子孙进程退出，读线程才会收到完整的 EOF。
        job.stop()
        if native.WaitForSingleObject(process, 10000) != native.WAIT_OBJECT_0:
            raise RuntimeError("Shell主进程退出未确认。")
        return capture.finish(readers, int(native.GetExitCodeProcess(process)), aborted)
    finally:
        try:
            job.close(lsp=False)
        finally:
            for fd in pipes:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if process is not None:
                native.CloseHandle(process)
