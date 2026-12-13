"""Rank historical tool receipts by the paths and code symbols the current task mentions."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from .project_clues import command_parts
from .project_store import ProjectRecord
from .project_test_invocation import PIPE_ATTEMPT, PIPE_FAILURE, pytest_launcher
from .retrieval import _terms

# Common scaffolding and tool names say little about which file or test to open.
_SCAFFOLDING = frozenset("""
    __init__ __call__ __repr__ __str__ init self cls py js ts src lib tests test testing spec specs module modules
    core main index file files package python python3 pytest unittest npm cargo go java
    node run cwd argv true false none return get set add new use using value function class
""".split())
_CHECK_REQUEST = re.compile(
    r"\b(?:how (?:do (?:i|we)|to)|which command (?:will|can)|command to)\s+(?:re)?run\s+(?:the\s+)?tests?\b"
    r"|(?:如何|怎样|怎么)(?:运行|执行|启动)(?:项目)?测试|(?:运行|执行)测试的命令", re.I)
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
_SYMBOL = re.compile(r"[A-Za-z_]\w{1,79}")
_REPOSITORY = re.compile(r"(?im)^\s*repository:\s*(?:[\w.-]+/)?([\w.-]+)\s*$")
_CODE_TASK = re.compile(
    r"\b(?:debug|fix|repair|implement|refactor|modify|support|raises?|fails?)\b"
    r"|\b(?:locate|find|search|investigate|improve|change|update|add|allow|enable|ensure|needs? to|should|must)\b.{0,100}"
    r"\b(?:source|code|package|module|method|function|class|tests?|errors?|calls?|returns?|handle|accept|retain|"
    r"read|write|yield|raise|behaviou?r)\b"
    r"|定位|查找|排查|调试|修复|修改|调整|实现|重构|新增|支持|报错", re.I)
_NON_CODE_TASK = re.compile(r"\b(?:readme|changelog|licen[cs]e|pricing|logo|spelling|grammar)\b"
                            r"|许可证|宣传|拼写|语法润色|价格", re.I)
_REPAIR = re.compile(r"\b(?:fix|repair|implement|refactor)\b|"
                     r"\b(?:must|should|needs? to)\s+(?:not\s+)?(?:accept|allow|avoid|be|correctly|handle|"
                     r"honou?r|preserve|raise|reject|return|support|work|yield)\b|修复|修正|实现|重构|纠正", re.I)
_DISCUSSES_REPAIR = re.compile(r"\b(?:describe|explain|discuss|summari[sz]e|how (?:would|could)|do not fix)\b"
                               r"|(?:讲解|说明|讨论|不要修改|不要修复|如何修复)", re.I)
_PACKAGE_NAME = r'[`"\']?([a-z][a-z0-9_-]*)[`"\']?'
_PACKAGE_LABEL = r"(?:package|project|repository|repo|包|项目)"
_NON_SOURCE = {"test", "tests", "spec", "docs", "examples", "fixtures", "build", "dist", "vendor", "third_party",
               "node_modules", "__pycache__"}
_COMMON_METHODS = {"add", "create", "delete", "display", "export", "get", "import", "load", "open", "read",
                   "remove", "run", "save", "set", "update", "write"}
_SOURCE_EXTENSIONS = frozenset(".py .pyi .js .mjs .cjs .jsx .ts .tsx .go .rs .java .kt .cs .c .h .cc .cpp "
                               ".hpp .swift .rb .php .scala .clj .ex .exs .dart .lua .hs .zig".split())


def _words(value: str) -> frozenset[str]:
    return frozenset(word for word in _terms(value) - _SCAFFOLDING if not word.isdecimal())


def matches_repository(query: str, workspace: Path) -> bool:
    """A canonical repository in a request must agree with the bound workspace."""
    bindings = re.findall(r"(?im)^[ \t]*repository:[ \t]*([^\r\n]*)$", query)
    bindings.extend(re.findall(r"\b(?:repo(?:sitory)?|project)\s+[`'\"]?([\w.-]+/[\w.-]+)", query, re.I))
    for binding in bindings:
        parts = binding.strip().rstrip(".").casefold().split("/")
        if (len(parts) not in (1, 2) or not all(re.fullmatch(r"[\w.-]+", s) for s in parts)
                or parts != [p.casefold() for p in workspace.parts[-len(parts):]]):
            return False
    return True


def test_entry_request(query: str) -> tuple[bool, bool]:
    task = _REPOSITORY.sub("", query)
    check = bool(_CHECK_REQUEST.search(task))
    repair = bool(_REPAIR.search(task) and not _NON_CODE_TASK.search(task) and not _DISCUSSES_REPAIR.search(task))
    return check or repair, check


def test_entry(row: ProjectRecord) -> tuple[str, ...]:
    parts = command_parts(row.text) if row.kind == "command_clue" else None
    return pytest_launcher(parts[1]) if parts else ()


def root_test_entry(row: ProjectRecord) -> bool:
    parts = command_parts(row.text)
    exit_code = re.fullmatch(r"\[exit (\d{1,3})\]", row.condition)
    observed = row.condition in {PIPE_ATTEMPT, PIPE_FAILURE} or (
        exit_code is not None and int(exit_code[1]) < 256 and int(exit_code[1]) not in (125, 126, 127))
    return bool(parts and parts[0] == "." and observed)


def _command_terms(row: ProjectRecord) -> frozenset[str]:
    command = command_parts(row.text)
    if not command:
        return frozenset()
    cwd, argv = command
    return _words(" ".join([cwd, *(arg for arg in argv[1:] if not arg.startswith("-"))]))


def _symbols(row: ProjectRecord) -> list[str]:
    return [name for name in row.condition.split() if _SYMBOL.fullmatch(name)]


def matching_symbols(row: ProjectRecord, query: str) -> list[str]:
    terms = _words(query)
    names = _symbols(row)
    exact = [name for name in names if name.casefold() in terms]
    if exact:
        return exact[:4]
    hits = [(len(_terms(name) & terms), name) for name in names]
    best = max((size for size, _ in hits), default=0)
    return [name for size, name in hits if best and size == best][:3]


def _source_directory(row: ProjectRecord, named: set[str], project_names: set[str]) -> str:
    path = PurePosixPath(row.source)
    if row.kind != "path_clue" or not row.source_hash or path.suffix.lower() not in _SOURCE_EXTENSIONS:
        return ""
    parents = path.parts[:-1]
    if not parents or path.is_absolute() or any(p.startswith(".") or p.casefold() in _NON_SOURCE for p in parents):
        return ""
    for index, part in enumerate(parents):
        package = part.casefold().replace("-", "_")
        if package in named and package in project_names and _words(package):
            return "/".join(parents[:index + 1])
    return ""


def rank_navigation(rows: list[ProjectRecord], query: str, workspace: str) -> list[tuple[ProjectRecord, str]]:
    """Give repeated reads of one file a single vote for document frequency.

    A bare interpreter name or JSON key cannot use up the only opening slot.
    Equally relevant receipts retain the input order (most recent first).
    """
    repo_names = {name.casefold().replace("-", "_") for name in _REPOSITORY.findall(query)}
    query = _REPOSITORY.sub("", query).strip()
    named_packages = repo_names | {name.replace("-", "_") for name in re.findall(r"[a-z][a-z0-9_-]*", query.casefold())}
    labeled = re.findall(_PACKAGE_LABEL + r"\s+" + _PACKAGE_NAME, query, re.I)
    labeled += re.findall(_PACKAGE_NAME + r"\s*" + _PACKAGE_LABEL + r"(?![a-z])", query, re.I)
    project_names = repo_names or {workspace.casefold().replace("-", "_")}
    project_names = project_names | {w.casefold().replace("-", "_") for w in labeled}
    layouts = [(row, scope) for row in rows if (scope := _source_directory(row, named_packages, project_names))]
    use_layout = bool(layouts and _CODE_TASK.search(query) and not _NON_CODE_TASK.search(query))
    # A package name alone identifies a directory, not a particular file inside it.
    package_terms = {word for _, directory in layouts for word in _words(PurePosixPath(directory).name)}
    terms = _words(query) - package_terms
    path_terms = terms - _terms(workspace)
    features = []
    by_target: dict[str, set[str]] = defaultdict(set)
    normalized = query.replace("\\", "/").casefold()
    for row in rows:
        if row.kind == "command_clue":
            focus = path_terms & _command_terms(row)
            symbols = []
            directory: frozenset[str] = frozenset()
            exact = bool(_CHECK_REQUEST.search(query))
        else:
            path = PurePosixPath(row.source)
            # terms 已排除通用词和数字，候选只需取交集。空交集不影响符号最高分。
            focus = path_terms & _terms(path.stem)
            symbols = [(name.casefold() in terms, shared) for name in _symbols(row) if (shared := terms & _terms(name))]
            directory = path_terms & _terms(str(path.parent))
            exact = bool(re.search(r"(?<![\w./-])" + re.escape(row.source.casefold()) + r"(?![\w/-])", normalized))
        target = by_target[row.navigation_key()]
        if not (focus or symbols or directory or exact):
            continue  # 未命中的目标也计入文档总数。
        features.append((row, focus, symbols, directory, exact))
        target.update(focus, directory)
        for _, words in symbols:
            target.update(words)

    counts = Counter(word for words in by_target.values() for word in words)
    named = {name.casefold() for name in _IDENTIFIER.findall(query)
             if "_" in name or name.isupper() or re.search(r"[a-z][A-Z]", name)}
    weights = {word: math.log1p(len(by_target) / count) * (2 if word in named else 1)
               for word, count in counts.items()}
    scored = []
    for row, focus, symbols, directory, exact in features:
        # Many unrelated methods in a large file should not outrank one precise symbol.
        symbol_score = max(((3 if full_name else 1) * math.fsum(weights[t] for t in words)
                            for full_name, words in symbols), default=0.0)
        score = 3 * math.fsum(weights[t] for t in focus) + symbol_score + math.fsum(weights[t] for t in directory)
        succeeded = row.kind == "command_clue" and row.condition == "[exit 0]"
        # A phrase such as "export a result" alone is weak evidence that the user
        # means a particular historic method named export. Explicit syntax resolves it.
        specific = exact or bool(focus) or use_layout and any(
            name.casefold() in terms and (name.casefold() not in _COMMON_METHODS
            or re.search(r"`" + re.escape(name) + r"`|\b" + re.escape(name) + r"\s*\(", query))
            for name in _symbols(row))
        scored.append((exact, score, succeeded, row, specific))
    scored.sort(key=lambda item: item[:3], reverse=True)
    if not use_layout:
        return [(row, "") for _, _, _, row, _ in scored]
    return ([(row, "") for _, _, _, row, specific in scored if specific]
            + sorted(layouts, key=lambda item: len(PurePosixPath(item[1]).parts))
            + [(row, "") for _, _, _, row, specific in scored if not specific])
