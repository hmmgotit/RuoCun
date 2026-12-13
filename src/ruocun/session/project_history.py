"""在已验证的会话只读事务中，选择当前项目、当前会话的主执行范围。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal, overload

from . import archive
from .contract import RuntimeRecord
from .durable_store import (
    _pinned_database,
    _read_meta,
    _validate_current_schema,
    _validated_checkpoint,
    _verify_private_database_files,
    assert_runtime_gate,
)
from .inputs import Content, originalInput
from .log import _session_path


@overload
def project_history(
    base: Path, cwd: Path, session_id: str, runtime: RuntimeRecord, *,
    since_ms: int | None, until_ms: int | None,
) -> tuple[list[dict[str, Any]], set[str]] | None: ...


@overload
def project_history(
    base: Path, cwd: Path, session_id: str, runtime: RuntimeRecord, *,
    since_ms: int | None, until_ms: int | None, text_inputs: Literal[True], after_seq: int = 0,
    reject_unbound: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Content]] | None: ...


def project_history(
    base: Path, cwd: Path, session_id: str, runtime: RuntimeRecord, *,
    since_ms: int | None, until_ms: int | None, text_inputs: bool = False, after_seq: int = 0,
    reject_unbound: bool = False,
) -> tuple[list[dict[str, Any]], set[str] | dict[str, Content]] | None:
    """返回此事务中指定的原始事件和真实已消费输入。忽略从父会话继承的记录。"""
    directory = _session_path(base, session_id)
    if directory is None or not (directory / "session.db").is_file():
        return None
    assert_runtime_gate(runtime)
    with _pinned_database(directory) as con:
        con.execute("BEGIN")
        _validate_current_schema(con, "补录会话的版本不受支持。")
        checkpoint, _ = _validated_checkpoint(con)
        identity = _read_meta(con, "identity")
        if (not isinstance(identity, dict) or not isinstance(identity.get("canonical_cwd"), str)
                or checkpoint["session_id"] != session_id
                or os.path.normcase(identity["canonical_cwd"]) != os.path.normcase(str(cwd.resolve()))):
            return None
        if text_inputs:
            recorded = identity.get("workspace_directory")
            workspace = cwd.stat()
            if (recorded is None and reject_unbound) or (
                recorded is not None and recorded != [workspace.st_dev, workspace.st_ino]
            ):
                return None
        originals = {item["input_id"]: originalInput(item["payload"]) for item in checkpoint["accepted_inputs"]
                     if item.get("state") == "consumed"}
        by_digest = {archive.digest(original): original for original in originals.values()}
        inputs = by_digest if text_inputs else set(by_digest)
        state = archive.manifest(con, session_id)["scopes"].get("main", {})
        index = [item for item in state.get("index", ()) if item.get("kind") == "raw"
                 and item.get("origin_scope") == "main" and item.get("origin_session") == session_id
                 and item.get("version") == 1]
        selected = {i for i, item in enumerate(index)
                    if item["raw_seq"] > after_seq and (since_ms is None or item["created_at"] >= since_ms)
                    and (until_ms is None or item["created_at"] < until_ms)}
        if not selected:
            return [], inputs
        first = min(selected)
        def read(i: int) -> dict[str, Any]:
            row = archive.record(con, "main", index[i]["id"], sources=False)
            message = row["message"]
            if text_inputs and message.get("role") == "user":
                content = message.get("content")
                input_id = message.get("ruocun_input_id")
                original = originals.get(input_id) if isinstance(input_id, str) else by_digest.get(archive.digest(content))
                if original is not None:
                    row["original"] = original
            return {**row, "selected": i in selected}

        # 起点可能落在工具结果上。仅向前取到本轮真实用户输入，作配对依据。
        records = []
        for i in range(first - 1, -1, -1):
            row = read(i)
            records.append(row)
            message = row["message"]
            if message.get("role") == "user" and ("original" in row if text_inputs else
                                                  archive.digest(message.get("content")) in inputs):
                break
        records.reverse()
        for i in range(first, max(selected) + 1):
            records.append(read(i))
        _verify_private_database_files(directory)
        return records, inputs
