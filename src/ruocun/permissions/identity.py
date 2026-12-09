"""把工具及其参数转换为权限规则使用的身份，供规则比较和记住批准时复用。"""

import hashlib
import json
from collections.abc import Iterable

from .rules import CallIdentity, parseRule

_MAP = {"Bash": ("Bash", "command"), "Read": ("Read", "path"), "Edit": ("Edit", "path"),
        "NotebookEdit": ("Edit", "path"), "Write": ("Write", "path"), "ListDir": ("LS", "path"),
        "Grep": ("Grep", "path"), "Glob": ("Glob", "glob"), "WebFetch": ("WebFetch", "url"),
        "WebSearch": ("WebSearch", "query"), "FetchLockedWheels": ("FetchLockedWheels", "lock"),
        "PushBranch": ("PushBranch", "branch"), "ArchiveRead": ("ArchiveRead", "id")}


def deniedToolNames(deny: Iterable[str]) -> set[str]:
    """Translate only whole-tool denies through the same identities used at dispatch."""
    denied = {rule["tool"] for rule in map(parseRule, deny) if "specifier" not in rule}
    return (denied - _MAP.keys()) | {name for name, (tool, _) in _MAP.items() if tool in denied}


def _rejectConstant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def toCcIdentity(toolName: str, argsJson: str) -> CallIdentity | None:
    if toolName.startswith("mcp__"):
        return {"ccTool": toolName, "value": ""}
    if toolName not in _MAP:
        return None
    tool, argument = _MAP[toolName]
    try:
        args = json.loads(argsJson, parse_constant=_rejectConstant)
    except ValueError:
        args = {}
    value = args.get(argument) if isinstance(args, dict) else None
    return {"ccTool": tool, "value": value if isinstance(value, str) else ""}


def rememberRule(toolName: str, argsJson: str, scope: str | None = None) -> str | None:
    if toolName.startswith("mcp__"):
        if scope is None:
            return None
        try:
            arguments = json.loads(argsJson, parse_constant=_rejectConstant)
        except ValueError:
            return None
        bound = json.dumps([scope, arguments], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        return f"{toolName}(sha256:{hashlib.sha256(bound.encode()).hexdigest()})"
    identity = toCcIdentity(toolName, argsJson)
    if identity is None:
        return None
    tool, value = identity["ccTool"], identity["value"]
    if not value or tool in {"WebSearch", "WebFetch", "PushBranch"}:
        return None
    if tool == "Bash":
        if scope is None:
            return None
        command = json.dumps([scope, value], ensure_ascii=True, separators=(",", ":"))
        return f"Bash(sha256:{hashlib.sha256(command.encode()).hexdigest()})"
    return f"{tool}({value})"
