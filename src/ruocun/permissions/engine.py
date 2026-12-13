"""结合权限规则、操作风险和当前模式决定允许、拒绝或询问。

明确的拒绝优先。Bash 异步入口可借助语法树逐项匹配，单个工具的附加权限由审批层核对。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import TypedDict

from ..tools.types import allowedInPlan
from .bash.types import BashParser
from .bash_safety import isDangerousCommand, shellSafetyDecision
from .dangerous_patterns import isDangerousBashPermission
from .identity import toCcIdentity
from .rules import Decision, evaluate, evaluateWithAst, parseRule, ruleMatches
from .settings import PermissionMode, PermissionsConfig


class DecideParams(TypedDict):
    toolName: str
    argsJson: str
    capability: str
    mode: PermissionMode
    rules: PermissionsConfig


_SECRET = re.compile(r"\.ssh/|id_rsa|id_ed25519|id_ecdsa|authorized_keys|\.aws/|\.npmrc|\.netrc|credentials|\.(?:dao|ruocun)/config\.json|/etc/(shadow|gshadow|ssl/private|ssh/ssh_host_\w+_key)\b", re.ASCII)
_WRITE_SENSITIVE = re.compile(r"\.gitconfig|\.git/|\.bashrc|\.zshrc|\.bash_profile|\.zprofile|/etc/")
_AUTO_ALLOWLIST = set("Read Grep Glob ListDir TodoWrite AskUserQuestion MemoryRead Skill echo FetchLockedWheels LSP TaskCreate TaskList TaskGet TaskUpdate TaskOutput TaskStop TaskWait CronList".split())


def directlyRequestedSearch(original: str, argsJson: str) -> bool:
    query = toCcIdentity("WebSearch", argsJson)
    if query is None or re.fullmatch(r"[\w .+#-]{1,120}", query["value"]) is None:
        return False
    words = re.escape(query["value"].strip())
    return bool(words and re.fullmatch(
        rf"(?:请(?:帮我)?\s*|please\s+)?(?:搜索|检索|查找|search(?: for)?|look up)\s*{words}(?:\s*(?:的?官方文档|文档|documentation|docs))?[。.！!]?",
        original.strip(), re.I,
    ))


def credentialFile(path: str | Path) -> bool:
    """受控客户端可以使用登录信息；把这些文件内容交给模型需要独立授权。"""
    name = Path(path).name.casefold()
    normalized = str(path).replace("\\", "/").casefold()
    return (name in {".env", ".git-credentials", ".pypirc", ".npmrc", ".netrc", "_netrc"}
            or name.startswith(".env.") and name not in {".env.example", ".env.sample", ".env.template"}
            or bool(_SECRET.search(normalized)))


def requiresCredentialApproval(toolName: str, raw: str, cwd: Path) -> bool:
    if toolName not in {"Read", "Grep", "Edit", "Write", "NotebookEdit"}:
        return False
    try:
        value = json.loads(raw).get("path")
    except (ValueError, AttributeError):
        return False
    return isinstance(value, str) and credentialFile(os.path.realpath(cwd / value))


def isSensitiveCall(toolName: str, argsJson: str) -> bool:
    identity = toCcIdentity(toolName, argsJson)
    return bool(identity and identity["value"] and (_SECRET.search(identity["value"]) or _WRITE_SENSITIVE.search(identity["value"])))


def isDangerousCall(toolName: str, argsJson: str) -> bool:
    identity = toCcIdentity(toolName, argsJson) if toolName == "Bash" else None
    return identity is not None and isDangerousCommand(identity["value"]) is not None


def _targetDecision(p: DecideParams, rule: Decision | None = None) -> Decision | None:
    # AST 解析可能跨越等待。先重新读取目标，保留原有 JSON 深度限制。
    identity = toCcIdentity(p["toolName"], p["argsJson"])
    if rule == "ask" or not identity:
        return rule
    value = identity["value"]
    if _SECRET.search(value):
        return "ask"
    if identity["ccTool"] == "Bash":
        decision = shellSafetyDecision(value)
        if decision is not None:
            return decision
    if p["capability"] in ("write", "exec") and _WRITE_SENSITIVE.search(value):
        return "ask"
    if p["mode"] == "auto" and identity["ccTool"] in ("Edit", "Write"):
        if p["capability"] in ("write", "exec", "network") and _autoEditAllow(p):
            return "allow"
    return None


def _autoEditAllow(p: DecideParams) -> bool:
    identity = toCcIdentity(p["toolName"], p["argsJson"])
    return bool(identity and evaluate(p["rules"], identity) != "ask")


def _base(p: DecideParams, ruleDec: Decision | None, *, ast: bool = False) -> Decision:
    name, mode, capability = p["toolName"], p["mode"], p["capability"]
    if ruleDec == "deny" or mode == "plan" and not allowedInPlan(name, capability):
        return "deny"
    if mode == "bypassPermissions":
        return "allow"
    if ruleDec == "allow":
        # 自动模式下，同步 Bash 路径会把过宽的允许规则降为人工确认。
        # 异步语法树路径使用解析后的规则结果，此处分支直接返回允许。
        identity = toCcIdentity(p["toolName"], p["argsJson"])
        if not ast and mode == "auto" and identity and identity["ccTool"] == "Bash":
            for rule in map(parseRule, p["rules"]["allow"]):
                if ruleMatches(rule, identity):
                    return "ask" if isDangerousBashPermission(rule.get("specifier")) else "allow"
        return "allow"
    target = ruleDec if mode == "plan" else _targetDecision(p, ruleDec)
    if target:
        return target
    if capability not in ("write", "exec", "network"):
        return "allow"
    if mode == "plan":
        return "deny"
    if mode == "auto" and name in _AUTO_ALLOWLIST:
        return "allow"
    return "ask"


def decide(p: DecideParams) -> Decision:
    identity = toCcIdentity(p["toolName"], p["argsJson"])
    rule = evaluate(p["rules"], identity or {"ccTool": p["toolName"], "value": ""})
    if p["mode"] == "plan" and p["toolName"] in {"FetchLockedWheels", "PushBranch"}:
        return "deny"
    return _base(p, rule)


async def decideAsync(p: DecideParams, *, parseBash: BashParser | None = None) -> Decision:
    if p["toolName"] != "Bash":
        return decide(p)
    identity = toCcIdentity(p["toolName"], p["argsJson"])
    if not identity:
        return decide(p)
    return _base(p, await evaluateWithAst(p["rules"], identity, parseBash=parseBash), ast=True)


def matchesIfClause(ifPattern: str, toolName: str, argsJson: str) -> bool:
    identity = toCcIdentity(toolName, argsJson)
    return bool(identity and ruleMatches(parseRule(ifPattern), identity))
