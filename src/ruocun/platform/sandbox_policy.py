"""集中管理 Windows 受管命令的沙箱写入范围。

检查前先规范化路径。受保护的控制目录优先拒绝，即使它同时位于可写范围内。
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ..config.compat import resolve_env
from ..permissions.sanitize import hasSuspiciousUnicode, underRoots

_PRIVATE_NAMES = {".env", ".envrc", ".npmrc", ".netrc", ".pypirc", ".git-credentials", ".ssh", ".aws",
                  ".gnupg", ".azure", ".kube", ".docker", ".ruocun"}

_GENERATED = frozenset({".git", ".scratch", ".venv", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
                        "node_modules", "__pycache__", ".gradle", "target", "dist", "build"})


def _private_name(name: str) -> bool:
    folded = name.casefold()
    return folded in _PRIVATE_NAMES or folded.startswith(".env.")


def sandboxDirectories(workspace: str, cwd: str, additional: tuple[str, ...],
                       protected: tuple[str, ...] = ()) -> tuple[Path, ...]:
    """在宿主校验实际目录，保留顺序以便 WSL 分配稳定的额外目录入口。"""
    roots: list[Path] = []
    for value in (workspace, *additional):
        target = Path(canonical(value))
        if (target == target.parent or not target.is_dir() or any(_private_name(part) for part in target.parts)
                or any(target.is_relative_to(canonical(setting)) for setting in protected)):
            raise ValueError("工作区或额外写目录必须是存在的普通项目目录，不能是控制目录或卷根。")
        if roots and os.path.normcase(os.path.normpath(value)) != str(target):
            raise ValueError("批准的额外目录已不再指向冻结的真实路径。")
        if any(target.is_relative_to(root) or root.is_relative_to(target) for root in roots):
            raise ValueError("工作区与额外目录不能重复或相互包含。")
        roots.append(target)
    directory = Path(canonical(cwd))
    if not any(directory.is_relative_to(root) for root in roots):
        raise ValueError("实际启动目录不在工作区或获批目录中。")
    return tuple(roots)


def privateWorkspaceInputs(root: Path) -> tuple[Path, ...]:
    """在项目与子项目识别常用凭据名称，不读取内容或跟随链接进入其他目录。"""
    # 始终保留项目控制目录，避免首次启动时由项目命令自行写入审批规则。
    sensitive = [root / ".ruocun"]
    directory = root
    # 同级目录只暂存名称。准备进入时才拼接路径，避免复制整段公共前缀。
    pending: list[tuple[Path, list[str]]] = []
    while True:
        children: list[str] = []
        # 子目录枚举失败就拒绝启动，不能把扫描不完整当成没有私密项。
        with os.scandir(directory) as entries:
            for entry in entries:
                if _private_name(entry.name):
                    sensitive.append(directory / entry.name)
                elif entry.name.casefold() not in _GENERATED and entry.is_dir(follow_symlinks=False):
                    if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    children.append(entry.name)
        if children:
            pending.append((directory, children))
        if not pending:
            break
        base, names = pending[-1]
        directory = base / names.pop()
        if not names:
            pending.pop()
    user_control = Path.home() / ".ruocun"
    if user_control.is_dir() and user_control.is_relative_to(root):
        sensitive = [path for path in sensitive if not path.is_relative_to(user_control)]
        sensitive.append(user_control)
    # 按首次出现去重，保留原来的路径拼写与排序。
    return tuple(sorted(dict.fromkeys(sensitive)))


def canonical(path: str | Path) -> str:
    value = os.fspath(path)
    if (not value or not Path(value).is_absolute() or hasSuspiciousUnicode(value)
            or "\t" in value or "\n" in value or "\r" in value):
        raise ValueError("沙箱路径必须是无控制字符的绝对路径。")
    return os.path.normcase(os.path.realpath(os.path.abspath(value)))


def linuxPrivateInputs(root: Path, settings: tuple[str, ...]) -> dict[Path, bool]:
    """遮蔽实际凭据和生效规则。尚未创建的自定义规则需要保留其专属目录。"""
    masks = {path: path.name == ".ruocun" or path.is_dir() for path in privateWorkspaceInputs(root)}
    for value in settings:
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("权限规则文件必须使用绝对路径。")
        if path != path.resolve():
            raise ValueError("权限规则路径包含无法冻结的链接或非规范组件。")
        if not path.is_relative_to(root) or any(path.is_relative_to(mask) for mask in masks):
            continue
        if path.exists():
            masks[path] = path.is_dir()
            continue
        branch = path.parent
        while branch != root and not branch.parent.exists():
            branch = branch.parent
        if branch == root:
            raise ValueError("工作区根下的自定义规则文件尚未创建，无法安全启动命令。")
        masks = {p: directory for p, directory in masks.items() if not p.is_relative_to(branch)}
        masks[branch] = True
    if any(path.is_symlink() or not path.resolve().is_relative_to(root) for path in masks):
        raise ValueError("项目凭据或规则文件包含无法冻结的链接。")
    return masks


@dataclass(frozen=True)
class SandboxPolicy:
    executable: str
    stateRoot: str
    tempRoot: str
    cacheRoot: str
    writableRoots: tuple[str, ...]
    protectedRoots: tuple[str, ...]

    def isProtected(self, path: str) -> bool:
        try:
            return underRoots(canonical(path), self.protectedRoots, canonical)
        except ValueError:
            return True

    def allowsWrite(self, path: str) -> bool:
        try:
            target = canonical(path)
            if underRoots(target, self.protectedRoots, canonical):
                return False
            return underRoots(target, (*self.writableRoots, self.tempRoot, self.cacheRoot), canonical)
        except ValueError:
            return False


def createSandboxPolicy(workspaceRoot: str | Path, environ: Mapping[str, str] | None = None) -> SandboxPolicy | None:
    values = os.environ if environ is None else environ
    if sys.platform != "win32":
        return None
    workspace = Path(canonical(workspaceRoot))
    if workspace.parent == workspace:
        raise ValueError("沙箱工作区不能是整个磁盘根目录。")
    lowered = {key.casefold(): value for key, value in values.items()}
    home = lowered.get("userprofile") or lowered.get("home") or str(Path.home())
    base = Path(canonical(home)) / ".ruocun" / "sandbox"
    executable = canonical(resolve_env("MXC_EXEC", values) or
                           str(base.parent / "dependencies/mxc/1.1.0/bin/x64/wxc-exec.exe"))
    package = Path(executable).parent
    if package.name.casefold() == "bin":
        package = package.parent
    key = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:16]
    work = base / "work" / key
    state = str(base / "control")
    user_root = base.parent
    protected = tuple(dict.fromkeys((state, str(user_root / "sessions"), str(user_root / "runtime"), str(user_root / "permissions"),
                                     str(package), canonical(sys.prefix), canonical(sys.base_prefix))))
    return SandboxPolicy(executable, state, str(work / "temp"), str(work / "temp" / "cache"),
                         (str(workspace),), protected)


def sandboxEnvironment(environ: Mapping[str, str], policy: SandboxPolicy | None) -> dict[str, str]:
    if policy is None:
        return dict(environ)
    from .windows.sandbox import windowsSandboxEnvironment
    return windowsSandboxEnvironment(environ, stateRoot=policy.stateRoot,
                                     tempRoot=policy.tempRoot, cacheRoot=policy.cacheRoot)


def parseSandboxPolicy(value: dict[str, object]) -> SandboxPolicy:
    data = dict(value)
    for key in ("writableRoots", "protectedRoots"):
        roots = data.get(key)
        if not isinstance(roots, (list, tuple)) or not all(isinstance(root, str) for root in roots):
            raise ValueError("沙箱执行计划缺少冻结目录列表。")
        data[key] = tuple(roots)
    names = ("executable", "stateRoot", "tempRoot", "cacheRoot")
    if set(data) != {*names, "writableRoots", "protectedRoots"} or not all(isinstance(data.get(name), str) for name in names):
        raise ValueError("沙箱执行计划字段无效。")
    return SandboxPolicy(str(data["executable"]), str(data["stateRoot"]), str(data["tempRoot"]),
                         str(data["cacheRoot"]), cast(tuple[str, ...], data["writableRoots"]),
                         cast(tuple[str, ...], data["protectedRoots"]))
