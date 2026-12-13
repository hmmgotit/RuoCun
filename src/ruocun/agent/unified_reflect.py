"""组装轮末反思所需的模型输入，并过滤返回内容。写入记忆与展示提醒由外层运行时负责。"""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping, Sequence

from ..client.types import ChatMessage, StreamChatOptions
from ..json_codec import compactJson
from ..memory.distill import ModelCall, isCatalogNoise
from ..memory.secrets import findSecrets
from ..utf16 import utf16_tail
from .experience_memory import EXPERIENCE_TAIL
from .reflect_result import ReflectResult, parseReflectResult
from .reflect_tail import REFLECT_TAIL


def buildTail(existing: Sequence[Mapping[str, str]] = ()) -> str:
    if not existing:
        return REFLECT_TAIL.replace("{existing}", "(无)", 1)
    titles = "\n".join("- " + item["title"] for item in existing)
    with_text = "\n".join(f"· {item['title']}:{item['text']}" for item in existing[:30])
    block = f"〈全部已记标题〉(mergeInto 可指向其中任一):\n{titles}\n\n〈高价值条目正文〉(判微妙重复用):\n{with_text}"
    return REFLECT_TAIL.replace("{existing}", block, 1)


def _transcript(messages: Sequence[ChatMessage]) -> str:
    lines = []
    for message in messages:
        role = message.get("role", "undefined")
        if role == "system":
            continue
        value = message.get("content")
        content = value if isinstance(value, str) else compactJson(value) if value else ""
        lines.append(f"{role!s}: {content[-24000:]}")
    return utf16_tail("\n".join(lines), 24000)


async def reflect(
    messages: Sequence[ChatMessage], *, options: StreamChatOptions, call: ModelCall,
    existing: Sequence[Mapping[str, str]] = (), fork: bool = False, reasoningEffort: str = "max",
    signal: threading.Event | None = None,
    taskAware: bool = False,
) -> ReflectResult:
    if signal is not None and signal.is_set():
        raise InterruptedError("反思已取消。")
    request = options.copy()
    request.pop("parallelToolCalls", None)
    tail = buildTail(existing) + (EXPERIENCE_TAIL if taskAware else "")
    if fork:
        request["messages"] = [*copy.deepcopy(messages), {"role": "user", "content": tail}]
        request["extra"] = {"reasoning_effort": reasoningEffort}
    else:
        request["messages"] = [{"role": "system", "content": tail}, {"role": "user", "content": _transcript(messages)}]
        request["extra"] = {"thinking": {"type": "disabled"}, "temperature": 0}
    if fork and request.get("tools"):
        request["parallelToolCalls"] = True
    else:
        request.pop("tools", None)
    parsed = parseReflectResult(await call(request) or "", taskAware=taskAware)
    if signal is not None and signal.is_set():
        raise InterruptedError("反思已取消，结果未应用。")
    parsed["memories"] = [memory for memory in parsed["memories"]
        if memory.get("importance", 5) >= 4
        and not isCatalogNoise(memory["text"]) and not isCatalogNoise(memory["title"])
        and not findSecrets(memory["text"]) and not findSecrets(memory["title"])
        and (memory["type"] != "feedback" or "为什么" in memory["text"] and "怎么用" in memory["text"])]
    return parsed
