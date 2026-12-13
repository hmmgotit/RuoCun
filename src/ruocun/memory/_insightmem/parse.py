# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Deterministic chunk ranges and code tokenization."""

from __future__ import annotations

import re
from bisect import bisect_left

from .text import TOKEN_PATTERN

# Whole-message transitions that only narrate the next step.
TRANSITION = re.compile(
    r"(?:Now |Next,? )?(?:let me|I will|I\x27ll) "
    r"(?:run the tests|inspect the code|look at the code|check the implementation|check the tests)\.?",
    re.I,
)
# Concrete content that a transition must never swallow.
PROTECT = re.compile(
    r"(?:[\w.-]+[/\\][\w./\\-]+|\w+_\w+|\w+\.\w+|\d|\b(?:must|unless|only|not|never|because|error|failed|failure|regression|constraint|None|zero|empty)\b)",
    re.I,
)


def chunk_spans(
    text: str, units: int, overlap: int, max_chars: int
) -> list[tuple[int, int]]:
    """Cover every character, including Unicode and whitespace; precise offsets."""
    if not text:
        return []
    # Binary searches bound each window without rescanning a long log.
    starts = [match.start() for match in TOKEN_PATTERN.finditer(text)]
    ranges = []
    position = 0
    while position < len(text):
        end = min(len(text), position + max_chars)
        first = bisect_left(starts, position)
        last = bisect_left(starts, end, lo=first)
        if last - first > units:
            last = first + units
            end = starts[last]
        if end <= position:
            end = min(len(text), position + max_chars)
        ranges.append((position, end))
        if end == len(text):
            break
        following = (
            starts[last - overlap] if overlap and last - first > overlap else end
        )
        position = following if following > position else end
    return ranges


_WORD = re.compile(r"[\w]+(?:[./\\:-][\w.-]+)*")
_PART = re.compile(r"[/\\.:_-]+")
_IDENTIFIER = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")


def code_tokens(text: str) -> list[str]:
    """Split identifiers and paths so a lexical leg can match code vocabulary."""
    result = []
    for word in _WORD.findall(text):
        result.append(word.replace("\\", "/").casefold())
        for part in _PART.split(word):
            result.append(part.casefold())
            result.extend(map(str.casefold, _IDENTIFIER.findall(part)))
    return result
