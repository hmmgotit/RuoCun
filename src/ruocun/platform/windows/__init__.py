"""实现 Windows 下的进程树、沙箱、文件持久化、凭据、剪贴板和具名管道。"""

import ctypes
from pathlib import Path


def systemDirectory() -> Path:
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise OSError("无法定位 Windows 系统目录。")
    return Path(buffer.value)
