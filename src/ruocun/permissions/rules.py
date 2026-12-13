"""解析权限规则写法，并依次匹配拒绝、询问和允许规则。

对 Bash 逐个检查子命令，任何一项命中拒绝都能拦住整条调用。已知语法过于复杂时交给人工审批。
"""

from __future__ import annotations

import re
import shlex
from typing import Literal, TypedDict
from urllib.parse import urlsplit

from .bash.types import BashParser
from .bash_preprocess import (
    extractOutputRedirections,
    isCompoundCommand,
    stripAllLeadingEnvVars,
    stripSafeWrappers,
)

Decision = Literal["allow", "ask", "deny"]


class ParsedRule(TypedDict, total=False):
    tool: str
    specifier: str


class CallIdentity(TypedDict):
    ccTool: str
    value: str


class RuleSets(TypedDict):
    allow: list[str]
    ask: list[str]
    deny: list[str]


def parseRule(value: str) -> ParsedRule:
    value = value.strip()
    opening = value.find("(")
    if opening == -1 or not value.endswith(")"):
        return {"tool": value}
    return {"tool": value[:opening], "specifier": value[opening + 1:-1]}


def _utf16Units(value: str) -> str:
    if value.isascii():
        return value
    encoded = value.encode("utf-16-le", errors="surrogatepass")
    if len(encoded) == 2 * len(value):
        return value
    return "".join(chr(encoded[index] | encoded[index + 1] << 8) for index in range(0, len(encoded), 2))


def _glob(pattern: str) -> re.Pattern[str]:
    # 先转义所有正则元字符，再按最长优先展开 glob 的三个运算符。
    escaped = re.escape(_utf16Units(pattern))
    body = escaped.replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    return re.compile("^" + body + "$")


def _matchBash(specifier: str, command: str) -> bool:
    command = command.strip()
    if specifier == "*":
        return True
    if specifier.endswith(":*"):
        prefix = specifier[:-2]
        return (command == prefix or command.startswith(prefix + " ")
                or command == "xargs " + prefix or command.startswith("xargs " + prefix + " "))
    if "*" in specifier:
        return _glob(specifier).search(_utf16Units(command)) is not None
    return command == specifier.strip()


def matchesBashCommands(rules: list[str], commands: tuple[str, ...], *, fold: bool = False) -> bool:
    if not rules or not commands:
        return False
    if fold:
        commands = tuple(command.casefold() for command in commands)
    return _matchesBashRules(rules, commands, fold=fold)


def ruleMatches(rule: ParsedRule, identity: CallIdentity) -> bool:
    if rule["tool"] != identity["ccTool"]:
        return False
    if "specifier" not in rule:
        return True
    return matchesValue(rule["tool"], rule["specifier"], identity["value"])


def matchesValue(tool: str, specifier: str, value: str) -> bool:
    """调用身份已按工具分组时，直接核对该工具对应的参数。"""
    if tool == "Bash":
        return _matchBash(specifier, value)
    if tool == "WebFetch":
        wanted = specifier.removeprefix("domain:")
        try:
            parsed = urlsplit(value)
            host = parsed.hostname or ("" if parsed.scheme else value)
        except ValueError:
            host = value
        return host == wanted or host.endswith("." + wanted)
    if tool in {"Read", "Edit", "Write", "LS", "Glob", "Grep"}:
        pattern = specifier[1:] if specifier.startswith("//") else specifier
        regexp = _glob(pattern)
        return regexp.search(_utf16Units(value)) is not None or (
            "/" not in pattern and regexp.search(_utf16Units(value.rsplit("/", 1)[-1])) is not None
        )
    return _glob(specifier).search(_utf16Units(value)) is not None if "*" in specifier else value == specifier


