"""向当前回合绑定的等待控制入口登记等待请求，由后台运行时决定何时继续。"""

from __future__ import annotations

from ..agent.background_runtime import currentWaitControl
from .schema import toolText
from .types import ToolArgs, ToolContext, builtinTool

_TEXT = toolText("task-wait")


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    control = currentWaitControl()
    request = control.request if control is not None else ctx.requestTaskWait
    if request is None or ctx.subagentDepth > 0:
        return "Error: 当前环境不支持 TaskWait。"
    return request({"ids": args["ids"], "mode": args.get("mode", "any")})


taskWaitTool = builtinTool(
    "TaskWait", "read", _handler, _TEXT["description"], _TEXT["descriptionEn"],
    {
        "ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
        },
        "mode": {"type": "string", "enum": ["any", "all"], "default": "any"},
    }, required=["ids"],
)
