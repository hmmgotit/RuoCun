"""按实际平台封装受管 Shell 命令计划。

Windows 使用 MXC，macOS 使用 sandbox-exec，Linux 使用 bwrap。缺少后端或无法准备策略时拒绝启动。
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypedDict

from .sandbox_policy import (
    linuxPrivateInputs,
    privateWorkspaceInputs,
    sandboxDirectories,
)

if TYPE_CHECKING:
    from .shell_plan import ShellExecutionPlan

_BINARY_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin")
_BYPASS_ERROR = "受管 Shell 沙箱不能整次绕过。"
_LINUX_TOOLCHAIN = (
    "/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64",
    "/usr/libexec", "/usr/include", "/usr/local/bin", "/usr/local/lib", "/usr/local/include",
    "/etc/ld.so.cache", "/etc/alternatives", "/usr/share/git-core", "/usr/share/nodejs",
    "/usr/share/maven", "/usr/share/gradle", "/usr/share/locale", "/usr/share/zoneinfo",
)
_MAC_TOOLCHAIN = (
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec",
    "/usr/share/locale", "/usr/share/zoneinfo", "/System/Library", "/Library/Apple/System",
    "/Library/Developer/CommandLineTools", "/Applications/Xcode.app/Contents/Developer",
    "/System/Volumes/Preboot/Cryptexes/OS/usr", "/opt/homebrew/bin", "/opt/homebrew/Cellar",
    "/opt/homebrew/opt", "/usr/local/bin", "/usr/local/Cellar", "/usr/local/opt",
)

# Bubblewrap 为每次命令建立网络命名空间并启动 lo。普通模式禁止创建通信端点，
# 私有回环仅开放该命名空间的 IPv4/IPv6，避免文件型套接字连接到宿主服务。
# 父子进程仍可使用继承的管道或匿名 socketpair。
_LINUX_NETWORK = """\
import ctypes as c, errno, os, socket, sys
try:
    lib = c.CDLL('libseccomp.so.2')
    lib.seccomp_init.argtypes = [c.c_uint32]
    lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_load.argtypes = [c.c_void_p]
    lib.seccomp_release.argtypes = [c.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    class Arg(c.Structure):
        _fields_ = [('arg', c.c_uint), ('op', c.c_uint), ('a', c.c_uint64), ('b', c.c_uint64)]
    lib.seccomp_rule_add_array.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint, c.POINTER(Arg)]
    ctx = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError()
    try:
        rules = [(b'io_uring_setup', None)]
        if sys.argv[1] == 'loopback':
            # libseccomp: SCMP_CMP_LT=2, EQ=4, GT=6. Permit only AF_INET and AF_INET6.
            rules += [(b'socket', Arg(0, 2, socket.AF_INET, 0)), (b'socket', Arg(0, 6, socket.AF_INET6, 0))]
            rules += [(b'socket', Arg(0, 4, family, 0)) for family in range(socket.AF_INET + 1, socket.AF_INET6)]
        else:
            rules.append((b'socket', None))
        for name, predicate in rules:
            syscall = lib.seccomp_syscall_resolve_name(name)
            if syscall < 0 or lib.seccomp_rule_add_array(ctx, 0x50000 | errno.EPERM, syscall,
                    int(predicate is not None), c.byref(predicate) if predicate is not None else None) != 0:
                raise RuntimeError()
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError()
    finally:
        lib.seccomp_release(ctx)
except (OSError, RuntimeError, AttributeError):
    sys.exit('Linux 沙箱无法加载网络隔离策略，命令未执行。')
