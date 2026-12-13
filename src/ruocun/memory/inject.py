"""从存储读取当前作用域的记忆，为启动时的系统输入构建可注入文本和来源快照。文本和校验标识来自同一次读取。"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from .audit import daysBetween
from .memory_audit import RecallCounts
from .project_projection import mark_memory
from .store import MemoryEntry, MemoryStore, keepKnowledgeForProject, projectIdOf
from .types import Memory, Scope
from .validate import Verdict, validateMemory

if TYPE_CHECKING:
    from .project_store import ProjectMemory

_SMALL_N = 50
_CHANGED = "(可能已过期:来源已变,请以实时文件为准)"


@dataclass(frozen=True, slots=True)
class ValidatedMemory:
    mem: Memory
    verdict: Verdict
    scope: Scope | None = None
    content_hash: str = ""


@dataclass(frozen=True, slots=True)
class StartupMemoryEntry:
    scope: Scope
    name: str
    content_hash: str

    @property
    def identity(self) -> tuple[Scope, str]:
        return self.scope, self.name


@dataclass(frozen=True, slots=True)
class StartupMemorySnapshot:
    text: str = ""
    full_entries: tuple[StartupMemoryEntry, ...] = ()
    index_entries: tuple[StartupMemoryEntry, ...] = ()
    project_versions: tuple[tuple[str, str], ...] = ()

    @property
    def full_ids(self) -> frozenset[tuple[Scope, str]]:
        return frozenset(entry.identity for entry in self.full_entries)

    @property
    def index_ids(self) -> frozenset[tuple[Scope, str]]:
        return frozenset(entry.identity for entry in self.index_entries)


def _retentionScore(memory: Memory, today: str) -> float:
    return memory.importance * math.pow(0.995, daysBetween(memory.lastUsed, today))


def _selectPriority(
    live: Sequence[ValidatedMemory], today: str, cap: int, *, protectLocked: bool,
) -> list[ValidatedMemory]:
    high: list[ValidatedMemory] = []
    rest: list[ValidatedMemory] = []
    for item in live:
        memory = item.mem
        priority = memory.type in ("user", "feedback") or (protectLocked and memory.locked)
        (high if priority else rest).append(item)
    rest.sort(key=lambda item: _retentionScore(item.mem, today), reverse=True)
    return high + rest[:max(0, cap - len(high))]


def _memory_line(item: ValidatedMemory) -> str:
    return f"- {item.mem.text}{_CHANGED if item.verdict == 'changed' else ''}"


def buildMemorySection(items: Sequence[ValidatedMemory]) -> str:
    return "\n".join(_memory_line(item) for item in items if item.verdict != "stale")


def selectForInjection(
    items: Sequence[ValidatedMemory], today: str, cap: int = 150,
) -> list[ValidatedMemory]:
    """旧版单层选择入口，保留原有顺序。"""
    live = [item for item in items if item.verdict != "stale"]
    return live if len(live) <= cap else _selectPriority(live, today, cap, protectLocked=False)


def selectFullText(
    items: Sequence[ValidatedMemory], today: str, fullCap: int = 40,
) -> list[ValidatedMemory]:
    live = [item for item in items if item.verdict != "stale"]
    return _selectPriority(live, today, fullCap, protectLocked=True)


def _selectIndexEntries(
    items: Sequence[ValidatedMemory], today: str, fullText: Sequence[ValidatedMemory], indexCap: int = 200,
) -> list[ValidatedMemory]:
    in_full = {item.mem.name for item in fullText}
    tail = [item for item in items if item.verdict != "stale" and item.mem.name not in in_full]
    tail.sort(key=lambda item: _retentionScore(item.mem, today), reverse=True)
    return tail[:indexCap]


def buildIndexSection(names: Sequence[str]) -> str:
    if not names:
        return ""
    header = f"\n\n[记忆索引 · 其余 {len(names)} 条(标题即概要;需要整句细节用 MemoryRead 读)]\n"
    return header + "\n".join(f"- {name}" for name in names)


@dataclass(slots=True)
class _Sections:
    """按整段选取记忆，标题、段间分隔和来源标记均计入预算。"""

    header: str
    remaining: int
    separator: str = "\n\n"
    blocks: list[str] = field(default_factory=list)
    ids: list[str] = field(default_factory=list)
    versions: list[tuple[str, str]] = field(default_factory=list)

    def add(self, identity: str, body: str, version: str | None = None) -> bool:
        block = body if version is None else mark_memory(identity, version, body)
        cost = len(block) + len(self.separator if self.blocks else self.header)
        if cost > self.remaining:
            return False
        self.remaining -= cost
        self.blocks.append(block)
        self.ids.append(identity)
        if version is not None:
            self.versions.append((identity, version))
        return True

    def text(self) -> str:
        return self.header + self.separator.join(self.blocks) if self.blocks else ""


_Entry = TypeVar("_Entry")


async def _validated(
    store: MemoryStore, today: str, convert: Callable[[MemoryEntry, Verdict], _Entry], *,
    deduplicate: bool, checks_only: bool = False,
) -> tuple[list[_Entry], int, int, int]:
    """启动保留兼容来源的同名条目。任务召回先按作用域去重，保持原生优先。"""
    project_id = projectIdOf(store.cwd)
    seen: set[tuple[str, str]] = set()
    entries: list[_Entry] = []
    stale = changed = foreign = 0
    for entry in await store.load(("project", "user", "knowledge")):
        memory = entry.memory
        if deduplicate:
            key = entry.scope, memory.name
            if key in seen:
                continue
            seen.add(key)
        if entry.scope == "knowledge" and not keepKnowledgeForProject(memory, project_id):
            foreign += 1
            continue
        verdict = await validateMemory(memory, store.cwd, today)
        if verdict == "stale":
            stale += 1
            continue
        changed += verdict == "changed"
        if not checks_only or memory.type in ("semantic", "procedural"):
            entries.append(convert(entry, verdict))
    return entries, stale, changed, foreign


async def buildStartupMemorySnapshot(
    store: MemoryStore, *, onRecall: Callable[[RecallCounts], None] | None = None, tracked: bool = False,
    project: ProjectMemory | None = None,
) -> StartupMemorySnapshot:
    """从同一次读取和筛选生成启动文本与对应的记录身份。

    摘要是 MemoryStore 当时读取的 Markdown 原文哈希，避免再次读取时把较新版本写进审计。索引文件仍按名称排除。
    """
    today = store.today()
    validated, stale, changed, foreign = await _validated(store, today,
        lambda e, verdict: ValidatedMemory(e.memory, verdict, e.scope, e.contentDigest), deduplicate=False)
    small = len(validated) < _SMALL_N
    full = _selectPriority(validated, today, _SMALL_N if small else 40, protectLocked=True)
    index = [] if small else _selectIndexEntries(validated, today, full)
    del validated
    project_active = project is not None and await asyncio.to_thread(lambda: project.enabled)
    if tracked or project_active:
        def marked(item: ValidatedMemory, value: str) -> str:
            return mark_memory(f"{item.scope}/{item.mem.name}", item.content_hash, value)
        text = "\n".join(marked(item, _memory_line(item)) for item in full)
        text += buildIndexSection([marked(item, item.mem.title or item.mem.name) for item in index])
    else:
        text = buildMemorySection(full) + buildIndexSection([item.mem.title or item.mem.name for item in index])

    def identities(items: Sequence[ValidatedMemory]) -> tuple[StartupMemoryEntry, ...]:
        return tuple(StartupMemoryEntry(item.scope, item.mem.name, item.content_hash)
                     for item in items if item.scope is not None)

    versions: Sequence[tuple[str, str]] = ()
    if project is not None and project_active:
        header = ("\n\n" if text else "") + "[本工作区的长期约定 · 适用范围以当前要求为准]\n"
        rules = _Sections(header, 2400, "\n")
        covered = {item.mem.text for item in full}
        for rule in await asyncio.to_thread(project.visible):
            if rule.kind != "rule" or Path(rule.workspace) != project.cwd or rule.text in covered:
                continue
            if rule.source and rule.source != "user_stated" and await asyncio.to_thread(rule.source_status) != "来源一致":
                continue
            body = (f"[工程规则 {rule.id} v{rule.version}] 来源：{rule.source or rule.source_id}\n"
                    + (f"适用条件：{rule.condition}\n" if rule.condition else "") + rule.text)
            if rules.add(rule.id, body, str(rule.version)):
                covered.add(rule.text)
        text += rules.text()
        versions = rules.versions
    if onRecall is not None:
        types: dict[str, int] = dict(Counter(item.mem.type for item in full))
        if versions:
            types["project_rule"] = len(versions)
        try:
            onRecall({"injected": len(full) + len(versions), "stale": stale, "changed": changed,
                      "types": types, "foreign": foreign})
        except Exception:
            pass
    return StartupMemorySnapshot(text, identities(full), identities(index), tuple(versions))
