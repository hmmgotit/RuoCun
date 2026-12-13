# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Deterministic utility ordering: relevance first, novelty as a tie-break."""

from __future__ import annotations

from bisect import insort
from collections import defaultdict
from collections.abc import Mapping, Sequence
from functools import cache

from .content import STOP, query_features
from .evidence import redundant
from .parse import code_tokens
from .types import MemoryHit, Span


def select(
    query: str,
    pool: Sequence[MemoryHit],
    top_k: int,
    provenance: Mapping[str, Span],
    bundles: set[str],
    type_factors: Mapping[str, float],
) -> list[MemoryHit]:
    """Pick the highest-utility non-redundant candidates up to ``top_k``."""
    wanted = set(code_tokens(query)) - STOP
    # 只对进入比较的候选分词。索引区分同内容的不同来源，缓存限于本次召回。
    pending = dict(enumerate(pool))
    features = cache(lambda i: query_features(pending[i].content, wanted))
    maximum = max((hit.score for hit in pool), default=1.0) or 1.0
    selected: list[MemoryHit] = []
    covered: set[str] = set()
    selected_spans: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)

    exact: set[str] = set()
    while pending and len(selected) < top_k:
        best: tuple[float, float, int, str, int] | None = None
        for index, hit in pending.items():
            utility = type_factors[hit.id] * (hit.score / maximum)
            # 相关度优先，低于当前最佳时不再计算区间重叠和覆盖增益。
            if (best is not None and utility < best[0]) or hit.content in exact:
                continue
            span = provenance[hit.id]
            if redundant(span, selected_spans.get(span[0], ()), bundle=hit.id in bundles):
                continue
            info = features(index)
            gain = len(info - covered) / max(1, len(info))
            candidate = utility, gain, -max(1, len(hit.content)), hit.id, index
            if best is None or candidate > best:
                best = candidate
        if best is None:
            break
        covered.update(features(best[-1]))
        hit = pending.pop(best[-1])
        selected.append(hit)
        exact.add(hit.content)
        message, start, end = provenance[hit.id]
        insort(selected_spans[message], (start, end))
    return selected
