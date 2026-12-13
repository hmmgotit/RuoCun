"""组装本次会话可见的内置、用户级和项目级技能。

启动时先筛掉停用项和不应立即显示的技能，其余路径条件交由会话内发现器处理。
"""

from __future__ import annotations

import asyncio
from collections.abc import Set as AbstractSet
from pathlib import Path

from ..config.compat import Compatibility, CompatibilitySource
from .bundled import BUNDLED_SKILLS
from .control import SkillControls, readDisabledNames
from .discover import SkillDiscovery, startupSkills
from .skills import loadSkills
from .types import Skill

SKILLS_HEADER = (
    "\n\n# 按任务加载 Skill\n"
    "收到任务先看下面的触发条件。某项有可能适用，就先用 Skill 读出它的完整流程，"
    "再提问、答复或调用其它工具。已加载的流程适用到当前任务，包括其中的用户选择、确认和各阶段要求。"
    "遇到冲突时，以安全约束、当前用户指令和实际证据为准。\n"
)


async def loadRuntimeSkills(
    cwd: Path, userRoot: Path, compatibility: Compatibility, *, disabled: bool = False,
    sourceStates: dict[str, str] | None = None,
    controls: SkillControls | None = None,
    discovery: SkillDiscovery | None = None,
) -> list[Skill]:
    """加载启动时可见的技能，并装配会话内的路径发现器。"""
    sources = [source for source in compatibility.sources if source.resource == "skills"]
    disk_enabled = not disabled and (discovery is None or discovery.disk_enabled)
    if not disk_enabled and sourceStates is not None:
        reason = "--no-skills" if disabled else "磁盘技能通道"
        sourceStates.update((s.id, f"已禁用（{reason}，未加载）") for s in sources)
    if disabled:
        if discovery is not None:
            discovery.disable_disk()
        return []

    # 顺序决定同名覆盖，来源、目录和显示名始终成组传递。
    roots: list[tuple[Path, CompatibilitySource | None, str]] = []
    loaded: list[list[Skill]] = []
    disk: list[Skill] = []
    if disk_enabled:
        for scope, native, label in (("user", userRoot / "skills", "用户"), ("project", cwd / ".ruocun" / "skills", "项目")):
            for source in sources:
                if source.scope != scope:
                    continue
                if scope == "project" and (source.workspace is None or Path(source.workspace).resolve() != cwd.resolve()):
                    continue
                roots.append((Path(source.path), source, "兼容·" + label))
            roots.append((native, None, label))
        disk = await loadSkills(*(path for path, _, _ in roots), loaded_by_directory=loaded
                                if sourceStates is not None or controls is not None else None)
    diskNames = {skill["name"] for skill in disk}
    disabledNames = readDisabledNames(userRoot)
    if controls is not None:
        controls.set_catalog(disk, {id(skill): label for (_, _, label), items in zip(roots, loaded, strict=True)
                                   for skill in items})
        controls.disabled = disabledNames.copy()
    core: list[Skill] = []
    for bundled in BUNDLED_SKILLS:
        if (not bundled.get("core") or bundled["name"] in diskNames
                or bundled["name"] in disabledNames):
            continue
        skill: Skill = {"name": bundled["name"], "description": bundled["description"],
                        "body": bundled["body"], "dir": "", "slug": bundled["name"]}
        if bundled.get("modelInvokable") is False:
            skill["modelInvokable"] = False
        if bundled.get("userInvocable") is False:
            skill["userInvocable"] = False
        core.append(skill)
    visible = [*core, *(skill for skill in disk if skill["name"] not in disabledNames)]
    result = await startupSkills(visible, cwd, discovery)
    if sourceStates is not None and disk_enabled:
        winners = {id(skill) for skill in disk}
        visibleNames = {skill["name"] for skill in result}
        for (_, owner, _), items in zip(roots, loaded, strict=True):
            if owner is None:
                continue
            effective = overwritten = disabledCount = unmatched = 0
            for skill in items:
                if id(skill) not in winners:
                    overwritten += 1
                elif skill["name"] in disabledNames:
                    disabledCount += 1
                elif skill["name"] in visibleNames:
                    effective += 1
                else:
                    unmatched += 1
            sourceStates[owner.id] = (f"生效{effective}项；被覆盖{overwritten}项；"
                                      f"禁用{disabledCount}项；paths未匹配{unmatched}项")
    return result


async def loadInstalledSkills(directory: Path, active: list[Skill], disabled: AbstractSet[str]) -> list[Skill]:
    """重新读取技能目录，供安装后的会话确认本次新增内容。"""
    try:
        physical = await asyncio.to_thread(directory.resolve, strict=True)
        if physical != directory.absolute():
            return []
        installed = await loadSkills(directory, allowed_roots=(physical,))
    except (OSError, RuntimeError):
        return []
    known = {skill["name"].lower() for skill in active}
    return [skill for skill in installed if skill["name"].lower() not in known
            and skill["name"] not in disabled and not skill.get("paths")]
