"""Identify memory-derived content while keeping the original conversation archive intact."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from .project_clues import CLUE_KINDS
from .remote_checks import RemoteSource, fingerprint_status

if TYPE_CHECKING:
    from .history_store import HistoryStore
    from .project_store import ProjectMemory
    from .store import MemoryStore

_BLOCK = re.compile(r"\[\[ruocun-memory ([^\s\]]+) ([^\s\]]+)\]\]\n(.*?)\n\[\[/ruocun-memory\]\]", re.S)
_OPEN_BLOCK = re.compile(r"\[\[ruocun-memory ([^\s\]]+) ([^\s\]]+)\]\]")
_DERIVED = re.compile(r"\[\[ruocun-derived ([^\s\]]+)\]\]\n(.*?)\n\[\[/ruocun-derived\]\]", re.S)
_OPEN_DERIVED = re.compile(r"\[\[ruocun-derived ([^\s\]]+)\]\]")
_HISTORY_REFS = "ruocun_history_refs"
_WITHDRAWN = "（先前读取的记忆已失效）"
_CHANGED_SOURCE = "（本次发送前复核：来源已变，需核对当前文件。）"
_STALE_SOURCE = "（来源已过期或无法核实，旧证据已略去。）"
UNAVAILABLE_REMOTE = "（远端来源无法核实，旧证据已略去。）"
LOCAL_SOURCE = "（仅核对本机工作区文件。）"


def _refs(encoded: str) -> tuple[tuple[str, str], ...]:
    return tuple((unquote(i), unquote(v)) for part in encoded.split(",") for i, _, v in [part.partition("@")])


def _message_history_refs(message: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    values = message.get(_HISTORY_REFS)
    if message.get("role") not in {"assistant", "tool"} or not isinstance(values, list):
        return ()
    return tuple((item[0], item[1]) for item in values if isinstance(item, list) and len(item) == 2
                 and isinstance(item[0], str) and item[0].startswith(("hr-", "pm-")) and isinstance(item[1], str))


def memory_versions(messages: Iterable[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    refs: dict[tuple[str, str], None] = {}
    for message in messages:
        refs.update(dict.fromkeys(_message_history_refs(message)))
        value = message.get("content")
        if message.get("role") not in {"system", "tool"} or not isinstance(value, str) or "[[ruocun-" not in value:
            continue
        for match in _BLOCK.finditer(value):
            refs[unquote(match[1]), unquote(match[2])] = None
        for match in _DERIVED.finditer(value):
            refs.update(dict.fromkeys(_refs(match[1])))
        # 工具结果可能裁掉结束标记。受保护的半段仍有来源，不能作为新原文入库。
        for match in _OPEN_BLOCK.finditer(value):
            identity = unquote(match[1])
            if identity.startswith(("hr-", "pm-")):
                refs[identity, unquote(match[2])] = None
        for match in _OPEN_DERIVED.finditer(value):
            refs.update(dict.fromkeys(ref for ref in _refs(match[1]) if ref[0].startswith(("hr-", "pm-"))))
    return tuple(refs)


def history_version(superseded_by: str | None) -> str:
    return "1" if superseded_by is None else sha256(superseded_by.encode("utf-8")).hexdigest()


def mark_history(ref: str, text: str, *, superseded_by: str | None = None) -> str:
    return mark_memory(ref, history_version(superseded_by), text)


def _history_permitted(history: HistoryStore, ref: str, version: str) -> bool:
    import sqlite3

    try:
        row = history.read(ref, context=0)
    except (OSError, ValueError, sqlite3.Error):
        return False
    return row is not None and version == history_version(row.superseded_by)


def mark_derived(text: str, versions: Iterable[tuple[str, str]]) -> str:
    refs = ",".join(f"{quote(i, safe='')}@{quote(v, safe='')}" for i, v in dict.fromkeys(versions))
    if not refs:
        return text
    body = text.replace("[[ruocun-", "［[ruocun-").replace("[[/ruocun-", "［[/ruocun-")
    return f"[[ruocun-derived {refs}]]\n{body}\n[[/ruocun-derived]]"


def mark_memory(identity: str, version: str, text: str) -> str:
    opening = f"[[ruocun-memory {quote(identity, safe='')} {quote(str(version), safe='')}]]"
    body = text.replace("[[ruocun-", "［[ruocun-").replace("[[/ruocun-", "［[/ruocun-")
    return f"{opening}\n{body}\n[[/ruocun-memory]]"


def filter_projection(messages: list[dict[str, Any]], permitted: Callable[[str, str], bool | str], *,
                      shown: set[tuple[str, str]] | None = None) -> list[dict[str, Any]]:
    """Create a request-only view; never rewrite the original archive or tool protocol."""
    result = []
    withdrawn_calls: set[str] = set()
    for message in messages:
        role = message.get("role")
        calls = message.get("tool_calls")
        call_ids = {call["id"] for call in calls if isinstance(call, dict) and isinstance(call.get("id"), str)} \
            if role == "assistant" and isinstance(calls, list) else set()
        withdrawn_calls.difference_update(call_ids)
        value = message.get("content")
        block_refs: list[tuple[str, str]] = []
        if role in {"system", "tool"} and isinstance(value, str) and "[[ruocun-" in value:
            def render(body: str, origins: tuple[tuple[str, str], ...]) -> str:
                states = [permitted(i, v) for i, v in origins]
                if shown is not None and all(s is not False and s not in (_STALE_SOURCE, UNAVAILABLE_REMOTE) for s in states):
                    block_refs.extend(origins)
                return visible_body(body, states)
            value = _BLOCK.sub(lambda m: render(m[3], ((unquote(m[1]), unquote(m[2])),)), value)
            value = _DERIVED.sub(lambda m: render(m[2], _refs(m[1])), value)
            # A tool result cut at its output limit can end inside the protected block.
            value = re.sub(r"\[\[ruocun-(?:memory|derived) [\s\S]*$", _WITHDRAWN, value)
            message = {**message, "content": value}
        refs = _message_history_refs(message)
        # 衍生回复可能包含动作参数、推理或图片。远端版本失配时，不能只在自由文本前加提示。
        withdrawn = any(permitted(identity, version) not in (True, LOCAL_SOURCE) for identity, version in refs)
        if _HISTORY_REFS in message:
            message = {key: content for key, content in message.items() if key != _HISTORY_REFS}
        call_id = message.get("tool_call_id") if role == "tool" else None
        if isinstance(call_id, str) and call_id in withdrawn_calls:
            withdrawn = True
            withdrawn_calls.discard(call_id)
        if withdrawn:
            withdrawn_calls.update(call_ids)
            message = _withdraw_message(message)
        elif shown is not None:
            shown.update(block_refs)
            shown.update(refs)
        result.append(message)
    return result


def _withdraw_message(message: dict[str, Any]) -> dict[str, Any]:
    safe = {**message, "content": _WITHDRAWN}
    for key in ("reasoningContent", "reasoning_content"):
        if key in safe:
            safe[key] = _WITHDRAWN
    for key in ("reasoning_details", "responseItems", "imageData"):
        safe.pop(key, None)
    if isinstance(safe.get("tool_calls"), list):
        safe["tool_calls"] = [
            {**call, "function": {**call["function"], "arguments": "{}"}}
            if isinstance(call, dict) and isinstance(call.get("function"), dict) else call
            for call in safe["tool_calls"]
        ]
    return safe


def visible_body(body: str, states: list[bool | str]) -> str:
    if False in states:
        return _WITHDRAWN
    if _STALE_SOURCE in states:
        return _STALE_SOURCE
    if UNAVAILABLE_REMOTE in states:
        return UNAVAILABLE_REMOTE
    warnings = dict.fromkeys(state for state in states if isinstance(state, str))
    if warnings:
        if any(_CHANGED_SOURCE in warning for warning in warnings):
            body = re.sub(r"来源状态：来源一致(?=(?:（仅核对本机工作区文件。）)?$)", "来源状态：来源已变", body)
        return "\n".join([*(warning for warning in warnings if warning not in body), body])
    return body


def workspace_view(store: MemoryStore, project: ProjectMemory, messages: list[dict[str, Any]], *,
                   enabled: bool = True, allow_history: bool = True,
                   history_project: ProjectMemory | None = None,
                   clue_readable: Callable[[str], bool] | None = None,
                   observed_history: Callable[[list[list[str]]], None] | None = None) -> list[dict[str, Any]]:
    """在请求边界核对引用。权限不明则移除，来源变更不改变原归档。"""
    if not enabled:
        return filter_projection(messages, lambda _id, _ver: False)
    versions = memory_versions(messages)
    permissions: dict[tuple[str, str], bool | str] = {}
    observed: list[list[str]] = []
    source_versions: dict[tuple[str, str], tuple[str, str]] = {}
    navigation_versions: set[tuple[str, str]] = set()
    fingerprints: dict[RemoteSource, str | None] = {}
    markdown = {ref for ref in versions if not ref[0].startswith(("pm-", "hr-"))}
    for key, state in store.projectionStates(markdown).items():
        permissions[key] = _CHANGED_SOURCE if state == "changed" else _STALE_SOURCE if state == "stale" else True
    for identity in dict.fromkeys(i for i, _ in versions if i.startswith("pm-")):
        row = project.get(identity)
        if row is None:
            continue
        if row.kind in CLUE_KINDS:
            key = row.id, str(row.version)
            if row.clue_available(project.cwd, clue_readable):
                permissions[key] = True
                navigation_versions.add(key)
            continue
        current_sha = None
        origin = row.remote_source
        if origin is None:
            source_state, current_sha = row.local_source_revision()
        else:
            if origin not in fingerprints:
                fingerprints[origin] = row.remote_checks.current_fingerprint(origin) if row.remote_checks else None
            current_sha = fingerprints[origin]
            source_state = fingerprint_status(row.source_hash, current_sha)
        key = row.id, str(row.version)
        if source_state == "来源无法核实":
            permissions[key] = UNAVAILABLE_REMOTE if row.remote_source is not None else _STALE_SOURCE
        else:
            permissions[key] = _CHANGED_SOURCE if source_state == "来源已变" else True
            if row.remote_source is None and project.remote_checks is not None and row.source_hash:
                permissions[key] = (LOCAL_SOURCE if source_state == "来源一致" else _CHANGED_SOURCE + LOCAL_SOURCE)
            if origin is not None or row.source_hash:
                # 源文件改版后的回复仅在本次投影实际核对的字节上有效。
                seen = key
                if source_state == "来源已变" and current_sha is not None:
                    seen = row.id, f"{row.version}:sha256-{current_sha}"
                    permissions[seen] = True
                source_versions[key] = source_versions[seen] = seen
    historical = [(identity, version) for identity, version in versions if identity.startswith("hr-")]
    if historical and allow_history:
        from .history_store import HistoryStore

        history = HistoryStore(history_project or project)
        permissions.update({ref: _history_permitted(history, *ref) for ref in historical})
        observed.extend(list(ref) for ref in historical if permissions[ref] is True)
    shown: set[tuple[str, str]] | None = set() if observed_history is not None and (source_versions or navigation_versions) else None
    result = filter_projection(messages, lambda identity, version: permissions.get((identity, version), False), shown=shown)
    if shown:
        observed.extend(list(ref) for ref in sorted(shown & navigation_versions))
        observed.extend(list(ref) for ref in dict.fromkeys(v for k, v in source_versions.items() if k in shown))
    if observed_history is not None and (observed or historical and allow_history):
        observed_history(observed)
    return result
