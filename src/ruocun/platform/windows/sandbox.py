"""通过固定版本的微软执行器创建 Windows MXC 沙箱执行计划。

提前准备私有临时目录，并把控制目录和解释器等可信资源排除在可写范围外。执行时沿用审批依据中的命令、工作目录和环境。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

from ..file_contract import AtomicFileError
from ..sandbox_policy import privateWorkspaceInputs
from ..shell_plan import ShellExecutionPlan
from .durable_file import (
    PrivateDirectory,
    _assert_safe_path,
    _kernel,
    _open_directory_pin,
    atomic_publish,
    ensure_private_dir,
    local_path,
    verify_private_file,
)

MXC_VERSION = "1.1.0"
MXC_SHA256 = "cb8f9253a2288bbb5e980d63216068ea3b640ebaf845ba3fccc0d3fe822f7a0d"
_MAX_COMMAND_UNITS = 32766
_POLICY_NAME = re.compile(r"ruocun-([0-9a-f]{32})-([0-9a-f]{32})\.json")
_LAUNCH_ENV = frozenset({
    "systemroot", "windir", "comspec", "path", "pathext", "home", "userprofile", "appdata", "localappdata",
    "java_home", "lang", "lc_all", "number_of_processors", "processor_architecture", "ruocun_mxc_exec", "ruocun_bwrap_exec",
})


class WindowsSandboxError(RuntimeError):
    """Windows 沙箱无法在指定边界内准备，原命令尚未启动。"""


class MXCExecutableError(WindowsSandboxError):
    """执行器缺失或与固定版本不符。"""


def _absolute(value: str) -> Path:
    if value.startswith("\\\\?\\"):
        value = value[4:]
    path = Path(value)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(ord(char) < 32 for char in value)):
        raise WindowsSandboxError("Windows沙箱要求固定本地卷上的绝对路径。")
    return path.resolve()


def windowsLaunchValues(
    environ: Mapping[str, str], stateRoot: str, tempRoot: str, cacheRoot: str,
) -> tuple[dict[str, str], tuple[Path, Path, Path]]:
    """仅计算启动计划中的环境值。应用前仍须独立核验环境与目录。"""
    state, temporary, cache = map(_absolute, (stateRoot, tempRoot, cacheRoot))
    values = {key: value for key, value in environ.items() if key.casefold() in _LAUNCH_ENV}
    lowered = {key.casefold(): value for key, value in values.items()}
    system = _absolute(lowered.get("systemroot", r"C:\Windows"))
    values = {name: value for name, value in values.items()
              if name.casefold() != "systemroot" and (name.casefold() != "localappdata" or lowered["localappdata"])}
    values.update(SystemRoot=str(system), SystemDrive=system.drive)
    if not lowered.get("localappdata"):
        values["LOCALAPPDATA"] = str(state)
    values.update(TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary),
                  PIP_CACHE_DIR=str(cache / "pip"), npm_config_cache=str(cache / "npm"),
                  GRADLE_USER_HOME=str(cache / "gradle"), MAVEN_OPTS=f'-Dmaven.repo.local="{cache / "maven"}"')
    return values, (state, temporary, cache)


def windowsSandboxEnvironment(
    environ: Mapping[str, str], *, stateRoot: str, tempRoot: str, cacheRoot: str,
) -> dict[str, str]:
    """审批前和启动前分别应用私有目录要求。"""
    values, directories = windowsLaunchValues(environ, stateRoot, tempRoot, cacheRoot)
    # 先创建带私有权限的目录，再把 TEMP 指向它。
    # 进程身份查询等启动组件也会尝试创建 TEMP，
    # 如果在它们运行前目录不存在，就可能继承普通 ACL。
    try:
        for directory in directories:
            _private_tree(directory)
    except (AtomicFileError, OSError) as error:
        raise WindowsSandboxError("Windows沙箱受控目录无法在启动前安全准备。") from error
    return values


def _private_tree(path: Path) -> None:
    missing: list[Path] = []
    ancestor = path
    while not ancestor.exists():
        if ancestor.parent == ancestor:
            raise WindowsSandboxError("沙箱控制目录所在卷不可用。")
        missing.append(ancestor)
        ancestor = ancestor.parent
    # ensure_private_dir 在创建后也会固定目录并核验 ACL。已有目录仍逐次核验。
    for item in reversed(missing or (path,)):
        ensure_private_dir(item)


def _immutable(path: Path, content: bytes) -> None:
    if path.exists():
        verify_private_file(path)
        if path.read_bytes() != content:
            raise WindowsSandboxError("Windows沙箱受控配置已改变，拒绝覆盖或执行。")
    else:
        atomic_publish(path, content)


def _executable(value: str) -> Path:
    executable = _absolute(value)
    if executable.name.casefold() != "wxc-exec.exe" or not executable.is_file():
        raise MXCExecutableError(f"缺少固定 Microsoft MXC {MXC_VERSION} 执行器，请配置官方 wxc-exec.exe 的绝对路径。")
    with executable.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    if digest.hexdigest() != MXC_SHA256:
        raise MXCExecutableError(f"MXC 执行器不是已核验的官方 {MXC_VERSION} x64 构建或文件已改变，拒绝执行。")
    return executable


def validateWindowsSandbox(executable: str) -> None:
    """核对固定的本地 CLI 依赖，验证过程不启动命令。"""
    _executable(executable)


def _readable_volumes() -> set[Path]:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    drives = kernel.GetLogicalDrives()
    if not drives:
        raise ctypes.WinError(ctypes.get_last_error())
    return {Path(root) for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
            if drives & (1 << index) and kernel.GetDriveTypeW(root := f"{letter}:\\") in {2, 3, 5, 6}}


def _toolchain_paths(environment: Mapping[str, str]) -> set[Path]:
    """从已配置的 PATH 辨认可运行组件，只授予组件本身及其发行版库。"""
    paths: set[Path] = set()
    search = next((value for key, value in environment.items() if key.casefold() == "path"), "")
    for entry in search.split(os.pathsep):
        binary = Path(entry)
        if not binary.is_absolute() or binary.name.casefold() not in {"cmd", "bin"}:
            continue
        home = binary.parent
        if (binary / "git.exe").is_file() and (home / "mingw64/libexec/git-core").is_dir():
            for relative in ("cmd", "bin", "mingw64/bin", "mingw64/lib", "mingw64/libexec/git-core",
                             "mingw64/share", "usr/bin", "usr/lib", "usr/share"):
                candidate = home / relative
                if candidate.exists():
                    paths.add(candidate.resolve())
    return paths


def _profile(command: str, cwd: str, environment: Mapping[str, str], writable: set[Path],
             readonly: set[Path], denied: set[Path]) -> bytes:
    home_keys = ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
    replaced = {name.casefold() for name in home_keys} | {"ruocun_mxc_exec", "ruocun_bwrap_exec"}
    child_env = {k: v for k, v in environment.items() if k.casefold() not in replaced}
    child_env.update(dict.fromkeys(home_keys, environment["TEMP"]))
    child_env.update(GIT_CONFIG_GLOBAL="NUL", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    config = {
        "version": "1.0.0", "containment": "processcontainer",
        "process": {"commandLine": command, "cwd": cwd, "inheritDefaultEnv": False,
                    "env": [f"{name}={value}" for name, value in child_env.items()]},
        "filesystem": {"readwritePaths": sorted(map(str, writable)), "readonlyPaths": sorted(map(str, readonly)),
                       "deniedPaths": sorted(map(str, denied))},
        # MXC 的默认出站拒绝可能放行容器内自连，显式覆盖 IPv4 和 IPv6。
        "network": {
            "egress": {"default": "deny", "deny": [{"to": [{"cidr": "0.0.0.0/0"}, {"cidr": "::/0"}]}]},
            "ingress": {"default": "deny", "hostLoopback": "deny"},
        },
        # 开发工具仍需载入 Windows 用户界面系统库。文件与网络策略独立生效。
        "ui": {"disable": False},
    }
    return json.dumps(config, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def windowsSandboxWaitsForWorkload(plan: ShellExecutionPlan) -> bool:
    return bool(plan.argv) and Path(plan.argv[0]).name.casefold() == "wxc-exec.exe"


def _verified_request(plan: ShellExecutionPlan) -> tuple[Path, str, bytes]:
    if len(plan.argv) != 2 or plan.commandLine is not None:
        raise WindowsSandboxError("Windows 沙箱执行参数未冻结。")
    path = _absolute(plan.argv[1])
    match = _POLICY_NAME.fullmatch(path.name)
    if match is None or (plan.sandbox is not None and path.parent != _absolute(plan.sandbox.stateRoot)):
        raise WindowsSandboxError("Windows 沙箱策略路径未冻结。")
    access_path = local_path(Path(plan.argv[1]))
    verify_private_file(access_path)
    content = access_path.read_bytes()
    if hashlib.sha256(content).hexdigest()[:32] != match[2]:
        raise WindowsSandboxError("Windows 沙箱受控配置已改变，拒绝执行。")
    return access_path, match[1], content


def _stdout_arguments(plan: ShellExecutionPlan) -> list[str]:
    if plan.stdoutFile is None and plan.stdoutParentIdentity is None:
        return []
    target = Path(plan.stdoutFile or "")
    identity = plan.stdoutParentIdentity
    if (not target.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", target.drive)
            or len(target.parts) < 2 or str(target) != plan.stdoutFile
            or any(part in {".", ".."} or part.endswith((" ", ".")) or Path(part).is_reserved()
                   or any(ord(ch) < 32 or ch in '<>:"|?*' for ch in part) for part in target.parts[1:])
            or not isinstance(identity, tuple) or len(identity) != 2
            or any(type(value) is not int or value < 0 for value in identity)):
        raise WindowsSandboxError("标准输出文件需要已核验的本机绝对路径和父目录身份。")
    return [str(target), str(identity[0]), str(identity[1])]


@contextmanager
def pinStdoutParent(plan: ShellExecutionPlan) -> Iterator[None]:
    """固定原始名称的祖先，核验父目录身份与宿主 FILE_ADD_FILE，并排除已有输出。"""
    import msvcrt

    target = Path(_stdout_arguments(plan)[0])
    _assert_safe_path(target)
    with ExitStack() as resources:
        for directory in reversed(target.parents):
            handle = _open_directory_pin(directory, require_add_file=directory == target.parent)
            if directory != target.parent:
                resources.callback(_kernel().CloseHandle, handle)
                continue
            try:
                descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            except BaseException:
                _kernel().CloseHandle(handle)
                raise
            resources.callback(os.close, descriptor)
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != plan.stdoutParentIdentity:
                raise WindowsSandboxError("输出父目录与审批时的身份不同，命令未执行。")
        if not stdoutTargetMissing(target):
            raise WindowsSandboxError("输出目标已存在，命令未执行。")
        yield


def stdoutTargetMissing(target: Path) -> bool:
    try:
        local_path(target).lstat()
    except FileNotFoundError:
        return True
    return False


def windowsSandboxLaunchMarkers(plan: ShellExecutionPlan) -> tuple[bytes, ...] | None:
    """核验已冻结的执行策略，返回原命令启动和拒绝的控制帧。"""
    if not windowsSandboxWaitsForWorkload(plan):
        return None
    _executable(plan.argv[0])
    _, launch_id, content = _verified_request(plan)
    output = _stdout_arguments(plan)
    command = json.loads(content)["process"]["commandLine"]
    if not command.endswith(" " + subprocess.list2cmdline([launch_id, *output])):
        raise WindowsSandboxError("标准输出目标与已冻结的 MXC 请求不一致。")
    from .mxc_bridge import launch_marker, output_block_marker
    markers = (launch_marker(launch_id), launch_marker(launch_id, rejected=True))
    return (*markers, output_block_marker(launch_id)) if output else markers


def probeWindowsSandboxRequest(plan: ShellExecutionPlan, signal: threading.Event) -> None:
    """用固定的 MXC 检查已核验的请求。探测模式永远不启动原命令。"""
    from ..process_tree import _Deadline, run_foreground_argv

    result = run_foreground_argv([plan.argv[0], "--probe", plan.argv[1]], plan.cwd,
                                 _Deadline(signal, 5000), environ=dict(plan.environment), captureOutput=False)
    if not signal.is_set() and (result.aborted or result.code != 0):
        raise WindowsSandboxError("当前宿主无法应用 MXC 沙箱策略，命令未执行。")


def discardWindowsSandboxRequest(plan: ShellExecutionPlan) -> None:
    """进程树已退出时清理一次性请求。签名运行记录与日志独立保留。"""
    try:
        path = _absolute(plan.argv[1])
        with PrivateDirectory(path.parent):
            verified, _, _ = _verified_request(plan)
            verified.unlink()
    except (WindowsSandboxError, AtomicFileError, OSError):
        # 请求清理失败时保留文件。进程树已确认的结果仍可交付。
        pass


def windowsSandboxExecutionPlan(
    plan: ShellExecutionPlan, *, executable: str, stateRoot: str, writableRoots: Sequence[str],
    tempRoot: str, cacheRoot: str, protectedRoots: Sequence[str] = (), noNet: bool = True,
) -> ShellExecutionPlan:
    """将已获批准的环境和限制转为固定的微软执行器调用。"""
    if sys.platform != "win32":
        raise WindowsSandboxError("Windows MXC后端仅支持原生Windows。")
    if plan.privateLoopback:
        raise WindowsSandboxError("Windows 原生 MXC 尚未验证同次运行私有回环，命令未执行。")
    if not noNet:
        raise WindowsSandboxError("普通受管命令需要隔离宿主网络，命令未执行。")
    try:
        cli = _executable(executable)
        state, temporary, cache = map(_absolute, (stateRoot, tempRoot, cacheRoot))
        environment = dict(plan.environment)
        if windowsSandboxEnvironment(environment, stateRoot=stateRoot, tempRoot=tempRoot, cacheRoot=cacheRoot) != environment:
            raise WindowsSandboxError("沙箱环境尚未在审批前冻结，命令未执行。")
        python = _absolute(sys.executable)
        bridge = Path(__file__).resolve().with_name("mxc_bridge.py")
        system = _absolute(environment["SystemRoot"])
        readonly = {cli.parent, bridge, python, _absolute(sys.prefix), _absolute(sys.base_prefix),
                    system / "System32", system / "WinSxS", system / "Globalization", *_toolchain_paths(environment)}
        protected = {state, *map(_absolute, protectedRoots), *readonly}
        project_roots = {_absolute(root) for root in writableRoots}
        private = {path for root in project_roots for path in privateWorkspaceInputs(root)}
        for setting in map(_absolute, plan.protectedSettings):
            if not any(setting.is_relative_to(root) for root in project_roots):
                continue
            # MXC 接受尚不存在的直属项；没有父目录的深路径在部分内核上无法应用。
            while not setting.parent.exists() and setting.parent != setting:
                setting = setting.parent
            if not any(setting.is_relative_to(path) for path in private):
                private.add(setting)
        denied = _readable_volumes() | private
        user_root = state.parent.parent
        for path in protected - readonly:
            # 首启时用户数据区的子目录可能还未创建。MXC 探测能通过，
            # 但创建隔离环境时可能拒绝这些路径。改为保护已存在的整个数据区。
            if path.parent == user_root and user_root.name.casefold() == ".ruocun" and not path.exists():
                path = user_root
            denied.add(path)
        writable = project_roots | {temporary, cache}
        if not writableRoots or any(root.is_relative_to(blocked) for root in writable for blocked in protected):
            raise WindowsSandboxError("沙箱写目录与受保护控制文件或运行库冲突，命令未执行。")
        command = plan.commandLine
        expected = f'"{plan.argv[0]}" /d /s /c "{plan.command}"' if plan.argv else None
        if (plan.dialect != "cmd" or command is None or command != expected
                or plan.argv[1:] != ("/d", "/s", "/c", plan.command)
                or Path(plan.argv[0]).name.casefold() != "cmd.exe"):
            raise WindowsSandboxError("Windows沙箱不能保真执行该Shell计划，命令未执行。")
        launch_id = secrets.token_hex(16)
        bridged = subprocess.list2cmdline([str(python), "-I", str(bridge), command, plan.argv[0], str(temporary),
                                           launch_id, *_stdout_arguments(plan)])
        for text in (command, bridged):
            if len(text.encode("utf-16-le")) // 2 > _MAX_COMMAND_UNITS:
                raise WindowsSandboxError("Windows沙箱命令超过原生命令行长度限制，命令未执行。")
        content = _profile(bridged, plan.cwd, environment, writable, readonly, denied)
        path = local_path(state / f"ruocun-{launch_id}-{hashlib.sha256(content).hexdigest()[:32]}.json")
        with PrivateDirectory(state):
            _immutable(path, content)
        return replace(plan, argv=(str(cli), str(path)), commandLine=None)
    except WindowsSandboxError:
        raise
    except (AtomicFileError, OSError, ValueError) as error:
        raise WindowsSandboxError("Windows沙箱依赖或受控目录不可用，命令未执行。") from error
