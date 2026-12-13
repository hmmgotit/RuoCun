"""生成更短的模型上下文候选，并记录候选所引用的原消息位置。这里负责准备候选，由调用方发布原文归档并确认替换。

保留近期消息原文时，切点避开工具调用与结果之间的位置。
"""

from __future__ import annotations

import copy
import hashlib
import math
from bisect import bisect_left
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from ..client.types import ChatMessage, ContentPart
from ..json_codec import sortedJson
from ..utf16 import utf16_length
from .compaction_policy import estimateRequestTokens


def estimateTokens(messages: list[ChatMessage]) -> int:
    """按字符数除以三粗估 token，图片按固定一百字符计入。"""
    chars = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += utf16_length(content)
        elif isinstance(content, list):
            for part in content:
                chars += utf16_length(part["text"]) if part["type"] == "text" else 100
        if message["role"] == "assistant" and message.get("tool_calls"):
            for call in message["tool_calls"]:
                chars += utf16_length(call["function"]["name"])
                chars += utf16_length(call["function"]["arguments"])
    return math.ceil(chars / 3)


class CompactOptions(TypedDict):
    summarize: Callable[[list[ChatMessage]], Awaitable[str]]
    retainTokens: NotRequired[int]
    thresholdTokens: NotRequired[int]
    tools: NotRequired[list[dict[str, Any]]]
    protectedIndices: NotRequired[set[int]]
    archiveIdForRange: NotRequired[Callable[[tuple[int, ...], str], str]]
    measureMessages: NotRequired[Callable[[list[ChatMessage]], int]]


class CompactionError(RuntimeError):
    """当前模型上下文无法安全压缩，或候选达不到有效缩减。"""


@dataclass(frozen=True)
class CompactionReplacement:
    kind: Literal["summary", "prune"]
    new_index: int
    old_indices: tuple[int, ...]
    archive_id: str


@dataclass(frozen=True)
class CompactionCandidate:
    messages: list[ChatMessage]
    origins: tuple[int | None, ...]
    replacements: tuple[CompactionReplacement, ...]
    before_tokens: int
    after_tokens: int
    status: Literal["unchanged", "pruned", "summarized"]


def _system_prefix(message: ChatMessage, prefix: str | tuple[str, ...]) -> bool:
    content = message.get("content")
    return message.get("role") == "system" and isinstance(content, str) and content.startswith(prefix)


def _isSummary(message: ChatMessage) -> bool:
    return _system_prefix(message, ("[早期对话摘要", "<compacted-summary>"))


def _balancedCuts(messages: list[ChatMessage]) -> list[bool]:
    pending: set[str] = set()
    seen: set[str] = set()
    balanced = [True]
    for message in messages:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or ():
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id or call_id in seen:
                    raise CompactionError("工具调用身份重复或无效，原上下文保留。")
                pending.add(call_id)
                seen.add(call_id)
        elif message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise CompactionError("工具结果缺少匹配调用，原上下文保留。")
            pending.remove(call_id)
        balanced.append(not pending)
    if pending:
        raise CompactionError("工具结果尚未配对，原上下文保留。")
    return balanced


def _archiveId(messages: list[ChatMessage], indices: tuple[int, ...], kind: str, opts: CompactOptions) -> str:
    callback = opts.get("archiveIdForRange")
    if callback is not None:
        return callback(indices, kind)
    raw = sortedJson({"kind": kind, "indices": indices, "messages": [messages[i] for i in indices]})
    return hashlib.sha256(raw.encode("utf-8", errors="backslashreplace")).hexdigest()[:16]


def _pruneContent(content: Any, archive_id: str) -> str | list[ContentPart] | None:
    blocks = ([{"type": "text", "text": content}] if isinstance(content, str)
              else content if isinstance(content, list) else [])
    total = sum(len(part.get("text", "")) for part in blocks if part.get("type") == "text")
    if total <= 8192:
        return None
    result: list[ContentPart] = []
    position, marked = 0, False
    for part in blocks:
        if part.get("type") != "text":
            result.append(part)
            continue
        text = part.get("text", "")
        stop = position + len(text)
        first = text[:max(0, min(len(text), 4096 - position))]
        last = text[max(0, total - 1024 - position):] if stop > total - 1024 else ""
        omitted = len(text) - len(first) - len(last)
        middle = "\n[…工具结果中间已省略…]\n" if omitted > 0 and not marked else ""
        marked = marked or omitted > 0
        if first or middle or last:
            result.append({**part, "text": first + middle + last})
        position = stop
    pointer = f"\n[原文归档:{archive_id}；用 ArchiveRead 读取完整结果。]"
    if result and result[-1].get("type") == "text":
        result[-1] = {**result[-1], "text": result[-1]["text"] + pointer}
    else:
        result.append({"type": "text", "text": pointer})
    return result[0]["text"] if isinstance(content, str) else result


