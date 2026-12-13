"""遍历已批准访问的目录，用 Python 正则匹配文件内容，并按请求输出路径、匹配片段或计数。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..permissions.engine import credentialFile
from ..utf16 import utf16_length, utf16_slice, utf16_tail
from .glob import globToRegExp, walkFiles
from .paths import FileQuery, fileQuery, truncateLine
from .schema import parameter
from .types import ToolArgs, builtinTool

_TYPES = {
    "js": [".js", ".jsx", ".mjs", ".cjs"], "ts": [".ts", ".tsx", ".mts", ".cts"],
    "py": [".py", ".pyw"], "go": [".go"], "rust": [".rs"], "java": [".java"],
    "c": [".c", ".h"], "cpp": [".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"],
    "rb": [".rb"], "php": [".php"], "swift": [".swift"], "kt": [".kt", ".kts"],
    "scala": [".scala", ".sc"], "sh": [".sh", ".bash", ".zsh"], "sql": [".sql"],
    "html": [".html", ".htm"], "css": [".css", ".scss", ".sass", ".less"], "json": [".json"],
    "yaml": [".yaml", ".yml"], "xml": [".xml"], "md": [".md", ".markdown"],
}


def _snippet(source: str, start: int, length: int, context: int, lang: str = "zh") -> str:
    matched = source[start:start + length]
    match_length = utf16_length(matched)
    if match_length > 500:
        note = (f"(matched text is {match_length} chars, truncated)" if lang == "en" else
                f"(匹配文本共 {match_length} 字符,已截断)")
        return f"<<{utf16_slice(matched, 500)}…{note}>>"
    # 每个字符至少占一个 UTF-16 单元。多取一位判断是否省略，无需转码整份文件。
    left = source[max(0, start - context - 1):start]
    right = source[start + length:start + length + context + 1]
    prefix = "…" if utf16_length(left) > context else ""
    suffix = "…" if utf16_length(right) > context else ""
    before = utf16_tail(left, context) if context else ""
    after = utf16_slice(right, context)
    if (match_length + 2 * context > 500
            and utf16_length(before) + match_length + utf16_length(after) > 500):
        cap = max(0, (500 - match_length) // 2)
        note = "(context truncated)" if lang == "en" else "(上下文过长已截断)"
        return f"{prefix}{utf16_tail(before, cap)}<<{matched}>>{utf16_slice(after, cap)}…{note}"
    return f"{prefix}{before}<<{matched}>>{after}{suffix}"


def _clamp(text: str) -> str:
    length = utf16_length(text)
    if length <= 16000:
        return text
    return (utf16_slice(text, 9600) + f"\n…(已省略中间 {length - 16000} 字符,共 {length} 字符;"
            "如需完整内容请用更精确的命令/grep 缩小范围)…\n" + utf16_tail(text, 6400))


def _search(root: str, args: ToolArgs, query: FileQuery) -> str:
    capture_file = query.receipt_root is not None and not credentialFile(root)
    flags = re.IGNORECASE if args.get("ignore_case") else 0
    multiline = args.get("multiline")
    if multiline:
        flags |= re.DOTALL
    try:
        regex = re.compile(args["pattern"], flags)
    except re.error as exc:
        raise ValueError(f"无效正则:{exc}。纯Python首版使用Python标准正则,不支持的JS专属语法请改写。") from exc
    name_regex = globToRegExp(args["glob"]) if args.get("glob") else None
    extensions = tuple(_TYPES.get(args.get("type", "").lower(), ()))
    mode = args.get("mode", "content")
    maximum = args.get("head_limit", 200)
    skip = args.get("offset", 0)
    before = max(args.get("before", 0), args.get("context", 0))
    after = max(args.get("after", 0), args.get("context", 0))
    only = args.get("only_matching", False)
    match_context = args.get("match_context", 0)
    out: list[str] = []
    truncated = False
    total = 0
    file_text = None

    for scanned, (absolute, relative) in enumerate(walkFiles(root), 1):
        if query.signal.is_set():
            break
        if absolute != root and credentialFile(absolute):
            continue
        if scanned > 50000:
            truncated = True
            break
        if name_regex and not name_regex.search(relative.rsplit("/", 1)[-1]):
            continue
        if extensions and not relative.endswith(extensions):
            continue
        try:
            raw = Path(absolute).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        if "\0" in raw:
            continue
        if capture_file and absolute == root and mode == "content":
            file_text = raw
        lines = [] if multiline and (only or mode == "files") else raw.split("\n")

        def hits() -> Iterator[tuple[int, int, str, int, int]]:
            if not multiline and not (only and mode == "content"):
                for index, line in enumerate(lines):
                    if item := regex.search(line):
                        yield index, item.start(), line, item.start(), len(item[0])
                return
            for index, line in enumerate((raw,) if multiline else lines):
                # finditer 由左向右产生互不重叠的匹配。逐段更新行号及 UTF-16 列号。
                previous, column, emitted = 0, 0, -1
                for match in regex.finditer(line):
                    start = match.start()
                    if start == match.end():
                        continue
                    if multiline:
                        index += line.count("\n", previous, start)
                        previous = start
                        if emitted == index:
                            continue
                        emitted = index
                        column = utf16_length(line[line.rfind("\n", 0, start) + 1:start]) if only else 0
                    else:
                        column += utf16_length(line[previous:start])
                        previous = start
                    yield index, column, line, start, match.end() - start
        if mode == "files":
            if next(hits(), None) is not None:
                total += 1
                if total > skip:
                    out.append(relative)
        else:
            contextEnd = 0
            for index, column, source, start, length in hits():
                total += 1
                if total <= skip:
                    continue
                if only:
                    out.append(f"{relative}:{index + 1}:{column + 1}:{_snippet(source, start, length, match_context, query.lang)}")
                elif before or after:
                    first = max(0 if multiline else contextEnd, index - before)
                    contextEnd = min(len(lines), index + after + 1)
                    for number in range(first, contextEnd):
                        marker = ">" if number == index else "-"
                        out.append(f"{relative}:{number + 1}:{marker} {truncateLine(lines[number], query.lang, 300, '该行')}")
                else:
                    out.append(f"{relative}:{index + 1}:{truncateLine(lines[index], query.lang, 300, '该行')}")
                if len(out) >= maximum:
                    truncated = True
                    break
        if len(out) >= maximum:
            truncated = True
            break
    if not out:
        scope = f"在 {args.get('path', '工作区根')} 内搜 /{args['pattern']}/"
        if args.get("glob"):
            scope += f",glob {args['glob']}"
        if args.get("type"):
            scope += f",type {args['type']}"
        if skip:
            scope += f",跳过前 {skip} 条"
        return f"(无匹配:{scope}。若确信存在,放宽 path 或检查 pattern/glob/type)"
    result = "\n".join(out)
    if truncated:
        result += f"\n…(已截断,超过 {maximum} 条)"
    if skip:
        result += f"\n(跳过前 {skip} 条,共 {total} 条匹配)"
    result = _clamp(result)
    if file_text is not None:
        prefix = re.compile(r"^" + re.escape(Path(root).name) + r":(\d+):(?:[>\-] )?(.*)$")
        shown = [f"{m[1]}\t{m[2]}" for line in result.splitlines() if (m := prefix.match(line))]
        if shown:
            query.record(root, file_text, shown)
    return result


_PROPERTIES: dict[str, Any] = {
    "pattern": parameter("string", "正则表达式(Python标准语法)"),
    "path": parameter("string", "搜索子目录或具体某个文件,默认工作区根"),
    "glob": parameter("string", "文件名 glob 过滤,如 *.ts"),
    "mode": parameter("string", "content(默认)或 files", enum=["content", "files"]),
    "ignore_case": parameter("boolean", "忽略大小写"),
    "before": parameter("integer", "匹配行前显示 N 行(参考 -B)", minimum=0),
    "after": parameter("integer", "匹配行后显示 N 行(参考 -A)", minimum=0),
    "context": parameter("integer", "匹配行前后各显示 N 行(参考 -C);与 before/after 取 max", minimum=0),
    "head_limit": parameter("integer", "限制返回条数,默认 200", minimum=1),
    "offset": parameter("integer", "跳过前 N 条结果(分页),默认 0", minimum=0),
    "multiline": parameter("boolean", "跨行匹配(. 匹配换行符,模式可跨行)"),
    "type": parameter("string", "文件类型过滤(js/ts/py/go/rust/java/c/cpp/rb/php/swift/kt/scala/sh/sql/html/css/json/yaml/xml/md)"),
    "only_matching": parameter("boolean", "用 <<...>> 显示命中的片段。适合定位长行中落在 300 字符预览范围之外的文本。"),
    "match_context": {"type": "integer", "minimum": 0, "maximum": 200,
                      "description": "仅 only_matching=true 时生效:匹配前后额外显示的字符数(非整行),默认 0"},
}

grepFilesTool = builtinTool(
    "Grep", "read", fileQuery("search", _search),
    "在工作区用 Python 正则找内容。mode=content 输出文件、行号和文本；mode=files 只列文件。path 可指定目录或单文件，也能用 "
    "glob、type 和 ignore_case 过滤。用 before、after 或 context 带上下文；head_limit 默认 200，offset "
    "跳过前面的结果。multiline 允许跨行；only_matching 把匹配内容标在 <<...>> 中，match_context "
    "额外显示附近字符，适合查看超长行。注意输出里的截断提示和搜索范围。",
    "Search workspace text with Python regular expressions. The content mode returns "
    "file, line number, and text; files mode returns paths. Scope a search with path, "
    "glob, and type, and set ignore_case when needed. Use before, after, or context for "
    "surrounding lines. head_limit defaults to 200 and offset skips results. Enable "
    "multiline for spans across lines. On a long line, use only_matching for the "
    "<<...>> match and match_context for nearby characters. Check the reported search "
    "scope and truncation.",
    _PROPERTIES, required=["pattern"],
)
