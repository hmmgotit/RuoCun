# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Tokenization shared by lexical scoring and chunking."""

from __future__ import annotations

import re

_WORD = r"[一-鿿]|[A-Za-z0-9_]+"
TOKEN_PATTERN = re.compile(_WORD + r"|[^\w\s]")
_LEXICAL = re.compile(_WORD)


def lexical_tokens(text: str) -> list[str]:
    """BM25 uses words and CJK characters; only chunking counts punctuation."""
    return list(map(str.casefold, _LEXICAL.findall(text)))
