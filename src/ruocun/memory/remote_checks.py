"""执行工作区显式绑定的远端检查，独立读取对应版本的源码。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_FILE_LIMIT = 256 * 1024
_OUTPUT_LIMIT = 64 * 1024
_UNKNOWN = "来源无法核实"
_RUNTIME_PATHS = tuple(PurePosixPath(p) for p in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt",
                                                 "/sys", "/proc", "/dev"))
# 由运行时提供；容器只传回原始文件字节，哈希始终在宿主计算。
_READ_MOUNTED_FILE = """
import os, stat, sys
source, limit = sys.argv[1], int(sys.argv[2])
directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
parts = source.lstrip('/').split('/')
parent = os.open('/', directory)
for part in parts[:-1]:
    child = os.open(part, directory, dir_fd=parent)
    os.close(parent)
    parent = child
fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
def identity(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink)
with os.fdopen(fd, 'rb') as stream:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
        sys.exit(1)
    data = stream.read(limit + 1)
    named = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
    if len(data) != before.st_size or identity(before) != identity(os.fstat(fd)) or identity(before) != identity(named):
        sys.exit(1)
os.close(parent)
sys.stdout.buffer.write(data)
"""


@dataclass(frozen=True)
class RemoteSource:
    backend: str
    context: str
    target: str
    root: str
    path: str


@dataclass(frozen=True)
class RemoteReceipt:
    name: str
    origin: RemoteSource
    before: str
    after: str
    exit_code: int | None
    output: str
    command: tuple[str, ...]


def fingerprint_status(expected: str, current: str | None) -> str:
    if current is None or not _DIGEST.fullmatch(expected):
        return _UNKNOWN
    return "来源一致" if current == expected else "来源已变"


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("远端检查配置存在重复键。")
    return result


def _path(value: object, *, absolute: bool) -> str:
    if not isinstance(value, str) or len(value) > 384 or "\\" in value:
        raise ValueError("远端路径格式无效。")
    path = PurePosixPath(value)
    parts = path.parts[1:] if absolute else path.parts
    if (path.is_absolute() != absolute or path.as_posix() != value or path.anchor == "//"
            or (not parts and not absolute) or len(parts) > 12 or not value
            or any(p.casefold() in {".git", ".ruocun"} for p in parts)
            or (not absolute and path.name.casefold().startswith(".env"))
            or any(p in (".", "..") or len(p.encode()) > 96 or p.startswith("-")
                   or any(ord(ch) < 32 or ord(ch) == 127 for ch in p) for p in parts)):
        raise ValueError("远端路径必须是规范的容器内路径。")
    return value


def _docker_program() -> Path:
    paths: tuple[Path, ...]
    if os.name == "nt":
        import ctypes

        folder = ctypes.create_unicode_buffer(260)
        # CSIDL_PROGRAM_FILES，由系统确定，避免工作区 PATH 中的同名程序。
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, folder):
            raise OSError("无法定位 Docker Desktop 安装目录。")
        paths = (Path(folder.value) / "Docker/Docker/resources/bin/docker.exe",)
    else:
        paths = (Path("/usr/bin/docker"), Path("/usr/local/bin/docker"))
    for path in paths:
        if path.is_file():
            return path
    raise OSError("未找到系统安装的 Docker CLI。")


class _Docker:
    def __init__(self, context: str, target: str, workspace: Path):
        self.context = context
        self.target = target
        config = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
        if not config.is_absolute() or config.resolve().is_relative_to(workspace):
            raise ValueError("Docker 用户配置目录必须位于工作区之外。")
        self.config = config.resolve()

    def _invoke(self, args: tuple[str, ...], *, limit: int, deadline: float,
                prefix: bool = False, errors: bool = False) -> tuple[int, bytes]:
        """有界读取实际子进程；目录探针只取 tar 首个 512 字节头。"""
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("容器操作超时。")
        executable = _docker_program()
        environment = {key: value for key, value in os.environ.items()
                       if key.upper() not in {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY",
                                              "DOCKER_CERT_PATH", "DOCKER_API_VERSION"}}
        destination = subprocess.STDOUT if errors else subprocess.DEVNULL
        with subprocess.Popen([str(executable), "--config", str(self.config), "--context", self.context, *args], cwd=executable.parent,
                              env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=destination) as proc:
            assert proc.stdout is not None
            stream = proc.stdout
            data = bytearray()
            failed = threading.Event()

            def read() -> None:
                try:
                    wanted = limit if prefix else limit + 1
                    while len(data) < wanted:
                        chunk = stream.read(min(32768, wanted - len(data)))
                        if not chunk:
                            return
                        data.extend(chunk)
                    # 提前停止只用于目录类型检查或超限响应。
                    proc.kill()
                except OSError:
                    failed.set()

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                proc.wait(timeout=seconds)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.wait()
                raise TimeoutError("容器操作超时。") from exc
            finally:
                reader.join(timeout=2)
            if reader.is_alive() or failed.is_set() or len(data) > limit:
                raise OSError("容器返回无法完整核验或超过大小上限。")
            return proc.returncode, bytes(data)

    def _mounted(self, path: PurePosixPath, deadline: float) -> bool:
        # 仅收取挂载目的地，避免采集容器环境、宿主挂载源和其他无关信息。
        shape = ('{"id":{{json .Id}},"state":{{json .State.Status}},'
                 '"readonly":{{json .HostConfig.ReadonlyRootfs}},"mounts":['
                 '{{range $p, $_ := index .HostConfig "Tmpfs"}}{{json $p}},{{end}}'
                 '{{range .Mounts}}{{json .Destination}},{{end}}null]}')
        code, raw = self._invoke(("container", "inspect", "--format", shape, self.target),
                                 limit=16384, deadline=deadline)
        if code:
            raise OSError("绑定容器未运行或身份无法核实。")
        state = json.loads(raw)
        if state["id"] != self.target or state["state"] != "running":
            raise OSError("绑定容器未运行或身份无法核实。")
        mounts = tuple(PurePosixPath(m) for m in state["mounts"] if m)
        if not any(path.is_relative_to(m) for m in mounts):
            return False
        if not state["readonly"] or any(
            m.is_relative_to(p) or p.is_relative_to(m) for m in mounts for p in _RUNTIME_PATHS
        ):
            raise OSError("无法确认挂载读取器使用的解释器和系统库来自绑定的只读镜像。")
        return True

    def _mounted_fingerprint(self, path: PurePosixPath, deadline: float) -> str:
        # 固定绝对解释器、非仓库工作目录和隔离模式，不导入项目或用户 Python 包。
        # 动态加载器在 Python 解析 -I 之前启动，因此也清掉它的注入变量。
        options = ("--workdir", "/", "--env", "LD_PRELOAD=", "--env", "LD_LIBRARY_PATH=", "--env", "LD_AUDIT=",
                   "--env", "GLIBC_TUNABLES=", "--env", "GCONV_PATH=")
        for python in ("/usr/local/bin/python3", "/usr/bin/python3", "/opt/conda/bin/python3"):
            code, data = self._invoke(("exec", *options, self.target, python, "-I", "-B", "-S", "-c",
                                       _READ_MOUNTED_FILE, str(path), str(_FILE_LIMIT)),
                                      limit=_FILE_LIMIT, deadline=deadline)
            if code == 0:
                return hashlib.sha256(data).hexdigest()
            if code not in (126, 127):
                break
        raise OSError("运行中容器内无法独立读取配置的挂载文件。")

    def _directory(self, path: PurePosixPath, deadline: float) -> None:
        _, raw = self._invoke(("cp", f"{self.target}:{path}", "-"), limit=512, deadline=deadline, prefix=True)
        info = tarfile.TarInfo.frombuf(raw, "utf-8", "strict")
        if not info.isdir() or info.name.rstrip("/") != path.name:
            raise OSError("远端目录包含链接或无法独立核实。")

    def fingerprint(self, source: RemoteSource) -> str:
        deadline = time.monotonic() + 10
        path = PurePosixPath(source.root) / source.path
        if self._mounted(path, deadline):
            return self._mounted_fingerprint(path, deadline)
        # 不跟随最后一级链接；父路径也逐级核对 Docker 引擎提供的归档头。
        for parent in reversed(path.parents):
            if parent != PurePosixPath("/"):
                self._directory(parent, deadline)
        code, raw = self._invoke(("cp", f"{self.target}:{path}", "-"), limit=_FILE_LIMIT + 16384, deadline=deadline)
        if code:
            raise OSError("无法从绑定容器读取来源。")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            entry = archive.next()
            if (entry is None or entry.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}
                    or entry.name != path.name or entry.size > _FILE_LIMIT or entry.sparse is not None):
                raise OSError("远端来源必须是大小受限的单个普通文件。")
            content = archive.extractfile(entry)
            if content is None:
                raise OSError("远端来源缺少文件内容。")
            with content:
                data = content.read(_FILE_LIMIT + 1)
            if len(data) != entry.size or archive.next() is not None:
                raise OSError("远端来源归档的成员或长度无效。")
        return hashlib.sha256(data).hexdigest()

    def execute(self, source: RemoteSource, argv: tuple[str, ...]) -> tuple[int, str]:
        code, raw = self._invoke(("exec", "--workdir", source.root, self.target, *argv),
                                 limit=_OUTPUT_LIMIT, deadline=time.monotonic() + 60, errors=True)
        if code < 0 or code in (125, 126, 127):
            raise OSError("Docker 未确认检查程序正常启动并结束。")
        return code, raw.decode("utf-8", "replace")


class RemoteChecks:
    def __init__(self, workspace: Path, checks: dict[str, tuple[RemoteSource, tuple[str, ...]]],
                 backend: _Docker, navigation_targets: frozenset[str] = frozenset()) -> None:
        self.workspace = workspace
        self._checks = checks
        self._backend = backend
        self._navigation_targets = navigation_targets

    @classmethod
    def load(cls, path: Path, workspace: Path) -> RemoteChecks:
        """只由操作者指定的清单绑定实际工作区；模型只能选择已加载的名称。"""
        try:
            if not path.is_absolute() or not path.is_file():
                raise ValueError("远端检查清单必须是绝对文件路径。")
            with path.open("rb") as stream:
                raw = stream.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError("远端检查清单过大。")
            cfg = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object)
            if not isinstance(cfg, dict) or set(cfg) - {"navigation_targets"} != {
                    "workspace", "backend", "context", "target", "root", "checks"}:
                raise ValueError("远端检查清单字段无效。")
            targets = cfg.get("navigation_targets", [])
            if (not isinstance(targets, list) or len(targets) > 128 or
                    any(not isinstance(t, str) or not _DIGEST.fullmatch(t) for t in targets)):
                raise ValueError("导航来源必须是显式绑定的完整容器 ID。")
            workspace = workspace.resolve(strict=True)
            configured = Path(cfg["workspace"])
            if (not configured.is_absolute() or not workspace.is_dir()
                    or configured.resolve(strict=True) != workspace or cfg["backend"] != "docker"):
                raise ValueError("远端检查未绑定当前工作区或后端。")
            context, target = cfg["context"], cfg["target"]
            if not _NAME.fullmatch(context) or not _DIGEST.fullmatch(target):
                raise ValueError("远端检查必须绑定命名上下文和完整容器 ID。")
            root = _path(cfg["root"], absolute=True)
            definitions = cfg["checks"]
            if not isinstance(definitions, dict) or not 1 <= len(definitions) <= 32:
                raise ValueError("远端检查清单需要 1 至 32 个具名检查。")
            checks = {}
            for name, spec in definitions.items():
                if not _NAME.fullmatch(name) or not isinstance(spec, dict) or set(spec) != {"argv", "source"}:
                    raise ValueError("检查名称或定义无效。")
                argv = spec["argv"]
                if (not isinstance(argv, list) or not 1 <= len(argv) <= 64 or
                        any(not isinstance(a, str) or len(a) > 2048 or "\x00" in a for a in argv)
                        or not argv[0] or argv[0].startswith("-")):
                    raise ValueError("远端检查的 argv 无效。")
                source = RemoteSource("docker", context, target, root, _path(spec["source"], absolute=False))
                checks[name] = (source, tuple(argv))
            return cls(workspace, checks, _Docker(context, target, workspace), frozenset(targets))
        except (OSError, TypeError, RuntimeError, UnicodeError) as exc:
            raise ValueError("无法加载或核对远端检查配置。") from exc

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._checks)

    def run(self, name: str) -> RemoteReceipt:
        if name not in self._checks:
            raise ValueError("未绑定此远端检查。")
        origin, command = self._checks[name]
        before = after = output = ""
        code = None
        try:
            before = self._backend.fingerprint(origin)
            code, output = self._backend.execute(origin, command)
            after = self._backend.fingerprint(origin)
        except (OSError, tarfile.TarError, ValueError) as exc:
            code = None
            output = f"{output}\n远端检查无法核实（{type(exc).__name__}）。".lstrip()
        return RemoteReceipt(name, origin, before, after, code, output, command)

    def current_fingerprint(self, origin: RemoteSource) -> str | None:
        if not any(bound == origin for bound, _ in self._checks.values()):
            return None
        try:
            return self._backend.fingerprint(origin)
        except (OSError, tarfile.TarError, ValueError):
            return None

    def navigation_fingerprint(self, origin: RemoteSource) -> str | None:
        """Only a path hint may use a caller-authorized successor of the same remote repository."""
        for bound, _ in self._checks.values():
            if (origin == bound or origin.target in self._navigation_targets
                    and (origin.backend, origin.context, origin.root, origin.path)
                    == (bound.backend, bound.context, bound.root, bound.path)):
                return self.current_fingerprint(bound)
        return None

    def status(self, origin: RemoteSource, version: str) -> str:
        if not _DIGEST.fullmatch(version):
            return _UNKNOWN
        return fingerprint_status(version, self.current_fingerprint(origin))
