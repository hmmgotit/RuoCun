"""Select evidence from completed turns for automatic recall, preserving raw offsets."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace

from ._insightmem.content import STOP
from .history_store import HistoryRow
from .retrieval import _terms

_DECODER = json.JSONDecoder()
_FIELD = re.compile(r'(?<!\\)"last_observation"\s*:\s*(?=")')
_ACTION = re.compile(r'^\s*(?:[\w.:-]+\s*)?\{\s*"(?:command|thought|test|source)"\s*:')
_RETRY = re.compile(r"^\s*(?:(?:resend|reissue|retry)\b.{0,160}\b(?:action|response)\b"
                    r"|(?:重发|重新发送).{0,100}(?:动作|回复))", re.I)
_IDENTIFIER = re.compile(r"\b(?:[A-Z]{2,}[A-Z\d]*|[a-zA-Z]\w*[_.:/][a-zA-Z_]\w*(?:[./]\w+)*"
                         r"|[a-zA-Z][a-z]+[A-Z]\w*)\b")
_SOURCE_LOCATION = re.compile(
    r"(?<![\w./\\:-])(?:[\w-]+/){1,12}[\w.-]{1,90}\."
    r"(?:pyi?|[cm]?[jt]sx?|java|kt|cs|go|rs|[ch](?:pp)?|rb|swift|toml|yaml|yml)"
    r"(?::[1-9]\d{0,7})?(?![\w./])", re.I)
_SUMMARY = re.compile(r"\b\d{1,6} (?:passed|failed|skipped|errors?)"
                      r"(?:, \d{1,6} (?:passed|failed|skipped|errors?)){0,6}\b", re.I)


def _observation_locations(row: HistoryRow, query: str) -> list[HistoryRow]:
    """Offer exact navigation or status spans. Source and patch bodies stay in the archive."""
    # A JSON-escaped line break has two characters in the signed archival range.
    plain = row.text.replace("\\n", "  ").replace("\\t", "  ").replace("\\r", "  ")
    locations = []
    for match in _SOURCE_LOCATION.finditer(plain):
        end = match.end()
        contextual = re.match(r": ([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)", plain[end:])
        if contextual and contextual[1] in query:
            end += contextual.end()
        locations.append((match.start(), end))
        if len(locations) == 8:
            break
    status = _SUMMARY.search(plain)
    if status:
        locations.append(status.span())
    return [replace(row, text=row.text[first:last], start=row.start + first, end=row.start + last)
            for first, last in locations]


def _turn(text: str) -> dict[str, object] | None:
    if not text.lstrip().startswith("{"):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if (isinstance(value, dict) and isinstance(value.get("instructions"), str)
            and isinstance(value.get("prompt"), str) and "last_observation" in value):
        return value
    return None


def task_history_query(text: str) -> str:
    """Receive a new task once. Feedback and transport retries continue the live task."""
    turn = _turn(text)
    if turn is not None:
        return "" if turn["last_observation"] is not None else str(turn["prompt"]).strip()
    return "" if _RETRY.match(text) and "json" in text.casefold() else text.strip()


def _observation(row: HistoryRow, value: object) -> HistoryRow | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # Retain JSON escapes so that the original character offsets remain verifiable.
    for field in _FIELD.finditer(row.text):
        first = field.end()
        observed, end = _DECODER.raw_decode(row.text, first)
        if observed == value:
            return replace(row, start=row.start + first + 1, end=row.start + end - 1,
                           text=row.text[first + 1:end - 1])
    return None


def identifier_matcher(query: str) -> Callable[[str], re.Match[str] | None] | None:
    identifiers = sorted(set(_IDENTIFIER.findall(query)), key=lambda term: (-len(term), term))
    if not identifiers:
        return None
    pattern = re.compile(r"(?<![a-zA-Z0-9])(?:" + "|".join(map(re.escape, identifiers)) + r")(?![a-zA-Z0-9])", re.I)
    return lambda text: pattern.search(text.replace("\\n", "  ").replace("\\t", "  "))


def _focused_receipts(rows: list[HistoryRow], query: str) -> list[HistoryRow]:
    search = identifier_matcher(query)
    if search is None:
        return rows
    others = _terms(_IDENTIFIER.sub(" ", query)) - STOP
    informative = {word for word in others if len(word) > 2 and not word.isdecimal()}
    result = []
    for row in rows:
        match = search(row.text)
        if match:
            # The rest of a long command's stdout may concern entirely different files.
            first, last = max(0, match.start() - 240), min(len(row.text), match.end() + 360)
            excerpt = row.text[first:last]
            if len(informative) < 5 or informative & _terms(excerpt):
                result.append(replace(row, text=excerpt, start=row.start + first, end=row.start + last))
    return result


def task_history_sources(
    rows: tuple[HistoryRow, ...], query: str, session: str,
) -> tuple[tuple[HistoryRow, ...], str]:
    """Project prior controller sessions to observations; normal conversations stay searchable."""
    previous = [row for row in rows if row.session_id != session and row.superseded_by is None]
    controller_sessions: set[str] = set()
    ordinary_sessions: set[str] = set()
    ordinary: list[HistoryRow] = []
    observations: list[HistoryRow] = []
    prompts: dict[str, str] = {}
    for row in previous:
        turn = _turn(row.text) if row.role == "user" else None
        if turn is not None:
            ordinary_sessions.discard(row.session_id)
            controller_sessions.add(row.session_id)
            if turn["last_observation"] is None:
                prompts.setdefault(row.session_id, str(turn["prompt"]))
            elif (observed := _observation(row, turn["last_observation"])) is not None:
                observations.append(observed)
        elif row.session_id in controller_sessions:
            if row.role == "tool":
                observations.append(row)
            elif row.role == "user" and not row.start and not row.text.lstrip().startswith("{") and task_history_query(row.text):
                # A normal user turn hands this conversation back to ordinary chat.
                controller_sessions.remove(row.session_id)
                ordinary_sessions.add(row.session_id)
                ordinary.append(row)
        elif not (row.role == "assistant" and row.session_id not in ordinary_sessions and _ACTION.match(row.text)
                  or row.role == "user" and _RETRY.match(row.text)):
            # The originating request can be absent after partial import or forgetting.
            if row.role == "user" and not row.start and not row.text.lstrip().startswith("{"):
                ordinary_sessions.add(row.session_id)
            ordinary.append(row)
    # Shared prompt templates contain workflow examples that would outrank the actual issue.
    # Drop repeated lines only if some task-specific query remains.
    distinct = set(prompts.values())
    if distinct and observations:
        counts = Counter(line for prompt in distinct for line in {s.strip() for s in prompt.splitlines()})

        def without_template(prompt: str) -> str:
            return "\n".join(line for line in prompt.splitlines()
                             if line.strip() and counts[line.strip()] * 2 <= len(distinct)) or prompt

        query = without_template(query)
        wanted = _terms(query) - STOP
        related = set()
        for sid, old in prompts.items():
            terms = _terms(without_template(old)) - STOP
            shared = len(terms & wanted)
            if shared >= 4 and 3 * shared >= len(terms | wanted):
                related.add(sid)
        neighbors = [row for row in observations if row.session_id in related]
        observations = neighbors or observations
    receipts = _focused_receipts(observations, query)
    return tuple([*ordinary, *(span for row in receipts for span in _observation_locations(row, query))]), query
