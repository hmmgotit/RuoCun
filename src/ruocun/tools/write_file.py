"""检查写入权限与读取基线，再通过原子替换写入文本。覆写已有文件时先校验读过的版本，以免覆盖后来修改。"""

from __future__ import annotations

import os

from .file_recovery import PreparedFileWrite, runPreparedFileWrite
from .paths import checkReadBaseline
from .schema import parameter
from .types import ToolArgs, ToolContext, ToolRejected, builtinTool


async def _write(args: ToolArgs, ctx: ToolContext) -> str:
    return await runPreparedFileWrite(args, ctx, _prepare_write, track_write=True)


def _prepare_write(absolute: str, args: ToolArgs, ctx: ToolContext) -> PreparedFileWrite:
    exists = os.path.exists(absolute)
    if ctx.stagedWrite is not None and (args != ctx.stagedWrite or os.path.lexists(absolute)):
        raise ToolRejected("暂存文件必须按原参数新建，目标已存在或参数有变化。")
    if exists:
        if absolute not in ctx.readFiles:
            raise ToolRejected(f"覆盖已存在文件前请先用 Read 读过它:{args['path']}")
        # 已有改动等待命令验证时，先拦截整篇覆写，保留模型做局部 Edit 的路径。
        if absolute in ctx.pendingUnverifiedWrites:
            raise ToolRejected(
                f"拒绝写入：{args['path']} 的现有改动还未经命令验证。"
                "请先运行与该文件有关的检查，再根据反馈决定是否整篇覆盖。已经定位到局部问题时可直接用 Edit。"
            )
        checkReadBaseline(absolute, args["path"], ctx)
    count = args["content"].count("\n") + 1
    result = f"Wrote {args['path']} ({count} lines)" if ctx.lang == "en" else f"已写入 {args['path']}({count} 行)"
    return PreparedFileWrite(args["content"], result, expect_missing=not exists)


writeFileTool = builtinTool(
    "Write", "write", _write,
    "创建文件或替换整个文件，content 应是写完后要保留的完整内容。覆盖已有文件前先用 Read 查看。局部改动用 "
    "Edit；新文件放在工作区允许的路径。写入后检查文件内容和变更范围。",
    "Create a file or replace its entire contents. Supply the complete desired file in "
    "content and read an existing file first. Use Edit for local changes. Keep the path "
    "within the workspace and verify the resulting contents and diff.",
    {
        "path": parameter("string", "相对工作区根目录的文件路径"),
        "content": parameter("string", "文件的完整内容"),
    }, required=["path", "content"],
)
