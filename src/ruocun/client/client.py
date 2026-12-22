"""组装 Chat 请求并消费流式响应。收到的文字、推理和工具参数按索引累积，结束后统一交给调用方。

重试层复用一次流式尝试。解析中断后保留已有内容并标记部分结果。真实 HTTP 由默认传输负责，调用方也可提供独立传输。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

from ..config import compat
from ..config.profiles import outputLimitFor
from ..session.usage_scope import dispatched, observe_attempt, received
from . import responses, types
from .sse import SSEStreamParser
from .types import ChatMessage, StreamChatOptions, StreamDelta, ToolCall

if TYPE_CHECKING:
    from .resilient import ResilientContext

_MAX_COMPLETION = re.compile(r"^(gpt-[56]|o1|o3|o4)", re.IGNORECASE)


class ApiError(RuntimeError):
    """明确的 API 失败。保留状态码和响应头，供重试层识别限流和服务过载，并读取 Retry-After。"""

    def __init__(
        self, message: str, status: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.headers = headers or {}


class SseError(RuntimeError):
    """流内收到的 SSE 错误事件，交给重试层按状态处理。"""


class StreamError(RuntimeError):
    """SSE 在产生任何有效内容前中断。"""


class StreamDisconnected(RuntimeError):
    """传输层报告流在接收过程中断开或被取消。"""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    chunks: Iterable[bytes]


Transport = Callable[[str, dict[str, str], bytes], HttpResponse]
_AttemptData = tuple[list[StreamDelta], ChatMessage, dict[str, Any] | None, str | None]


@dataclass(frozen=True)
class StreamResult:
    status: Literal["complete", "partial"]
    deltas: list[StreamDelta]
    message: dict[str, Any]
    usage: dict[str, Any] | None
    finish_reason: str | None
    request_body: dict[str, Any]


def buildWireMessages(
    messages: list[ChatMessage], *, use_responses: bool = False, keep_reasoning: bool = False,
) -> list[dict[str, Any]]:
    """将保存的会话历史转换为适合外发的消息，保留当前协议需要的字段。"""
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant":
            content = m.get("content")
            reasoning = m.get("reasoningContent")
            items = m.get("responseItems")
            calls = m.get("tool_calls")
            if isinstance(reasoning, str) and reasoning:
                wire = {"role": role, "content": "" if content is None else content}
                if calls is not None:
                    wire.update(tool_calls=calls, reasoning_content=reasoning)
                else:
                    items = None
            else:
                wire = m.copy()
                wire.pop("responseItems", None)
                wire["content"] = "" if content is None else content
            if use_responses and items:
                wire["responseItems"] = items
            if keep_reasoning and isinstance(reasoning, str):
                wire.pop("reasoningContent", None)
                wire["reasoning_content"] = reasoning
        elif role == "tool" and m.get("imageData") is not None:
            # imageData 供程序内部使用，图片已通过单独的用户消息发出。
            wire = {
                "role": role, "tool_call_id": m.get("tool_call_id"),
                "content": m.get("content"),
            }
        else:
            wire = m.copy()
            wire.pop("ruocun_input_id", None)
        out.append(wire)
    return out


def buildRequestBody(
    opts: StreamChatOptions,
    *,
    env: Mapping[str, str] | None = None,
    use_responses: bool = False,
) -> dict[str, Any]:
    """组装请求体，最后应用 extra 覆盖。只有明确配置时才附采样参数。

    use_responses 控制是否保留 responseItems。官方 DeepSeek 带工具的 Chat 请求按协议保留历史助手推理。
    """
    explicit = opts.get("maxTokens")
    requested = int(explicit) if explicit is not None else compat.max_output_tokens(os.environ if env is None else env)
    max_tokens = outputLimitFor(opts["model"], requested, opts.get("baseUrl"))
    field = "max_completion_tokens" if _MAX_COMPLETION.match(opts["model"]) else "max_tokens"
    tools = opts.get("tools")
    extra = opts.get("extra")
    effective_tools = extra.get("tools", tools) if extra else tools
    # 官方 DeepSeek 带工具时保留完整历史推理，和消息投影在同一次遍历完成。
    keep = (not use_responses and bool(effective_tools) and opts.get("provider") == "deepseek"
            and urlsplit(opts["baseUrl"]).hostname == "api.deepseek.com")
    wire_messages = buildWireMessages(opts.get("messages", []), use_responses=use_responses, keep_reasoning=keep)
    body: dict[str, Any] = {
        "model": opts["model"],
        "messages": wire_messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        field: max_tokens,
    }
    if tools is not None:
        body["tools"] = tools
    parallel = opts.get("parallelToolCalls")
    if parallel is not None:
        body["parallel_tool_calls"] = parallel
    if extra:
        body.update(extra)
    return body


def normalizeUsage(raw: dict[str, Any]) -> dict[str, Any]:
    """优先采用原生缓存字段，缺失时用 details.cached_tokens 补齐。"""
    if raw.get("prompt_cache_hit_tokens") is not None:
        return dict(raw)
    details = raw.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if type(cached) is not int or cached < 0:
        return dict(raw)
    result = {**raw, "prompt_cache_hit_tokens": cached}
    prompt = raw.get("prompt_tokens")
    if type(prompt) is int and prompt >= cached:
        result.setdefault("prompt_cache_miss_tokens", prompt - cached)
    return result


_decoder = json.JSONDecoder()
_encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _frame(payload: str | dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(payload, str):
        if not payload or payload == "[DONE]":
            return None
        try:
            payload = _decoder.decode(payload)
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _assistant_message(
    content: str | None, calls: list[ToolCall], reasoning: str | None, items: list[dict[str, Any]] | None,
) -> ChatMessage:
    message: ChatMessage = {"role": "assistant", "content": content or None}
    if calls:
        message["tool_calls"] = calls
    if reasoning:
        message["reasoningContent"] = reasoning
    if items:
        message["responseItems"] = items
    return message


@dataclass
class ChatAccumulator:
    """保存一次流式请求的增量状态，直到能生成完整或标明部分的结果。"""

    content: str = ""
    reasoning: str = ""
    response_items: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    last_usage: dict[str, Any] | None = None
    tool_acc: dict[int, dict[str, str]] = field(default_factory=dict)
    announced: set[int] = field(default_factory=set)
    on_usage: Callable[..., None] | None = None
    on_finish_reason: Callable[[str], None] | None = None

    # 此内部缓冲区不参与公开构造、比较或序列化。
    terminated: bool = False
    _parts = cast(dict[str, list[str]] | None, None)
    _raw_usage = cast(dict[str, Any] | None, None)

    def process(self, payload: str | dict[str, Any]) -> list[StreamDelta]:
        if payload == "[DONE]":
            self.terminated = True
        parsed = _frame(payload)
        if parsed is None:
            return []
        usage = parsed.get("usage")
        if usage is not None or "model" in parsed or "created" in parsed:
            received(parsed.get("model"), parsed.get("created"), usage)
        error = parsed.get("error")
        if error is not None:
            if isinstance(error, dict):
                codes = {str(error.get(key, "")).lower() for key in ("code", "type", "status")}
                if codes & {"401", "403", "content_filter", "content_policy_violation", "invalid_api_key",
                            "authentication_error", "permission_denied", "insufficient_quota", "safety_violation"}:
                    raise ApiError("服务端明确拒绝请求。", status=403)
            raise SseError(f"SSE error from API: {error}")
        if isinstance(usage, dict):
            # 先合并同一请求的原始回执，再根据最新输入量推算未命中量。
            self._raw_usage = {**(self._raw_usage or {}), **usage}
            self.last_usage = normalizeUsage(self._raw_usage)
            if self.on_usage is not None:
                self.on_usage(normalizeUsage(usage))
        items = parsed.get("response_items")
        if isinstance(items, list):
            self.response_items = items
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return []
        finish = choices[0].get("finish_reason")
        delta = choices[0].get("delta")
        if isinstance(delta, dict) and delta.get("refusal"):
            finish = "content_filter"
            delta = {**delta, "content": delta["refusal"]}
        if isinstance(finish, str) and self.finish_reason != "content_filter":
            self.finish_reason = finish
            if self.on_finish_reason is not None:
                self.on_finish_reason(finish)
        out: list[StreamDelta] = []
        if not isinstance(delta, dict):
            return out
        for key, kind in (("reasoning_content", "reasoning"), ("content", "content")):
            text = delta.get(key)
            if not isinstance(text, str) or not text:
                continue
            if self._parts is not None:
                self._parts[kind].append(text)
            elif kind == "content":
                self.content += text
            else:
                self.reasoning += text
            out.append({"kind": kind, "text": text})
        for frag in types._objects(delta.get("tool_calls")):
            raw_index = frag.get("index")
            index = raw_index if isinstance(raw_index, int) else 0
            acc = self.tool_acc.get(index)
            if acc is None:
                acc = self.tool_acc[index] = {"id": "", "name": "", "args": ""}
            frag_id = frag.get("id")
            if isinstance(frag_id, str) and frag_id:
                acc["id"] = frag_id  # 保留之前取得的有效 ID。
            if isinstance(function := frag.get("function"), dict):
                for source, target in (("name", "name"), ("arguments", "args")):
                    if isinstance(fragment := function.get(source), str):
                        acc[target] += fragment
            if acc["name"] and index not in self.announced:
                self.announced.add(index)
                out.append({"kind": "tool_call", "index": index, "name": acc["name"]})
        return out

    def buildMessage(self) -> dict[str, Any]:
        if self._parts is not None:
            self.content = "".join(self._parts["content"])
            self.reasoning = "".join(self._parts["reasoning"])
            self._parts = None
        calls = [
            types._function_call(tool["id"], tool["name"], tool["args"])
            for i in sorted(self.tool_acc) if (tool := self.tool_acc[i])["name"]
        ]
        return _assistant_message(self.content, calls, self.reasoning, self.response_items)


class _AttemptState(dict[str, Any]):
    """重试层只在本次尝试结束后提取部分消息，不逐帧读取正文。"""

    def partial(self) -> _AttemptData:
        acc = self.get("acc")
        if acc is None:
            return [], {"role": "assistant", "content": None}, None, None
        return list(self["deltas"]), acc.buildMessage(), acc.last_usage, acc.finish_reason


def urllib_transport(
    url: str, headers: dict[str, str], body: bytes, *,
    on_connection: Callable[[http.client.HTTPConnection], None] | None = None,
    on_socket: Callable[[socket.socket], None] | None = None,
    timeout: float = 60,
) -> HttpResponse:
    """通过 urllib 发送实际 HTTP 请求。"""
    def register_socket(response_object: Any) -> None:
        current = response_object
        for _ in range(4):
            found = getattr(current, "_sock", None)
            if isinstance(found, socket.socket):
                if on_socket is not None:
                    on_socket(found)
                return
            current = getattr(current, "raw", None) or getattr(current, "fp", None)
            if current is None:
                return

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        if on_connection is None:
            response = urllib.request.urlopen(request, timeout=timeout)
        else:
            connection_hook = on_connection
            # 继续由 urllib 处理代理、重定向和 HTTP 错误。登记实际连接可中断正在读写的套接字。
            class ObservedHTTP(urllib.request.HTTPHandler):
                def http_open(self, req: urllib.request.Request) -> Any:
                    def make(host: str, **kwargs: Any) -> http.client.HTTPConnection:
                        conn = http.client.HTTPConnection(host, **kwargs)
                        connection_hook(conn)
                        return conn
                    return self.do_open(make, req)

            class ObservedHTTPS(urllib.request.HTTPSHandler):
                def https_open(self, req: urllib.request.Request) -> Any:
                    class ObservedHTTPSConnection(http.client.HTTPSConnection):
                        def connect(self) -> None:
                            # 沿用 HTTPConnection 的 TCP 和 CONNECT 顺序，先登记 SSL
                            # 使用的套接字，再进行可能阻塞的证书校验和握手。
                            http.client.HTTPConnection.connect(self)
                            hostname = getattr(self, "_tunnel_host", None) or self.host
                            context = getattr(self, "_context")
                            wrapped = context.wrap_socket(
                                self.sock, server_hostname=hostname,
                                do_handshake_on_connect=False,
                            )
                            self.sock = wrapped
                            if on_socket is not None:
                                on_socket(wrapped)
                            wrapped.do_handshake()

                    def make(host: str, **kwargs: Any) -> http.client.HTTPSConnection:
                        conn = ObservedHTTPSConnection(host, **kwargs)
                        connection_hook(conn)
                        return conn
                    return self.do_open(make, req, context=getattr(self, "_context", None),
                                        check_hostname=getattr(self, "_check_hostname", None))

            opener = urllib.request.build_opener(ObservedHTTP(), ObservedHTTPS())
            response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        # urllib 通过异常报告非 2xx，状态码和响应头供上层选择处理办法。
        with error:
            register_socket(error)
            detail = error.read().decode("utf-8", errors="replace")
            raise ApiError(
                f"API error {error.code}: {detail}", status=error.code,
                headers={str(k).lower(): str(v) for k, v in error.headers.items()},
            ) from None
    status = int(response.status)
    resp_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
    if on_socket is not None:
        # HTTP/1.0 或 Connection: close 时，套接字由 HTTPConnection 移交给 response。
        register_socket(response)

    def chunks() -> Iterable[bytes]:
        # read1 及时返回已到达的字节，首帧可在填满缓冲区前交付。
        with response:
            while chunk := response.read1(4096):
                yield chunk

    return HttpResponse(status, resp_headers, chunks())


def sendRequest(
    opts: StreamChatOptions, send: Transport, env: Mapping[str, str] | None, *,
    stream: bool, state_out: dict[str, Any] | None = None,
) -> tuple[HttpResponse, dict[str, Any], bool]:
    """流式和兜底共用路由、编码、请求归因及 HTTP 错误处理。"""
    use_responses = responses.usesResponses(opts["baseUrl"], opts["model"])
    chat_body = buildRequestBody(opts, env=env, use_responses=use_responses)
    if not stream:
        chat_body["stream"] = False
        chat_body.pop("stream_options", None)
    if use_responses:
        body = responses.buildResponsesRequest(chat_body)
        if stream and opts.get("desktopSummary"):
            body["reasoning"]["summary"] = "auto"
        url = responses.RESPONSES_ENDPOINT
    else:
        body = chat_body
        url = opts["baseUrl"].rstrip("/") + "/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {opts['apiKey']}",
    }
    # 序列化时转义 UTF-16 截断留下的孤立代理项，普通 Unicode 字节照常发送。
    body_bytes = _encoder.encode(body).encode("utf-8", errors="backslashreplace")
    if state_out is not None:
        state_out["body"] = body
    dispatched(str(body.get("model", opts["model"])), opts["baseUrl"])
    response = send(url, headers, body_bytes)
    if not 200 <= response.status < 300:
        raise ApiError(
            f"API error {response.status}",
            status=response.status,
            headers=dict(response.headers),
        )
    return response, body, use_responses


def desktop_thinking(opts: StreamChatOptions) -> bool:
    """DeepSeek 的 Chat 思考字段只在对应模型的桌面主请求中用于展示。"""
    return (opts.get("desktopSummary") is True and opts.get("provider") == "deepseek"
            and opts["model"].lower().startswith("deepseek-"))


@observe_attempt()
def runStreamAttempt(
    opts: StreamChatOptions, *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
    on_chunk: Callable[[], None] | None = None,
    on_effective_delta: Callable[[], None] | None = None,
    on_delta: Callable[[StreamDelta], None] | None = None,
    state_out: dict[str, Any] | None = None,
) -> StreamResult:
    """消费一次流式尝试。能重试的入口复用这里的解码、分帧和累积逻辑。

    on_chunk 可观察字节进度，on_effective_delta 用于更新有效输出计时，state_out 保存已产出内容的证据。不给回调时也可独立完成一次请求。
    """
    send: Transport = urllib_transport if transport is None else transport
    response, body, use_responses = sendRequest(opts, send, env, stream=True, state_out=state_out)
    show_thinking = not use_responses and desktop_thinking(opts)

    def payloads() -> Iterable[str | dict[str, Any]]:
        if use_responses:
            # 每个逻辑 Chat 帧仍有一次分帧检查和一次消费检查。
            for frame in responses.iterChatEvents(response.chunks, desktop_summary=bool(opts.get("desktopSummary"))):
                if on_chunk is not None:
                    on_chunk()
                yield frame
        else:
            parser = SSEStreamParser()
            for chunk in response.chunks:
                if on_chunk is not None:
                    on_chunk()
                yield from parser.feed(chunk)
            yield from parser.flush()

    acc = ChatAccumulator(
        on_usage=opts.get("onUsage"),
        on_finish_reason=opts.get("onFinishReason"),
    )
    if state_out is None or isinstance(state_out, _AttemptState):
        # 外部传入的状态字典可在回调内观察中间消息，仍逐帧更新公开属性。
        acc._parts = {"content": [], "reasoning": []}
    deltas: list[StreamDelta] = []
    if state_out is not None:
        state_out.update({
            "acc": acc, "deltas": deltas, "body": body,
            "http_status": response.status, "headers": dict(response.headers),
        })
    status: Literal["complete", "partial"] = "complete"
    try:
        for payload in payloads():
            if on_chunk is not None:
                on_chunk()
            # 公开摘要只更新界面和流式空闲计时，不进入消息、重试缓冲与后续模型上下文。
            if isinstance(payload, responses.PublicSummaryFrame):
                if on_effective_delta is not None:
                    on_effective_delta()
                if on_delta is not None:
                    on_delta({"kind": "reasoning", "text": payload["text"], "publicSummary": True})
                continue
            produced = acc.process(payload)
            if produced and on_effective_delta is not None:
                on_effective_delta()
            deltas.extend(produced)
            if on_delta is not None:
                for delta in produced:
                    # 标志只由本地适配器添加，不信任服务端同名字段，也不改变重试和历史。
                    if show_thinking and delta["kind"] == "reasoning":
                        on_delta({**delta, "displayThinking": True})
                    else:
                        on_delta(delta)
        if not acc.terminated and not acc.finish_reason and (deltas or acc.tool_acc):
            status = "partial"
    except (StreamDisconnected, http.client.IncompleteRead, UnicodeDecodeError, json.JSONDecodeError):
        if acc.finish_reason or acc.terminated:
            pass
        elif deltas:
            status = "partial"  # 返回已累积的内容，并标记为部分结果。
        else:
            raise StreamError("SSE 中途断流且尚无产出") from None
    finally:
        close_chunks = getattr(response.chunks, "close", None)
        if close_chunks is not None:
            close_chunks()
    # 正常流已结束，推理若耗尽输出预算且没有正文和工具，交给上层切换重试上限。
    # 中断的流走部分结果或错误路径，只有正常结束才确认空截断。
    message = acc.buildMessage()
    if (status == "complete" and acc.finish_reason == "length"
            and not message["content"] and not message.get("tool_calls")):
        on_empty_truncation = opts.get("onEmptyTruncation")
        if on_empty_truncation is not None:
            on_empty_truncation()
    return StreamResult(
        status=status,
        deltas=deltas,
        message=message,
        usage=acc.last_usage,
        finish_reason=acc.finish_reason,
        request_body=body,
    )


def streamChat(
    opts: StreamChatOptions, *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
    context: ResilientContext | None = None,
) -> StreamResult:
    """发送模型请求并累积流式结果。传输和路由确定后，统一执行取消、重试和部分结果处理。

    可选 context 提供取消信号和增量投递，既有参数仍可直接使用。
    """
    from .resilient import streamChatResilient

    result = streamChatResilient(opts, transport=transport, env=env, context=context)
    if result.status == "failed":
        if result.error_exception is not None:
            raise result.error_exception
        raise RuntimeError(result.error or "模型请求失败")
    return StreamResult(
        status=result.status, deltas=result.deltas, message=result.message,
        usage=result.usage, finish_reason=result.finish_reason,
        request_body=result.request_body,
    )


# Usage 在 types.py 定义。归一化结果继续用普通映射承载，
# 使协议层能保留现有的宽容字段边界。
