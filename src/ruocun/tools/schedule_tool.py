"""将一次性安排与周期任务工具装配到同一个计划服务，由该服务管理任务存储。"""
from __future__ import annotations

from functools import partial

from ..schedule import ScheduleService
from .schema import objectSchema, parameter
from .types import Tool

scheduleTool_DESCRIPTION = "管理系统定时任务。先查看当前平台是否可用。add 需要五字段 cron 和 prompt，list 列任务及序号，remove 用该序号删除。"
scheduleTool_DESCRIPTIONEN = (
    "Manage system scheduling where supported. add takes a five-field cron and a "
    "prompt, list shows the scheduled entries and their indexes, and remove deletes an "
    "entry by its index."
)

_SCHEMA = objectSchema({
    "action": parameter("string", "add 添加 / list 列出 / remove 删除", enum=["add", "list", "remove"]),
    "cron": parameter("string", "add:5 字段 cron,如 '0 9 * * *'(每天 9 点)"),
    "prompt": parameter("string", "add:到点要跑的 prompt"),
    "index": parameter("integer", "remove:ruocun schedule list 里的序号", minimum=1),
}, ["action"])


def createScheduleTools(service: ScheduleService | None = None) -> tuple[Tool, Tool, Tool, Tool]:
    from .cron_tools import createCronTools, runSchedule

    current = service or ScheduleService()
    tool = Tool(name="Schedule", description=scheduleTool_DESCRIPTION, descriptionEn=scheduleTool_DESCRIPTIONEN,
                schema=_SCHEMA, capability="exec", shouldDefer=True, handler=partial(runSchedule, current, "Schedule"))
    return tool, *createCronTools(current)


scheduleTool = createScheduleTools()[0]
