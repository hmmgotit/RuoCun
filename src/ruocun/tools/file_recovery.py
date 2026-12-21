"""为内置文件写入保存可核对的目标状态与单处 Edit 的合并材料。"""

from __future__ import annotations

import codecs
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Literal

from ..permissions.engine import credentialFile
from .paths import (
    approvedPath,
    atomicWrite,
    checkReadBaseline,
    classifyPath,
    fileLock,
    refreshReadBaseline,
    runFileIO,
)
from .types import ToolContext, ToolRejected

_MAX_VERIFY_BYTES = 64 * 1024 * 1024
_MAX_EDIT_MERGE_BYTES = 64 * 1024
_MAX_EDIT_MERGE_LINES = 1024
_Identity = tuple[int, int]
FileRecoveryEvidence = dict[str, Any]


@dataclass(frozen=True)
class FileRecoveryObservation:
    status: Literal["target_satisfied", "precondition_matches", "conflict", "unverifiable"]
    reason: str
    current_sha256: str | None = None


@dataclass(frozen=True)
class PreparedFileWrite:
    content: str
    result: str
    source_sha256: str | None = None
    expect_missing: bool = False
    edit_merge: ExactEditMerge | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ExactEditMerge:
    base: str = field(repr=False)
    start: int
    end: int
    replacement: str = field(repr=False)


@dataclass(frozen=True)
class EditRecoveryCandidate:
    path: Path
    directories: tuple[_Identity, ...]
    identity: _Identity
    current: bytes = field(repr=False)
    merged: bytes = field(repr=False)
    current_sha256: str
    merged_sha256: str

    @property
    def needs_write(self) -> bool:
        return self.current_sha256 != self.merged_sha256


@dataclass(frozen=True)
class EditRecoveryAssessment:
    reason: str
    candidate: EditRecoveryCandidate | None = None
    handoff: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _FolderAndFile:
    directories: tuple[_Identity, ...]
    target: os.stat_result | None


@dataclass(frozen=True)
class _JournaledFileWrite:
    plan: PreparedFileWrite
    evidence: FileRecoveryEvidence
    original: _FolderAndFile


