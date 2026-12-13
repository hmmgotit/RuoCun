"""将 ToolSearch 的查询交给当前上下文的搜索入口，按需透露匹配的工具定义。"""

from .schema import parameter, toolText
from .types import ToolArgs, ToolContext, builtinTool

_metadata = toolText("tool-search")


async def _handler(args: ToolArgs, ctx: ToolContext) -> str:
    return ctx.searchTools(args["query"]) if ctx.searchTools else "当前环境不支持工具搜索。"


toolSearchTool = builtinTool(
    "ToolSearch", "read", _handler, _metadata["description"], _metadata["descriptionEn"],
    {"query": parameter("string", "搜索关键词(匹配工具名或描述,不分大小写)", minLength=1)},
    required=["query"],
)
