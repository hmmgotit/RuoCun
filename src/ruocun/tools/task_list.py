"""按请求列出全部或运行中的子代理任务，输出适合模型读取的状态列表。"""

from .task_records import renderTaskList as renderTaskList
from .task_records import taskListTool as taskListTool

DESCRIPTION = taskListTool.description
DESCRIPTION_EN = taskListTool.descriptionEn
