"""从当前子代理任务管理器读取指定任务的状态和描述，并将时间转换为可显示的格式。"""

from .task_records import taskGetTool as taskGetTool

DESCRIPTION = taskGetTool.description
DESCRIPTION_EN = taskGetTool.descriptionEn
