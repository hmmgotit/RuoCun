"""由可信客户端取得已有锁文件指定的 wheel，在项目的普通断网沙箱内离线安装。"""

from __future__ import annotations

import asyncio
import configparser
import hashlib
import netrc
import os
import re
import secrets
import shlex
import shutil
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, TypeVar
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import url2pathname

from ..platform.process_tree import (
    MXC_PSEC_HINT,
    ShellLaunchUnconfirmed,
    run_foreground_argv,
    run_foreground_plan,
)
from ..platform.shell_plan import buildShellPlan
from .sandbox import prepareShellExecutionPlan
from .schema import objectSchema, parameter
from .types import Tool, ToolContext, ToolRejected

_LOCK = re.compile(r"requirements(?:[a-zA-Z0-9_.-]*\.lock|\.txt)\Z", re.ASCII)
_PIN = re.compile(r"([a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?)==([a-zA-Z0-9][a-zA-Z0-9.!+_-]*)\Z", re.ASCII)
_HASH = re.compile(r"--hash=sha256:([a-fA-F0-9]{64})\Z", re.ASCII)
_WHEEL = re.compile(r"[a-zA-Z0-9_.+-]+\.whl\Z", re.ASCII)
_MAX_LOCK = 1024 * 1024
_T = TypeVar("_T")
# 子进程只接受客户端已签出摘要的清单。pip 会逐个核验本地 wheel URL 所附的 SHA256。
_OFFLINE = "; ".join((
    "import hashlib,pathlib,runpy,sys", "stage=pathlib.Path(sys.argv[1]).absolute()",
    "data=(stage/'wheels.txt').read_bytes()", "hashlib.sha256(data).hexdigest()==sys.argv[2] or sys.exit(2)",
    "files=[(stage/name,digest) for name,digest in (row.split() for row in data.decode('ascii').splitlines())]",
    "all(path.resolve()==path for path,digest in files) or sys.exit(2)",
    "sys.argv=['pip',*sys.argv[3:],*[path.as_uri()+'#sha256='+digest for path,digest in files]]",
    "runpy.run_module('pip',run_name='__main__')",
))


def _name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _venv_setup(root: Path, python: str) -> str:
    venv = root / ".venv"
    cfg = venv / "pyvenv.cfg"
    if venv.resolve() != venv or cfg.resolve() != cfg:
        raise ToolRejected("项目 .venv 须为工作区内的普通 .venv 目录。")
    if venv.exists():
        if not cfg.is_file() or not (root / python).is_file():
            raise ToolRejected("已有 .venv 不是可用的项目虚拟环境。")
        return ""
    executable = str(Path(sys.executable).resolve())
    if os.name == "nt" and any(char in executable for char in '%!"\r\n'):
        raise ToolRejected("无法在原生沙箱中引用当前 Python 的路径。")
    program = f'"{executable}"' if os.name == "nt" else shlex.quote(executable)
    # mkdir 独占固定名称，遇到并发创建或替换的目录时不会接管其中已有的数据。
    return (f'{program} -I -c "from pathlib import Path;import venv;Path(\'.venv\').mkdir();'
            'venv.create(\'.venv\',with_pip=True)" && ')


async def _run(operation: Callable[[], _T], signal: threading.Event) -> _T:
    execution = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(execution)
    except asyncio.CancelledError:
        signal.set()
        try:
            await execution
        except Exception:
            pass
        raise


