"""在同一预算内查找当前工作区可见的工程摘录和既有 Markdown 规则。"""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import project_navigation as navigation
from . import retrieval
from .history_evidence import task_history_query
from .inject import StartupMemorySnapshot
from .project_clues import CLUE_KINDS
from .project_projection import LOCAL_SOURCE, UNAVAILABLE_REMOTE
from .project_store import ProjectMemory, ProjectRecord
from .project_vectors import (
    VectorSource,
    _profile,
    configureVectors,
    semanticScores,
    vectorStatus,
)
from .retrieval import TaskRecallResult
from .store import MemoryEntry, MemoryStore
from .validate import Verdict

_RAW = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\\:-]*|[\u3400-\u9fff]+")
_PROCESS = re.compile(r"(?:现在|接下来)?(?:我会|我将|先来|让我)(?:检查|查看|运行测试|看看代码)[。！.]?$|(?:now )?(?:let me|i will|i'll) (?:check|inspect|run the tests)[.!]?$", re.I)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Hit(VectorSource):
    """保留查找时的版本和来源，只有进入向量或显示阶段才构造对应正文。"""

    title: str
    source: ProjectRecord | tuple[MemoryEntry, Verdict]

    def embedding_text(self) -> str:
        return (self.title + "\n" + self.text)[:8192]


def _raw(text: str) -> frozenset[str]:
    return frozenset(s.casefold() for s in _RAW.findall(text))


def _rank(query: str, items: list[_Hit], dense: dict[str, float]) -> list[int]:
    scores: defaultdict[int, float] = defaultdict(float)

    def fuse(leg: list[tuple[float, str, int]]) -> None:
        leg.sort()
        for rank, (_, _, pos) in enumerate(leg, 1):
            scores[pos] += 1 / (60 + rank)

    for tokenize in (_raw, retrieval._terms):
        terms = retrieval._query_terms(tokenize(query))
        if terms:
            documents = ((item.title, item.text) for item in items)
            matches = retrieval._lexical_scores(terms, documents, tokenize, 2)
            fuse([(-score, items[pos].identity, pos) for score, pos in matches])
    fuse([(-dense[item.identity], item.identity, i) for i, item in enumerate(items) if item.identity in dense])
    return sorted(scores, key=lambda i: (-scores[i] * (0.25 if _PROCESS.fullmatch(items[i].text.strip()) else 1),
                                         items[i].identity))


def _excerpt(text: str, query: str) -> str:
    """只合并同一原文中相接的片段，保留原有顺序和字符。"""
    width, stride, limit = 520, 440, 1100
    if len(text) <= limit:
        return text
    terms = retrieval._terms(query)
    weights = [len(terms & retrieval._terms(text[i:i + width])) for i in range(0, len(text), stride)]
    best = weights.index(max(weights))
    start, end = best * stride, min(len(text), best * stride + width)
    neighbors = sorted((i for i in (best - 1, best + 1) if 0 <= i < len(weights) and weights[i]),
                       key=lambda i: -weights[i])
    for i in neighbors:
        left, right = min(start, i * stride), max(end, min(len(text), i * stride + width))
        if right - left <= limit:
            start, end = left, right
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


async def _candidates(
    store: MemoryStore, project: ProjectMemory, startup: StartupMemorySnapshot | None,
    excludeFullText: Collection[tuple[str, str]] = (),
) -> tuple[list[_Hit], int, int, int]:
    entries, stale, changed, foreign = await retrieval._visible_markdown(store, startup is not None)
    items = []
    for source in entries:
        entry, _ = source
        mem = entry.memory
        if (entry.scope, mem.name) not in excludeFullText:
            title = f"{mem.name} {mem.title or ''} {mem.source or ''}"
            items.append(_Hit(f"{entry.scope}/{mem.name}", entry.contentDigest, mem.text, title=title, source=source))
    for row in await asyncio.to_thread(project.visible):
        title = f"{row.kind} {row.source} {row.condition}"
        items.append(_Hit(row.id, str(row.version), row.text, title=title, source=row,
                          source_status=row.source_status if row.remote_source else None))
    return items, stale, changed, foreign


