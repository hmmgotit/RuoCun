"""用会话 SQLite 实现 StoragePort，管理所有权、工具账本、检查点和后台事件。

每次写入都在事务内核对所有者及代次。前台和后台提交共享同一数据库，工具结果与相关事件一起提交，调用方据此判断哪些操作可以复用。
恢复时保留结果未知的调用。Shell 管理器先核实 runner 及其收据，再由本模块提交已确认的结果。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, fields, is_dataclass, replace
from pathlib import Path
from time import time_ns
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Concatenate,
    Iterator,
    Literal,
    ParamSpec,
    TypeGuard,
    TypeVar,
    Unpack,
    overload,
)

from ..platform.windows.durable_file import (
    PrivateDirectory,
    atomic_publish,
    local_path,
    verify_private_file,
)
from . import archive, sqlite_port
from .contract import (
    FORMAT,
    LEGACY_SESSION_USER_VERSION,
    PRODUCT,
    SHELL_LOG_FILES,
    STORAGE_VERSION,
    USER_VERSION,
    AcceptedInput,
    ArchiveImport,
    ArchiveOperation,
    ArchiveRewrite,
    Checkpoint,
    CheckpointOperation,
    CorruptDatabaseError,
    DbOwner,
    FileMergeIntent,
    IdentityProvider,
    Intent,
    MissingCheckpointError,
    OutboxEvent,
    OwnerConflictError,
    OwnerFencedError,
    ProcessIdentity,
    RecoveryAttempt,
    RecoveryDecision,
    RecoveryReceipt,
    RecoveryView,
    RunRecord,
    RunRef,
    RuntimeGateError,
    RuntimeRecord,
    StoreError,
    ToolRecord,
    ToolRef,
    ToolResult,
    UnknownOutcomeBlockedError,
    VersionRejectError,
    _ArchiveOptions,
    _checkpoint_id,
    _json_bytes,
    archive_request_digest,
    checkpoint_request_digest,
    task_inbox_messages,
)
from .messages import isValidToolResult
from .process_identity import RealIdentityProvider
from .sqlite_port import configure_connection, connect_database, transaction

if TYPE_CHECKING:
    import sqlite3

_T = TypeVar("_T")
_P = ParamSpec("_P")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    json TEXT NOT NULL,
    delivered INTEGER
);
CREATE TABLE IF NOT EXISTS tools (
    scope TEXT NOT NULL,
    id TEXT NOT NULL,
    json TEXT NOT NULL,
    PRIMARY KEY(scope, id)
);
CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkpoint_operations (
    id TEXT PRIMARY KEY,
    request_digest TEXT NOT NULL,
    revision INTEGER NOT NULL
);
"""

_TABLE_COLUMNS = {
    "meta": (("key", "TEXT", 0, 1), ("json", "TEXT", 1, 0)),
    "runs": (("id", "TEXT", 0, 1), ("json", "TEXT", 1, 0)),
    "events": (("seq", "INTEGER", 0, 1), ("id", "TEXT", 1, 0), ("json", "TEXT", 1, 0), ("delivered", "INTEGER", 0, 0)),
    "tools": (("scope", "TEXT", 1, 1), ("id", "TEXT", 1, 2), ("json", "TEXT", 1, 0)),
    "decisions": (("id", "TEXT", 0, 1), ("json", "TEXT", 1, 0)),
    "checkpoint_operations": (("id", "TEXT", 0, 1), ("request_digest", "TEXT", 1, 0), ("revision", "INTEGER", 1, 0)),
}


def _table_names(con: "sqlite3.Connection") -> set[str]:
    return {str(name) for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}


def _validate_schema(con: "sqlite3.Connection") -> None:
    if _table_names(con) != _TABLE_COLUMNS.keys():
        raise CorruptDatabaseError("会话数据库表结构不完整或未经版本迁移。")
    for name, expected in _TABLE_COLUMNS.items():
        actual = tuple((row[1], row[2], row[3], row[5]) for row in con.execute(f"PRAGMA table_info({name})"))
        if actual != expected:
            raise CorruptDatabaseError("会话数据库列结构不符。")
    if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise CorruptDatabaseError("会话数据库完整性校验失败。")


def _validate_current_schema(con: "sqlite3.Connection", version_error: str | None = None) -> None:
    version = int(con.execute("PRAGMA user_version").fetchone()[0])
    if version != USER_VERSION:
        raise VersionRejectError(version_error or f"会话版本不兼容（{version}），未修改原数据。")
    _validate_schema(con)


def _compatible_identity(identity: object) -> TypeGuard[dict[str, Any]]:
    return (isinstance(identity, dict) and identity.get("product") == PRODUCT
            and identity.get("format") == FORMAT and identity.get("storage_version") == STORAGE_VERSION)


def _validated_checkpoint(con: "sqlite3.Connection") -> tuple[dict[str, Any], bool]:
    if _read_meta(con, "pruned") is not None:
        raise VersionRejectError("会话已封存清理，拒绝恢复或重新取得执行权。")
    identity = _read_meta(con, "identity")
    if isinstance(identity, dict) and identity.get("storage_version") == 1:
        raise VersionRejectError("旧会话需要显式离线备份升级；请停止旧进程后使用 --upgrade-session。")
    if not _compatible_identity(identity):
        raise VersionRejectError("会话产品/数据身份不符，拒绝接管。")
    raw = _read_meta(con, "checkpoint")
    if not isinstance(raw, dict):
        raise MissingCheckpointError("会话缺少可信检查点，不能恢复为空会话。")
    checkpoint = _decode_checkpoint(raw)
    revision = _read_meta(con, "revision")
    if (
        checkpoint.session_id != identity.get("session_id")
        or not isinstance(revision, int) or isinstance(revision, bool)
        or checkpoint.revision != revision or revision < 1
    ):
        raise CorruptDatabaseError("检查点身份或 revision 与权威记录不一致。")
    # 逐表完成校验，不能因已有未决项跳过后面的表。只保留结清标记，不让账本明细与归档叠加。
    tools_done = all(tool.state == "result_committed" for tool in _all_tools(con))
    runs_done = all(run.status in {"completed", "failed", "canceled"} for run in _all_runs(con))
    delivered = not _pending_events(con)
    archive.validate_projection(con, checkpoint.session_id, "main", list(checkpoint.messages))
    return raw, tools_done and runs_done and delivered


def _settled(checkpoint: dict[str, Any], work_done: bool) -> bool:
    return (checkpoint.get("background_state") == "closed"
            and not any(item.get("state") == "queued" for item in checkpoint.get("accepted_inputs", []))
            and work_done)


# ---------------------------------------------------------------------------
# 状态记录保存在 SQLite 的 JSON 列中，下面的助手负责编解码。
# ---------------------------------------------------------------------------
def _dumps(value: Any) -> str:
    return _json_bytes(value, sqlite=True).decode("utf-8")


_loads = json.loads
_read_meta = sqlite_port._read_meta


def _put_meta(con: "sqlite3.Connection", key: str, value: Any) -> None:
    con.execute(sqlite_port._UPSERT_META, (key, _dumps(value)))


def _is_current_input(raw: Any, input_id: str) -> bool:
    if not isinstance(raw, dict):
        return False
    checkpoint = _decode_checkpoint(raw)
    latest = next((entry for entry in reversed(checkpoint.accepted_inputs) if entry.state == "consumed"), None)
    return checkpoint.background_state == "running" and latest is not None and latest.input_id == input_id


def _recovery_attempt_key(input_id: str) -> str:
    return "foreground_recovery_attempt:" + input_id


def _decode_recovery_attempt(input_id: str, saved: Any) -> RecoveryAttempt:
    if isinstance(saved, dict) and type(saved.get("owner_epoch")) is int:
        if saved.get("state") == "claimed" and saved.get("summary") is None:
            return RecoveryAttempt(input_id, "claimed")
        if saved.get("state") == "finished" and isinstance(saved.get("summary"), str):
            return RecoveryAttempt(input_id, "finished", saved["summary"])
    raise CorruptDatabaseError("自动接续记录格式无效。")


def _record_decoder(model: type[_T], **converters: Callable[[Any], Any]) -> Callable[[dict[str, Any]], _T]:
    """按契约取列。只读取 contract 中的延迟注解，三种标量之外的类型须明确指定转换。"""
    assert is_dataclass(model)
    scalar: dict[object, Callable[[Any], Any]] = {"str": str, "int": int, "bool": bool}
    columns = [
        (column.name, converters.get(column.name) or scalar[column.type], column.default is None)
        for column in fields(model)
    ]

    def decode(data: dict[str, Any]) -> _T:
        values = []
        for name, convert, optional in columns:
            values.append(convert(data.get(name) if optional else data[name]))
        return model(*values)

    return decode


_decode_process_identity = _record_decoder(ProcessIdentity)
_decode_owner = _record_decoder(DbOwner, identity=lambda value: _decode_process_identity(dict(value)))
_decode_run_ref = _record_decoder(RunRef)
_decode_tool_ref = _record_decoder(ToolRef)


_intent = _record_decoder(
    Intent,
    tool_ref=lambda value: _decode_tool_ref(dict(value)),
    run_ref=lambda value: _decode_run_ref(dict(value)),
    parent_tool_ref=lambda value: _decode_tool_ref(value) if value is not None else None,
)


def _decode_intent(data: dict[str, Any] | None) -> Intent | None:
    return _intent(data) if data is not None else None


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _decode_file_merge_intent(data: Any) -> FileMergeIntent | None:
    if data is None:
        return None
    if (not isinstance(data, dict) or not isinstance(data.get("input_id"), str) or not data["input_id"]
            or type(data.get("owner_epoch")) is not int or data["owner_epoch"] < 1
            or not _is_sha256(data.get("observed_sha256")) or not _is_sha256(data.get("merged_sha256"))):
        raise CorruptDatabaseError("自动合并意图记录格式无效。")
    return FileMergeIntent(data["input_id"], data["owner_epoch"], data["observed_sha256"], data["merged_sha256"])


def _decode_tool_record(data: dict[str, Any]) -> ToolRecord:
    ref = _decode_tool_ref(dict(data["tool_ref"]))
    result = data.get("result")
    if result is not None and not isValidToolResult(result, ref.tool_call_id):
        raise CorruptDatabaseError("工具结果不是可配对的完整ToolMessage或文字。")
    return ToolRecord(
        tool_ref=ref,
        name=str(data["name"]),
        args=str(data["args"]),
        state=str(data["state"]),  # type: ignore[arg-type]
        result=result,
        intent=_decode_intent(data.get("intent")),
        decision_ref=data.get("decision_ref"),
        file_evidence=data.get("file_evidence"),
        file_observation=data.get("file_observation"),
        file_merge=_decode_file_merge_intent(data.get("file_merge")),
    )


_decode_run_record = _record_decoder(
    RunRecord, run_ref=lambda value: _decode_run_ref(dict(value)), kind=str, snapshot=dict,
)


