"""会话诊断的分项开关和 JSONL 写入。缓存文件另用原生换行及 ASCII 转义。"""

import json
import os
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Literal

from .config.compat import resolve_env

encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode


def timestamp_ms() -> int:
    return time.time_ns() // 1_000_000


def audit_file(session: str | Path, env: Mapping[str, str] | None,
               category: Literal["memory", "skill", "tool", "perm", "cache"]) -> Path | None:
    values = os.environ if env is None else env
    specific = resolve_env(category.upper() + "_AUDIT", values)
    if specific == "0" or (specific != "1" and resolve_env("AUDIT", values) == "0"):
        return None
    directory = Path(session)
    if category != "perm":  # 权限审计在每次实际裁决时创建目录。
        with suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
    return directory / ("cache.jsonl" if category == "cache" else category + "-trace.jsonl")


def append_trace(file: Path, event: Mapping[str, object], *, create_parent: bool = False) -> None:
    with suppress(OSError):
        if create_parent:
            file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("ab") as trace:
            trace.write((encode(event) + "\n").encode("utf-8", "backslashreplace"))
