"""在现有终端输入链路中区分普通按键、粘贴和设备回包。

终端查询按顺序执行并设有超时。光标回包仅在 prompt_toolkit 正等待它时转交。
"""
from __future__ import annotations

import asyncio
import codecs
import re
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

from prompt_toolkit.input import Input

from .input_text import normalizeSurrogates

START, END = "\x1b[200~", "\x1b[201~"
PASTE_LIMIT_BYTES = 8 * 1024 * 1024
_DA = re.compile(r"\x1b\[\?([\d;]+)c")
_CELL = re.compile(r"\x1b\[6;(\d+);(\d+)t")
_CURSOR = re.compile(r"\x1b\[(\d+);(\d+)R")
_OSC_END = re.compile(r"\x07|\x1b\\")
_BACKGROUND = "\x1b]11;"


class Reports:
    def __init__(self, emit: Callable[..., None], *, cpr_pending: Callable[[], bool] = lambda: False) -> None:
        self.emit = emit
        self.cpr_pending = cpr_pending
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.pending = ""
        self.paste = False
        self._paste_parts: list[str] = []
        self._paste_bytes = 0
        self._paste_rejected = False
        self.since = 0.0
        self.kind: str | None = None
        self.deadline = 0.0
        self.grace = 0.0
        self.attributes: list[int] | None = None
        self.cell: dict[str, int] | None = None
        self.result: dict[str, int] | None = None
        self.outcome = "not-requested"
        self.disposed = False

    def begin(self, kind: str, now: float) -> None:
        if self.disposed:
            return
        if self.kind:
            raise RuntimeError("queries must be serialized")
        self.kind, self.deadline, self.grace = kind, now + .6, now + 2.1
        self.attributes = self.cell = self.result = None
        self.outcome = "pending"
        self.emit("query-started", query=kind)

    def settle(self, outcome: str, result: dict[str, int] | None = None) -> None:
        query, self.kind = self.kind, None
        self.result, self.outcome = result, outcome
        self.emit("query-ended", query=query, outcome=outcome, result=result)

    def feed(self, data: bytes | str, now: float) -> str:
        if self.disposed:
            return ""
        text = self.decoder.decode(data) if isinstance(data, bytes) else data
        forwarded = self.expire(now)
        text = self.pending + text
        self.pending = ""
        if text and not self.paste and "\x1b" not in text:
            return forwarded + text
        pos = 0
        length = len(text)
        while pos < length:
            if self.paste:
                end = text.find(END, pos)
                if end < 0:
                    # 最后一个 Esc 才可能是跨片段的粘贴结束符。
                    split = text.rfind("\x1b", max(pos, len(text) - len(END) + 1))
                    if split < 0 or not END.startswith(text[split:]):
                        split = len(text)
                    self._append_paste(text, pos, split)
                    self.pending = text[split:]
                    return forwarded
                self._append_paste(text, pos, end)
                if not self._paste_rejected:
                    forwarded += START + "".join(self._paste_parts) + END
                    self.emit("paste-accepted")
                self._clear_paste()
                pos, self.paste = end + len(END), False
                continue
            if text[pos] != "\x1b":
                esc = text.find("\x1b", pos)
                if esc < 0:
                    return forwarded + text[pos:]
                forwarded += text[pos:esc]
                pos = esc
            if pos + 1 == length:
                break
            if text[pos + 1] == "[":
                end = pos + 2
                while end < length and not "@" <= text[end] <= "~":
                    end += 1
                if end == length:
                    break
                end += 1
            elif _BACKGROUND.startswith(text[pos:pos + len(_BACKGROUND)]):
                end_mark = _OSC_END.search(text, pos + 2)
                if end_mark is None:
                    break
                end = end_mark.end()
            else:
                forwarded += "\x1b"
                pos += 1
                continue
            sequence = text[pos:end]
            pos = end
            if sequence[1] == "]":
                match = re.fullmatch(r"\x1b]11;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\)", sequence)
                self.emit("report", report="background")
                if match and self.kind == "background":
                    values = [round(int(value, 16) * 65535 / (16 ** len(value) - 1)) for value in match.groups()]
                    self.settle("background", dict(zip(("red", "green", "blue"), values, strict=True)))
            elif sequence == START:
                self.paste = True
                self._clear_paste()
                self._paste_rejected = False
            elif sequence in {"\x1b[I", "\x1b[O"}:
                self.emit("focus", focused=sequence == "\x1b[I")
            elif sequence[-1] == "c" and (match := _DA.fullmatch(sequence)):
                self.emit("report", report="DA")
                if self.kind == "probe":
                    self.attributes = [int(v) for v in match[1].split(";") if v]
                    if 4 not in self.attributes:
                        self.settle("unsupported")
                    elif self.cell:
                        self.settle("supported", self.cell)
            elif sequence[-1] == "t" and (match := _CELL.fullmatch(sequence)):
                self.emit("report", report="cell")
                if self.kind == "probe" and (height := int(match[1])) > 0 and (width := int(match[2])) > 0:
                    self.cell = {"cell_width": width, "cell_height": height}
                    if self.attributes and 4 in self.attributes:
                        self.settle("supported", self.cell)
            elif sequence[-1] == "R" and (match := _CURSOR.fullmatch(sequence)):
                row, column = int(match[1]), int(match[2])
                if self.cpr_pending() and row > 0 and column > 0:
                    forwarded += sequence
                elif self.kind == "cursor" and row > 0 and column > 0:
                    self.settle("cursor", {"row": row, "column": column})
                elif row == 1 and 2 <= column <= 8 and now > self.grace:
                    forwarded += sequence
                else:
                    self.emit("report", report="CPR-late")
            else:
                forwarded += sequence
        if length - pos > 128:
            self.emit("report-fragment-dropped", length=length - pos, reason="bounded-prefix")
        else:
            self.pending, self.since = text[pos:], now
        return forwarded

    def _clear_paste(self) -> None:
        self._paste_parts.clear()
        self._paste_bytes = 0

    def _append_paste(self, text: str, start: int, end: int) -> None:
        if self._paste_rejected:
            return
        # 逐片计算字节数，避免在判断超限前复制并编码整段粘贴数据。
        for offset in range(start, end, 4096):
            part = text[offset:min(offset + 4096, end)]
            size = len(part) if part.isascii() else len(part.encode("utf-8", errors="surrogatepass"))
            if self._paste_bytes + size > PASTE_LIMIT_BYTES:
                self._paste_rejected = True
                self._clear_paste()
                self.emit("paste-rejected", limit_bytes=PASTE_LIMIT_BYTES)
                return
            self._paste_parts.append(part)
            self._paste_bytes += size

    def expire(self, now: float) -> str:
        if self.kind and now >= self.deadline:
            self.settle("timeout")
        if not self.pending or self.paste:
            return ""
        known = bool(re.match(r"^\x1b\[(?:\?[\d;]*|6;[\d;]*|\d+;[\d;]*)$", self.pending)) or self.pending.startswith("\x1b]11;")
        delay = 2 if self.pending.startswith(("\x1b[", "\x1b]11;")) else (.68 if now <= self.grace else .08)
        if now - self.since < delay:
            return ""
        pending, self.pending = self.pending, ""
        if known:
            self.emit("report-fragment-dropped", length=len(pending), reason="timeout")
            return ""
        return pending

    def dispose(self) -> None:
        if self.kind:
            self.settle("disposed")
        if self.paste:
            self.emit("paste-incomplete-on-exit")
        self._clear_paste()
        self.disposed, self.pending = True, ""


