"""读取多个作用域的 Markdown 记忆并保留来源身份。写入只发往若存原生存储，兼容来源保持只读。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from threading import Event, Lock
from typing import Literal, TypeVar
from uuid import uuid4

from ..config.compat import Compatibility, CompatibilitySource
from ..platform.file_contract import AtomicFileError
from ..platform.windows.durable_file import (
    AtomicPublishPreReplaceError,
    PrivateDirectory,
    atomic_publish,
    sync_directory,
)
from ..tools.types import ToolRejected
from .frontmatter import parseMemoryFile, serializeMemory
from .types import MEMORY_TYPES, Memory, MemoryType, Scope, revisedMemory
from .validate import Verdict, _validate

_SCOPE_ORDER: tuple[Scope, ...] = ("project", "user", "knowledge")
_COMMAND_ORDER: tuple[Scope, ...] = ("user", "knowledge", "project")
_MUTATION_LOCK = Lock()
_T = TypeVar("_T")


@dataclass(frozen=True)
class MemoryEntry:
    memory: Memory
    scope: Scope
    path: Path
    source: CompatibilitySource | None
    contentDigest: str = ""


def editable(entry: MemoryEntry) -> bool:
    return entry.source is None and not entry.memory.locked


@dataclass(frozen=True)
class UpsertResult:
    action: Literal["added", "updated"]
    name: str


@dataclass(frozen=True)
class DeleteResult:
    removed: tuple[str, ...]
    readOnly: bool
    locked: bool


def routeScope(kind: MemoryType) -> Scope:
    if kind == "procedural":
        return "knowledge"
    if kind in ("user", "feedback"):
        return "user"
    return "project"


def slug(text: str) -> str:
    chars = (char if unicodedata.category(char)[0] in "LN" else " " for char in text.lower())
    name = "-".join("".join(chars).split())
    return name.encode("utf-16-le")[:80].decode("utf-16-le", errors="ignore") or "mem"


def projectIdOf(workspaceRoot: Path) -> str:
    return slug(workspaceRoot.name)


def keepKnowledgeForProject(memory: Memory, projectId: str) -> bool:
    return memory.locked or bool(memory.origin and memory.origin == projectId)


def dedupKey(memory: Memory) -> str:
    return slug(memory.title) if memory.title and memory.title.strip() else memory.name


def findMemory(entries: Iterable[MemoryEntry], name: str, key: str | None = None) -> MemoryEntry | None:
    # 名称和标题并列匹配，优先保留遍历中最早的命中。
    title = name if key is None else key
    return next((entry for entry in entries if entry.memory.name == name or dedupKey(entry.memory) == title), None)


def isMemoryName(name: str) -> bool:
    return bool(name and not name.endswith((" ", ".")) and not PureWindowsPath(name).is_reserved()
                and all(char not in '<>:"/\\|?*' and ord(char) >= 32 for char in name))


def _target(directory: Path, name: str) -> Path:
    if not isMemoryName(name):
        raise ToolRejected("记忆名不能用作安全文件名，未写入。")
    return directory / f"{name}.md"


def _absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _regular(file: Path, *, mutable: bool = False) -> bool:
    info = file.lstat()
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (not mutable or info.st_nlink == 1))


def _readSnapshot(file: Path, *, mutable: bool = False) -> tuple[Memory, bytes] | None:
    if not _regular(file, mutable=mutable):
        return None
    raw = file.read_bytes()
    memory = parseMemoryFile(file.stem, raw.decode("utf-8"))
    return (memory, raw) if memory is not None else None


def _checkCancellation(signal: Event | None) -> None:
    if signal is not None and signal.is_set():
        raise ToolRejected("记忆操作已取消。")


def _mutate(signal: Event | None, operation: Callable[[], _T]) -> _T:
    """写入共用同一把锁，在轮到当前请求后再核对取消。各操作保留发布前的复验。"""
    with _MUTATION_LOCK:
        _checkCancellation(signal)
        return operation()


class MemoryStore:
    def __init__(
        self, cwd: Path, userRoot: Path, compatibility: Compatibility, *,
        today: Callable[[], str] | None = None,
    ) -> None:
        self.cwd = cwd
        self.today = today if today is not None else _today
        self._native: dict[Scope, Path] = {
            "project": cwd / ".ruocun" / "memory",
            "user": userRoot / "memory",
            "knowledge": userRoot / "knowledge",
        }
        self._compatible: dict[Scope, list[tuple[Path, CompatibilitySource]]] = {scope: [] for scope in _SCOPE_ORDER}
        for source in compatibility.sources:
            if source.resource == "knowledge" and source.scope == "user":
                self._compatible["knowledge"].append((Path(source.path), source))
            elif source.resource == "memory" and source.scope in ("project", "user"):
                self._compatible[source.scope].append((Path(source.path), source))

    def _scan(self, scope: Scope, includeSuperseded: bool, directory: Path,
              source: CompatibilitySource | None = None, *, strictNative: bool) -> list[MemoryEntry]:
        try:
            root = directory.resolve(strict=True)
            if source is None and root != directory.absolute():
                raise OSError("原生记忆目录包含重解析路径")
            files = list(root.iterdir())
        except FileNotFoundError:
            return []
        except (OSError, RuntimeError) as exc:
            if strictNative and source is None:
                raise ToolRejected("原生记忆目录不可读，已保留现场。") from exc
            return []
        result = []
        for file in files:
            if file.suffix != ".md":
                continue
            try:
                snapshot = _readSnapshot(file)
            except (OSError, UnicodeError):
                continue
            if snapshot is not None and (includeSuperseded or snapshot[0].status == "active"):
                memory, raw = snapshot
                result.append(MemoryEntry(memory, scope, file, source, hashlib.sha256(raw).hexdigest()))
        return result

    def _load(
        self, scopes: Sequence[Scope], includeSuperseded: bool, *, strictNative: bool = False,
    ) -> list[MemoryEntry]:
        return [entry for scope in scopes
                for path, source in ((self._native[scope], None), *self._compatible[scope])
                for entry in self._scan(scope, includeSuperseded, path, source, strictNative=strictNative)]

    async def load(
        self, scopes: Sequence[Scope] = _SCOPE_ORDER, *, includeSuperseded: bool = False,
    ) -> list[MemoryEntry]:
        return await asyncio.to_thread(self._load, tuple(scopes), includeSuperseded)

    def projectionStates(self, versions: set[tuple[str, str]]) -> dict[tuple[str, str], Verdict]:
        """核对本次将发送的 Markdown 版本，只为可见的引用读取文件来源。"""
        if not versions:
            return {}
        project = projectIdOf(self.cwd)
        today = self.today()
        result: dict[tuple[str, str], Verdict] = {}
        seen: set[str] = set()
        for entry in self._load(_SCOPE_ORDER, False):
            memory = entry.memory
            if entry.scope == "knowledge" and not keepKnowledgeForProject(memory, project):
                continue
            identity = f"{entry.scope}/{memory.name}"
            if identity in seen:
                continue
            seen.add(identity)
            key = identity, entry.contentDigest
            if key not in versions:
                continue
            if entry.scope == "project" or (entry.scope == "knowledge" and memory.origin == project):
                result[key] = _validate(memory, self.cwd, today)
            else:
                result[key] = "stale" if memory.validUntil and memory.validUntil < today else "ok"
        return result

    async def loadNative(self, scope: Scope, *, includeSuperseded: bool = False) -> list[MemoryEntry]:
        return await asyncio.to_thread(self._scan, scope, includeSuperseded, self._native[scope], strictNative=True)

    def _writable(self, scope: Scope) -> Path:
        directory = self._native[scope].absolute()
        try:
            if directory.resolve() != directory:
                raise ToolRejected("原生记忆目录包含重解析路径，未修改。")
            for compatible in self._compatible.values():
                for path, _ in compatible:
                    root = path.resolve()
                    if directory.is_relative_to(root) or root.is_relative_to(directory):
                        raise ToolRejected("原生记忆目录与只读兼容来源重叠，未修改。")
        except (OSError, RuntimeError) as exc:
            raise ToolRejected("无法核对原生记忆目录，未修改。") from exc
        return directory

    @staticmethod
    def _occupantSnapshot(target: Path) -> tuple[Memory, bytes] | None:
        try:
            snapshot = _readSnapshot(target, mutable=True)
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            raise ToolRejected("目标记忆不可读，保留原文件。") from exc
        if (snapshot is None or snapshot[0].status not in ("active", "superseded")
                or snapshot[0].type not in MEMORY_TYPES):
            raise ToolRejected("目标记忆格式无效，保留原文件。")
        return snapshot

    def _currentSnapshot(
        self, target: Path, expected: MemoryEntry | None = None, *, strict: bool = False,
    ) -> tuple[Memory, bytes] | None:
        """显式修改拒绝异常目标，维护操作遇到无效或过期的快照时跳过。"""
        try:
            current = self._occupantSnapshot(target)
        except ToolRejected:
            if strict:
                raise
            return None
        if current is None or expected is None or (
            current[0] == expected.memory and hashlib.sha256(current[1]).hexdigest() == expected.contentDigest
        ):
            return current
        if strict:
            raise ToolRejected("记忆已变化或锁定，保留原文件。")
        return None

    @staticmethod
    def _serialize(memory: Memory) -> bytes:
        metadata = (memory.name, memory.title, memory.type, memory.created, memory.lastUsed,
                    memory.source, memory.sourceHash, memory.status, memory.supersededBy,
                    memory.validUntil, memory.origin)
        if any(value is not None and ("\r" in value or "\n" in value) for value in metadata):
            raise ToolRejected("记忆元数据须为单行，保留原文件。")
        serialized = serializeMemory(memory)
        expected = replace(memory, text=memory.text.replace("\r\n", "\n").strip())
        if parseMemoryFile(memory.name, serialized) != expected:
            raise ToolRejected("记忆元数据无法完整保存，保留原文件。")
        try:
            return serialized.encode("utf-8")
        except UnicodeError as exc:
            raise ToolRejected("记忆写入前检查失败，保留原文件。") from exc

    @staticmethod
    def _publishBytes(target: Path, data: bytes) -> None:
        try:
            target.parent.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolRejected("记忆写入前检查失败，保留原文件。") from exc
        try:
            atomic_publish(target, data)
        except AtomicPublishPreReplaceError as exc:
            if exc.replacement_uncertain:
                raise
            raise ToolRejected("记忆发布未发生，保留原文件。") from exc

    @staticmethod
    def _ownsEntry(directory: Path, entry: MemoryEntry, *, allowLocked: bool = False) -> bool:
        return (entry.source is None and (allowLocked or not entry.memory.locked) and bool(entry.contentDigest)
                and entry.path.parent == directory and entry.path.suffix == ".md"
                and isMemoryName(entry.path.stem))

    def _unlink(self, entry: MemoryEntry, *, strict: bool = True, signal: Event | None = None) -> bool:
        directory = self._writable(entry.scope)
        if not self._ownsEntry(directory, entry):
            if strict:
                raise ToolRejected("记忆目标已变化，未删除。")
            return False
        if not directory.exists():
            return False
        with PrivateDirectory(directory):
            if self._currentSnapshot(entry.path, entry, strict=strict) is None:
                return False
            _checkCancellation(signal)
            try:
                entry.path.unlink()
            except FileNotFoundError:
                return False
            sync_directory(directory)
        return True

    def _publishPreserving(
        self, target: Path, data: bytes, original: tuple[Memory, bytes], signal: Event | None,
    ) -> bool:
        while True:
            # 保留能识别正式文件名的前缀，并给发布器追加的临时后缀
            # 预留足够的 Windows 路径长度。
            backup = target.with_name(f".{target.stem}.{uuid4().hex[:12]}.bak")
            if _absent(backup):
                break
        _checkCancellation(signal)
        self._publishBytes(backup, original[1])
        if not _regular(backup, mutable=True) or backup.read_bytes() != original[1]:
            raise RuntimeError("记忆恢复副本未确认，已停止替换。")
        if self._currentSnapshot(target) != original:
            return False
        _checkCancellation(signal)
        self._publishBytes(target, data)
        # 正式替换已经确认，恢复材料只作为可选辅助。
        try:
            with PrivateDirectory(target.parent):
                if _regular(backup, mutable=True) and backup.read_bytes() == original[1]:
                    backup.unlink()
                    sync_directory(target.parent)
        except (OSError, AtomicFileError):
            pass
        return True

    async def _publishExpected(
        self, scope: Scope, candidate: Memory, expected: MemoryEntry | None,
        preserveOriginal: bool, signal: Event | None, *, confirmedDate: str | None = None,
    ) -> bool:
        def publish() -> bool:
            memory = candidate
            directory = self._writable(scope)
            if expected is None:
                target = _target(directory, memory.name)
                if not _absent(target):
                    return False
            else:
                if (expected.scope != scope or memory.name != expected.memory.name
                        or not self._ownsEntry(directory, expected, allowLocked=confirmedDate is not None)):
                    return False
                target = expected.path
                current = self._currentSnapshot(target, expected)
                if current is None:
                    return False
                # 已确认的锁定事实只允许刷新日期，正文和其他元数据须保留。兼容来源始终只读。
                if confirmedDate is not None:
                    memory = replace(expected.memory, lastUsed=confirmedDate)
                if preserveOriginal:
                    return self._publishPreserving(target, self._serialize(memory), current, signal)
            _checkCancellation(signal)
            self._publishBytes(target, self._serialize(memory))
            return True

        return await asyncio.to_thread(_mutate, signal, publish)

    async def publishExpected(
        self, scope: Scope, memory: Memory, expected: MemoryEntry | None, *,
        preserveOriginal: bool = False, signal: Event | None = None,
    ) -> bool:
        return await self._publishExpected(scope, memory, expected, preserveOriginal, signal)

    async def touchConfirmed(self, entry: MemoryEntry, today: str, *, signal: Event | None = None) -> bool:
        return await self._publishExpected(entry.scope, entry.memory, entry, True, signal, confirmedDate=today)

    async def deleteExpected(self, entry: MemoryEntry, *, signal: Event | None = None) -> bool:
        def remove() -> bool:
            return editable(entry) and self._unlink(entry, strict=False, signal=signal)

        return await asyncio.to_thread(_mutate, signal, remove)

    @staticmethod
    def _readMarker(target: Path) -> int:
        try:
            if not _regular(target, mutable=True):
                raise ToolRejected("整理标记不是可安全使用的原生文件，保留原件。")
            text = target.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        except (OSError, UnicodeError) as exc:
            raise ToolRejected("整理标记无法读取，保留原件。") from exc
        if not re.fullmatch(r"-?[0-9]+", text):
            raise ToolRejected("整理标记格式无效，保留原件。")
        try:
            return int(text)
        except ValueError as exc:
            raise ToolRejected("整理标记格式无效，保留原件。") from exc

    async def readConsolidationMarker(self, scope: Scope) -> int:
        def read() -> int:
            return self._readMarker(self._writable(scope) / ".last-consolidation")

        return await asyncio.to_thread(read)

    async def writeConsolidationMarker(self, scope: Scope, now: int, *, signal: Event | None = None) -> None:
        def write() -> None:
            target = self._writable(scope) / ".last-consolidation"
            self._readMarker(target)
            _checkCancellation(signal)
            self._publishBytes(target, str(now).encode("ascii"))

        await asyncio.to_thread(_mutate, signal, write)

    async def upsert(self, scope: Scope, candidate: Memory, *, signal: Event | None = None) -> UpsertResult:
        def save() -> UpsertResult:
            directory = self._writable(scope)
            entries = self._load(_SCOPE_ORDER, True, strictNative=True)
            active = (entry for entry in entries if entry.memory.status == "active" and not entry.memory.locked)
            match = findMemory(active, candidate.name, dedupKey(candidate))
            if match is not None and match.source is not None:
                raise ToolRejected("匹配记忆来自只读兼容来源，请明确导入原生数据后再修改。")
            memory = candidate if match is None else revisedMemory(
                match.memory, candidate.title, candidate.text, candidate.lastUsed, candidate.importance,
            )
            target = _target(directory, memory.name)
            occupant = self._occupantSnapshot(target)
            if occupant is not None and occupant[0].locked:
                index = 2
                while occupant is not None:
                    target = directory / f"{memory.name}-{index}.md"
                    index += 1
                    occupant = self._occupantSnapshot(target)
                memory = replace(memory, name=target.stem)
            elif occupant is not None and (match is None or occupant[0] != match.memory):
                raise ToolRejected("写入目标已有另一条记忆，保留原文件。")
            del occupant
            _checkCancellation(signal)
            self._publishBytes(target, self._serialize(memory))
            if match is not None:
                saved_key = dedupKey(memory)
                for entry in entries:
                    if (editable(entry) and entry.path.parent == directory and entry.path != target
                            and dedupKey(entry.memory) == saved_key):
                        try:
                            self._unlink(entry)
                        except ToolRejected as exc:
                            # 新数据已经对外发布，不能返回普通的未执行结果。
                            raise RuntimeError("已写入记忆，重复项清理未确认。") from exc
            return UpsertResult("added" if match is None else "updated", memory.name)

        return await asyncio.to_thread(_mutate, signal, save)

    async def delete(self, key: str, *, exactName: bool = False, signal: Event | None = None) -> DeleteResult:
        def remove() -> DeleteResult:
            scopes = _COMMAND_ORDER if exactName else _SCOPE_ORDER
            entries = self._load(scopes, True, strictNative=True)
            normalized = slug(key)
            matches = [entry for entry in entries if
                       (entry.path.stem == key if exactName else
                        entry.path.stem in (key, normalized) or bool(entry.memory.title
                                                                     and slug(entry.memory.title) == normalized))]
            writable = [entry for entry in matches if editable(entry)]
            removed: list[str] = []
            _checkCancellation(signal)
            for entry in writable:
                try:
                    deleted = self._unlink(entry)
                except ToolRejected as exc:
                    if not removed:
                        raise
                    raise RuntimeError("部分记忆已删除，后续删除未确认。") from exc
                if deleted:
                    removed.append(entry.path.stem)
                    if exactName:
                        break
            return DeleteResult(tuple(removed), any(entry.source is not None for entry in matches),
                                any(entry.memory.locked for entry in matches))

        return await asyncio.to_thread(_mutate, signal, remove)
