"""在 Chat 请求和 Responses 协议之间做路由与转换。只有符合端点和模型前缀的请求走 Responses。

将 Responses 事件转为统一的 Chat 增量，复用同一解码和结果累积路径。没有完成事件的断流以错误报告。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from typing import Any

from ..json_codec import textJson as _text_json
from .sse import SSEStreamParser
from .types import ToolCall, _function_call, _object, _objects

RESPONSES_ENDPOINT = "https://api.openai.com/v1/responses"

# 模型名前缀须在 gpt-6 后遇到点、连字符或结尾。
_GPT6 = re.compile(r"^gpt-6(?:[.-]|$)", re.IGNORECASE)
# 特殊模型映射同时考虑模型名和推理配置，沿用原判定优先级。
_ASTRA_SOL = re.compile(r"astra|6\.1-sol")
_MAX_OUTPUT_TOKENS = 128_000


def incomplete_reason(response: dict[str, Any]) -> str:
    reason = _object(response.get("incomplete_details")).get("reason")
    if reason in ("max_output_tokens", "max_tokens", "length"):
        return "length"
    return "content_filter" if reason == "content_filter" else "incomplete"


def usesResponses(baseUrl: str, model: str) -> bool:
    """官方 v1 端点与 GPT-6 前缀同时满足时走 Responses。"""
    return baseUrl.rstrip("/") == "https://api.openai.com/v1" and bool(_GPT6.match(model))


def inputMessages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将 Chat 历史投影为 Responses 输入项。

    工具结果对应 function_call_output，助手消息带推理和函数调用，多模态用户消息携带文字和图片。内部字段留在会话里。
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "tool":
            out.append({
                "type": "function_call_output",
                "call_id": message.get("tool_call_id"),
                "output": message.get("content"),
            })
            continue
        if role == "assistant":
            for item in _objects(message.get("responseItems")):
                if item.get("type") == "reasoning":
                    out.append(item)
            content = message.get("content")
            if content:
                out.append({"role": "assistant", "content": content})
            for call in _objects(message.get("tool_calls")):
                fn = _object(call.get("function"))
                out.append({
                    "type": "function_call",
                    "call_id": call.get("id"),
                    "name": fn.get("name"),
                    "arguments": fn.get("arguments"),
                })
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = [
                {"type": "input_image", "image_url": _object(part.get("image_url")).get("url")}
                if part.get("type") == "image_url" else {"type": "input_text", "text": part.get("text")}
                for part in content if isinstance(part, dict)
            ]
        out.append({"role": role, "content": content})
    return out


def responsesUsage(raw: dict[str, Any]) -> dict[str, Any]:
    """将 Responses 的输入、输出用量和详情字段转换为 Chat 字段名，再由 normalizeUsage 统一补齐缓存字段。"""
    out: dict[str, Any] = {
        "prompt_tokens": raw.get("input_tokens"),
        "completion_tokens": raw.get("output_tokens"),
        "total_tokens": raw.get("total_tokens"),
    }
    details = raw.get("input_tokens_details")
    if details is not None:
        out["prompt_tokens_details"] = details
    return out


def responsesMessage(output: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总输出项中的文本、拒绝、函数调用和推理。空文本为 None，没有工具调用时省略该字段。"""
    content, calls, reasoning = _output(output)
    result: dict[str, Any] = {"content": content}
    if calls:
        result["tool_calls"] = calls
    result["responseItems"] = reasoning
    return result


def has_refusal(items: list[dict[str, Any]]) -> bool:
    return any(part.get("type") == "refusal" or part.get("refusal")
               for item in _objects(items) for part in _objects(item.get("content")))


def _output(
    output: list[dict[str, Any]], on_call: Callable[[int, dict[str, Any]], None] | None = None,
) -> tuple[str | None, list[ToolCall], list[dict[str, Any]]]:
    """流式完成事件直接交付函数增量，避免再次构造整份函数调用。"""
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    reasoning: list[dict[str, Any]] = []
    for position, item in enumerate(output):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            for part in _objects(item.get("content")):
                texts.append(part.get("text") or part.get("refusal") or "")
        elif kind == "function_call":
            if on_call is not None:
                on_call(position, item)
            else:
                calls.append(_function_call(item.get("call_id"), item.get("name"), item.get("arguments")))
        elif kind == "reasoning":
            reasoning.append(item)
    return "".join(texts) or None, calls, reasoning


