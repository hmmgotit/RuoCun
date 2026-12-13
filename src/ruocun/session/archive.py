"""在会话已有的 SQLite 事务中追加不可变的原文片段，并记录当前上下文如何引用它们。

模型继续使用压缩后的上下文，回查和分支可按引用读取原文。压缩结果和原文归档同事务保存，避免只留下摘要却丢掉回查入口。
原文按执行范围保存，模型投影通过来源引用关联原文。
"""

from __future__ import annotations

import copy
import hashlib
import re
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing
from functools import partial
from itertools import chain
from pathlib import Path
from time import time_ns
from typing import TYPE_CHECKING, Any, Literal

from .contract import ArchiveImport, ArchiveRewrite, StoreError, _digest, _json_bytes
from .sqlite_port import _UPSERT_META
from .sqlite_port import _read_meta as _read

if TYPE_CHECKING:
    import sqlite3

_DERIVED = frozenset({"summary", "prune"})
_METADATA = {"imageDelivered", "responseItems", "reasoning_content", "reasoning_details"}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SPILL = re.compile(r"\[完整输出 [^\r\n]*?已落盘:(.*?) —— 需要完整内容时用 Read")


def canonical(value: Any) -> str:
    return _json_bytes(value).decode("utf-8")


digest = _digest


def archiveIdForRange(messages: list[dict[str, Any]], start: int, end: int, kind: str,
                      namespace: str = "") -> str:
    """用命名范围、片段种类、位置和消息内容生成可供回查的短引用。"""
    return "d-" + digest([namespace, kind, start, end, messages])[:40]


def _put(con: "sqlite3.Connection", key: str, value: Any) -> None:
    con.execute(_UPSERT_META, (key, canonical(value)))


def _scope(scope: str) -> str:
    if not isinstance(scope, str) or not scope or len(scope) > 256:
        raise StoreError("归档执行范围无效。")
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]


def _record_key(scope: str, identity: str) -> str:
    if not isinstance(identity, str) or not _ID.fullmatch(identity):
        raise StoreError("归档 ID 无效；只接受当前范围内的记录身份。")
    return f"archive:record:{_scope(scope)}:{identity}"


def _projection_key(scope: str) -> str:
    return "archive:projection:" + _scope(scope)


def _display(child: Any) -> Any:
    if isinstance(child, dict):
        return {key: ("[图片负载保留在归档JSON中]" if key in {"base64", "imageData"} else _display(item))
                for key, item in child.items()}
    if isinstance(child, list):
        return [_display(item) for item in child]
    if isinstance(child, str) and child.startswith("data:image/"):
        return "[内联图片负载保留在归档JSON中]"
    return child


def manifest(con: "sqlite3.Connection", session_id: str) -> dict[str, Any]:
    value = _read(con, "archive:manifest")
    if value is None:
        return {"format": 1, "session_id": session_id, "scopes": {}, "scope_order": []}
    if not isinstance(value, dict) or value.get("format") != 1 or value.get("session_id") != session_id:
        raise StoreError("归档格式或会话身份不兼容。")
    if not isinstance(value.get("scopes"), dict):
        raise StoreError("归档范围清单损坏。")
    return value


