"""根据模型和实际 token 用量估算人民币费用。

已知模型使用内置价格表。未知模型按名称选择对应档位，再读取环境覆盖。这些价格用于本地估算。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, TypedDict

from ..config.compat import resolve_env

if TYPE_CHECKING:
    from .session import UsageTotals


class Prices(TypedDict):
    inputHit: float
    inputMiss: float
    output: float


def _prices(hit: float, miss: float, output: float) -> Prices:
    return {"inputHit": hit, "inputMiss": miss, "output": output}


KNOWN_PRICES: dict[str, Prices] = {
    "deepseek-v4-pro": _prices(.9, 9, 27),
    "deepseek-v4-flash": _prices(.2, 2, 8.2),
    "claude-opus-4-6": _prices(3.4, 34, 170),
    "claude-opus-4-7": _prices(3.4, 34, 170),
    "claude-opus-4-8": _prices(3.4, 34, 170),
    "claude-sonnet-4-6": _prices(2.04, 20.4, 102),
    "claude-sonnet-5": _prices(1.36, 13.6, 68),
    "glm-5-2": _prices(2, 8, 28),
    "glm-5-3": _prices(2, 8, 28),
    "glm-5-3-flash": _prices(.2, .8, 2.8),
    "gpt-5-5": _prices(3.4, 34, 204),
    "doubao-seed-2-0-pro": _prices(.64, 3.2, 16),
    "doubao-seed-2-0-lite": _prices(.12, .6, 3.6),
    "doubao-seed-2-0-code": _prices(.64, 3.2, 16),
    "glm-5-1": _prices(1.3, 6, 24),
    "kimi-k2.6": _prices(1.1, 6.5, 27),
    "kimi-k2.7-code": _prices(1.3, 6.5, 27),
    "minimax-m2.7": _prices(.42, 2.1, 8.4),
    "minimax-m3": _prices(.42, 2.1, 8.4),
    "ernie-5.1": _prices(1.6, 4, 18),
}


def _num(value: str | None, default: float) -> float:
    """延续既有数值转换口径，空字符串为零，非法或负数回到缺省值。"""
    if value is None:
        return default
    text = value.strip()
    try:
        number = (float(int(text, 0)) if text.lower().startswith(("0x", "0b", "0o"))
                  else float(text or "0"))
    except (ValueError, OverflowError):
        return default
    return number if math.isfinite(number) and number >= 0 else default


def _normalizeModelKey(model: str) -> str:
    return model.lower().removesuffix("-joybuilder").removesuffix("-local").replace(".", "-")


def pricesFor(model: str, env: Mapping[str, str] | None = None) -> Prices:
    known = KNOWN_PRICES.get(model)
    if known is None:
        known = KNOWN_PRICES.get(_normalizeModelKey(model))
    if known is not None:
        return known
    values = os.environ if env is None else env
    flash = "flash" in model.lower()
    prefix = "PRICE_FLASH_" if flash else "PRICE_"
    return _prices(_num(resolve_env(prefix + "INPUT_HIT", values), .2 if flash else .9),
                   _num(resolve_env(prefix + "INPUT_MISS", values), 2 if flash else 9),
                   _num(resolve_env(prefix + "OUTPUT", values), 8.2 if flash else 27))


def loadPrices(env: Mapping[str, str] | None = None) -> Prices:
    return pricesFor("pro", env)


def estimateCostCNY(usage: UsageTotals, prices: Prices | None = None) -> float:
    effective = loadPrices() if prices is None else prices
    hit = usage["cacheHitTokens"]
    miss = max(0, usage["promptTokens"] - hit)
    return (hit * effective["inputHit"] + miss * effective["inputMiss"]
            + usage["completionTokens"] * effective["output"]) / 1_000_000


def estimateCostByModel(
    buckets: Mapping[str, UsageTotals], env: Mapping[str, str] | None = None,
) -> float:
    return sum(estimateCostCNY(usage, pricesFor(model, env)) for model, usage in buckets.items())


def formatCNY(yuan: float) -> str:
    digits = 4 if yuan < .01 else 3 if yuan < 1 else 2
    # 正好处于中点时按 JavaScript toFixed 向绝对值更大的一侧舍入。
    amount = Decimal.from_float(float(yuan)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"￥{amount:.{digits}f}"