def _identity(info: os.stat_result) -> _Identity:
    if not info.st_ino:
        raise ValueError("文件系统未提供稳定的文件身份。")
    return info.st_dev, info.st_ino


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _path_parts(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError("目标路径缺失。")
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or path.as_posix() != value:
        raise ValueError("目标路径格式无效。")
    for part in path.parts:
        if (part == ".." or part.casefold() in {".git", ".ruocun"} or "\\" in part or ":" in part
                or "\0" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()):
            raise ValueError("目标路径无法安全核验。")
    return path.parts


def _root(path: Path) -> Path:
    if not path.is_absolute() or (os.name == "nt" and path.drive.startswith("\\\\")):
        raise ValueError("工作区无法安全核验。")
    if path.resolve(strict=True) != path:
        raise ValueError("工作区路径已改变。")
    return path


def _scan(root: Path, parts: tuple[str, ...]) -> _FolderAndFile:
    current = root
    directories: list[_Identity] = []
    for part in ("", *parts[:-1]):
        if part:
            current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not directories:
                raise
            return _FolderAndFile(tuple(directories), None)
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("目录路径不是可核验的普通目录。")
        directories.append(_identity(info))
    try:
        target = (current / parts[-1]).lstat()
    except FileNotFoundError:
        return _FolderAndFile(tuple(directories), None)
    if _linked(target) or not stat.S_ISREG(target.st_mode) or target.st_nlink != 1:
        raise ValueError("目标不是可核验的普通文件。")
    return _FolderAndFile(tuple(directories), target)


def _version(info: os.stat_result | None) -> tuple[_Identity, int, int, int] | None:
    if info is None:
        return None
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _same_snapshot(first: _FolderAndFile, second: _FolderAndFile) -> bool:
    return first.directories == second.directories and _version(first.target) == _version(second.target)


@contextmanager
def _read_stable(root: Path, parts: tuple[str, ...], snapshot: _FolderAndFile) -> Iterator[BinaryIO]:
    version = _version(snapshot.target)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(root.joinpath(*parts), flags)
    with os.fdopen(fd, "rb") as stream:
        if _version(os.fstat(fd)) != version:
            raise ValueError("打开目标时文件版本已改变。")
        yield stream
        if _version(os.fstat(fd)) != version:
            raise ValueError("读取期间文件版本已改变。")
    if not _same_snapshot(snapshot, _scan(root, parts)):
        raise ValueError("读取后目标路径已改变。")


def _sha256(root: Path, parts: tuple[str, ...], snapshot: _FolderAndFile) -> str | None:
    if snapshot.target is None:
        return None
    if snapshot.target.st_size > _MAX_VERIFY_BYTES:
        raise ValueError("目标超出自动核验大小限制。")
    with _read_stable(root, parts, snapshot) as stream:
        digest = hashlib.sha256()
        remaining = snapshot.target.st_size
        while remaining:
            chunk = stream.read(min(remaining, 65536))
            if not chunk:
                raise ValueError("读取期间文件变短。")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("读取期间文件版本已改变。")
    return digest.hexdigest()


def readRecoveryText(relative_path: str, workspace_root: Path,
                     may_read: Callable[[str], bool], max_bytes: int) -> str:
    """只向恢复核验提供有界文本，读取前后核对路径及文件版本。"""
    root = _root(workspace_root)
    parts = _path_parts(relative_path)
    if classifyPath(str(root), relative_path).external:
        raise ToolRejected("目标无法在工作区内核验。")
    snapshot = _scan(root, parts)
    if snapshot.target is None:
        raise ToolRejected("目标不存在。")
    target = root.joinpath(*parts).resolve(strict=True)
    canonical = target.relative_to(root).as_posix()
    _path_parts(canonical)
    if credentialFile(target) or not all(may_read(path) for path in dict.fromkeys((relative_path, canonical))):
        raise ToolRejected("当前恢复权限不允许读取此文件。")
    with _read_stable(root, parts, snapshot) as stream:
        sample = stream.read(max_bytes + 1)
    truncated = len(sample) > max_bytes
    encoding = "utf-16" if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    prefix = codecs.getincrementaldecoder(encoding)().decode(sample[:max_bytes], final=not truncated)
    if "\0" in prefix:
        raise ToolRejected("恢复核验只允许读取文本。")
    return prefix + ("\n[文件较大，只显示开头]" if truncated else "") or "[文件为空]"


def _prepare(
    ctx: ToolContext, absolute: str, plan: PreparedFileWrite,
) -> _JournaledFileWrite | None:
    if credentialFile(absolute):
        return None
    try:
        root = _root(Path(ctx.workspaceRoot))
        relative = Path(absolute).relative_to(root).as_posix()
        parts = _path_parts(relative)
        original = _scan(root, parts)
    except (OSError, ValueError, RuntimeError):
        # 已授权的其它路径继续由正常工具处理，恢复时仍需独立证据。
        return None
    if plan.expect_missing and original.target is not None:
        raise ToolRejected("准备写入时目标文件已出现，请先读取。")
    after = plan.content.encode("utf-8")
    if len(after) > _MAX_VERIFY_BYTES or original.target is not None and original.target.st_size > _MAX_VERIFY_BYTES:
        return None
    try:
        before_sha256 = _sha256(root, parts, original)
    except (OSError, ValueError, RuntimeError) as error:
        raise ToolRejected("准备写入时无法核验原文件，请重新读取。") from error
    if original.target is not None:
        checkReadBaseline(absolute, relative, ctx)
    if plan.source_sha256 is not None and plan.source_sha256 != before_sha256:
        raise ToolRejected("准备写入时文件内容已改变，请重新读取。")
    evidence: FileRecoveryEvidence = {
        "version": 1,
        "relative_path": relative,
        "workspace_identity": list(original.directories[0]),
        "parent_depth": len(original.directories) - 1,
        "parent_identity": list(original.directories[-1]),
        "before_identity": list(_identity(original.target)) if original.target is not None else None,
        "before_sha256": before_sha256,
        "after_sha256": hashlib.sha256(after).hexdigest(),
    }
    merge = plan.edit_merge
    if (merge is not None and original.target is not None and original.target.st_size <= _MAX_EDIT_MERGE_BYTES
            and len(after) <= _MAX_EDIT_MERGE_BYTES and "\0" not in merge.base and "\0" not in plan.content
            and merge.base.count("\n") < _MAX_EDIT_MERGE_LINES and plan.content.count("\n") < _MAX_EDIT_MERGE_LINES
            and hashlib.sha256(merge.base.encode("utf-8")).hexdigest() == before_sha256):
        evidence["edit_merge"] = {
            "base": merge.base, "start": merge.start, "end": merge.end, "replacement": merge.replacement,
            "directory_identities": [list(identity) for identity in original.directories],
        }
    return _JournaledFileWrite(plan, evidence, original)


async def runPreparedFileWrite(
    args: dict[str, Any], ctx: ToolContext, prepare: Callable[[str, dict[str, Any], ToolContext], PreparedFileWrite],
    *, track_write: bool = False,
) -> str:
    absolute = await approvedPath(ctx, args["path"], write=True)
    result = await runRecoverableFileWrite(absolute, ctx, lambda: prepare(absolute, args, ctx), track_write=track_write)
    if ctx.onFileWritten is not None:
        ctx.onFileWritten(absolute)
    if ctx.onFileAccessed is not None:
        ctx.onFileAccessed(absolute)
    return result


async def runRecoverableFileWrite(
    absolute: str, ctx: ToolContext, prepare: Callable[[], PreparedFileWrite], *, track_write: bool = False,
) -> str:
    persist = ctx.persistFileRecoveryEvidence

    def publish(plan: PreparedFileWrite) -> str:
        if ctx.signal.is_set():
            raise InterruptedError("工具调用已取消")
        if ctx.stagedWrite is not None:
            atomicWrite(absolute, plan.content, create_only=True)
        else:
            atomicWrite(absolute, plan.content)
        refreshReadBaseline(absolute, ctx)
        if track_write:
            ctx.pendingUnverifiedWrites.add(absolute)
        return plan.result

    def prepare_or_publish() -> str | _JournaledFileWrite:
        with fileLock(absolute):
            if ctx.signal.is_set():
                raise InterruptedError("工具调用已取消")
            plan = prepare()
            pending = _prepare(ctx, absolute, plan) if persist is not None else None
            return publish(plan) if pending is None else pending

    result = await runFileIO(prepare_or_publish)
    if isinstance(result, str):
        return result
    assert persist is not None
    await persist(result.evidence)

    def publish_if_unchanged() -> str:
        with fileLock(absolute):
            try:
                root = _root(Path(ctx.workspaceRoot))
                parts = _path_parts(result.evidence["relative_path"])
                current = _scan(root, parts)
                same = (_same_snapshot(result.original, current)
                        and _sha256(root, parts, current) == result.evidence["before_sha256"])
            except (OSError, ValueError, RuntimeError) as error:
                raise ToolRejected("等待写入期间无法重新核验文件，请重新读取。") from error
            if not same:
                raise ToolRejected("等待写入期间目标已改变，请重新读取。")
            return publish(result.plan)

    return await runFileIO(publish_if_unchanged)


def _recorded_identity(value: object) -> _Identity:
    if (not isinstance(value, list) or len(value) != 2 or any(type(part) is not int for part in value)
            or value[0] < 0 or value[1] <= 0):
        raise ValueError("路径身份字段无效。")
    return value[0], value[1]


def _recorded_hash(value: object) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("内容摘要字段无效。")
    return value


def _edit_recovery_snapshot(
    evidence: FileRecoveryEvidence, workspace_root: Path, may_read_file: Callable[[str], bool],
) -> tuple[Path, tuple[str, ...], _FolderAndFile]:
    merge = evidence.get("edit_merge")
    if type(evidence.get("version")) is not int or evidence["version"] != 1 or not isinstance(merge, dict):
        raise ValueError("缺少可核验的单处 Edit 合并材料。")
    raw_identities = merge.get("directory_identities")
    if not isinstance(raw_identities, list):
        raise ValueError("缺少合并使用的目录身份。")
    parts = _path_parts(evidence.get("relative_path"))
    relative = "/".join(parts)
    if not may_read_file(relative):
        raise PermissionError("当前权限不允许读取合并目标。")
    root = _root(workspace_root)
    directories = tuple(map(_recorded_identity, raw_identities))
    if (len(directories) != len(parts) or evidence.get("parent_depth") != len(parts) - 1
            or directories[0] != _recorded_identity(evidence.get("workspace_identity"))
            or directories[-1] != _recorded_identity(evidence.get("parent_identity"))):
        raise ValueError("合并材料的路径身份不一致。")
    snapshot = _scan(root, parts)
    if snapshot.directories != directories or snapshot.target is None:
        raise ValueError("目标或原有目录已经改变。")
    target = root.joinpath(*parts).resolve(strict=True)
    canonical = target.relative_to(root).as_posix()
    _path_parts(canonical)
    if credentialFile(target) or canonical != relative and not may_read_file(canonical):
        raise PermissionError("当前权限不允许读取合并目标。")
    return root, parts, snapshot


def verifyEditRecoveryMergeResult(
    evidence: FileRecoveryEvidence, workspace_root: Path, merged_sha256: str,
    may_read_file: Callable[[str], bool],
) -> bool:
    """在当前读取权限下，只读核对已记录的合并结果。"""
    try:
        root, parts, snapshot = _edit_recovery_snapshot(evidence, workspace_root, may_read_file)
        return _sha256(root, parts, snapshot) == _recorded_hash(merged_sha256)
    except (KeyError, OSError, ValueError, RuntimeError):
        return False


def _lines(text: str) -> list[str]:
    # 只把 LF 视为换行，保留 CRLF 和所有其他原始字符。
    *complete, tail = text.split("\n")
    return [line + "\n" for line in complete] + ([tail] if tail else [])


def _positions(lines: list[str], hunk: list[str]) -> list[int]:
    matches: list[int] = []
    for index in range(len(lines) - len(hunk) + 1):
        if lines[index:index + len(hunk)] == hunk:
            matches.append(index)
            if len(matches) == 2:
                break
    return matches


def _aligned_hunk(before: list[str], observed: list[str], start: int, size: int, position: int) -> bool:
    def aligned(left: list[str], right: list[str], target: int, location: int) -> bool:
        return any(first <= target and target + size <= first + count and second + target - first == location
                   for first, second, count in SequenceMatcher(None, left, right, autojunk=False).get_matching_blocks())

    return (aligned(before, observed, start, position)
            and aligned(before[::-1], observed[::-1], len(before) - start - size, len(observed) - position - size))


def _edit_handoff(
    path: str, before: list[str], observed: list[str], line: int, original: list[str], intended: list[str],
    redact: Callable[[str], str] | None,
) -> str:
    def excerpt(text: str, limit: int) -> str:
        safe = redact(text) if redact is not None else text
        return safe[:limit]

    end = line + len(original)
    current: list[str] = []
    for _, first, last, start, stop in SequenceMatcher(None, before, observed, autojunk=False).get_opcodes():
        if first == last:
            if line <= first < end:
                current.extend(observed[start:stop])
        elif first < end and line < last:
            if last - first == stop - start:
                current.extend(observed[start + max(0, line - first):stop - max(0, last - end)])
            else:
                current.extend(observed[start:stop])
    original_text = excerpt("".join(original), 400)
    intended_text = excerpt("".join(intended), 400)
    observed_text = excerpt("".join(current), 400)
    return (f"路径 {excerpt(path, 500)}，原编辑第 {line + 1} 行起。"
            f"\n原文片段：{original_text or '（空）'}"
            f"\n原计划写入：{intended_text or '（空）'}"
            f"\n当前相关片段：{observed_text or '（空）'}")


def prepareEditRecoveryMerge(
    evidence: FileRecoveryEvidence, workspace_root: Path, may_read_file: Callable[[str], bool],
    redact: Callable[[str], str] | None = None,
) -> EditRecoveryAssessment:
    """查证已记录的单处 Edit 和现状，返回可直接提交的候选或给模型的有限证据。"""
    if not isinstance(evidence.get("edit_merge"), dict):
        return EditRecoveryAssessment("缺少可核验的单处 Edit 合并材料。")
    try:
        root, parts, snapshot = _edit_recovery_snapshot(evidence, workspace_root, may_read_file)
        relative = "/".join(parts)
        path = root.joinpath(*parts)
        target = snapshot.target
        assert target is not None
        if target.st_size > _MAX_EDIT_MERGE_BYTES:
            return EditRecoveryAssessment("当前文件超出自动合并范围。")
        with _read_stable(root, parts, snapshot) as stream:
            current = stream.read(_MAX_EDIT_MERGE_BYTES + 1)
        if len(current) != target.st_size:
            raise ValueError("读取期间目标大小已改变。")
        current_text = current.decode("utf-8")
        merge = evidence["edit_merge"]
        base, replacement, start, end = merge["base"], merge["replacement"], merge["start"], merge["end"]
        if (not isinstance(base, str) or not isinstance(replacement, str) or type(start) is not int
                or type(end) is not int or not 0 <= start < end <= len(base)):
            raise ValueError("编辑材料无效。")
        old = base[start:end]
        if base.find(old) != start or base.find(old, start + 1) >= 0 or replacement == old:
            raise ValueError("编辑材料无法唯一定位。")
        expected = base[:start] + replacement + base[end:]
        base_bytes, expected_bytes = base.encode("utf-8"), expected.encode("utf-8")
        if (len(base_bytes) > _MAX_EDIT_MERGE_BYTES or len(expected_bytes) > _MAX_EDIT_MERGE_BYTES
                or any("\0" in text or text.count("\n") >= _MAX_EDIT_MERGE_LINES
                       for text in (base, expected, current_text))
                or hashlib.sha256(base_bytes).hexdigest() != _recorded_hash(evidence.get("before_sha256"))
                or hashlib.sha256(expected_bytes).hexdigest() != _recorded_hash(evidence.get("after_sha256"))):
            raise ValueError("编辑材料无法和前后摘要核对。")
        current_sha256 = hashlib.sha256(current).hexdigest()
        if current_sha256 == evidence["before_sha256"]:
            return EditRecoveryAssessment("文件仍是原版本，无法证实原编辑的执行结果。")
        first = base.rfind("\n", 0, start) + 1
        following = base.find("\n", end)
        last = len(base) if following == -1 else following + 1
        expected_last = last + len(replacement) - (end - start)
        if first == expected_last and first:
            first = base.rfind("\n", 0, first - 1) + 1
        line = base.count("\n", 0, first)
        before, after, observed = _lines(base), _lines(expected), _lines(current_text)
        original, intended = _lines(base[first:last]), _lines(expected[first:expected_last])
        if not intended or _positions(after, intended) != [line]:
            return EditRecoveryAssessment("预期改动在文件中无法唯一定位。",
                                          handoff=_edit_handoff(relative, before, observed, line, original, intended,
                                                                redact))
        old_matches, new_matches = _positions(observed, original), _positions(observed, intended)
        if len(old_matches) == len(new_matches) == 1:
            # 新增或删除整行时，较短的片段可能完全包含在同一位置的较长片段中。
            old_at, new_at = old_matches[0], new_matches[0]
            if len(original) > len(intended) and old_at <= new_at and new_at + len(intended) <= old_at + len(original):
                new_matches = []
            elif len(intended) > len(original) and new_at <= old_at and old_at + len(original) <= new_at + len(intended):
                old_matches = []
        if len(new_matches) == 1 and not old_matches and _aligned_hunk(after, observed, line, len(intended), new_matches[0]):
            updated = current
            reason = "原处的预期改动已在当前文件中，同时保留了其它改动。"
        elif len(old_matches) == 1 and not new_matches and _aligned_hunk(before, observed, line, len(original), old_matches[0]):
            position = old_matches[0]
            updated = "".join([*observed[:position], *intended, *observed[position + len(original):]]).encode("utf-8")
            if len(updated) > _MAX_EDIT_MERGE_BYTES:
                return EditRecoveryAssessment("合并结果超出自动合并范围。")
            reason = "精确定位原 Edit，合并结果同时保留当前文件的其它改动。"
        else:
            return EditRecoveryAssessment("同一位置有不同修改，或当前内容无法唯一定位。",
                                          handoff=_edit_handoff(relative, before, observed, line, original, intended,
                                                                redact))
        candidate = EditRecoveryCandidate(path, snapshot.directories, _identity(target), current, updated,
                                          current_sha256, hashlib.sha256(updated).hexdigest())
        return EditRecoveryAssessment(reason, candidate)
    except PermissionError:
        return EditRecoveryAssessment("当前权限不允许读取合并目标。")
    except (KeyError, OSError, ValueError, RuntimeError):
        return EditRecoveryAssessment("路径、文件或合并材料无法可靠核验。")


def verifyFileRecoveryEvidence(evidence: FileRecoveryEvidence, workspace_root: Path) -> FileRecoveryObservation:
    """核对当前目标，保留执行历史中的不确定性。"""
    try:
        if type(evidence.get("version")) is not int or evidence["version"] != 1:
            raise ValueError("证据版本无效。")
        root = _root(workspace_root)
        parts = _path_parts(evidence.get("relative_path"))
        workspace_identity = _recorded_identity(evidence.get("workspace_identity"))
        parent_identity = _recorded_identity(evidence.get("parent_identity"))
        depth = evidence.get("parent_depth")
        if type(depth) is not int or not 0 <= depth < len(parts):
            raise ValueError("父目录字段无效。")
        before_sha256 = evidence["before_sha256"]
        before_identity = evidence["before_identity"]
        if before_sha256 is not None or before_identity is not None:
            before_sha256 = _recorded_hash(before_sha256)
            before_identity = _recorded_identity(before_identity)
            if depth != len(parts) - 1:
                raise ValueError("原文件的父目录记录不完整。")
        after_sha256 = _recorded_hash(evidence.get("after_sha256"))
        observed = _scan(root, parts)
        if (observed.directories[0] != workspace_identity or len(observed.directories) <= depth
                or observed.directories[depth] != parent_identity):
            return FileRecoveryObservation("conflict", "工作区或原有父目录身份已改变。")
        current_hash = _sha256(root, parts, observed)
        if current_hash == after_sha256:
            return FileRecoveryObservation("target_satisfied", "当前文件完整内容与预期写入结果一致。", current_hash)
        current_identity = _identity(observed.target) if observed.target is not None else None
        if (current_hash == before_sha256 and current_identity == before_identity
                and len(observed.directories) == depth + 1):
            return FileRecoveryObservation("precondition_matches", "当前目标符合写入前记录，原操作结果仍待确认。", current_hash)
        return FileRecoveryObservation("conflict", "当前路径或文件内容与原状态及预期结果均不一致。", current_hash)
    except (KeyError, OSError, ValueError, RuntimeError):
        return FileRecoveryObservation("unverifiable", "路径、文件或恢复证据无法核验。")
