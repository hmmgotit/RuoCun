"""Workspace grants, archived text ranges, and persistent history withdrawals."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..agent.runtime_context import isRuntimeContext
from ..session.archive import digest
from ..session.contract import RuntimeRecord, StoreError
from ..session.project_history import project_history
from .project_projection import history_version, memory_versions
from .project_store import (
    _RULE_CORRECTIONS,
    ProjectMemory,
    _workspace_key,
    retire_tool_origins,
)
from .secrets import findSecrets

if TYPE_CHECKING:
    import sqlite3

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS history_workspaces (
       owner TEXT PRIMARY KEY, path TEXT NOT NULL, enabled_since INTEGER NOT NULL,
       signing_key BLOB NOT NULL, cloud_generation TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS history_grants (
       owner TEXT, reader TEXT, path TEXT NOT NULL, PRIMARY KEY(owner, reader))""",
    """CREATE TABLE IF NOT EXISTS history_origins (
       owner TEXT, session_id TEXT, message_id TEXT, role TEXT NOT NULL, timestamp_ms INTEGER NOT NULL,
       kind TEXT NOT NULL, turn_message TEXT NOT NULL,
       PRIMARY KEY(owner, session_id, message_id))""",
    """CREATE TABLE IF NOT EXISTS history_spans (
       owner TEXT, session_id TEXT, message_id TEXT, start INTEGER, end INTEGER NOT NULL, text TEXT NOT NULL,
       PRIMARY KEY(owner, session_id, message_id, start),
       FOREIGN KEY(owner, session_id, message_id) REFERENCES history_origins ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS history_dependencies (
       owner TEXT, session_id TEXT, message_id TEXT, parent_session TEXT, parent_message TEXT,
       start INTEGER, end INTEGER, revision INTEGER NOT NULL,
       PRIMARY KEY(owner, session_id, message_id, parent_session, parent_message, start, end),
       FOREIGN KEY(owner, session_id, message_id) REFERENCES history_origins ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS history_forgotten_sessions (
       owner TEXT, session_id TEXT, PRIMARY KEY(owner, session_id))""",
    """CREATE TABLE IF NOT EXISTS history_live_cursors (
       owner TEXT, session_id TEXT, last_seq INTEGER NOT NULL, PRIMARY KEY(owner, session_id))""",
    """CREATE TABLE IF NOT EXISTS history_forgotten_ranges (
       owner TEXT, session_id TEXT, message_id TEXT, start INTEGER, end INTEGER,
       PRIMARY KEY(owner, session_id, message_id, start, end))""",
    """CREATE TABLE IF NOT EXISTS history_vectors (
       owner TEXT, signature TEXT, ref TEXT, session_id TEXT, message_id TEXT,
       start INTEGER, end INTEGER, cloud INTEGER NOT NULL, embedding TEXT NOT NULL,
       PRIMARY KEY(owner, signature, ref))""",
    "CREATE INDEX IF NOT EXISTS history_vector_ranges ON history_vectors(owner, session_id, message_id, start, end)",
    _RULE_CORRECTIONS,
)
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?<!\.)")
_MESSAGE_ID = re.compile(r"[0-9a-f]{16}-r[1-9]\d*v1")
_REFERENCE = re.compile(r"hr-([0-9a-f]{64})\.([A-Za-z0-9_-]{1,360})\.([0-9a-f]{32})")
_PRIVATE = re.compile(r"勿保存|不要(?:记住|记录|保存)|\boff the record\b|\bdo not (?:store|remember)\b", re.I)
_MEMORY_TOOLS = {"memoryread", "memorywrite", "archiveread"}
_MAX_CONTEXT = 4096
_SELECT = """
SELECT s.owner, s.session_id, s.message_id, s.start, s.end, s.text, o.role, o.timestamp_ms, o.kind,
       c.record, c.version, c.corrected_at
FROM history_spans s JOIN history_origins o USING (owner, session_id, message_id)
LEFT JOIN project_rule_corrections c ON c.owner=s.owner AND
    c.source_id=s.session_id || '/main/' || substr(o.turn_message, 1, length(o.turn_message)-2)
"""
_VISIBLE_DEPENDENCIES = """
AND NOT EXISTS (
  SELECT 1 FROM history_dependencies d
  LEFT JOIN history_spans p ON p.owner=d.owner AND p.session_id=d.parent_session
    AND p.message_id=d.parent_message AND p.start<=d.start AND p.end>=d.end
  LEFT JOIN history_origins parent ON parent.owner=d.owner AND parent.session_id=d.parent_session
    AND parent.message_id=d.parent_message
  LEFT JOIN project_rule_corrections r ON r.owner=d.owner AND
    r.source_id=d.parent_session || '/main/' || substr(parent.turn_message, 1, length(parent.turn_message)-2)
  WHERE d.owner=s.owner AND d.session_id=s.session_id AND d.message_id=s.message_id
    AND (p.owner IS NULL OR d.revision<>coalesce(r.version, 0))
)
"""


