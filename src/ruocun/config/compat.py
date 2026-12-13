"""描述显式启用的兼容来源，并集中解析环境变量。

每项来源绑定资源类型和作用范围，实际读取由对应模块决定。布尔和数值选项在这里按各自的兼容规则解释。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal, Mapping

Scope = Literal["user", "project", "managed"]


@dataclass(frozen=True)
class CompatibilitySource:
    id: str
    scope: Scope
    resource: str
    path: str
    workspace: str | None = None


@dataclass(frozen=True)
class Compatibility:
    version: int
    sources: tuple[CompatibilitySource, ...]


DEFAULT_COMPATIBILITY = Compatibility(version=1, sources=())


def resolve_env(suffix: str, environ: Mapping[str, str]) -> str | None:
    return environ.get("RUOCUN_" + suffix)


def auto_approve(environ: Mapping[str, str]) -> bool:
    # 沿用非空字符串即为真的约定，字符串 0 也有效。
    value = resolve_env("AUTO_APPROVE", environ)
    return bool(value) if value is not None else False


def trust(environ: Mapping[str, str]) -> bool:
    return resolve_env("TRUST", environ) == "1"


def use_keychain_enabled(environ: Mapping[str, str]) -> bool:
    # 显式的 0 或 off 停用凭据库。后端是否可用由实际接口判定。
    value = resolve_env("USE_KEYCHAIN", environ)
    return value not in ("0", "off") if value is not None else True


_PREFIXED_INTEGER = re.compile(r"0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+")
_DECIMAL_NUMBER = re.compile(r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|Infinity)")


def js_number(value: str) -> float:
    """解析环境变量中的 JavaScript Number，支持空白、十进制、指数、无穷大和无符号进制前缀。"""
    token = value.strip()
    if not token:
        return 0.0
    if _PREFIXED_INTEGER.fullmatch(token):
        try:
            return float(int(token, 0))
        except OverflowError:
            return math.inf
    if _DECIMAL_NUMBER.fullmatch(token):
        return float(token)
    return math.nan


def js_number_or(value: str | None, fallback: float) -> float:
    """沿用 Number(value) || fallback 的约定，区别于仅支持整数的选项。"""
    if value is None:
        return fallback
    number = js_number(value)
    return fallback if not number or math.isnan(number) else number


def _number_or(value: str | None, default: int) -> int:
    # 沿用数值转换失败或结果为零时使用默认值的约定。
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        return default
    return number or default


def max_output_tokens(environ: Mapping[str, str]) -> int:
    return _number_or(resolve_env("MAX_OUTPUT_TOKENS", environ), 128000)


def reasoning_effort(environ: Mapping[str, str]) -> str:
    value = resolve_env("REASONING_EFFORT", environ)
    return value if value else "max"
