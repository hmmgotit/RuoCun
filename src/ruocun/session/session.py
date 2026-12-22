"""维护当前进程内的模型上下文、对话配置和 token 用量。

运行时通过 Session 读取并更新对话，检查点由会话存储层提交。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from typing import Literal, TypedDict

from ..client.types import ChatMessage, Usage
from .cost import estimateCostByModel
from .turn_usage import _counter, cache_counts

Mode = Literal["normal", "plan"]


class UsageTotals(TypedDict):
    promptTokens: int
    completionTokens: int
    cacheHitTokens: int
    cacheMissTokens: int


CacheBustInfo = TypedDict("CacheBustInfo", {
    "from": float, "to": float, "promptTokens": int, "changed": list[str],
})


def _emptyUsage() -> UsageTotals:
    return {"promptTokens": 0, "completionTokens": 0, "cacheHitTokens": 0, "cacheMissTokens": 0}


def _tokens(value: object) -> int:
    return _counter(value)[0] or 0


class Session:
    def __init__(
        self, systemPrompt: str, model: str, *, env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = env
        self.model = model
        self.mode: Mode = "normal"
        self.messages: list[ChatMessage] = [{"role": "system", "content": systemPrompt}]
        self.usage = _emptyUsage()
        self._current = _emptyUsage()
        self._modelUsage: defaultdict[str, UsageTotals] = defaultdict(_emptyUsage)
        self.lastPromptTokens: int | None = None
        self.lastSentLength = 0
        self.budgetCNY: float | None = None
        self.process_cost: Callable[[], float] | None = None
        self._lastCacheRatio: float | None = None
        self._cacheBustWarner: Callable[[CacheBustInfo], None] | None = None
        self._prevFp: dict[str, str] | None = None
        self._curFp: dict[str, str] | None = None

    def apply_context(self, messages: list[ChatMessage], *, reset_prompt: bool = True) -> None:
        """提交成功后替换内存投影，追加本轮事实时可保留原请求用量。"""
        self.messages = messages
        if reset_prompt:
            self.lastPromptTokens = None
            self.lastSentLength = 0

    def onCacheBust(self, fn: Callable[[CacheBustInfo], None]) -> None:
        self._cacheBustWarner = fn

    def notePrefix(self, fp: dict[str, str]) -> None:
        self._prevFp = self._curFp
        self._curFp = fp

    def addUsage(self, u: Usage, model: str | None = None) -> None:
        """累加本次模型调用的 token 和费用依据。"""
        self._add_usage(u, model)

    def _add_usage(self, u: Usage, model: str | None) -> tuple[int, int]:
        selected = self.model if model is None else model
        completion = _tokens(u.get("completion_tokens"))
        counts = cache_counts(u)
        hit, cache_input = counts or (0, 0)
        prompt = cache_input if counts else _tokens(u.get("prompt_tokens"))
        miss = cache_input - hit
        for totals in (self.usage, self._current, self._modelUsage[selected]):
            totals["promptTokens"] += prompt
            totals["completionTokens"] += completion
            totals["cacheHitTokens"] += hit
            totals["cacheMissTokens"] += miss
        return hit, cache_input

    def addPrimaryUsage(self, u: Usage | None, model: str) -> None:
        """登记工具循环的模型调用，并更新该循环的上下文和缓存诊断。"""
        # 已完成的请求未上报输入时，不能把前一次请求的用量当作最新值。
        if model == self.model:
            self.lastPromptTokens = _counter(u.get("prompt_tokens"))[0] if u else None
        if not u:
            return
        hit, cache_input = self._add_usage(u, model)
        if cache_input >= 4000:
            ratio = hit / cache_input
            if (self._lastCacheRatio is not None and self._lastCacheRatio >= .5
                    and self._lastCacheRatio - ratio >= .5 and self._cacheBustWarner is not None):
                self._cacheBustWarner({
                    "from": self._lastCacheRatio, "to": ratio, "promptTokens": _tokens(u.get("prompt_tokens")),
                    "changed": self._changedDims(),
                })
            self._lastCacheRatio = ratio

    def _changedDims(self) -> list[str]:
        if self._prevFp is None or self._curFp is None:
            return []
        return [key for key in self._prevFp | self._curFp if self._prevFp.get(key) != self._curFp.get(key)]

    def knownCacheTokens(self) -> tuple[int, int]:
        """旧检查点只有累计数。命中、未命中能对齐全部输入时才采用它的完整分母。"""
        hits, misses = self._current["cacheHitTokens"], self._current["cacheMissTokens"]
        prior_prompt = self.usage["promptTokens"] - self._current["promptTokens"]
        prior_hits = self.usage["cacheHitTokens"] - hits
        prior_misses = self.usage["cacheMissTokens"] - misses
        if prior_prompt > 0 and prior_hits >= 0 and prior_misses >= 0 and prior_hits + prior_misses == prior_prompt:
            return self.usage["cacheHitTokens"], hits + misses + prior_prompt
        return hits, hits + misses

    def cacheHitRatio(self) -> float:
        hits, prompt = self.knownCacheTokens()
        return hits / prompt if prompt else 0

    def hasHistoricalUsage(self) -> bool:
        return any(self.usage[key] > self._current[key] for key in ("promptTokens", "completionTokens"))

    def costCNY(self) -> float:
        return self.process_cost() if self.process_cost is not None else self.reference_cost()

    def reference_cost(self) -> float:
        return estimateCostByModel(self._modelUsage, self._env)

    def overBudget(self) -> bool:
        return self.budgetCNY is not None and self.costCNY() >= self.budgetCNY

    def setModel(self, model: str) -> None:
        self.model = model
