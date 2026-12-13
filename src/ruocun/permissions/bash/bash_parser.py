"""将 Bash 文本解析为供权限分析使用的语法树。

词法游标按 Python 字符移动，节点位置换算为 UTF-8 字节偏移。输入长度限制由解析入口按 UTF-16 单元处理。
"""

from __future__ import annotations

import bisect
import re
import time
from array import array
from dataclasses import dataclass, field

from .types import Node

PARSE_TIMEOUT_MS = 50
MAX_NODES = 50_000
SPECIAL_VARS = set("?$@*#-!_")
DECL_KEYWORDS = {"export", "declare", "typeset", "readonly", "local"}
SHELL_KEYWORDS = {"if", "then", "elif", "else", "fi", "while", "until", "for", "in",
                  "do", "done", "case", "esac", "function", "select"}


@dataclass(slots=True, weakref_slot=True)
class Token:
    type: str
    value: str
    start: int
    end: int


@dataclass(slots=True, weakref_slot=True)
class HeredocPending:
    delim: str
    stripTabs: bool
    quoted: bool
    bodyStart: int = 0
    bodyEnd: int = 0
    endStart: int = 0
    endEnd: int = 0


@dataclass(slots=True, weakref_slot=True)
class Lexer:
    src: str
    i: int = 0
    b: int = 0
    heredocs: list[HeredocPending] = field(default_factory=list)
    byteTable: array[int] | None = None

    @property
    def len(self) -> int:
        return len(self.src)


@dataclass(slots=True, weakref_slot=True)
class ParseState:
    L: Lexer
    src: str
    srcBytes: int
    isAscii: bool
    deadline: float
    nodeCount: int = 0
    aborted: bool = False
    inBacktick: int = 0
    stopToken: str | None = None


def advance(L: Lexer, count: int = 1) -> None:
    end = L.i + count
    if end > len(L.src):
        raise IndexError("lexer past end")
    if L.src.isascii():
        L.b += count
    else:
        L.b = byteAt(L, end)
    L.i = end


def peek(L: Lexer, off: int = 0) -> str:
    i = L.i + off
    return L.src[i] if 0 <= i < L.len else ""


def byteAt(L: Lexer, charIdx: int) -> int:
    if L.byteTable is None:
        # 输入上限为 10,000 个 UTF-16 单元。紧凑存放偏移，避免为每个字符常驻一个 Python 整数。
        table, b = array("I", [0]), 0
        for char in L.src:
            b += len(char.encode("utf-8", errors="surrogatepass"))
            table.append(b)
        L.byteTable = table
    return L.byteTable[charIdx]


def isIdentStart(c: str) -> bool:
    return bool(c) and ("a" <= c <= "z" or "A" <= c <= "Z" or c == "_")


def isIdentChar(c: str) -> bool:
    return isIdentStart(c) or isDigit(c)


def _startsExpansion(c: str) -> bool:
    return c in {"(", "{"} or isIdentStart(c) or c in SPECIAL_VARS


def isDigit(c: str) -> bool:
    return "0" <= c <= "9"


# 词法预读只接收 ASCII 单词，实际参数还允许 Unicode。遇到转义符时单独跳过其后字符。
_TOKEN_WORD = re.compile(r"(?:[a-zA-Z0-9_/.:+@%,~^?*!=\[\]{}-]++|\\.)++", re.DOTALL)
_BARE_WORD = re.compile(r"""(?:[^ \t\n\r|&;()<>"'$`{}\[\]\\]++|\\(?!\r?\n).)++""", re.DOTALL)
_DELIM = re.compile(r"""[^ \t\n<>|&;()'"`\\]+""")
_ESCAPED_DELIM = re.compile(r".[a-zA-Z_0-9]*")
# 转义字符对、末尾的孤立反斜杠、闭合引号前或末尾的美元符均为正文。
_QUOTED_CONTENT = re.compile(r'(?:[^"\\$\n`]+|\\(?:.|\Z)|\$(?="|\Z))++', re.DOTALL)
_BRACE_PART = re.compile(r"[^}\n;|& \t<>()\[\]]+")
_EMPTY_EXPANSION = re.compile(r"(?:#!|!##? ?)(?=})")
_BLANK = re.compile(r"(?:[ \t\r]++|\\(?:[ \t\n]|\r\n))++")
_FD = re.compile(r"[0-9]+(?=[<>])")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_DIGITS = re.compile(r"[0-9]+")
_ARRAY_WORD = re.compile(r"[^)} \t\n]+")
_EXPANSION_OP = re.compile(r":[-=?+]|##|%%|//|\^\^|,,|[-#%/^,=?+]")
_ARITH_NUMBER = re.compile(r"0[xX][A-Fa-f0-9]*|[0-9]+(?:#[a-zA-Z_0-9@]*)?")
_NUMBER = re.compile(r"-?[0-9]+")
_RANGE = re.compile(r"\{(?:[0-9]+\.\.[0-9]+|[a-zA-Z_]\.\.[a-zA-Z_])\}")
_OP_CHARS = frozenset("|&;><()")
_OP3 = {";;&", ">&-", "&>>", "<<<", "<<-", "<&-"}
_OP2 = {"&&", "||", "|&", ";;", ";&", ">>", ">&", ">|", "&>", "<<", "<&", "<(", ">(", "((", "))"}
_OP_TYPES = {"<(": "LT_PAREN", ">(": "GT_PAREN"}
_DOLLAR_TYPES = {"$((": "DOLLAR_DPAREN", "$(": "DOLLAR_PAREN", "${": "DOLLAR_BRACE"}
_SINGLE_TYPES = {"\n": "NEWLINE", '"': "DQUOTE", "`": "BACKTICK", "$": "DOLLAR"}


def _scan(L: Lexer, pattern: re.Pattern[str], *, capture: bool = True) -> str:
    if L.i == len(L.src):
        return ""
    match = pattern.match(L.src, L.i)
    if not match:
        return ""
    advance(L, match.end() - L.i)
    return match[0] if capture else ""


def _line(L: Lexer, *, newline: bool = False) -> None:
    end = L.src.find("\n", L.i)
    advance(L, (len(L.src) if end < 0 else end + newline) - L.i)


def _skipQuoted(L: Lexer, escaped: bool) -> None:
    quote = peek(L)
    end = L.src.find(quote, L.i + 1)
    while escaped and end >= 0 and L.src[end - 1] == "\\":
        # 只有连续奇数个反斜杠会转义引号。
        first = end - 1
        while L.src[first - 1] == "\\":
            first -= 1
        if (end - first) % 2 == 0:
            break
        end = L.src.find(quote, end + 1)
    advance(L, (L.len if end < 0 else end + 1) - L.i)


def skipBlanks(L: Lexer) -> None:
    if L.i < L.len and peek(L) in " \t\r\\" and (blanks := _BLANK.match(L.src, L.i)):
        advance(L, blanks.end() - L.i)


def nextToken(L: Lexer, ctx: str = "arg") -> Token:
    skipBlanks(L)
    start, i = L.b, L.i
    if i >= L.len:
        return Token("EOF", "", start, start)
    c = L.src[i]
    if c in _OP_CHARS:
        op = L.src[i:i + 3]
        if op not in _OP3:
            op = op[:2] if op[:2] in _OP2 else c
        advance(L, len(op))
        return Token(_OP_TYPES.get(op, "OP"), op, start, L.b)
    if ctx == "cmd" and c in "[{}!":
        c1 = peek(L, 1)
        if c in "[}" or c == "{" and c1 in {" ", "\t", "\n"} or c == "!" and c1 in {" ", "\t"}:
            op = "[[" if c == c1 == "[" else c
            advance(L, len(op))
            return Token("OP", op, start, L.b)
    if c == "#":
        _line(L)
        return Token("COMMENT", L.src[i:L.i], start, L.b)
    if c == "'" or c == "$" and peek(L, 1) == "'":
        if c == "$":
            advance(L)
        _skipQuoted(L, c == "$")
        return Token("ANSI_C" if c == "$" else "SQUOTE", L.src[i:L.i], start, L.b)
    if c == "$":
        prefix = "$((" if L.src.startswith("$((", i) else L.src[i:i + 2]
        if prefix in _DOLLAR_TYPES:
            advance(L, len(prefix))
            return Token(_DOLLAR_TYPES[prefix], prefix, start, L.b)
    if c in _SINGLE_TYPES:
        advance(L)
        return Token(_SINGLE_TYPES[c], c, start, L.b)
    if isDigit(c) and (fd := _scan(L, _FD)):
        return Token("WORD", fd, start, L.b)
    value = _scan(L, _TOKEN_WORD)
    if not value:
        advance(L)
        return Token("WORD", c, start, L.b)
    return Token("NUMBER" if re.fullmatch(r"-?\d+", value, re.ASCII) else "WORD", value, start, L.b)


