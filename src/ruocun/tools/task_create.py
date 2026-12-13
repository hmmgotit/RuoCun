"""通过当前任务管理器登记手工任务，返回供后续查询和更新使用的任务编号。"""

from .task_records import taskCreateTool as taskCreateTool

DESCRIPTION = taskCreateTool.description
DESCRIPTION_EN = taskCreateTool.descriptionEn
