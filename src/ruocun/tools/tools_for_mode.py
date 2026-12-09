"""按权限模式生成模型可见的工具清单，仅暴露当前可用的 MCP 工具和已启用的延迟工具。"""
from collections.abc import Container
from typing import Literal

from ..client.types import ApiTool
from .registry import ToolRegistry
from .types import Tool, allowedInPlan

Mode = Literal["normal", "plan"]


def apiToolsForMode(registry: ToolRegistry, mode: Mode, lang: str | None = None, *,
                    denied: Container[str] = ()) -> list[ApiTool]:
    def visible(tool: Tool) -> bool:
        if tool.name in denied:
            return False
        return registry.isMcpVisible(tool.name) if mode == "normal" else allowedInPlan(tool.name, tool.capability)

    return registry.toApiTools(visible, lang, hideUnactivatedDeferred=True)