def parseSource(source: str, timeoutMs: float = PARSE_TIMEOUT_MS) -> Node | None:
    L = Lexer(source)
    ascii_only = source.isascii()
    size = len(source) if ascii_only else len(source.encode("utf-8", errors="surrogatepass"))
    P = ParseState(L, source, size, ascii_only, time.perf_counter() + timeoutMs / 1000)
    try:
        program = parseProgram(P)
        return None if P.aborted else program
    except Exception:
        return None


def checkBudget(P: ParseState) -> None:
    P.nodeCount += 1
    if P.nodeCount > MAX_NODES or P.nodeCount & 0x7F == 0 and time.perf_counter() > P.deadline:
        P.aborted = True
        raise RuntimeError("parser budget")


def sliceBytes(P: ParseState, startByte: int, endByte: int) -> str:
    if P.isAscii:
        return P.src[startByte:endByte]
    byteAt(P.L, 0)
    assert P.L.byteTable is not None
    return P.src[bisect.bisect_left(P.L.byteTable, startByte):bisect.bisect_left(P.L.byteTable, endByte)]


def mk(P: ParseState, type: str, start: int, end: int, children: list[Node]) -> Node:
    checkBudget(P)
    return Node(type, sliceBytes(P, start, end), start, end, children)


def leaf(P: ParseState, type: str, tok: Token) -> Node:
    return mk(P, type, tok.start, tok.end, [])


def _take(P: ParseState, kind: str, width: int = 1) -> Node:
    start = P.L.b
    advance(P.L, width)
    return mk(P, kind, start, P.L.b, [])


def _close(P: ParseState, closer: str) -> Node:
    # 缺少闭合符时仍生成原位零宽节点，不吞掉下一个字符。
    return _take(P, closer, len(closer) if P.src.startswith(closer, P.L.i) else 0)


def _closeToken(P: ParseState, first: Node, closer: str, ctx: str = "cmd") -> Node:
    token = nextToken(P.L, ctx)
    if token.value == closer:
        return leaf(P, closer, token)
    return mk(P, closer, first.endIndex, first.endIndex, [])


def _group(P: ParseState, kind: str, parts: list[Node]) -> Node:
    return mk(P, kind, parts[0].startIndex, parts[-1].endIndex, parts)


def saveLex(L: Lexer) -> tuple[int, int]:
    return L.i, L.b


def restoreLex(L: Lexer, s: tuple[int, int]) -> None:
    L.i, L.b = s


def parseProgram(P: ParseState) -> Node:
    children: list[Node] = []
    if P.src.isspace() and not P.src.strip(" \t\r\n"):
        advance(P.L, P.L.len - P.L.i)
    skipBlanks(P.L)
    while peek(P.L) == "\n":
        advance(P.L)
        skipBlanks(P.L)
    progStart = P.L.b
    while P.L.i < P.L.len:
        # 顶层注释独立于下一组语句，避免出错时连同失败的语句再次解析。
        skipBlanks(P.L)
        c = peek(P.L)
        if c == "\n":
            advance(P.L)
            continue
        if c == "#":
            children.append(leaf(P, "comment", nextToken(P.L, "cmd")))
            continue
        if stmts := parseStatements(P, None):
            children.extend(stmts)
            continue
        err = nextToken(P.L, "cmd")
        if err.type == "EOF":
            break
        if not (children and err.type == "OP" and err.value == ";;"):
            children.append(leaf(P, "ERROR", err))
    return mk(P, "program", progStart, P.srcBytes if children else progStart, children)


def parseStatements(P: ParseState, terminator: str | None) -> list[Node]:
    out: list[Node] = []
    backtick = terminator == "`"
    while True:
        skipBlanks(P.L)
        save = saveLex(P.L)
        t = nextToken(P.L, "cmd")
        if t.type == "NEWLINE":
            if P.L.heredocs and not backtick:
                scanHeredocBodies(P)
            continue
        if t.type == "COMMENT" and not backtick:
            out.append(leaf(P, "comment", t))
            continue
        restoreLex(P.L, save)
        if t.type in {"EOF", "COMMENT"} or t.type == "BACKTICK" and P.inBacktick > 0:
            break
        if not backtick and (
            t.type == "OP" and (t.value == terminator or t.value in {")", "}", ";;", ";&", ";;&", "))", "]]", "]"})
            or t.type == "WORD" and t.value in {"then", "elif", "else", "fi", "do", "done", "esac"}
        ):
            break
        # 预读的单词可能很长，进入嵌套语句之前释放这份临时副本。
        del t, save
        stmt = parseAndOr(P)
        if not stmt:
            break
        out.append(stmt)
        skipBlanks(P.L)
        if peek(P.L) in {";", "&"} and (sep := _match(P.L, "OP", (";", "&"))):
            out.append(leaf(P, sep.value, sep))
    return out


def parseAndOr(P: ParseState) -> Node | None:
    left = parsePipeline(P)
    if not left:
        return None
    while op := _chainOperator(P, ("&&", "||")):
        right = parsePipeline(P)
        if not right:
            return _group(P, "list", [left, op])
        left = _chain(P, "list", [left, op, right])
    return left


def skipNewlines(P: ParseState) -> None:
    while True:
        save = saveLex(P.L)
        if nextToken(P.L, "cmd").type != "NEWLINE":
            restoreLex(P.L, save)
            break


def _chainOperator(P: ParseState, choices: tuple[str, str]) -> Node | None:
    save = saveLex(P.L)
    skipBlanks(P.L)
    if peek(P.L) in {"|", "&"} and (token := _match(P.L, "OP", choices)):
        op = leaf(P, token.value, token)
        skipNewlines(P)
        return op
    restoreLex(P.L, save)
    return None


def _chain(P: ParseState, kind: str, parts: list[Node]) -> Node:
    # 列表、管道和否定命令的末尾重定向都属于整个表达式。
    last = parts[-1]
    if last.type == "redirected_statement" and len(last.children) >= 2:
        parts[-1] = last.children[0]
        return _group(P, "redirected_statement", [_group(P, kind, parts), *last.children[1:]])
    return _group(P, kind, parts)


def parsePipeline(P: ParseState) -> Node | None:
    first = parseCommand(P)
    if not first:
        return None
    parts = [first]
    while op := _chainOperator(P, ("|", "|&")):
        parts.append(op)
        nxt = parseCommand(P)
        if not nxt:
            break
        parts.append(nxt)
        if nxt.type == "redirected_statement" and len(nxt.children) >= 2:
            parts = [_chain(P, "pipeline", parts)]
    return parts[0] if len(parts) == 1 else _group(P, "pipeline", parts)


def parseCommand(P: ParseState) -> Node | None:
    skipBlanks(P.L)
    save = saveLex(P.L)
    t = nextToken(P.L, "cmd")
    if t.type == "EOF":
        restoreLex(P.L, save)
        return None
    if t.type == "OP" and t.value == "!":
        bang = leaf(P, "!", t)
        inner = parseCommand(P)
        if not inner:
            restoreLex(P.L, save)
            return None
        return _chain(P, "negated_command", [bang, inner])
    if t.type == "OP" and t.value in {"(", "{", "(("}:
        openNode = leaf(P, t.value, t)
        closer = {"(": ")", "{": "}", "((": "))"}[t.value]
        body = parseArithCommaList(P, closer, "var") if t.value == "((" else parseStatements(P, closer)
        close = _closeToken(P, openNode, closer)
        node = _group(P, "subshell" if t.value == "(" else "compound_statement", [openNode, *body, close])
        return node if t.value == "((" else maybeRedirect(P, node)
    if t.type == "OP" and t.value in {"[", "[["}:
        openNode = leaf(P, t.value, t)
        closer = "]" if t.value == "[" else "]]"
        exprSave = saveLex(P.L)
        expr = parseTestExpr(P, closer)
        skipBlanks(P.L)
        if t.value == "[" and peek(P.L) != "]":
            restoreLex(P.L, exprSave)
            prevStop, P.stopToken = P.stopToken, "]"
            rstmt = parseCommand(P)
            P.stopToken = prevStop
            if rstmt and rstmt.type == "redirected_statement":
                expr = rstmt
            else:
                restoreLex(P.L, exprSave)
                expr = parseTestExpr(P, closer)
            skipBlanks(P.L)
        close = _closeToken(P, openNode, closer, "arg")
        return _group(P, "test_command", [openNode, expr, close] if expr else [openNode, close])
    if t.type == "WORD":
        if t.value == "if":
            return maybeRedirect(P, parseIf(P, t), True)
        if t.value in {"while", "until"}:
            return maybeRedirect(P, parseWhile(P, t), True)
        if t.value in {"for", "select"}:
            return maybeRedirect(P, parseFor(P, t), True)
        if t.value == "case":
            return maybeRedirect(P, parseCase(P, t), True)
        if t.value == "function":
            return parseFunction(P, t)
        if t.value in DECL_KEYWORDS or t.value in {"unset", "unsetenv"}:
            return maybeRedirect(P, parseDeclaration(P, t))
    restoreLex(P.L, save)
    return parseSimpleCommand(P, t)


