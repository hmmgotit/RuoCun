"""通过任务管理器修改当前任务的描述或状态，保留管理器负责的状态约束。"""

from .task_records import taskUpdateTool as taskUpdateTool

DESCRIPTION = taskUpdateTool.description
DESCRIPTION_EN = taskUpdateTool.descriptionEn
