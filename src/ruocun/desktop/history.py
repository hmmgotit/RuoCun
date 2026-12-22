"""按已选工作区预览主会话原文。此入口不接管会话，不加载账户或执行项目代码。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..agent.deck_messages import messagePage
from ..agent.worktree import GitCommand
from ..session import archive
from ..session.checkpoint import _plain
from ..session.contract import AcceptedInput
from ..session.durable_store import (
    _decode_owner,
    _decode_tool_record,
    _pinned_database,
    _validate_current_schema,
    _validated_checkpoint,
    _verify_private_database_files,
    assert_runtime_gate,
)
from ..session.log import _session_path
from ..session.process_identity import RealIdentityProvider
from ..session.runtime import verify_controlled_runtime
from ..session.sqlite_port import _read_meta
from .changes import root_identity
from .preview import HistoryProjection, redact

if TYPE_CHECKING:
    import sqlite3


def _branch(cwd: Path) -> str:
    try:
        if not _plain((cwd / ".git").lstat()):
            return ""
        return redact(GitCommand(isolated=True, timeout=2).read(cwd, "symbolic-ref", "--short", "HEAD"))[:250]
    except (ValueError, OSError):
        return ""


async def _projection(con: sqlite3.Connection, user: Path, cwd: Path, directory: Path,
                      saved: dict[str, Any]) -> HistoryProjection:
    """复用引擎的规则来源、优先顺序和项目审核算法，预览不修改审批记录。"""
    from ..config.compat import DEFAULT_COMPATIBILITY
    from ..config.trust import shouldTrustProject
    from ..permissions.runtime import createPermissionRuntime
    from ..permissions.settings import emptyPermissions
    from ..session.session import Session

    async def decline(_: str) -> str:
        return "n"

    accepted = [AcceptedInput(**item) for item in saved["accepted_inputs"]]
    try:
        if await shouldTrustProject(cwd, userRoot=user, environ={}):
            permissions = await createPermissionRuntime(
                cwd, user, DEFAULT_COMPATIBILITY, Session("", ""), emptyPermissions(), decline,
                interactive=False, env={"ProgramData": os.environ.get("ProgramData", "")},
                projectTrusted=True, preview=True,
            )
            permissions.bindTaskRecovery(directory, accepted)
            records = (_decode_tool_record(json.loads(raw)) for (raw,) in
                       con.execute("SELECT json FROM tools WHERE scope=?", ("main",)))
            return HistoryProjection(cwd, lambda path: permissions.mayReadForRecovery(path.as_posix()), accepted, records)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        pass
    return HistoryProjection(cwd, lambda _: False, accepted, ())


def _messages(con: sqlite3.Connection, directory: Path, cwd: Path, user: Path, saved: dict[str, Any],
              latest: dict[int, dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    import asyncio

    projection = asyncio.run(_projection(con, user, cwd, directory, saved))
    rows: list[dict[str, Any]] = []
    # 先从尾部按归档原始顺序选择一段，避免为了一个页面展开整个会话的工具输出。
    tail: list[dict[str, Any]] = []
    size = 0
    for seq in sorted(latest, reverse=True):
        item = latest[seq]
        size += int(item.get("display_length", 0))
        if len(tail) >= 160 or (tail and size > 4_000_000):
            break
        tail.append(item)
    for item in reversed(tail):
        row = archive.record(con, "main", item["id"])
        if row["digest"] != item["digest"] or row["kind"] != "raw":
            raise ValueError
        message = row["message"]
        role = message.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        rows.append(message)
    page = messagePage(projection.project(rows), redact=redact, include_input_ids=True)
    return page["messages"], len(tail) < len(latest) or page["pagination"]["hasMore"]


def history(cwd: Path, session_id: str | None = None) -> dict[str, Any]:
    workspace = root_identity(cwd)
    user = Path.home() / ".ruocun"
    scope = hashlib.sha256(os.path.normcase(str(cwd)).encode()).hexdigest()[:20]
    base = user / "sessions" / scope
    sessions: list[dict[str, Any]] = []
    result: dict[str, Any] = {"sessions": sessions, "branch": _branch(cwd)}
    warnings: set[str] = set()
    if base.is_dir():
        if base.resolve(strict=True) != base:
            raise ValueError
        # 已有会话沿用引擎验证过的运行库，浏览时不负责解包或安装。
        runtime = verify_controlled_runtime(user / "runtime/sqlite-3.54.1/sqlite3.dll")
        assert_runtime_gate(runtime)
        import sqlite3

        for child in base.iterdir():
            try:
                directory = _session_path(base, child.name)
                if directory is None or not (directory / "session.db").is_file():
                    continue
                with _pinned_database(directory) as con:
                    con.execute("BEGIN")
                    _validate_current_schema(con)
                    saved, _ = _validated_checkpoint(con)
                    identity = _read_meta(con, "identity")
                    if (saved["session_id"] != child.name or Path(identity["canonical_cwd"]) != cwd
                            or identity.get("workspace_directory", list(workspace)) != list(workspace)):
                        raise ValueError
                    owner = _read_meta(con, "owner")
                    active = owner is not None and RealIdentityProvider().alive(_decode_owner(owner).identity)
                    title = saved.get("title") or saved.get("task_title") or "未命名会话"
                    stamp = _read_meta(con, "updated_at")
                    if not isinstance(stamp, (float, int)):
                        stamp = (directory / "session.db").stat().st_mtime_ns // 1_000_000
                    state = archive.manifest(con, child.name)["scopes"]["main"]
                    latest: dict[int, dict[str, Any]] = {}
                    for item in state["index"]:
                        if item["kind"] == "raw":
                            seq = item["raw_seq"]
                            if seq not in latest or item["version"] > latest[seq]["version"]:
                                latest[seq] = item
                    if child.name == session_id:
                        messages, trimmed = _messages(con, directory, cwd, user, saved, latest)
                        if trimmed:
                            warnings.add("仅展示最近一页原文，完整记录可在终端查看。")
                        if state.get("legacy_gap"):
                            warnings.add("早期会话只保留了部分原文。")
                    _verify_private_database_files(directory)
                    if child.name == session_id:
                        result["messages"] = messages
                    sessions.append({"id": child.name, "title": redact(title)[:180], "cwd": str(cwd),
                                     "updatedAt": int(stamp), "messageCount": len(latest), "ownerAlive": active})
            except (RuntimeError, sqlite3.Error, OSError, KeyError, TypeError, ValueError):
                if child.name == session_id:
                    raise
                warnings.add("部分会话版本、身份或归档无法核实，请在终端检查。")
    if session_id is not None and "messages" not in result:
        return {"error": "此项目找不到指定会话，请刷新列表后重试。"}
    if workspace != root_identity(cwd):
        raise ValueError
    if warnings:
        result["warning"] = " ".join(sorted(warnings))
    sessions.sort(key=lambda item: item["updatedAt"], reverse=True)
    return result


def main() -> None:
    try:
        if len(sys.argv) not in (2, 3):
            raise ValueError
        result = history(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) == 3 else None)
        print(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(",", ":")))
    except Exception:
        print(json.dumps({"error": "无法安全读取历史，请在终端核对项目目录、会话版本和归档完整性。"}))


if __name__ == "__main__":
    main()
