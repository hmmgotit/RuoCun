"""把模型的 NotifyUser 请求交给终端通知入口。"""

from __future__ import annotations

from ..tui.notifier import notify
from .schema import parameter, toolText
from .types import ToolArgs, ToolContext, builtinTool

_TEXT = toolText("notify-user")


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    if ctx.notifyUser is None:
        return "当前环境不支持终端提示；未发送桌面通知。"
    if notify("", args["message"], write=ctx.notifyUser, env=ctx.notificationEnv):
        return "终端提示已请求（best-effort，不保证用户当下看到）；未发送桌面通知。"
    return "终端提示未发送（通知已关闭或提示渠道不可用）；未发送桌面通知。"


notifyUserTool = builtinTool(
    "NotifyUser", "plan", _handler, _TEXT["description"], _TEXT["descriptionEn"],
    {"message": parameter("string", "要提示的内容(简明，仅显示在终端内，不发送桌面通知)", minLength=1)},
    required=["message"], shouldDefer=True,
)
