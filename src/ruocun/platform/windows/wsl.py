"""为 Windows 上显式选择的 Linux 命令绑定 WSL2 和 Bubblewrap。"""

from __future__ import annotations

import base64
import json
import subprocess
import uuid
from dataclasses import replace
from pathlib import Path

from ..sandbox_policy import linuxPrivateInputs, sandboxDirectories
from ..shell_plan import ShellExecutionPlan
from . import systemDirectory

_BWRAP_HASH = "e318903862396f96de3df57264e0158682b952fd3fb53ac23d876413e7b30f71"

# 引导程序来自当前已加载的产品模块。项目的命令始终是独立的数据参数，
# 它只交给已经建立文件、进程和网络隔离的 /bin/sh。
_BOOTSTRAP = """\
import base64, fcntl, hashlib, json, os, stat, subprocess, sys
args, portable, digest = json.loads(base64.b64decode(sys.argv[1]))
if 'microsoft-standard-wsl2' not in os.uname().release.lower():
    sys.exit('需要 WSL2 内核，命令未执行。')
if os.geteuid() == 0:
    sys.exit('WSL2 Linux 测试需要普通用户，不能以 root 身份启动命令。')
for index, arg in enumerate(args[:-3]):
    if arg == '--bind':
        args[index + 1] = subprocess.check_output(
            ['/usr/bin/wslpath', '-u', args[index + 1]], text=True).strip()
binary = '/usr/bin/bwrap'
if os.path.isfile(binary):
    for part in ('/usr', '/usr/bin', binary):
        info = os.lstat(part)
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            sys.exit('Bubblewrap 安装路径不受系统保护，命令未执行。')
    fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW)
elif portable:
    path = subprocess.check_output(['/usr/bin/wslpath', '-u', portable], text=True).strip()
    with open(path, 'rb') as source:
        image = source.read(1024 * 1024)
        if source.read(1) or hashlib.sha256(image).hexdigest() != digest:
            sys.exit('独立 Bubblewrap 依赖校验失败，命令未执行。')
    fd = os.memfd_create('ruocun-bwrap', os.MFD_ALLOW_SEALING)
    with os.fdopen(os.dup(fd), 'wb') as target:
        target.write(image)
    os.fchmod(fd, 0o500)
    fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SEAL | fcntl.F_SEAL_WRITE |
                fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK)
else:
    sys.exit('WSL2 缺少发行版 /usr/bin/bwrap，请安装 bubblewrap。命令未执行。')
os.execve(fd, [binary, *args], {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
"""


def distribution() -> tuple[str, str]:
    import winreg

    parent = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, parent) as key:
        registration = str(uuid.UUID(winreg.QueryValueEx(key, "DefaultDistribution")[0]))
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, parent + "\\{" + registration + "}") as key:
        if winreg.QueryValueEx(key, "Version")[0] != 2:
            raise ValueError("Linux 测试模式需要已注册的 WSL2 默认发行版。")
        name = str(winreg.QueryValueEx(key, "DistributionName")[0])
    if not name or name.startswith("-") or any(ord(char) < 32 for char in name):
        raise ValueError("WSL2 发行版名称无效。")
    return registration, name


def _launcher() -> Path:
    return (systemDirectory() / "wsl.exe").resolve(strict=True)


def hostWslPlan(plan: ShellExecutionPlan) -> ShellExecutionPlan:
    from ..sandbox import SandboxUnavailable

    try:
        registration, name = distribution()
        if registration != plan.wslDistribution:
            raise ValueError("审批后默认 WSL2 发行版已经改变。")
        launcher = _launcher()
        argv = (str(launcher), "--distribution", name, "--cd", plan.cwd, "--exec", "/bin/sh", "-c", plan.command)
        return replace(plan, argv=argv, commandLine=None, sandbox=None)
    except (OSError, ValueError) as error:
        raise SandboxUnavailable(f"WSL2 宿主无法启动：{error}") from error


def sandboxWslPlan(plan: ShellExecutionPlan) -> ShellExecutionPlan:
    from ..sandbox import SandboxUnavailable, linuxSandboxArgs

    try:
        registration, name = distribution()
        if registration != plan.wslDistribution:
            raise ValueError("审批后默认 WSL2 发行版已经改变。")
        launcher = _launcher()
        roots = sandboxDirectories(plan.workspaceRoot or plan.cwd, plan.cwd, plan.additionalWriteDirectories,
                                   plan.protectedSettings)
        if any(not root.drive.endswith(":") for root in roots):
            raise ValueError("WSL2 沙箱只接受本地卷上的目录。")
        mounts = tuple((str(root), "/workspace" if index == 0 else f"/grants/{index}")
                       for index, root in enumerate(roots))
        private = [(guest + "/" + path.relative_to(root).as_posix(), directory)
                   for root, (_, guest) in zip(roots, mounts)
                   for path, directory in linuxPrivateInputs(root, plan.protectedSettings).items()]
        cwd = Path(plan.cwd).resolve(strict=True)
        guest_cwd = next(guest + "/" + cwd.relative_to(root).as_posix() for root, (_, guest) in zip(roots, mounts)
                         if cwd.is_relative_to(root))
        values = dict(plan.environment)
        portable = next((value for key, value in values.items() if key.casefold() == "ruocun_bwrap_exec"), "")
        if portable and (not Path(portable).is_absolute() or not Path(portable).drive.endswith(":")):
            raise ValueError("独立 Bubblewrap 依赖必须位于本地绝对路径。")
        if not portable:
            home = next((value for key, value in values.items() if key.casefold() == "userprofile"), "")
            dependency = Path(home) / ".ruocun/dependencies/bubblewrap/ubuntu-24.04-x64/bwrap"
            portable = str(dependency) if home and dependency.is_file() else ""
        args = linuxSandboxArgs(guest_cwd, plan.command, {"PATH": "/usr/bin:/bin"}, private, mounts=mounts,
                                privateLoopback=plan.privateLoopback)
        payload = base64.b64encode(json.dumps((args, portable, _BWRAP_HASH), ensure_ascii=True).encode("ascii")).decode("ascii")
        argv = (str(launcher), "--distribution", name, "--cd", str(cwd), "--exec", "/usr/bin/env", "-i",
                "PATH=/usr/bin:/bin", "LANG=C.UTF-8", "/usr/bin/python3", "-I", "-S", "-c", _BOOTSTRAP, payload)
        if len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
            raise ValueError("Linux 测试命令超过 Windows 的启动参数长度。")
        system = str(launcher.parent.parent)
        host = {"SystemRoot": system, "WINDIR": system, "PATH": str(launcher.parent)}
        return replace(plan, argv=argv, commandLine=None, environment=tuple(sorted(host.items())))
    except (OSError, ValueError) as error:
        raise SandboxUnavailable(f"WSL2 测试沙箱无法执行，命令未启动：{error}") from error
