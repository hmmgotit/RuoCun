# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""BM25 over one authorized read snapshot. No text survives the request."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable

from .numeric import f32
from .text import lexical_tokens


def bm25(documents: Iterable[str], query: str, k1: float = 1.5, b: float = 0.75) -> list[float]:
    # Reuse the query strings as keys across documents, in the original set order.
    terms = {t: t for t in set(lexical_tokens(query))}
    if not terms:
        return [0.0 for _ in documents]
    # Keep corpus-wide lengths and document frequencies, but only store postings
    # for this query. Input can include long source dumps or repeated tool logs.
    lengths = []
    rows = []
    frequency: Counter[str] = Counter()
    for document in documents:
        tokens = lexical_tokens(document)
        matches = Counter(terms[t] for t in tokens if t in terms)
        lengths.append(len(tokens))
        rows.append(matches or None)
        if matches:
            frequency.update(matches.keys())
    average = sum(lengths) / len(rows) if rows else 0
    idf = {term: math.log(1.0 + (len(rows) - n + 0.5) / (n + 0.5)) for term, n in frequency.items()}
    scores = [0.0] * len(rows)
    for index, counts in enumerate(rows):
        if not counts:
            continue
        # Keep the original term order and round after each update.
        normalization = 1.0 - b + b * lengths[index] / average
        for term in terms:
            count = counts.get(term)
            if count:
                weight = count * (k1 + 1.0) / (count + k1 * normalization)
                scores[index] = f32(scores[index] + idf[term] * weight)
    return scores
