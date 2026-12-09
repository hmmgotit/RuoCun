"""Search authorized project history and return verifiable source ranges."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from ._insightmem.config import PROFILE_VERSION, CodingConfig, stable_id
from ._insightmem.evidence import body
from ._insightmem.parse import chunk_spans
from ._insightmem.ranking import message_behavior, rank_sources
from ._insightmem.types import Chunk
from .history_evidence import (
    identifier_matcher,
    task_history_query,
    task_history_sources,
)
from .history_output import render_history
from .history_store import HistoryRow, HistoryStore
from .history_vectors import history_vectors
from .project_store import ProjectMemory
from .retrieval import _QUERY_LIMIT

_CONFIG = CodingConfig()
_TOOL_KINDS = {
    "tool": "tool_result",
    "tool_call": "tool_call",
    "tool_result": "tool_result",
}


@dataclass(frozen=True, slots=True)
class HistoryHit:
    ref: str
    workspace: Path
    session_id: str
    message_id: str
    role: str
    start: int
    end: int
    text: str
    superseded_by: str | None = None


def _make_chunks(
    rows: tuple[HistoryRow, ...],
) -> tuple[list[Chunk], dict[str, list[HistoryRow]]]:
    chunks: list[Chunk] = []
    messages: dict[str, list[HistoryRow]] = {}
    first_user: dict[str, str] = {}
    for index, row in enumerate(rows):
        message = stable_id(
            "history-message", str(row.workspace), row.session_id, row.message_id
        )
        messages.setdefault(message, []).append(row)
        if row.role == "user":
            kind = (
                "issue_prompt"
                if first_user.setdefault(row.session_id, row.message_id)
                == row.message_id
                else "unknown"
            )
        elif row.role == "assistant":
            kind = "tool_call" if row.kind == "tool_call" else "assistant_text"
        else:
            kind = _TOOL_KINDS.get(row.role, "unknown")
        for ordinal, (start, end) in enumerate(
            chunk_spans(
                row.text,
                _CONFIG.chunk_units,
                _CONFIG.overlap_units,
                _CONFIG.max_chunk_chars,
            )
        ):
            left, right = row.start + start, row.start + end
            chunks.append(
                {
                    "chunk_id": stable_id(
                        "chunk", message, left, right, PROFILE_VERSION
                    ),
                    "message_id": message,
                    "start_char": left,
                    "end_char": right,
                    "raw_content": row.text[start:end],
                    "ordinal": ordinal,
                    "message_index": index,
                    "ingest_seq": 1,
                    "role": row.role,
                    "kind": kind,
                    "timestamp_ms": row.timestamp_ms,
                }
            )
    return chunks, messages


def _vector_documents(
    store: HistoryStore,
    chunks: list[Chunk],
    messages: dict[str, list[HistoryRow]],
) -> tuple[dict[str, str], dict[str, str]]:
    references: dict[str, str] = {}
    documents: dict[str, str] = {}
    for chunk in chunks:
        start, end = chunk["start_char"], chunk["end_char"]
        row = next(
            row
            for row in messages[chunk["message_id"]]
            if row.start <= start and row.end >= end
        )
        ref = store.reference(row, start, end)
        references[chunk["chunk_id"]] = ref
        documents[ref] = chunk["raw_content"]
    return references, documents


def _search(
    store: HistoryStore,
    chunks: list[Chunk],
    messages: dict[str, list[HistoryRow]],
    query: str,
    limit: int,
    *,
    include_superseded: bool,
    vectors: dict[str, list[float]],
    query_vector: list[float],
) -> list[HistoryHit]:
    hits = rank_sources(
        chunks,
        query,
        limit,
        _CONFIG,
        vectors=vectors,
        query_vector=query_vector,
        dense_threshold=float("-inf") if include_superseded else 0.84,
        text_behavior={
            identity: message_behavior(
                rows[0].role, rows[0].kind, "\n".join(row.text for row in rows)
            )
            for identity, rows in messages.items()
        },
    )
    result = []
    for hit, (identity, start, end) in hits:
        row = next(
            row for row in messages[identity] if row.start <= start and row.end >= end
        )
        ref = store.reference(row, start, end)
        current = store.read(ref, context=0)
        if current is None or (
            current.superseded_by is not None and not include_superseded
        ):
            continue
        if current.text != body(hit.content):
            continue
        result.append(
            HistoryHit(
                ref,
                row.workspace,
                row.session_id,
                row.message_id,
                row.role,
                start,
                end,
                current.text,
                current.superseded_by,
            )
        )
    return result


async def search_history(
    project: ProjectMemory,
    query: str,
    *,
    source: Path | None = None,
    limit: int = 6,
    include_superseded: bool = True,
    allow_remote: bool = True,
) -> list[HistoryHit]:
    """Search the chosen workspace, defaulting to the requesting workspace."""
    if type(limit) is not int or not 0 <= limit <= 100:
        raise ValueError("历史检索条数必须是 0 到 100 的整数。")
    query = query.strip()[:_QUERY_LIMIT]
    if not query or not limit:
        return []
    store = HistoryStore(project)
    rows = await asyncio.to_thread(store.rows, source)
    visible = (
        rows
        if include_superseded
        else tuple(row for row in rows if row.superseded_by is None)
    )
    if not visible:
        return []
    return await _rank_rows(project, store, visible, query, limit, source=source,
                            include_superseded=include_superseded, allow_remote=allow_remote)


async def recall_task_history(project: ProjectMemory, text: str, session: str) -> str:
    """Automatically offer source-bound evidence from other sessions for a new task."""
    query = task_history_query(text)[:_QUERY_LIMIT]
    if not query:
        return ""
    store = HistoryStore(project)
    rows = await asyncio.to_thread(store.rows, complete_turns=True)
    visible, query = await asyncio.to_thread(task_history_sources, rows, query, session)
    if not visible:
        return ""
    hits = await _rank_rows(project, store, visible, query, 2, source=None,
                            include_superseded=False, allow_remote=True)
    search = identifier_matcher(query)
    for hit in hits:
        match = search(hit.text) if search else None
        evidence = render_history(hit, max_chars=1180, query=query,
                                  anchor=hit.start + match.start() if match else None)
        if evidence:
            return "[项目历史证据，当前规则和代码须另行核对]\n" + evidence
    return ""


async def _rank_rows(
    project: ProjectMemory, store: HistoryStore, visible: tuple[HistoryRow, ...], query: str, limit: int,
    *, source: Path | None, include_superseded: bool, allow_remote: bool,
) -> list[HistoryHit]:
    chunks, messages = await asyncio.to_thread(_make_chunks, visible)
    refs, documents = await asyncio.to_thread(
        _vector_documents, store, chunks, messages
    )
    embeddings, query_vector = await history_vectors(
        project,
        store,
        source,
        documents,
        query,
        timeout=4.0 if include_superseded else 0.40,
        allow_remote=allow_remote,
    )
    vectors = {
        chunk_id: embeddings[ref] for chunk_id, ref in refs.items() if ref in embeddings
    }
    return await asyncio.to_thread(
        _search,
        store,
        chunks,
        messages,
        query,
        limit,
        include_superseded=include_superseded,
        vectors=vectors,
        query_vector=query_vector,
    )
