"""把模型消息交给用户通知入口，可附带指定文件的有界文本预览。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..utf16 import utf16_clip, utf16_slice
from .schema import parameter
from .types import ToolArgs, ToolContext, builtinTool


async def _handle(args: ToolArgs, ctx: ToolContext) -> str:
    parts = [args["message"]]
    for path in args.get("attachments", []):
        absolute = Path(path)
        if not absolute.is_absolute():
            absolute = Path(ctx.cwd or ctx.workspaceRoot) / absolute
        try:
            content = (await asyncio.to_thread(absolute.read_bytes)).decode("utf-8", errors="replace")
            excerpt = utf16_clip(content, 4000, "\n…(已截断)")
            parts.append(f"\n---\n附件:{Path(path).name}\n```\n{excerpt}\n```")
        except (OSError, ValueError):
            parts.append(f"\n(附件 {path} 读取失败)")
    if args["status"] == "proactive":
        if ctx.onProgress is not None:
            ctx.onProgress(args["message"], ctx.toolCallId)
        elif ctx.notifyUser is not None:
            ctx.notifyUser(utf16_slice(args["message"], 100))
    return "\n".join(parts)
DESCRIPTION = (
    "发送用户可见的 Markdown 消息，可附工作区文件路径。回复当前问题用 status=normal；主动汇报进展或阻塞用 status=proactive。"
)
DESCRIPTION_EN = (
    "Send a user-visible Markdown message with optional workspace file attachments. Set "
    "status to normal for a reply or proactive for an update about progress or a "
    "blocker."
)


sendMessageTool = builtinTool(
    "SendUserMessage", "plan", _handle, DESCRIPTION, DESCRIPTION_EN,
    {
        "message": parameter("string", "要发给用户的消息(支持 markdown)"),
        "attachments": {"type": "array", "items": {"type": "string"},
                        "description": "要附带的文件路径(绝对或相对工作区根)"},
        "status": parameter("string", "'normal'=回复;'proactive'=主动推送", enum=["normal", "proactive"]),
    }, required=["message", "status"],
)
