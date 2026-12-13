"""解析反思输出中的记忆、目标纠正等独立部分。每部分各自校验，错误输入以保守结果交回调用方。"""

from __future__ import annotations

import re
from typing import Any, Literal, NotRequired, TypedDict, cast

from ..json_codec import jsonReader
from ..memory.types import MemoryType
from .experience_memory import formatExperience


class ReflectMem(TypedDict):
    title: str
    text: str
    type: MemoryType
    importance: NotRequired[float]
    confidence: NotRequired[float]
    source: NotRequired[str]
    mergeInto: NotRequired[str]


class Correction(TypedDict):
    target: str
    action: Literal["supersede", "revise"]
    reason: str
    newText: NotRequired[str]


class ReflectResult(TypedDict):
    onTrack: bool
    advisory: str | None
    memories: list[ReflectMem]
    note: NotRequired[str]
    corrections: list[Correction]
    confirmed: list[str]


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


_SCORES: tuple[tuple[Literal["importance", "confidence"], int, int], ...] = (
    ("importance", 1, 10), ("confidence", 0, 1),
)
_TEXT_LIMITS: tuple[tuple[Literal["source", "mergeInto"], int], ...] = (("source", 2048), ("mergeInto", 256))


def _memory(value: Any, *, taskAware: bool = False) -> ReflectMem | None:
    if not isinstance(value, dict):
        return None
    title, text, kind = _string(value.get("title")), _string(value.get("text")), value.get("type")
    if not title or not text or kind not in ("user", "feedback", "procedural", "semantic", "episodic"):
        return None
    if taskAware and (len(title) > 256 or len(text) > 16384):
        return None
    result: ReflectMem = {"title": title, "text": text, "type": cast(MemoryType, kind)}
    for score, lower, upper in _SCORES:
        number = value.get(score)
        if type(number) is int or type(number) is float:
            if taskAware and not lower <= number <= upper:
                return None
            result[score] = number
    for key, limit in _TEXT_LIMITS:
        raw = value.get(key)
        if taskAware and raw is not None and (not isinstance(raw, str) or len(raw) > limit):
            return None
        if content := _string(raw):
            result[key] = content
    if taskAware and "experience" in value:
        if kind not in ("semantic", "procedural", "episodic"):
            return None
        formatted = formatExperience(text, value["experience"])
        if formatted is None:
            return None
        result["text"] = formatted
    elif taskAware and kind == "procedural":
        return None
    return result


def _correction(value: Any) -> Correction | None:
    if not isinstance(value, dict):
        return None
    target, action = _string(value.get("target")), value.get("action")
    if not target or action not in ("supersede", "revise"):
        return None
    result: Correction = {"target": target, "action": action, "reason": _string(value.get("reason"))}
    if action == "revise":
        text = _string(value.get("newText"))
        if not text:
            return None
        result["newText"] = text
    return result


_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)```")
_BODY = re.compile(r"\{[\s\S]*\}")
_readJson = jsonReader("JSON不接受非标准数值")


def _items(group: object) -> list[object]:
    return group if isinstance(group, list) else []


def parseReflectResult(raw: str, *, taskAware: bool = False) -> ReflectResult:
    fence = _FENCE.search(raw)
    match = _BODY.search(fence[1] if fence else raw)
    try:
        value = _readJson(match[0]) if match else None
    except (ValueError, TypeError):
        value = None
    if not isinstance(value, dict):
        return {"onTrack": True, "advisory": None, "memories": [], "corrections": [], "confirmed": []}
    advisory = _string(value.get("advisory")) or None
    on_track = value["onTrack"] if type(value.get("onTrack")) is bool else advisory is None
    result: ReflectResult = {
        "onTrack": on_track, "advisory": None if on_track else advisory,
        "memories": [m for item in _items(value.get("memories")) if (m := _memory(item, taskAware=taskAware)) is not None],
        "corrections": [c for item in _items(value.get("corrections")) if (c := _correction(item)) is not None],
        "confirmed": [title for item in _items(value.get("confirmed")) if (title := _string(item))],
    }
    if note := _string(value.get("note")):
        result["note"] = note
    return result
