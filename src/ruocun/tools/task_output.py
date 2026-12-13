"""按任务对象记录读取进度，只返回本次新增的可展示消息。工作目录快照属于会话内部信息，在此处略过。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from ..agent.agent_lifecycle import protectHistoryText
from ..agent.runtime_context import isRuntimeContext
from ..client.types import textContent
from .schema import parameter
from .types import ToolArgs, ToolContext, builtinTool

if TYPE_CHECKING:
    from ..agent.tasks import BgTask, TaskManager

DESCRIPTION = (
    "按 id 查看后台子代理新增的活动，每次读取推进游标。最终结果用 TaskGet 查看，需要等待且手头没有独立工作时用 TaskWait。手工任务没有中间输出。"
)

DESCRIPTION_EN = (
    "Read newly recorded activity from a background child by ID. The read advances a "
    "cursor. Use TaskGet for the final result, or TaskWait when no independent work "
    "remains. Manual records have no intermediate activity."
)

_cursors: WeakKeyDictionary[BgTask, int] = WeakKeyDictionary()


def _trunc(value: str) -> str:
    # 多读一个码点已足够判断 500 个 UTF-16 单元是否溢出，仍以替换字符处理断开的代理项。
    units = value[:501].encode("utf-16-le", errors="surrogatepass")
    return value if len(units) <= 1000 else units[:1000].decode("utf-16-le", errors="replace") + "…(截断)"


def _render(message: dict[str, Any]) -> str:
    if isRuntimeContext(message):
        return ""
    role = message.get("role")
    content = textContent(message.get("content"), " ").strip()
    if role == "assistant":
        parts = [_trunc(content)] if content else []
        for call in message.get("tool_calls") or ():
            function = call["function"]
            parts.append(f"[调用 {function['name']}] {_trunc(function['arguments'])}")
        return protectHistoryText("\n".join(parts), message) if parts else ""
    if role in {"tool", "user"} and content:
        return ("[结果] " if role == "tool" else "[追加消息] ") + protectHistoryText(_trunc(content), message)
    return ""


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    manager: TaskManager | None = getattr(ctx, "taskManager", None)
    if manager is None:
        return "当前环境不支持任务追踪。"
    task = manager.get(args["id"])
    if task is None:
        return f"未找到任务 {args['id']}。"
    if not task.messages:
        if task.status == "running":
            return "当前没有新活动。后台代理完成时会通知；手工任务的状态和详情请用 TaskGet 查询。"
        return "没有已记录的任务活动。用 TaskGet 查看结论。"
    fresh = task.messages[_cursors.get(task, 0):]
    _cursors[task] = len(task.messages)
    lines = [line for message in fresh if (line := _render(message))]
    if not lines:
        return f"状态: {task.status}(自上次查询以来没有新消息)。完成后会自动通知,不要连续查询。"
    return "\n".join([f"状态: {task.status}", *lines])


taskOutputTool = builtinTool(
    "TaskOutput", "read", _handler, DESCRIPTION, DESCRIPTION_EN,
    {"id": parameter("string", "任务 id(来自 TaskList/agent(background:true) 的返回)", minLength=1)},
    required=["id"],
)
