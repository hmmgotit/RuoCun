"""实现前台 /memory 的审计和管理命令。"""

import asyncio
import re
import shlex
from pathlib import Path

from ..tools.types import ToolRejected
from .audit import formatAudit, gatherAudit
from .project_store import ProjectMemory
from .store import MemoryStore, isMemoryName

_DELETE = {"delete", "rm", "forget"}
_USAGE = "用法:/memory delete <名> [名…](名见 /memory 审核报告)"
_HISTORY_MUTATIONS = {"enable", "backfill", "grant", "revoke", "forget", "cloud", "rebuild"}


def _targets(parts: list[str]) -> list[str] | None:
    if len(parts) < 2 or parts[0] != "/memory" or parts[1] not in _DELETE:
        return None
    names = parts[2:]
    return names if all(isMemoryName(name) for name in names) else []


def isMutatingMemoryCommand(text: str) -> bool:
    parts = text.split()
    if parts[:2] == ["/memory", "project"] and len(parts) >= 3:
        if parts[2] == "history":
            return len(parts) >= 4 and parts[3].strip("\"'") in _HISTORY_MUTATIONS
        return parts[2] not in {"status", "list", "show"}
    return bool(_targets(parts))


def projectArgs(text: str) -> list[str]:
    # 与 shlex 的四种空白保持一致，包含引号或其它空白时走完整解析。
    if not re.search(r"""['"]|[^\S \t\r\n]""", text):
        return text.split()[2:]
    return [w[1:-1] if w[:1] in {'"', "'"} and w[-1:] == w[:1] else w
            for w in shlex.split(text, posix=False)[2:]]


def _project_command(raw: str | list[str], project: ProjectMemory) -> str:
    from .project_search import formatProjectRecord

    try:
        args = projectArgs(raw) if isinstance(raw, str) else raw
        if args == ["enable"]:
            project.enable()
            return "已开启当前工作区的工程记忆。"
        if not project.enabled:
            return "当前工作区尚未开启工程记忆。"
        match args:
            case ["list"]:
                return "\n".join(formatProjectRecord(project, item, view="list") for item in project.visible()) or "暂无工程记忆。"
            case [] | ["status"]:
                return project.status()
            case ["quota", quantity]:
                project.set_quota(int(quantity))
                return "已设置项目工程记忆内容配额。\n" + project.status()
            case ["link", path]:
                project.link(Path(path))
                return f"已关联：{project.cwd} 读取 {path}。"
            case ["unlink", path]:
                return "已解除关联。" if project.unlink(Path(path)) else "未找到关联。"
            case ["publish", identity, path]:
                return (f"已发布 {identity}：{project.cwd} → {path}。" if project.publish(identity, Path(path))
                        else "未发布：仅能发布本项目经核实且来源有效的结论或规则。")
            case ["show" | "forget", identity] | ["correct", identity, _, *_]:
                entry = project.get(identity) if args[0] == "show" else project.get(identity, for_management=True)
                if entry is None:
                    return "未找到有效工程记忆。"
                if args[0] == "show":
                    project.touch(entry.id, entry.version)
                    return formatProjectRecord(project, entry, view="show")
                if args[0] == "forget":
                    if project.forget(identity, expected_version=entry.version):
                        return f"已撤回 {identity} v{entry.version}，本项目和引用方的新检索均失效。"
                    return "受保护或版本已变。"
                if project.correct(identity, " ".join(args[2:]), expected_version=entry.version):
                    return "已更正工程记忆。"
                return "未更正：条目受保护、版本已变、内容或配额不符合要求。"
        return ("用法：/memory project enable|status|list|quota <字节>|link <目录>|unlink <目录>|"
                "publish <ID> <目录>|correct <ID> <新正文>|forget <ID>|history help")
    except ValueError as error:
        return f"工程记忆操作未完成：{error}"
    except OSError:
        return "工程记忆操作结果未确认，请按条目身份检查当前状态。"


async def memoryCommand(text: str, store: MemoryStore, project: ProjectMemory | None = None) -> str | None:
    parts = text.split()
    if not parts or parts[0] != "/memory":
        return None
    if len(parts) >= 2 and parts[1] == "project" and project is not None:
        return await asyncio.to_thread(_project_command, text, project)
    targets = _targets(parts)
    if targets is None:
        today = store.today()
        report = formatAudit(await gatherAudit(store, today), today)
        if parts == ["/memory"] and project is not None and project.enabled:
            return report + "\n" + await asyncio.to_thread(project.status) + "\n/memory project status 查看索引状态。"
        return report
    if not targets:
        return _USAGE
    done, missing, readonly, locked = [], [], [], []
    refusals = []
    for target in targets:
        try:
            result = await store.delete(target, exactName=True)
        except ToolRejected as exc:
            refusals.append(f"未删除:{target}。{exc}")
            continue
        if result.removed:
            done.append(target)
        elif result.readOnly:
            readonly.append(target)
        elif result.locked:
            locked.append(target)
        else:
            missing.append(target)
    groups = (("已删除", done), ("未找到", missing), ("只读兼容来源已保留", readonly), ("锁定记忆已保留", locked))
    lines = [f"{label}:{', '.join(names)}" for label, names in groups if names]
    return "\n".join(lines + refusals) or "无操作"
