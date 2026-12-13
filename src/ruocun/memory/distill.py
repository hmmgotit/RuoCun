"""为现行反思与受控学习共享模型调用类型和技能目录噪声过滤。"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from ..client.types import StreamChatOptions
from .secrets import findSecrets

ModelCall = Callable[[StreamChatOptions], Awaitable[str | None]]

_CATALOG = re.compile(r"使用\s*[A-Za-z0-9_./-]+\s*(技能|工具)|[0-9]+\s*个技能|工具名.*改为")


def isCatalogNoise(text: str) -> bool:
    return _CATALOG.search(text) is not None


def evidenceRequest(options: StreamChatOptions, instruction: str, evidence: str, tokens: int) -> StreamChatOptions:
    """只允许根据本次提供的证据回答，禁用工具和重试。"""
    request = options.copy()
    request.pop("tools", None)
    request.pop("parallelToolCalls", None)
    request["messages"] = [{"role": "system", "content": instruction}, {"role": "user", "content": evidence}]
    request["maxTokens"] = tokens
    request["maxRetries"] = 0
    request["idleTimeoutMs"] = 20000
    request["extra"] = {"thinking": {"type": "disabled"}, "temperature": 0}
    return request


_decode = json.JSONDecoder().decode


def evidenceItems(raw: str | None, key: str, *, fenced: bool = False) -> list[Any]:
    if not isinstance(raw, str) or len(raw) > 32768 or findSecrets(raw):
        return []
    if fenced and (block := re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)):
        raw = block[1]
    try:
        result = _decode(raw)
    except (ValueError, TypeError):
        return []
    items = result.get(key) if isinstance(result, dict) else None
    return items if isinstance(items, list) else []
