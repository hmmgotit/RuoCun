"""定义 Chat 消息、工具和流式增量的共享类型。协议映射保留未知字段和空值语义，Usage 等已确认结构用 TypedDict 描述。"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, TypedDict

ContentPart = dict[str, Any]
ChatMessage = dict[str, Any]
ApiTool = dict[str, Any]
ToolCall = dict[str, Any]
StreamDelta = dict[str, Any]


class ImageData(TypedDict):
    base64: str
    mediaType: str


class Usage(TypedDict, total=False):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_cache_hit_tokens: int
    prompt_cache_miss_tokens: int
    prompt_tokens_details: dict[str, Any]


class StreamChatOptions(TypedDict, total=False):
    baseUrl: str
    apiKey: str
    provider: str
    model: str
    messages: list[ChatMessage]
    tools: list[ApiTool]
    recoveryTail: list[ChatMessage]
    parallelToolCalls: bool
    desktopSummary: bool
    extra: dict[str, Any]
    maxTokens: int
    idleTimeoutMs: int
    maxRetries: int
    retryDelayMs: int
    background: bool
    onUsage: Callable[[Usage], None]
    onFinishReason: Callable[[str], None]
    onEmptyTruncation: Callable[[], None]


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _objects(value: object) -> Iterable[dict[str, Any]]:
    """顺序消费时跳过无效项，保留迭代过程中追加的有效项。"""
    if not isinstance(value, list):
        return ()
    return (item for item in value if isinstance(item, dict))


def _function_call(call_id: object, name: object, arguments: object) -> ToolCall:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def textContent(value: object, separator: str = "\n") -> str:
    """只提取消息中的纯文本片段，保留空片段与顺序。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return separator.join(part["text"] for part in value if isinstance(part, dict)
                              and part.get("type") == "text" and isinstance(part.get("text"), str))
    return ""
