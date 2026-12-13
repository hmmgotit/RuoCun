"""读取随若存发布的内置技能目录和对应正文。"""

from __future__ import annotations

import json
from importlib.resources import files
from typing import TypedDict


class BundledSkill(TypedDict, total=False):
    name: str
    description: str
    body: str
    core: bool
    modelInvokable: bool
    userInvocable: bool


_RESOURCES = files("ruocun.skills").joinpath("resources")

BUNDLED_SKILLS: list[BundledSkill] = [
    {"name": item["name"], "description": item["description"],
     "body": _RESOURCES.joinpath(f"{item['name']}.md").read_bytes().decode("utf-8"), "core": item["core"]}
    for item in json.loads(_RESOURCES.joinpath("catalog.json").read_text(encoding="utf-8"))
]
_BODIES = {skill["name"]: skill["body"] for skill in BUNDLED_SKILLS}
SIMPLIFY_BODY = _BODIES["simplify"]
DEBUGGING_BODY = _BODIES["debug"]
FEWER_PERMS_BODY = _BODIES["fewer-permission-prompts"]
PLANNING_BODY = _BODIES["make-plan"]
CODE_REVIEW_BODY = _BODIES["code-review"]
DEEP_RESEARCH_BODY = _BODIES["deep-research"]
VERIFY_BODY = _BODIES["verify"]
RUN_SKILL_GEN_BODY = _BODIES["run-skill-generator"]