def recognizesGitPush(command: str, *, windows: bool) -> bool:
    """识别静态 Git 子命令。参数中的 push 一词不代表动作。"""
    lexer = shlex.shlex(command, posix=not windows, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "" if windows else "#"
    try:
        words = list(lexer)
    except ValueError:
        return False
    segment: list[str] = []
    for token in [*words, ";"]:
        if not all(char in ";&|()\n" for char in token):
            segment.append(token.strip('"') if windows else token)
            continue
        index = 0
        while index < len(segment) and (segment[index] in {"command", "env", "&"}
                                         or re.match(r"^[a-zA-Z_][a-zA-Z_0-9]*=", segment[index])):
            index += 1
        if index < len(segment):
            program = segment[index].replace("\\", "/").rsplit("/", 1)[-1]
            if (program.casefold() if windows else program) in {"git", "git.exe"}:
                index += 1
                while index < len(segment) and segment[index].startswith("-"):
                    index += 2 if segment[index] in {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"} else 1
                if segment[index:index + 1] == ["push"]:
                    return True
        segment.clear()
    return False


def splitBashCommands(command: str) -> list[str]:
    return [part for part in map(str.strip, re.split(r"&&|[;\n|]", command)) if part]


def _bashCandidates(command: str, stripAllEnv: bool) -> list[str]:
    command = command.strip()
    result: list[str] = []
    plain = extractOutputRedirections(command)
    for value in (command,) if plain == command else (command, plain):
        result.extend((value, stripSafeWrappers(value)))
        if stripAllEnv:
            previous = ""
            while value != previous:
                previous = value
                value = stripSafeWrappers(stripAllLeadingEnvVars(value))
            result.append(value)
    return list(dict.fromkeys(filter(None, result)))


def bashRulesMatch(
    rules: list[str], command: str, *, stripAllEnv: bool = False, checkCompound: bool = True,
) -> bool:
    if not rules:
        return False
    compound = checkCompound and isCompoundCommand(command)
    return _matchesBashRules(rules, command, stripAllEnv=stripAllEnv, compound=compound)


def _matchesBashRules(
    rules: list[str], candidates: str | tuple[str, ...] | list[str], *,
    fold: bool = False, stripAllEnv: bool = False, compound: bool = False,
) -> bool:
    for raw in rules:
        rule = parseRule(raw)
        if rule["tool"] != "Bash":
            continue
        specifier = rule.get("specifier")
        if specifier is None:
            return True
        if isinstance(candidates, str):
            candidates = _bashCandidates(candidates, stripAllEnv)
        if compound:
            if "*" not in specifier and specifier.strip() in candidates:
                return True
            continue
        if fold:
            specifier = specifier.casefold()
        for command in candidates:
            if _matchBash(specifier, command):
                return True
    return False


def _evaluateBash(rules: RuleSets, command: str, parts: list[str]) -> Decision | None:
    for decision in ("deny", "ask"):
        if decision == "ask" and bashRulesMatch(rules[decision], command, stripAllEnv=True):
            return "ask"
        for part in parts:
            if bashRulesMatch(rules[decision], part, stripAllEnv=True, checkCompound=False):
                return decision
    if bashRulesMatch(rules["allow"], command):
        return "allow"
    for part in parts:
        if not bashRulesMatch(rules["allow"], part, checkCompound=False):
            return None
    return "allow"


def evaluate(rules: RuleSets, identity: CallIdentity) -> Decision | None:
    if identity["ccTool"] == "Bash":
        return _evaluateBash(rules, identity["value"], splitBashCommands(identity["value"]))
    for decision in ("deny", "ask", "allow"):
        if any(ruleMatches(parseRule(rule), identity) for rule in rules[decision]):
            return decision
    return None


async def evaluateWithAst(
    rules: RuleSets, identity: CallIdentity, *, parseBash: BashParser | None = None,
) -> Decision | None:
    if identity["ccTool"] != "Bash":
        return evaluate(rules, identity)
    if parseBash is None:
        from .bash.bash_ast import parseBashForSecurity
        parseBash = parseBashForSecurity
    command = identity["value"]
    result = await parseBash(command)
    if result["kind"] == "too-complex":
        if bashRulesMatch(rules["deny"], command, stripAllEnv=True, checkCompound=False):
            return "deny"
        return "ask"
    parts = result["subcommands"] if result["kind"] == "simple" else splitBashCommands(command)
    return _evaluateBash(rules, command, parts)