def _lock_bytes(root: Path, name: str) -> bytes:
    path = root / name
    entry = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
            or entry.st_size > _MAX_LOCK):
        raise ToolRejected("锁文件必须是项目根目录内的普通文件。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(entry, os.fstat(stream.fileno())) or path.resolve() != path:
            raise ToolRejected("锁文件路径已经变更。")
        content = stream.read(_MAX_LOCK + 1)
    if len(content) > _MAX_LOCK:
        raise ToolRejected("锁文件过大。")
    return content


def _requirements(content: bytes) -> tuple[str, dict[str, set[str]]]:
    pins: dict[str, set[str]] = {}
    lines: list[str] = []
    try:
        raw = content.decode("utf-8-sig")
    except UnicodeError:
        raise ToolRejected("锁文件需要 UTF-8 编码。") from None
    for row in re.sub(r"\\\r?\n", " ", raw).splitlines():
        row = row.split("#", 1)[0].strip()
        if not row:
            continue
        requirement, *options = row.split()
        pin = _PIN.fullmatch(requirement)
        hashes = [_HASH.fullmatch(option) for option in options]
        if pin is None or not hashes or any(item is None for item in hashes):
            raise ToolRejected("每项依赖都必须使用精确版本 == 和 SHA256，锁文件不能指定其他来源或选项。")
        package = _name(pin[1])
        if package in pins:
            raise ToolRejected("同一锁文件不能重复指定包名。")
        pins[package] = {item[1].lower() for item in hashes if item is not None}
        lines.append(" ".join([requirement, *sorted("--hash=sha256:" + digest for digest in pins[package])]))
    if not pins:
        raise ToolRejected("锁文件未指定带 SHA256 的依赖。")
    return "\n".join(lines) + "\n", pins


def _client_options(root: Path, source: Mapping[str, str]) -> dict[str, str]:
    """只取客户端启动环境与用户级 pip 配置。项目 .env、项目 pip.ini 和额外索引不参与。"""
    if source.get("PIP_NO_INDEX", "").lower() in {"1", "yes", "on", "true"}:
        link = source.get("PIP_FIND_LINKS", "")
        parsed = urlsplit(link)
        mirror = Path(url2pathname(parsed.path)) if parsed.scheme == "file" and not parsed.netloc else Path(link)
        if not mirror.is_absolute() or mirror.resolve().is_relative_to(root) or not mirror.is_dir():
            raise ToolRejected("客户端离线源须为项目外的受信目录。")
        return {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": mirror.resolve().as_uri()}
    home = Path(source.get("USERPROFILE") or source.get("HOME") or Path.home())
    config = (Path(source["APPDATA"]) / "pip" / "pip.ini" if os.name == "nt" and source.get("APPDATA") else
              Path(source.get("XDG_CONFIG_HOME") or home / ".config") / "pip" / "pip.conf")
    settings = configparser.ConfigParser(interpolation=None)
    if config.is_file() and not config.resolve().is_relative_to(root):
        settings.read(config, encoding="utf-8")
    index = source.get("PIP_INDEX_URL") or settings.get("global", "index-url", fallback="") or "https://pypi.org/simple"
    parsed = urlsplit(index)
    if parsed.scheme != "https" or not parsed.hostname or parsed.fragment or parsed.query or any(c.isspace() for c in index):
        raise ToolRejected("客户端 Python 包索引必须是受信的 HTTPS 地址。")
    if parsed.username is None:
        authfile = home / ("_netrc" if os.name == "nt" and (home / "_netrc").is_file() else ".netrc")
        if authfile.is_file() and not authfile.resolve().is_relative_to(root):
            auth = netrc.netrc(str(authfile)).hosts.get(parsed.hostname)
            if auth:
                user, _, secret = auth
                parsed = parsed._replace(netloc=f"{quote(user, safe='')}:{quote(secret, safe='')}@{parsed.netloc}")
    options = {"PIP_INDEX_URL": urlunsplit(parsed)}
    cert = source.get("PIP_CERT") or settings.get("global", "cert", fallback="")
    if cert:
        path = Path(cert)
        if not path.is_absolute() or path.resolve().is_relative_to(root) or not path.is_file():
            raise ToolRejected("客户端 TLS 证书文件须位于项目外。")
        options["PIP_CERT"] = str(path.resolve())
    return options


def _download(root: Path, destination: Path, locked: str, pins: dict[str, set[str]],
              source: Mapping[str, str], signal: threading.Event) -> dict[Path, str]:
    if Path(sys.executable).resolve().is_relative_to(root):
        raise ToolRejected("请使用安装在项目外的若存客户端恢复依赖。")
    options = _client_options(root, source)
    env = {key: value for key, value in os.environ.items() if key.casefold() in {"systemroot", "windir", "comspec"}}
    directory = str(destination)
    env.update(HOME=directory, USERPROFILE=directory, APPDATA=directory, LOCALAPPDATA=directory,
               TMP=directory, TEMP=directory, TMPDIR=directory, PIP_CONFIG_FILE=os.devnull, **options)
    requirements = destination / "requirements.txt"
    requirements.write_text(locked, encoding="ascii")
    wheels = destination / "wheels"
    wheels.mkdir()
    run = run_foreground_argv([sys.executable, "-I", "-m", "pip", "--disable-pip-version-check", "--no-input",
                               "--no-cache-dir", "download", "--keyring-provider=disabled", "--no-deps", "--require-hashes",
                               "--only-binary=:all:", "--dest", str(wheels), "-r", str(requirements)],
                              directory, signal, environ=env, captureOutput=False)
    if run.aborted or run.code:
        raise ToolRejected("客户端未取得当前平台下符合锁文件 SHA256 的 wheel，请检查已配置的包源、认证与锁文件。")
    result: dict[Path, str] = {}
    found: set[str] = set()
    for wheel in wheels.iterdir():
        package = _name(wheel.name.partition("-")[0])
        if not _WHEEL.fullmatch(wheel.name) or package not in pins or package in found or not wheel.is_file():
            raise ToolRejected("下载结果与锁文件包名不符。")
        with wheel.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if digest not in pins[package]:
                raise ToolRejected("下载结果未通过独立 SHA256 校验。")
        found.add(package)
        result[wheel] = digest
    if found != pins.keys():
        raise ToolRejected("未取得锁文件要求的全部 wheel。")
    return result


@contextmanager
def _stage(root: Path, wheels: dict[Path, str]) -> Iterator[tuple[str, str]]:
    """暂存目录只有随机名称，Windows 固定父目录句柄，POSIX 通过目录描述符独占创建文件。"""
    with ExitStack() as cleanup, ExitStack() as stack:
        if os.name == "nt":
            from ..platform.windows.durable_file import PrivateDirectory

            stage = root / (".ruocun-wheels-" + secrets.token_hex(16))
            stack.enter_context(PrivateDirectory(stage))
            cleanup.callback(shutil.rmtree, stage)

            def create(name: str) -> BinaryIO:
                return (stage / name).open("xb")
        else:
            stage = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix=".ruocun-wheels-", dir=root)))
            fd = os.open(stage, os.O_RDONLY | getattr(os, "O_DIRECTORY") | getattr(os, "O_NOFOLLOW"))
            stack.callback(os.close, fd)

            def create(name: str) -> BinaryIO:
                return os.fdopen(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd), "wb")

        manifest = "".join(f"{wheel.name} {digest}\n" for wheel, digest in wheels.items()).encode("ascii")
        with create("wheels.txt") as stream:
            stream.write(manifest)
        for wheel in wheels:
            with wheel.open("rb") as src, create(wheel.name) as dst:
                shutil.copyfileobj(src, dst)
        yield stage.name, hashlib.sha256(manifest).hexdigest()


