"""Navigation evidence uses only successful, workspace-bound tool actions."""
from __future__ import annotations

import ast
import configparser
import hashlib
import json
import re
import shlex
import stat
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .hash import contentHash

PATH_KINDS = frozenset({"path_clue", "test_clue"})
CLUE_KINDS = PATH_KINDS | {"command_clue"}
_SYMBOL = re.compile(r"^\d+\t\s*(?:(?:async|export|public|private|static)\s+)*(?:def|class|function|interface|struct|enum|fn|func)\s+([A-Za-z_]\w{1,79})\b")


def command_payload(cwd: str, argv: Sequence[str]) -> str:
    return json.dumps({"cwd": cwd, "argv": list(argv)}, ensure_ascii=False, separators=(",", ":"))


def command_parts(payload: str) -> tuple[str, tuple[str, ...]] | None:
    try:
        spec = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(spec, dict) or set(spec) != {"cwd", "argv"}:
        return None
    cwd, argv = spec["cwd"], spec["argv"]
    if not isinstance(cwd, str) or not cwd or not isinstance(argv, list) or not argv:
        return None
    if not all(isinstance(arg, str) and arg and not any(ord(ch) < 32 for ch in arg) for arg in argv):
        return None
    return cwd, tuple(argv)


def command_key(cwd: str, argv: Sequence[str]) -> str:
    return "command:" + command_payload(cwd, argv)


def test_path(path: str) -> bool:
    file = PurePosixPath(path.casefold())
    return (any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in file.parts[:-1])
            or file.name.startswith(("test_", "test-", "spec_"))
            or file.stem.endswith(("_test", ".test", "_spec", ".spec", "test", "tests")))


def local_file(workspace: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(workspace)
        if (not relative.parts or any(p.casefold() in {".git", ".ruocun"} or p == ".." for p in relative.parts)
                or path.name.casefold().startswith(".env") or path != path.resolve(strict=True)):
            return False
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, ValueError, RuntimeError):
        return False


@dataclass(frozen=True, slots=True)
class ReadReceipt:
    workspace: str
    path: str
    fingerprint: str
    symbols: tuple[str, ...] = ()

    @classmethod
    def from_read(cls, workspace: str, absolute: str, raw: str, shown: Sequence[str]) -> ReadReceipt | None:
        root, actual = Path(workspace).resolve(), Path(absolute)
        if not local_file(root, actual):
            return None
        names = dict.fromkeys(m[1] for line in shown if (m := _SYMBOL.match(line)))
        return cls(str(root), actual.relative_to(root).as_posix(), contentHash(raw), tuple(names)[:24])


