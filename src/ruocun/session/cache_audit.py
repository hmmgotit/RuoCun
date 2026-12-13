"""依据请求方提供的缓存用量和前缀信息诊断缓存变化。

诊断记录独立于会话读写，观测文件写入失败时主任务继续。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict

from ..client.types import Usage
from ..trace import audit_file
from ..utf16 import utf16_hash as _cheapHash
from .turn_usage import cache_counts


class CacheAuditInput(TypedDict):
    agent: Literal["main", "sub", "fork", "bg", "classifier", "summary", "distill", "fetch-extract"]
    subId: NotRequired[str]
    depth: int
    turn: int
    model: str
    usage: Usage
    sys: str
    tools: str
    tail: str
    msgs: NotRequired[str]


class CacheAuditDelta(TypedDict):
    fromLen: int
    toLen: int
    firstDiffAt: int
    sample: str


class CacheAuditEvent(TypedDict):
    agent: str
    subId: NotRequired[str]
    depth: int
    turn: int
    model: str
    prompt: int
    hit: int | None
    miss: int | None
    completion: int
    ratio: float | None
    fp: dict[str, str]
    changed: list[str]
    delta: NotRequired[dict[str, CacheAuditDelta]]
    ts: NotRequired[int]


class CacheAuditSink(Protocol):
    def record(self, inp: CacheAuditInput) -> None: ...


def _utf16(text: str) -> bytes:
    return text.encode("utf-16-le", errors="surrogatepass")


def cachePrefixFingerprint(model: str, system: str, tools: str) -> dict[str, str]:
    return {"model": model, "sys": _cheapHash(system), "tools": _cheapHash(tools), "tail": _cheapHash("")}


class Divergence(TypedDict):
    firstDiffAt: int
    sample: str


def divergence(a: str, b: str) -> Divergence:
    """返回首个 UTF-16 分歧位置以及新字符串样本，便于按相同偏移口径定位原因。"""
    detail = _difference(a, b)
    return {"firstDiffAt": detail["firstDiffAt"], "sample": detail["sample"]}


def _difference(a: str, b: str) -> CacheAuditDelta:
    # 常见的尾部追加无需逐项扫描。两份文本的编码可分开释放。
    if b.startswith(a):
        index = source_length = len(_utf16(a))
        right = _utf16(b)
    else:
        left, right = _utf16(a), _utf16(b)
        source_length = len(left)
        index, limit = 0, min(source_length, len(right))
        while index + 2048 <= limit and left[index:index+2048] == right[index:index+2048]:
            index += 2048
        while index < limit and left[index:index+2] == right[index:index+2]:
            index += 2
    return {"fromLen": source_length // 2, "toLen": len(right) // 2, "firstDiffAt": index // 2,
            "sample": right[index:index+240].decode("utf-16-le", errors="surrogatepass")}


class _Sink:
    def __init__(self, file: Path) -> None:
        self.file = file
        self.previous: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        self.lastMainMsgs = ""

    def record(self, inp: CacheAuditInput) -> None:
        key = f"{inp['agent']}:{inp.get('subId', '')}:{inp['depth']}"
        current = {"model": inp["model"], "sys": inp["sys"], "tools": inp["tools"], "tail": inp["tail"]}
        previous = self.previous.get(key)
        fingerprints = {name: _cheapHash(value) for name, value in current.items()}
        old, hashes = previous or (current, fingerprints)
        # 同时对照原文和上轮指纹，保持散列碰撞时的原有显示规则。
        changed = [k for k in current if old[k] != current[k] and hashes[k] != fingerprints[k]]
        delta = {k: _difference(old[k], current[k]) for k in changed if k != "model"}
        self.previous[key] = current, fingerprints
        messages = inp.get("msgs", "")
        if inp["agent"] == "main" and messages:
            self.lastMainMsgs = messages
        if inp["agent"] == "distill" and messages and self.lastMainMsgs:
            delta["vsMain"] = _difference(self.lastMainMsgs, messages)
        usage = inp["usage"]
        prompt = usage.get("prompt_tokens", 0)
        known = cache_counts(usage)
        hit, miss = (known[0], known[1] - known[0]) if known is not None else (None, None)
        ratio = known[0] / known[1] if known and known[1] else None
        event: CacheAuditEvent = {
            "agent": inp["agent"], "depth": inp["depth"], "turn": inp["turn"], "model": inp["model"],
            "prompt": prompt, "hit": hit, "miss": miss,
            "completion": usage.get("completion_tokens", 0), "ratio": ratio,
            "fp": fingerprints.copy(),
            "changed": changed, "ts": int(time.time() * 1000),
        }
        event["fp"]["msgs"] = _cheapHash(messages)
        if inp.get("subId"):
            event["subId"] = inp["subId"]
        if delta:
            event["delta"] = delta
        with suppress(OSError), self.file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")


class _Noop:
    def record(self, inp: CacheAuditInput) -> None:
        pass


_NOOP = _Noop()


def createCacheAuditSink(
    sessionDir: str | Path, env: Mapping[str, str] | None = None,
) -> CacheAuditSink:
    return activeCacheAudit(sessionDir, env) or _NOOP


def activeCacheAudit(sessionDir: str | Path, env: Mapping[str, str] | None = None) -> CacheAuditSink | None:
    """禁用时让调用方跳过构造整段对话的审计副本。"""
    file = audit_file(sessionDir, env, "cache")
    return _Sink(file) if file is not None else None


_PLACES = (Decimal(1), Decimal("0.1"))


def _fixed(number: float, digits: Literal[0, 1]) -> str:
    amount = Decimal.from_float(float(number)).quantize(_PLACES[digits], rounding=ROUND_HALF_UP)
    return format(amount, "f")


def formatCacheReport(events: Iterable[CacheAuditEvent], ttlMs: float = 5 * 60 * 1000) -> str:
    """将逐轮用量、前缀差异和空闲时间整理为面向用户的缓存诊断。"""
    rows = [""]
    previous_ts = 0
    for event in events:
        sub_id = f"#{event['subId']}" if event.get("subId") else ""
        who = "main" if event["agent"] == "main" else f"{event['agent']}{sub_id}@{event['depth']}"
        ratio = event["ratio"]
        percent = _fixed(ratio * 100, 0).rjust(3) + "%" if ratio is not None else "未上报"
        changed = event.get("changed", [])
        timestamp = event.get("ts", 0)
        idle = timestamp - previous_ts if previous_ts else 0
        flag = ""
        if changed:
            flag = f"⚠ 破:{'/'.join(changed)}"
        elif ratio is not None and ratio < .3 and event["prompt"] >= 4000 and idle > ttlMs:
            flag = f"· TTL过期(空闲{_fixed(idle / 60000, 1)}min)"
        rows.append(f"  t{event['turn']} {who.ljust(12)} {str(event['prompt']).rjust(7)}tok 命中{percent} {flag}")
        previous_ts = timestamp
    if len(rows) == 1:
        return "缓存审计为空。"
    rows[0] = f"缓存审计(记录 {len(rows) - 1}):"
    rows.append("(⚠破=某前缀维变化;TTL过期=四维稳但空闲超时,非bug。详查 cache.jsonl 的 delta)")
    return "\n".join(rows)