def _pruneTools(
    messages: list[ChatMessage], opts: CompactOptions,
) -> tuple[list[ChatMessage], dict[int, str]]:
    candidate = list(messages)
    replacements: dict[int, str] = {}
    names = {call["id"]: call.get("function", {}).get("name")
             for message in messages for call in message.get("tool_calls") or ()}
    protected = opts.get("protectedIndices", set())
    for index, message in enumerate(messages):
        content = message.get("content")
        if (message.get("role") != "tool" or index in protected
                or names.get(message.get("tool_call_id")) == "TaskWait"):
            continue
        archive_id = _archiveId(messages, (index,), "prune", opts)
        pruned = _pruneContent(content, archive_id)
        if pruned is None:
            continue
        candidate[index] = {**message, "content": pruned}
        replacements[index] = archive_id
    return candidate, replacements


async def buildCompaction(
    messages: list[ChatMessage], opts: CompactOptions, pinned: str | None = None,
) -> CompactionCandidate:
    """生成精简后的模型上下文和精确的原消息索引映射，由调用方负责持久化。"""
    tools = opts.get("tools", [])
    measure = opts.get("measureMessages")

    def price(items: list[ChatMessage]) -> int:
        return measure(items) if measure is not None else estimateRequestTokens({"messages": items, "tools": tools})

    before = price(messages)
    framing = price([])

    def unchanged() -> CompactionCandidate:
        if "thresholdTokens" in opts and before >= opts["thresholdTokens"]:
            raise CompactionError("没有可安全压缩的旧区段，原上下文保留。")
        return CompactionCandidate(messages, tuple(range(len(messages))), (), before, before, "unchanged")

    if len(messages) <= 1:
        return unchanged()
    balanced = _balancedCuts(messages)
    threshold = opts.get("thresholdTokens")
    working, pruned = _pruneTools(messages, opts) if threshold is None or before >= threshold else (messages, {})

    result: list[ChatMessage] = []
    origins: list[int | None] = []
    replacements: list[CompactionReplacement] = []

    def append_tail(indices: list[int]) -> None:
        for index in indices:
            if index in pruned:
                replacements.append(CompactionReplacement("prune", len(result), (index,), pruned[index]))
                origins.append(None)
            else:
                origins.append(index)
            result.append(working[index])
        if pinned and pinned.strip():
            result.append({"role": "system", "content": f"[当前任务清单]\n{pinned}"})
            origins.append(None)

    def pruned_candidate() -> CompactionCandidate:
        append_tail([i for i, msg in enumerate(working) if not _system_prefix(msg, "[当前任务清单]")])
        after = price(result)
        if after >= before:
            raise CompactionError("工具裁剪未降低请求压力，原上下文保留。")
        return CompactionCandidate(result, tuple(origins), tuple(replacements), before, after, "pruned")

    if pruned and (threshold is None or price(working) < threshold):
        return pruned_candidate()
    anchors = {i: None for i, msg in enumerate(messages)
               if i == 0 or _system_prefix(msg, "[[ruocun:session-start-hook]]\n")}
    history = [i for i, msg in enumerate(messages)
               if i not in anchors and not _system_prefix(msg, "[当前任务清单]")]
    if not history or len(history) == 1 and _isSummary(messages[history[0]]):
        return unchanged()
    retain = opts.get("retainTokens", max(1, math.floor(before * .16)))
    if type(retain) is not int or retain < 0:
        raise ValueError("retainTokens must be a nonnegative integer")
    accumulated, cut = 0, len(messages)
    for index in reversed(history):
        accumulated += price([working[index]]) - framing
        cut = index
        if accumulated >= retain:
            break
    for index in opts.get("protectedIndices", set()):
        if not 0 <= index < len(messages):
            raise ValueError("protected message index is outside the current projection")
        if index not in anchors:
            cut = min(cut, index)
    while cut > 0 and not balanced[cut]:
        cut -= 1
    keep_from = bisect_left(history, cut)
    if not keep_from:
        return pruned_candidate() if pruned else unchanged()
    # 摘要请求沿用原始的连续前缀，让模型服务有机会命中缓存。
    # 裁剪旧消息和移动控制锚点只应用到压缩后的模型上下文。
    summary_sources = tuple(range(cut))
    summary = (await opts["summarize"](copy.deepcopy(messages[:cut]))).strip()
    if not summary:
        raise CompactionError("摘要为空，原上下文保留。")
    from ..memory.project_projection import mark_derived, memory_versions
    summary = mark_derived(summary, memory_versions(messages[:cut]))
    archive_id = _archiveId(messages, summary_sources, "summary", opts)
    checkpoint: ChatMessage = {"role": "system", "content":
        f"[早期对话摘要]\n{summary}\n[原文归档:{archive_id}；需要细节时用 ArchiveRead。]"}
    if price([checkpoint]) >= price([messages[index] for index in history[:keep_from]]):
        raise CompactionError("摘要未严格缩小被替换区段，原上下文保留。")
    result.extend(working[index] for index in anchors)
    result.append(checkpoint)
    origins.extend(anchors)
    origins.append(None)
    replacements.append(CompactionReplacement("summary", len(anchors), summary_sources, archive_id))
    append_tail(history[keep_from:])
    after = price(result)
    if after >= before:
        raise CompactionError("压缩候选未降低请求压力，原上下文保留。")
    return CompactionCandidate(result, tuple(origins), tuple(replacements), before, after, "summarized")
