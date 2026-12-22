"""把真实模型请求归入发起它的用户轮次。异步任务和 to_thread 继承各自的归属。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from .turn_usage import UsageLedger


class _Route(NamedTuple):
    tracker: SessionUsage
    turn: str | None
    shared: tuple[str, ...] = ()

    @property
    def owners(self) -> tuple[str, ...]:
        return (self.turn,) if self.turn else self.shared


_route: ContextVar[_Route | None] = ContextVar("ruocun_usage_route", default=None)


@contextmanager
def isolated_usage() -> Iterator[None]:
    token = _route.set(None)
    try:
        yield
    finally:
        _route.reset(token)


class SessionUsage:
    def __init__(self, path: Path, *, has_history: bool) -> None:
        # Windows 必须由会话入口先预加载已核验的 SQLite DLL。
        import sqlite3

        from .turn_usage import UsageLedger

        self.storage_errors = (OSError, sqlite3.Error, ValueError, KeyError, OverflowError)
        self.changed: Callable[[], None] | None = None
        self._loop = asyncio.get_running_loop()
        self._jobs: Counter[str] = Counter()
        self.ledger: UsageLedger | None = None
        self.latest: str | None = None
        self.unavailable = False
        self._opening_cost: float | None = None
        self._last_total = 0.0
        with self._record():
            self.ledger = UsageLedger(path, legacy=has_history)
            self.ledger.recover_pending()
            self.latest = self.ledger.latest_turn()
            self.summary(None)
        self.bind(None)

    @contextmanager
    def _record(self, *, notify: bool = False) -> Iterator[None]:
        # 记账失败仅标记用量不可用，不得导致重发可能已经扣费的请求。
        try:
            yield
        except self.storage_errors:
            self.unavailable = True
        if notify:
            self.notify()

    def bind(self, turn: str | None, shared: tuple[str, ...] = ()) -> None:
        _route.set(_Route(self, turn, shared))

    def accept(self, turn: str) -> None:
        self.latest = turn
        self.bind(turn)
        with self._record(notify=True):
            if self.ledger is not None:
                self.ledger.remember_turn(turn)

    def combine(self, turns: list[str]) -> None:
        if self.ledger is not None:
            with self._record():
                self.ledger.combine_turns(turns)

    def notify(self) -> None:
        callback = self.changed
        if callback is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(callback)

    def summary(self, turn: str | None) -> dict[str, Any]:
        if self.ledger is not None:
            try:
                result = dict(self.ledger.summary(turn))
                total = result.get("costCNY")
                if turn is None:
                    if isinstance(total, (int, float)):
                        self._last_total = max(self._last_total, float(total))
                    if self._opening_cost is None:
                        self._opening_cost = self._last_total
                working = bool(self._jobs.get(turn)) if turn is not None else bool(self._jobs)
                if working and not result.get("requestCount") and not result.get("rejectedRequests"):
                    result["costCNY"] = None
                result.update(settling=bool(result.get("pendingRequests") or working), unavailable=self.unavailable)
                return result
            except self.storage_errors:
                pass  # 短时读失败可重试，不抹除之前确认的预算用量。
        return {"costCNY": None, "cachePercent": None, "unavailable": True}

    def process_cost(self, fallback: Callable[[], float] | None = None) -> float:
        return self.cost_and_summary(fallback)[0]

    def cost_and_summary(self, fallback: Callable[[], float] | None = None) -> tuple[float, dict[str, Any]]:
        """从同一份账本快照取得进程预算用量和会话累计值。"""
        report = self.summary(None)
        confirmed = self._last_total - self._opening_cost if self._opening_cost is not None else 0.0
        if report.get("unavailable") and fallback is not None:
            confirmed = max(confirmed, fallback())
        return confirmed, report

    def track_task(self, task: asyncio.Task[Any], turn: str) -> None:
        self._jobs[turn] += 1
        self.notify()

        def finished(_: asyncio.Task[Any]) -> None:
            self._jobs[turn] -= 1
            if not self._jobs[turn]:
                del self._jobs[turn]
            self.notify()

        task.add_done_callback(finished)

    def report(self) -> str:
        summary = self.summary(None)
        if summary.get("unavailable") or self.ledger is None:
            return "用量统计暂不可用，无法核实本轮费用。"
        count, known = summary["requestCount"], summary["knownCacheRequests"]
        percent = summary["cachePercent"]
        cache = f"{percent:.1f}%" if percent is not None else "未上报" if count else "—"
        rows = [f"会话缓存命中 {cache}（{summary['cacheHitTokens']:,} / {summary['cacheInputTokens']:,} 个已报告输入 token）",
                f"缓存明细覆盖 {known}/{count} 次请求 · 输入 {summary['inputTokens']:,} · 输出 {summary['outputTokens']:,}",
                "会话费用 " + format_estimate(summary)]
        if summary.get("officialCostRequests"):
            rows.append(f"DeepSeek 官方人民币价表 · 高峰 {summary['peakCostRequests']} 次 · 空闲 {summary['offPeakCostRequests']} 次")
        if summary.get("legacyPartial"):
            rows.append("历史用量缺少逐次回执，以上为可核实部分。")
        if summary.get("compatibilityCostRequests"):
            rows.append("第三方渠道采用参考价，官方计价验收范围为 DeepSeek Flash、Pro。")
        try:
            with self.ledger.report_reads():
                for label, load in (("维护与无法单独归入一轮的费用", self.ledger.maintenance_summary),
                                    ("多轮后台任务共用费用（会话合计计一次）", self.ledger.shared_summary)):
                    summary = load()
                    if summary.get("requestCount"):
                        rows.append(f"{label} {format_estimate(summary)}")
                turns = self.ledger.recent_turns()
                if turns:
                    rows.append("最近轮次（从新到旧）")
                for turn in turns:
                    summary = self.summary(turn)
                    label = "本轮" if turn == self.latest else "前轮"
                    group = summary.get("sharedInputs", 1)
                    combined = f" · {group} 条输入合并处理" if group > 1 else ""
                    shared_count = summary.get("sharedCostRequests", 0)
                    extra = f" · 另有 {shared_count} 次共用请求" if shared_count else ""
                    rows.append(f"  {label} {turn[:8]}  {format_estimate(summary)}{combined}{extra}")
        except self.storage_errors:
            rows.append("部分用量明细暂不可用。")
        return "\n".join(rows)


def format_estimate(summary: Mapping[str, Any]) -> str:
    amount = summary.get("costCNY")
    missing = summary.get("missingCostRequests", 0)
    pending = summary.get("settling") or summary.get("pendingRequests")
    if isinstance(amount, (int, float)):
        shown = f"¥{amount:.8f}".rstrip("0").rstrip(".")
        text = ("已知估算 " if pending or missing else "约 ") + shown
    else:
        text = "金额待确认"
    if pending:
        text += " · 结算中"
    if missing:
        text += f" · {missing} 次未能计价"
    return text


def task_usage_owners(saved: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    if saved is None:
        route = _route.get()
        return () if route is None else route.owners
    turn = saved.get("usage_turn")
    if isinstance(turn, str):
        return (turn,)
    shared = saved.get("usage_shared")
    return tuple(owner for owner in shared if isinstance(owner, str)) if isinstance(shared, (tuple, list)) else ()


def owner_fields(owners: tuple[str, ...]) -> dict[str, Any]:
    if len(owners) == 1:
        return {"usage_turn": owners[0]}
    return {"usage_shared": list(owners)} if owners else {}


def bind_background_turns(owners: tuple[str | None, ...]) -> None:
    route = _route.get()
    if route is not None:
        if len(owners) == 1:
            route.tracker.bind(owners[0])
        else:
            # 跨历史版本有未知来源时保留为不可单独归属，避免将全部费用分给唯一已知轮。
            route.tracker.bind(None, tuple(turn for turn in owners if turn is not None) if None not in owners else ())


@contextmanager
def original_task_turn(owners: tuple[str, ...] | tuple[None]) -> Iterator[None]:
    """空元组沿用当前归属，单项 None 临时切到维护请求。"""
    route = _route.get()
    if route is None or not owners:
        yield
        return
    token = _route.set(_Route(route.tracker, owners[0]) if len(owners) == 1 else _Route(route.tracker, None, owners))
    try:
        yield
    finally:
        _route.reset(token)


def track_model_task(task: asyncio.Task[Any]) -> None:
    route = _route.get()
    if route is not None:
        for turn in route.owners:
            route.tracker.track_task(task, turn)


@dataclass
class _Receipt:
    route: _Route
    identity: str | None = None
    usage: Mapping[str, Any] | None = None
    created: int | None = None
    model: str | None = None
    rejected: bool = False


_receipt: ContextVar[_Receipt | None] = ContextVar("ruocun_usage_receipt", default=None)

_REJECTED = {400, 401, 402, 403, 404, 405, 413, 415, 422, 429}


def mark_rejected(status: int) -> None:
    receipt = _receipt.get()
    if receipt is not None:
        receipt.rejected = status in _REJECTED


@contextmanager
def maintained_attempt() -> Iterator[None]:
    with original_task_turn((None,)), observe_attempt():
        yield


@contextmanager
def observe_attempt() -> Iterator[None]:
    route = _route.get()
    if route is None or route.tracker.ledger is None:
        yield
        return
    receipt = _Receipt(route)
    token = _receipt.set(receipt)
    try:
        yield
    except Exception as exc:
        # 这些请求已被入口明确拒绝。超时、断流和网关异常的扣费情况仍未知。
        receipt.rejected = getattr(exc, "status", None) in _REJECTED
        raise
    finally:
        _receipt.reset(token)
        if receipt.identity is not None:
            with route.tracker._record(notify=True):
                route.tracker.ledger.finish_attempt(receipt.identity, receipt.usage,
                    rejected=receipt.rejected and receipt.usage is None, server_time=receipt.created, served_model=receipt.model)


def dispatched(model: str, base_url: str) -> None:
    receipt = _receipt.get()
    if receipt is not None and (ledger := receipt.route.tracker.ledger) is not None:
        with receipt.route.tracker._record(notify=True):
            receipt.identity = ledger.begin_attempt(receipt.route.turn, model, base_url, shared_turns=receipt.route.shared)


def received(model: object, created: object, usage: object) -> None:
    receipt = _receipt.get()
    if receipt is None:
        return
    if isinstance(model, str):
        receipt.model = model
    if type(created) is int and created > 0:
        receipt.created = created
    if isinstance(usage, dict) and usage:
        # 累计回执以后报的字段为准，收尾帧仅上报输出时仍保留输入证据。
        receipt.usage = {**(receipt.usage or {}), **usage}
