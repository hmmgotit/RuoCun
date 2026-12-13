"""将 Glob 模式编译成路径匹配表达式，并提供内置文件搜索共用的目录遍历。遍历时跳过被忽略的目录和指向其他位置的目录链接。"""

from __future__ import annotations

import os
import re
import stat
from typing import Iterator

_IGNORE = {"node_modules", ".git", "dist", ".dao", ".ruocun", ".codeds"}
_TOKENS = re.compile(r"\*\*/?|[?*]|[^?*]+")
_WILDCARDS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def globToRegExp(glob: str) -> re.Pattern[str]:
    # 优先识别双星和可选的路径分隔符，连续普通字符只需转义一次。
    parts = [_WILDCARDS.get(token) or re.escape(token) for token in _TOKENS.findall(glob)]
    return re.compile("^" + "".join(parts) + "$")


def walkFiles(root: str) -> Iterator[tuple[str, str]]:
    if os.path.isfile(root):
        yield root, os.path.basename(root)
        return
    yield from _walkDirectory(root, "")


def _walkDirectory(directory: str, prefix: str) -> Iterator[tuple[str, str]]:
    try:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                # Python 3.11 在 Windows 上可能把目录联接当作目录，递归时显式跳过重解析点。
                # 用户显式指定的根目录由调用方检查访问权限。
                if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if entry.name not in _IGNORE:
                    yield from _walkDirectory(entry.path, prefix + entry.name + "/")
            elif entry.is_file(follow_symlinks=False):
                yield entry.path, prefix + entry.name
        except OSError:
            continue