def _live_versions(store: MemoryStore, project: ProjectMemory) -> set[tuple[str, str]]:
    related, _, _, _ = asyncio.run(retrieval._visible_markdown(store, False))
    valid = {(f"{e.scope}/{e.memory.name}", e.contentDigest) for e, _ in related}
    valid.update((r.id, str(r.version)) for r in project.visible())
    return valid


async def rebuildProjectIndex(store: MemoryStore, project: ProjectMemory) -> str:
    profile = await asyncio.to_thread(_profile, project)
    if profile.mode == "off":
        return "向量未开启，原文与代码词法检索可用。"
    await asyncio.to_thread(configureVectors, project, profile.mode, model=profile.model,
                            endpoint=profile.endpoint, key_env=profile.key_env)
    items, _, _, _ = await _candidates(store, project, None)
    await semanticScores(project, items, None, lambda: _live_versions(store, project), timeout=8)
    return await asyncio.to_thread(vectorStatus, project)


async def renderProjectRecord(project: ProjectMemory, row: ProjectRecord, query: str | None = None) -> str:
    return await asyncio.to_thread(formatProjectRecord, project, row, query)


def _navigation_body(row: ProjectRecord, query: str | None = None) -> str:
    label = {"path_clue": "已读取文件", "test_clue": "已读取测试入口", "command_clue": "曾运行的测试命令"}[row.kind]
    value = row.text if row.kind == "command_clue" else row.source
    symbols = navigation.matching_symbols(row, query) if query and row.kind != "command_clue" else []
    location = f"当时读到的相关符号：{', '.join(symbols)}。\n" if symbols else ""
    if row.kind == "command_clue" and re.fullmatch(r"\[exit -?\d+\]", row.condition):
        location = f"上次执行结果：{row.condition}。\n"
    return (f"[项目线索 {row.id} v{row.version}] {label}：{value}\n{location}"
            f"工具回执：{row.source_id}；当时版本：{row.source_hash or '未绑定'}。请按当前任务核对。")


def formatProjectRecord(project: ProjectMemory, row: ProjectRecord, query: str | None = None,
                        *, view: Literal["list", "show"] | None = None) -> str:
    if row.kind in CLUE_KINDS:
        if not row.clue_available(project.cwd):
            return f"{row.id} v{row.version} （项目线索的来源当前无法核实。）"
        return _navigation_body(row, query)
    local_notice = row.remote_source is None and project.remote_checks is not None and row.source_hash
    if view and row.remote_source is None and not local_notice:
        label = f"{row.id} v{row.version} [{row.kind}]"
        if view == "list":
            return f"{label} {row.text}"
        return (f"{label}\n来源：{row.workspace} · {row.source_description() or row.source_id} · "
                f"{row.source_status()}\n适用条件：{row.condition or '按当前任务核对'}\n{row.text}")
    state = row.source_status()
    if row.remote_source is not None and state == "来源无法核实":
        return f"{row.id} v{row.version} {UNAVAILABLE_REMOTE}"
    notice = "\n来源状态：" + state
    if local_notice:
        notice += LOCAL_SOURCE
    if state == "来源已变":
        notice += retrieval._CHANGED
    if Path(row.workspace) != project.cwd:
        notice += "\n来自关联工作区，当前工作区的实现与适用条件仍需核对。"
    body = row.text if query is None else _excerpt(row.text, query)
    return (f"[工程摘录 {row.id} v{row.version} · {row.kind}] 证据：{row.source_id}\n"
            + (f"文件或来源：{row.source_description()}\n" if row.source else "")
            + (f"适用条件：{row.condition}\n" if row.condition else "")
            + body + notice)


