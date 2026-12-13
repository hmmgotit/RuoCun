# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""Deterministic evidence assembly. Every rendered body is a verbatim source slice."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from .config import CodingConfig, stable_id
from .content import LABEL
from .types import Chunk, MemoryHit, Span


def body(text: str) -> str:
    """Remove only the renderer-owned label; literal body characters are kept."""
    return LABEL.sub("", text, count=1)


def redundant(span: Span, selected: Sequence[tuple[int, int]], *, bundle: bool) -> bool:
    """Intervals from this message are sorted. Only bundles reject partial overlap."""
    _, start, end = span
    if bundle:
        return any(left < end and right > start for left, right in selected)
    for left, right in selected:
        if left > start:
            return False
        start = max(start, right)
        if start >= end:
            return True
    return False


def candidate_order(ranked: list[str], chunks_by_id: Mapping[str, Chunk]) -> list[str]:
    """Move exact duplicate bodies behind unique ones without dropping any."""
    seen: set[tuple[str, str, str]] = set()
    unique: list[str] = []
    repeated: list[str] = []
    for chunk_id in ranked:
        chunk = chunks_by_id[chunk_id]
        key = (chunk["role"], chunk["kind"], chunk["raw_content"])
        (repeated if key in seen else unique).append(chunk_id)
        seen.add(key)
    return unique + repeated


def _stamp(chunks: Sequence[Chunk]) -> str | None:
    latest = max((ts for chunk in chunks if (ts := chunk["timestamp_ms"]) is not None), default=None)
    return datetime.fromtimestamp(latest / 1000, timezone.utc).isoformat() if latest is not None else None


def _render(chunks: Sequence[Chunk], score: float) -> tuple[MemoryHit, Span]:
    """Each group is already ordered and covers one continuous message range."""
    first, last = chunks[0], chunks[-1]
    start, end = first["start_char"], first["end_char"]
    text = first["raw_content"]
    for chunk in chunks[1:]:
        left, right = chunk["start_char"], chunk["end_char"]
        offset = left - start
        overlap = min(end, right) - left
        if text[offset:offset + overlap] != chunk["raw_content"][:overlap]:
            raise ValueError("inconsistent source overlap")
        if right > end:
            text += chunk["raw_content"][overlap:]
            end = right
    span = first["message_id"], start, end
    identity = first["chunk_id"] if len(chunks) == 1 else stable_id("evidence-v1", [span])
    content = f"[source role={last['role']} kind={last['kind']}] {text}"
    return MemoryHit(identity, content, float(score), _stamp(chunks)), span


def prepare_sources(
    ranked: Sequence[str],
    by_id: Mapping[str, Chunk],
    scores: Mapping[str, float],
    config: CodingConfig,
) -> tuple[list[MemoryHit], dict[str, Span], set[str]]:
    """Merge touching slices of one message into ordered evidence candidates.

    A bundle is an optional consolidation, never a replacement for its members:
    long bundles can rank below individual slices, so members stay available and
    span deduplication removes them only if the bundle is actually returned.
    """
    groups: list[list[Chunk]] = []
    first = last = 0
    ordered = sorted((by_id[key] for key in ranked), key=lambda c: (
        c["ingest_seq"], c["message_index"], c["start_char"], c["chunk_id"],
    ))
    for chunk in ordered:
        left, right = chunk["start_char"], chunk["end_char"]
        if (groups and groups[-1][-1]["message_id"] == chunk["message_id"]
                and left <= last and max(last, right) - first <= config.evidence_bundle_chars):
            groups[-1].append(chunk)
            first, last = min(first, left), max(last, right)
        else:
            groups.append([chunk])
            first, last = left, right

    pool: list[MemoryHit] = []
    provenance: dict[str, Span] = {}
    bundles: set[str] = set()

    def emit(group: Sequence[Chunk]) -> None:
        bundle = len(group) > 1
        score = max(scores.get(chunk["chunk_id"], 0.0) for chunk in group)
        hit, span = _render(group, score)
        if hit.id in provenance:
            return
        limit = config.evidence_bundle_chars if bundle else config.evidence_max_chars
        if len(hit.content) > limit:
            return
        pool.append(hit)
        provenance[hit.id] = span
        if bundle:
            bundles.add(hit.id)

    for group in groups:
        emit(group)
        if len(group) > 1:
            for chunk in group:
                emit((chunk,))
    return pool, provenance, bundles
