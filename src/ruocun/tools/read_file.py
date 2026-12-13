"""经路径授权后读取文本或受支持的图片，整理模型可见的行号和片段，并把本次读取基线交回会话。"""

from __future__ import annotations

import base64
import os
from pathlib import Path

from ..config.profiles import supportsVision
from . import paths
from .schema import parameter
from .types import ToolArgs, builtinTool


def _msg(query: paths.FileQuery, zh: str, en: str) -> str:
    return en if query.lang == "en" else zh


def _read_text(absolute: str, args: ToolArgs, query: paths.FileQuery) -> str:
    stat = os.stat(absolute)
    if stat.st_size > 5 * 1024 * 1024 and "offset" not in args and "limit" not in args:
        return _msg(
            query, f"Error: 文件过大({stat.st_size / 1024 / 1024:.1f}MB > 5MB)。请用 offset/limit 分段读,或用 Grep 精确定位。",
            f"Error: File too large ({stat.st_size / 1024 / 1024:.1f}MB > 5MB). Set offset and limit for a smaller read, or locate the text with Grep.",
        )
    if paths.isImagePath(args["path"]):
        data = Path(absolute).read_bytes()
        if len(data) > 5 * 1024 * 1024:
            return _msg(query, f"Error: 图片过大({len(data) / 1024 / 1024:.1f}MB > 5MB)。",
                        f"Error: Image too large ({len(data) / 1024 / 1024:.1f}MB > 5MB).")
        mediaType = paths.detectImageFormat(data)
        if mediaType is None:
            return _msg(query, "Error: 无法识别图片格式,支持 png/jpg/gif/webp。",
                        "Error: Could not identify the image. Read accepts PNG, JPG, GIF and WebP.")
        if query.sessionModel and not supportsVision(query.sessionModel):
            return f"Error: 当前模型 {query.sessionModel} 不支持图片输入,无法读取图片文件。"
        query.image = {"base64": base64.b64encode(data).decode("ascii"), "mediaType": mediaType}
        name = Path(args["path"]).name
        return _msg(query, f"[已读取图片: {name} ({len(data)} bytes, {mediaType})]",
                    f"[Image loaded: {name} ({len(data)} bytes, {mediaType})]")
    raw = Path(absolute).read_bytes().decode("utf-8", errors="replace")
    if "\0" in raw:
        return _msg(query, "Error: 看起来是二进制文件(含 NUL 字节),Read 只读文本。",
                    "Error: Found NUL bytes in this file. Read can display text or a supported image.")
    # 将基线绑定到实际读取前的 stat。读取期间若有外部修改，后续写入仍能发现原基线已失效。
    query.baseline = {"mtime": stat.st_mtime_ns / 1_000_000, "size": stat.st_size}
    lines = raw.split("\n")
    start = args.get("offset", 1) - 1
    if start >= len(lines):
        return _msg(query, f"(offset {args.get('offset')} 超过文件总行数 {len(lines)})",
                    f"(offset {args.get('offset')} exceeds total line count {len(lines)})")
    end = start + args.get("limit", 2000)
    bodyLines = [f"{number}\t{paths.truncateLine(line, query.lang, 2000, '本行')}"
                 for number, line in enumerate(lines[start:end], start + 1)]
    body = "\n".join(bodyLines)
    if "limit" not in args and end < len(lines):
        body += _msg(
            query, f"\n…(文件共 {len(lines)} 行,默认只显示前 2000 行;用 offset={end + 1} 续读,或用 Grep 精确定位)",
            f"\n…(File has {len(lines)} lines total; showing first 2000 by default; use offset={end + 1} to continue, or Grep for targeted search)",
        )
    if "limit" in args and len(lines) <= args["limit"] and start == 0:
        body += _msg(query, f"\n(文件共 {len(lines)} 行,已全部读取;下次读小文件可不传 limit,一次读完)",
                     f"\n(Read all {len(lines)} lines. You can leave limit out when opening small files.)")
    query.record(absolute, raw, bodyLines)
    query.accessed = True
    return body


readFileTool = builtinTool(
    "Read", "read", paths.fileQuery("open", _read_text),
    "读取文本并标出行号，或为视觉模型打开 PNG、JPG、GIF、WebP。文本默认最多读 2000 行，单行最多 2000 字符；"
    "超过 5 MB 时先指定 offset 或 limit。offset 从 1 开始，长文件可先用 Grep 找到位置。"
    "成功读取会建立 Edit 和 Write 所需的文件基线，传给 Edit 的原文应去掉行号。访问工作区外文件需要授权。",
    "Read numbered text, or open a PNG, JPG, GIF, or WebP for a model with image support. "
    "Text is capped at 2,000 lines by default and 2,000 characters per line. "
    "For files over 5 MB, set a one-based offset or a limit. Use Grep to locate a section. "
    "A successful text read records the baseline for Edit and Write. Leave line numbers out of Edit input. "
    "Access outside the workspace requires permission.",
    {
        "path": parameter("string", "相对工作区根目录的文件路径"),
        "offset": parameter("integer", "起始行号(1-based,含)", minimum=1),
        "limit": parameter("integer", "最多读取的行数", minimum=1),
    }, required=["path"],
)