def makeFetchLockedWheelsTool(workspace: Path, client_env: Mapping[str, str] | None = None) -> Tool:
    root = workspace.resolve()
    install_lock = asyncio.Lock()
    source = {name: value for name, value in (os.environ if client_env is None else client_env).items()
              if name in {"HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "PIP_INDEX_URL", "PIP_CERT",
                          "PIP_NO_INDEX", "PIP_FIND_LINKS"}}
    baseline: dict[str, bytes] = {}
    for path in root.glob("requirements*"):
        if _LOCK.fullmatch(path.name):
            try:
                baseline[path.name] = hashlib.sha256(_lock_bytes(root, path.name)).digest()
            except (OSError, ToolRejected):
                continue

    async def restore(args: dict[str, Any], ctx: ToolContext) -> str:
        name = args.get("lock")
        if (set(args) != {"lock"} or not isinstance(name, str) or name not in baseline
                or Path(ctx.workspaceRoot).resolve() != root or Path(ctx.cwd or ctx.workspaceRoot).resolve() != root):
            raise ToolRejected("请选择当前工作区根目录在客户端启动时已有的锁文件。")
        try:
            content = _lock_bytes(root, name)
            if hashlib.sha256(content).digest() != baseline[name]:
                raise ToolRejected("锁文件启动后已有变更，无法作为已有依赖恢复。")
            locked, pins = _requirements(content)
            python = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
            _venv_setup(root, python)
            with tempfile.TemporaryDirectory(prefix="ruocun-wheel-client-") as private:
                directory = Path(private).resolve()
                if directory.is_relative_to(root):
                    raise ToolRejected("受信客户端的临时目录必须在工作区外。")
                wheels = await _run(partial(_download, root, directory, locked, pins, source, ctx.signal), ctx.signal)
                with _stage(root, wheels) as (stage, digest):
                    command = (f'{python} -I -c "{_OFFLINE}" {stage} {digest} '
                               "--isolated --disable-pip-version-check --no-input --require-virtualenv "
                               "install --no-index --no-deps --require-hashes --only-binary=:all: --no-cache-dir "
                               "--force-reinstall --no-user")
                    async with install_lock:
                        command = _venv_setup(root, python) + command
                        plan = await prepareShellExecutionPlan(buildShellPlan(command, str(root), analyze=False), ctx)
                        result = await _run(partial(run_foreground_plan, plan, ctx.signal, captureOutput=False), ctx.signal)
            location = "系统沙箱" if ctx.sandboxEnabled else "宿主"
            if result.aborted or result.code:
                raise ToolRejected(f"{location}中的项目 .venv 安装未完成，请核对已装版本后按原锁文件重试。")
            return f"已校验 SHA256 并在{location}中向项目 .venv 离线安装 {len(wheels)} 个锁定 wheel。"
        except ToolRejected:
            raise
        except ShellLaunchUnconfirmed as error:
            hint = MXC_PSEC_HINT if error.mxc_psec_denied else ""
            raise ToolRejected("受控恢复的安装结果未确认，请检查项目环境。" + hint) from None
        except (OSError, ValueError, RuntimeError, configparser.Error, netrc.NetrcParseError):
            raise ToolRejected("受控恢复未完成，请检查锁文件、客户端配置和本机沙箱。") from None

    return Tool("FetchLockedWheels", "从客户端受信的 Python 源恢复项目已有的带 SHA256 的精确版本锁；"
                "按会话的 Shell 位置向项目根目录 .venv 离线安装 wheel，缺少时创建 .venv。输入根目录 requirements*.lock 或 requirements.txt。",
                objectSchema({"lock": parameter("string", "项目根目录已有的 Python 锁文件名")}, ["lock"]),
                "write", restore, shouldDefer=True, persistentEffect=True)
