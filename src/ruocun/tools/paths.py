"""供文件工具共用路径归类、访问审批、读取基线、写入锁和原子替换。覆写前比较当前文件与读取时的元信息，发现冲突便要求重新读取。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import weakref
from codecs import utf_16_le_decode, utf_16_le_encode
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal, NamedTuple, ParamSpec, TypeVar

from ..client.types import ImageData
from ..permissions.sanitize import hasSuspiciousUnicode
from .types import ReadMeta, ToolArgs, ToolContext, ToolRejected

if TYPE_CHECKING:
    from ..memory.project_clues import ReadReceipt

fileIOSlots: ContextVar[asyncio.Semaphore | None] = ContextVar("file_io_slots", default=None)
_Params = ParamSpec("_Params")
_Result = TypeVar("_Result")


async def runFileIO(operation: Callable[_Params, _Result], *args: _Params.args, **kwargs: _Params.kwargs) -> _Result:
    slots = fileIOSlots.get()
    if slots is None:
        return await asyncio.to_thread(operation, *args, **kwargs)
    async with slots:
        return await asyncio.to_thread(operation, *args, **kwargs)


class ClassifiedPath(NamedTuple):
    abs: str
    external: bool


def _within(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def classifyPath(workspaceRoot: str, p: str) -> ClassifiedPath:
    root = os.path.abspath(workspaceRoot)
    suspicious = hasSuspiciousUnicode(p)
    absolute = os.path.abspath(os.path.join(root, p.replace("\0", "")))
    external = suspicious or not _within(os.path.normcase(root), os.path.normcase(absolute))
    if os.path.exists(root):
        real_root, real_target = os.path.realpath(root), os.path.realpath(absolute)
        if real_root != root or real_target != absolute:
            external |= not _within(os.path.normcase(real_root), os.path.normcase(real_target))
    return ClassifiedPath(absolute, external)


def resolveInWorkspace(workspaceRoot: str, p: str) -> str:
    absolute, external = classifyPath(workspaceRoot, p)
    if external:
        raise ValueError(f"路径越界:{p} 超出工作区")
    return absolute


def isImagePath(p: str) -> bool:
    return Path(p).suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def detectImageFormat(data: bytes) -> str | None:
    """按文件开头的特征字节识别图片格式。"""
    for prefix, mediaType in ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"),
                              (b"GIF", "image/gif"), (b"RIFF", "image/webp")):
        if data.startswith(prefix):
            return mediaType
    return None


async def approvedPath(ctx: ToolContext, p: str, *, write: bool = False) -> str:
    target = os.path.join(ctx.cwd or ctx.executionRoot, p)
    absolute, external = await runFileIO(classifyPath, ctx.executionRoot, target)
    if ctx.signal.is_set():
        raise InterruptedError("工具调用已取消")
    if external:
        approve = ctx.approveExternalWrite if write else ctx.approveExternalRead
        if approve is None or not await approve(absolute):
            raise ToolRejected(f"Error: {p} 在工作区之外,未获授权访问。")
    if ctx.signal.is_set():
        raise InterruptedError("工具调用已取消")
    return absolute


def queryDenied(ctx: ToolContext, path: str, verb: Literal["search", "list", "open"]) -> str:
    if ctx.lang == "en":
        return f"Error: {path} is outside your workspace. Approve access in the permission prompt to {verb} it."
    return f"Error: {path} 在工作区之外，未获授权访问。可在权限提示中批准。"


@dataclass(slots=True)
class FileQuery:
    """工作线程只接收本次查询所需的数据，基线、图片和回执在业务循环发布。"""

    signal: threading.Event
    lang: str
    sessionModel: str | None
    receipt_root: str | None
    receipt: ReadReceipt | None = None
    baseline: ReadMeta | None = None
    image: ImageData | None = None
    accessed: bool = False

    def record(self, absolute: str, raw: str, lines: list[str]) -> None:
        if self.receipt_root is not None:
            from ..memory.project_clues import ReadReceipt

            self.receipt = ReadReceipt.from_read(self.receipt_root, absolute, raw, lines)


def fileQuery(
    verb: Literal["search", "list", "open"], worker: Callable[[str, ToolArgs, FileQuery], str],
) -> Callable[[ToolArgs, ToolContext], Awaitable[str]]:
    async def execute(args: ToolArgs, ctx: ToolContext) -> str:
        path = args["path"] if verb == "open" else args.get("path", ".")
        try:
            absolute = await approvedPath(ctx, path)
        except ToolRejected:
            return queryDenied(ctx, args.get("path", "undefined"), verb)
        call_id = ctx.toolCallId
        capture = ctx.projectReadReceipts is not None and call_id and not ctx.subagentDepth
        query = FileQuery(ctx.signal, ctx.lang, ctx.sessionModel, ctx.executionRoot if capture else None)
        run = runFileIO if verb == "open" else asyncio.to_thread
        text = await run(worker, absolute, args, query)
        if query.receipt is not None and call_id and ctx.projectReadReceipts is not None and not ctx.signal.is_set():
            ctx.projectReadReceipts[call_id] = query.receipt
        if query.baseline is not None:
            ctx.readFiles.add(absolute)
            ctx.readMeta[absolute] = query.baseline
        if query.image is not None:
            ctx.currentImageData = query.image
        if query.accessed and ctx.onFileAccessed is not None:
            ctx.onFileAccessed(absolute)
        return text

    return execute


def truncateLine(line: str, lang: str, limit: int, subject: str) -> str:
    """按 UTF-16 单元截取文件行。短行直接返回，需要时只编码一次。"""
    if len(line) <= limit // 2:
        return line
    raw = None if line.isascii() else utf_16_le_encode(line, "surrogatepass")[0]
    length = len(line) if raw is None else len(raw) // 2
    if length <= limit:
        return line
    prefix = line[:limit] if raw is None else utf_16_le_decode(raw[:limit * 2], "surrogatepass", True)[0]
    note = f"(line has {length} chars, truncated)" if lang == "en" else f"({subject}共 {length} 字符,已截断)"
    return prefix + "…" + note


def fileMeta(absolute: str) -> ReadMeta:
    stat = os.stat(absolute)
    return {"mtime": stat.st_mtime_ns / 1_000_000, "size": stat.st_size}


def checkReadBaseline(absolute: str, path: str, ctx: ToolContext) -> None:
    meta = ctx.readMeta.get(absolute)
    if meta is not None:
        try:
            current = fileMeta(absolute)
        except OSError as exc:
            raise ToolRejected(f"写入前无法核对文件:{path}。请重新 Read。{exc}") from exc
        if current != meta:
            raise ToolRejected(f"文件自上次 Read 后已被外部改动:{path}。请重新 Read 看最新内容再写,以免覆盖他人改动。")


def refreshReadBaseline(absolute: str, ctx: ToolContext) -> None:
    ctx.readMeta[absolute] = fileMeta(absolute)
    ctx.readFiles.add(absolute)


_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_lock_guard = threading.Lock()


@contextmanager
def fileLock(absolute: str) -> Iterator[None]:
    key = os.path.normcase(os.path.realpath(absolute))
    with _lock_guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        yield


def atomicWrite(absolute: str, content: str, *, create_only: bool = False) -> None:
    parent = os.path.dirname(absolute)
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{Path(absolute).name}.ruocun-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content.encode("utf-8"))
        if create_only:
            os.link(temporary, absolute)
        else:
            os.replace(temporary, absolute)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