class ParserGate:
    """在 prompt_toolkit 3.0.52 的 VT 解析器前过滤输入。

    复用原解析器与终端原始模式，整个终端仍由一个输入读取者和一套模式恢复逻辑管理。
    """

    def __init__(self, source: Input, reports: Reports, clock: Callable[[], float]) -> None:
        self.reports, self.clock = reports, clock
        self._high_surrogate = ""
        self.owner = getattr(source, "console_input_reader", source)
        self.slot = "_vt100_parser" if hasattr(self.owner, "_vt100_parser") else "vt100_parser"
        self.original: Any = getattr(self.owner, self.slot, None)
        if self.original is None:
            raise RuntimeError("终端VT输入后端不兼容，请使用文本管道入口并保留诊断信息")
        setattr(self.owner, self.slot, self)

    def feed(self, text: str) -> None:
        text = self._high_surrogate + text
        self._high_surrogate = ""
        # Windows 的 prompt_toolkit 可能分次传入 UTF-16 单元，保留末尾高代理项等待下一次输入。
        if text and "\ud800" <= text[-1] <= "\udbff":
            self._high_surrogate, text = text[-1], text[:-1]
        self.original.feed(self.reports.feed(normalizeSurrogates(text), self.clock()))

    def flush(self) -> None:
        self.original.feed(self.reports.expire(self.clock()))
        self.original.flush()

    def tick(self) -> bool:
        text = self.reports.expire(self.clock())
        if text:
            self.original.feed(text)
            self.original.flush()
        return bool(text)

    def restore(self) -> None:
        setattr(self.owner, self.slot, self.original)
        self._high_surrogate = ""
        self.reports.dispose()


