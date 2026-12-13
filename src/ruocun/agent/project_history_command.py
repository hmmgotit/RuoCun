"""在交互前台管理历史原文的纳入、查看与授权。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from ..memory.history_output import render_history, render_history_hits
from ..memory.history_search import search_history
from ..memory.history_store import HistoryImport, HistoryStore
from ..memory.history_vectors import (
    history_cloud_allowed,
    rebuild_history_vectors,
    set_history_cloud,
)
from ..memory.project_store import ProjectMemory
from ..session.contract import RuntimeRecord

_USAGE = (
    "用法：/memory project history <命令>\n"
    "  status · enable [all] · backfill all|session <ID…>|range <开始UTC毫秒> <结束UTC毫秒>\n"
    "  search [--source <工作区绝对路径>] <查询> · read <引用> [上下文字符数]\n"
    "  grant|revoke <读方工作区绝对路径> · forget <引用> · forget session <ID>\n"
    "  cloud on|off · rebuild"
)
_EMPTY = "未找到当前可读的历史原文。"


def _summary(counts: HistoryImport) -> str:
    return f"补录完成。已纳入 {counts.added}，已存在 {counts.existing}，跳过 {counts.skipped}。"


def _workspace(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("请使用工作区的绝对路径。")
    return path


async def project_history_command(
    args: list[str], project: ProjectMemory, runtime: RuntimeRecord, *,
    redact_query: Callable[[str], str] | None = None,
) -> str:
    history = HistoryStore(project)
    match args:
        case [] | ["status"]:
            state = await asyncio.to_thread(history.status)
            if not state.enabled:
                return "当前工作区尚未开启历史原文检索。用 /memory project history enable 开启。"
            allowed = "、".join(str(reader) for reader in state.readers) or "无"
            cloud = "已允许" if await asyncio.to_thread(history_cloud_allowed, project) else "关闭"
            return (f"历史原文检索已开启。启用时间（UTC 毫秒）{state.enabled_since_ms}，"
                    f"已纳入消息 {state.messages}。\n授权读方 {allowed}。历史原文云向量 {cloud}。")
        case ["enable"] | ["enable", "all"]:
            changed = await asyncio.to_thread(history.enable)
            notice = "已开启历史原文检索。" if changed else "历史原文检索已开启。"
            if args[-1] == "all":
                counts = await asyncio.to_thread(history.backfill, runtime)
                return f"{notice}\n{_summary(counts)}"
            return f"{notice} 默认从首次开启时刻纳入。"
        case ["help"]:
            return _USAGE
    if not await asyncio.to_thread(lambda: history.enabled):
        return "当前工作区尚未开启历史原文检索。用 /memory project history enable 开启。"
    match args:
        case ["backfill", "all"]:
            return _summary(await asyncio.to_thread(history.backfill, runtime))
        case ["backfill", "session", *ids] if ids:
            return _summary(await asyncio.to_thread(history.backfill, runtime, session_ids=ids))
        case ["backfill", "range", lower, upper] if lower.isdecimal() and upper.isdecimal():
            return _summary(await asyncio.to_thread(history.backfill, runtime, since_ms=int(lower), until_ms=int(upper)))
        case ["search", *words] if words:
            workspace = None
            if words[0] == "--source":
                if len(words) < 3:
                    return _USAGE
                workspace, words = words[1], words[2:]
            query = " ".join(words)
            if redact_query is not None:
                query = redact_query(query)
            source = _workspace(workspace) if workspace is not None else None
            hits = await search_history(project, query, source=source)
            return render_history_hits(hits, protected=False, query=query) or _EMPTY
        case ["read", ref] | ["read", ref, _]:
            context = int(args[2]) if len(args) == 3 else 250
            excerpt = await asyncio.to_thread(history.read, ref, context=context)
            if excerpt is None:
                return _EMPTY
            return render_history(excerpt, max_chars=16000, protected=False, anchor=excerpt.match_start) or _EMPTY
        case ["grant", reader]:
            changed = await asyncio.to_thread(history.grant, _workspace(reader))
            return "已授予该工作区主动读取本工作区原文的权限。" if changed else "该工作区已获授权。"
        case ["revoke", reader]:
            changed = await asyncio.to_thread(history.revoke, _workspace(reader))
            return "已取消该工作区的历史原文读取权。" if changed else "该工作区没有历史原文读取权。"
        case ["forget", "session", session_id]:
            changed = await asyncio.to_thread(history.forget_session, session_id)
            return "已忘记该会话的历史原文。" if changed else "该会话已忘记或当前工作区未拥有它。"
        case ["forget", ref]:
            changed = await asyncio.to_thread(history.forget, ref)
            return "已忘记该原文区间。" if changed else "该原文区间已忘记或当前工作区未拥有它。"
        case ["cloud", ("on" | "off") as choice]:
            allow_cloud = choice == "on"
            await asyncio.to_thread(set_history_cloud, project, allow_cloud)
            return "已允许本工作区原文使用所配置的云向量服务。" if allow_cloud else "本工作区原文云向量已关闭。"
        case ["rebuild"]:
            return await rebuild_history_vectors(project)
        case _:
            return _USAGE
