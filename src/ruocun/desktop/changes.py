"""仅在本轮内存中保存工作区文本，不改动检查点、Git 索引或工作区。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic
from typing import Any

from ..agent.worktree import GitCommand, directory_identity
from ..permissions.engine import credentialFile
from ..session.checkpoint import _EXCLUDES, _path_parts, _plain
from .preview import redact

_MAX_FILE = 256 * 1024
_MAX_TOTAL = 48 * 1024 * 1024
_MAX_RESPONSE = 2 * 1024 * 1024
_SKIP_DIRS = frozenset(rule[:-1].casefold() for rule in _EXCLUDES if rule.endswith("/"))
_SKIP_FILES = tuple(rule for rule in _EXCLUDES if rule and not rule.endswith("/"))


def root_identity(root: Path) -> tuple[int, int]:
    if not root.is_absolute() or root.parent == root or root.resolve(strict=True) != root:
        raise ValueError("需要已确认的项目目录。")
    if sys.platform == "win32":
        from ..platform.windows.durable_file import _assert_safe_path

        _assert_safe_path(root)
    return directory_identity(root)


def _open(path: str, flags: int) -> int:
    if sys.platform != "win32":
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    import msvcrt

    from ..platform.windows.durable_file import _file_kernel, _open_plain_file

    # 在打开句柄的同一次操作中拒绝每级重解析点，避免枚举与打开之间路径被调换。
    handle = _open_plain_file(Path(path), create_guard=False)
    try:
        return msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
    except BaseException:
        _file_kernel().CloseHandle(handle)
        raise


def _ignored(root: Path, paths: list[Path]) -> set[Path]:
    """只向 Git 传入相对路径。非仓库项目也按自己的 .gitignore 筛选。"""
    if not paths:
        return set()
    repo = root / ".git"
    existing = os.path.lexists(repo)
    if existing and not _plain(repo.lstat()):
        raise ValueError
    if not existing and not any(p.name.casefold() == ".gitignore" for p in paths):
        return set()
    git = GitCommand(isolated=True)
    if not git.executable:
        raise ValueError
    args = [git.executable, "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"]

    def filtered() -> set[Path]:
        result = subprocess.run(
            [*args, "check-ignore", "--no-index", "--stdin", "-z"],
            cwd=root, env=git.environment, timeout=4, capture_output=True,
            input=b"".join(p.as_posix().encode() + b"\0" for p in paths),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode not in (0, 1) or result.stderr:
            raise ValueError
        return {Path(name.decode()) for name in result.stdout.split(b"\0") if name}

    if existing:
        return filtered()
    # 不向父仓库查找规则。临时目录只有 Git 解析规则所需的空目录和 HEAD。
    if Path(gettempdir()).resolve().is_relative_to(root):
        raise ValueError
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        (directory / "refs").mkdir()
        (directory / "objects").mkdir()
        (directory / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        args.extend([f"--git-dir={temp}", f"--work-tree={root}"])
        return filtered()


@dataclass
class _View:
    text: dict[Path, bytes] = field(default_factory=dict)
    hidden: set[Path] = field(default_factory=set)
    warnings: set[str] = field(default_factory=set)

    def skip(self, path: Path, reason: str) -> None:
        self.hidden.add(path)
        self.warnings.add(reason)

    def contains_gap(self, path: Path) -> bool:
        return path in self.hidden or any(parent in self.hidden for parent in path.parents)


def _scan(root: Path, identity: tuple[int, int], may_read: Callable[[Path], bool]) -> _View:
    if root_identity(root) != identity:
        raise ValueError
    deadline = monotonic() + 10
    view = _View()
    pending = [Path(".")]
    paths: list[Path] = []
    count = 0
    while pending:
        parent = pending.pop()
        folder = root / parent
        try:
            directory_identity(folder)
            if folder.resolve(strict=True) != folder:
                raise ValueError
            with os.scandir(folder) as entries:
                for entry in entries:
                    count += 1
                    if count > 30000 or monotonic() > deadline:
                        raise ValueError
                    if entry.name.casefold().endswith(".bin"):
                        view.warnings.add("按检查点规则忽略 .bin 二进制文件。")
                        continue
                    if entry.name.casefold() in _SKIP_DIRS or any(fnmatch(entry.name, rule) for rule in _SKIP_FILES):
                        continue
                    relative = parent / entry.name
                    _path_parts(relative.as_posix())
                    info = entry.stat(follow_symlinks=False)
                    if not _plain(info):
                        if entry.name.casefold() == ".gitignore":
                            raise ValueError
                        view.skip(relative, "已跳过链接或重解析点。")
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(relative)
                    elif stat.S_ISREG(info.st_mode):
                        if entry.name.casefold() == ".gitignore" and (info.st_size > _MAX_FILE or not may_read(relative)):
                            raise ValueError
                        paths.append(relative)
                    else:
                        view.skip(relative, "已跳过特殊文件。")
        except OSError:
            if parent == Path("."):
                raise
            view.skip(parent, "部分目录无法完整读取。")

    view.hidden.update(_ignored(root, paths))
    total = 0
    for path in sorted(paths):
        if monotonic() > deadline:
            raise ValueError
        if view.contains_gap(path):
            continue
        if credentialFile(path) or not may_read(path):
            view.skip(path, "部分文件没有读取权限，已跳过。")
            continue
        try:
            target = root / path
            before = target.lstat()
            if not _plain(before) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise OSError
            if before.st_size > _MAX_FILE:
                view.skip(path, "超过 256 KiB 的文件未参与逐行对比。")
                continue
            with open(target, "rb", opener=_open) as stream:
                current = os.fstat(stream.fileno())
                if not os.path.samestat(before, current) or current.st_nlink != 1:
                    raise OSError
                data = stream.read(_MAX_FILE + 1)
                if len(data) != before.st_size or os.fstat(stream.fileno()).st_mtime_ns != before.st_mtime_ns:
                    raise OSError
            if b"\0" in data:
                view.skip(path, "二进制文件未参与逐行对比。")
                continue
            if data.count(b"\n") > 5000 or data.count(b"\r") > 5000:
                view.skip(path, "超过 5000 行的文件未参与逐行对比。")
                continue
            data.decode("utf-8")
            total += len(data)
            if total > _MAX_TOTAL:
                raise ValueError
            view.text[path] = data
        except UnicodeDecodeError:
            view.skip(path, "二进制或非 UTF-8 文件未参与逐行对比。")
        except (OSError, RuntimeError):
            view.skip(path, "部分文件不可读或正在改写，已跳过。")
    if root_identity(root) != identity:
        raise ValueError
    return view


@dataclass
class Baseline:
    root: Path
    may_read: Callable[[Path], bool]
    identity: tuple[int, int] | None = None
    before: _View | None = None

    @classmethod
    def capture(cls, cwd: Path, may_read: Callable[[Path], bool]) -> Baseline:
        result = cls(cwd, may_read)
        try:
            result.identity = root_identity(cwd)
            result.before = _scan(cwd, result.identity, may_read)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass  # 审查不可用不影响引擎接收任务。
        return result

    def compare(self) -> dict[str, Any]:
        if self.before is None or self.identity is None:
            return {"files": [], "warnings": [], "unavailable": "发送前未能建立安全基线，无法确认本轮变化。"}
        try:
            after = _scan(self.root, self.identity, self.may_read)
            warnings = self.before.warnings | after.warnings
            files: list[dict[str, str]] = []
            size = 0
            for path in sorted(self.before.text.keys() | after.text.keys()):
                old, new = self.before.text.get(path), after.text.get(path)
                if old == new:
                    continue
                # 目录不可读、忽略范围改变和权限收紧都不能解释为新增或删除。
                if self.before.contains_gap(path) or after.contains_gap(path) or not self.may_read(path):
                    warnings.add("部分路径缺少可读的前后对照，已跳过。")
                    continue
                size += len(old or b"") + len(new or b"")
                if size > _MAX_RESPONSE or len(files) >= 200:
                    warnings.add("变化较多，仅展示前 200 个文件且合计不超过 2 MiB 的部分。")
                    break
                before, current = (old or b"").decode(), (new or b"").decode()
                left, right = redact(before), redact(current)
                if (left, right) != (before, current):
                    warnings.add("可能含凭据的内容已隐去，行差异可能不完整。")
                files.append({"path": redact(path.as_posix()), "before": left, "after": right,
                              "status": "added" if old is None else "deleted" if new is None else "modified"})
            if root_identity(self.root) != self.identity:
                raise ValueError
            return {"files": files, "warnings": sorted(warnings)}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return {"files": [], "warnings": [], "unavailable": "工作区身份、忽略规则或扫描范围无法核实，暂时无法对比。"}