def _decode_event(data: dict[str, Any], seq: int, delivered: int | None) -> OutboxEvent:
    return OutboxEvent(
        event_id=str(data["event_id"]),
        session_id=str(data["session_id"]),
        run_ref=_decode_run_ref(dict(data["run_ref"])),
        event_type=str(data["event_type"]),
        snapshot=dict(data["snapshot"]),
        owner_epoch=int(data["owner_epoch"]),
        seq=seq,
        delivered_revision=delivered,
    )



# 投递序号和确认版本由 events 表管理，不参与重放时的正文比较。
def _event_payload(event: OutboxEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "session_id": event.session_id,
        "run_ref": asdict(event.run_ref),
        "event_type": event.event_type,
        "snapshot": event.snapshot,
        "owner_epoch": event.owner_epoch,
    }


_decode_accepted_input = _record_decoder(
    AcceptedInput, attachment_refs=lambda values: tuple(map(str, values)), state=str,
)


def copy_background(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) else None


_decode_checkpoint = _record_decoder(
    Checkpoint,
    messages=lambda values: tuple(map(dict, values)),
    accepted_inputs=lambda values: tuple(map(_decode_accepted_input, map(dict, values))),
    pending_event_ids=lambda values: tuple(map(str, values)),
    usage=lambda value: {str(k): int(v) for k, v in dict(value).items()},
    background=copy_background,
    task_title=lambda value: value,
    reflection_state=copy_background,
)


# ---------------------------------------------------------------------------
# 表级助手使用调用方提供的连接，由外层控制事务的开始和提交。
# ---------------------------------------------------------------------------
def _read_checkpoint(con: sqlite3.Connection) -> Checkpoint | None:
    raw = _read_meta(con, "checkpoint")
    return _decode_checkpoint(raw) if isinstance(raw, dict) else None


def _next_revision(con: sqlite3.Connection, expected: int, conflict: str) -> int:
    current = int(_read_meta(con, "revision") or 0)
    if current != expected:
        raise StoreError(conflict)
    return current + 1


def _save_checkpoint(con: "sqlite3.Connection", checkpoint: Checkpoint, revision: int,
                     messages: tuple[dict[str, Any], ...]) -> None:
    # 调用方已在本事务内核验并归档消息。
    saved = checkpoint._payload()
    saved.update(messages=messages, revision=revision, delivered_revision=revision)
    _put_meta(con, "checkpoint", saved)
    _put_meta(con, "revision", revision)


def _checkpoint_receipt(con: "sqlite3.Connection", operation_id: str,
                        request_digest: str | None) -> CheckpointOperation | None:
    row = con.execute("SELECT request_digest, revision FROM checkpoint_operations WHERE id=?",
                      (operation_id,)).fetchone()
    if row is None:
        return None
    if request_digest is not None and request_digest != row[0]:
        raise StoreError("检查点操作 ID 内容冲突。")
    return CheckpointOperation(operation_id, str(row[0]), int(row[1]))


def _read_tool(con: "sqlite3.Connection", ref: ToolRef) -> ToolRecord | None:
    row = con.execute(
        "SELECT json FROM tools WHERE scope=? AND id=?",
        (ref.scope, ref.tool_call_id),
    ).fetchone()
    return _decode_tool_record(_loads(row[0])) if row else None


def _put_tool(con: "sqlite3.Connection", record: ToolRecord) -> None:
    con.execute(
        "INSERT INTO tools VALUES (?,?,?) "
        "ON CONFLICT(scope,id) DO UPDATE SET json=excluded.json",
        (record.tool_ref.scope, record.tool_ref.tool_call_id, _dumps(asdict(record))),
    )


def _put_run(con: "sqlite3.Connection", run: RunRecord) -> None:
    con.execute(
        "INSERT INTO runs VALUES (?,?) "
        "ON CONFLICT(id) DO UPDATE SET json=excluded.json",
        (run.run_ref.run_id, _dumps(asdict(run))),
    )


def _read_run(con: "sqlite3.Connection", run_ref: RunRef) -> RunRecord | None:
    row = con.execute("SELECT json FROM runs WHERE id=?", (run_ref.run_id,)).fetchone()
    return _decode_run_record(_loads(row[0])) if row else None


def _put_event(con: "sqlite3.Connection", event: OutboxEvent) -> OutboxEvent:
    payload = _event_payload(event)
    con.execute(
        "INSERT INTO events(id,json) VALUES (?,?) ON CONFLICT(id) DO NOTHING",
        (event.event_id, _dumps(payload)),
    )
    row = con.execute(
        "SELECT seq,json,delivered FROM events WHERE id=?", (event.event_id,)
    ).fetchone()
    if row is None:
        raise StoreError("事件写入后无法读回，停止发布成功。")
    stored = _loads(row[1])
    if stored != payload:
        raise StoreError("重试同 event ID 且内容不符，拒绝把旧快照覆盖新 run。")
    delivered = row[2]
    return _decode_event(
        stored, int(row[0]), int(delivered) if delivered is not None else None
    )


def _rows(con: "sqlite3.Connection", sql: str) -> Iterator[tuple[Any, ...]]:
    """保留 SQLite 读取错误优先于 JSON 解码的顺序。逐条释放原始正文，避免与完整账本叠加。"""
    rows = con.execute(sql).fetchall()
    rows.reverse()
    while rows:
        yield rows.pop()


def _all_tools(con: "sqlite3.Connection") -> list[ToolRecord]:
    return [_decode_tool_record(_loads(raw)) for (raw,) in _rows(con, "SELECT json FROM tools")]


def _references_shell_output(tool: ToolRecord, run_ref: RunRef) -> bool:
    """关联已提交的读日志工具与原任务，不依赖工具结果的展示格式。"""
    if tool.state != "result_committed" or tool.name not in {"BashOutput", "TaskWait"}:
        return False
    try:
        args = _loads(tool.args)
    except ValueError:
        return False
    if not isinstance(args, dict):
        return False
    if tool.name == "BashOutput":
        return args.get("id") == run_ref.run_id
    ids = args.get("ids")
    return isinstance(ids, list) and (run_ref.task_id in ids or run_ref.run_id in ids)


def _all_runs(con: "sqlite3.Connection") -> list[RunRecord]:
    return [_decode_run_record(_loads(raw)) for (raw,) in _rows(con, "SELECT json FROM runs ORDER BY rowid")]


def _matches_execution(execution: object, run: RunRecord) -> bool:
    return (isinstance(execution, dict) and execution.get("background") is True and execution.get("kind") == run.kind
            and execution.get("taskId") == run.run_ref.task_id and execution.get("runId") == run.run_ref.run_id
            and execution.get("status") == run.status)


def _verify_task_inbox(con: "sqlite3.Connection", owner: DbOwner, before: RunRecord | None, after: RunRecord) -> None:
    pending = before.snapshot.get("task_inbox", []) if before is not None else []
    incoming = after.snapshot.get("task_inbox", [])
    if pending == incoming:
        return
    if (before is None or before.run_ref != after.run_ref or before.kind != after.kind
            or after.kind not in {"agent", "fork"} or before.status != "running" or after.status != "running"
            or not isinstance(pending, list) or not isinstance(incoming, list)):
        raise StoreError("代理收件箱与当前运行身份或状态不匹配。")
    if not incoming and pending:
        from .recovery import repairToolPairs

        prior_messages = before.snapshot.get("messages")
        if (not isinstance(prior_messages, list)
                or repairToolPairs(prior_messages) != prior_messages
                or after.snapshot.get("messages") != [*prior_messages, *task_inbox_messages(pending)]):
            raise StoreError("未在已配对边界保存追加指令，不能清除收件箱。")
        return
    if len(incoming) != len(pending) + 1 or incoming[:-1] != pending or not isinstance(incoming[-1], dict):
        raise StoreError("代理收件箱只能按发送顺序追加。")
    entry = incoming[-1]
    sender = entry.get("sender")
    if (not isinstance(sender, dict) or set(sender) != {"scope", "tool_call_id"} or sender.get("scope") != "main"
            or not isinstance(sender.get("tool_call_id"), str) or any(item.get("sender") == sender for item in pending)):
        raise StoreError("追加指令缺少唯一父工具身份。")
    tool = _read_tool(con, _decode_tool_ref(sender))
    args = _loads(tool.intent.args) if tool is not None and tool.intent is not None else None
    if (tool is None or tool.intent is None or tool.name != "TaskSend" or tool.state != "started"
            or not tool.intent.side_effect or tool.intent.owner_epoch != owner.owner_epoch
            or not isinstance(args, dict) or args.get("id") != after.run_ref.task_id
            or not isinstance(entry.get("message"), str) or entry["message"] != args.get("message")
            or replace(before, snapshot={**before.snapshot, "task_inbox": incoming}) != after):
        raise StoreError("追加指令不匹配当前持久 TaskSend 授权。")


def _verify_task_send_resume(con: "sqlite3.Connection", owner: DbOwner, run: RunRecord, *, registering: bool) -> None:
    data = run.snapshot
    sender, old = data.get("task_send_ref"), data.get("resumed_from")
    if (run.kind != "agent" or not isinstance(sender, dict) or sender.get("scope") != "main"
            or not isinstance(sender.get("tool_call_id"), str) or not isinstance(old, dict)
            or old.get("task_id") != run.run_ref.task_id or not isinstance(old.get("run_id"), str)
            or old["run_id"] == run.run_ref.run_id):
        raise StoreError("TaskSend 恢复缺少当前工具与原运行身份。")
    tool_ref = _decode_tool_ref(sender)
    tool = _read_tool(con, tool_ref)
    source = _read_run(con, RunRef(old["task_id"], old["run_id"]))
    args = _loads(tool.intent.args) if tool is not None and tool.intent is not None else None
    tool_states = {"started", "result_committed"}
    if not registering and run.status == "unknown":
        tool_states.add("outcome_unknown")
    if (tool is None or tool.name != "TaskSend" or tool.intent is None or not tool.intent.side_effect
            or tool.intent.owner_epoch != owner.owner_epoch or tool.state not in tool_states
            or registering and tool.state != "started" or not isinstance(args, dict) or args.get("id") != run.run_ref.task_id
            or not isinstance(args.get("message"), str) or not args["message"] or source is None
            or asdict(source.run_ref) != old or source.kind != "agent" or source.status not in {"completed", "failed", "canceled"}
            or source.snapshot.get("handoff_to") is not None or source.snapshot.get("parent_tool_ref") != data.get("parent_tool_ref")):
        raise StoreError("TaskSend 当前授权与已结束的原代理不匹配。")
    if not registering:
        return
    from .recovery import repairToolPairs

    all_runs = _all_runs(con)
    latest = next((entry for entry in reversed(all_runs) if entry.run_ref.task_id == run.run_ref.task_id), None)
    if (latest != source or any(entry.status == "unknown" for entry in all_runs)
            or any(record.state != "result_committed" for record in _all_tools(con) if record.tool_ref != tool_ref)):
        raise StoreError("TaskSend 原运行已变化或仍有未决操作，禁止恢复。")
    before, after = source.snapshot.get("recovery_material"), data.get("recovery_material")
    if not isinstance(before, dict) or not isinstance(after, dict) or before.get("agentType") in {"explore", "plan"}:
        raise StoreError("TaskSend 原代理缺少可继续的材料。")
    messages = before.get("messages")
    stable = ("model", "agentType", "definitionVersion", "worktree", "worktreeIdentity", "workspaceRoot",
              "workspaceIdentity", "provider", "baseUrl", "permissions", "externalPolicy", "requestedMode",
              "budget", "turnLimit", "turnsRemaining", "reasoningEffort")
    if (not isinstance(messages, list) or not messages or repairToolPairs(messages) != messages
            or any(before.get(key) != after.get(key) for key in stable) or after.get("toolPolicy") != "background"
            or type(before.get("turnsRemaining")) is not int or before["turnsRemaining"] <= 0):
        raise StoreError("TaskSend 原消息、模型、路径、权限或轮次材料不匹配。")
    expected = [*messages, *task_inbox_messages(source.snapshot.get("task_inbox", [])), {"role": "user", "content": args["message"]}]
    if data.get("messages") != expected or after.get("messages") != expected:
        raise StoreError("TaskSend 只允许从已配对原转录追加本次指令。")