@dataclass(frozen=True, slots=True)
class HistoryRow:
    workspace: Path
    session_id: str
    message_id: str
    role: str
    start: int
    end: int
    text: str
    timestamp_ms: int
    superseded_by: str | None = None
    kind: str = "text"


@dataclass(frozen=True, slots=True)
class HistoryExcerpt(HistoryRow):
    ref: str = ""
    match_start: int = 0
    match_end: int = 0


@dataclass(frozen=True, slots=True)
class HistoryImport:
    added: int = 0
    existing: int = 0
    skipped: int = 0


@dataclass(frozen=True, slots=True)
class HistoryStatus:
    enabled: bool = False
    enabled_since_ms: int | None = None
    messages: int = 0
    readers: tuple[Path, ...] = ()
    cloud_allowed: bool = False


@dataclass(frozen=True, slots=True)
class _Range:
    owner: str
    session: str
    message: str
    start: int
    end: int


def _visible_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part["text"] for part in value if isinstance(part, dict) and
                         part.get("type") == "text" and isinstance(part.get("text"), str))
    return ""


def _safe_text(text: str) -> bool:
    return bool(text.strip() and "\0" not in text and "[REDACTED]" not in text and not findSecrets(text))


def _message_text(message: dict[str, Any], ineligible_calls: set[str], local_prefix: str) -> str:
    role = message.get("role")
    if role == "assistant":
        protected = any(not ref.startswith(local_prefix) for ref, _ in memory_versions([message]))
        pieces = [] if protected else [_visible_text(message.get("content"))]
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                continue
            name = call["function"].get("name")
            arguments = call["function"].get("arguments")
            if not isinstance(name, str):
                continue
            if name.casefold() in _MEMORY_TOOLS:
                if isinstance(call.get("id"), str):
                    ineligible_calls.add(call["id"])
            elif not protected and isinstance(arguments, str):
                pieces.append(f"{name} {arguments}")
        return "\n".join(piece for piece in pieces if piece)
    if role == "tool" and message.get("tool_call_id") not in ineligible_calls:
        text = _visible_text(message.get("content"))
        if "[[ruocun-" not in text and all(ref.startswith(local_prefix) for ref, _ in memory_versions([message])):
            return text
    return ""


def _candidates(
    records: list[dict[str, Any]], inputs: dict[str, Any], owner: str,
) -> Iterator[tuple[dict[str, Any], str, str]]:
    turn_message = ""
    ineligible_calls: set[str] = set()
    for record in records:
        message = record["message"]
        if isRuntimeContext(message):
            continue
        if message.get("role") == "user":
            original = record.get("original", inputs.get(digest(message.get("content"))))
            text = _visible_text(original)
            accepted = original is not None and not _PRIVATE.search(text) and (not text or _safe_text(text))
            turn_message = record["id"] if accepted else ""
            ineligible_calls.clear()
        else:
            text = _message_text(message, ineligible_calls, f"hr-{owner}.")
        if record["selected"] and message.get("role") in ("user", "assistant", "tool"):
            yield record, text if turn_message and _safe_text(text) else "", turn_message


def _to_row(source: Path, row: sqlite3.Row) -> HistoryRow:
    superseded = None
    if row["record"]:
        when = datetime.fromtimestamp(row["corrected_at"], timezone.utc).isoformat()
        superseded = f"{row['record']} v{row['version']} ({when})"
    return HistoryRow(source, row["session_id"], row["message_id"], row["role"], row["start"], row["end"],
                      row["text"], row["timestamp_ms"], superseded, row["kind"])