def buildResponsesRequest(chat: dict[str, Any]) -> dict[str, Any]:
    """将 Chat 请求转换成 Responses 请求，统一输出上限、推理强度和工具定义。

    选用已给出的上限并限制为至多 128000，可选输入字段仅在已定义时传递。
    """
    effort = chat.get("reasoning_effort")
    if effort is None:
        effort = "low" if _object(chat.get("thinking")).get("type") == "disabled" else "medium"
    model = chat.get("model")
    if effort == "minimal" or (
        effort == "none" and isinstance(model, str)
        and _ASTRA_SOL.search(model) is not None
    ):
        effort = "low"
    max_completion = chat.get("max_completion_tokens")
    limit_value = max_completion if max_completion is not None else chat.get("max_tokens")
    # 正常 Chat 请求自带输出上限。这里给内部调用传入非数值时提供防御。
    limit = int(limit_value) if isinstance(limit_value, (int, float)) else _MAX_OUTPUT_TOKENS
    messages = chat.get("messages")
    body: dict[str, Any] = {
        "model": model,
        "input": inputMessages(messages if isinstance(messages, list) else []),
        "stream": chat.get("stream"),
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "max_output_tokens": min(limit, _MAX_OUTPUT_TOKENS),
        "reasoning": {"effort": effort},
    }
    tools = chat.get("tools")
    if isinstance(tools, list) and tools:
        body["tools"] = [
            {"type": "function", **_object(tool.get("function")), "strict": False}
            for tool in _objects(tools)
        ]
    for key in ("parallel_tool_calls", "tool_choice", "service_tier"):
        if key in chat:
            body[key] = chat[key]
    return body


class ResponsesStreamError(RuntimeError):
    """Responses 流中断或事件格式错误。"""


def _chatFrame(value: dict[str, Any]) -> bytes:
    """把单条增量包装成标准 Chat SSE 数据帧。"""
    return ("data: " + _text_json(value) + "\n\n").encode("utf-8")


# 每个传输块须整体解析成功才能交付。正文只存文本，其他增量记录字段名或工具索引。
_Frame = str | tuple[str | int, str | list[ToolCall]] | dict[str, Any]


def _expand(frame: _Frame) -> dict[str, Any]:
    if isinstance(frame, dict):
        return frame
    key, value = ("content", frame) if isinstance(frame, str) else frame
    if isinstance(key, int):
        key, value = "tool_calls", [{"index": key, "function": {"arguments": value}}]
    return {"choices": [{"delta": {key: value}}]}


class ResponsesDisconnected(ResponsesStreamError):
    retryableStatus = True


class PublicSummaryFrame(dict[str, Any]):
    """仅由 Responses 的公开摘要事件创建。普通 Chat JSON 无法伪造这个进程内标记。"""


