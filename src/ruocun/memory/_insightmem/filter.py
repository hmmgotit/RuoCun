# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Deterministic whole-message process rules for assistant messages.

A message is dropped from the selectable candidates only when every clause is a
process narration with no concrete finding. Anything uncertain is retained, and
raw source text is never changed or deleted.
"""

import re

from .parse import PROTECT, TRANSITION

# --- phrase rules ---

INTRO = r"(?:(?:ok(?:ay)?|good|great|alright|right)[,.!]\s*)?(?:(?:now|next|first|then|finally),?\s*)?(?:let me|let's|i will|i'll|i need to)\s+(?:(?:also|now|first|just|quickly|carefully)\s+){0,3}"
TARGET = r"(?:`[\w./\\:-]+(?:\(\))?`|[A-Za-z_][\w./\\-]*(?:\(\))?)"
OBJECT = r"(?:(?:the|a|an|this|that)\s+)?(?:(?:relevant|related|existing|current|remaining|correct|right|source|test|actual|changed|updated|final|complete|full|entire|new|rest of the|rest of|different)\s+){0,4}(?:codebase|repository|repo|project|implementation|code|source|files?|tests?|test suite|test file|source files|code files|method|function|class|module|diff|changes?|fix|edit|result|imports?|dependencies|directory|structure|context|definition|usage|callers?|logs?)"
OBJ = rf"(?:{OBJECT}|{TARGET})(?:\s+(?:of|in|for|around)\s+(?:{OBJECT}|{TARGET}))?"
END = r"[.!:]?"
# The English action rules have the same introduction and punctuation.
# Compile the shared prefix once without changing whole-message matching.
ACTIONS = (
    rf"(?:read|inspect|examine|review|explore|look at|check|search for|find|locate)\s+{OBJ}(?:\s+(?:first|now|again|in detail))?",
    r"(?:explore|inspect|examine|review|read|look at)\s+(?:the )?(?:codebase|repository|repo|project|relevant files|code|implementation)(?: structure)?\s+to\s+(?:understand|find|locate|identify)\s+(?:the )?(?:structure|current implementation|relevant (?:code|source|files|code files|source files)|issue|problem)(?: first)?",
    r"verify\s+(?:(?:the |all )?(?:final |complete )?(?:state of )?(?:the |all |my )?(?:changes?|changed files|fix|edit|diff|result|function|changed area))(?:\s+(?:looks? correct|is correct|works|by reading (?:it|the relevant section|the file)))?",
    r"do\s+(?:a )?(?:final |complete )?review\s+of\s+(?:(?:all )?the |all )?(?:changes|fix|diff|changed files)",
    r"(?:run|re-run|rerun|try running|execute)\s+(?:(?:the|all|some)\s+)?(?:(?:existing|new|relevant|related|full|complete|broader|unit|regression|specific)\s+){0,3}(?:tests?|test suite)(?:\s+(?:again|now|together))?(?:\s+(?:to verify (?:the (?:fix|changes)|everything works|the fix works)|to make sure (?:everything (?:works|passes)|nothing is broken)))?",
    r"(?:test|try)\s+again",
    r"(?:provide|write|give|prepare)\s+(?:a |the )?summary(?:\s+of\s+(?:the (?:changes(?: made)?|fix)|what was (?:done|implemented)))?",
    r"(?:use|try)\s+(?:Bash(?: with)? grep|Bash to grep|Bash|grep|Django\x27s test runner|the test runner|pytest|tox)(?:\s+(?:for this|instead))?",
    r"understand\s+(?:the )?(?:issue|problem|codebase|structure)",
    r"summarize(?: what was (?:done|implemented)| the (?:changes|fix))?",
    r"explore (?:the )?(?:codebase|repository|project|repo) structure(?: first)?",
    r"verify (?:the )?(?:final state of (?:the )?files?|both changes|changes)(?: (?:looks? correct|are correct))?",
    r"verify (?:the )?(?:fix|changes) by running (?:the )?(?:relevant |existing |new )?tests",
    r"(?:start implementing|implement (?:the )?(?:fix|changes))(?: now)?",
    r"(?:mark (?:the )?task as complet(?:e|ed)|update (?:the )?task tracking)",
    r"(?:find (?:the )?right (?:Python/pytest|python|Python|pytest)(?: (?:interpreter|executable))?(?: to use)?|find (?:the )?right way to run tests|check how to run tests in this environment|try (?:using |with )?Django\x27s test runner instead)",
)
RULES_V1 = (
    re.compile(r"\s*"),
    re.compile(r"(?:ok(?:ay)?|great|good|done|understood|sure|thanks|thank you|all done|all set|looks? good)" + END, re.I),
    re.compile(INTRO + "(?:" + "|".join(ACTIONS) + ")" + END, re.I),
    re.compile(r"(?:现在|接下来|首先|然后)?(?:我来|让我|我会)?(?:查看|检查|阅读|浏览)(?:一下)?(?:相关)?(?:代码|文件|实现|测试|项目结构)[。！!：:]?"),
)
STATUS_PREFIX = re.compile(
    r"(?:The (?:fix|implementation|task) is complete(?: and verified)?)[.!]\s+", re.I
)
# Negative information and concrete relationships always override generic matches.
PROTECT_V1 = re.compile(
    r"```|\n\s*(?:[-*]|\d+[.)])\s|(?:==|!=|<=|>=|:=|=>|->)|\b(?:because|since|but|however|although|unless|except|if|whether|when|while|therefore|means|returns?|raises?|produces?|must|should|cannot|error|failed|failure|regression|None|True|False|null|zero|empty)\b|因为|但是|除非|如果|报错|失败|根因|返回|必须|不能",
    re.I,
)


def _phrase_low_information(text: str) -> bool:
    if not isinstance(text, str):
        return False
    bare = text.strip()
    if bare.startswith(("[tool_use", "[tool_result]")):
        return False
    bare = bare.removeprefix("[thinking]").strip()
    if len(bare) > 360 or PROTECT_V1.search(bare):
        return False
    for pattern in RULES_V1:
        if pattern.fullmatch(bare):
            return True
    prefix = STATUS_PREFIX.match(bare)
    return prefix is not None and _phrase_low_information(bare[prefix.end():])


# --- compositional grammar ---
MAX_CHARS = 2000
MAX_CLAUSES = 10
# A target may name files/functions; a target alone is not an observed finding.
_READ_ACTION = r"look\s+(?:at|for|into)|search(?:\s+for)?|re-?read|read|inspect|examine|explore|review|check|verify|find|locate|see|get"
ACTION = r"(?:" + _READ_ACTION + r"|run|re-run|rerun|execute|try|use|provide|give|write|prepare|summarize|mark|update|implement|start|modify|edit|fix|change|apply|restore|create|add)"
_LEAD = r"^(?:(?:ok(?:ay)?|good|great|alright|right)[,!]\s*)?(?:(?:now|next|first|then|finally|also),?\s*)?"
_INTENTION = r"(?:let me|let's|i will|i'll|i need to|i want to|we need to)"
PREFIX = re.compile(_LEAD + "(?:" + _INTENTION
                    + r"\s+)?(?:(?:also|now|first|just|quickly|carefully|further|again)\s+){0,4}(?=" + ACTION + r"\b)", re.I)
READ = re.compile(r"^(?:" + _READ_ACTION + r")\s+(.+)$", re.I)
TEST = re.compile(r"^(?:run|re-run|rerun|execute|try running)\s+(.+)$", re.I)
# Explicit proposition/condition signals are retained, including within a plan.
FACT = re.compile(
    r"\b(?:because|since|therefore|however|although|unless|except|if|whether|when|while|but|returns?|raises?|produces?|preserves?|requires?|causes?|supports?|handles?|contains?|implements?|accepts?|rejects?|omits?|allows?|prevents?|changes?\s+from|must|should|cannot|can\x27t|won\x27t|None|True|False|null|zero|empty|is|are|was|were|has|have|can|may|might|found|observed|discovered|shows?|seems?|appears?|expects?|needs?|failed|fails?|passed|passes|fixed|removed|added)\b|因为|但是|除非|如果|报错|失败|根因|返回|必须|不能",
    re.I,
)
# Purpose clauses are accepted only from a generic, bounded verification vocabulary.
GOAL = re.compile(
    r"(?:understand (?:the )?(?:issue|problem|code|codebase|structure|current (?:state|implementation)|(?:existing|current|full) implementation|full (?:context|construction logic)|standard pattern|available tests)|(?:find|locate|identify) (?:the )?(?:relevant (?:files|code|method|source files)|(?:right|correct) (?:method|files|code)(?: to patch)?|code to (?:change|patch))|(?:verify|confirm|check|ensure|make sure)(?: that)? (?:(?:everything|it|they|the tests) (?:works|work|passes|pass)|(?:the )?(?:fix|changes|edit)(?: (?:is|are))? (?:correct|works|work|looks correct|look correct)|nothing (?:is )?broken|the (?:fix|changes)|they pass)|see (?:(?:the )?current state|what happens|if (?:they|it|the tests) pass))",
    re.I,
)
NARRATION_TARGET = re.compile(r"[\w\s`./\\:()'\"\-,]+", re.UNICODE)
CODE = re.compile(
    r"(?<!\w)\d+(?!\w)|```|\[tool_(?:use|result)\b|(?:==|!=|<=|>=|:=|=>|->)|[{}]|\n\s*(?:[-*]|\d+[.)])\s|\b(?:def|class|assert|return|raise|import|from)\s+\w",
    re.I,
)
ACK = re.compile(
    r"(?:ok(?:ay)?|good|great|alright|right|understood|sure|thanks|thank you)", re.I
)
GENERIC = re.compile(
    r"(?:(?:provide|give|write|prepare) (?:a |the )?summary(?: of (?:all )?(?:the )?(?:changes(?: made)?|fix|what was (?:done|implemented)))?|summarize(?: (?:the )?changes(?: made)?| what was (?:done|implemented))?|(?:implement|start implementing)(?: (?:the )?(?:fix|changes))?(?: now| first)?|(?:mark (?:the )?task (?:as )?completed?|update (?:the )?task (?:status|tracking|list)))",
    re.I,
)

EDIT_TARGET = r"(?:(?:the|a|an|this|that|another|second|first|next)\s+)?(?:(?:remaining|relevant|existing|current|new|proper|comprehensive|actual|changed|final|first|second|next)\s+){0,3}(?:fix(?:es)?|changes?|code|implementation|imports?|tests?|test cases|test file|tasks?|task list|location|(?:method|function|class|property|docstring|test file)\s+(?:`[\w.]+(?:\(\))?`|[A-Za-z_]\w*(?:\(\))?)|`[\w./]+(?:\(\))?`(?: (?:class|method|function|property|docstring))?)"
EDIT = re.compile(
    r"(?:update|modify|edit|fix|change|apply|restore|create|write|add)\s+("
    + EDIT_TARGET
    + r")(?:\s+(?:in|for)\s+(?:`[\w./]+`|[A-Z][A-Za-z0-9_]+))?(?:\s+(?:first|now))?",
    re.I,
)
INTENT = re.compile(_LEAD + _INTENTION + r"\b|^(?:now|next|first|then|finally),?\s+", re.I)
_NEXT_ACTION = (r"\s*(?:,?\s+and\s+(?:then\s+)?|,?\s+then\s+)(?=(?:(?:let me|i will|i\x27ll)\s+)?"
                + ACTION + r"\b)")
_TEST_TARGET = r"(?:(?:the|all|a|some|another)\s+)?(?:(?:existing|new|relevant|related|full|complete|broader|unit|regression|specific|manual|proper|remaining)\s+)*(?:[\w`./:-]+\s+){0,4}(?:tests?|test suite|test suites|test file)(?: (?:again|now|together|one more time))?"
_PAST_LOOKUP = r"(?:The )?(?:file|source|code|module)(?: [\w./-]+)? (?:was )?(?:examined|inspected|read|reviewed|located)[.!]?"


def _clauses(bare: str) -> list[str]:
    # Protect punctuation inside identifier quotes so foo.py / foo() remain a target.
    quotes: list[str] = []

    def mask(m: re.Match[str]) -> str:
        quotes.append(m.group())
        return "QUOTEDTOKEN" + str(len(quotes) - 1)

    masked = re.sub(r"`[^`\n]+`", mask, bare) if "`" in bare else bare
    masked = re.sub(r"[.!?](?=\s|$)|[;\n]+", "\n", masked)
    masked = re.sub(_NEXT_ACTION, "\n", masked, flags=re.I)
    parts = [clean for part in masked.split("\n") if (clean := part.strip().rstrip(":").strip())]
    if "QUOTEDTOKEN" not in masked:
        return parts
    return [re.sub(r"QUOTEDTOKEN(\d+)", lambda m: quotes[int(m[1])], part) for part in parts]


def _purpose(target: str) -> str | None:
    parts = re.split(r"\s+(?:in order to|to|so that|so i can)\s+", target, maxsplit=1, flags=re.I)
    if len(parts) == 2 and not GOAL.fullmatch(parts[1].strip()):
        return None
    return parts[0].strip()


def _clause(text: str, inherited: bool = False) -> bool:
    if ACK.fullmatch(text):
        return True
    if not inherited and not INTENT.search(text):
        return False
    m = PREFIX.match(text)
    if not m:
        return False
    body = text[m.end() :].strip()
    if GENERIC.fullmatch(body) or (EDIT.fullmatch(body) and not FACT.search(body)):
        return True
    action = READ.fullmatch(body) or TEST.fullmatch(body)
    if not action:
        return False
    target = _purpose(action[1])
    if not target or (action.re is READ and len(target) > 300) or FACT.search(target):
        return False
    # Only navigation limits the target length. Tests have a narrower vocabulary.
    if action.re is READ:
        return bool(NARRATION_TARGET.fullmatch(target))
    return bool(re.fullmatch(_TEST_TARGET, target, re.I))


def _grammar_low_information(text: str) -> str | None:
    if not isinstance(text, str):
        return None
    bare = text.strip().removeprefix("[thinking]").strip()
    if not bare or len(bare) > MAX_CHARS or "QUOTEDTOKEN" in bare or CODE.search(bare):
        return None
    clauses = _clauses(bare)
    if not clauses or len(clauses) > MAX_CLAUSES:
        return None
    # AND across clauses, never any()/prefix matching: one finding preserves all.
    inherited = False
    for c in clauses:
        if not _clause(c, inherited):
            return None
        inherited = inherited or bool(INTENT.search(c))
    return "assistant_process_grammar_v2"


def low_information(text: str) -> bool:
    """True when an assistant message narrates process only."""
    if not isinstance(text, str):
        return False
    if _phrase_low_information(text) or _grammar_low_information(text):
        return True
    bare = text.removeprefix("[thinking]").strip()
    if TRANSITION.fullmatch(bare) and not PROTECT.search(bare):
        return True
    return re.fullmatch(_PAST_LOOKUP, bare, re.I) is not None