def parseSimpleCommand(P: ParseState, first: Token | None = None) -> Node | None:
    start = P.L.b
    assignments: list[Node] = []
    preRedirects: list[Node] = []
    while True:
        skipBlanks(P.L)
        if a := tryParseAssignment(P):
            assignments.append(a)
        elif r := tryParseRedirect(P):
            preRedirects.append(r)
        else:
            break
    save = saveLex(P.L)
    nameTok = first if first and start == P.L.b else nextToken(P.L, "cmd")
    if (nameTok.type in {"EOF", "NEWLINE", "COMMENT"}
            or nameTok.type == "OP" and nameTok.value not in {"{", "[", "[["}
            or nameTok.type == "WORD" and nameTok.value in SHELL_KEYWORDS and nameTok.value != "in"):
        restoreLex(P.L, save)
        if len(assignments) == 1 and not preRedirects:
            return assignments[0]
        if preRedirects and not assignments:
            return _group(P, "redirected_statement", preRedirects)
        if len(assignments) > 1 and not preRedirects:
            return _group(P, "variable_assignments", assignments)
        if assignments or preRedirects:
            allNodes = [*assignments, *preRedirects]
            return mk(P, "command", start, allNodes[-1].endIndex, allNodes)
        return None
    restoreLex(P.L, save)
    nm = parseWord(P)
    if nm and nm.type == "word":
        skipBlanks(P.L)
        if peek(P.L) == "(" and peek(P.L, 1) == ")":
            kids = [nm]
            _functionArgs(P, kids)
            if body := parseCommand(P):
                return _functionDefinition(P, kids, body)
    restoreLex(P.L, save)
    nameArg = parseWord(P)
    if not nameArg:
        return assignments[0] if len(assignments) == 1 else None
    cmdName = mk(P, "command_name", nameArg.startIndex, nameArg.endIndex, [nameArg])
    args: list[Node] = []
    redirects: list[Node] = []
    heredocRedirect: Node | None = None
    while True:
        skipBlanks(P.L)
        r = tryParseRedirect(P, True)
        if r:
            if r.type == "heredoc_redirect":
                heredocRedirect = r
            elif r.type == "herestring_redirect":
                args.append(r)
            else:
                redirects.append(r)
            continue
        if redirects or P.stopToken == "]" and peek(P.L) == "]":
            break
        if peek(P.L) in {"", "\n", "#", "|", "&", ";", ")"}:
            break
        arg = parseWord(P)
        if not arg:
            if peek(P.L) == "(":
                openNode = leaf(P, "(", nextToken(P.L, "cmd"))
                subshellBody = parseStatements(P, ")")
                close = _closeToken(P, openNode, ")")
                args.append(_group(P, "subshell", [openNode, *subshellBody, close]))
                continue
            break
        if (arg.type == "word" and arg.text == "=" or arg.type in {"word", "concatenation"}
                and peek(P.L) == "(" and P.L.b == arg.endIndex):
            args.append(mk(P, "ERROR", arg.startIndex, arg.endIndex, [arg]))
        else:
            args.append(arg)
    cmdChildren = [*assignments, *preRedirects, cmdName, *args]
    cmd = _group(P, "command", cmdChildren)
    if heredocRedirect:
        scanHeredocBodies(P)
        hd = P.L.heredocs.pop(0) if P.L.heredocs else None
        if hd and len(heredocRedirect.children) >= 2:
            bodyNode = mk(P, "heredoc_body", hd.bodyStart, hd.bodyEnd,
                          [] if hd.quoted else parseHeredocBodyContent(P, hd.bodyStart, hd.bodyEnd))
            endNode = mk(P, "heredoc_end", hd.endStart, hd.endEnd, [])
            heredocRedirect.children.extend([bodyNode, endNode])
            heredocRedirect.endIndex = hd.endEnd
            heredocRedirect.text = sliceBytes(P, heredocRedirect.startIndex, hd.endEnd)
        allR = [*preRedirects, heredocRedirect, *redirects]
        rStart = min(cmd.startIndex, preRedirects[0].startIndex) if preRedirects else cmd.startIndex
        return mk(P, "redirected_statement", rStart, heredocRedirect.endIndex, [cmd, *allR])
    if redirects:
        return _group(P, "redirected_statement", [cmd, *redirects])
    return cmd


def maybeRedirect(P: ParseState, node: Node, allowHerestring: bool = False) -> Node:
    redirects: list[Node] = []
    while True:
        skipBlanks(P.L)
        save = saveLex(P.L)
        r = tryParseRedirect(P)
        if not r:
            break
        if r.type == "herestring_redirect" and not allowHerestring:
            restoreLex(P.L, save)
            break
        redirects.append(r)
    return _group(P, "redirected_statement", [node, *redirects]) if redirects else node


def tryParseAssignment(P: ParseState) -> Node | None:
    save = saveLex(P.L)
    skipBlanks(P.L)
    startB = P.L.b
    if not isIdentStart(peek(P.L)):
        restoreLex(P.L, save)
        return None
    _scan(P.L, _IDENT)
    nameEnd = subEnd = P.L.b
    if peek(P.L) == "[":
        _skipNested(P.L, "[")
        subEnd = P.L.b
    c, c1 = peek(P.L), peek(P.L, 1)
    if c == "=" and c1 != "=":
        op = "="
    elif c == "+" and c1 == "=":
        op = "+="
    else:
        restoreLex(P.L, save)
        return None
    lhs = mk(P, "variable_name", startB, nameEnd, [])
    if subEnd > nameEnd:
        lhs = mk(P, "subscript", startB, subEnd, [
            lhs, mk(P, "[", nameEnd, nameEnd + 1, []),
            parseSubscriptIndex(P, nameEnd + 1, subEnd - 1), mk(P, "]", subEnd - 1, subEnd, [])])
    opNode = _take(P, op, len(op))
    val: Node | None = None
    if peek(P.L) == "(":
        aOpen = leaf(P, "(", nextToken(P.L, "cmd"))
        elems = [aOpen]
        while True:
            skipBlanks(P.L)
            if peek(P.L) == ")":
                break
            e = parseWord(P)
            if not e:
                break
            elems.append(e)
        elems.append(_closeToken(P, aOpen, ")"))
        val = _group(P, "array", elems)
    elif peek(P.L) and peek(P.L) not in {" ", "\t", "\n", ";", "&", "|", ")", "}"}:
        val = parseWord(P)
    return mk(P, "variable_assignment", startB, val.endIndex if val else opNode.endIndex,
              [lhs, opNode, val] if val else [lhs, opNode])


def parseSubscriptIndexInline(P: ParseState) -> Node | None:
    skipBlanks(P.L)
    c = peek(P.L)
    if c in {"@", "*"} and peek(P.L, 1) == "]":
        return _take(P, "word")
    if c == "(" and peek(P.L, 1) == "(":
        openNode = _take(P, "((", 2)
        inner = parseArithExpr(P, "))", "var")
        skipBlanks(P.L)
        close = _close(P, "))")
        return _group(P, "compound_statement", [openNode, inner, close] if inner else [openNode, close])
    return parseArithExpr(P, "]", "word")


def parseSubscriptIndex(P: ParseState, startB: int, endB: int) -> Node:
    text = sliceBytes(P, startB, endB)
    if text.startswith("$"):
        if _IDENT.fullmatch(text, 1):
            kind = "variable_name"
        elif len(text) == 2 and text[1] in SPECIAL_VARS:
            kind = "special_variable_name"
        else:
            return mk(P, "word", startB, endB, [])
        return mk(P, "simple_expansion", startB, endB, [
            mk(P, "$", startB, startB + 1, []), mk(P, kind, startB + 1, endB, [])])
    return mk(P, "number" if _DIGITS.fullmatch(text) else "word", startB, endB, [])