_CONFIGS = ("pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "pytest.toml", ".pytest.toml")
_PYTEST_FLAGS = frozenset({"-v", "-vv", "-q", "-qq", "-s", "-x", "-ra", "--disable-warnings", "--no-header"})


def _pytest_settings(config: Path, data: bytes) -> dict[str, object]:
    text = data.decode("utf-8-sig")
    if config.suffix == ".toml":
        settings = tomllib.loads(text)
        if config.name == "pyproject.toml":
            pytest = settings.get("tool", {}).get("pytest", {})
            if "ini_options" in pytest:
                if len(pytest) != 1:
                    raise ValueError("ambiguous pytest configuration")
                pytest = pytest["ini_options"]
        else:
            pytest = settings.get("pytest", {})
        if not isinstance(pytest, dict):
            raise ValueError("invalid pytest configuration")
        return pytest
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    section = "tool:pytest" if config.name == "setup.cfg" else "pytest"
    return dict(parser[section]) if parser.has_section(section) else {}


def _execution_options(value: object) -> bool:
    parts = shlex.split(value) if isinstance(value, str) else value
    return isinstance(parts, list) and all(isinstance(arg, str) and arg in _PYTEST_FLAGS for arg in parts)


def _configured_tests(workspace: Path, base: Path, readable: Callable[[str], bool] | None) -> set[Path]:
    """Only traverse conventional test directories explicitly selected by the local pytest configuration."""
    configs = [base / name for name in _CONFIGS if (base / name).exists()]
    if len(configs) != 1:
        return set()
    config = configs[0]
    if not local_file(workspace, config) or readable is not None and not readable(str(config)):
        return set()
    with config.open("rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        return set()
    settings = _pytest_settings(config, data)
    if not set(settings) <= {"testpaths", "addopts"}:
        return set()
    roots = settings.get("testpaths", [])
    if isinstance(roots, str):
        roots = roots.split()
    if not isinstance(roots, list):
        return set()
    if not roots or len(roots) > 4 or any(p not in ("test", "tests") for p in roots):
        return set()
    directories = [base / name for name in roots]
    files: set[Path] = set()
    scanned = 0
    while directories:
        directory = directories.pop()
        if directory.resolve(strict=True) != directory or (directory != workspace and workspace not in directory.parents):
            return set()
        for candidate in directory.iterdir():
            scanned += 1
            if scanned > 192 or candidate.is_symlink():
                return set()
            if candidate.name in {"__pycache__", ".pytest_cache"}:
                continue
            if candidate.is_dir():
                if candidate.name.startswith(".") or candidate.resolve(strict=True) != candidate:
                    return set()
                directories.append(candidate)
            elif candidate.suffix == ".py":
                files.add(candidate)
                if len(files) > 24:
                    return set()
    return files


def _imported_files(
    path: Path, data: bytes, workspace: Path, roots: set[Path], probed: set[Path],
) -> set[Path]:
    """Follow ordinary local imports, including package initializers. Never import or execute project code."""
    found: set[Path] = set()
    for node in ast.walk(ast.parse(data, filename=str(path))):
        if isinstance(node, ast.Name) and node.id in {"__import__", "exec", "eval", "pytest_plugins"}:
            raise ValueError("dynamic test dependencies")
        if isinstance(node, ast.Attribute) and node.attr in {"import_module", "exec_module", "spec_from_file_location"}:
            raise ValueError("dynamic test dependencies")
        if isinstance(node, ast.Attribute) and node.attr == "path" and isinstance(node.value, ast.Name) and node.value.id == "sys":
            raise ValueError("custom Python import path")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [item.name.split(".")[0] for item in node.names]
            if isinstance(node, ast.ImportFrom):
                names.append((node.module or "").split(".")[0])
            if any(name in {"*", "importlib", "runpy", "__import__"} for name in names):
                raise ValueError("indirect test imports")
        search = roots
        if isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            modules = [prefix] if prefix else []
            modules.extend((prefix + "." if prefix else "") + item.name for item in node.names)
            if node.level:
                folder = path.parent
                for _ in range(node.level - 1):
                    folder = folder.parent
                if folder != workspace and workspace not in folder.parents:
                    raise ValueError("relative import outside the workspace")
                search = {folder}
        else:
            continue
        for root in search:
            for module in modules:
                current = root
                for part in module.split("."):
                    current = current / part
                    for candidate in (current.with_suffix(".py"), current / "__init__.py"):
                        if candidate in probed:
                            continue
                        if len(probed) >= 1024:
                            raise ValueError("test import budget exceeded")
                        probed.add(candidate)
                        if candidate.is_file():
                            found.add(candidate)
    return found


def test_definition_fingerprint(
    workspace: Path, cwd: str, argv: Sequence[str], *, source: str = "", pytest_addopts: str = "",
    readable: Callable[[str], bool] | None = None,
) -> str:
    """Bind the selected tests, adjacent Python helpers and ancestor runner configuration within a fixed budget."""
    if not argv:
        return ""
    program = Path(argv[0]).stem.casefold() if argv[0].lower().endswith(".exe") else Path(argv[0]).name.casefold()
    pytest = program in {"pytest", "py.test"}
    args = list(argv[1:])
    if program in {"py", "python", "python3", "python3.11"}:
        while args and args[0] in {"-B", "-I", "-u"}:
            args.pop(0)
        if args[:2] in (["-m", "pytest"], ["-m", "unittest"]):
            pytest = args[1] == "pytest"
            args = args[2:]
        elif len(args) != 1:
            return ""
    elif program not in {"pytest", "py.test"}:
        return ""
    targets: set[Path] = set()
    base = workspace / cwd
    for arg in args:
        if arg in _PYTEST_FLAGS or arg == "-b" and not pytest:
            continue
        name = arg.partition("::")[0]
        if not name.endswith(".py") or arg.startswith("-"):
            return ""
        targets.add(base / name)
    try:
        if pytest and not _execution_options(pytest_addopts):
            return ""
        if not targets and pytest:
            targets = _configured_tests(workspace, base, readable)
        if not targets or len(targets) > 24 or any(not local_file(workspace, p) for p in targets):
            return ""
        if source and workspace / source in targets:
            return ""
        files = set(targets)
        # Pytest and directly executed scripts can import helpers next to the test or from the invocation root.
        scanned = 0
        for directory in {base, *(p.parent for p in targets)}:
            for candidate in directory.iterdir():
                scanned += 1
                if scanned > 192:
                    return ""
                if candidate.suffix.casefold() == ".py" and candidate != workspace / source:
                    files.add(candidate)
        import_roots = {workspace, workspace / "src", base, *(p.parent for p in targets)}
        configs = ("conftest.py", *_CONFIGS)
        for folder in {base, *(p.parent for p in targets)}:
            while folder == workspace or workspace in folder.parents:
                files.update(folder / name for name in configs if (folder / name).exists())
                if folder == workspace:
                    break
                folder = folder.parent
        total = 0
        digests: dict[Path, bytes] = {}
        probed: set[Path] = set()
        while files:
            if len(digests) + len(files) > 40:
                return ""
            path = files.pop()
            if (not local_file(workspace, path) or readable is not None and not readable(str(path))):
                return ""
            with path.open("rb") as stream:
                data = stream.read(256 * 1024 + 1)
            total += len(data)
            if len(data) > 256 * 1024 or total > 1024 * 1024:
                return ""
            if pytest and path.name in _CONFIGS:
                settings = _pytest_settings(path, data)
                if settings.get("pythonpath") or not _execution_options(settings.get("addopts", "")):
                    return ""
            digests[path] = hashlib.sha256(data).digest()
            if path.suffix == ".py":
                imported = _imported_files(path, data, workspace, import_roots, probed)
                files.update(p for p in imported if p != workspace / source and p not in digests)
        checksum = hashlib.sha256()
        for path, digest in sorted(digests.items()):
            checksum.update(path.relative_to(workspace).as_posix().encode() + b"\0" + digest)
        if pytest:
            checksum.update(b"\0pytest options\0" + pytest_addopts.encode())
            # An outer configuration or conftest is beyond this workspace's read authority.
            if any((parent / name).is_file() for parent in workspace.parents for name in configs):
                return ""
        return checksum.hexdigest()
    except (OSError, SyntaxError, ValueError, TypeError, RuntimeError, configparser.Error, AttributeError):
        return ""