def _checked_record(con: "sqlite3.Connection | sqlite3.Cursor", scope: str, identity: str,
                    trail: frozenset[str] = frozenset(), *, check_sources: bool = False,
                    verified: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    if identity in trail:
        raise StoreError("归档来源循环，停止读取。")
    if verified is None or (value := verified.get(identity)) is None:
        value = _read(con, _record_key(scope, identity))
        if not isinstance(value, dict) or value.get("id") != identity or value.get("scope") != scope:
            raise StoreError("当前执行范围未找到归档或记录已损坏。")
        payload = value.copy()
        if payload.pop("digest", None) != digest(payload):
            raise StoreError("归档内容哈希不符，停止读取。")
        if verified is not None:
            verified[identity] = value
    if check_sources and value.get("kind") in _DERIVED:
        children = value.get("sources")
        if not isinstance(children, list) or not children:
            raise StoreError("派生归档缺少原文来源。")
    return value


def record(con: "sqlite3.Connection", scope: str, identity: str, trail: frozenset[str] = frozenset(), *,
           sources: bool = True) -> dict[str, Any]:
    value = _checked_record(con, scope, identity, trail, check_sources=sources)
    if sources and value.get("kind") in _DERIVED:
        fetch = partial(_checked_record, con, scope, trail=trail | {identity}, check_sources=True)
        for _ in _lineage(value["sources"], fetch, "归档来源循环，停止读取。", mode="derived"):
            pass
    return value


def _lineage(roots: Iterable[str], lookup: Callable[[str], dict[str, Any] | None], problem: str, *,
             mode: Literal["content", "history", "derived"] = "content") -> Iterator[tuple[str, dict[str, Any]]]:
    """按原文先于派生的顺序逐项核验。完整历史还需要保留元数据更新前的版本。"""
    done: set[str] = set()
    active: dict[str, tuple[dict[str, Any], Iterator[str]]] = {}
    pending = iter(roots)
    while True:
        for identity in pending:
            if identity in done:
                continue
            if identity in active or (item := lookup(identity)) is None:
                raise StoreError(problem)
            children: Iterable[str] = item.get("sources", ())
            if mode == "history" and item.get("previous"):
                children = chain(children, (item["previous"],))
            elif (mode == "content" and item["kind"] == "raw"
                  or mode == "derived" and item.get("kind") not in _DERIVED):
                children = ()
            if children != ():
                active[identity] = item, pending
                pending = iter(children)
                break
            done.add(identity)
            yield identity, item
        else:
            if not active:
                return
            identity, (item, pending) = active.popitem()
            done.add(identity)
            yield identity, item


def _insert(con: "sqlite3.Connection", scope: str, value: dict[str, Any], index: list[dict[str, Any]]) -> None:
    from ..memory.project_projection import memory_versions

    value = {**value, "scope": scope}
    value["digest"] = digest(value)
    key = _record_key(scope, value["id"])
    old = _read(con, key)
    if old is not None:
        if old != value:
            raise StoreError("不可变归档 ID 对应不同内容。")
        return
    _put(con, key, value)
    dependencies = memory_versions([value["message"]]) if "message" in value else ()
    index.append({key: value[key] for key in ("id", "kind", "created_at", "raw_seq", "version", "digest",
                                              "sources", "previous", "before_seq", "boundary", "origin_session",
                                              "origin_scope", "attachments") if key in value}
                 | ({"display_length": len(canonical(_display(value["message"])))} if "message" in value else {})
                 | ({"memory_versions": dependencies} if dependencies else {}))


def projection(con: "sqlite3.Connection", scope: str = "main") -> dict[str, Any]:
    return _verified_projection(con, scope)[0]


def _verified_projection(con: "sqlite3.Connection", scope: str,
                         verified: dict[str, dict[str, Any]] | None = None, *,
                         page: dict[str, dict[str, Any]] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    value = _read(con, _projection_key(scope))
    if value is None:
        return {"scope": scope, "revision": 0, "lineage": [], "messages_digest": digest([])}, []
    if not isinstance(value, dict) or value.get("scope") != scope or not isinstance(value.get("lineage"), list):
        raise StoreError("归档投影清单损坏。")
    with closing(con.cursor()) as cursor:
        messages = [(page[key] if page and key in page else _checked_record(cursor, scope, key, verified=verified))["message"]
                    for key in value["lineage"]]
    if value.get("messages_digest") != digest(messages):
        raise StoreError("归档投影哈希不符。")
    return value, messages


def _message_body(message: dict[str, Any]) -> dict[str, Any]:
    """同一原文允许更新投递信息，不允许原地更改正文。"""
    return {key: value for key, value in message.items() if key not in _METADATA}


def _append(con: "sqlite3.Connection", session: str, scope: str, state: dict[str, Any],
            refs: list[str], messages: Sequence[dict[str, Any]], original: list[dict[str, Any]]) -> None:
    # 仅原投影的前缀有旧版本，改写产生的新消息直接追加到目标引用列表。
    if len(messages) < len(original):
        raise StoreError("历史投影缩短必须提供明确归档改写映射。")
    namespace = digest([session, scope])[:16]
    for position, message in enumerate(messages):
        if position < len(original):
            # 同一写事务中刚核对过内容和哈希，只有元数据变动才需取出旧版本记录。
            if original[position] == message:
                continue
            previous = _checked_record(con, scope, refs[position])
            if _message_body(previous["message"]) != _message_body(message):
                raise StoreError("历史正文变更缺少明确来源映射，原归档保留。")
            if previous["kind"] != "raw":
                raise StoreError("派生消息元数据更新需要明确改写。")
            sequence, version = previous["raw_seq"], previous["version"] + 1
        else:
            previous = {}
            sequence, version = state["next_raw_seq"], 1
            state["next_raw_seq"] += 1
        identity = f"{namespace}-r{sequence}v{version}"
        value = {"id": identity, "kind": "raw", "raw_seq": sequence, "version": version,
                 "message": copy.deepcopy(message), "created_at": time_ns() // 1_000_000,
                 "origin_session": previous.get("origin_session", session),
                 "origin_scope": previous.get("origin_scope", scope)}
        attachments = _message_attachments(con, message, previous)
        if attachments:
            value["attachments"] = attachments
        if previous:
            value["previous"] = previous["id"]
            refs[position] = identity
        else:
            refs.append(identity)
        _insert(con, scope, value, state["index"])


def _referenced_attachments(registered: dict[str, str], aliases: dict[str, str], serialized: str) -> dict[str, str]:
    if not registered:
        return {}
    # 多个逻辑名指向同一物理附件时，倒序建立反向索引以保留首次登记的名字。
    names = {actual: name for name, actual in reversed(aliases.items()) if isinstance(actual, str)}
    return {name: fingerprint for physical, fingerprint in registered.items()
            if canonical(name := names.get(physical, physical))[1:-1] in serialized}


def _message_attachments(con: "sqlite3.Connection", message: dict[str, Any],
                         previous: dict[str, Any]) -> dict[str, str]:
    """只收录已有的工具落盘格式和确切的私有工作区路径。"""
    aliases = _read(con, "archive:attachment_aliases") or {}
    registered = _read(con, "attachments") or {}
    attachments = {**previous.get("attachments", {}), **_referenced_attachments(registered, aliases, canonical(message))}
    if message.get("role") == "tool" and isinstance(message.get("content"), str):
        identity = _read(con, "identity") or {}
        workspace = Path(identity.get("canonical_cwd", ""))
        allowed = {(workspace / ".ruocun" / name).absolute() for name in ("spill", "subagents")}
        for matched in _SPILL.finditer(message["content"]):
            file = Path(matched[1]).absolute()
            if file.parent not in allowed or file.resolve() != file or not file.name.endswith(".txt"):
                continue
            try:
                physical = Path(aliases.get(str(file), str(file)))
                info = physical.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise StoreError("归档引用不是普通工具输出文件。")
                attachments[str(file)] = hashlib.sha256(physical.read_bytes()).hexdigest()
            except OSError as error:
                raise StoreError("归档工具输出引用缺失，未确认保存。") from error
    if attachments:
        for path, fingerprint in attachments.items():
            physical = aliases.get(path, path)
            if physical in registered and registered[physical] != fingerprint:
                raise StoreError("归档附件内容已变化，保留原引用并停止保存。")
            registered[physical] = fingerprint
        _put(con, "attachments", registered)
    return attachments


def save_projection(con: "sqlite3.Connection", session: str, scope: str,
                    messages: list[dict[str, Any]], rewrite: ArchiveRewrite | None = None,
                    imported: ArchiveImport | None = None, *, legacy_gap: bool = False) -> None:
    """持久化层先在写事务内核对所有者，再保存会话视图及其对应归档。"""
    current = manifest(con, session)
    if scope not in current["scopes"]:
        current.setdefault("scope_order", list(current["scopes"])).append(scope)
    state = current["scopes"].setdefault(scope, {"revision": 0, "next_raw_seq": 1, "index": [],
                                                "legacy_gap": legacy_gap})
    prior, original = _verified_projection(con, scope)
    refs = prior["lineage"]
    if imported is not None:
        if refs or state["index"] or rewrite is not None:
            raise StoreError("只能将归档闭包导入新的空执行范围。")
        for saved in imported.records:
            payload = {k: v for k, v in saved.items() if k != "digest"}
            if saved.get("digest") != digest(payload):
                raise StoreError("导入归档内容哈希不符。")
            _insert(con, scope, payload, state["index"])
        refs = list(imported.lineage)
        original = [record(con, scope, identity)["message"] for identity in refs]
        if messages[:len(original)] != original:
            raise StoreError("分支归档闭包与目标投影不一致。")
        state["legacy_gap"] = imported.legacy_gap
        state["branch_source"] = imported.source_session
        state["next_raw_seq"] = 1 + max((item.get("raw_seq", 0) for item in state["index"]), default=0)
    expected = rewrite.expected_messages if rewrite is not None else messages
    _append(con, session, scope, state, refs, expected, original)
    del original
    if rewrite is not None:
        if len(rewrite.mapping) != len(messages) or rewrite.kind not in {"compact", "clear", "rewind", "prefix"}:
            raise StoreError("归档改写形状无效。")
        derived = {item.target_index: item for item in rewrite.derived}
        if len(derived) != len(rewrite.derived):
            raise StoreError("归档派生目标重复。")
        updated: list[str] = []
        for position, source in enumerate(rewrite.mapping):
            message = messages[position]
            if source is not None:
                if type(source) is not int or not 0 <= source < len(refs) or expected[source] != message:
                    raise StoreError("归档保留来源与候选消息不一致。")
                updated.append(refs[source])
            elif (item := derived.get(position)) is not None:
                if item.kind not in _DERIVED or not item.source_indices or any(
                        type(i) is not int or not 0 <= i < len(refs) for i in item.source_indices):
                    raise StoreError("派生来源范围无效。")
                value = {"id": item.id, "kind": item.kind, "sources": [refs[i] for i in item.source_indices],
                         "message": copy.deepcopy(message), "reason": item.reason,
                         "created_at": time_ns() // 1_000_000, "policy_version": 1}
                _insert(con, scope, value, state["index"])
                updated.append(item.id)
            elif message.get("role") == "system" and (rewrite.kind == "prefix" or
                    rewrite.kind == "compact" and str(message.get("content", "")).startswith("[当前任务清单]")):
                _append(con, session, scope, state, updated, [message], [])
            else:
                raise StoreError("新投影消息缺少原文或派生来源。")
        if rewrite.kind in {"clear", "rewind", "prefix"}:
            boundary = {"id": "b-" + digest([session, scope, state["revision"], rewrite.kind, messages])[:40],
                        "kind": "boundary", "boundary": rewrite.kind, "reason": rewrite.reason,
                        "sources": refs, "before_seq": state["next_raw_seq"], "created_at": time_ns() // 1_000_000}
            _insert(con, scope, boundary, state["index"])
        refs = updated
    state["revision"] += 1
    _put(con, "archive:manifest", current)
    revision = state["revision"]
    # 大消息摘要需要临时编码整个投影，先释放已写入的归档索引。
    del current, state
    _put(con, _projection_key(scope), {"scope": scope, "revision": revision,
                                      "lineage": refs, "messages_digest": digest(messages)})


def validate_projection(con: "sqlite3.Connection", session: str, scope: str,
                        messages: list[dict[str, Any]]) -> None:
    """核验活动视图及其短引用关系，跳过历史片段的正文。"""
    state = _archive_state(manifest(con, session), scope, "会话缺少归档范围清单。")
    index = _by_id(state["index"])
    if len(index) != len(state["index"]):
        raise StoreError("归档索引身份重复。")
    active = projection(con, scope)
    for _ in _lineage(active["lineage"], index.get, "归档来源缺失或循环。", mode="history"):
        pass
    if active["messages_digest"] != digest(messages) or active["revision"] != state["revision"]:
        raise StoreError("归档投影与会话检查点不一致。")


def _archive_state(current: dict[str, Any], scope: str, missing: str = "当前会话未登记此归档范围。") -> dict[str, Any]:
    state: dict[str, Any] | None = current["scopes"].get(scope)
    if state is None:
        raise StoreError(missing)
    return state


def list_archive(con: "sqlite3.Connection", session: str, scope: str = "main", *,
                 offset: int = 0, limit: int = 20) -> dict[str, Any]:
    end = _page_end(offset, limit, 100)
    state = _archive_state(manifest(con, session), scope)
    selected = state["index"][offset:end]
    for item in selected:
        _checked_record(con, scope, item["id"])
    values = [{key: value for key, value in item.items() if key not in {"sources", "previous", "digest"}}
              | {"source_count": len(item.get("sources", []))} for item in selected]
    return {"scope": scope, "revision": state["revision"], "items": values,
            "next_offset": end if end < len(state["index"]) else None, "legacy_gap": state["legacy_gap"]}


def list_scopes(con: "sqlite3.Connection", session: str) -> list[str]:
    current = manifest(con, session)
    scopes = current.get("scope_order", current["scopes"])
    if set(scopes) != current["scopes"].keys() or len(scopes) != len(current["scopes"]):
        raise StoreError("归档范围索引不一致。")
    return list(scopes)


def _page_end(offset: int, limit: int, maximum: int) -> int:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= maximum:
        raise StoreError("归档分页参数无效。")
    return offset + limit


def read_archive(con: "sqlite3.Connection", scope: str, identity: str, *,
                 offset: int = 0, limit: int = 4096) -> dict[str, Any]:
    end = _page_end(offset, limit, 16000)
    value = _checked_record(con, scope, identity)
    index = _manifest_index(con, scope)
    originals: dict[tuple[Any, ...], dict[str, Any]] = {}
    if value["kind"] in _DERIVED:
        for _, saved in _lineage([identity], index.get, "归档来源循环，停止读取。"):
            if saved["kind"] == "raw":
                key = (saved.get("origin_session"), saved.get("origin_scope", scope), saved["raw_seq"])
                if key not in originals or saved["version"] > originals[key]["version"]:
                    originals[key] = saved
        # 当前模型上下文里，最近保留的 Hook 可能排在较早产生的摘要之前。
        # 导入分支时按原文序号读取，并保留原有 raw_seq。
        # 新消息从导入后的最大序号继续分配。
        parts = sorted(originals.values(), key=lambda item: item["raw_seq"])
        text_parts = ["["] if offset == 0 else []
        cursor = 1
        for position, saved in enumerate(parts):
            if position:
                if offset <= cursor < end:
                    text_parts.append(",")
                cursor += 1
            length = saved["display_length"]
            if cursor + length > offset and cursor < end:
                original = _checked_record(con, scope, saved["id"])
                fragment = canonical(_display(original["message"]))
                if len(fragment) != length:
                    raise StoreError("归档分页索引与原文不一致。")
                text_parts.append(fragment[max(0, offset - cursor):end - cursor])
            cursor += length
        if offset <= cursor < end:
            text_parts.append("]")
        total = cursor + 1
        text = "".join(text_parts)
    else:
        full_text = canonical(_display(value.get("message", value)))
        total = len(full_text)
        text = full_text[offset:end]
    versions = {tuple(pair) for entry in (index[identity], *originals.values())
                for pair in entry.get("memory_versions", ())}
    return {**({"memory_versions": sorted(versions)} if versions else {}),
            "id": identity, "scope": scope, "kind": value["kind"], "text": text,
            "total": total, "next_offset": end if end < total else None,
            "digest": value["digest"], "source_count": len(value.get("sources", [])),
            "derived_message": canonical(_display(value["message"]))[:512] if value["kind"] in _DERIVED else None,
            "attachments": _attachments(con, originals.values() or [index[identity]], 20)}


def _by_id(records: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in records}


def _manifest_index(con: "sqlite3.Connection", scope: str) -> dict[str, dict[str, Any]]:
    state = _read(con, "archive:manifest")["scopes"][scope]
    return _by_id(state["index"])


def attachment_refs(con: "sqlite3.Connection", identities: list[str], scope: str, *,
                    limit: int | None = 20) -> list[dict[str, Any]]:
    index = _manifest_index(con, scope)
    return _attachments(con, (index[identity] for identity in identities), limit)


def _attachment_index(records: Iterable[dict[str, Any]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in records:
        found.update(item.get("attachments", {}))
    return found


def _attachments(con: "sqlite3.Connection", records: Iterable[dict[str, Any]],
                 limit: int | None) -> list[dict[str, Any]]:
    aliases = _read(con, "archive:attachment_aliases") or {}
    entries = _attachment_index(records).items()
    result = []
    for logical, fingerprint in entries if limit is None else list(entries)[:limit]:
        physical = aliases.get(logical, logical)
        try:
            if hashlib.sha256(Path(physical).read_bytes()).hexdigest() != fingerprint:
                raise StoreError("归档附件哈希不符，停止读取。")
        except OSError as error:
            raise StoreError("归档附件已缺失，停止读取。") from error
        result.append({"logical_path": logical, "path": physical, "sha256": fingerprint})
    return result


def export_archive(con: "sqlite3.Connection", session: str, scope: str = "main", *,
                   offset: int = 0, limit: int = 100, versions: bool = False) -> dict[str, Any]:
    end = _page_end(offset, limit, 1000)
    state = _archive_state(manifest(con, session), scope)
    latest: dict[int, dict[str, Any]] = {}
    boundaries = []
    for item in state["index"]:
        if item["kind"] == "raw":
            if item["raw_seq"] not in latest or item["version"] > latest[item["raw_seq"]]["version"]:
                latest[item["raw_seq"]] = item
        elif item["kind"] == "boundary":
            boundaries.append(record(con, scope, item["id"]))
    selected = sorted(latest.values(), key=lambda item: item["raw_seq"])[offset:end]
    sequences = {item["raw_seq"] for item in selected}
    records = [record(con, scope, item["id"]) for item in state["index"]
               if item["kind"] == "raw" and item["raw_seq"] in sequences]
    # 已核验的各版本中包含最新记录。复制消息以保持导出两种视图可独立修改。
    page = _by_id(records)
    try:
        messages = [copy.deepcopy(page[item["id"]]["message"]) for item in selected]
    except RecursionError:
        # JSON 可表示的嵌套层数可能超过 deepcopy 的递归上限。
        messages = [record(con, scope, item["id"])["message"] for item in selected]
    index = _by_id(state["index"])
    derived = []
    if versions:
        candidates = [item["id"] for item in state["index"] if item["kind"] in _DERIVED]
        anchors: dict[str, int] = {}
        for key, entry in _lineage(candidates, index.get, "导出归档来源缺失或循环。"):
            anchors[key] = entry["raw_seq"] if entry["kind"] == "raw" else min(
                anchors[source] for source in entry.get("sources", []))
        derived = [_checked_record(con, scope, key) for key in candidates if anchors[key] in sequences]
    return {"scope": scope, "revision": state["revision"], "messages": messages, "records": records,
            "boundaries": boundaries, "legacy_gap": state["legacy_gap"],
            "derived": derived,
            "projection": _verified_projection(con, scope, page=page if con.in_transaction else None)[0] if not offset else None,
            "attachments": _attachments(con, (index[item["id"]] for item in selected), None),
            "next_offset": end if end < len(latest) else None}


def branch_archive(con: "sqlite3.Connection", session: str, scope: str = "main", *,
                   indices: tuple[int, ...] | None = None) -> ArchiveImport:
    legacy_gap = manifest(con, session)["scopes"].get(scope, {}).get("legacy_gap", False)
    # 仅在这次完整分支的只读事务内复用投影核验结果。
    verified: dict[str, dict[str, Any]] | None = {} if indices is None else None
    refs = _verified_projection(con, scope, verified)[0]["lineage"]
    if indices is not None:
        if any(type(i) is not int or not 0 <= i < len(refs) for i in indices) or tuple(sorted(set(indices))) != indices:
            raise StoreError("继承投影位置无效或未按原顺序排列。")
        refs = [refs[i] for i in indices]

    fetch = partial(_checked_record, con, scope, check_sources=True, verified=verified)
    kept = dict(_lineage(refs, fetch, "归档来源循环，停止读取。", mode="history"))
    del fetch, verified
    attachments = _attachment_index(kept.values())
    # 原文也可能指向已登记的后台日志或图像文件，追踪这些引用可避免误删。
    registered = _read(con, "attachments") or {}
    aliases = _read(con, "archive:attachment_aliases") or {}
    if registered:
        raw_text = canonical([saved.get("message") for saved in kept.values()])
        attachments.update(_referenced_attachments(registered, aliases, raw_text))
    return ArchiveImport(session, tuple(kept.values()), tuple(refs), legacy_gap, attachments,
                         {path: aliases.get(path, path) for path in attachments})