def isRedirectLiteralStart(P: ParseState) -> bool:
    c = peek(P.L)
    if c in {"", "\n", "|", "&", ";", "(", ")", "}"}:
        return False
    if c in {"<", ">"}:
        return peek(P.L, 1) == "("
    if isDigit(c) and _FD.match(P.src, P.L.i):
        return False
    return not (P.stopToken == "]" and c == "]")


_REDIRECT_TOKENS = ("<<<", "<<", "<<-", "<&-", ">&-", ">", ">>", ">&", ">|", "&>", "&>>", "<", "<&")


def tryParseRedirect(P: ParseState, greedy: bool = False) -> Node | None:
    save = saveLex(P.L)
    skipBlanks(P.L)
    fd: Node | None = None
    s = P.L.b
    if isDigit(peek(P.L)) and _scan(P.L, _FD):
        fd = mk(P, "file_descriptor", s, P.L.b, [])
    # 普通参数不必再做完整词法预读。结构性词元仍走通用识别与回退。
    if peek(P.L) not in _OP_CHARS and (greedy or _BARE_WORD.match(P.src, P.L.i)):
        restoreLex(P.L, save)
        return None
    t = nextToken(P.L)
    if t.type != "OP" or t.value not in _REDIRECT_TOKENS:
        restoreLex(P.L, save)
        return None
    v = t.value
    op = leaf(P, v, t)
    kids = [fd, op] if fd else [op]
    skipBlanks(P.L)
    if v == "<<<":
        if target := parseWord(P):
            kids.append(target)
        return _group(P, "herestring_redirect", kids)
    if v in {"<<", "<<-"}:
        dStart, dc = P.L.b, peek(P.L)
        quoted = dc in {"'", '"', "\\"}
        if dc in {"'", '"'}:
            start = P.L.i + 1
            _skipQuoted(P.L, False)
            end = P.L.i
            delim = P.src[start:end - 1] if end > start and P.src[end - 1] == dc else P.src[start:end]
        elif dc == "\\":
            advance(P.L)
            delim = _scan(P.L, _ESCAPED_DELIM)
        else:
            delim = _scan(P.L, _DELIM)
        kids.append(mk(P, "heredoc_start", dStart, P.L.b, []))
        P.L.heredocs.append(HeredocPending(delim, v == "<<-", quoted))
        while True:
            skipBlanks(P.L)
            tc = peek(P.L)
            if tc in {"\n", ""} or P.L.i >= P.L.len:
                break
            if tc in {">", "<"} or isDigit(tc):
                rSave = saveLex(P.L)
                r = tryParseRedirect(P)
                if r and r.type == "file_redirect":
                    kids.append(r)
                    continue
                restoreLex(P.L, rSave)
            if tc == "|" and peek(P.L, 1) != "|":
                advance(P.L)
                skipBlanks(P.L)
                pipeCmds: list[Node] = []
                while True:
                    cmd = parseCommand(P)
                    if not cmd:
                        break
                    pipeCmds.append(cmd)
                    skipBlanks(P.L)
                    if peek(P.L) == "|" and peek(P.L, 1) != "|":
                        pipeCmds.append(_take(P, "|"))
                        skipBlanks(P.L)
                        continue
                    break
                if pipeCmds:
                    kids.append(_group(P, "pipeline", pipeCmds))
                continue
            if tc == "&" and peek(P.L, 1) == "&" or tc == "|" and peek(P.L, 1) == "|":
                advance(P.L, 2)
                skipBlanks(P.L)
                rhs = parseCommand(P)
                if rhs:
                    kids.append(rhs)
                continue
            if tc not in {"&", ";", "(", ")"} and (w := parseWord(P)):
                kids.append(w)
                continue
            eStart = P.L.b
            _line(P.L)
            if P.L.b > eStart:
                kids.append(mk(P, "ERROR", eStart, P.L.b, []))
            break
        return mk(P, "heredoc_redirect", kids[0].startIndex, P.L.b, kids)

    if v in {"<&-", ">&-"}:
        destSave = saveLex(P.L)
        if isRedirectLiteralStart(P) and (dest := parseWord(P)):
            kids.append(dest)
        else:
            restoreLex(P.L, destSave)
    else:
        while isRedirectLiteralStart(P):
            target = parseProcessSub(P) if peek(P.L) in {"<", ">"} else parseWord(P)
            if not target:
                break
            kids.append(target)
            skipBlanks(P.L)
            if not greedy:
                break
    return _group(P, "file_redirect", kids)


def parseProcessSub(P: ParseState) -> Node | None:
    c = peek(P.L)
    if c not in {"<", ">"} or peek(P.L, 1) != "(":
        return None
    openNode = _take(P, c + "(", 2)
    body = parseStatements(P, ")")
    skipBlanks(P.L)
    close = _close(P, ")")
    return _group(P, "process_substitution", [openNode, *body, close])


def scanHeredocBodies(P: ParseState) -> None:
    _line(P.L, newline=True)
    for hd in P.L.heredocs:
        hd.bodyStart = P.L.b
        delimLen = len(hd.delim)
        while P.L.i < P.L.len:
            lineStartB, checkI = P.L.b, P.L.i
            if hd.stripTabs:
                while checkI < P.L.len and P.L.src[checkI] == "\t":
                    checkI += 1
            if (P.L.src.startswith(hd.delim, checkI) and (checkI + delimLen >= P.L.len
                    or P.L.src[checkI + delimLen] in {"\n", "\r"})):
                hd.bodyEnd = lineStartB
                advance(P.L, checkI - P.L.i)
                hd.endStart = P.L.b
                advance(P.L, len(hd.delim))
                hd.endEnd = P.L.b
                if P.L.i < P.L.len and peek(P.L) == "\n":
                    advance(P.L)
                return
            _line(P.L, newline=True)
        hd.bodyEnd = hd.endStart = hd.endEnd = P.L.b


def restoreLexToByte(P: ParseState, targetByte: int) -> None:
    byteAt(P.L, 0)
    assert P.L.byteTable is not None
    P.L.i = bisect.bisect_left(P.L.byteTable, targetByte)
    P.L.b = targetByte


def parseHeredocBodyContent(P: ParseState, start: int, end: int) -> list[Node]:
    saved = saveLex(P.L)
    restoreLexToByte(P, start)
    out: list[Node] = []
    contentStart, sawExpansion = P.L.b, False
    while P.L.b < end:
        c = peek(P.L)
        if c == "\\":
            nxt = peek(P.L, 1)
            advance(P.L)
            if nxt in {"$", "`", "\\"}:
                advance(P.L)
            continue
        if c in {"$", "`"}:
            preB = P.L.b
            exp = parseDollarLike(P)
            if exp and exp.type in {"simple_expansion", "expansion", "command_substitution", "arithmetic_expansion"}:
                if sawExpansion and preB > contentStart:
                    out.append(mk(P, "heredoc_content", contentStart, preB, []))
                out.append(exp)
                contentStart, sawExpansion = P.L.b, True
            continue
        advance(P.L)
    if sawExpansion:
        out.append(mk(P, "heredoc_content", contentStart, end, []))
    restoreLex(P.L, saved)
    return out


def parseWord(P: ParseState) -> Node | None:
    skipBlanks(P.L)
    parts: list[Node] = []
    while c := peek(P.L):
        if c in {" ", "\t", "\n", "\r", "|", "&", ";", "(", ")"}:
            break
        if c in {"<", ">"}:
            if not (ps := parseProcessSub(P)):
                break
            parts.append(ps)
        elif c == '"':
            parts.append(parseDoubleQuoted(P))
        elif c == "'":
            parts.append(leaf(P, "raw_string", nextToken(P.L)))
        elif c == "$" and peek(P.L, 1) == "'":
            parts.append(leaf(P, "ansi_c_string", nextToken(P.L)))
        elif c == "$" and peek(P.L, 1) == '"':
            parts.append(_take(P, "$"))
            parts.append(parseDoubleQuoted(P))
        elif c == "$" and peek(P.L, 1) == "`":
            advance(P.L)
        elif c in {"$", "`"}:
            if c == "`" and P.inBacktick:
                break
            exp = parseDollarLike(P) if c == "$" else parseBacktick(P)
            if exp:
                parts.append(exp)
        elif c == "{":
            if be := tryParseBraceExpr(P):
                parts.append(be)
            elif peek(P.L, 1) in {";", "|", "&", "\n", "", ")", " ", "\t"}:
                parts.append(_take(P, "word"))
            else:
                parts.extend(tryParseBraceLikeCat(P) or [])
        elif c in {"}", "[", "]"}:
            parts.append(_take(P, "word"))
        else:
            frag = parseBareWord(P)
            if not frag:
                break
            # 首次编译发生在这里。先短路美元符会改变深层输入触发资源限制的边界。
            if (frag.type == "word" and re.fullmatch(r"-?(0x)?[0-9]+#", frag.text)
                    and peek(P.L) == "$" and peek(P.L, 1) in {"{", "("} and (exp := parseDollarLike(P))):
                frag = mk(P, "number", frag.startIndex, exp.endIndex, [exp])
            parts.append(frag)
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else _group(P, "concatenation", parts)