def _visible_ranges(length: int, forgotten: Iterable[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    position = 0
    for start, end in forgotten:
        if position < start:
            yield position, start
        position = max(position, end)
    if position < length:
        yield position, length


def _configured_cloud_generation(conn: sqlite3.Connection, owner: str) -> str:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='pm_vector_config' AND type='table'").fetchone():
        return ""
    row = conn.execute("SELECT generation FROM pm_vector_config WHERE owner=? AND mode='remote'", (owner,)).fetchone()
    return str(row[0]) if row else ""


def _cloud_allowed(conn: sqlite3.Connection, source: sqlite3.Row, generation: str | None = None) -> bool:
    approved = source["cloud_generation"]
    return bool(approved and (generation is None or generation == approved)
                and _configured_cloud_generation(conn, source["owner"]) == approved)


def _signature(key: bytes, owner: str, payload: str) -> str:
    return hmac.digest(key, f"{owner}.{payload}".encode("ascii"), "sha256").hex()[:32]


def _encode(origin: _Range, key: bytes) -> str:
    body = json.dumps([origin.session, origin.message, origin.start, origin.end], separators=(",", ":"))
    payload = base64.urlsafe_b64encode(body.encode("ascii")).decode("ascii").rstrip("=")
    return f"hr-{origin.owner}.{payload}.{_signature(key, origin.owner, payload)}"


class HistoryStore:
    def __init__(self, project: ProjectMemory) -> None:
        self.project = project
        self._signers: dict[Path, tuple[str, bytes]] = {}

    @contextmanager
    def _connection(self, *, create: bool = False, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        if not create and not self.project._database.is_file():
            yield None
            return
        with self.project._connection(create=create, write=write) as conn:
            if create:
                for statement in _SCHEMA:
                    conn.execute(statement)
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='history_workspaces'").fetchone()
            yield conn if exists else None

    @property
    def enabled(self) -> bool:
        with self._connection() as conn:
            return conn is not None and self._owner(conn) is not None

    def _owner(self, conn: sqlite3.Connection) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute("SELECT * FROM history_workspaces WHERE owner=?",
                                               (self.project.workspace_key,)).fetchone()
        return row

    def enable(self) -> bool:
        with self._connection(create=True, write=True) as conn:
            assert conn is not None
            return bool(conn.execute("INSERT OR IGNORE INTO history_workspaces VALUES (?,?,?,?,'')",
                         (self.project.workspace_key, str(self.project.cwd), time.time_ns() // 1_000_000,
                          secrets.token_bytes(32))).rowcount)

    def status(self) -> HistoryStatus:
        with self._connection() as conn:
            if conn is None or (owner := self._owner(conn)) is None:
                return HistoryStatus()
            key = owner["owner"]
            count = conn.execute("""SELECT count(*) FROM history_origins o WHERE owner=? AND EXISTS(
                SELECT 1 FROM history_spans s WHERE s.owner=o.owner AND s.session_id=o.session_id
                AND s.message_id=o.message_id)""", (key,)).fetchone()[0]
            grants = conn.execute("SELECT path FROM history_grants WHERE owner=? ORDER BY path", (key,))
            return HistoryStatus(True, owner["enabled_since"], count, tuple(Path(g[0]) for g in grants),
                                 _cloud_allowed(conn, owner))

    def _path(self, given: Path) -> Path:
        return (self.project.cwd / given).resolve()

    def grant(self, reader: Path) -> bool:
        path = self._path(reader)
        target = _workspace_key(path)
        key = self.project.workspace_key
        if target == key:
            raise ValueError("不能授权当前工作区。")
        with self._connection(write=True) as conn:
            if conn is None or self._owner(conn) is None:
                raise ValueError("请先开启当前工作区的历史搜索。")
            return bool(conn.execute("INSERT OR IGNORE INTO history_grants VALUES (?,?,?)",
                                     (key, target, str(path))).rowcount)

    def revoke(self, reader: Path) -> bool:
        path = self._path(reader)
        with self._connection(write=True) as conn:
            return conn is not None and bool(conn.execute("DELETE FROM history_grants WHERE owner=? AND path=?",
                                                           (self.project.workspace_key, str(path))).rowcount)

    def _source(self, conn: sqlite3.Connection, owner: str) -> sqlite3.Row | None:
        reader = self.project.workspace_key
        entry: sqlite3.Row | None = conn.execute("""SELECT * FROM history_workspaces w WHERE w.owner=? AND (w.owner=? OR EXISTS(
            SELECT 1 FROM history_grants g WHERE g.owner=w.owner AND g.reader=?))""",
            (owner, reader, reader)).fetchone()
        if entry is not None and owner != reader:
            try:
                if _workspace_key(Path(entry["path"])) != owner:
                    return None
            except (OSError, ValueError):
                return None
        return entry

    def _source_key(self, source: Path | None) -> str | None:
        try:
            return self.project.workspace_key if source is None else _workspace_key(self._path(source))
        except (OSError, ValueError):
            return None

    def cloud_allowed(self, source: Path | None = None, *, generation: str | None = None) -> bool:
        key = self._source_key(source)
        with self._connection() as conn:
            entry = self._source(conn, key) if conn is not None and key else None
            return conn is not None and entry is not None and _cloud_allowed(conn, entry, generation)

    def set_cloud_allowed(self, allowed: bool, *, generation: str | None = None) -> bool:
        with self._connection(write=True) as conn:
            if conn is None or self._owner(conn) is None:
                raise ValueError("请先开启当前工作区的历史搜索。")
            key = self.project.workspace_key
            current = _configured_cloud_generation(conn, key) if allowed else ""
            if allowed and (not current or generation is not None and generation != current):
                raise ValueError("请先为当前工作区配置要授权的远端向量服务。")
            changed = conn.execute("UPDATE history_workspaces SET cloud_generation=? WHERE owner=? AND cloud_generation<>?",
                                   (current, key, current)).rowcount
            if changed or not allowed:
                conn.execute("DELETE FROM history_vectors WHERE owner=? AND cloud=1", (key,))
            return bool(changed)

    def rows(self, source: Path | None = None, *, complete_turns: bool = False) -> tuple[HistoryRow, ...]:
        key = self._source_key(source)
        with self._connection() as conn:
            entry = self._source(conn, key) if conn is not None and key else None
            if conn is None or entry is None:
                return ()
            path = Path(entry["path"])
            self._signers[path] = entry["owner"], entry["signing_key"]
            # A partial turn cannot reliably distinguish a controller request from its data.
            # Explicit archive lookups still return every authorized surviving range.
            intact = """AND NOT EXISTS (SELECT 1 FROM history_forgotten_ranges f
                WHERE f.owner=s.owner AND f.session_id=s.session_id AND f.message_id IN (o.turn_message,s.message_id))
                """ if complete_turns else ""
            records = conn.execute(_SELECT + "WHERE s.owner=? " + _VISIBLE_DEPENDENCIES + intact
                                   + "ORDER BY o.timestamp_ms, o.rowid, s.start", (key,))
            return tuple(_to_row(path, row) for row in records)

    def reference(self, row: HistoryRow, start: int | None = None, end: int | None = None) -> str:
        first = row.start if start is None else start
        last = row.end if end is None else end
        if not row.start <= first < last <= row.end:
            raise ValueError("引用必须位于原文范围内。")
        if row.workspace in self._signers:
            owner, signer = self._signers[row.workspace]
        else:
            key = self._source_key(row.workspace)
            with self._connection() as conn:
                entry = self._source(conn, key) if conn is not None and key else None
                if entry is None:
                    raise ValueError("无法引用当前工作区无权读取的历史。")
                owner, signer = entry["owner"], entry["signing_key"]
        return _encode(_Range(owner, row.session_id, row.message_id, first, last), signer)

    def _parse_ref(
        self, conn: sqlite3.Connection, ref: str, sources: dict[str, sqlite3.Row | None],
    ) -> tuple[_Range, sqlite3.Row] | None:
        syntax = _REFERENCE.fullmatch(ref)
        if syntax is None:
            return None
        owner, payload, signature = syntax.groups()
        if owner not in sources:
            sources[owner] = self._source(conn, owner)
        source = sources[owner]
        if source is None or not hmac.compare_digest(signature, _signature(source["signing_key"], owner, payload)):
            return None
        try:
            session, message, start, end = json.loads(base64.b64decode(payload + "=" * (-len(payload) % 4),
                                                                       altchars=b"-_", validate=True))
        except (ValueError, TypeError, binascii.Error):
            return None
        if (not isinstance(session, str) or not _SESSION_ID.fullmatch(session) or
                not isinstance(message, str) or not _MESSAGE_ID.fullmatch(message) or
                type(start) is not int or type(end) is not int or not 0 <= start < end <= 2**63-1):
            return None
        return _Range(owner, session, message, start, end), source

    def _resolve(
        self, conn: sqlite3.Connection, ref: str, sources: dict[str, sqlite3.Row | None],
    ) -> tuple[_Range, sqlite3.Row, sqlite3.Row] | None:
        parsed = self._parse_ref(conn, ref, sources)
        if parsed is None:
            return None
        origin, source = parsed
        row = conn.execute(_SELECT + """WHERE s.owner=? AND s.session_id=? AND s.message_id=?
                           AND s.start<=? AND s.end>=?""" + _VISIBLE_DEPENDENCIES,
                           (origin.owner, origin.session, origin.message, origin.start, origin.end)).fetchone()
        return (origin, source, row) if row is not None else None

    def _dependencies(
        self, conn: sqlite3.Connection, message: dict[str, Any], key: str, sources: dict[str, sqlite3.Row | None],
    ) -> list[tuple[_Range, int]] | None:
        parents = []
        for ref, version in memory_versions([message]):
            if not ref.startswith(f"hr-{key}."):
                return None
            resolved = self._resolve(conn, ref, sources)
            if resolved is None:
                return None
            origin, source, row = resolved
            if version != history_version(_to_row(Path(source["path"]), row).superseded_by):
                return None
            parents.append((origin, row["version"] or 0))
        return parents

    def _save_dependencies(
        self, conn: sqlite3.Connection, identity: tuple[str, str, str], parents: list[tuple[_Range, int]],
    ) -> None:
        for origin, revision in parents:
            conn.execute("INSERT OR IGNORE INTO history_dependencies VALUES (?,?,?,?,?,?,?,?)",
                         (*identity, origin.session, origin.message, origin.start, origin.end, revision))
            # Flatten dependencies within the same source workspace. Reads can then
            # revalidate the full chain using a single snapshot, without recursion.
            conn.execute("""INSERT OR IGNORE INTO history_dependencies
                SELECT ?, ?, ?, parent_session, parent_message, start, end, revision FROM history_dependencies
                WHERE owner=? AND session_id=? AND message_id=?""",
                (*identity, origin.owner, origin.session, origin.message))

    def permitted_refs(self, refs: Iterable[str], *, historical: bool = False) -> set[str]:
        with self._connection() as conn:
            if conn is None:
                return set()
            sources: dict[str, sqlite3.Row | None] = {}
            return {ref for ref in refs if (result := self._resolve(conn, ref, sources)) is not None
                    and (historical or result[2]["record"] is None)}

    def permits(self, ref: str, *, historical: bool = False) -> bool:
        return ref in self.permitted_refs((ref,), historical=historical)

    def read(self, ref: str, *, context: int = 250) -> HistoryExcerpt | None:
        if type(context) is not int or not 0 <= context <= _MAX_CONTEXT:
            raise ValueError("上下文长度须在 0 至 4096 之间。")
        with self._connection() as conn:
            result = self._resolve(conn, ref, {}) if conn is not None else None
            if result is None:
                return None
            origin, source, raw = result
            row = _to_row(Path(source["path"]), raw)
            start, end = max(row.start, origin.start - context), min(row.end, origin.end + context)
            context_ref = _encode(replace(origin, start=start, end=end), source["signing_key"])
            return HistoryExcerpt(row.workspace, row.session_id, row.message_id, row.role, start, end,
                                  row.text[start-row.start:end-row.start], row.timestamp_ms, row.superseded_by, row.kind,
                                  context_ref, origin.start, origin.end)

    def capture(self, runtime: RuntimeRecord, session_id: str) -> HistoryImport:
        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("会话 ID 无效。")
        with self._connection() as conn:
            owner = self._owner(conn) if conn is not None else None
            if conn is None or owner is None:
                return HistoryImport()
            cursor = conn.execute("SELECT last_seq FROM history_live_cursors WHERE owner=? AND session_id=?",
                                  (owner["owner"], session_id)).fetchone()
        return self._import_session(self._session_directory(), runtime, session_id, owner["enabled_since"], None,
                                    after_seq=int(cursor[0]) if cursor else 0)

    def _session_directory(self) -> Path:
        workspace = os.path.normcase(str(self.project.cwd))
        return self.project.user_root / "sessions" / hashlib.sha256(workspace.encode()).hexdigest()[:20]

    def backfill(self, runtime: RuntimeRecord, session_ids: Sequence[str] = (), since_ms: int | None = None,
                 until_ms: int | None = None) -> HistoryImport:
        if isinstance(session_ids, (str, bytes)) or any(
            not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid) for sid in session_ids
        ):
            raise ValueError("补录只接受本项目的会话 ID。")
        if (any(type(bound) is not int or bound < 0 for bound in (since_ms, until_ms) if bound is not None) or
                since_ms is not None and until_ms is not None and since_ms >= until_ms):
            raise ValueError("补录时间范围无效。")
        if not self.enabled:
            raise ValueError("请先开启当前工作区的历史搜索。")
        base = self._session_directory()
        sessions = dict.fromkeys(session_ids) if session_ids else (
            sorted(child.name for child in base.iterdir() if child.is_dir()) if base.is_dir() else ())
        added = existing = skipped = 0
        for session in sessions:
            count = self._import_session(base, runtime, session, since_ms, until_ms)
            added += count.added
            existing += count.existing
            skipped += count.skipped
        return HistoryImport(added, existing, skipped)

    def _import_session(self, base: Path, runtime: RuntimeRecord, session: str, since_ms: int | None,
                        until_ms: int | None, *, after_seq: int | None = None) -> HistoryImport:
        project = self.project
        try:
            if _workspace_key(project.cwd) != project.workspace_key:
                return HistoryImport(skipped=1)
            with self._connection() as conn:
                reused_path = conn is not None and conn.execute(
                    "SELECT 1 FROM history_workspaces WHERE path=? AND owner<>? LIMIT 1",
                    (str(project.cwd), project.workspace_key),
                ).fetchone() is not None
            history = project_history(base, project.cwd, session, runtime, since_ms=since_ms,
                                      until_ms=until_ms, text_inputs=True, after_seq=after_seq or 0,
                                      reject_unbound=reused_path)
        except (StoreError, OSError):
            history = None
        if history is None:
            return HistoryImport(skipped=1)
        records, inputs = history
        if not records:
            return HistoryImport()
        added = existing = skipped = 0
        key = project.workspace_key
        with self._connection(write=True) as conn:
            assert conn is not None
            if conn.execute("SELECT 1 FROM history_forgotten_sessions WHERE owner=? AND session_id=?",
                            (key, session)).fetchone():
                return HistoryImport(skipped=1)
            sources: dict[str, sqlite3.Row | None] = {}
            for record, text, turn_message in _candidates(records, inputs, key):
                message = record["message"]
                message_id = record["id"]
                if not text or not _MESSAGE_ID.fullmatch(message_id):
                    skipped += 1
                    continue
                identity = key, session, message_id
                role = message["role"]
                parents = self._dependencies(conn, message, key, sources) if role in {"assistant", "tool"} else []
                if parents is None:
                    skipped += 1
                    continue
                kind = "tool_call" if role == "assistant" and not _visible_text(message.get("content")) else "text"
                insert = conn.execute("INSERT OR IGNORE INTO history_origins VALUES(?,?,?,?,?,?,?)",
                                      (*identity, role, record["created_at"], kind, turn_message))
                if not insert.rowcount:
                    existing += 1
                    continue
                forgotten = conn.execute("""SELECT start,end FROM history_forgotten_ranges
                    WHERE owner=? AND session_id=? AND message_id=? ORDER BY start""", identity)
                spans = list(_visible_ranges(len(text), (tuple(row) for row in forgotten)))
                conn.executemany("INSERT INTO history_spans VALUES (?,?,?,?,?,?)",
                                 ((*identity, start, end, text[start:end]) for start, end in spans))
                self._save_dependencies(conn, identity, parents)
                added += bool(spans)
                skipped += not spans
            if after_seq is not None:
                conn.execute("""INSERT INTO history_live_cursors VALUES (?,?,?) ON CONFLICT(owner,session_id)
                    DO UPDATE SET last_seq=max(last_seq,excluded.last_seq)""", (key, session, records[-1]["raw_seq"]))
        return HistoryImport(added, existing, skipped)

    def forget(self, ref: str) -> bool:
        with self._connection(write=True) as conn:
            if conn is None or (result := self._parse_ref(conn, ref, {})) is None:
                return False
            origin, _ = result
            if origin.owner != self.project.workspace_key:
                return False
            key = origin.owner, origin.session, origin.message
            start, end = origin.start, origin.end
            spans = conn.execute("""SELECT * FROM history_spans WHERE owner=? AND session_id=? AND message_id=?
                                 AND start<? AND end>?""", (*key, end, start)).fetchall()
            if not spans:
                return False
            retire_tool_origins(conn, *key)
            conn.execute("INSERT OR IGNORE INTO history_forgotten_ranges VALUES(?,?,?,?,?)", (*key, start, end))
            conn.execute("""DELETE FROM history_spans WHERE owner=? AND session_id=? AND message_id=?
                         AND start<? AND end>?""", (*key, end, start))
            for span in spans:
                for first, last in ((span["start"], start), (end, span["end"])):
                    if first < last:
                        remaining = span["text"][first-span["start"]:last-span["start"]]
                        conn.execute("INSERT INTO history_spans VALUES (?,?,?,?,?,?)", (*key, first, last, remaining))
            conn.execute("""DELETE FROM history_vectors WHERE owner=? AND session_id=? AND message_id=?
                         AND start<? AND end>?""", (*key, end, start))
            return True

    def forget_session(self, session_id: str) -> bool:
        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("会话 ID 无效。")
        with self._connection(write=True) as conn:
            if conn is None or self._owner(conn) is None:
                return False
            key = self.project.workspace_key, session_id
            retire_tool_origins(conn, *key)
            changed = conn.execute("INSERT OR IGNORE INTO history_forgotten_sessions VALUES (?,?)", key).rowcount
            conn.execute("DELETE FROM history_origins WHERE owner=? AND session_id=?", key)
            conn.execute("DELETE FROM history_vectors WHERE owner=? AND session_id=?", key)
            conn.execute("DELETE FROM history_live_cursors WHERE owner=? AND session_id=?", key)
            return bool(changed)

    def read_vectors(self, source: Path | None, signature: str, refs: Iterable[str]) -> dict[str, list[float]]:
        key = self._source_key(source)
        result: dict[str, list[float]] = {}
        with self._connection() as conn:
            if conn is None or key is None or (entry := self._source(conn, key)) is None:
                return result
            pending = set(refs)
            records = conn.execute("SELECT ref,embedding FROM history_vectors WHERE owner=? AND signature=? "
                                   "AND (cloud=0 OR ?=1)", (key, signature, int(_cloud_allowed(conn, entry))))
            for row in records:
                if row["ref"] in pending:
                    result[row["ref"]] = json.loads(row["embedding"])
        return result

    def save_vectors(self, source: Path | None, signature: str, values: dict[str, list[float]], *,
                     cloud: bool, cloud_generation: str | None = None) -> None:
        key = self._source_key(source)
        with self._connection(write=True) as conn:
            if conn is None or key is None or (entry := self._source(conn, key)) is None:
                return
            if cloud and not _cloud_allowed(conn, entry, cloud_generation):
                return
            sources: dict[str, sqlite3.Row | None] = {key: entry}
            for ref, vector in values.items():
                result = self._resolve(conn, ref, sources)
                if result is None or result[0].owner != key:
                    continue
                origin = result[0]
                conn.execute("INSERT OR REPLACE INTO history_vectors VALUES (?,?,?,?,?,?,?,?,?)",
                             (key, signature, ref, origin.session, origin.message, origin.start, origin.end,
                              int(cloud), json.dumps(vector, allow_nan=False, separators=(",", ":"))))

    def clear_vectors(self) -> None:
        with self._connection(write=True) as conn:
            if conn is not None:
                conn.execute("DELETE FROM history_vectors WHERE owner=?", (self.project.workspace_key,))