os.execv(sys.argv[2], sys.argv[2:])
"""


class SandboxUnavailable(RuntimeError):
    """请求的操作系统沙箱无法准备，命令未启动。"""


class SpawnSpec(TypedDict):
    file: str
    args: list[str]


class SandboxError(TypedDict):
    error: str


def sandboxNoNet(environ: Mapping[str, str] | None = None) -> bool:
    """普通 Shell 的网络与宿主隔离；旧环境开关不能为命令授予网络。"""
    return True


def _binary(name: str, exists: Callable[[str], bool]) -> str | None:
    return next((f"{directory}/{name}" for directory in _BINARY_DIRS if exists(f"{directory}/{name}")), None)


def _posix_environment(environ: Mapping[str, str], temporary: str) -> dict[str, str]:
    values = {name: value for name, value in environ.items()
              if name in {"PATH", "LANG", "LC_CTYPE", "LC_ALL", "TZ"}}
    values.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    values.update(HOME=temporary, TMPDIR=temporary, XDG_CACHE_HOME=temporary,
                  PIP_CACHE_DIR=temporary + "/pip", npm_config_cache=temporary + "/npm",
                  GRADLE_USER_HOME=temporary + "/gradle", GIT_TERMINAL_PROMPT="0")
    return values


def _seatbelt_path(path: str, kind: str = "subpath") -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'({kind} "{escaped}")'


def _mac_temporary(cwd: str) -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        raise SandboxUnavailable("当前系统无法验证项目临时目录的所有者。")
    uid = getuid()
    root = Path(tempfile.gettempdir()).resolve() / f"ruocun-{uid}"
    project = root / hashlib.sha256(os.fsencode(cwd)).hexdigest()[:24]
    try:
        for directory in (root, project):
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
                raise SandboxUnavailable("项目临时目录的所有者或权限无法验证，命令未执行。")
    except OSError as error:
        raise SandboxUnavailable("无法准备项目临时目录，命令未执行。") from error
    return str(project)


def _seatbelt(roots: tuple[str, ...], private_inputs: tuple[Path, ...], temporary: str | None) -> str:
    writable = (*roots, temporary) if temporary else roots
    workspace = " ".join(_seatbelt_path(path) for path in writable)
    toolchain = " ".join(_seatbelt_path(path) for path in _MAC_TOOLCHAIN)
    parents = {str(parent) for path in (*_MAC_TOOLCHAIN, *writable) for parent in PurePosixPath(path).parents}
    ancestors = " ".join(_seatbelt_path(path, "literal") for path in sorted(parents))
    devices = " ".join(_seatbelt_path("/dev/" + name, "literal")
                       for name in ("null", "stdin", "stdout", "stderr", "dtracehelper"))
    # macOS 启动程序要读取根目录本身，/bin/sh 还会读取系统的 Shell 选择器。
    profile = (f"(version 1) (allow default) (deny file-read*) (deny file-write*) (deny network*) "
               f'(allow file-read-data (literal "/")) (allow file-read-metadata {ancestors}) '
               f'(allow file-read* (literal "/private/var/select/sh") {workspace} {toolchain} '
            f'{devices} (literal "/dev/urandom") (literal "/dev/random")) (allow file-write* {workspace} {devices})')
    if private_inputs:
        patterns = " ".join(_seatbelt_path(str(path)) for path in private_inputs)
        profile += f" (deny file-read* file-write* {patterns})"
    return profile


def linuxSandboxArgs(cwd: str, command: str, environ: Mapping[str, str],
                     private_inputs: list[tuple[str, bool]], *,
                     mounts: tuple[tuple[str, str], ...] = (), privateLoopback: bool = False) -> list[str]:
    # 从空的挂载命名空间开始，进程表和回环接口也只属于本次运行。
    args = ["--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL"]
    for path in _LINUX_TOOLCHAIN:
        args.extend(("--ro-bind-try", path, path))
    args.extend(("--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev"))
    for source, destination in mounts or ((cwd, cwd),):
        args.extend(("--bind", source, destination))
    args.extend(("--chdir", cwd, "--clearenv"))
    for path, directory in private_inputs:
        if directory:
            args.extend(("--tmpfs", path, "--remount-ro", path))
        else:
            args.extend(("--ro-bind", "/dev/null", path))
    # 仅冻结容纳各挂载点的根文件系统，项目和 /tmp 仍由各自的可写挂载提供。
    args.extend(("--remount-ro", "/"))
    for name, value in _posix_environment(environ, "/tmp").items():
        args.extend(("--setenv", name, value))
    args.extend(("/usr/bin/python3", "-I", "-S", "-c", _LINUX_NETWORK, "loopback" if privateLoopback else "offline"))
    return [*args, "/bin/sh", "-c", command]


def sandboxSpawn(command: str, cwd: str, disableSandbox: bool = False, *,
                 environ: Mapping[str, str] | None = None, platform: str | None = None, temporary: str | None = None,
                 protectedSettings: tuple[str, ...] = (),
                 workspaceRoot: str | None = None, additionalWriteDirectories: tuple[str, ...] = (),
                 privateLoopback: bool = False, requireProcessGroup: bool = False,
                 exists: Callable[[str], bool] = os.path.exists) -> SpawnSpec | SandboxError:
    """为 POSIX 沙箱组装启动参数。Windows 需要完整的原生命令计划。"""
    if disableSandbox:
        return {"error": _BYPASS_ERROR}
    current = sys.platform if platform is None else platform
    shell = ["/bin/sh", "-c", command]
    if current == "linux" and current == sys.platform:
        geteuid = getattr(os, "geteuid", None)
        if geteuid is None or geteuid() == 0:
            return {"error": "Linux 项目沙箱要求普通用户，不能以 root 身份启动命令。"}
    roots = (workspaceRoot or cwd, *additionalWriteDirectories)
    if (current in ("linux", "darwin") and current == sys.platform
            and (workspaceRoot is not None or additionalWriteDirectories or Path(cwd).is_dir())):
        try:
            roots = tuple(map(str, sandboxDirectories(roots[0], cwd, additionalWriteDirectories, protectedSettings)))
        except (OSError, ValueError) as error:
            return {"error": f"无法保护沙箱目录，命令未执行：{error}"}
    for item in roots if current in ("linux", "darwin") else ():
        root = PurePosixPath(item)
        toolchain = _MAC_TOOLCHAIN if current == "darwin" else _LINUX_TOOLCHAIN
        if (not root.is_absolute() or root == root.parent or ".." in root.parts or
                str(root) in {"/tmp", "/private/tmp", "/var/tmp", "/home", "/Users"} or
                any(root.is_relative_to(path) or PurePosixPath(path).is_relative_to(root)
                    for path in (*toolchain, "/etc", "/dev", "/proc", "/sys")) or
                len(root.parts) == 3 and root.parts[1] == "mnt" and len(root.name) == 1 or
                any(ord(char) < 32 for char in item)):
            return {"error": "需要明确的项目目录，不能把系统根或共享临时目录作为沙箱工作区。"}
    if current == "darwin":
        if not exists("/usr/bin/sandbox-exec"):
            return {"error": "找不到 sandbox-exec，受管 Shell 命令未执行。"}
        if privateLoopback:
            return {"error": "macOS Seatbelt 不支持同次运行私有回环，命令未执行。"}
        try:
            private_inputs = tuple(p for item in roots for p in privateWorkspaceInputs(Path(item))) if current == sys.platform else ()
        except OSError:
            return {"error": "无法完整检查项目凭据，命令未执行。"}
        if any(path.is_symlink() for path in private_inputs):
            return {"error": "项目凭据入口包含符号链接，无法冻结遮蔽目标，命令未执行。"}
        private_inputs += tuple(Path(item).resolve() for item in protectedSettings)
        profile = _seatbelt(roots, private_inputs, temporary)
        if additionalWriteDirectories or requireProcessGroup:
            from .darwin_process_group import GROUP_CHECK, GROUP_POLICY
            if current == sys.platform and int(getattr(os, "uname")().release.partition(".")[0]) < 19:
                return {"error": "此 macOS 版本不能约束受管进程组，带时限或可撤回目录授权的命令未执行。"}
            profile += " " + GROUP_POLICY
            shell = ["/usr/bin/perl", "-f", "-e", GROUP_CHECK, "--", *shell]
        return {"file": "/usr/bin/sandbox-exec", "args": ["-p", profile, *shell]}
    if current == "linux":
        binary = _binary("bwrap", exists)
        if binary is None:
            return {"error": "找不到 bwrap(请装 bubblewrap)，受管 Shell 命令未执行。"}
        try:
            masks = {path: directory for item in roots for path, directory in
                     linuxPrivateInputs(Path(item), protectedSettings).items()} if current == sys.platform else {}
        except OSError:
            return {"error": "无法完整检查项目凭据，命令未执行。"}
        except ValueError as error:
            return {"error": f"无法保护项目凭据或规则文件，命令未执行：{error}"}
        private = [(str(path), directory) for path, directory in masks.items()]
        mounts = tuple((item, item) for item in roots)
        return {"file": binary, "args": linuxSandboxArgs(cwd, command, os.environ if environ is None else environ,
                                                        private, mounts=mounts, privateLoopback=privateLoopback)}
    if current == "win32":
        return {"error": "Windows MXC 沙箱需要原生 Shell 执行计划。"}
    return {"error": "当前平台不支持受管 Shell 沙箱，命令未执行。"}


def sandboxExecutionPlan(plan: ShellExecutionPlan, disableSandbox: bool = False, *, monitor: bool = False) -> ShellExecutionPlan:
    """用本平台的沙箱包装已审批命令，保留计划中的原命令与工作目录。"""
    if disableSandbox:
        raise SandboxUnavailable(_BYPASS_ERROR)
    if plan.wslDistribution is not None:
        from .windows.wsl import sandboxWslPlan
        return sandboxWslPlan(plan)
    if sys.platform == "win32":
        from .sandbox_policy import canonical, createSandboxPolicy
        from .windows.sandbox import (
            WindowsSandboxError,
            validateWindowsSandbox,
            windowsLaunchValues,
            windowsSandboxExecutionPlan,
        )
        if plan.privateLoopback:
            raise SandboxUnavailable("Windows 原生 MXC 尚未验证同次运行私有回环，命令未执行。")
        try:
            policy = plan.sandbox or createSandboxPolicy(plan.workspaceRoot or plan.cwd, dict(plan.environment))
            if policy is None:
                raise SandboxUnavailable("Windows MXC 沙箱缺少执行策略，命令未执行。")
            if plan.sandbox is not None and plan.argv and plan.commandLine is None and canonical(plan.argv[0]) == policy.executable:
                validateWindowsSandbox(policy.executable)
                return plan
            roots = sandboxDirectories(plan.workspaceRoot or policy.writableRoots[0], plan.cwd,
                                       plan.additionalWriteDirectories or policy.writableRoots[1:], plan.protectedSettings)
            policy = replace(policy, writableRoots=tuple(map(str, roots)))
            environment, _ = windowsLaunchValues(
                dict(plan.environment), policy.stateRoot, policy.tempRoot, policy.cacheRoot,
            )
            frozen = replace(plan, environment=tuple(sorted(environment.items())), sandbox=policy)
            return windowsSandboxExecutionPlan(
                frozen, executable=policy.executable, stateRoot=policy.stateRoot,
                writableRoots=policy.writableRoots, tempRoot=policy.tempRoot, cacheRoot=policy.cacheRoot,
                protectedRoots=policy.protectedRoots, noNet=sandboxNoNet(environment),
            )
        except (OSError, ValueError, WindowsSandboxError) as error:
            raise SandboxUnavailable(f"Windows MXC 沙箱启动准备失败，命令未执行：{error}") from error
    temporary = _mac_temporary(plan.workspaceRoot or plan.cwd) if sys.platform == "darwin" else "/tmp"
    spec = sandboxSpawn(plan.command, plan.cwd, environ=dict(plan.environment), temporary=temporary,
                        protectedSettings=plan.protectedSettings, workspaceRoot=plan.workspaceRoot or plan.cwd,
                        additionalWriteDirectories=plan.additionalWriteDirectories, privateLoopback=plan.privateLoopback,
                        requireProcessGroup=monitor or plan.timeoutMs is not None or plan.stdoutFile is not None)
    if "error" in spec:
        raise SandboxUnavailable(spec["error"])
    argv = (spec["file"], *spec["args"])
    if plan.argv == argv and plan.commandLine is None:
        return plan
    environment = _posix_environment(dict(plan.environment), temporary)
    return replace(plan, argv=argv, commandLine=None, environment=tuple(sorted(environment.items())))


def sandboxStatus(enabled: bool) -> str:
    location = "获准命令在宿主运行" if not enabled else f"已选择 {_backend()}，可用性待实际启动确认"
    return f"受管 Shell 系统沙箱：{'开启' if enabled else '关闭'}。{location}。权限审批独立。用 /sandbox check 自检。"


def _backend() -> str:
    return {"win32": "Windows MXC", "darwin": "macOS Seatbelt", "linux": "Linux Bubblewrap"}.get(sys.platform, "未知后端")


def checkSandbox() -> tuple[str, int]:
    """仅在用户要求时，用新建的空项目验证一次真实启动，不改变会话或执行用户命令。"""
    import threading
    from contextlib import ExitStack

    from .process_tree import (
        ShellLaunchRejected,
        ShellLaunchUnconfirmed,
        run_foreground_plan,
    )
    from .sandbox_policy import createSandboxPolicy
    from .shell_plan import buildShellPlan

    label = _backend() + " 自检"
    try:
        with tempfile.TemporaryDirectory(prefix="ruocun-check-") as home, ExitStack() as cleanup:
            work = Path(home, "work")
            work.mkdir()
            env: dict[str, str] = {}
            policy = createSandboxPolicy(work)
            if policy is not None:
                from .windows import systemDirectory

                binary = systemDirectory()
                env.update(SYSTEMROOT=str(binary.parent), WINDIR=str(binary.parent), PATH=str(binary),
                           COMSPEC=str(binary / "cmd.exe"), HOME=home, USERPROFILE=home, RUOCUN_MXC_EXEC=policy.executable)
            elif sys.platform == "darwin":
                cleanup.callback(Path(_mac_temporary(str(work.resolve()))).rmdir)
            raw = buildShellPlan("echo ruocun_sandbox_ok", str(work), environ=env, analyze=False)
            plan = sandboxExecutionPlan(replace(raw, workspaceRoot=raw.cwd, timeoutMs=10000))
            result = run_foreground_plan(plan, threading.Event())
    except ShellLaunchUnconfirmed as error:
        if error.mxc_psec_denied:
            return f"{label}启动未确认。策略探测通过，Windows 拒绝创建进程隔离环境（0x80070005）。未回退到宿主。", 1
        return f"{label}启动未确认。未回退到宿主。", 1
    except ShellLaunchRejected:
        return f"{label}被拒绝，检查命令未启动。", 1
    except (OSError, ValueError, RuntimeError) as error:
        if sys.platform == "win32":
            from .windows.sandbox import MXC_VERSION, MXCExecutableError

            if isinstance(error.__cause__, MXCExecutableError):
                return (f"{label}未通过。请用 RUOCUN_MXC_EXEC 指定微软官方 {MXC_VERSION} x64 "
                        "wxc-exec.exe 的绝对路径并核对 SHA256。"), 1
        return f"{label}未通过，请检查后端安装和临时目录权限。", 1
    if result.aborted or result.timedOut:
        return f"{label}超时或已取消。", 1
    if result.code or result.stdout.rstrip("\r\n") != "ruocun_sandbox_ok":
        return f"{label}未通过，退出状态或回显异常。", 1
    return f"{label}通过。仅验证了空目录中的隔离启动，具体项目仍需单独校验。", 0
