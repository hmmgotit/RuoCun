"""解析单个源文件，抽取定义、签名和依赖线索，交给代码库地图做排序。"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node, Parser

from .languages import LangDef
from .loader import loadGrammar


@dataclass
class SymbolDef:
    name: str
    kind: str
    startLine: int
    signature: str


@dataclass
class FileExtract:
    defs: list[SymbolDef]
    refs: list[str]
    importSources: list[str]


_LOCK = threading.RLock()
_PARSER: Parser | None = None


def _check_cancelled(signal: threading.Event | None) -> None:
    if signal is not None and signal.is_set():
        raise InterruptedError("代码地图构建已取消。")


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _definition(node: Node, how: str) -> str | None:
    if how in {"name", "type"}:
        name = node.child_by_field_name(how)
        return _text(name) if name is not None else None
    for child in node.named_children:
        if how == "spec" and child.type == "type_spec":
            return _definition(child, "name")
        if how == "declarator" and child.type == "variable_declarator":
            value = child.child_by_field_name("value")
            if value is not None and value.type in {"arrow_function", "function_expression", "generator_function"}:
                return _definition(child, "name")
    return None


def _signature(node: Node, lines: list[str]) -> str:
    start = node.start_point.row
    body = node.child_by_field_name("body")
    end = (body.start_point.row if body.start_point.row > start else start + 1) if body else min(node.end_point.row + 1, start + 3)
    return "\n".join(lines[start:min(end, start + 8)]).rstrip()


def _refs(node: Node, language: LangDef, refs: dict[str, None], sources: dict[str, None]) -> None:
    grammar = language.grammar
    if "typescript" in grammar or "javascript" in grammar:
        importing = node.type == "import_statement"
        children = node.children if importing else (node.child_by_field_name("source"),)
        for child in children:
            if child is None:
                continue
            if child.type == "string":
                source = _text(child).strip("\"'")
                if source.startswith(("./", "../")):
                    sources[source] = None
                if importing and (name := source.split("/")[-1]):
                    refs[name] = None
            elif importing and child.type == "import_clause":
                for item in child.named_children:
                    if item.type == "named_imports":
                        for spec in item.named_children:
                            if spec.type == "import_specifier":
                                name_node = spec.child_by_field_name("name") or spec.named_child(0)
                                if name_node is not None:
                                    refs[_text(name_node)] = None
                    elif item.type == "namespace_import":
                        if match := re.search(r"as\s+(\w+)", _text(item), re.ASCII):
                            refs[match[1]] = None
                    elif item.type == "identifier":
                        refs[_text(item)] = None
    elif "python" in grammar and node.type in {"import_statement", "import_from_statement"}:
        module = node.child_by_field_name("module_name")
        if module is not None:
            text = _text(module)
            refs.update(dict.fromkeys(filter(None, text.split("."))))
            if text.startswith("."):
                sources[text] = None
        for child in node.named_children:
            if child.type in {"dotted_name", "aliased_import"}:
                text = re.sub(r"\s+as\s+\w+", "", _text(child), flags=re.ASCII)
                refs.update(dict.fromkeys(filter(None, text.split("."))))
    elif "go" in grammar and node.type == "import_spec":
        path = node.child_by_field_name("path")
        if path is not None and (name := _text(path).strip('"').split("/")[-1]):
            refs[name] = None
    elif "rust" in grammar and node.type == "use_declaration":
        text = re.sub(r"^use\s*", "", _text(node)).removesuffix(";")
        refs.update(dict.fromkeys(filter(None, (part.strip() for part in re.split(r"::|\{|\}|,|\s+", text)))))
    elif "java" in grammar and node.type == "import_declaration":
        text = re.sub(r"^import\s+(static\s+)?", "", _text(node)).removesuffix(";")
        if name := text.split(".")[-1]:
            refs[name] = None


def extractFileSync(absPath: str | Path, lang: LangDef | None, *, signal: threading.Event | None = None) -> FileExtract | None:
    global _PARSER
    if lang is None or (language := loadGrammar(lang.grammar)) is None:
        return None
    try:
        source = Path(absPath).read_text("utf-8", errors="replace")
    except OSError:
        return None
    if not source.strip():
        return None
    with _LOCK:
        if _PARSER is None:
            _PARSER = Parser()
        _PARSER.language = language
        tree = _PARSER.parse(source.encode("utf-8"))
        lines = source.split("\n")
        definitions: list[SymbolDef] = []
        refs: dict[str, None] = {}
        sources: dict[str, None] = {}
        stack = [tree.root_node]
        while stack:
            _check_cancelled(signal)
            node = stack.pop()
            if (how := lang.defNodes.get(node.type)) and (name := _definition(node, how)):
                definitions.append(SymbolDef(name, node.type, node.start_point.row + 1, _signature(node, lines)))
            if node.type in {"import_statement", "export_statement", "import_from_statement", "import_spec",
                             "use_declaration", "import_declaration"}:
                _refs(node, lang, refs, sources)
            stack.extend(reversed(node.children))
        # 缓存和调用方只持有提取后的普通值，解析树随本次扫描释放。
        return FileExtract(definitions, list(refs), list(sources))
