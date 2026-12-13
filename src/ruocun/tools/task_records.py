"""任务记录的查询、创建、更新与取消。执行器拥有的任务只能由执行器结算。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from .schema import parameter
from .types import ToolArgs, ToolContext, builtinTool

if TYPE_CHECKING:
    from ..agent.tasks import BgTask


_ICON = {
    "interrupted": "已中断", "unknown": "待核实", "launching": "待启动", "canceling": "取消中", "running": "▶",
    "completed": "☑", "failed": "✗", "canceled": "☐",
}


def renderTaskList(tasks: Sequence[BgTask], *, include_finished: bool = False) -> str:
    if not tasks:
        return "(暂无任务)" if include_finished else "(暂无运行中的任务)"
    return "\n".join(f"{_ICON[task.status]} {task.id}  {task.description}" for task in tasks)


def _iso(timestamp: int | None) -> str:
    if timestamp is None:
        return "未记录"
    return datetime.fromtimestamp(timestamp / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _id_fields() -> dict[str, Any]:
    return {"id": parameter("string", "任务 id", minLength=1)}


async def _dispatch(operation: Literal["list", "create", "stop", "get", "update"], args: ToolArgs, ctx: ToolContext) -> str:
    if (operation == "stop" and not hasattr(ctx, "taskManager")) or ctx.taskManager is None:
        return "当前环境不支持任务追踪。"
    if operation == "list":
        include_finished = args.get("include_finished", False)
        tasks = ctx.taskManager.all() if include_finished else ctx.taskManager.running()
        return renderTaskList(tasks, include_finished=include_finished)
    if operation == "create":
        task_id = await ctx.taskManager.create(args["description"])
        task = ctx.taskManager.get(task_id)
        assert task is not None
        return f"已创建任务 {task_id}:{task.description}"
    manager = ctx.taskManager
    task_id = args["id"]
    if operation == "stop":
        canceled = await manager.cancel(task_id)
        if canceled == "canceling":
            return f"已请求取消任务 {task_id},等待执行器确认停止。"
        if canceled == "canceled":
            return f"已取消任务 {task_id}。"
        return f"任务 {task_id} 不存在、已结束、正在取消或无法中止,未生效。"
    status = args.get("status") if operation == "update" else None
    task = manager.get(task_id)
    if task is None:
        return f"未找到任务 {task_id}。"
    if operation == "get":
        lines = [f"id: {task.id}", f"描述: {task.description}", f"状态: {task.status}", f"开始: {_iso(task.startedAt)}"]
        if task.endedAt is not None:
            lines.append(f"结束: {_iso(task.endedAt)}")
        if task.result:
            lines.append(f"结果:\n{task.result}")
        if task.error:
            lines.append(f"报错:\n{task.error}")
        return "\n".join(lines)
    if status and task.kind != "manual":
        return "执行任务由运行时结算,请用 TaskStop 请求取消。"
    if not await manager.update(task_id, description=args.get("description"), status=status, result=args.get("result")):
        return f"任务 {task_id} 已结束,状态不可再改(若本次同时改了 description,那部分已生效)。"
    return f"已更新任务 {task_id}。"


taskListTool = builtinTool(
    "TaskList", "read", partial(_dispatch, "list"),
    "列出当前会话的任务摘要。默认展示在跑的任务，打开 include_finished 可查历史。拿到 id 后用 TaskGet 看详情。",
    "List task summaries for this session. Running work is shown by default. Set "
    "include_finished to see history and use TaskGet for details about an ID.",
    {"include_finished": parameter("boolean", "是否连已结束(完成/失败/取消)的任务也列出,默认 false")},
)


taskCreateTool = builtinTool(
    "TaskCreate", "plan", partial(_dispatch, "create"),
    "为需要跨轮追踪的手工工作建一条任务记录，返回稳定 id。初始状态是 running，处理完要用 TaskUpdate 收尾。要运行子代理时调用 Agent。",
    "Create a tracked record for manual work spanning turns. The record starts as "
    "running and has a stable ID. Close it with TaskUpdate when the work ends. Use "
    "Agent to launch a child.",
    {"description": parameter("string", "任务描述(简明扼要,会展示给用户)", minLength=1)},
    required=["description"], persistentEffect=True,
)


taskStopTool = builtinTool(
    "TaskStop", "exec", partial(_dispatch, "stop"),
    "请求停止运行中的任务。代理任务在执行器确认结束前显示 canceling；手工任务记录直接进入 canceled。已有文件变更需要另外检查。要重跑请创建新任务。",
    "Request that a running task stop. An agent task remains canceling until its runner "
    "confirms exit. A manual record moves directly to canceled. Review any existing "
    "file changes separately. Start a new task to rerun the work.",
    _id_fields(), required=["id"],
)


taskGetTool = builtinTool(
    "TaskGet", "read", partial(_dispatch, "get"),
    "按任务 id 查看状态、起止时间和最终结果或失败原因。可从 TaskList 或创建任务的响应查到 id。仍在运行时可能还没有结果。",
    "Get a task’s state, timestamps, and final result or failure by ID. Obtain the ID "
    "from TaskList or the call that created the task. A running task may have no final "
    "result yet.",
    _id_fields(), required=["id"],
)


taskUpdateTool = builtinTool(
    "TaskUpdate", "plan", partial(_dispatch, "update"),
    "按 id 修改任务描述。手工任务还可以用 completed、failed、canceled 结束并附结果。执行任务由运行器结算。",
    "Edit a task description by ID. Manual records can also be closed as completed, failed, "
    "or canceled with a result. The runner settles tasks that execute work.",
    {
        **_id_fields(),
        "description": parameter("string", "新描述(可选)"),
        "status": parameter("string", "要转到的结束状态(可选;已结束的任务无法再改)", enum=["completed", "failed", "canceled"]),
        "result": parameter("string", "结论(status=completed 时)或原因(status=failed 时)"),
    }, required=["id"], persistentEffect=True,
)