async def buildProjectRecall(
    store: MemoryStore, project: ProjectMemory, query: str, *, startup: StartupMemorySnapshot | None = None,
    maxItems: int = 2, maxChars: int = 2400, excludeFullText: Collection[tuple[str, str]] = (),
    allow_remote: bool = True, include_clues: bool = True,
) -> TaskRecallResult:
    """自动补充固定使用默认预算；主动查阅可显式传入自己的上限。"""
    selected = retrieval._Recall(maxItems, maxChars, startup)
    query = query.strip()[:retrieval._QUERY_LIMIT]
    if not query or not maxItems or maxChars <= len(selected.header):
        return TaskRecallResult()
    items, stale, changed, foreign = await _candidates(store, project, startup, excludeFullText)
    items = [i for i in items if not isinstance(i.source, ProjectRecord) or i.source.kind not in CLUE_KINDS
             or (include_clues and await asyncio.to_thread(i.source.clue_available, project.cwd))]
    dense = await semanticScores(project, items, query, lambda: _live_versions(store, project),
                                 allow_remote=allow_remote)
    ranked = _rank(query, items, dense)
    startup_rules = dict(startup.project_versions) if startup else {}
    seen: set[tuple[str, str]] = set()
    for index in selected.ranked(ranked):
        hit = items[index]
        row = hit.source
        key_body = (hit.text.strip(), row.condition if isinstance(row, ProjectRecord) else "")
        if key_body in seen:
            continue
        if isinstance(row, tuple):
            body = selected.record(*row, project=True)
        else:
            if await asyncio.to_thread(project.get, row.id) != row:
                continue
            body = await renderProjectRecord(project, row, query)
            if startup_rules.get(row.id) == str(row.version):
                state = await asyncio.to_thread(row.source_status)
                body = f"[工程规则 {row.id} v{row.version}] 同版本正文已在启动记忆提供。当前来源状态：{state}。"
        if not selected.add(hit.identity, body, hit.version):
            continue
        seen.add(key_body)
        if isinstance(row, ProjectRecord):
            await asyncio.to_thread(project.touch, row.id, row.version)
    return selected.result(len(items), len(ranked), stale, changed, foreign)


async def buildProjectClueRecall(
    project: ProjectMemory, query: str, *, maxItems: int = 2, maxChars: int = 2400,
    exclude_keys: Collection[str] = (), clue_readable: Callable[[str], bool] | None = None,
) -> TaskRecallResult:
    """Search local navigation terms without calling a model, encoder, or shell."""
    selected = retrieval._Recall(maxItems, maxChars, header="[同仓项目线索 · 按当前工作区复核]\n")
    query = task_history_query(query)
    if not query or not maxItems or maxChars <= len(selected.header) or not navigation.matches_repository(query, project.cwd):
        return TaskRecallResult()
    query = query[:retrieval._QUERY_LIMIT]
    rows = await asyncio.to_thread(project.visible)
    items = [row for row in reversed(rows) if row.kind in CLUE_KINDS and Path(row.workspace) == project.cwd
             and row.id not in exclude_keys and row.navigation_key() not in exclude_keys]
    launchers = {row.id: launcher for row in items if (launcher := navigation.test_entry(row))}
    requested, direct = navigation.test_entry_request(query)
    entries = [(row, "") for row in items if requested and row.id in launchers and navigation.root_test_entry(row)]
    ordinary = [row for row in items if row.id not in launchers
                and (row.kind != "command_clue" or not requested or direct)]
    locations = navigation.rank_navigation(ordinary, query, project.cwd.name)
    ranked = entries + locations if direct else locations + entries
    keys: set[str] = set()
    entry_sent = locations_done = False
    for row, directory in selected.ranked(ranked):
        launcher = launchers.get(row.id, ())
        if launcher and entry_sent:
            continue
        if directory and selected.ids:
            locations_done = True
        if not launcher and locations_done:
            continue
        if row.navigation_key() in keys:
            continue
        current = await asyncio.to_thread(project.get, row.id)
        if current != row or not await asyncio.to_thread(row.clue_available, project.cwd, clue_readable):
            continue
        if launcher:
            body = (f"[项目线索 {row.id} v{row.version}] 曾在项目根目录使用测试入口：{' '.join(launcher)}。\n"
                    f"按本题选择测试。工具回执：{row.source_id}。")
        elif directory:
            body = (f"[项目线索 {row.id} v{row.version}] 源码查找范围：{directory}/\n"
                    f"依据：之前在该目录下读取过文件，当前路径可核验。工具回执：{row.source_id}。")
        else:
            body = _navigation_body(row, query)
        if not selected.add(row.id, body, str(row.version)):
            continue
        keys.add(row.navigation_key())
        entry_sent |= bool(launcher)
        locations_done |= bool(directory)
    matched = len({row.id for row, _ in ranked})
    return selected.result(len(items), matched)