def without_summary(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保留回传协议需要的推理项和密文，去掉用于本次窗口展示的公开摘要。"""
    return [{**item, "summary": []} if "summary" in item else item for item in items]


class ResponsesToChat:
    """把 Responses SSE 增量转为 Chat SSE 帧。字节解码、CRLF 和空行分帧复用 SSEStreamParser，输出可交给原有 Chat 累积器。"""

    def __init__(self, *, desktop_summary: bool = False) -> None:
        self._parser = SSEStreamParser()
        self._desktop_summary = desktop_summary
        self._had_summary = False
        self._completed = False
        self._check_surrogates = False
        self._had_text = False
        self._calls: dict[int, int] = {}
        self._output: dict[int, dict[str, Any]] = {}

    def feed(self, chunk: bytes) -> list[bytes]:
        return [_chatFrame(event) for event in self.events(chunk)]

    def flush(self) -> list[bytes]:
        return [_chatFrame(event) for event in self.events(None)]

    def events(self, chunk: bytes | None) -> Iterator[dict[str, Any]]:
        """内部直接传递对象，只在需要字节帧的接口上编码。"""
        payloads = self._parser.flush() if chunk is None else self._parser.feed(chunk)
        frames: list[_Frame] = []
        for payload in payloads:
            # JSON 可能通过转义携带孤立代理项。此时保留原字节接口的严格编码检查。
            self._check_surrogates |= "\\ud" in payload or "\\uD" in payload
            start = len(frames)
            self._drain(payload, frames)
            if self._check_surrogates:
                for frame in frames[start:]:
                    _chatFrame(_expand(frame))
        if chunk is None and not self._completed:
            raise ResponsesDisconnected("Responses stream closed unexpectedly")
        return map(_expand, frames)

    def _call(self, frames: list[_Frame], index: int, item: dict[str, Any]) -> None:
        """登记工具调用，并按累计长度发出新增参数字符。"""
        if index not in self._calls:
            self._calls[index] = 0
            frames.append(("tool_calls", [{
                "index": index, "id": item.get("call_id"),
                "function": {"name": item.get("name"), "arguments": ""},
            }]))
        sent = self._calls[index]
        arguments = item.get("arguments")
        if isinstance(arguments, str) and len(arguments) > sent:
            frames.append((index, arguments[sent:]))
            self._calls[index] = len(arguments)

    def _drain(self, payload: str, frames: list[_Frame]) -> None:
        """按 Responses 事件类型更新状态并产生相应的 Chat 帧。"""
        if payload in ("[DONE]", ""):
            return
        event: Any = json.loads(payload)  # 数据帧 JSON 不可解析时直接报告错误。
        if not isinstance(event, dict):
            return
        etype = event.get("type")
        index = int(event.get("output_index") or 0)
        delta = event.get("delta", "")
        if etype in ("response.output_item.added", "response.output_item.done"):
            item = event.get("item")
            if isinstance(item, dict):
                if etype == "response.output_item.done":
                    self._output[index] = item
                if item.get("type") == "function_call":
                    self._call(frames, index, item)
        elif etype == "response.function_call_arguments.delta":
            if index not in self._calls:
                raise ResponsesStreamError("Responses 工具参数缺少对应调用")
            if not isinstance(delta, str):
                raise TypeError(f'can only concatenate str (not "{type(delta).__name__}") to str')
            self._calls[index] += len(delta)
            frames.append((index, delta))
        elif etype == "response.refusal.delta":
            self._had_text = True
            frames.append(("refusal", delta))
        elif etype == "response.output_text.delta":
            self._had_text = True
            frames.append(delta if isinstance(delta, str) else ("content", delta))
        elif etype == "response.reasoning_summary_text.delta":
            if not self._desktop_summary:
                frames.append(("reasoning_content", delta))
            elif isinstance(delta, str) and delta:
                self._had_summary = True
                frames.append(PublicSummaryFrame(text=delta))
        elif etype in ("response.completed", "response.incomplete"):
            self._completed = True
            data = _object(event.get("response"))
            items = data.get("output")
            if not isinstance(items, list):
                items = [self._output[i] for i in sorted(self._output)]
            content, _, reasoning = _output(items, partial(self._call, frames))
            if self._desktop_summary:
                if not self._had_summary:
                    # 个别响应只在完成帧中交付摘要。仅取明示的 summary_text。
                    for item in reasoning:
                        for part in _objects(item.get("summary")):
                            text = part.get("text")
                            if part.get("type") == "summary_text" and isinstance(text, str) and text:
                                frames.append(PublicSummaryFrame(text=text))
                reasoning = without_summary(reasoning)
            if not self._had_text and content:
                frames.append(content)
            final: dict[str, Any] = {"response_items": reasoning}
            usage_raw = data.get("usage")
            if isinstance(usage_raw, dict):
                final["usage"] = responsesUsage(usage_raw)
            finish = ("content_filter" if has_refusal(items)
                      else incomplete_reason(data) if etype == "response.incomplete"
                      else "tool_calls" if self._calls else "stop")
            final["choices"] = [{"delta": {}, "finish_reason": finish}]
            frames.append(final)
        elif etype in ("error", "response.failed"):
            error = event.get("error")
            if error is None and isinstance(event.get("response"), dict):
                error = event["response"].get("error")
            if error is None:
                error = {"message": event.get("message") or "Responses 请求失败"}
            frames.append({"error": error})


def iterChatEvents(chunks: Iterable[bytes], *, desktop_summary: bool = False) -> Iterator[dict[str, Any]]:
    converter = ResponsesToChat(desktop_summary=desktop_summary)
    for chunk in chunks:
        yield from converter.events(chunk)
    yield from converter.events(None)


def iterChatFrames(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """为字节流使用方保留原有 Chat SSE 接口。"""
    converter = ResponsesToChat()
    for chunk in chunks:
        yield from converter.feed(chunk)
    yield from converter.flush()
