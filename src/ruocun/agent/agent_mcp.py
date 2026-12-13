"""按代理定义为子代理准备专属的命名 MCP 资源。连接和传输沿用公共实现，资源生命周期由本次子代理执行管理。"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..json_codec import sortedJson, strictSortedJson
from ..mcp.mcp import McpManager
from ..tools.registry import ToolRegistry
from ..tools.types import ToolContext
from .agent_defs import AgentDefinition


class AgentMcpRuntime:
    def __init__(self, registry: ToolRegistry, config: Mapping[str, Any], ctx: ToolContext,
                 env: Mapping[str, str], redact: Callable[[str], str] | None) -> None:
        self.config, self.env, self.redact = copy.deepcopy(dict(config)), dict(env), redact
        self.registry = registry
        self.lang = ctx.lang
        self.cwd = str(Path(ctx.cwd or ctx.workspaceRoot).resolve())
        self.manager = McpManager(registry, self.config, Path(ctx.cwd or ctx.workspaceRoot), env, redact=redact)
        self._opened = False
        self._closed = False
        self._handoff: tuple[str, list[str]] | None = None

    @property
    def definition_digest(self) -> str:
        material = strictSortedJson({"mcpServers": self.config.get("mcpServers", {}), "cwd": self.cwd})
        return hashlib.sha256(material.encode("utf-8", errors="backslashreplace")).hexdigest()

    def _schemas(self) -> tuple[str, list[str]]:
        prefixes = tuple(f"mcp__{name}__" for name in self.config.get("mcpServers", {}))
        tools = self.registry.toApiTools(lambda tool: tool.name.startswith(prefixes), self.lang)
        visible = [name for item in tools if self.registry.isMcpVisible(name := item["function"]["name"])]
        tools.sort(key=lambda tool: tool["function"]["name"])
        return sortedJson(tools), visible

    async def open(self) -> None:
        if self._closed:
            raise ValueError("子代理 MCP 资源已关闭，必须由新 owner 重建。")
        if not self._opened:
            try:
                await self.manager.init()
                if self._handoff is not None:
                    expected, visible = self._handoff
                    if self._schemas()[0] != expected:
                        raise ValueError("原子代理 MCP 工具定义已变更，未交接执行。")
                    self.registry.restoreMcpVisibility(visible)
                self._opened = True
            except BaseException:
                await self.close()
                raise

    async def close(self) -> None:
        if not self._closed:
            await self.manager.close()
            self._closed = True

    def rebind(self, registry: ToolRegistry, ctx: ToolContext) -> AgentMcpRuntime:
        handoff = self._schemas()
        for name in self.config.get("mcpServers", {}):
            registry.unregisterByPrefix(f"mcp__{name}__")
        rebound = AgentMcpRuntime(registry, self.config, ctx, self.env, self.redact)
        rebound._handoff = handoff
        return rebound


def createAgentMcpFactory(
    config: Mapping[str, Any], env: Mapping[str, str], *, redact: Callable[[str], str] | None = None,
) -> Callable[[AgentDefinition, ToolRegistry, ToolContext], AgentMcpRuntime | None]:
    frozen, environment = copy.deepcopy(dict(config)), dict(env)

    def create(definition: AgentDefinition, registry: ToolRegistry, ctx: ToolContext) -> AgentMcpRuntime | None:
        declared = frozen.get("mcpServers", {})
        selected = {name: copy.deepcopy(declared[name]) for name in definition.mcp_servers
                    if isinstance(declared, dict) and name in declared}
        return AgentMcpRuntime(registry, {"mcpServers": selected}, ctx, environment, redact) if selected else None

    return create