def parseBareWord(P: ParseState) -> Node | None:
    start = P.L.b
    text = _scan(P.L, _BARE_WORD)
    if not text:
        return None
    return mk(P, "number" if re.fullmatch(r"-?\d+", text, re.ASCII) else "word", start, P.L.b, [])


def tryParseBraceExpr(P: ParseState) -> Node | None:
    start = P.L.b
    text = _scan(P.L, _RANGE)
    if not text:
        return None
    dot = start + text.index(".")
    kind = "number" if isDigit(text[1]) else "word"
    return mk(P, "brace_expression", start, P.L.b, [
        mk(P, "{", start, start + 1, []), mk(P, kind, start + 1, dot, []),
        mk(P, "..", dot, dot + 2, []), mk(P, kind, dot + 2, P.L.b - 1, []),
        mk(P, "}", P.L.b - 1, P.L.b, [])])


def tryParseBraceLikeCat(P: ParseState) -> list[Node] | None:
    if peek(P.L) != "{":
        return None
    inner = [_take(P, "word")]
    while P.L.i < P.L.len:
        if peek(P.L) in {"[", "]"}:
            inner.append(_take(P, "word"))
            continue
        start = P.L.b
        text = _scan(P.L, _BRACE_PART)
        if not text:
            break
        inner.append(mk(P, "number" if _NUMBER.fullmatch(text) else "word", start, P.L.b, []))
    if peek(P.L) == "}":
        inner.append(_take(P, "word"))
    return inner


def _quotedContent(P: ParseState, parts: list[Node]) -> None:
    start, i = P.L.b, P.L.i
    if P.src[i] == "$":
        advance(P.L)
    else:
        _scan(P.L, _QUOTED_CONTENT, capture=False)
    if not re.fullmatch(r"[ \t]+", P.src[i:P.L.i]):
        parts.append(mk(P, "string_content", start, P.L.b, []))


def parseDoubleQuoted(P: ParseState) -> Node:
    parts = [_take(P, '"')]
    while P.L.i < P.L.len:
        c = peek(P.L)
        if c == '"':
            break
        if c not in {"\n", "`", "$"} or c == "$" and peek(P.L, 1) in {'"', ""}:
            _quotedContent(P, parts)
        elif c == "\n":
            advance(P.L)
        elif c == "$" and not (_startsExpansion(peek(P.L, 1)) or isDigit(peek(P.L, 1))):
            parts.append(_take(P, "$"))
        else:
            exp = parseBacktick(P) if c == "`" else parseDollarLike(P)
            if exp:
                parts.append(exp)
    parts.append(_close(P, '"'))
    return _group(P, "string", parts)


def parseDollarLike(P: ParseState) -> Node | None:
    c1 = peek(P.L, 1)
    if c1 == "(" and peek(P.L, 2) == "(" or c1 == "[":
        opener, closer = ("$((", "))") if c1 == "(" else ("$[", "]")
        openNode = _take(P, opener, len(opener))
        exprs = parseArithCommaList(P, closer)
        skipBlanks(P.L)
        return _group(P, "arithmetic_expansion", [openNode, *exprs, _close(P, closer)])
    if c1 == "(":
        openNode = _take(P, "$(", 2)
        body = parseStatements(P, ")")
        skipBlanks(P.L)
        if (len(body) == 1 and body[0].type == "redirected_statement" and len(body[0].children) == 1
                and body[0].children[0].type == "file_redirect"):
            body = body[0].children
        return _group(P, "command_substitution", [openNode, *body, _close(P, ")")])
    if c1 == "{":
        openNode = _take(P, "${", 2)
        inner = parseExpansionBody(P)
        return _group(P, "expansion", [openNode, *inner, _close(P, "}")])
    dollar = _take(P, "$")
    nc = peek(P.L)
    if nc in SPECIAL_VARS and not (nc == "_" and isIdentChar(peek(P.L, 1))):
        vn = _take(P, "special_variable_name")
    elif isDigit(nc):
        vn = _take(P, "variable_name")
    elif isIdentStart(nc):
        start = P.L.b
        _scan(P.L, _IDENT)
        vn = mk(P, "variable_name", start, P.L.b, [])
    else:
        return dollar
    return _group(P, "simple_expansion", [dollar, vn])


def parseBacktick(P: ParseState) -> Node | None:
    openNode = _take(P, "`")
    P.inBacktick += 1
    body = parseStatements(P, "`")
    P.inBacktick -= 1
    close = _close(P, "`")
    return _group(P, "command_substitution", [openNode, *body, close]) if body else None


def parseExpansionBody(P: ParseState) -> list[Node]:
    out: list[Node] = []
    skipBlanks(P.L)
    if _scan(P.L, _EMPTY_EXPANSION):
        return out
    if peek(P.L) == "#":
        out.append(_take(P, "#"))
    pc = peek(P.L)
    if pc in {"!", "=", "~"} and (isIdentStart(peek(P.L, 1)) or isDigit(peek(P.L, 1))):
        out.append(_take(P, pc))
    skipBlanks(P.L)
    s = P.L.b
    if _scan(P.L, _IDENT) or _scan(P.L, _DIGITS):
        out.append(mk(P, "variable_name", s, P.L.b, []))
    elif peek(P.L) in SPECIAL_VARS:
        out.append(_take(P, "special_variable_name"))
    if peek(P.L) == "[":
        varNode = out[-1] if out else None
        brOpenNode = _take(P, "[")
        idx = parseSubscriptIndexInline(P)
        skipBlanks(P.L)
        brCloseNode = _close(P, "]")
        if varNode:
            kids = [varNode, brOpenNode, idx, brCloseNode] if idx else [varNode, brOpenNode, brCloseNode]
            out[-1] = mk(P, "subscript", varNode.startIndex, P.L.b, kids)
    skipBlanks(P.L)
    tc = peek(P.L)
    if tc in {"*", "@"} and peek(P.L, 1) == "}":
        out.append(_take(P, tc))
        return out
    if tc == "@" and isIdentStart(peek(P.L, 1)):
        out.append(_take(P, "@"))
        _scan(P.L, _IDENT)
        return out
    c = peek(P.L)
    if c == ":":
        c1 = peek(P.L, 1)
        if c1 in {"\n", "}"}:
            advance(P.L)
            while peek(P.L) == "\n":
                advance(P.L)
            return out
        if c1 not in {"-", "=", "?", "+"}:
            for stop in (":}", "}"):
                skipBlanks(P.L)
                if peek(P.L) != ":":
                    break
                advance(P.L)
                skipBlanks(P.L)
                ns = P.L.b
                if peek(P.L) == "-" and isDigit(peek(P.L, 1)):
                    _scan(P.L, _NUMBER)
                    part: Node | None = mk(P, "number", ns, P.L.b, [])
                else:
                    part = parseArithExpr(P, stop)
                if part:
                    out.append(part)
            return out
    s = P.L.b
    op = _scan(P.L, _EXPANSION_OP)
    if not op:
        return out
    out.append(mk(P, op, s, P.L.b, []))
    if op in {"/", "//"}:
        ac = peek(P.L)
        if ac in {"#", "%"}:
            out.append(_take(P, ac))
        if peek(P.L) == '"':
            out.append(parseDoubleQuoted(P))
        regex = parseExpansionRest(P, "regex", True)
        if regex:
            out.append(regex)
        if peek(P.L) == "/":
            out.append(_take(P, "/"))
            repl = parseExpansionRest(P, "replword", False)
            if repl:
                if repl.type == "concatenation" and len(repl.children) == 2 and repl.children[0].type == "command_substitution":
                    out.extend(repl.children)
                else:
                    out.append(repl)
    elif op in {"#", "##", "%", "%%"}:
        out.extend(parseExpansionRegexSegmented(P))
    else:
        kind = "regex" if op[0] in {"^", ","} else "word"
        if rest := parseExpansionRest(P, kind, False):
            out.append(rest)
    return out


