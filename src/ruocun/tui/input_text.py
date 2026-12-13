"""处理终端编辑缓冲区的粘贴占位和 Unicode 光标移动。长文本、图片用占位符留在编辑区，提交时展开为实际内容。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from wcwidth import grapheme_boundary_before, iter_graphemes

from ..client.types import ImageData
from ..session.inputs import Content

_SURROGATES = re.compile("[\ud800-\udbff][\udc00-\udfff]|[\ud800-\udfff]")


def normalizeSurrogates(text: str) -> str:
    """把 Windows 输入和旧转录中的 UTF-16 代理对还原成 Unicode 字符。"""
    if text.isascii():
        return text
    return _SURROGATES.sub(lambda match: match[0].encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace"),
                           text)


_PLACEHOLDER = re.compile(r"\[(?:粘贴#[0-9]+ \+[0-9]+行|图片#[0-9]+)\]")


class PasteStore:
    def __init__(self) -> None:
        self._sequence = 0
        self._parts: dict[str, str | dict[str, Any]] = {}

    def insert(self, text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        trimmed = text.rstrip("\n")
        lines = trimmed.count("\n") + 1 if trimmed else 0
        if lines <= 6 and len(text) <= 280 and len(text.encode("utf-16-le", "surrogatepass")) <= 560:
            return text
        return self._store(text, lines)

    def _store(self, part: str | dict[str, Any], lines: int | None = None) -> str:
        self._sequence += 1
        placeholder = f"[图片#{self._sequence}]" if lines is None else f"[粘贴#{self._sequence} +{lines}行]"
        self._parts[placeholder] = part
        return placeholder

    def insert_image(self, image: ImageData) -> str:
        url = f"data:{image['mediaType']};base64,{image['base64']}"
        return self._store({"type": "image_url", "image_url": {"url": url}})

    def restore_content(self, content: Content) -> str:
        if isinstance(content, str):
            return content
        result = []
        for part in content:
            if part.get("type") == "text":
                result.append(str(part.get("text", "")))
            elif part.get("type") == "image_url":
                result.append(self._store(deepcopy(part)))
        return "".join(result)

    def expand(self, text: str) -> Content:
        if not self._parts:
            return text
        if text.startswith("[") and (single := self._parts.get(text)) is not None:
            return single if isinstance(single, str) else [deepcopy(single)]
        # 按占位符一次扫描。手工输入、未登记的编号保留原文。
        parts = []
        pending, previous = "", 0
        for match in _PLACEHOLDER.finditer(text):
            value = self._parts.get(match[0])
            if value is None:
                continue
            pending += text[previous:match.start()]
            if isinstance(value, str):
                pending += value
            else:
                if pending:
                    parts.append({"type": "text", "text": pending})
                    pending = ""
                parts.append(deepcopy(value))
            previous = match.end()
        pending += text[previous:]
        if not parts:
            return pending
        if pending:
            parts.append({"type": "text", "text": pending})
        return parts

    def retain(self, text: str) -> None:
        self._parts = {key: value for key, value in self._parts.items() if key in text}


def previous_grapheme(text: str, cursor: int) -> int:
    return grapheme_boundary_before(text, cursor) if cursor else 0


def next_grapheme(text: str, cursor: int) -> int:
    if cursor >= len(text):
        return len(text)
    start = previous_grapheme(text, cursor + 1)
    cluster = next(iter_graphemes(text, start))
    return start + len(cluster)
