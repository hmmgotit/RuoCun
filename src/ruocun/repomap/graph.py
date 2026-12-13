"""把文件之间的相对引用和符号引用转换成图，再为地图计算文件排序。

排序用于优先展示可能被其他位置依赖的文件。
"""

import posixpath
import threading
from collections.abc import Container
from dataclasses import dataclass

from .extract import FileExtract, _check_cancelled

_EXTENSIONS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".py", ".go", ".rs", ".java")
_SUFFIXES = _EXTENSIONS + tuple("/index" + extension for extension in _EXTENSIONS)


@dataclass
class FileEntry:
    rel: str
    extract: FileExtract


@dataclass
class GraphResult:
    ranks: dict[str, float]
    edges: dict[str, set[str]]


def _resolve(source_file: str, source: str, known: Container[str]) -> str | None:
    base = "/".join(part for part in source.split("/") if part != ".")
    directory = posixpath.dirname(source_file)
    for suffix in _SUFFIXES:
        resolved = posixpath.normpath(posixpath.join(directory, base + suffix))
        if resolved in known:
            return resolved
    return None


def buildGraph(entries: list[FileEntry], *, signal: threading.Event | None = None) -> GraphResult:
    nodes: dict[str, int] = {}
    definitions: dict[str, set[str]] = {}
    for entry in entries:
        _check_cancelled(signal)
        nodes.setdefault(entry.rel, len(nodes))
        for symbol in entry.extract.defs:
            definitions.setdefault(symbol.name, set()).add(entry.rel)
    edges: dict[str, set[str]] = {}
    for entry in entries:
        _check_cancelled(signal)
        targets = {target for source in entry.extract.importSources if (target := _resolve(entry.rel, source, nodes))}
        for name in entry.extract.refs:
            targets.update(definitions.get(name, ()))
        targets.discard(entry.rel)
        if targets:
            edges[entry.rel] = targets
    count = len(nodes)
    if not count:
        return GraphResult({}, edges)
    # 路径只在进入和离开排名循环时转换。保留来源的累加顺序，同一来源对每个目标只贡献一次。
    rank = [1 / count] * count
    sinks = [index for node, index in nodes.items() if node not in edges]
    outgoing = {nodes[origin]: tuple(map(nodes.__getitem__, targets)) for origin, targets in edges.items()}
    for _ in range(30):
        _check_cancelled(signal)
        dangling = .85 * sum(rank[node] for node in sinks) / count
        updated = [(1 - .85) / count + dangling] * count
        for origin, links in outgoing.items():
            share = .85 * rank[origin] / len(links)
            for index in links:
                updated[index] += share
        rank = updated
    return GraphResult(dict(zip(nodes, rank, strict=True)), edges)