def parseExpansionRest(P: ParseState, nodeType: str, stopAtSlash: bool) -> Node | None:
    start = P.L.b
    if nodeType == "word" and peek(P.L) == "(":
        elems = [_take(P, "(")]
        while P.L.i < P.L.len:
            skipBlanks(P.L)
            ws = P.L.b
            if not _scan(P.L, _ARRAY_WORD):
                break
            elems.append(mk(P, "word", ws, P.L.b, []))
        if peek(P.L) == ")":
            elems.append(_take(P, ")"))
        while peek(P.L) == "\n":
            advance(P.L)
        return mk(P, "array", start, P.L.b, elems)
    # 替换式的模式按整体读取，替换文本和默认值保留独立的展开节点。
    regex = nodeType == "regex"
    parts: list[Node] = []
    segStart, braceDepth = P.L.b, 0
    while P.L.i < P.L.len:
        c, c1 = peek(P.L), peek(P.L, 1)
        if c == "\n" or braceDepth == 0 and (c == "}" or stopAtSlash and c == "/"):
            break
        if c == "\\" and c1:
            advance(P.L, 2)
            continue
        if regex:
            if c in {'"', "'"}:
                _skipQuoted(P.L, True)
                continue
            if c == "$" and c1 in {"{", "("}:
                _skipNested(P.L, c1)
                continue
        elif (c in {'"', "'", "`"} or c in {"<", ">"} and c1 == "("
              or c == "$" and (c1 in {"{", "(", "[", "'"} or isIdentChar(c1) or c1 in SPECIAL_VARS)):
            if P.L.b > segStart:
                parts.append(mk(P, "word", segStart, P.L.b, []))
            if c in {'"', "'"}:
                parts.append(_quoted(P))
            elif c == "$" and c1 == "'":
                parts.append(leaf(P, "ansi_c_string", nextToken(P.L)))
            else:
                sub = parseBacktick(P) if c == "`" else parseDollarLike(P) if c == "$" else parseProcessSub(P)
                if sub:
                    parts.append(sub)
            segStart = P.L.b
            continue
        braceDepth += 1 if c == "{" else -1 if c == "}" and braceDepth > 0 else 0
        advance(P.L)
    if P.L.b > segStart:
        parts.append(mk(P, "regex" if regex else "word", segStart, P.L.b, []))
    while peek(P.L) == "\n":
        advance(P.L)
    if len(parts) > 1 and parts[0].type == "word" and re.fullmatch(r"[ \t]+", parts[0].text):
        parts.pop(0)
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else _group(P, "concatenation", parts)


def _quoted(P: ParseState) -> Node:
    return parseDoubleQuoted(P) if peek(P.L) == '"' else leaf(P, "raw_string", nextToken(P.L))


def _skipNested(L: Lexer, opener: str) -> None:
    """按原文跳过嵌套的下标或展开，不把内部字符当作本层分隔符。"""
    closer = "]" if opener == "[" else "}" if opener == "{" else ")"
    advance(L, 1 if opener == "[" else 2)
    depth = 1
    while L.i < L.len and depth:
        c = peek(L)
        depth += 1 if c == opener else -1 if c == closer else 0
        advance(L)


def parseExpansionRegexSegmented(P: ParseState) -> list[Node]:
    return _patternParts(P, expansion=True)


def _patternParts(P: ParseState, *, expansion: bool) -> list[Node]:
    stops = {"}", "\n"} if expansion else {")", "|", " ", "\t", "\n"}
    parts: list[Node] = []
    while P.L.i < P.L.len and peek(P.L) not in stops:
        if peek(P.L) in {'"', "'"}:
            parts.append(_quoted(P))
            continue
        start, i = P.L.b, P.L.i
        while P.L.i < P.L.len:
            c = peek(P.L)
            if c in stops or c in {'"', "'"}:
                break
            if c == "\\" and P.L.i + 1 < P.L.len:
                advance(P.L, 2)
            elif expansion and c == "$" and peek(P.L, 1) in {"{", "("}:
                _skipNested(P.L, peek(P.L, 1))
            else:
                advance(P.L)
        kind = "regex" if expansion else "extglob_pattern" if re.search(r"[*?]", P.src[i:P.L.i]) else "word"
        parts.append(mk(P, kind, start, P.L.b, []))
    if expansion:
        while peek(P.L) == "\n":
            advance(P.L)
    return parts


def _match(L: Lexer, kind: str, choices: tuple[str, ...], ctx: str = "cmd") -> Token | None:
    """只在类型和值同时匹配时消耗输入，否则退回空白之前。"""
    mark = saveLex(L)
    token = nextToken(L, ctx)
    if token.type == kind and token.value in choices:
        return token
    restoreLex(L, mark)
    return None


def consumeKeyword(P: ParseState, name: str, kids: list[Node]) -> None:
    skipNewlines(P)
    if t := _match(P.L, "WORD", (name,)):
        kids.append(leaf(P, name, t))


def parseIf(P: ParseState, ifTok: Token) -> Node:
    kids = [leaf(P, "if", ifTok), *parseStatements(P, None)]
    consumeKeyword(P, "then", kids)
    kids.extend(parseStatements(P, None))
    while t := _match(P.L, "WORD", ("elif", "else")):
        clause = [leaf(P, t.value, t), *parseStatements(P, None)]
        if t.value == "elif":
            consumeKeyword(P, "then", clause)
            clause.extend(parseStatements(P, None))
        kids.append(_group(P, t.value + "_clause", clause))
    consumeKeyword(P, "fi", kids)
    return _group(P, "if_statement", kids)


def parseWhile(P: ParseState, kwTok: Token) -> Node:
    kids = [leaf(P, kwTok.value, kwTok), *parseStatements(P, None)]
    if body := parseDoGroup(P):
        kids.append(body)
    return _group(P, "while_statement", kids)


def parseFor(P: ParseState, forTok: Token) -> Node:
    forKw = leaf(P, forTok.value, forTok)
    skipBlanks(P.L)
    cStyle = forTok.value == "for" and P.src.startswith("((", P.L.i)
    if cStyle:
        kids = [forKw, _take(P, "((", 2)]
        for k in range(3):
            skipBlanks(P.L)
            kids.extend(parseArithCommaList(P, ";" if k < 2 else "))", "assign"))
            if k < 2 and peek(P.L) == ";":
                kids.append(_take(P, ";"))
        skipBlanks(P.L)
        if peek(P.L) == ")" and peek(P.L, 1) == ")":
            kids.append(_take(P, "))", 2))
    else:
        kids = [forKw, leaf(P, "variable_name", nextToken(P.L))]
        skipBlanks(P.L)
        if inTok := _match(P.L, "WORD", ("in",), "arg"):
            kids.append(leaf(P, "in", inTok))
            while w := parseWord(P):
                kids.append(w)
    save = saveLex(P.L)
    sep = nextToken(P.L, "cmd")
    if sep.type == "OP" and sep.value == ";":
        kids.append(leaf(P, ";", sep))
    elif sep.type != "NEWLINE":
        restoreLex(P.L, save)
    if dg := parseDoGroup(P):
        kids.append(dg)
    elif cStyle:
        skipNewlines(P)
        skipBlanks(P.L)
        if peek(P.L) == "{":
            brace = _take(P, "{")
            body = parseStatements(P, "}")
            kids.append(_group(P, "compound_statement", [brace, *body, _close(P, "}")]))
    return _group(P, "c_style_for_statement" if cStyle else "for_statement", kids)


def parseDoGroup(P: ParseState) -> Node | None:
    skipNewlines(P)
    if not (doTok := _match(P.L, "WORD", ("do",))):
        return None
    kids = [leaf(P, "do", doTok), *parseStatements(P, None)]
    consumeKeyword(P, "done", kids)
    return _group(P, "do_group", kids)


def parseCase(P: ParseState, caseTok: Token) -> Node:
    caseKw = leaf(P, "case", caseTok)
    kids = [caseKw]
    skipBlanks(P.L)
    if word := parseWord(P):
        kids.append(word)
    skipBlanks(P.L)
    consumeKeyword(P, "in", kids)
    skipNewlines(P)
    while True:
        skipBlanks(P.L)
        skipNewlines(P)
        save = saveLex(P.L)
        t = nextToken(P.L, "arg")
        if t.type == "WORD" and t.value == "esac":
            kids.append(leaf(P, "esac", t))
            break
        if t.type == "EOF":
            break
        restoreLex(P.L, save)
        if not (item := parseCaseItem(P)):
            break
        kids.append(item)
    return _group(P, "case_statement", kids)


