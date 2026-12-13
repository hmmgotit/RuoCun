"""对 SSE 字节流先做严格 UTF-8 增量解码，再按空行分隔事件。跨数据块的字符和未结束事件留到后续块补齐。

CRLF 归一后提取 data 行。流结束还未闭合的字节序列以错误报告，避免乱码继续进入消息。
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class SSEParseResult:
    payloads: list[str]
    rest: str


def parseSSEChunk(buffer: str) -> SSEParseResult:
    return SSEParseResult(*_split(buffer))


def _split(buffer: str) -> tuple[list[str], str]:
    normalized = buffer.replace("\r\n", "\n")
    events = normalized.split("\n\n")
    rest = events.pop()
    # 常见的单行帧直接复用列表。多行事件和注释统一按行读取完整区间。
    for i, event in enumerate(events):
        if "\n" in event or not event.startswith("data: "):
            events.clear()
            lines = normalized[:len(normalized) - len(rest)].split("\n")
            return [line[5:].strip() for line in lines if line.startswith("data:")], rest
        events[i] = event[6:].strip()
    return events, rest


class SSEByteDecoder:
    """缓存尚未收齐的 UTF-8 字节。流关闭时仍无法完成解码则报告错误。"""

    __slots__ = ("_decoder",)

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("strict")

    def feed(self, chunk: bytes) -> str:
        return self._decoder.decode(chunk, final=False)

    def flush(self) -> str:
        return self._decoder.decode(b"", final=True)


class SSEStreamParser:
    """串联增量解码、换行归一和分帧，产出各事件中的数据。"""

    __slots__ = ("_decoder", "_buffer", "_renormalize")

    def __init__(self) -> None:
        self._decoder = SSEByteDecoder()
        self._buffer = ""
        self._renormalize = False

    def feed(self, chunk: bytes) -> list[str]:
        text = self._decoder.feed(chunk)
        self._buffer += text
        # 不完整的行无需再分帧。畸形 CRCRLF 仍按原规则逐块归一。
        if "\n" not in text and not self._renormalize:
            return []
        payloads, self._buffer = _split(self._buffer)
        self._renormalize = "\r\n" in self._buffer
        return payloads

    def flush(self) -> list[str]:
        self._buffer += self._decoder.flush()
        return _split(self._buffer + "\n\n")[0]
