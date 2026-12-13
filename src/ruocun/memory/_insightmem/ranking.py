# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""InsightMem coding/service.py ranking over a RuoCun history read snapshot."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from operator import itemgetter

from .config import CodingConfig, stable_id
from .content import typed_factor
from .evidence import candidate_order, prepare_sources
from .filter import low_information
from .lexical import bm25
from .numeric import cosine
from .parse import code_tokens
from .selection import select
from .types import Chunk, MemoryHit, Span

_START, _END = itemgetter("start_char"), itemgetter("end_char")


def message_behavior(role: str, kind: str, text: str) -> tuple[bool, float]:
    if kind == "tool_call":
        name, _, arguments = text.partition(" ")
        return False, typed_factor(f"[tool_use {name}] {arguments}")
    return role == "assistant" and low_information(text), typed_factor(text)


def rank_sources(
    chunks: Sequence[Chunk],
    query: str,
    top_k: int,
    config: CodingConfig,
    *,
    text_behavior: Mapping[str, tuple[bool, float]],
    vectors: Mapping[str, Sequence[float]],
    query_vector: Sequence[float],
    dense_threshold: float,
) -> list[tuple[MemoryHit, Span]]:
    depth = min(config.leg_max, max(50, 2 * top_k))
    scores: defaultdict[str, float] = defaultdict(float)
    best: defaultdict[str, int] = defaultdict(lambda: 10**9)
    chunk_by_id = {chunk["chunk_id"]: chunk for chunk in chunks}

    def fuse(ranked: Iterable[Iterable[str]]) -> None:
        seen: set[str] = set()
        unique: set[tuple[str, str, str]] = set()
        rank = 0
        scan_limit = min(config.leg_max, depth * 4)
        for ids in ranked:
            fresh = [identity for identity in ids if identity not in seen]
            if not fresh:
                continue
            rank += 1
            for identity in fresh:
                scores[identity] += 1 / (config.rrf_k + rank)
                best[identity] = min(best[identity], rank)
                seen.add(identity)
                chunk = chunk_by_id[identity]
                unique.add((chunk["role"], chunk["kind"], chunk["raw_content"]))
                if len(seen) >= scan_limit or len(unique) >= depth:
                    return

    views = sorted(chunks, key=lambda chunk: stable_id("source-view", chunk["chunk_id"]))

    raw = bm25((chunk["raw_content"] for chunk in chunks), query)
    by_raw = {c["chunk_id"]: score for c, score in zip(chunks, raw, strict=True)}

    # Stable order preserves input index for raw ties and source-view ID for
    # code ties. Yield candidates only as far as the fusion limits require.
    def positive(values: list[float]) -> list[int]:
        return sorted((i for i, score in enumerate(values) if score > 0), key=values.__getitem__, reverse=True)

    fuse((chunks[i]["chunk_id"],) for i in positive(raw))
    expanded = bm25((" ".join(code_tokens(c["raw_content"])) for c in views),
                    " ".join(code_tokens(query)))
    by_message: defaultdict[str, list[Chunk]] = defaultdict(list)
    for chunk in chunks:
        by_message[chunk["message_id"]].append(chunk)
    # 只在候选参与融合时取同一消息的重叠区间，避免为每片原文常驻一份邻居列表。
    for group in by_message.values():
        group.sort(key=_START)

    def neighbors(view: Chunk) -> list[Chunk]:
        group = by_message[view["message_id"]]
        left = bisect_right(group, view["start_char"], key=_END)
        right = bisect_left(group, view["end_char"], key=_START)
        return group[left:right]

    def code_order(c: Chunk) -> tuple[float, int, int]:
        return -by_raw[c["chunk_id"]], c["message_index"], c["ordinal"]

    fuse([c["chunk_id"] for c in sorted(neighbors(views[i]), key=code_order)]
         for i in positive(expanded))
    if query_vector:
        view_order = {chunk["chunk_id"]: i for i, chunk in enumerate(views)}
        dense = {
            identity: cosine(vector, query_vector)
            for identity, vector in vectors.items()
            if len(vector) == len(query_vector) and identity in chunk_by_id
        }
        fuse(sorted(chunk["chunk_id"] for chunk in neighbors(chunk_by_id[identity]))
             for identity in sorted(dense, key=lambda i: (-dense[i], view_order[i]))
             if dense[identity] >= dense_threshold)

    def order(identity: str) -> tuple[float, int, int, int, int, str]:
        chunk = chunk_by_id[identity]
        return (
            -scores[identity],
            best[identity],
            chunk["ingest_seq"],
            chunk["message_index"],
            chunk["ordinal"],
            identity,
        )

    ranked = candidate_order(sorted(scores, key=order), chunk_by_id)
    ranked = [
        identity
        for identity in ranked
        if not text_behavior[chunk_by_id[identity]["message_id"]][0]
    ]
    pool, provenance, bundles = prepare_sources(ranked[:depth], chunk_by_id, scores, config)
    type_factors = {key: text_behavior[span[0]][1] for key, span in provenance.items()}
    selected = select(query, pool, top_k, provenance, bundles, type_factors)
    return [(hit, provenance[hit.id]) for hit in selected]
