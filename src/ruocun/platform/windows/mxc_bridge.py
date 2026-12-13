"""在 MXC 内启动原命令，并在转发命令输出前确认进程已创建。"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from ctypes import wintypes
from functools import cache
from typing import IO, Any, BinaryIO


def launch_marker(launch_id: str, *, rejected: bool = False) -> bytes:
    status = b"ERROR" if rejected else b"START"
    return b"\x1eRUOCUN-MXC-" + status + b":" + launch_id.encode("ascii") + b"\n"


def output_block_marker(launch_id: str) -> bytes:
    return b"\x1eRUOCUN-MXC-BLOCK:" + launch_id.encode("ascii") + b"\n"


class NativeOpenError(OSError):
    def __init__(self, status: int) -> None:
        self.status = status & 0xffffffff
        super().__init__(f"Windows 文件打开失败（NTSTATUS {self.status:08x}）。")


class UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT),
                ("Buffer", wintypes.LPWSTR)]


class ObjectAttributes(ctypes.Structure):
    _fields_ = [("Length", wintypes.ULONG), ("RootDirectory", wintypes.HANDLE),
                ("ObjectName", ctypes.POINTER(UnicodeString)), ("Attributes", wintypes.ULONG),
                ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p)]


class IoStatusBlock(ctypes.Structure):
    _fields_ = [("StatusOrPointer", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


@cache
def _nt_create_file() -> Any:
    native = ctypes.WinDLL("ntdll", use_last_error=True).NtCreateFile
    native.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(ObjectAttributes),
                       ctypes.POINTER(IoStatusBlock), ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
                       wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
    native.restype = wintypes.LONG
    return native


def open_plain_handle(
    path: str, *, access: int, sharing: int, disposition: int, options: int,
    root: int | None = None, security: ctypes.c_void_p | None = None,
) -> int:
    """打开本地绝对路径或已持有的目录内新文件，遇到任何重解析点即停止。"""
    if (sys.platform != "win32" or (ctypes.sizeof(ctypes.c_void_p), ctypes.sizeof(UnicodeString),
            ctypes.sizeof(ObjectAttributes), ctypes.sizeof(IoStatusBlock), ObjectAttributes.ObjectName.offset,
            ObjectAttributes.Attributes.offset) != (8, 16, 48, 16, 16, 24)):
        raise OSError("原生文件打开仅支持已核验的 Windows x64 ABI。")
    if root is not None and (not path or path in {".", ".."} or any(ch in path for ch in "\\/:\0")):
        raise ValueError("目录内文件名无效。")
    name = "\\??\\" + path if root is None else path
    length = len(name.encode("utf-16-le"))
    if length > 65530:
        raise ValueError("文件路径超出原生名称长度。")
    buffer = ctypes.create_unicode_buffer(name)
    native_name = UnicodeString(length, length + 2, ctypes.cast(buffer, wintypes.LPWSTR))
    attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), root, ctypes.pointer(native_name),
                                  0x40 | 0x1000, security, None)  # OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE
    result = IoStatusBlock()
    handle = wintypes.HANDLE()
    status = _nt_create_file()(ctypes.byref(handle), access, ctypes.byref(attributes), ctypes.byref(result), None,
                    0x80, sharing, disposition, options, None, 0)
    # FILE_OPEN_IF 可以打开已有目录或新建。其余操作只能返回指定的动作。
    valid = result.Information in (1, 2) if disposition == 3 else result.Information == disposition
    if status or result.StatusOrPointer or not valid or not handle.value:
        if handle.value:
            ctypes.WinDLL("kernel32").CloseHandle(handle)
        raise NativeOpenError(status or int(result.StatusOrPointer or 0))
    return int(handle.value)


def create_stdout_file(path: str, *, root: int | None = None) -> BinaryIO:
    import msvcrt

    # FILE_CREATE 只可创建新文件。读共享允许查看进度，其他进程不能覆盖或删除它。
    handle = open_plain_handle(path, root=root, access=0x100002, sharing=1, disposition=2, options=0x20 | 0x40)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_WRONLY)
    except BaseException:
        ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        return os.fdopen(descriptor, "wb", buffering=0)
    except BaseException:
        os.close(descriptor)
        raise


def _write_all(descriptor: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = os.write(descriptor, remaining)
        if not written:
            raise OSError("管道写入未完成。")
        remaining = remaining[written:]


def _forward_output(pipe: IO[bytes], output: int, process: subprocess.Popen[bytes]) -> None:
    import msvcrt

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD)
    peek.restype = wintypes.BOOL
    descriptor = pipe.fileno()
    handle = msvcrt.get_osfhandle(descriptor)
    available = wintypes.DWORD()
    with pipe:
        try:
            while True:
                # 原命令退出后，转发当时已经写进管道的数据即可。
                # 子孙进程仍持有写端时，外层 MXC 会在桥接进程退出后回收它们。
                exited = process.poll() is not None
                if not peek(handle, None, 0, None, ctypes.byref(available), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                remaining = int(available.value)
                while remaining:
                    data = os.read(descriptor, min(remaining, 65536))
                    if not data:
                        return
                    _write_all(output, data)
                    remaining -= len(data)
                if exited:
                    return
                if not available.value:
                    time.sleep(0.02)
        except BrokenPipeError:
            pass


def main(command_line: str, executable: str, temporary: str, launch_id: str,
         stdout_file: str | None = None, parent_device: str = "", parent_inode: str = "") -> int:
    import msvcrt

    # MXC 可能改写临时目录。实际命令仍用计划审批时冻结的可写目录。
    os.environ.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR"), temporary))
    output = sys.stdout.fileno()
    msvcrt.setmode(output, os.O_BINARY)
    with ExitStack() as resources:
        destination = None
        if stdout_file is not None:
            # 宿主持有这个目录的句柄。两项身份随输出路径共同写入受校验的请求。
            if not parent_device.isdecimal() or not parent_inode.isdecimal():
                _write_all(output, launch_marker(launch_id, rejected=True))
                return 1
            try:
                destination = resources.enter_context(create_stdout_file(stdout_file))
            except NativeOpenError as error:
                # 只有原目标上的 STATUS_ACCESS_DENIED 产生 BLOCK。未知状态不证明策略拦截。
                marker = output_block_marker(launch_id) if error.status == 0xc0000022 else launch_marker(launch_id, rejected=True)
                _write_all(output, marker)
                return 1
        try:
            process = subprocess.Popen(command_line, executable=executable, shell=False, stdin=sys.stdin,
                                       stdout=destination if destination is not None else subprocess.PIPE,
                                       stderr=sys.stderr, creationflags=subprocess.CREATE_NO_WINDOW)
        except FileNotFoundError:
            _write_all(output, launch_marker(launch_id, rejected=True))
            return 1
        # 内部命令从不继承控制帧管道。创建成功后才开放其输出。
        _write_all(output, launch_marker(launch_id))
        if process.stdout is not None:
            _forward_output(process.stdout, output, process)
        return process.wait()


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
