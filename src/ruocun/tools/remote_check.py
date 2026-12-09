"""Run a check bound by the caller to a specific remote workspace."""
from __future__ import annotations

import asyncio
from pathlib import Path

from ..memory.remote_checks import RemoteChecks, RemoteReceipt
from .execute import ShellToolOutput
from .schema import objectSchema
from .types import Tool, ToolContext, ToolRejected


def makeRemoteCheckTool(checks: RemoteChecks, workspace: Path, receipts: dict[str, RemoteReceipt]) -> Tool:
    async def run(args: dict[str, str], ctx: ToolContext) -> str:
        if ctx.subagentDepth or Path(ctx.cwd or ctx.workspaceRoot).resolve() != workspace:
            raise ToolRejected("远端检查只绑定当前主会话的原始工作区。")
        if not ctx.toolCallId or ctx.signal.is_set():
            raise ToolRejected("远端检查未取得有效的工具调用。")
        result = await asyncio.to_thread(checks.run, args["name"])
        if ctx.signal.is_set():
            raise ToolRejected("远端检查已中断，结果未采纳。")
        receipts[ctx.toolCallId] = result
        if result.exit_code is None:
            raise ToolRejected("远端检查未取得可信的退出状态。")
        return ShellToolOutput(f"{result.output}\n[exit {result.exit_code}]", failed=result.exit_code != 0)

    return Tool("RemoteCheck", "在显式绑定的远端工作区执行已配置的检查，核对实际退出码和源文件版本。",
                objectSchema({"name": {"type": "string", "enum": list(checks.names)}}, ["name"]),
                "exec", run, persistentEffect=True)
