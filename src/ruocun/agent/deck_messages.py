"""把会话消息转换成本地客户端可读的视图，维护消息窗口与修订号，供客户端增量追踪。"""

from __future__ import annotations

from codecs import utf_16_le_decode, utf_16_le_encode
from collections.abc import Callable, Sequence
from itertools import islice
from typing import Any

from ..client.types import ChatMessage
from ..json_codec import json_bytes as json_bytes
from ..utf16 import utf16_slice
from ..utf16 import utf16_tail as utf16_tail
from .runtime_context import isRuntimeContext


def contentText(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return "" if value.strip() == "[图片或多模态消息]" else value
    if not isinstance(value, list):
        return "[暂不支持的消息内容]"
    parts = []
    for part in value:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if not isinstance(text, str):
            kind = part.get("type")
            text = ("[图片附件 · 请在原终端查看]" if kind in ("image", "image_url", "input_image")
                    else f"[附件：{kind if isinstance(kind, str) else '未知类型'}]")
        if text:
            parts.append(text)
    return "\n".join(parts)


def _tool_calls(message: ChatMessage) -> list[dict[str, Any]] | None:
    calls = message.get("toolCalls")
    if isinstance(calls, list):
        return calls
    raw = message.get("tool_calls")
    return [
        {"id": call.get("id"), "name": call["function"]["name"], "args": call["function"]["arguments"]}
        for call in raw
    ] if isinstance(raw, list) else None


def _preview(text: str, limit: int, redact: Callable[[str], str] | None) -> tuple[str, int]:
    text = redact(text) if redact is not None else text
    if text.isascii():
        return text[:limit], len(text)
    raw = utf_16_le_encode(text, "surrogatepass")[0]
    return utf_16_le_decode(raw[:2 * limit], "surrogatepass", True)[0], len(raw) // 2


def normalizeMessage(
    message: ChatMessage, index: int | None = None, *, redact: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    text, size = _preview(contentText(message.get("content")), 24000, redact)
    calls = _tool_calls(message)
    projected = {
        "content": text,
        "contentTruncated": bool(message.get("contentTruncated")) or size > 24000,
        "contentLength": message.get("contentLength") or size,
        "toolCallsTruncated": bool(message.get("toolCallsTruncated")) or len(calls or ()) > 16,
    }
    if "role" in message:
        projected["role"] = message["role"]
    if index is not None or "index" in message:
        projected["index"] = index if index is not None else message["index"]
    tool_id = message.get("toolCallId") or message.get("tool_call_id")
    if tool_id is not None:
        projected["toolCallId"] = tool_id
    if calls is not None:
        call_page = []
        for call in calls[:16]:
            args, length = _preview(str(call.get("args") or ""), 12000, redact)
            call_page.append({
                **call, "args": args,
                "argsTruncated": bool(call.get("argsTruncated")) or length > 12000,
            })
        projected["toolCalls"] = call_page
    return projected


def messageRevision(messages: Sequence[ChatMessage], *, redact: Callable[[str], str] | None = None) -> str:
    prefix = []
    visible = (row for row in messages if row.get("role") != "system" and not isRuntimeContext(row))
    for message in islice(visible, 3):
        text = contentText(message.get("content"))
        calls = _tool_calls(message)
        call_ids = [[call.get("id"), call.get("name")] for call in calls] if calls is not None else None
        prefix.append([message.get("role"), utf16_slice(redact(text) if redact is not None else text, 512), call_ids])
    fingerprint = 2166136261
    payload = json_bytes(prefix)
    for code in payload if payload.isascii() else map(ord, payload.decode("utf-8")):
        if code > 0xFFFF:
            code = 0xD800 + ((code - 0x10000) >> 10)
        fingerprint = ((fingerprint ^ code) * 16777619) & 0xFFFFFFFF
    return str(fingerprint if fingerprint < 0x80000000 else fingerprint - 0x100000000)


def messagePage(
    all_messages: Sequence[ChatMessage], before: int | None = None, limit: int = 100,
    *, redact: Callable[[str], str] | None = None,
    project: Callable[[Sequence[ChatMessage]], list[ChatMessage]] | None = None,
    include_input_ids: bool = False,
) -> dict[str, Any]:
    messages = [message for message in all_messages if message.get("role") != "system" and not isRuntimeContext(message)]
    total = len(messages)
    start = end = total if before is None else min(total, max(0, before))
    size = 0
    page: list[dict[str, Any]] = []
    limit = min(100, max(1, limit))
    prefix = messages
    if project is not None:
        # 只复核本页及修订号使用的前缀，保留原分页位置。跨页找不到调用时隐藏旧输出。
        left = max(0, end - limit)
        prefix = project(messages[:3])
        messages[left:end] = project(messages[left:end])
    while start > 0 and len(page) < limit:
        row = messages[start - 1]
        message = normalizeMessage(row, start - 1, redact=redact)
        if include_input_ids and row.get("role") == "user" and (input_id := row.get("ruocun_input_id")):
            message["inputId"] = input_id
        size += len(json_bytes(message))
        if page and size > 1_200_000:
            break
        page.append(message)
        start -= 1
    page.reverse()
    return {"messages": page, "pagination": {
        "total": total, "start": start, "end": end, "hasMore": start > 0, "nextBefore": start,
        "revision": messageRevision(prefix, redact=redact),
    }}
