"""把周期任务的创建、查询和删除请求交给同一个计划服务，显示列表中可供删除使用的序号。"""
from __future__ import annotations

from functools import partial
from typing import Literal

from ..schedule import ScheduleService
from .schema import objectSchema, parameter
from .types import Tool, ToolArgs, ToolContext

cronCreateTool_DESCRIPTION = (
    "创建定时任务。用本地时区的五字段 cron 表达式和要运行的 prompt 注册系统任务，机器运行时触发。"
    "任务使用无界面的若存进程，日志写入 ~/.ruocun/schedule.log。"
    "recurring=false 为一次性标记，完成后仍需删除。durable=false 与 Windows 均不支持。"
)
cronCreateTool_DESCRIPTIONEN = (
    "Register a prompt with the system scheduler using a five-field cron expression in local time. "
    "The machine must be running. The headless run logs to ~/.ruocun/schedule.log. "
    "With recurring=false, remove the entry after it runs. Session-only entries and Windows are unsupported."
)
cronDeleteTool_DESCRIPTION = "从系统定时器移除一项任务。jobId 取 CronList 显示的序号。Windows 不支持。"
cronDeleteTool_DESCRIPTIONEN = "Remove a system schedule using the jobId from CronList. Unavailable on Windows."
cronListTool_DESCRIPTION = "查看系统定时任务的序号、时间表达式和执行内容概要。Windows 不支持。"
cronListTool_DESCRIPTIONEN = "Show the system schedule, with job IDs, timing expressions, and prompt previews. Unavailable on Windows."

_CREATE = objectSchema({
    "cron": parameter("string", "5 字段 cron,如 '0 9 * * *'(每天 9 点)"),
    "prompt": parameter("string", "到点要跑的 prompt"),
    "recurring": parameter("boolean", "true=循环(默认);false=一次性标记(需手动删除)"),
    "durable": parameter("boolean", "显式 false 的会话内调度暂不支持;省略或 true 写 OS crontab"),
}, ["cron", "prompt"])
_DELETE = objectSchema({"jobId": parameter("integer", "CronList 里的序号", minimum=1)}, ["jobId"])


async def runSchedule(service: ScheduleService, tool: Literal["Schedule", "add", "remove", "list"],
                      args: ToolArgs, ctx: ToolContext) -> str:
    """四个工具共用同一调度服务，只有 CronCreate 支持一次性标记。"""
    combined = tool == "Schedule"
    action = args["action"] if combined else tool
    output: list[str] = []
    if action == "add":
        if not args.get("cron") or not args.get("prompt"):
            return "add 需要 cron(5 字段)和 prompt。" if combined else "需要 cron(5 字段)和 prompt。"
        if not combined and args.get("durable") is False:
            return "session-only 定时任务(durable=false)暂不支持，本工具不创建会话内调度。"
        prompt = args["prompt"]
        once = not combined and args.get("recurring") is False
        if once:
            prompt = f"[一次性任务] {prompt}\n(完成后请运行 ruocun schedule remove 删除此定时任务)"
        added = await service.add(args["cron"], prompt, ctx.workspaceRoot, output.append, ctx.signal)
        if once and added:
            output.append("注意:一次性任务执行后需手动删除(用 CronDelete 或 ruocun schedule remove)。\n")
    elif action == "list":
        await service.list(output.append, ctx.signal)
    else:
        if combined and args.get("index") is None:
            return "remove 需要 index(先 list 看序号)。"
        await service.remove(args["index" if combined else "jobId"], output.append, ctx.signal)
    return "".join(output).strip() or ("(暂无定时任务)" if tool == "list" else "(完成)")


def createCronTools(service: ScheduleService | None = None) -> tuple[Tool, Tool, Tool]:
    current = service or ScheduleService()
    return (Tool(name="CronCreate", description=cronCreateTool_DESCRIPTION, descriptionEn=cronCreateTool_DESCRIPTIONEN,
                 schema=_CREATE, capability="exec", shouldDefer=True, handler=partial(runSchedule, current, "add")),
            Tool(name="CronDelete", description=cronDeleteTool_DESCRIPTION, descriptionEn=cronDeleteTool_DESCRIPTIONEN,
                 schema=_DELETE, capability="exec", shouldDefer=True, handler=partial(runSchedule, current, "remove")),
            Tool(name="CronList", description=cronListTool_DESCRIPTION, descriptionEn=cronListTool_DESCRIPTIONEN,
                 schema=objectSchema({}, []), capability="read", shouldDefer=True, handler=partial(runSchedule, current, "list")))


cronCreateTool, cronDeleteTool, cronListTool = createCronTools()