def parseCaseItem(P: ParseState) -> Node | None:
    skipBlanks(P.L)
    start = P.L.b
    kids: list[Node] = []
    if peek(P.L) == "(":
        kids.append(_take(P, "("))
    isFirstAlt = True
    while True:
        skipBlanks(P.L)
        if peek(P.L) in {")", ""}:
            break
        pats = parseCasePattern(P)
        if not pats:
            break
        if not isFirstAlt and len(pats) > 1:
            rewritten = [mk(P, "word", p.startIndex, p.endIndex, []) if p.type == "extglob_pattern" else p for p in pats]
            kids.append(_group(P, "concatenation", rewritten))
        else:
            kids.extend(pats)
        isFirstAlt = False
        skipBlanks(P.L)
        # 模式间的反斜杠续行由每轮的 skipBlanks 一并处理。
        if peek(P.L) != "|":
            break
        kids.append(_take(P, "|"))
    if peek(P.L) == ")":
        kids.append(_take(P, ")"))
    body = parseStatements(P, None)
    kids.extend(body)
    if term := _match(P.L, "OP", (";;", ";&", ";;&")):
        kids.append(leaf(P, term.value, term))
    if not kids:
        return None
    if not body:
        for i, node in enumerate(kids):
            if node.type == "extglob_pattern":
                text = sliceBytes(P, node.startIndex, node.endIndex)
                if re.match(r"^[-+?*@!][a-zA-Z]", text) and not re.search(r"[*?(]", text):
                    kids[i] = mk(P, "word", node.startIndex, node.endIndex, [])
    return mk(P, "case_item", start, kids[-1].endIndex, kids)


def parseCasePattern(P: ParseState) -> list[Node]:
    skipBlanks(P.L)
    save = saveLex(P.L)
    start, startI, parenDepth = P.L.b, P.L.i, 0
    hasDollar = hasBracketOutsideParen = hasQuote = False
    while P.L.i < P.L.len:
        c = peek(P.L)
        if c == "\\" and P.L.i + 1 < P.L.len:
            advance(P.L, 2)
            continue
        if c in {'"', "'"}:
            hasQuote = True
            _skipQuoted(P.L, True)
            continue
        if c == "\n" or parenDepth == 0 and c in {")", "|", " ", "\t"}:
            break
        if parenDepth == 0:
            hasDollar |= c == "$"
            hasBracketOutsideParen |= c == "["
        parenDepth += 1 if c == "(" else -1 if c == ")" else 0
        advance(P.L)
    if P.L.b == start:
        return []
    text = P.src[startI:P.L.i]
    hasExtglobParen = bool(re.search(r"[*?+@!]\(", text))
    if hasQuote and not hasExtglobParen:
        restoreLex(P.L, save)
        return parseCasePatternSegmented(P)
    if not hasExtglobParen and (hasDollar or hasBracketOutsideParen):
        restoreLex(P.L, save)
        w = parseWord(P)
        return [w] if w else []
    typ = "extglob_pattern" if hasExtglobParen or re.search(r"[*?]|^[-+?*@!][a-zA-Z]", text) else "word"
    return [mk(P, typ, start, P.L.b, [])]


def parseCasePatternSegmented(P: ParseState) -> list[Node]:
    return _patternParts(P, expansion=False)


def parseFunction(P: ParseState, fnTok: Token) -> Node:
    kids = [leaf(P, "function", fnTok), leaf(P, "word", nextToken(P.L))]
    skipBlanks(P.L)
    _functionArgs(P, kids)
    return _functionDefinition(P, kids, parseCommand(P))


def _functionArgs(P: ParseState, kids: list[Node]) -> None:
    if P.src.startswith("()", P.L.i):
        kids.append(leaf(P, "(", nextToken(P.L, "cmd")))
        kids.append(leaf(P, ")", nextToken(P.L, "cmd")))
    skipBlanks(P.L)
    skipNewlines(P)


def _functionDefinition(P: ParseState, kids: list[Node], body: Node | None) -> Node:
    if (body and body.type == "redirected_statement" and len(body.children) >= 2
            and body.children[0].type == "compound_statement"):
        kids.extend(body.children)
    elif body:
        kids.append(body)
    return _group(P, "function_definition", kids)


def parseDeclaration(P: ParseState, kwTok: Token) -> Node:
    unset = kwTok.value in {"unset", "unsetenv"}
    kw = leaf(P, "unset" if unset else kwTok.value, kwTok)
    kids = [kw]
    while True:
        skipBlanks(P.L)
        c = peek(P.L)
        if c in {"", "\n", ";", "&", "|", ")", "<", ">"}:
            break
        if not unset and (assignment := tryParseAssignment(P)):
            kids.append(assignment)
        elif unset or c in {'"', "'", "$"}:
            if not (arg := parseWord(P)):
                break
            if unset and arg.type == "word" and not arg.text.startswith("-"):
                arg = mk(P, "variable_name", arg.startIndex, arg.endIndex, [])
            kids.append(arg)
        else:
            save = saveLex(P.L)
            tok = nextToken(P.L)
            if tok.type not in {"WORD", "NUMBER"}:
                restoreLex(P.L, save)
                break
            typ = "variable_name" if isIdentStart(tok.value[:1]) else "word"
            kids.append(mk(P, typ, tok.start, tok.end, []))
    kind = "unset_command" if unset else "declaration_command"
    return _group(P, kind, kids)


def parseTestExpr(P: ParseState, closer: str) -> Node | None:
    return _testChain(P, closer, "||")


def _testChain(P: ParseState, closer: str, operator: str) -> Node | None:
    left = _testChain(P, closer, "&&") if operator == "||" else parseTestUnary(P, closer)
    while left:
        skipBlanks(P.L)
        if not P.src.startswith(operator, P.L.i):
            break
        save = saveLex(P.L)
        op = _take(P, operator, 2)
        right = _testChain(P, closer, "&&") if operator == "||" else parseTestUnary(P, closer)
        if not right:
            # 缺右值时，原语法只回退 OR。
            if operator == "||":
                restoreLex(P.L, save)
            break
        left = _group(P, "binary_expression", [left, op, right])
    return left


def parseTestUnary(P: ParseState, closer: str) -> Node | None:
    skipBlanks(P.L)
    if peek(P.L) != "(":
        return parseTestBinary(P, closer)
    openNode = _take(P, "(")
    inner = _testChain(P, closer, "||")
    skipBlanks(P.L)
    close = _close(P, ")")
    return _group(P, "parenthesized_expression", [openNode, inner, close] if inner else [openNode, close])


_TEST_FLAG = re.compile("-" + _IDENT.pattern)
_TEST_BINARY = re.compile(r"==|!=|=~|=|<(?!<)|>(?!>)")


def parseTestNegatablePrimary(P: ParseState, closer: str) -> Node | None:
    skipBlanks(P.L)
    c = peek(P.L)
    if c == "!":
        bang = _take(P, "!")
        inner = parseTestNegatablePrimary(P, closer)
        return _group(P, "unary_expression", [bang, inner]) if inner else bang
    start = P.L.b
    if c == "-" and _scan(P.L, _TEST_FLAG):
        op = mk(P, "test_operator", start, P.L.b, [])
        skipBlanks(P.L)
        arg = parseTestPrimary(P, closer)
        return _group(P, "unary_expression", [op, arg]) if arg else op
    return parseTestPrimary(P, closer)


def parseTestBinary(P: ParseState, closer: str) -> Node | None:
    skipBlanks(P.L)
    left = parseTestNegatablePrimary(P, closer)
    if not left:
        return None
    skipBlanks(P.L)
    start = P.L.b
    kind = _scan(P.L, _TEST_BINARY)
    if not kind:
        if not _scan(P.L, _TEST_FLAG):
            return left
        kind = "test_operator"
    op = mk(P, kind, start, P.L.b, [])
    skipBlanks(P.L)
    if closer == "]]" and op.type in {"==", "!="}:
        parts = parseTestExtglobRhs(P)
        return _group(P, "binary_expression", [left, op, *parts]) if parts else left
    right = None
    if closer == "]]" and op.type in {"=", "=~"}:
        if op.type == "=~" and peek(P.L) in {'"', "'"}:
            save = saveLex(P.L)
            quoted = _quoted(P)
            if _TEST_QUOTE_END.match(P.src, P.L.i):
                right = quoted
            else:
                restoreLex(P.L, save)
        if not right:
            right = parseTestRegexRhs(P)
    else:
        right = parseTestPrimary(P, closer)
    return _group(P, "binary_expression", [left, op, right]) if right else left


