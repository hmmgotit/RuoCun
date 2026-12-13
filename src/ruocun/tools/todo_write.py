"""校验 TodoWrite 提交的整份清单，再替换当前工具上下文的任务清单。"""

from __future__ import annotations

from copy import deepcopy

from .schema import objectSchema, parameter, toolText
from .todo_store import formatTodos
from .types import ToolArgs, ToolContext, ToolRejected, builtinTool

_METADATA = toolText("todo-write")


async def _todo(args: ToolArgs, ctx: ToolContext) -> str:
    todos = args["todos"]
    count = sum(todo["status"] == "in_progress" for todo in todos)
    if count > 1:
        raise ToolRejected(f"同一时刻最多一个 in_progress,当前有 {count} 个")
    ctx.todos = deepcopy(todos)
    if not todos:
        return "(任务清单已清空)"
    out = formatTodos(todos)
    if len(todos) >= 3 and all(todo["status"] == "completed" for todo in todos):
        out += ("\n\n（所有待办已标为完成。交付前回到用户的原始要求，逐条检查实际证据。"
                "涉及实质改动时，安排 verify 子代理独立核验。）")
    return out


_ITEM = objectSchema({
    "content": parameter("string", "祈使式描述,如 'Run tests'"),
    "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
    "activeForm": parameter("string", "进行式描述(参考),如 'Running tests';省略时用 content"),
}, ["content", "status"])
todoWriteTool = builtinTool(
    "TodoWrite", "plan", _todo, _METADATA["description"], _METADATA["descriptionEn"],
    {"todos": {"type": "array", "description": "完整任务列表", "items": _ITEM}},
    required=["todos"],
)
