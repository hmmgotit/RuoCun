"""把结构化测试动作转换为可审批的 Shell 命令，保留真实测试进程的回执。"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .schema import objectSchema, parseSchema

TEST_ACTION_SCHEMA = objectSchema({
    "cwd": {"type": "string", "minLength": 1, "maxLength": 512,
            "description": "项目内的相对工作目录，根目录填 ."},
    "argv": {"type": "array", "minItems": 1, "maxItems": 100,
             "items": {"type": "string", "minLength": 1, "maxLength": 1024},
             "description": "直接执行的测试程序和参数，各占一项。"},
    "source": {"type": "string", "minLength": 1, "maxLength": 512,
               "description": "可选，相关源文件相对于项目根的路径。"},
}, ["cwd", "argv"])


@dataclass(frozen=True)
class TestReceipt:
    workspace: str
    cwd: str
    argv: tuple[str, ...]
    source: str
    before: str
    after: str
    exit_code: int | None
    check_hash: str = ""
    observed_condition: str = ""


def relative_name(value: str) -> str:
    path = PurePosixPath(value.replace("\\", "/"))
    if (path.is_absolute() or PureWindowsPath(value).drive or ".." in path.parts
            or any(ord(char) < 32 for char in value)):
        raise ValueError("测试动作使用工作区内的相对路径。")
    return path.as_posix()


def test_directory(root: Path, relative: str) -> Path:
    base = root.resolve(strict=True)
    target = base / relative_name(relative)
    if target.resolve(strict=True) != target or not target.is_dir():
        raise ValueError("测试目录已移动、包含链接或不是现有项目目录。")
    return target


def test_command_args(args: dict[str, Any]) -> dict[str, Any]:
    """审批、钩子和执行器看到同一个直接命令。旧式 Bash 调用按原样传递。"""
    test = parseSchema(TEST_ACTION_SCHEMA, args["test"])
    if set(args) - {"test", "command", "description", "timeout_ms"}:
        raise ValueError("结构化测试只支持前台原生执行、说明和时限。")
    relative_name(test["cwd"])
    if "source" in test:
        relative_name(test["source"])
    argv = test["argv"]
    # cmd 扩展变量及控制符不遵守单纯的 argv 引号规则，拒绝不能保真表示的参数。
    if any(any(ord(ch) < 32 for ch in arg) for arg in argv):
        raise ValueError("测试参数包含控制字符。")
    if os.name == "nt" and any(re.search(r'[%!^&|<>()"]', arg) for arg in argv):
        raise ValueError("该测试参数无法由原生 cmd 保真传递。")
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    from ..agent.controlled_learning import _validation_command
    if not _validation_command(command):
        raise ValueError("请指定一个可识别的直接测试或项目检查命令。")
    if "command" in args and args["command"] != command:
        raise ValueError("结构化测试与命令文本不一致。")
    return {**args, "command": command}


def test_fingerprints(root: Path, test: dict[str, Any] | None,
                      may_read: Callable[[str], bool] | None, *, pytest_addopts: str) -> tuple[str, str]:
    from ..agent.controlled_learning import MAX_SOURCE_BYTES, _relative_source
    from ..memory.hash import contentHash
    if not test or may_read is None or not test.get("source"):
        return "", ""
    name = relative_name(test["source"])
    if not may_read(name) or _relative_source(root, name) is None:
        return "", ""
    try:
        with (root / name).open("rb") as stream:
            raw = stream.read(MAX_SOURCE_BYTES + 1)
    except OSError:
        return "", ""
    if len(raw) > MAX_SOURCE_BYTES:
        return "", ""
    from ..memory.project_clues import test_definition_fingerprint
    checks = test_definition_fingerprint(root, test["cwd"], test["argv"], source=name, pytest_addopts=pytest_addopts,
                                         readable=lambda path: may_read(Path(path).relative_to(root).as_posix()))
    return contentHash(raw.decode("utf-8", errors="replace")), checks
