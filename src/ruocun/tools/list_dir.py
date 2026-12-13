"""列出已批准访问目录的直接条目，并在真正的子目录名后加斜杠。"""

from __future__ import annotations

import os
import stat

from .paths import FileQuery, fileQuery
from .schema import parameter
from .types import ToolArgs, builtinTool


def _entries(absolute: str, args: ToolArgs, query: FileQuery) -> str:
    with os.scandir(absolute) as scan:
        entries = sorted(scan, key=lambda entry: entry.name.encode("utf-16-be", errors="surrogatepass"))
    if not entries:
        return "(empty directory)" if query.lang == "en" else "(空目录)"
    names: list[str] = []
    for entry in entries:
        directory = entry.is_dir(follow_symlinks=False)
        if directory and os.name == "nt":
            # Windows 目录联接显示为链接，末尾斜杠留给可作为真实子目录的条目。
            directory = not bool(entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        if len(names) < 500:
            names.append(entry.name + "/" if directory else entry.name)
    if len(entries) > 500:
        names.append(f"…(共 {len(entries)} 项,已截断前 500;用 Grep/Glob 精确定位)")
    return "\n".join(names)


_PATH = parameter("string", "相对工作区根目录的目录路径,默认根目录")
listDirTool = builtinTool(
    "ListDir", "read", fileQuery("list", _entries),
    "按名称列出目录的直接子项，末尾的 / 表示子目录。path 省略时查看工作区根。列表最多显示 500 项，按路径搜索时用 Glob。",
    "List up to 500 immediate directory entries in name order. A trailing / marks a directory. "
    "Omit path to inspect the workspace root. Use Glob to find paths by pattern.",
    {"path": _PATH},
    # 对外清单省略 required，与执行校验使用独立的路径参数。
    apiParameters={"type": "object", "properties": {"path": _PATH.copy()}, "additionalProperties": False},
)
