"""A small index of locations actually seen during one external execution task."""
from __future__ import annotations

import re

_PATH = r"(?:(?:[A-Za-z0-9_][\w.-]*)/){0,8}[A-Za-z0-9_][\w.-]*\.(?:pyi?|[cm]?[jt]sx?|java|go|rs|cs|kt|rb|c|cpp|h)"
_LOCATION = re.compile(
    rf"(?m)^(?P<path>{_PATH}):(?P<line>[1-9]\d{{0,6}})[:-]"
    r"[ \t]*(?:(?:async|export|public|private|static)[ \t]+)*"
    r"(?:class|def|func|function|interface|struct|enum|fn)[ \t]+(?P<name>[A-Za-z_]\w{1,72})\b"
)
_CHANGE = re.compile(rf"^(?:diff --git a/{_PATH} b/|[ M]M |A[ M] |\?\? )(?P<path>{_PATH})$", re.M)
_TEST_NAME = re.compile(r"(^|/)(?:tests?/|test_)|(?:_test\.[^.]+|\.spec\.[^.]+)$", re.I)
_DIFF = re.compile(rf"^diff --git a/{_PATH} b/(?P<path>{_PATH})$", re.M)
_TERMS = re.compile(r"[A-Za-z][a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z][a-z]+", re.ASCII)


def observed_locations(observations: list[str], query: str, *, opening: bool) -> str:
    """Summarize exact locations and changes without borrowing source or old test status."""
    if not observations:
        return ""
    query_lower = query.casefold()
    terms = {part.casefold() for part in _TERMS.findall(query) if len(part) >= 4}
    candidates: dict[tuple[str, str], tuple[int, int, str]] = {}
    for index, text in enumerate(observations):
        for match in _LOCATION.finditer(text):
            path, line, symbol = match["path"], match["line"], match["name"]
            words = {part.casefold() for part in _TERMS.findall(symbol + " " + path) if len(part) >= 4}
            score = int(symbol.casefold() in query_lower) * 4 + len(words & terms)
            if score:
                candidates.setdefault((path, symbol), (score, -index, line))
    locate = [f"`{path}:{line}`（{symbol}）" for (path, symbol), (_, _, line)
              in sorted(candidates.items(), key=lambda item: item[1][:2], reverse=True)[:4]]
    changed_tests = {}
    if opening:
        recent_diff = {match["path"] for item in observations for match in _DIFF.finditer(item)}
        changed_tests = dict.fromkeys(match["path"] for item in observations[-2:] for match in _CHANGE.finditer(item)
                                     if _TEST_NAME.search(match["path"]) and match["path"] not in recent_diff)
    if changed_tests:
        paths = "、".join(f"`{path}`" for path in list(changed_tests)[:3])
        return f" 当前工作树回执列出测试文件 {paths}。下一次读取这些测试的相关差异或断言，同时定位对应实现。"
    if locate:
        return " 当前任务已见的相关声明：" + "、".join(locate) + "。上述位置来自前面的输出，若文件此后有更改需要确认行号。"
    return ""