class TerminalQueries:
    """通过同一回包处理器串行发起有超时的终端查询，输入仍由既有读取者持有。"""

    def __init__(self, reports: Reports, write: Callable[[str, Callable[[], bool]], Awaitable[bool]],
                 *, isTTY: bool, cursor_offset: Callable[[], int] = lambda: 0) -> None:
        self.reports, self._write, self._enabled = reports, write, isTTY
        self._offset = cursor_offset
        self._lock = asyncio.Lock()
        self._expected: str | None = None
        self._pending: asyncio.Future[dict[str, int] | None] | None = None
        self._disposed = False

    def on_event(self, kind: str, **data: object) -> None:
        if kind != "query-ended" or data.get("query") != self._expected:
            return
        result = data.get("result")
        if self._pending is not None and not self._pending.done():
            value = result if isinstance(result, dict) and all(isinstance(k, str) and isinstance(v, int) for k, v in result.items()) else None
            self._pending.set_result(value)

    async def _query(self, kind: str, sequence: str, timeout: float = .65) -> dict[str, int] | None:
        async with self._lock:
            if self._disposed or not self._enabled or self.reports.kind is not None:
                return None
            self._pending = asyncio.get_running_loop().create_future()
            self._expected = kind
            self.reports.begin(kind, monotonic())
            try:
                if kind == "background":
                    self.reports.deadline = monotonic() + .25
                sent = await self._write(sequence, lambda: not self._disposed and self.reports.kind == kind)
                if not sent and kind != "background":
                    if self.reports.kind == kind:
                        self.reports.settle("unavailable")
                    return None
                try:
                    return await asyncio.wait_for(asyncio.shield(self._pending), timeout)
                except TimeoutError:
                    if self.reports.kind == kind:
                        self.reports.settle("timeout")
                    return None
            finally:
                if self.reports.kind == kind:
                    self.reports.settle("cancelled")
                self._pending = self._expected = None

    async def background(self) -> dict[str, int] | None:
        return await self._query("background", "\x1b]11;?\x07", .3)

    async def probe(self) -> dict[str, int] | None:
        return await self._query("probe", "\x1b[c\x1b[16t")

    async def cursor(self) -> dict[str, int] | None:
        # 查询发生在 prompt_toolkit 清空实时区之后，读到的是实时区起始行。
        # 加回已测得的行数，将位置换算为图像锚点使用的实时区末尾坐标。
        offset = self._offset()
        value = await self._query("cursor", "\x1b[6n")
        return {**value, "row": value["row"] + offset} if value and "row" in value else None

    def dispose(self) -> None:
        self._disposed = True
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(None)
