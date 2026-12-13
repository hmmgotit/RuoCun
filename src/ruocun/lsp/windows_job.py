"""把 LSP 子进程接入 Windows Job 的进程树回收机制。

客户端关闭时通过 Job 一并回收服务器及其子进程，避免后代继续持有通信管道。
"""

from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from functools import cache
from typing import Any

from ..platform.windows.durable_file import _bind
from ..platform.windows.process_tree import OwnedJob, _check


@cache
def _thread_api() -> tuple[Any, Any]:
    kernel = C.WinDLL("kernel32", use_last_error=True)
    _bind(kernel, "PssCaptureSnapshot", [W.HANDLE, W.DWORD, W.DWORD, W.PHANDLE], W.DWORD)
    _bind(kernel, "PssQuerySnapshot", [W.HANDLE, W.DWORD, W.LPVOID, W.DWORD], W.DWORD)
    _bind(kernel, "PssFreeSnapshot", [W.HANDLE, W.HANDLE], W.DWORD)
    nt = C.WinDLL("ntdll")
    _bind(nt, "NtGetNextThread", [W.HANDLE, W.HANDLE, W.DWORD, W.DWORD, W.DWORD, W.PHANDLE], W.LONG)
    return kernel, nt


class WindowsJob(OwnedJob):
    def __init__(self, process: Any) -> None:
        super().__init__()
        k = self.kernel
        try:
            # 从 CPython 3.11 的 SubprocessTransport 取出已有的 Popen，复用已持有的进程对象。
            popen = process._transport.get_extra_info("subprocess")
            _check(k.AssignProcessToJobObject(self.handle, int(popen._handle)))
            self._resume_initial_thread(int(popen._handle))
        except BaseException:
            k.TerminateJobObject(self.handle, 1)
            k.CloseHandle(self.handle)
            self.handle = None
            raise

    def _resume_initial_thread(self, process: int) -> None:
        # 仅查询创建时已持有的进程。不按线程号重新打开，也不遍历全系统。
        k, nt = _thread_api()
        thread, snapshot = W.HANDLE(), W.HANDLE()
        if nt.NtGetNextThread(process, None, 0x100002, 0, 0, C.byref(thread)) or not thread:
            raise RuntimeError("LSP suspended进程的初始线程无法唯一核实。")
        try:
            # 枚举可能漏掉不可访问的线程。用独立的进程快照确认实际线程数。
            if error := k.PssCaptureSnapshot(process, 0x80, 0, C.byref(snapshot)):  # PSS_CAPTURE_THREADS
                raise C.WinError(error)
            try:
                info = (W.DWORD * 2)()  # PSS_THREAD_INFORMATION，线程数和上下文长度。
                if error := k.PssQuerySnapshot(snapshot, 5, info, C.sizeof(info)):
                    raise C.WinError(error)
            finally:
                if error := k.PssFreeSnapshot(self.native.GetCurrentProcess(), snapshot):
                    raise C.WinError(error)
            if info[0] != 1 or self.native.WaitForSingleObject(thread.value, 0) != self.native.WAIT_TIMEOUT:
                raise RuntimeError("LSP suspended进程的初始线程无法唯一核实。")
            if self.kernel.ResumeThread(thread) != 1:
                raise RuntimeError("LSP初始线程恢复状态无法核实。")
        finally:
            self.kernel.CloseHandle(thread)
