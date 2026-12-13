"""处理前台项目记忆的向量配置和选定历史补录。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from ..memory.command import _project_command, projectArgs
from ..memory.project_search import rebuildProjectIndex
from ..memory.project_store import ProjectMemory
from ..memory.project_vectors import configureVectors, vectorStatus
from ..memory.store import MemoryStore
from ..session.contract import RuntimeRecord
from .project_learning import backfill_project


async def projectCommand(
    text: str, project: ProjectMemory, store: MemoryStore, runtime: RuntimeRecord, *,
    redact_query: Callable[[str], str] | None = None,
) -> str | None:
    if text.split()[:2] != ["/memory", "project"]:
        return None
    try:
        args = projectArgs(text)
        if args[:1] == ["history"]:
            from .project_history_command import project_history_command

            return await project_history_command(args[1:], project, runtime, redact_query=redact_query)
        history_enabled = False
        if not args or args[0] in {"status", "enable", "vectors"}:
            from ..memory.history_store import HistoryStore

            history_enabled = await asyncio.to_thread(lambda: HistoryStore(project).enabled)
        if args in ([], ["status"], ["enable"]):
            status = await asyncio.to_thread(_project_command, args, project)
            return (status + "\n" + await asyncio.to_thread(vectorStatus, project, allow_history=history_enabled)
                    + "\n/memory project history status 查看历史原文检索。")
        if args[0] not in ("backfill", "vectors"):
            return None
        if not project.enabled and (args[0] != "vectors" or not history_enabled):
            return "当前工作区尚未开启工程记忆。"
        match args:
            case ["vectors"] | ["vectors", "status"]:
                return await asyncio.to_thread(vectorStatus, project, allow_history=history_enabled)
            case ["vectors", "off"]:
                return await asyncio.to_thread(configureVectors, project, "off", allow_history=history_enabled)
            case ["vectors", "local", *path] if len(path) <= 1:
                return await asyncio.to_thread(configureVectors, project, "local", model=path[0] if path else "",
                                               allow_history=history_enabled)
            case ["vectors", "remote", endpoint, model, *key] if len(key) <= 1:
                return await asyncio.to_thread(configureVectors, project, "remote", endpoint=endpoint, model=model,
                                               key_env=key[0] if key else "", allow_history=history_enabled)
            case ["vectors", "rebuild"]:
                if not project.enabled:
                    from ..memory.history_vectors import rebuild_history_vectors

                    return await rebuild_history_vectors(project)
                return await rebuildProjectIndex(store, project)
            case ["backfill", "session", *ids] if ids:
                counts = await asyncio.to_thread(backfill_project, project, runtime, session_ids=ids)
            case ["backfill", "range", lower, upper] if lower.isdecimal() and upper.isdecimal():
                counts = await asyncio.to_thread(backfill_project, project, runtime, since_ms=int(lower),
                                                 until_ms=int(upper))
            case ["vectors", *_]:
                return ("用法：/memory project vectors status|off|local [本机模型绝对路径]|"
                        "remote <embeddings地址> <模型> [密钥环境变量名]|rebuild")
            case _:
                return "用法：/memory project backfill session <会话ID…> 或 range <开始UTC毫秒> <结束UTC毫秒>。"
        return (f"补录完成。扫描会话 {counts['scanned']}，已入库 {counts['added']}，"
                f"已存在 {counts['existing']}，跳过 {counts['skipped']}。")
    except ValueError as exc:
        return "项目记忆操作未完成：" + str(exc)
    except OSError:
        return "项目记忆文件无法读取，操作未完成。"
