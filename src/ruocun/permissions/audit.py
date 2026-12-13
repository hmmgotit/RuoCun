"""把工作区权限判断追加到本地审计文件，记录失败时继续原审批流程。"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from ..config.compat import resolve_env
from ..trace import append_trace
from .secrets import redactSecrets


def auditDecision(workspaceRoot: str | Path, iso: str, entry: Mapping[str, str], env: Mapping[str, str] | None = None) -> None:
    if resolve_env("AUDIT", os.environ if env is None else env) == "0":
        return
    try:
        directory = Path(workspaceRoot) / ".ruocun"
        directory.mkdir(parents=True, exist_ok=True)
        row = {"t": iso, **{key: redactSecrets(value) for key, value in entry.items()}}
        append_trace(directory / "audit.log", row)
    except OSError:
        pass