def _verify_foreground_handoff(con: "sqlite3.Connection", run: RunRecord, parent_ref: dict[str, Any], *,
                               registering: bool) -> RunRecord | None:
    data = run.snapshot
    source_ref = data.get("foreground_handoff")
    if (run.kind not in {"agent", "fork"} or not isinstance(source_ref, dict) or set(source_ref) != {"task_id", "run_id"}
            or not all(isinstance(value, str) and value for value in source_ref.values())):
        raise StoreError("转后台缺少可信前台代理身份。")
    expected = RunRef(source_ref["task_id"], source_ref["run_id"])
    source = _read_run(con, expected)
    if (source is None or source.run_ref != expected or source.kind != run.kind
            or source.run_ref.run_id == run.run_ref.run_id or source.run_ref.task_id == run.run_ref.task_id
            or source.snapshot.get("foreground") is not True or source.snapshot.get("handoff_allowed") is not True
            or source.snapshot.get("parent_tool_ref") != parent_ref):
        raise StoreError("转后台来源与同一父Agent的前台记录不匹配。")
    before = source.snapshot
    material = data.get("recovery_material")
    isolation, tree = before.get("isolation"), before.get("isolation_tree")
    if (isolation not in (None, "remote") or isolation != data.get("isolation") or tree != data.get("isolation_tree")
            or isolation == "remote" and (not isinstance(tree, dict) or tree.get("root") != before.get("cwd")
                    or not isinstance(tree.get("branch"), str) or not tree["branch"].startswith("ruocun-wt-"))
            or isolation is None and tree is not None):
        raise StoreError("转后台不得改变原代理的隔离工作树。")
    if run.kind == "fork" and (isolation is not None or not isinstance(material, dict)
            or not isinstance(before.get("forkToolDigest"), str) or material.get("toolRosterDigest") != before["forkToolDigest"]):
        raise StoreError("转后台必须使用 fork 的原精确工具目录。")
    if not registering:
        if source.status != "completed" or before.get("handoff_to") != asdict(run.run_ref):
            raise StoreError("后台代理缺少原前台交接收据。")
        return None
    from .recovery import repairToolPairs

    messages = before.get("messages")
    remaining = before.get("turnsRemaining")
    if (source.status != "running" or source.cancel_requested or "handoff_to" in before
            or not isinstance(messages, list) or not messages or not all(isinstance(message, dict) for message in messages)
            or messages != data.get("messages") or repairToolPairs(messages) != messages
            or not isinstance(material, dict) or material.get("messages") != messages
            or type(remaining) is not int or not 0 < remaining <= before.get("turnLimit", 0)
            or any(material.get(key) != before.get(key) for key in ("model", "agentType", "definitionVersion", "turnLimit", "turnsRemaining"))
            or material.get("toolPolicy") != "background" or material.get("worktree") != before.get("cwd")
            or material.get("workspaceRoot") != before.get("workspaceRoot") or data.get("output_start") != before.get("output_start")
            or not isinstance(material.get("permissions"), dict) or material["permissions"].get("mode") != before.get("permissionMode")):
        raise StoreError("原前台代理尚无匹配的完整已保存边界。")
    if any(record.state != "result_committed" for record in _all_tools(con)
           if record.tool_ref.scope == source.run_ref.run_id):
        raise StoreError("原前台代理有未确认工具结果，禁止转后台。")
    prior_material = before.get("recovery_material")
    if isinstance(prior_material, dict) and any(material.get(key) != prior_material.get(key) for key in (
            "worktreeIdentity", "workspaceIdentity", "provider", "baseUrl", "permissions", "externalPolicy",
            "requestedMode", "budget", "reasoningEffort")):
        raise StoreError("原前台代理的工作区、端点或权限已变化，禁止转后台。")
    return source


def _pending_events(con: "sqlite3.Connection") -> list[OutboxEvent]:
    rows = _rows(con, "SELECT seq,json FROM events WHERE delivered IS NULL ORDER BY seq")
    return [_decode_event(_loads(raw), int(seq), None) for seq, raw in rows]


def assert_runtime_gate(runtime: RuntimeRecord) -> None:
    """核对已声明的 SQLite 清单与进程实际加载的运行库，不一致就拒绝打开会话。"""
    from .runtime import verify_controlled_runtime

    if runtime.gate != "met":
        raise RuntimeGateError(
            "运行库门禁未达（未核验受控 SQLite 3.54.1 候选），明确拒绝启用耐久恢复。"
        )
    actual = verify_controlled_runtime(Path(runtime.dll_path))
    if actual != runtime:
        raise RuntimeGateError(
            "实际运行库与声明的受控清单不符，拒绝启用耐久恢复。"
        )


def _verify_private_database_files(directory: Path) -> None:
    for name in ("session.db", "session.db-wal", "session.db-shm", "session.db-journal"):
        path = directory / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        verify_private_file(path)


# ---------------------------------------------------------------------------
# SQLite 会话存储的事务实现。
# ---------------------------------------------------------------------------
def _archive_operation(
    con: sqlite3.Connection, operation_id: str, request_digest: str | None,
) -> tuple[dict[str, Any] | None, Callable[[str, dict[str, Any] | None], None]]:
    """读回与确认共用当前事务的操作键、身份和摘要。"""
    if not operation_id or len(operation_id) > 256:
        raise StoreError("归档操作身份无效。")
    key = "archive:operation:" + archive.digest(operation_id)
    saved = _read_meta(con, key)
    if saved is not None and (saved.get("operation_id") != operation_id
                              or request_digest is not None and saved.get("request_digest") != request_digest):
        raise StoreError("归档操作 ID 内容冲突。")

    def confirm(scope: str, result: dict[str, Any] | None) -> None:
        _put_meta(con, key, {
            "operation_id": operation_id, "request_digest": request_digest, "scope": scope,
            "revision": archive.projection(con, scope)["revision"], "result": result})

    return saved, confirm


