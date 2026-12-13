"""从会话 SQLite 读取可恢复会话，生成列表和导出内容。

列表根据当前的模型上下文和未决工作判断可恢复性。只剩摘要的会话也可以继续。
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TypedDict

from ..agent.compact import _isSummary
from ..agent.runtime_context import isRuntimeContext
from ..json_codec import prettyJson, textJson
from ..platform.windows.durable_file import atomic_publish, ensure_private_dir
from .contract import RuntimeRecord, StoreError
from .durable_store import inspect_durable_session


class SessionMeta(TypedDict, total=False):
    id: str
    cwd: str
    title: str
    updatedAt: float
    done: bool
    messageCount: int
    userMessageCount: int
    hasSummary: bool
    summary: str
    ownerAlive: bool
    protected: bool


def firstUserExcerpt(messages: Sequence[Mapping[str, Any]]) -> str | None:
    for message in messages:
        content = message.get("content")
        if message.get("role") == "user" and not isRuntimeContext(message) and isinstance(content, str) and content.strip():
            flattened = re.sub(r"\s+", " ", content).strip()
            return flattened[:60] + "…" if len(flattened) > 60 else flattened
    return None


def _session_path(baseDir: Path, id: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", id) or id.endswith("."):
        return None
    path = Path(baseDir) / id
    try:
        attrs = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(attrs.st_mode) or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    return path


def loadState(baseDir: Path, id: str, *, runtime: RuntimeRecord) -> dict[str, Any] | None:
    directory = _session_path(baseDir, id)
    if directory is None or not (directory / "session.db").is_file():
        return None
    view = inspect_durable_session(directory, runtime)
    saved = view["checkpoint"]
    if saved["session_id"] != id:
        raise StoreError("会话目录与持久身份不匹配，保留现场。")
    messages = saved["messages"]
    identity = view.get("identity")
    if not isinstance(identity, dict) or not isinstance(identity.get("canonical_cwd"), str):
        raise StoreError("会话缺少已保存的工作区身份。")
    return {
        "id": id, "cwd": identity["canonical_cwd"], "model": saved["model"], "mode": saved["mode"],
        "title": saved["title"], "taskTitle": saved.get("task_title", firstUserExcerpt(messages)), "messages": messages, "usage": saved["usage"],
        "updatedAt": view["updated_at"], "done": view["done"], "ownerAlive": view["owner_alive"],
        "protected": view["owner_alive"] or not view["done"], "backgroundWait": bool(view["pending_events"]),
    }


def loadMeta(baseDir: Path, id: str, *, runtime: RuntimeRecord) -> SessionMeta | None:
    state = loadState(baseDir, id, runtime=runtime)
    if state is None:
        return None
    messages = state["messages"]
    result: SessionMeta = {
        "id": state["id"], "cwd": state["cwd"], "title": state["title"], "updatedAt": state["updatedAt"],
        "done": state["done"], "messageCount": len(messages), "ownerAlive": state["ownerAlive"],
        "userMessageCount": sum(message.get("role") == "user" and not isRuntimeContext(message)
                                for message in messages), "hasSummary": any(_isSummary(message) for message in messages),
        "protected": state["protected"],
    }
    if summary := state.get("taskTitle"):
        result["summary"] = summary
    return result


def _canonical(cwd: str) -> str:
    return os.path.normcase(str(Path(cwd).resolve()))


def listSessions(baseDir: Path, cwd: str | None = None, *, runtime: RuntimeRecord) -> list[SessionMeta]:
    try:
        children = list(Path(baseDir).iterdir())
    except FileNotFoundError:
        return []
    want = _canonical(cwd) if cwd is not None else None
    found = []
    for child in children:
        try:
            meta = loadMeta(baseDir, child.name, runtime=runtime)
        except (StoreError, OSError):
            continue  # 损坏或无法确认的会话继续保留，但自动恢复不能选择它。
        if meta is not None and (want is None or _canonical(meta["cwd"]) == want):
            found.append(meta)
    return sorted(found, key=lambda meta: meta["updatedAt"], reverse=True)


def findResumable(baseDir: Path, cwd: str, *, runtime: RuntimeRecord) -> dict[str, Any] | None:
    selected = _resumable_id(listSessions(baseDir, cwd, runtime=runtime))
    return loadState(baseDir, selected, runtime=runtime) if selected is not None else None


def findResumableId(baseDir: Path, cwd: str, *, runtime: RuntimeRecord) -> str | None:
    return _resumable_id(listSessions(baseDir, cwd, runtime=runtime))


def _resumable_id(sessions: list[SessionMeta]) -> str | None:
    for meta in sessions:
        # 只剩摘要的任务也仍可恢复。
        # 标题和已接纳输入会在回退或清空后留下，不能用它们代替当前上下文。
        if not meta["done"] and not meta["ownerAlive"] and (meta["userMessageCount"] or meta.get("hasSummary")):
            return meta["id"]
    return None


def exportSessionMarkdown(state: Mapping[str, Any]) -> str:
    def block(message: Mapping[str, Any]) -> str:
        content = message.get("content")
        text = content if isinstance(content, str) else prettyJson(content)
        metadata = {key: value for key, value in message.items() if key not in {"role", "content"}}
        detail = "\n\n```json\n" + prettyJson(metadata) + "\n```" if metadata else ""
        return f"## {message.get('role', '')}\n\n{text}{detail}"
    blocks = [block(message) for message in state["messages"]]
    if state.get("legacy_gap"):
        blocks.insert(0, "> 旧摘要缺少已遗失原文：本导出仅包含当时实际保存的材料。")
    if state.get("boundaries"):
        blocks.append("## 历史投影边界（不重新执行）\n\n```json\n" +
                      prettyJson(state["boundaries"]) + "\n```")
    return "\n\n---\n\n".join(blocks)


def _export_path(workspace: Path, json_format: bool) -> Path:
    import uuid
    from datetime import datetime, timezone

    directory = Path(workspace) / ".ruocun" / "exports"
    if not directory.parent.exists():
        ensure_private_dir(directory.parent)
    ensure_private_dir(directory)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(":", "-").replace(".", "-")
    return directory / f"session-{timestamp}-{uuid.uuid4().hex[:8]}.{'json' if json_format else 'md'}"


def writeSessionExport(workspaceRoot: Path, state: Mapping[str, Any], *, json_format: bool = False) -> Path:
    file = _export_path(workspaceRoot, json_format)
    content = prettyJson(state) if json_format else exportSessionMarkdown(state)
    atomic_publish(file, content.encode("utf-8"))
    return file


def writeArchiveExport(workspaceRoot: Path, session_id: str, scopes: list[str],
                       page: Callable[[str, int], dict[str, Any]], *, json_format: bool = False) -> Path:
    """分页读取归档，再通过同一个私有文件发布接口原子写出。"""
    file = _export_path(workspaceRoot, json_format)

    def encoded(value: Any) -> bytes:
        return textJson(value).encode("utf-8", errors="backslashreplace")
    revisions: dict[str, int] = {}
    def checked_page(scope: str, offset: int) -> dict[str, Any]:
        result = page(scope, offset)
        revision = result["revision"]
        if scope in revisions and revisions[scope] != revision:
            raise StoreError("导出期间执行范围发生变化，停止发布；请待后台稳定后重试。")
        revisions[scope] = revision
        return result

    def pages(scope: str, current: dict[str, Any]) -> Iterator[dict[str, Any]]:
        yield current
        while (offset := current["next_offset"]) is not None:
            current = checked_page(scope, offset)
            yield current

    def chunks() -> Iterator[bytes]:
        if json_format:
            yield b'{"view":"full","session_id":' + encoded(session_id) + b',"scopes":['
        for scope_index, scope in enumerate(scopes):
            first = checked_page(scope, 0)
            if json_format:
                yield (b"," if scope_index else b"") + b'{"scope":' + encoded(scope)
                yield b',"legacy_gap":' + encoded(first["legacy_gap"])
                yield b',"boundaries":' + encoded(first["boundaries"])
                yield b',"projection":' + encoded(first.get("projection"))
                for field in ("messages", "records", "derived", "attachments"):
                    yield b',"' + field.encode() + b'":['
                    started = False
                    for current in pages(scope, first):
                        for item in current.get(field, []):
                            yield (b"," if started else b"") + encoded(item)
                            started = True
                    yield b"]"
                if "attachment_aliases" in first:
                    yield b',"attachment_aliases":' + encoded(first["attachment_aliases"])
                yield b"}"
            else:
                yield (f"# 执行范围 {scope}\n\n").encode("utf-8")
                for current in pages(scope, first):
                    yield exportSessionMarkdown({"messages": current["messages"],
                        "legacy_gap": first["legacy_gap"] if current is first else False}).encode("utf-8", errors="backslashreplace")
                    yield b"\n\n---\n\n"
                yield exportSessionMarkdown({"messages": [], "boundaries": first["boundaries"]}).encode("utf-8")
        for scope in revisions:
            checked_page(scope, 0)
        if json_format:
            yield b"]}"
    atomic_publish(file, chunks())
    return file