_TEST_QUOTE_END = re.compile(r"[ \t]*(?:\]\]|&&|\|\||\n|\Z)")


def parseTestRegexRhs(P: ParseState) -> Node | None:
    parts = _testRhs(P, regex=True)
    return parts[0] if parts else None


def parseTestExtglobRhs(P: ParseState) -> list[Node]:
    return _testRhs(P, regex=False)


def _testRhs(P: ParseState, *, regex: bool) -> list[Node]:
    skipBlanks(P.L)
    parts: list[Node] = []
    segStart, segStartI = P.L.b, P.L.i
    parenDepth = bracketDepth = 0

    def flushSeg() -> None:
        if P.L.i > segStartI:
            kind = "regex" if regex else "number" if _DIGITS.fullmatch(P.src, segStartI, P.L.i) else "extglob_pattern"
            parts.append(mk(P, kind, segStart, P.L.b, []))

    while P.L.i < P.L.len:
        c = peek(P.L)
        if c == "\\" and P.L.i + 1 < P.L.len:
            advance(P.L, 2)
            continue
        if c == "\n":
            break
        if not parenDepth and not bracketDepth:
            if P.src.startswith("]]", P.L.i):
                break
            if c in {" ", "\t"}:
                save = saveLex(P.L)
                while peek(P.L) in {" ", "\t"}:
                    advance(P.L)
                if P.src.startswith(("]]", "&&", "||"), P.L.i):
                    restoreLex(P.L, save)
                    break
                continue
        if regex:
            bracketDepth += 1 if c == "[" else -1 if c == "]" and bracketDepth else 0
        elif c in {'"', "'"} or c == "$" and _startsExpansion(peek(P.L, 1)):
            flushSeg()
            part = parseDollarLike(P) if c == "$" else _quoted(P)
            if part:
                parts.append(part)
            segStart, segStartI = P.L.b, P.L.i
            continue
        parenDepth += 1 if c == "(" else -1 if c == ")" and parenDepth else 0
        advance(P.L)
    flushSeg()
    return parts


def parseTestPrimary(P: ParseState, closer: str) -> Node | None:
    skipBlanks(P.L)
    return None if P.src.startswith(closer, P.L.i) else parseWord(P)


ARITH_PREC = {
    "=": 2, "+=": 2, "-=": 2, "*=": 2, "/=": 2, "%=": 2, "<<=": 2, ">>=": 2,
    "&=": 2, "^=": 2, "|=": 2, "||": 4, "&&": 5, "|": 6, "^": 7, "&": 8,
    "==": 9, "!=": 9, "<": 10, ">": 10, "<=": 10, ">=": 10, "<<": 11, ">>": 11,
    "+": 12, "-": 12, "*": 13, "/": 13, "%": 13, "**": 14,
}
ARITH_RIGHT_ASSOC = {"=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "^=", "|=", "**"}


def parseArithExpr(P: ParseState, stop: str, mode: str = "var") -> Node | None:
    return parseArithTernary(P, stop, mode)


def parseArithCommaList(P: ParseState, stop: str, mode: str = "var") -> list[Node]:
    out: list[Node] = []
    while True:
        if e := parseArithTernary(P, stop, mode):
            out.append(e)
        skipBlanks(P.L)
        if peek(P.L) != ",":
            break
        advance(P.L)
    return out


def parseArithTernary(P: ParseState, stop: str, mode: str) -> Node | None:
    cond = parseArithBinary(P, stop, 0, mode)
    if not cond:
        return None
    skipBlanks(P.L)
    if peek(P.L) != "?":
        return cond
    q = _take(P, "?")
    t = parseArithBinary(P, ":", 0, mode)
    skipBlanks(P.L)
    colon = _close(P, ":")
    f = parseArithTernary(P, stop, mode)
    kids = [node for node in (cond, q, t, colon, f) if node is not None]
    return _group(P, "ternary_expression", kids)


def scanArithOp(P: ParseState) -> tuple[str, int] | None:
    # 词法和优先级共用同一运算符表，最长三字符。前后缀自增、自减不拆成二元符号。
    text = P.src[P.L.i:P.L.i + 3]
    if text.startswith(("++", "--")):
        return None
    for width in (3, 2, 1):
        op = text[:width]
        if op in ARITH_PREC:
            return op, len(op)
    return None


def parseArithBinary(P: ParseState, stop: str, minPrec: int, mode: str) -> Node | None:
    left = parseArithUnary(P, stop, mode)
    if not left:
        return None
    while True:
        skipBlanks(P.L)
        if isArithStop(P, stop) or not (info := scanArithOp(P)):
            break
        opText, opLen = info
        prec = ARITH_PREC[opText]
        if prec < minPrec:
            break
        op = _take(P, opText, opLen)
        right = parseArithBinary(P, stop, prec if opText in ARITH_RIGHT_ASSOC else prec + 1, mode)
        if not right:
            break
        left = _group(P, "binary_expression", [left, op, right])
    return left


def parseArithUnary(P: ParseState, stop: str, mode: str) -> Node | None:
    skipBlanks(P.L)
    if isArithStop(P, stop):
        return None
    c, c1 = peek(P.L), peek(P.L, 1)
    if c not in {"-", "+", "!", "~"}:
        return parseArithPostfix(P, stop, mode)
    if mode != "var" and c == "-" and isDigit(c1):
        start = P.L.b
        _scan(P.L, _NUMBER)
        return mk(P, "number", start, P.L.b, [])
    operator = c + c1 if c + c1 in {"++", "--"} else c
    op = _take(P, operator, len(operator))
    inner = parseArithUnary(P, stop, mode)
    return _group(P, "unary_expression", [op, inner]) if inner else op


def parseArithPostfix(P: ParseState, stop: str, mode: str) -> Node | None:
    prim = parseArithPrimary(P, stop, mode)
    if not prim:
        return None
    c, c1 = peek(P.L), peek(P.L, 1)
    if c + c1 in {"++", "--"}:
        op = _take(P, c + c1, 2)
        return _group(P, "postfix_expression", [prim, op])
    return prim


def parseArithPrimary(P: ParseState, stop: str, mode: str) -> Node | None:
    skipBlanks(P.L)
    if isArithStop(P, stop):
        return None
    c = peek(P.L)
    if c == "(":
        openNode = _take(P, "(")
        inners = parseArithCommaList(P, ")", mode)
        skipBlanks(P.L)
        close = _close(P, ")")
        return _group(P, "parenthesized_expression", [openNode, *inners, close])
    if c == '"':
        return parseDoubleQuoted(P)
    if c == "$":
        return parseDollarLike(P)
    if isDigit(c):
        s = P.L.b
        _scan(P.L, _ARITH_NUMBER)
        return mk(P, "number", s, P.L.b, [])
    if isIdentStart(c):
        s = P.L.b
        _scan(P.L, _IDENT)
        nc = peek(P.L)
        if mode == "assign":
            skipBlanks(P.L)
            if peek(P.L) == "=" and peek(P.L, 1) != "=":
                vn = mk(P, "variable_name", s, P.L.b, [])
                eq = _take(P, "=")
                val = parseArithTernary(P, stop, mode)
                return mk(P, "variable_assignment", s, val.endIndex if val else eq.endIndex,
                          [vn, eq, val] if val else [vn, eq])
        if nc == "[":
            vn = mk(P, "variable_name", s, P.L.b, [])
            brOpen = _take(P, "[")
            idx = parseArithTernary(P, "]", "var") or parseDollarLike(P)
            skipBlanks(P.L)
            brClose = _close(P, "]")
            return mk(P, "subscript", s, brClose.endIndex,
                      [vn, brOpen, idx, brClose] if idx else [vn, brOpen, brClose])
        return mk(P, "variable_name" if mode == "var" else "word", s, P.L.b, [])
    return None


def isArithStop(P: ParseState, stop: str) -> bool:
    c = peek(P.L)
    if stop in {"))", ")", ";", ":", "]", "}"}:
        return P.src.startswith(stop, P.L.i)
    if stop == ":}":
        return c in {":", "}"}
    return c in {"", "\n"}