def _archive_view(
    query: Callable[Concatenate[sqlite3.Connection, str, _P], _T],
) -> Callable[Concatenate[DurableStore, _P], _T]:
    """同一只读事务内注入当前会话身份，查询定义负责页长、偏移和版本选项。"""
    def read(store: DurableStore, /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with sqlite_port._transaction(store._require_con(), readonly=True) as con:
            return query(con, store._session_id, *args, **kwargs)

    return read


class DurableStore:
    """由调用方在专属线程持有的会话存储实例。"""

    def __init__(
        self,
        session_dir: Path,
        session_id: str,
        cwd: Path,
        runtime: RuntimeRecord,
        identities: IdentityProvider | None = None,
    ) -> None:
        self._dir = Path(session_dir)
        self._session_id = session_id
        self._cwd = Path(cwd)
        self._runtime = runtime
        self._identities: IdentityProvider = identities or RealIdentityProvider()
        self._instance_id = str(uuid.uuid4())
        self._con: "sqlite3.Connection | None" = None
        self._owner: DbOwner | None = None
        self._closed = False
        self._config: dict[str, Any] = {}
        self._resources = ExitStack()

    @property
    def config(self) -> dict[str, Any]:
        """返回连接实际读回的 WAL、同步、等待超时和外键配置。"""
        return dict(self._config)

    @property
    def runtime(self) -> RuntimeRecord:
        return self._runtime

    def _require_con(self) -> "sqlite3.Connection":
        if self._con is None:
            raise StoreError("会话存储尚未打开。")
        return self._con

    # 打开会话前核对身份、版本和数据库结构。
    def _open_and_initialize(self) -> None:
        import sqlite3

        assert_runtime_gate(self._runtime)
        db_file = self._dir / "session.db"
        _verify_private_database_files(self._dir)
        con = self._resources.enter_context(closing(connect_database(db_file)))
        try:
            original = int(con.execute("PRAGMA user_version").fetchone()[0])
            tables = _table_names(con)
        except sqlite3.DatabaseError as exc:
            raise CorruptDatabaseError("会话数据库损坏或不可读，拒绝恢复。") from exc

        try:
            if original == USER_VERSION:
                _validate_schema(con)
                _validated_checkpoint(con)
            elif original == LEGACY_SESSION_USER_VERSION:
                raise VersionRejectError("检测到不兼容的旧版会话；若存已保留原数据。")
            elif original != 0:
                raise VersionRejectError(f"不支持的会话存储版本 {original}，未修改原数据。")
            elif tables:
                raise VersionRejectError("非空版本 0 数据库；只初始化真正空数据库，拒绝覆写或转换。")
            self._config = configure_connection(con)
            if original == 0:
                def initialize() -> None:
                    for statement in _SCHEMA_SQL.split(";"):
                        if statement.strip():
                            con.execute(statement)
                    con.execute(f"PRAGMA user_version={USER_VERSION}")
                    cwd = self._cwd.resolve()
                    identity: dict[str, Any] = {
                        "product": PRODUCT,
                        "format": FORMAT,
                        "storage_version": STORAGE_VERSION,
                        "user_version": USER_VERSION,
                        "session_id": self._session_id,
                        "canonical_cwd": str(cwd),
                    }
                    try:
                        directory = cwd.stat()
                    except OSError:
                        pass
                    else:
                        identity["workspace_directory"] = [directory.st_dev, directory.st_ino]
                    _put_meta(con, "identity", identity)
                transaction(con, initialize)
            _verify_private_database_files(self._dir)
        except BaseException as exc:
            if isinstance(exc, StoreError) or not isinstance(
                exc, (sqlite3.DatabaseError, ValueError, KeyError, TypeError)
            ):
                raise
            raise CorruptDatabaseError("会话数据库初始化/校验失败，拒绝恢复。") from exc
        self._con = con

    # 在每个写事务内核验数据库所有权。
    @contextmanager
    def _write(self, owner: DbOwner) -> Iterator[sqlite3.Connection]:
        """先取得数据库写锁，再在同一连接校验当前所有者及代次。"""
        with sqlite_port._transaction(self._require_con()) as con:
            if self._closed:
                raise StoreError("会话存储已关闭。")
            current = _read_meta(con, "owner")
            if (not isinstance(current, dict) or current.get("instance_id") != owner.instance_id
                    or current.get("owner_epoch") != owner.owner_epoch):
                raise OwnerFencedError("会话所有权已失效，停止执行。")
            yield con

    def _atomic(self, owner: DbOwner, body: Callable[[sqlite3.Connection], _T]) -> _T:
        with self._write(owner) as con:
            return body(con)

    # 以下方法实现 StoragePort 的提交与恢复操作。
    @overload
    def open_or_claim(self, identity: ProcessIdentity) -> tuple[DbOwner, RecoveryView]: ...

    @overload
    def open_or_claim(self, identity: ProcessIdentity, *, _defer_view: Literal[True]) -> DbOwner: ...

    def open_or_claim(self, identity: ProcessIdentity, *, _defer_view: bool = False) -> tuple[DbOwner, RecoveryView] | DbOwner:
        """核实原所有者确实已退出才能接管。每次接管递增代次并读取恢复状态。"""
        if self._con is not None or self._closed:
            raise StoreError("会话存储已经打开或关闭，不能重复建立所有权。")

        def claim() -> DbOwner:
            if _read_meta(con, "pruned") is not None:
                raise OwnerConflictError("会话已封存清理，拒绝重新取得执行权。")
            meta_identity = _read_meta(con, "identity")
            canonical = str(self._cwd.resolve())
            if isinstance(meta_identity, dict) and (
                meta_identity.get("session_id") != self._session_id
                or meta_identity.get("canonical_cwd") != canonical
            ):
                raise OwnerConflictError("会话身份或工作目录不匹配。")
            prior = _read_meta(con, "owner")
            if isinstance(prior, dict):
                prior_owner = _decode_owner(prior)
                if self._identities.alive(prior_owner.identity):
                    raise OwnerConflictError(
                        f"会话已由进程 {prior_owner.identity.pid} 使用，不能并发恢复。"
                    )
            epoch = int(_read_meta(con, "epoch") or 0) + 1
            owner = DbOwner(
                session_id=self._session_id,
                canonical_cwd=canonical,
                instance_id=self._instance_id,
                owner_epoch=epoch,
                identity=identity,
            )
            _put_meta(con, "owner", asdict(owner))
            _put_meta(con, "epoch", epoch)
            for record in _all_tools(con):
                if record.state == "started":
                    _put_tool(con, replace(record, state="outcome_unknown"))
            return owner

        try:
            self._resources.enter_context(PrivateDirectory(self._dir))
            self._open_and_initialize()
            con = self._require_con()
            self._owner = transaction(con, claim)
        except BaseException:
            self._con = None
            self._resources.close()
            raise
        if _defer_view:
            return self._owner
        try:
            return self._owner, self.load_recovery_view()
        except BaseException:
            # 取得执行权后读取失败，调用方没有拿到 owner，必须在本线程核对并释放。
            self.close(self._owner)
            raise

    def commit_intent(self, owner: DbOwner, intent: Intent) -> ToolResult | None:
        """工具执行前持久化意图。如果同一 ToolRef 已保存结果，直接返回旧结果。"""

        with self._write(owner) as con:
            existing = _read_tool(con, intent.tool_ref)
            if existing is not None:
                saved = existing.intent
                if saved is None or replace(
                    intent, owner_epoch=saved.owner_epoch, created_at=saved.created_at
                ) != saved:
                    raise StoreError("同一工具操作身份对应的最终参数或授权内容冲突。")
                if existing.state == "result_committed":
                    return existing.result
            if intent.owner_epoch != owner.owner_epoch:
                raise OwnerFencedError("工具意图属于旧 owner epoch。")
            parent_ref = intent.parent_tool_ref
            background_child = False
            canceling_stop = False
            if parent_ref is not None:
                parent = _read_tool(con, parent_ref)
                run = _read_run(con, intent.run_ref)
                if run is not None and run.status == "canceling" and run.cancel_requested and intent.name == "SubagentStop":
                    from ..hooks.journal import hookIntentId
                    canceling_stop = intent.side_effect and intent.tool_ref.tool_call_id == hookIntentId(intent.name, run.run_ref.run_id)
                if (parent is None or parent.name != "Agent" or parent.intent is None
                        or not parent.intent.side_effect or parent.intent.parent_tool_ref is not None
                        or parent_ref.scope != "main" or run is None or run.run_ref != intent.run_ref
                        or run.kind not in {"agent", "fork"} or run.status != "running" and not canceling_stop
                        or intent.tool_ref.scope != run.run_ref.run_id
                        or run.snapshot.get("parent_tool_ref") != asdict(parent_ref)):
                    raise StoreError("子代理工具缺少匹配的当前父Agent执行授权。")
                background_child = "background_agent_epoch" in run.snapshot
                if background_child:
                    self._verify_background_agent(con, owner, run)
                else:
                    arguments = _loads(parent.intent.args)
                    if (parent.state != "started" or parent.intent.owner_epoch != owner.owner_epoch
                            or not isinstance(arguments, dict)
                            or (arguments.get("fork") is True) != (run.kind == "fork")):
                        raise StoreError("前台子代理缺少匹配的当前父Agent执行授权。")

            def unresolved(record: ToolRecord) -> bool:
                if record.state == "result_committed" or record.tool_ref == parent_ref:
                    return False
                active = record.intent
                if record.state != "started" or active is None or active.owner_epoch != owner.owner_epoch:
                    return True
                if canceling_stop and record.name == "TaskStop" and record.tool_ref.scope == "main":
                    target = _loads(active.args)
                    if isinstance(target, dict) and target.get("id") == intent.run_ref.task_id:
                        return False  # 对应的取消状态已落盘，供用户阅读的文本回执可能还在写入。
                task_control = intent.name in {"TaskStop", "TaskSend"} and intent.tool_ref.scope == "main"
                if (background_child or task_control and intent.name == "TaskSend") and not active.side_effect:
                    return False
                if task_control:
                    target = _loads(intent.args)
                    active_run = next((run for run in _all_runs(con) if run.run_ref.run_id == record.tool_ref.scope), None)
                    if (isinstance(target, dict) and active_run is not None and target.get("id") == active_run.run_ref.task_id
                            and active_run.kind in {"agent", "fork"} and active_run.status == "running"
                            and "background_agent_epoch" in active_run.snapshot and active.parent_tool_ref is not None):
                        self._verify_background_agent(con, owner, active_run)
                        return False
                return True

            blocked = any(unresolved(record) for record in _all_tools(con)) or any(run.status == "unknown" for run in _all_runs(con))
            if existing is not None or (intent.side_effect and blocked):
                raise UnknownOutcomeBlockedError(
                    "存在结果未知的操作。请先通过恢复视图只读核实；"
                    "未决工具由用户显式 resolve，unknown 后台任务由 decide 处理后再执行。"
                )
            _put_tool(con, ToolRecord(
                tool_ref=intent.tool_ref,
                name=intent.name,
                args=intent.args,
                state="started",
                result=None,
                intent=intent,
                decision_ref=None,
            ))
            return None

    def commit_file_evidence(self, owner: DbOwner, ref: ToolRef, evidence: dict[str, Any]) -> None:
        with self._write(owner) as con:
            record = _read_tool(con, ref)
            if (record is None or record.name not in {"Write", "Edit"} or record.state != "started"
                    or record.intent is None or not record.intent.side_effect
                    or record.intent.owner_epoch != owner.owner_epoch):
                raise StoreError("文件恢复证据缺少当前已授权的写入意图。")
            if record.file_evidence is not None and record.file_evidence != evidence:
                raise StoreError("同一文件写入意图的核验基线发生变化。")
            _put_tool(con, replace(record, file_evidence=evidence))

    def commit_file_observation(self, owner: DbOwner, ref: ToolRef, evidence: dict[str, Any],
                                observation: dict[str, str]) -> None:
        with self._write(owner) as con:
            record = _read_tool(con, ref)
            if (record is None or record.name not in {"Write", "Edit"} or record.intent is None
                    or record.file_evidence != evidence or record.decision_ref is not None
                    or record.state != "outcome_unknown"
                    and (record.file_observation or {}).get("status") not in {"target_satisfied", "merge_satisfied"}):
                raise StoreError("待核验文件操作或证据已变化。")
            status = observation.get("status")
            if status == "merge_satisfied":
                merge = record.file_merge
                if (record.name != "Edit" or merge is None or merge.owner_epoch > owner.owner_epoch
                        or observation.get("source") != "workspace-read"
                        or observation.get("currentSha256") != merge.merged_sha256):
                    raise StoreError("合并结果缺少可核对的恢复意图。")
            result = None
            if status in ("merge_satisfied", "target_satisfied"):
                subject = "合并结果" if status == "merge_satisfied" else "目标文件内容"
                result = f"[自动恢复：{subject}已核验] " + observation["reason"] + "原调用回执缺失。"
            _put_tool(con, replace(record, file_observation=observation, result=result,
                                  state="result_committed" if result is not None else "outcome_unknown"))

    def commit_file_merge_intent(self, owner: DbOwner, input_id: str, ref: ToolRef, evidence: dict[str, Any],
                                 observed_sha256: str, merged_sha256: str) -> bool:
        """先存合并目标摘要，再允许当前接续所有者尝试一次写入。"""
        with self._write(owner) as con:
            if (ref.scope != "main" or not isinstance(evidence.get("edit_merge"), dict)
                    or not _is_sha256(observed_sha256) or not _is_sha256(merged_sha256)):
                return False
            marker = _read_meta(con, "foreground_recovery")
            claim = _read_meta(con, _recovery_attempt_key(input_id))
            raw = _read_meta(con, "checkpoint")
            if (not isinstance(marker, dict) or marker.get("input") != input_id
                    or not isinstance(marker.get("calls"), list) or ref.tool_call_id not in marker["calls"]
                    or type(marker.get("owner_epoch")) is not int or marker["owner_epoch"] >= owner.owner_epoch
                    or not isinstance(claim, dict) or claim.get("owner_epoch") != owner.owner_epoch
                    or _decode_recovery_attempt(input_id, claim).state != "claimed"
                    or not _is_current_input(raw, input_id)):
                return False
            record = _read_tool(con, ref)
            if (record is None or record.name != "Edit" or record.state != "outcome_unknown"
                    or record.intent is None or not record.intent.side_effect
                    or record.intent.owner_epoch != marker["owner_epoch"]
                    or record.decision_ref is not None or record.file_evidence != evidence
                    or record.file_merge is not None):
                return False
            observation = record.file_observation or {}
            if (observation.get("status") != "conflict" or observation.get("source") != "workspace-read"
                    or observation.get("currentSha256") != observed_sha256
                    or any(other.state != "result_committed" for other in _all_tools(con) if other.tool_ref != ref)
                    or any(run.status == "unknown" for run in _all_runs(con))):
                return False
            merge = FileMergeIntent(input_id, owner.owner_epoch, observed_sha256, merged_sha256)
            _put_tool(con, replace(record, file_merge=merge))
            return True

    def mark_foreground_recovery(self, owner: DbOwner, marker: dict[str, Any]) -> None:
        with self._write(owner) as con:
            checkpoint = _read_checkpoint(con)
            if checkpoint is None:
                raise MissingCheckpointError("自动续跑标记缺少保存点。")
            if checkpoint.background_state != "running" or not any(
                item.state == "consumed" and item.input_id == marker["input"] for item in checkpoint.accepted_inputs
            ):
                raise StoreError("没有匹配的已接受前台回合。")
            if any(_read_tool(con, ToolRef("main", call_id)) is not None for call_id in marker["calls"]):
                return
            _put_meta(con, "foreground_recovery", {**marker, "owner_epoch": owner.owner_epoch})

    def claim_recovery_attempt(self, owner: DbOwner, input_id: str) -> bool:
        """先持久化占用原输入的唯一一次自动接续，再允许运行。"""
        with self._write(owner) as con:
            marker = _read_meta(con, "foreground_recovery")
            raw = _read_meta(con, "checkpoint")
            if (not isinstance(marker, dict) or marker.get("input") != input_id
                    or type(marker.get("owner_epoch")) is not int or marker["owner_epoch"] >= owner.owner_epoch
                    or not _is_current_input(raw, input_id)):
                return False
            key = _recovery_attempt_key(input_id)
            if con.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone() is not None:
                return False
            _put_meta(con, key, {"state": "claimed", "owner_epoch": owner.owner_epoch})
            return True

    def finish_recovery_attempt(self, owner: DbOwner, input_id: str, summary: str) -> None:
        """存储接续摘要，保留原工具记录及已经使用的尝试次数。"""
        with self._write(owner) as con:
            key = _recovery_attempt_key(input_id)
            saved = _read_meta(con, key)
            if not isinstance(saved, dict) or saved.get("owner_epoch") != owner.owner_epoch:
                raise StoreError("自动接续没有匹配的执行所有者。")
            attempt = _decode_recovery_attempt(input_id, saved)
            if attempt.state == "finished":
                if attempt.summary != summary:
                    raise StoreError("自动接续收尾与已保存摘要不一致。")
                return
            _put_meta(con, key, {**saved, "state": "finished", "summary": summary})

    @staticmethod
    def _verify_background_agent(con: "sqlite3.Connection", owner: DbOwner, run: RunRecord, *, registering: bool = False) -> RunRecord | None:
        data = run.snapshot
        epoch = data.get("background_agent_epoch")
        if type(epoch) is not int or epoch != owner.owner_epoch:
            raise StoreError("后台代理运行许可属于不同会话 owner。")
        if not _matches_execution(data.get("background_execution"), run):
            raise StoreError("后台代理运行快照与持久许可不匹配。")
        parent_ref = data.get("parent_tool_ref")
        if not isinstance(parent_ref, dict) or parent_ref.get("scope") != "main" or not isinstance(parent_ref.get("tool_call_id"), str):
            raise StoreError("后台代理缺少原父Agent身份。")
        parent = _read_tool(con, ToolRef("main", parent_ref["tool_call_id"]))
        if parent is None or parent.name != "Agent" or parent.intent is None or not parent.intent.side_effect:
            raise StoreError("后台代理缺少真实父Agent工具意图。")
        decision_id = data.get("decision_ref")
        if "task_send_ref" in data:
            if decision_id is not None or "foreground_handoff" in data:
                raise StoreError("后台代理的 TaskSend 许可来源冲突。")
            _verify_task_send_resume(con, owner, run, registering=registering)
            return None
        if decision_id is None:
            arguments = _loads(parent.intent.args)
            authorized = (parent.intent.owner_epoch == owner.owner_epoch and parent.state in {"started", "result_committed"}
                          and (not registering or parent.state == "started") and isinstance(arguments, dict)
                          and (arguments.get("fork") is True) == (run.kind == "fork"))
            if "foreground_handoff" in data:
                if (not authorized or arguments.get("background") is True
                        or arguments.get("isolation") not in (None, "remote")
                        or arguments.get("isolation") == "remote" and data.get("isolation") != "remote"
                        or arguments.get("isolation") is None and arguments.get("isolate") is True):
                    raise StoreError("转后台缺少匹配的当前前台Agent授权。")
                return _verify_foreground_handoff(con, run, parent_ref, registering=registering)
            material = data.get("recovery_material")
            selected_type = arguments.get("agent_type") or "general-purpose" if isinstance(arguments, dict) else None
            definition_background = (data.get("background_by_definition") is True and isinstance(material, dict)
                                     and material.get("agentType") == selected_type == data.get("agentType")
                                     and _is_sha256(material.get("definitionVersion")))
            if not authorized or not (arguments.get("background") is True or (run.kind == "agent" and definition_background)):
                raise StoreError("后台代理启动与当前父Agent工具许可不符。")
            return None
        row = con.execute("SELECT json FROM decisions WHERE id=?", (decision_id,)).fetchone()
        request = _loads(row[0]).get("request") if row else None
        if (not isinstance(request, dict) or request.get("action") != "continue"
                or request.get("new_run") != asdict(run.run_ref) or request.get("target") != run.run_ref.task_id):
            raise StoreError("后台代理缺少匹配的本次持久继续许可。")
        return None

    def commit_result_and_event(
        self,
        owner: DbOwner,
        tool_ref: ToolRef,
        result: ToolResult,
        run_update: RunRecord | None,
        event: OutboxEvent | None,
        *, operation_id: str | None = None, archive_rewrite: ArchiveRewrite | None = None,
        archive_import: ArchiveImport | None = None,
    ) -> None:
        """一次事务提交工具结果、运行状态及待投递事件，提交完成后才报告成功。"""

        digest = archive_request_digest(run_update, event, tool_ref=tool_ref, result=result,
                                        archive_rewrite=archive_rewrite, archive_import=archive_import)
        op_id = operation_id or "run-v1:" + uuid.uuid4().hex

        with self._write(owner) as con:
            receipt, confirm = _archive_operation(con, op_id, digest)
            if receipt is not None:
                return
            if not isValidToolResult(result, tool_ref.tool_call_id):
                raise StoreError("工具结果不是身份匹配的完整ToolMessage或文字。")
            record = _read_tool(con, tool_ref)
            if record is None:
                raise StoreError("缺少工具执行意图，拒绝无意图的结果提交。")
            if record.intent is None:
                raise StoreError("工具记录缺少可信执行关联。")
            expected_run = record.intent.run_ref
            if run_update is not None and run_update.run_ref != expected_run:
                raise StoreError("工具结果与后台运行关联冲突。")
            if event is not None and (
                event.session_id != self._session_id or event.run_ref != expected_run
            ):
                raise StoreError("工具结果与会话/事件运行关联冲突。")
            if record.state == "result_committed":
                if record.result == result:
                    if archive_rewrite is not None or archive_import is not None:
                        raise StoreError("工具结果已保存但缺少本次归档操作回执，拒绝重新改写。")
                    return
                raise StoreError("同一操作已有不同结果，拒绝覆盖。")
            _put_tool(con, replace(record, state="result_committed", result=result))
            updated_run = run_update or _read_run(con, expected_run)
            if updated_run is not None and updated_run.kind == "shell" and updated_run.snapshot.get("tool_ref") == asdict(tool_ref):
                updated_run = replace(updated_run, snapshot={**updated_run.snapshot, "tool_result": result})
            if updated_run is not None:
                self._archive_run(con, updated_run, archive_rewrite, archive_import)
                if updated_run.kind == "shell":
                    self._save_shell_run(con, updated_run)
                else:
                    _put_run(con, updated_run)
            if event is not None:
                _put_event(con, event)
            confirm(expected_run.run_id, None)

    def prepare_shell(
        self, owner: DbOwner, tool_ref: ToolRef, run_ref: RunRef, snapshot: dict[str, Any]
    ) -> RunRecord:
        def body(con: "sqlite3.Connection") -> RunRecord:
            tool = _read_tool(con, tool_ref)
            if (tool is None or tool.intent is None or tool.name != "Bash"
                    or tool.state != "started" or tool.intent.owner_epoch != owner.owner_epoch):
                raise StoreError("缺少当前owner已提交的Bash启动意图。")
            link = asdict(tool_ref)
            existing = next((run for run in _all_runs(con) if run.snapshot.get("tool_ref") == link), None)
            if existing is not None:
                if existing.run_ref == run_ref and all(existing.snapshot.get(key) == snapshot.get(key)
                        for key in ("launch_id", "plan_digest", "run_dir")):
                    return existing
                raise StoreError("同一Bash意图已经关联其它执行，拒绝重新启动。")
            if _read_run(con, run_ref) is not None:
                raise StoreError("执行身份已经被使用。")
            epoch = snapshot.get("control_epoch")
            if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
                raise StoreError("runner缺少有效control_epoch。")
            run = RunRecord(run_ref, "shell", "launching", False,
                            {**snapshot, "tool_ref": link, "storage_link_version": 1})
            _put_tool(con, replace(tool, intent=replace(tool.intent, run_ref=run_ref)))
            _put_run(con, run)
            return run

        return self._atomic(owner, body)

    def _save_shell_run(self, con: "sqlite3.Connection", run: RunRecord, *, background_update: bool = False) -> None:
        existing = _read_run(con, run.run_ref)
        if existing is None or existing.run_ref != run.run_ref or run.kind != "shell":
            raise StoreError("runner缺少已登记执行身份。")
        immutable = ("tool_ref", "storage_link_version", "launch_id", "plan_digest", "run_dir")
        if any(existing.snapshot.get(key) != run.snapshot.get(key) for key in immutable):
            raise StoreError("runner执行关联与原启动记录不符。")
        epoch, previous = run.snapshot.get("control_epoch"), existing.snapshot.get("control_epoch")
        if (not isinstance(epoch, int) or isinstance(epoch, bool)
                or not isinstance(previous, int) or epoch < previous):
            raise StoreError("runner控制租约已经过期。")
        old_endpoint = existing.snapshot.get("endpoint")
        if epoch == previous and old_endpoint is not None and old_endpoint != run.snapshot.get("endpoint"):
            raise StoreError("更换控制端点必须递增control_epoch。")
        if existing.status in {"completed", "failed", "canceled", "failed-before-grant"} and run.status != existing.status:
            raise StoreError("已确认终态不能回到其它状态。")
        runner_identity = existing.snapshot.get("runner_identity")
        if runner_identity and runner_identity != run.snapshot.get("runner_identity"):
            raise StoreError("已确认runner身份不能被新进程替换。")
        if run.status in {"completed", "failed", "canceled"}:
            receipt = run.snapshot.get("receipt_digest")
            if not _is_sha256(receipt):
                raise StoreError("终态缺少已核验收据摘要。")
            if existing.snapshot.get("receipt_digest", receipt) != receipt:
                raise StoreError("已核验的终态收据摘要不能更换。")
        raw_ref = run.snapshot.get("tool_ref")
        if not isinstance(raw_ref, dict):
            raise StoreError("runner缺少工具关联。")
        tool_ref = _decode_tool_ref(raw_ref)
        tool = _read_tool(con, tool_ref)
        if tool is None or tool.intent is None or tool.intent.run_ref != run.run_ref:
            raise StoreError("runner与工具意图不匹配。")
        result = run.snapshot.get("tool_result")
        if tool.state == "result_committed":
            result = tool.result
        elif isinstance(result, str) and run.status != "unknown":
            _put_tool(con, replace(tool, state="result_committed", result=result))
        snapshot = dict(run.snapshot)
        if not background_update and "background_execution" in existing.snapshot:
            snapshot["background_execution"] = existing.snapshot["background_execution"]
        if result is not None:
            snapshot["tool_result"] = result
        _put_run(con, replace(run, snapshot=snapshot))

    def commit_shell_run(self, owner: DbOwner, run: RunRecord) -> None:
        self._atomic(owner, lambda con: self._save_shell_run(con, run))

    def retire_shell_history(self, owner: DbOwner, run_ref: RunRef, directory_identity: tuple[int, int]) -> None:
        def body(con: "sqlite3.Connection") -> None:
            pending = _read_meta(con, "shell_retirements") or {}
            run = _read_run(con, run_ref)
            if run is None and run_ref.run_id in pending:
                return
            if (run is None or run.run_ref != run_ref or run.kind != "shell"
                    or run.status not in {"completed", "failed", "canceled"}
                    or run.snapshot.get("retire_unsandboxed") is not True
                    or run.snapshot.get("closed") is not True or not run.snapshot.get("receipt_digest")):
                raise StoreError("旧Shell没有可信关闭收据，保留运行历史。")
            ref = ToolRef(**run.snapshot["tool_ref"])
            tool = _read_tool(con, ref)
            if (tool is None or tool.state != "result_committed" or tool.intent is None
                    or tool.intent.run_ref != run_ref):
                raise StoreError("旧Shell的工具结果尚未保存，保留运行历史。")

            # 已登记附件和已返回给对话的日志目录继续由会话保有。
            directory = Path(run.snapshot["run_dir"])
            retained = {Path(file).name for file in (_read_meta(con, "attachments") or {})
                        if local_path(Path(file).parent) == directory}
            if any(_references_shell_output(previous, run_ref) for previous in _all_tools(con)):
                retained.update(SHELL_LOG_FILES)
            pending[run_ref.run_id] = {"directory_identity": directory_identity, "retained": sorted(retained)}
            _put_meta(con, "shell_retirements", pending)

            # 只删除属于这条执行的通知，已经进入对话的消息照常保留。
            link = asdict(run_ref)
            events = [row[0] for row in con.execute("SELECT id,json FROM events")
                      if _loads(row[1]).get("run_ref") == link]
            con.executemany("DELETE FROM events WHERE id=?", ((event_id,) for event_id in events))
            checkpoint = _read_meta(con, "checkpoint")
            if checkpoint is not None:
                background = checkpoint.get("background") or {}
                wait = background.get("wait")
                if wait is not None:
                    targets = [target for target in wait["targets"] if target["runId"] != run_ref.run_id]
                    if len(targets) != len(wait["targets"]):
                        background["wait"] = {**wait, "targets": targets} if targets else None
                        _put_meta(con, "checkpoint", checkpoint)
            con.execute("DELETE FROM runs WHERE id=?", (run_ref.run_id,))

        self._atomic(owner, body)

    def pending_shell_retirements(self) -> dict[str, dict[str, Any]]:
        return _read_meta(self._require_con(), "shell_retirements") or {}

    def finish_shell_retirement(self, owner: DbOwner, run_id: str) -> None:
        def body(con: "sqlite3.Connection") -> None:
            pending = _read_meta(con, "shell_retirements") or {}
            if pending.pop(run_id, None) is not None:
                _put_meta(con, "shell_retirements", pending)

        self._atomic(owner, body)

    @staticmethod
    def _is_task_description_update(prior: RunRecord, updated: RunRecord) -> bool:
        previous = prior.snapshot.get("background_execution")
        description = updated.snapshot.get("description")
        if prior.kind not in {"agent", "fork"} or not isinstance(previous, dict) or not isinstance(description, str):
            return False
        return replace(prior, snapshot=prior._renamed_snapshot(description)) == updated

    def commit_run_event(
        self, owner: DbOwner, run_update: RunRecord, event: OutboxEvent | None, *,
        operation_id: str | None = None, archive_rewrite: ArchiveRewrite | None = None,
        archive_import: ArchiveImport | None = None,
    ) -> OutboxEvent | None:
        """在不提交工具结果时保存后台进展。存在关联事件时随运行状态一起提交。"""

        digest = archive_request_digest(run_update, event, archive_rewrite=archive_rewrite, archive_import=archive_import)
        op_id = operation_id or "run-v1:" + uuid.uuid4().hex

        with self._write(owner) as con:
            receipt, confirm = _archive_operation(con, op_id, digest)
            if receipt is not None:
                saved = receipt.get("result")
                return _decode_event(saved, saved["seq"], saved.get("delivered_revision")) if saved is not None else None
            if event is not None:
                if event.session_id != self._session_id or event.run_ref != run_update.run_ref:
                    raise StoreError("后台运行与会话/事件关联冲突。")
                if (not _matches_execution(event.snapshot.get("execution"), run_update)
                        or event.event_type in {"completed", "failed", "canceled"} and run_update.status != event.event_type):
                    raise StoreError("后台事件快照执行身份或状态不匹配。")
                prefix = run_update.run_ref.run_id + ":message-parent:"
                if event.event_type == "message" and event.event_id.startswith(prefix):
                    ref = ToolRef(run_update.run_ref.run_id, event.event_id.removeprefix(prefix))
                    tool = _read_tool(con, ref)
                    if (tool is None or tool.name != "MessageParent" or tool.state != "started" or tool.intent is None
                            or not tool.intent.side_effect or tool.intent.owner_epoch != owner.owner_epoch
                            or tool.intent.run_ref != run_update.run_ref or event.snapshot.get("requiresAttention") is not True):
                        raise StoreError("父代理消息缺少当前子任务已保存的 MessageParent 意图。")
            prior = _read_run(con, run_update.run_ref)
            if run_update.kind == "monitor":
                self._verify_monitor(con, owner, prior, run_update)
            _verify_task_inbox(con, owner, prior, run_update)
            if prior is None and "task_send_ref" in run_update.snapshot and self._check_attachments(con)[0]:
                raise StoreError("原会话附件未确认，禁止 TaskSend 恢复。")
            if run_update.kind == "manual" and (event is not None or "background_execution" in run_update.snapshot
                    or run_update.status not in {"running", "completed", "failed", "canceled"}
                    or prior is None and run_update.status != "running"
                    or prior is not None and prior.cancel_requested and not run_update.cancel_requested):
                raise StoreError("手工任务只能保存记录，不能发布执行事件或重启终态。")
            if event is None and prior is not None and self._is_task_description_update(prior, run_update):
                # 此处只更新已有任务的可见描述，包括前一个所有者留下的任务。
                # 原任务的执行授权仍绑定到此前记录。
                _put_run(con, run_update)
                confirm(run_update.run_ref.run_id, None)
                return None
            if run_update.kind == "shell" and (run_update.snapshot.get("storage_link_version") == 1
                    or prior is not None and prior.snapshot.get("storage_link_version") == 1):
                self._save_shell_run(con, run_update, background_update=True)
            else:
                if run_update.kind in {"agent", "fork"} and ("background_agent_epoch" in run_update.snapshot
                        or prior is not None and "background_agent_epoch" in prior.snapshot):
                    handoff_source = self._verify_background_agent(con, owner, run_update, registering=prior is None)
                    if prior is None and run_update.status != "running":
                        raise StoreError("后台代理首次登记必须为 running。")
                    fixed = ("parent_tool_ref", "decision_ref", "foreground_handoff", "task_send_ref", "resumed_from")
                    if prior is not None and (
                            any(prior.snapshot.get(key) != run_update.snapshot.get(key) for key in fixed)
                            or prior.status != "unknown" and prior.snapshot.get("background_by_definition") != run_update.snapshot.get("background_by_definition")
                            or prior.cancel_requested and not run_update.cancel_requested
                            or prior.status == "canceling" and run_update.status == "running"
                            or prior.status in {"unknown", "interrupted"} and run_update.status != prior.status
                            and not (prior.status == "unknown" and prior.snapshot.get("phase") == "continuation-authorized"
                                     and run_update.snapshot.get("phase") == "continuation-running")):
                        raise StoreError("后台代理运行许可或状态转移与原登记不符。")
                    if handoff_source is not None:
                        _put_run(con, replace(handoff_source, status="completed", snapshot={
                            **handoff_source.snapshot, "handoff_to": asdict(run_update.run_ref),
                            "endedAt": run_update.snapshot.get("startedAt"),
                        }))
                if run_update.kind == "shell" and event is not None:
                    raise StoreError("旧Shell材料不能作为已认证后台事件发布。")
                if prior is not None and (prior.run_ref != run_update.run_ref or prior.kind != run_update.kind
                        or prior.status in {"completed", "failed", "canceled"} and run_update.status != prior.status):
                    raise StoreError("后台运行身份或已确认终态发生冲突。")
                _put_run(con, run_update)
            self._archive_run(con, run_update, archive_rewrite, archive_import)
            result = _put_event(con, event) if event is not None else None
            confirm(run_update.run_ref.run_id, asdict(result) if result is not None else None)
            return result

    def _archive_run(self, con: "sqlite3.Connection", run: RunRecord,
                     rewrite: ArchiveRewrite | None = None, imported: ArchiveImport | None = None) -> None:
        messages = run._archive_messages()
        if messages is not None:
            if imported is not None:
                self._import_archive_materials(con, imported)
            archive.save_projection(con, self._session_id, run.run_ref.run_id, messages, rewrite, imported)
        elif rewrite is not None or imported is not None:
            raise StoreError("归档改写缺少代理执行消息。")

    def lookup_archive_operation(self, operation_id: str, *, request_digest: str | None = None) -> ArchiveOperation | None:
        with sqlite_port._transaction(self._require_con(), readonly=True) as con:
            value, _ = _archive_operation(con, operation_id, request_digest)
            return ArchiveOperation(value["operation_id"], value["request_digest"], value["scope"], value["revision"]) if value is not None else None

    @staticmethod
    def _verify_monitor(con: "sqlite3.Connection", owner: DbOwner,
                        prior: RunRecord | None, run: RunRecord) -> None:
        data = run.snapshot
        parent_ref = data.get("parent_tool_ref")
        if not isinstance(parent_ref, dict) or parent_ref.get("scope") != "main":
            raise StoreError("监控缺少原始工具授权。")
        parent = _read_tool(con, ToolRef(**parent_ref))
        if (parent is None or parent.name != "Monitor" or parent.intent is None
                or not parent.intent.side_effect or parent.intent.owner_epoch != owner.owner_epoch
                or parent.state not in {"started", "result_committed"}
                or data.get("monitor_epoch") != owner.owner_epoch):
            raise StoreError("监控授权或所有权已失效。")
        args = _loads(parent.intent.args)
        if not isinstance(args, dict):
            raise StoreError("监控参数无效。")
        persistent = args.get("persistent", False)
        expected_timeout = None if persistent else args.get("timeout_ms", 300000)
        if (args.get("command") != data.get("command") or prior is None and args.get("description") != data.get("description")
                or data.get("persistent") != persistent or data.get("timeout_ms") != expected_timeout
                or not isinstance(data.get("cwd"), str)):
            raise StoreError("监控执行与已批准参数不符。")
        if prior is None:
            if run.status != "launching" or parent.state != "started" or run.cancel_requested or data.get("startedAt") is not None:
                raise StoreError("监控首次登记状态无效。")
        else:
            fixed = ("monitor_epoch", "parent_tool_ref", "command", "cwd", "persistent", "timeout_ms")
            confirming = prior.status == "launching" and run.status == "running"
            if (any(prior.snapshot.get(key) != data.get(key) for key in fixed)
                    or prior.cancel_requested and not run.cancel_requested
                    or prior.status != "launching" and run.status == "launching"
                    or confirming and (parent.state != "result_committed" or type(data.get("startedAt")) is not int)
                    or not confirming and prior.snapshot.get("startedAt") != data.get("startedAt")
                    or prior.status in {"canceling", "unknown", "interrupted"} and run.status == "running"):
                raise StoreError("监控执行身份或取消状态发生冲突。")

    def commit_checkpoint_ack(
        self,
        owner: DbOwner,
        expected_revision: int,
        checkpoint: Checkpoint,
        consumed_event_ids: tuple[str, ...],
        *,
        operation_id: str | None = None,
        **options: Unpack[_ArchiveOptions],
    ) -> int:
        """同事务保存检查点和幂等回执，用于确认可能丢失的提交响应。"""
        if checkpoint.session_id != self._session_id:
            raise StoreError("检查点会话身份不匹配。")
        digest = checkpoint_request_digest(expected_revision, checkpoint, consumed_event_ids, **options)
        op_id = _checkpoint_id(operation_id, digest)

        def body(con: "sqlite3.Connection") -> int:
            receipt = _checkpoint_receipt(con, op_id, digest)
            if receipt is not None:
                return receipt.revision
            revision = _next_revision(con, expected_revision, "revision 冲突，拒绝覆盖比自己更新的状态。")
            imported = options.get("archive_import")
            if imported is not None:
                self._import_archive_materials(con, imported)
            archive.save_projection(con, self._session_id, "main", list(checkpoint.messages),
                                    options.get("archive_rewrite"), imported)
            if consumed_event_ids:
                con.executemany("UPDATE events SET delivered=? WHERE id=? AND delivered IS NULL",
                                ((revision, event_id) for event_id in consumed_event_ids))
            _save_checkpoint(con, checkpoint, revision, checkpoint.messages)
            _put_meta(con, "updated_at", time_ns() // 1_000_000)
            con.execute(
                "INSERT INTO checkpoint_operations (id, request_digest, revision) VALUES (?, ?, ?)",
                (op_id, digest, revision),
            )
            return revision

        return self._atomic(owner, body)

    def archive_projection(self, scope: str = "main") -> dict[str, Any]:
        with sqlite_port._transaction(self._require_con(), readonly=True) as con:
            return archive.projection(con, scope)

    archive_scopes = _archive_view(archive.list_scopes)
    archive_list = _archive_view(archive.list_archive)
    archive_export = _archive_view(archive.export_archive)
    archive_branch = _archive_view(archive.branch_archive)

    def archive_read(self, identity: str, scope: str = "main", *, offset: int = 0, limit: int = 4096) -> dict[str, Any]:
        with sqlite_port._transaction(self._require_con(), readonly=True) as con:
            return archive.read_archive(con, scope, identity, offset=offset, limit=limit)

    def _import_archive_materials(self, con: "sqlite3.Connection", imported: ArchiveImport) -> None:
        """先验证附件的私有副本，再写入数据库别名。保留原文件。"""
        import stat

        registered = _read_meta(con, "attachments") or {}
        aliases = _read_meta(con, "archive:attachment_aliases") or {}
        for logical, fingerprint in imported.attachments.items():
            source = Path(imported.attachment_sources.get(logical, logical))
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise StoreError("导入附件哈希无效。")
            try:
                info = source.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or source.resolve() != source.absolute()
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise StoreError("导入附件不是普通文件。")
                data = source.read_bytes()
            except OSError as error:
                raise StoreError("导入附件不存在，分支未确认。") from error
            if hashlib.sha256(data).hexdigest() != fingerprint:
                raise StoreError("导入附件哈希不符，分支未确认。")
            suffix = source.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", source.suffix) else ".bin"
            target = self._dir / "archive-materials" / (fingerprint + suffix)
            with PrivateDirectory(target.parent):
                if target.exists():
                    verify_private_file(target)
                    if hashlib.sha256(target.read_bytes()).hexdigest() != fingerprint:
                        raise StoreError("分支私有附件已有不同内容，保留现场。")
                else:
                    atomic_publish(target, data)
                if hashlib.sha256(target.read_bytes()).hexdigest() != fingerprint:
                    raise StoreError("分支私有附件发布未确认。")
            registered[str(target)] = fingerprint
            aliases[logical] = str(target)
        _put_meta(con, "attachments", registered)
        _put_meta(con, "archive:attachment_aliases", aliases)

    def lookup_checkpoint_operation(
        self, owner: DbOwner, operation_id: str, *, request_digest: str | None = None
    ) -> CheckpointOperation | None:
        """查询已经提交的回执。返回 None 时，原操作可能仍在执行。"""
        return self._atomic(owner, lambda con: _checkpoint_receipt(con, operation_id, request_digest))

    def _save_recovered_run(
        self, con: "sqlite3.Connection", owner: DbOwner, run: RunRecord, status: str,
        message: str, *, decision: RecoveryDecision | None = None,
    ) -> None:
        """失联标记和用户核实各自保留来源，与相应后台通知一起提交。"""
        snapshot = {**run.snapshot, "recovery_previous_status": run.status}
        if decision is None:
            snapshot["recovery"] = status
        else:
            snapshot.update(resolved_by_user=True, decision_ref=decision.decision_id,
                            user_evidence=decision.explanation, user_declared_status=status)
        raw = snapshot.get("background_execution")
        if isinstance(raw, dict):
            execution = {**raw, "status": status, "recovery": status}
            if decision is not None:
                execution.update(recovery="resolved-by-user", result=message)
            snapshot["background_execution"] = execution
            suffix = ":user-decision" if decision is not None else ":recovery-" + status
            payload = {"execution": execution, "message": message, "requiresAttention": True}
            _put_event(con, OutboxEvent(run.run_ref.run_id + suffix, self._session_id,
                                       run.run_ref, status, payload, owner.owner_epoch))
        _put_run(con, replace(run, status=status, snapshot=snapshot))

    def prepare_recovery(self, owner: DbOwner, material_errors: dict[str, str] | None = None) -> None:
        """恢复时标记找不到可信结果的工具和失联代理，保留现场供后续核实。"""
        from .recovery import attachmentToolRef

        with self._write(owner) as con:
            unresolved_children: dict[str, ToolRef] = {}
            for record in _all_tools(con):
                intent = record.intent
                if (record.state != "result_committed" and intent is not None and intent.side_effect
                        and intent.parent_tool_ref is not None):
                    unresolved_children[record.tool_ref.scope] = intent.parent_tool_ref
                if record.state == "started":
                    _put_tool(con, replace(record, state="outcome_unknown"))
            for run in _all_runs(con):
                if run.kind in {"agent", "fork", "monitor"} and run.status in {"launching", "running", "canceling"}:
                    parent = unresolved_children.get(run.run_ref.run_id)
                    unknown = (run.kind in {"agent", "fork"} and parent is not None
                               and run.snapshot.get("parent_tool_ref") == asdict(parent))
                    status = "unknown" if unknown else "interrupted"
                    message = ("子代理存在结果未确认的原操作，未自动继续。" if unknown else
                               "原代理执行器已丢失，未自动继续。")
                    self._save_recovered_run(con, owner, run, status, message)
            for run_id, error in (material_errors or {}).items():
                ref = ToolRef("recovery", "shell-material:" + run_id)
                if _read_tool(con, ref) is None:
                    _put_tool(con, ToolRecord(ref, "RecoveryMaterial", _dumps({"runId": run_id, "error": error}),
                                              "outcome_unknown", None, None, None))
            missing, files = self._check_attachments(con)
            for file in missing:
                ref = attachmentToolRef(file)
                previous = _read_tool(con, ref)
                if previous is not None and previous.state == "result_committed":
                    digest = str(files.get(file, "unknown"))
                    ref = ToolRef(ref.scope, ref.tool_call_id + ":" + digest)
                    previous = _read_tool(con, ref)
                if previous is None:
                    _put_tool(con, ToolRecord(ref, "MissingResultAttachment", _dumps({"path": file}),
                                              "outcome_unknown", None, None, None))

    def commit_recovery(
        self, owner: DbOwner, decision: RecoveryDecision, expected_revision: int,
        checkpoint: Checkpoint,
    ) -> RecoveryReceipt:
        """提交用户提供的恢复证据。记录来源始终是用户核实，runner 的认证回执另有独立入口。"""
        from .recovery import repairToolPairs

        def body(con: "sqlite3.Connection") -> RecoveryReceipt:
            if (not decision.decision_id or len(decision.decision_id) > 256
                    or not decision.explanation.strip() or checkpoint.session_id != self._session_id):
                raise StoreError("恢复决定身份、说明或会话不合法。")
            payload = asdict(decision)
            row = con.execute("SELECT json FROM decisions WHERE id=?", (decision.decision_id,)).fetchone()
            if row is not None:
                prior = _loads(row[0])
                if prior.get("request") != payload:
                    raise StoreError("恢复决定 ID 幂等冲突：同 ID 内容不符，拒绝。")
                return RecoveryReceipt(int(prior["revision"]), True, decision.new_run)
            revision = _next_revision(con, expected_revision, "revision 冲突，恢复决定未提交。")
            if decision.action == "resolve":
                scope, separator, call_id = decision.target.partition(":")
                record = _read_tool(con, ToolRef(scope, call_id)) if separator else None
                if record is None or record.state != "outcome_unknown":
                    raise StoreError("只允许处理尚未核实的操作。")
                _put_tool(con, replace(record, state="result_committed",
                                      result="[用户处理未决操作] " + decision.explanation,
                                      decision_ref=decision.decision_id))
                if record.name == "RecoveryMaterial":
                    run_id = _loads(record.args).get("runId")
                    for run in _all_runs(con):
                        if run.run_ref.run_id == run_id and run.status in {"completed", "failed", "canceled"}:
                            _put_run(con, replace(run, snapshot={**run.snapshot,
                                      "recovery_material_accepted": decision.decision_id}))
                if record.name == "MissingResultAttachment":
                    path = _loads(record.args).get("path")
                    accepted = _read_meta(con, "recovery_accepted_missing") or {}
                    accepted[str(path)] = {"decision_ref": decision.decision_id,
                                           "digest": (_read_meta(con, "attachments") or {}).get(str(path)),
                                           "explanation": decision.explanation}
                    _put_meta(con, "recovery_accepted_missing", accepted)
            elif decision.action == "decide":
                runs = [run for run in _all_runs(con) if run.run_ref.task_id == decision.target]
                unknown = [run for run in runs if run.status == "unknown"]
                if (len(unknown) != 1 or runs[-1].run_ref != unknown[0].run_ref
                        or decision.status not in {"completed", "failed", "canceled"}):
                    raise StoreError("只能对唯一结果未知的运行作 completed/failed/canceled 人工核实。")
                run = unknown[0]
                self._save_recovered_run(con, owner, run, decision.status,
                                         "[用户核实] " + decision.explanation, decision=decision)
                for record in _all_tools(con):
                    if (record.name == "Bash" and record.intent is not None
                            and record.intent.run_ref == run.run_ref and record.state == "outcome_unknown"):
                        _put_tool(con, replace(record, state="result_committed",
                                  result="[用户核实执行结果，非runner收据] " + decision.explanation,
                                  decision_ref=decision.decision_id))
            elif decision.action == "continue":
                if (decision.new_run is None or any(record.state != "result_committed" for record in _all_tools(con))
                        or any(run.status == "unknown" for run in _all_runs(con)) or self._check_attachments(con)[0]):
                    raise StoreError("继续执行缺少新身份或仍有未决工具/运行/附件。")
                prior_run = next((r for r in reversed(_all_runs(con)) if r.run_ref.task_id == decision.target), None)
                if prior_run is None or prior_run.status != "interrupted" or prior_run.kind not in {"agent", "fork"}:
                    raise StoreError("只允许显式继续已中断的代理。")
                if (decision.new_run.task_id != prior_run.run_ref.task_id
                        or _read_run(con, decision.new_run) is not None):
                    raise StoreError("继续执行的新run身份冲突。")
                # 派发之前保存一次性继续许可，许可提交后才开始新的执行。
                # 当前所有者若就此退出，表示执行结果待核实，恢复流程沿原身份继续查询。
                snapshot = {**prior_run.snapshot, "continuation_of": asdict(prior_run.run_ref),
                            "decision_ref": decision.decision_id, "phase": "continuation-authorized"}
                snapshot.pop("background_execution", None)
                _put_run(con, RunRecord(decision.new_run, prior_run.kind, "unknown", False, snapshot))
            else:
                raise StoreError("未知恢复决定。")
            messages = repairToolPairs(list(checkpoint.messages), tuple(_all_tools(con)))
            messages.append({"role": "user", "content": "[用户恢复决定] " + decision.command})
            archive.save_projection(con, self._session_id, "main", messages)
            _save_checkpoint(con, checkpoint, revision, tuple(messages))
            con.execute("INSERT INTO decisions VALUES (?,?)", (decision.decision_id,
                        _dumps({"request": payload, "revision": revision})))
            return RecoveryReceipt(revision, False, decision.new_run)

        return self._atomic(owner, body)

    def load_recovery_view(self) -> RecoveryView:
        """通过同一一致视图读取会话及关联附件摘要，供恢复前核对。"""
        con = self._require_con()
        owner = self._owner
        if owner is None:
            raise StoreError("会话所有权尚未建立。")

        with sqlite_port._transaction(con, readonly=True):
            checkpoint = _read_checkpoint(con)
            marker = _read_meta(con, "foreground_recovery")
            attempt = None
            if isinstance(marker, dict) and isinstance(input_id := marker.get("input"), str):
                saved = _read_meta(con, _recovery_attempt_key(input_id))
                if saved is not None:
                    attempt = _decode_recovery_attempt(input_id, saved)
            return RecoveryView(
                owner=owner,
                checkpoint=checkpoint,
                tool_records=tuple(_all_tools(con)),
                runs=tuple(_all_runs(con)),
                pending_events=tuple(_pending_events(con)),
                missing_attachments=tuple(self._check_attachments(con)[0]),
                decisions=tuple(_loads(row[0]) for row in con.execute("SELECT json FROM decisions ORDER BY rowid")),
                foreground_recovery=marker,
                recovery_attempt=attempt,
            )

    def read_pending_events(self) -> tuple[OutboxEvent, ...]:
        return tuple(_pending_events(self._require_con()))

    def add_attachment(self, owner: DbOwner, file: str, digest: str) -> None:
        """登记工具结果附件的摘要，以便恢复时发现文件缺失或变化。"""

        with self._write(owner) as con:
            files = _read_meta(con, "attachments") or {}
            files[file] = digest
            _put_meta(con, "attachments", files)

    def _check_attachments(self, con: "sqlite3.Connection") -> tuple[list[str], dict[str, str]]:
        """同一快照返回缺失路径和登记表，已核实过的路径可直接用原摘要核对。"""
        files = _read_meta(con, "attachments") or {}
        missing: list[str] = []
        accepted = _read_meta(con, "recovery_accepted_missing") or {}
        for name, digest in dict(files).items():
            file = str(name)
            previous = accepted.get(file)
            if isinstance(previous, dict) and previous.get("digest") == digest:
                continue
            try:
                if hashlib.sha256(Path(file).read_bytes()).hexdigest() == digest:
                    continue
            except OSError:
                pass
            missing.append(file)
        return missing, files

    def close(self, owner: DbOwner) -> None:
        """停止该存储端的写入，只释放仍归本实例持有的所有权。"""
        if self._closed:
            return
        try:
            self._atomic(owner, lambda db: _put_meta(db, "owner", None))
        finally:
            self._closed = True
            self._con = None
            self._resources.close()


def read_durable_state(session_dir: Path, runtime: RuntimeRecord) -> dict[str, Any]:
    """从 SQLite 只读加载会话状态。

    版本、归属或检查点校验失败时保留原数据，调用方收到明确错误。
    """
    return _read_state(session_dir, runtime, inspect=False)


def inspect_durable_session(session_dir: Path, runtime: RuntimeRecord) -> dict[str, Any]:
    """从固定路径上的同一读事务读取检查点、所有权和仍待完成的工作。"""
    return _read_state(session_dir, runtime, inspect=True)


@contextmanager
def _pinned_database(directory: Path, *, write: bool = False) -> Iterator["sqlite3.Connection"]:
    """固定已有会话目录，退出时先关闭数据库，再释放目录保护。事务由调用方控制。"""
    with PrivateDirectory(directory, readonly=True, anchor_file="session.db"):
        _verify_private_database_files(directory)
        with closing(connect_database(directory / "session.db", readonly=not write)) as con:
            yield con


def seal_durable_session(session_dir: Path, runtime: RuntimeRecord, *, cutoff_ms: int,
                         protected_paths: tuple[str, ...] | None = None) -> str | None:
    """仅对足够旧、无人持有且工作已结清的会话写入封存标记，阻止清理期间接管。"""
    assert_runtime_gate(runtime)
    directory = Path(session_dir)
    with _pinned_database(directory, write=True) as con:
        con.execute("BEGIN IMMEDIATE")
        _validate_current_schema(con, "清理目标的会话版本不兼容。")
        state, work_done = _validated_checkpoint(con)
        owner = _read_meta(con, "owner")
        if isinstance(owner, dict) and RealIdentityProvider().alive(_decode_owner(owner).identity):
            return None
        stamp = _read_meta(con, "updated_at")
        if not isinstance(stamp, (int, float)):
            stamp = max(file.stat().st_mtime_ns for file in directory.glob("session.db*") if file.is_file()) / 1_000_000
        if (stamp >= cutoff_ms or not _settled(state, work_done)
                or protected_paths is None and (_read_meta(con, "attachments") or {})
                or protected_paths is not None and any(Path(path).resolve().is_relative_to(directory.resolve())
                                                       for path in protected_paths)):
            return None
        nonce = uuid.uuid4().hex
        _put_meta(con, "pruned", nonce)
        _verify_private_database_files(directory)
        con.execute("COMMIT")
        return nonce


def read_prune_seal(session_dir: Path, runtime: RuntimeRecord) -> str | None:
    assert_runtime_gate(runtime)
    directory = Path(session_dir)
    with _pinned_database(directory) as con:
        con.execute("BEGIN")
        _validate_schema(con)
        identity = _read_meta(con, "identity")
        if not _compatible_identity(identity):
            raise VersionRejectError("清理目标的产品身份不匹配。")
        nonce = _read_meta(con, "pruned")
        return nonce if isinstance(nonce, str) and re.fullmatch(r"[0-9a-f]{32}", nonce) else None


def _read_state(session_dir: Path, runtime: RuntimeRecord, *, inspect: bool) -> dict[str, Any]:
    assert_runtime_gate(runtime)
    directory = Path(session_dir)
    db_file = directory / "session.db"
    if not db_file.is_file():
        message = "会话数据库不存在。" if inspect else "会话数据库不存在，拒绝恢复为空会话。"
        raise MissingCheckpointError(message)
    with _pinned_database(directory) as con:
        import sqlite3

        try:
            con.execute("BEGIN")
            _validate_current_schema(con)
            checkpoint, work_done = _validated_checkpoint(con)
            if inspect:
                owner = _read_meta(con, "owner")
                decoded = _decode_owner(owner) if isinstance(owner, dict) else None
                checkpoint = {"checkpoint": checkpoint, "owner": owner, "identity": _read_meta(con, "identity"),
                              "owner_alive": decoded is not None and RealIdentityProvider().alive(decoded.identity),
                              "runs": [asdict(run) for run in _all_runs(con)],
                              "tools": [asdict(record) for record in _all_tools(con)],
                              "pending_events": [asdict(event) for event in _pending_events(con)]}
                stamp = _read_meta(con, "updated_at")
                fallback = max(file.stat().st_mtime_ns for file in (
                    db_file, db_file.with_name("session.db-wal")) if file.exists()) // 1_000_000
                checkpoint["updated_at"] = stamp if isinstance(stamp, (int, float)) else fallback
                checkpoint["updated_at_source"] = "metadata" if stamp is not None else "database-mtime"
                checkpoint["attachments"] = _read_meta(con, "attachments")
                checkpoint["done"] = _settled(checkpoint["checkpoint"], work_done)
            _verify_private_database_files(directory)
            return checkpoint
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise CorruptDatabaseError("会话数据库损坏或不可读，拒绝恢复。") from exc


__all__ = ["DurableStore", "read_durable_state", "assert_runtime_gate"]
