"""Optional source-scoped history embeddings using the configured project encoder."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from pathlib import Path
from threading import Lock

from ._insightmem.config import CodingConfig, digest
from ._insightmem.numeric import unit_vector
from .history_store import HistoryStore
from .project_store import ProjectMemory
from .project_vectors import (
    _batches,
    _default_local_profile,
    _encode,
    _profile,
    _signature,
)
from .secrets import findSecrets

_RESULT = tuple[dict[str, list[float]], list[float]]
_lock = Lock()
_running: set[tuple[Path, str]] = set()


def set_history_cloud(project: ProjectMemory, allowed: bool) -> None:
    """Consent applies to this workspace's exact current remote configuration."""
    profile = _profile(project, allow_history=True)
    if allowed and profile.mode != "remote":
        raise ValueError("请先配置本工作区的远端向量服务。")
    HistoryStore(project).set_cloud_allowed(allowed, generation=profile.generation)


def history_cloud_allowed(project: ProjectMemory) -> bool:
    profile = _profile(project, allow_history=True)
    return profile.mode == "remote" and HistoryStore(project).cloud_allowed(
        generation=profile.generation
    )


def _fill(
    project: ProjectMemory,
    store: HistoryStore,
    source: Path | None,
    documents: Mapping[str, str],
    query: str | None = None,
    deadline: float = float("inf"),
    *,
    rebuild: bool = False,
    allow_remote: bool = True,
) -> tuple[_RESULT, bool]:
    owner = project if source is None else ProjectMemory(project.user_root, source)
    configured = _profile(owner, allow_history=True)

    def cloud_allowed() -> bool:
        if not allow_remote or not store.cloud_allowed(source, generation=configured.generation):
            return False
        if query is None:
            return True
        own = _profile(project, allow_history=True)
        return own.mode == "remote" and own.endpoint == configured.endpoint and not findSecrets(query)

    profile = configured
    if configured.mode == "remote" and not cloud_allowed():
        profile = _default_local_profile(owner)
    if profile.mode == "off":
        return ({}, []), False
    signature = CodingConfig().fingerprint(digest(["history", _signature(profile)]))
    generation = profile.generation if profile.mode == "remote" else None

    def still_configured() -> bool:
        return _profile(owner, allow_history=True) == configured and (generation is None or cloud_allowed())

    job = (project.user_root, owner.workspace_key)
    with _lock:
        if job in _running:
            return ({}, []), False
        _running.add(job)
    try:
        available = {ref: text for ref, text in documents.items()
                     if text.strip() and (generation is None or not findSecrets(text))}
        if rebuild:
            store.clear_vectors()
        cache = store.read_vectors(source, signature, available)
        missing = (ref for ref in available if ref not in cache)
        complete = True
        for index, batch in enumerate(_batches(missing)):
            if not still_configured():
                return ({}, []), False
            # Finish the first local batch in the background when a model cold-start
            # exceeds the recall budget. A later search resumes the missing batches.
            if not rebuild and (index or generation is not None) and time.monotonic() >= deadline:
                complete = False
                break
            live = store.permitted_refs(batch, historical=True)
            batch = [ref for ref in batch if ref in live]
            if not batch:
                continue
            try:
                embeddings = _encode(profile, signature, [available[ref] for ref in batch])
                vectors = {
                    ref: unit_vector(vector)
                    for ref, vector in zip(batch, embeddings, strict=True)
                }
            except Exception:
                complete = False
                break
            if not still_configured():
                return ({}, []), False
            store.save_vectors(
                source,
                signature,
                vectors,
                cloud=generation is not None,
                cloud_generation=generation,
            )
            cache.update(vectors)
        if query is None:
            return ({}, []), complete
        if time.monotonic() >= deadline or not still_configured():
            return ({}, []), False
        live = store.permitted_refs(cache, historical=True)
        vectors = {ref: vector for ref, vector in cache.items() if ref in live and vector}
        if not vectors:
            return ({}, []), complete
        query_vector = unit_vector(_encode(profile, signature, [query], query=True)[0])
        if not still_configured():
            return ({}, []), False
        return (vectors, query_vector), complete
    finally:
        with _lock:
            _running.discard(job)


async def history_vectors(
    project: ProjectMemory,
    store: HistoryStore,
    source: Path | None,
    documents: Mapping[str, str],
    query: str,
    *,
    timeout: float,
    allow_remote: bool = True,
) -> _RESULT:
    if not documents:
        return {}, []
    try:
        deadline = time.monotonic() + timeout
        result, _ = await asyncio.wait_for(
            asyncio.to_thread(
                _fill, project, store, source, documents, query, deadline, allow_remote=allow_remote
            ),
            timeout,
        )
        return result
    except Exception:
        return {}, []


async def rebuild_history_vectors(project: ProjectMemory) -> str:
    from .history_search import _make_chunks

    store = HistoryStore(project)
    rows = await asyncio.to_thread(store.rows)
    _, _, _, documents = await asyncio.to_thread(_make_chunks, store, rows, documents_only=True)
    del rows
    try:
        _, complete = await asyncio.to_thread(_fill, project, store, None, documents, rebuild=True)
    except Exception:
        complete = False
    if complete:
        return "历史向量索引已重建，原文词法检索可用。"
    return "历史向量索引尚未就绪，原文与代码词法检索可用。"
