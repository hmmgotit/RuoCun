"""将 Glob 请求定位到已批准访问的目录，匹配相对路径并整理搜索结果。"""

from __future__ import annotations

import os
from operator import itemgetter

from .glob import globToRegExp, walkFiles
from .paths import FileQuery, fileQuery
from .schema import parameter
from .types import ToolArgs, builtinTool


def _search(root: str, args: ToolArgs, query: FileQuery) -> str:
    regex = globToRegExp(args["glob"])
    hits: list[tuple[str, float]] = []

    def newest() -> None:
        # 每批只留下可展示的前 100 项；稳定排序使同一时间戳按遍历顺序入选。
        hits.sort(key=itemgetter(1), reverse=True)
        del hits[100:]

    for count, (absolute, relative) in enumerate(walkFiles(root), 1):
        if query.signal.is_set() or count > 50000:
            break
        if regex.search(relative):
            try:
                hits.append((relative, os.stat(absolute).st_mtime_ns / 1_000_000))
                if len(hits) == 1000:
                    newest()
            except OSError:
                continue
    newest()
    return "\n".join(relative for relative, _ in hits) if hits else "(无匹配)"


globFilesTool = builtinTool(
    "Glob", "read", fileQuery("search", _search),
    "按名称或相对路径查找工作区文件。可用 path 缩小范围。最多返回 100 项，最近修改的排在前面。查文件内容用 Grep。",
    "Find workspace files by name or relative path pattern. Set path to narrow the search. "
    "Up to 100 results are returned, most recently modified first. Use Grep for file contents.",
    {
        "glob": parameter("string", "文件名/路径 glob"),
        "path": parameter("string", "搜索子目录或具体某个文件,默认工作区根"),
    }, required=["glob"],
)

# 为调用方保留文件搜索工具的原有名称。
fileSearchTool = globFilesTool
