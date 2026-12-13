"""按终端宽度排列本轮估算与会话缓存，保留服务商回报的覆盖状态。"""

from collections.abc import Mapping
from math import isfinite

from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth

from ...i18n.i18n import t
from .app import clean_text


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0:
        return float(value)
    return None


def _money(value: float) -> str:
    if 0 < value < 1e-9:
        return "<¥0.000000001"
    whole, fraction = f"{value:.9f}".split(".")
    return f"¥{whole}.{fraction.rstrip('0').ljust(2, '0')}"


def _usage(data: object, *, turn: bool) -> str:
    if not isinstance(data, Mapping):
        return "—"
    if data.get("unavailable"):
        return t("ui.usage.unavailable")
    if turn:
        return _turn_cost(data)
    requests = data.get("requestCount", 0)
    known = data.get("knownCacheRequests", 0)
    if not requests and not data.get("pendingRequests") and not data.get("legacyPartial"):
        return "—"
    percent = _number(data.get("cachePercent"))
    if percent is None:
        if data.get("pendingRequests"):
            return t("ui.usage.awaiting")
        if data.get("legacyPartial") or (requests and known < requests):
            return t("ui.usage.unknown")
        return t("ui.usage.noInput") if known else "—"
    text = f"{percent:.2f}".rstrip("0").rstrip(".") + "%"
    if 0 < percent < 100 and text in {"0%", "100%"}:
        text = "<0.01%" if text == "0%" else ">99.99%"
    if known < requests or data.get("legacyPartial") or data.get("pendingRequests"):
        text += " " + t("ui.usage.partial")
        if known < requests:
            text += f" {known}/{requests}"
    return text


def _turn_cost(data: Mapping[str, object]) -> str:
    settling = data.get("settling") or data.get("pendingRequests")
    shared = bool(data.get("sharedCostRequests"))
    amount = _number(data.get("costCNY"))
    parts: list[str] = []
    if amount is not None and (data.get("requestCount") or not (shared or settling)):
        parts.append(_money(amount))
        if settling or shared or data.get("missingCostRequests") or data.get("legacyPartial"):
            parts.append(t("ui.usage.subtotal"))
    elif not settling and (data.get("requestCount") or data.get("legacyPartial")):
        parts.append(t("ui.usage.noEstimate"))
    if data.get("compatibilityCostRequests"):
        parts.append(t("ui.usage.reference"))
    if shared:
        parts.append(t("ui.usage.shared"))
    if settling:
        parts.append(t("ui.usage.settling"))
    return " ".join(parts) or "—"


def _token_count(value: object) -> str:
    count = _number(value) or 0.0
    return str(int(count)) if count < 1000 else f"{count / 1000:.1f}k" if count < 10000 else f"{count / 1000:.0f}k"


def render_status(info: Mapping[str, object], columns: int) -> FormattedText:
    cache = _usage(info.get("usageSession"), turn=False)
    cost = _usage(info.get("usageTurn"), turn=True)
    separator = " · "
    for left, right in (("ui.usage.sessionCache", "ui.usage.turnEstimate"), ("ui.usage.shortCache", "ui.usage.shortEstimate")):
        fields = t(left) + " " + cache, t(right) + " " + cost
        main = separator.join(fields)
        width = get_cwidth(main)
        if width <= columns:
            break
    else:
        return FormattedText([("class:usage-status", "\n".join(fields))])
    result = FormattedText([("class:usage-status", main)])
    mode = str(info.get("permMode", "default"))
    context = t("ui.status.context") + " " + _token_count(info.get("contextUsed")) + "/" + _token_count(info.get("contextWindow"))
    model = str(info.get("model") or "").rsplit("/", 1)[-1]
    branch = str(info.get("branch") or "")
    legacy = _number(info.get("costCNY")) if "usageTurn" not in info else None
    extras = [
        ("class:permission-status", t("mode." + mode)),
        ("", model),
        ("", context if info.get("contextWindow") else ""),
        ("", (t("ui.usage.sessionEstimate") + " " + _money(legacy)) if legacy is not None else ""),
        ("", "⎇ " + branch if branch else ""),
        ("", t("ui.modeShortcut").strip() if mode != "plan" else ""),
    ]
    for style, label in extras:
        label = " ".join(clean_text(label).split())
        field = separator + label
        if label and width + (size := get_cwidth(field)) <= columns:
            result.append((style, field))
            width += size
    return result
