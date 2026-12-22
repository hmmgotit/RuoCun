"""编排模型请求的超时、取消、重试与非流式兜底。一次尝试由 client.py 完成，本模块决定失败能否再试。

只在尚无有效产出时考虑重试或兜底。已经产出后发生断流时保留部分结果。空闲计时只由有效增量重置。
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from ..config.compat import js_number as _jsNumber
from ..config.compat import resolve_env
from ..session.usage_scope import observe_attempt, received
from . import client, responses, types
from .types import ApiTool, ChatMessage, StreamChatOptions, StreamDelta

# 过载、网关失败和限流候选状态。429 最终还要核对 Retry-After。
RETRYABLE_STATUS: frozenset[int] = frozenset(
    {408, 409, 425, 429, 500, 502, 503, 504, 529}
)
# 缺少配置时的等待、空闲和重试默认值。
DEFAULT_IDLE_MS: int = 240000
DEFAULT_MAX_RETRIES: int = 2
DEFAULT_RETRY_DELAY_MS: int = 600
# 请求声明的退避等待最长两分钟。
RETRY_AFTER_CAP_MS: int = 120000

# 上下文超限由回合循环考虑压缩，客户端将错误向上传递。
_CONTEXT_LENGTH_RE = re.compile(
    r"context length|maximum context|too many tokens|reduce the length|"
    r"context_length_exceeded|prompt is too long|exceeds? the maximum|input is too long",
    re.IGNORECASE,
)
# 限流与配额状态由上层处理，当前模型由用户或上层策略决定。
_RATE_LIMIT_RE = re.compile(
    r"\b429\b|rate[_ -]?limit|quota_exceeded|限流|请求频率",
    re.IGNORECASE,
)
# 识别瞬断特征，是否重试还取决于此前有无有效产出。
_RETRYABLE_RE = re.compile(
    r"socket|ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|closed unexpectedly|"
    r"fetch failed|terminated|ENOTFOUND|EAI_AGAIN|network",
    re.IGNORECASE,
)


def idleErrorMessage(idle_ms: float) -> str:
    """生成空闲错误文案，对非负秒数按 JavaScript Math.round 取整。"""
    value = idle_ms / 1000
    if math.isnan(value):
        seconds: int | str = "NaN"
    elif math.isinf(value):
        seconds = "Infinity" if value > 0 else "-Infinity"
    else:
        seconds = math.floor(value + 0.5)
    return f"模型流空闲超时({seconds}s 未收到数据),已停止本回合"


def _nodeTimerMs(value: float) -> float:
    """按 Node 22 定时规则计算到期时长，错误提示仍使用用户配置的原值。"""
    if not 1 <= value <= 2147483647:
        return 1.0
    return float(math.floor(value))


def isContextLengthError(e: BaseException) -> bool:
    """识别上下文超限，交由回合循环决定是否压缩。"""
    return bool(_CONTEXT_LENGTH_RE.search(str(e)))


def isRateLimitError(e: BaseException) -> bool:
    """识别 HTTP 429 或带限流、配额特征的错误。"""
    return bool(getattr(e, "status", None) == 429 or _RATE_LIMIT_RE.search(str(e)))


def isRetryable(e: BaseException) -> bool:
    """根据流内可重试标记和连接异常信号识别可能恢复的失败。"""
    # Windows 错误文本可能已经本地化，因此也按 Python 异常类型判断。
    if (getattr(e, "retryableStatus", False) is True
            or isinstance(e, (ConnectionResetError, ConnectionRefusedError, BrokenPipeError, socket.gaierror))):
        return True
    if isinstance(e, urllib.error.URLError) and isinstance(e.reason, BaseException):
        return isRetryable(e.reason)
    # 同时匹配异常类名和消息，以兼容按错误名称识别的情形。
    return bool(_RETRYABLE_RE.search(f"{type(e).__name__} {e}"))


def retryAfterMs(headers: Mapping[str, str], status: int) -> float | None:
    """解析 Retry-After 的等待秒数，换算为毫秒并限制为至多 120000。

    响应头名称忽略大小写，非法值和负数跳过。只有可重试状态才使用这个等待值。
    """
    if status not in RETRYABLE_STATUS:
        return None
    raw = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
    if raw is None or raw == "":
        return None
    seconds = _jsNumber(raw)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds * 1000, RETRY_AFTER_CAP_MS)


def backoffMs(retry_delay_ms: float, attempt: int, jitter_ms: float) -> float:
    """按尝试次数线性递增等待时长，再加调用方提供的随机扰动。"""
    return retry_delay_ms * (attempt + 1) + jitter_ms


# ---------------------------------------------------------------------------
# 重试和空闲监视使用的依赖、状态和证据。
# ---------------------------------------------------------------------------


class IdleTimeoutError(RuntimeError):
    """已超过允许的无有效增量时长。"""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RequestCancelled(RuntimeError):
    """用户取消当前请求。"""


def _defaultJitter() -> float:
    # 每次退避叠加小于 250 毫秒的随机扰动。
    return float(random.randrange(250))


@dataclass
class ResilientContext:
    """提供时钟、退避、随机扰动、取消和证据回调。默认使用系统时钟，测试可控制经过时间和退避选择。"""

    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    jitter_ms: Callable[[], float] = _defaultJitter
    cancel: Callable[[], bool] | None = None
    on_delta: Callable[[StreamDelta], None] | None = None
    on_attempt: Callable[[AttemptRecord], None] | None = None
    reserve_retry: Callable[[], bool] | None = None
    project_generation: Callable[[list[ChatMessage], Callable[[list[ChatMessage]], list[ChatMessage]]], list[ChatMessage]] | None = None
    resolver_command: tuple[str, ...] | None = None
    on_resolver_start: Callable[[subprocess.Popen[bytes]], None] | None = None
    messages_for_attempt: Callable[[], list[ChatMessage]] | None = None
    available_tool_names: Callable[[], set[str]] | None = None
    messages_for_tools: Callable[[list[ApiTool]], list[ChatMessage]] | None = None


def bind_request_view(opts: StreamChatOptions, ctx: ResilientContext,
                      view: Callable[[list[ChatMessage]], list[ChatMessage]]) -> tuple[StreamChatOptions, ResilientContext]:
    messages = opts.get("messages", [])
    if not messages:
        return opts, ctx
    refresh = ctx.messages_for_attempt or (lambda: view(messages))
    return {**opts, "messages": refresh()}, replace(ctx, messages_for_attempt=refresh)


@dataclass(frozen=True)
class AttemptRecord:
    """记录一次尝试的状态，按请求和尝试身份归并证据。"""

    index: int
    kind: str                       # 尝试路径可为流式或非流式兜底。
    http_status: int | None
    retry_after_ms: float | None
    deltas_count: int
    yielded_any: bool
    replayed: bool                  # 记录是否重放已产出的内容，当前流程按规则始终避免这种重放。
    outcome: str                    # 记录尝试实际结束原因，供调用方区分成功、部分结果和故障。
    idle_triggered: bool
    classification: str             # 区分产出前失败和请求已发出但结果未确认。
    error: str | None


@dataclass(frozen=True)
class ResilientResult:
    """聚合流结果和重试记录，供调用方同时取得回答及尝试过程。"""

    status: Literal["complete", "partial", "failed"]
    deltas: list[StreamDelta]
    message: dict[str, Any]
    usage: dict[str, Any] | None
    finish_reason: str | None
    attempts: list[AttemptRecord]
    request_body: dict[str, Any]
    error: str | None = None
    error_exception: Exception | None = None
    error_status: int | None = None
    exit_code: int = 0
    watchdog_triggered: bool = False
    fallback_used: bool = False
    replayed: bool = False
    content_duplicated: bool = False
    cancelled: bool = False


class IdleWatchdog:
    """监视连续无有效增量的时长，默认 240 秒。有效增量才重置计时。

    超时后通知默认传输中断本请求的套接字，退出前回收计时线程。自带传输需要处理自己的阻塞，在尚无套接字时也要单独处理解析等阻塞阶段。
    """

    def __init__(
        self, timeout_s: float, clock: Callable[[], float], message: str,
        cancel: Callable[[], bool] | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._clock = clock
        self._message = message
        self._last_delta_at = clock()
        self._triggered = False
        self._cancel = cancel
        self._cancelled = False
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def arm(self) -> None:
        self._last_delta_at = self._clock()  # 空闲计时已经覆盖连接建立和首字节等待。

    def reset(self) -> None:
        self._last_delta_at = self._clock()  # 只有有效内容才重置空闲起点。

    def check(self) -> None:
        if self._cancelled or (self._cancel is not None and self._cancel()):
            self._cancelled = True
            raise RequestCancelled("请求已取消")
        if self._triggered or self._clock() - self._last_delta_at >= self._timeout_s:
            self._triggered = True
            raise IdleTimeoutError(self._message)

    def _failure(self, error: Exception) -> Exception:
        """取消或空闲超时优先于连接被中断时报告的错误。"""
        try:
            self.check()
        except (IdleTimeoutError, RequestCancelled) as control_error:
            return control_error
        return error

    def start(self, abort: Callable[[], None]) -> None:
        def watch() -> None:
            while not self._done.wait(0.02):
                try:
                    self.check()
                except (IdleTimeoutError, RequestCancelled):
                    # 连接建立前可能还没有可中断的套接字，继续观察直到停止。
                    abort()

        self._thread = threading.Thread(target=watch, name="ruocun-idle-watchdog")
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join()

    @property
    def triggered(self) -> bool:
        return self._triggered

    @property
    def cancelled(self) -> bool:
        return self._cancelled


def _resolve_addresses(
    host: str, port: int, context: ResilientContext, watchdog: IdleWatchdog,
) -> list[Any]:
    """在本次请求私有的子进程解析地址，取消时终止并等待该进程退出。"""
    watchdog.check()
    if context.resolver_command is None and getattr(sys, "frozen", False):
        raise RuntimeError("独立程序尚未配置 DNS helper")
    command = context.resolver_command or (
        sys.executable, "-I", "-X", "utf8", "-m", "ruocun.client._dns_helper",
    )
    # DNS 解析只需 Windows 进程启动环境，过滤账户凭据和配置路径。
    allowed = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
    child_env = {name: os.environ[name] for name in allowed if name in os.environ}
    child_env["PATH"] = os.path.dirname(sys.executable)
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=child_env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    finished_io = False
    try:
        if context.on_resolver_start is not None:
            context.on_resolver_start(process)
        payload: bytes | None = json.dumps({"host": host, "port": port}).encode("utf-8")
        while True:
            watchdog.check()
            try:
                stdout, stderr = process.communicate(input=payload, timeout=0.05)
                finished_io = True
                break
            except subprocess.TimeoutExpired:
                payload = None
        watchdog.check()
        if process.wait() != 0 or stderr:
            raise RuntimeError("DNS helper 执行失败")
        data: Any = json.loads(stdout.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("DNS helper 返回无效结果")
        error = data.get("error")
        if isinstance(error, dict):
            raise socket.gaierror(error.get("errno"), error.get("message"))
        result = data.get("addresses")
        if not isinstance(result, list):
            raise RuntimeError("DNS helper 未返回地址")
        return result
    finally:
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                if process.poll() is None:
                    raise
        if not finished_io:
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
        process.wait()


def _resolveIdleMs(
    opts: StreamChatOptions, env: Mapping[str, str] | None,
) -> float:
    explicit = opts.get("idleTimeoutMs")
    if explicit is not None:
        return float(explicit)
    source = os.environ if env is None else env
    raw = resolve_env("STREAM_IDLE_MS", source)
    parsed = _jsNumber(raw) if raw is not None else math.nan
    # 空闲时长沿用 Number(env) 的默认值选择语义，负数和无穷大仍视为已配置。
    return float(DEFAULT_IDLE_MS) if parsed == 0 or math.isnan(parsed) else parsed


def _recoverable(
    err: BaseException, idled_out: bool, status: int | None,
    retry_after_ms: float | None,
) -> bool:
    """判断空闲超时、瞬时断流或过载是否允许后续恢复处理。"""
    if idled_out or isinstance(err, (client.SseError, client.StreamError, client.StreamDisconnected)):
        return True
    if isinstance(err, client.ApiError):
        return status in RETRYABLE_STATUS and (status != 429 or retry_after_ms is not None)
    return isRetryable(err)


@observe_attempt()
def _nonStreamingFallback(
    opts: StreamChatOptions, transport: client.Transport,
    env: Mapping[str, str] | None,
) -> client._AttemptData:
    """流式失败且允许兜底时，执行一次非流式请求。

    Chat 直接解析首条消息，Responses 先归一成同样的消息结构，两路均保留工具和推理项。
    """
    response, _, use_responses = client.sendRequest(opts, transport, env, stream=False)
    data = json.loads(b"".join(response.chunks).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("非流式兜底响应不是 JSON 对象")

    usage_raw = data.get("usage")
    if use_responses:
        if data.get("error") or data.get("status") == "failed":
            raise client.ApiError(f"Responses error: {data.get('error')}", status=response.status)
        output = data.pop("output") if isinstance(data.get("output"), list) else []
        content, calls, items = responses._output(output)
        if opts.get("desktopSummary"):
            items = responses.without_summary(items)
        reasoning = None
        finish_str: str | None = responses.incomplete_reason(data) if data.get("status") == "incomplete" else "stop"
        if responses.has_refusal(output):
            finish_str = "content_filter"
        usage_raw = responses.responsesUsage(usage_raw) if isinstance(usage_raw, dict) else None
    else:
        choices = data.get("choices")
        first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        original = types._object(first.get("message"))
        reason = first.get("finish_reason")
        finish_str = reason if isinstance(reason, str) else None
        if original.get("refusal"):
            finish_str = "content_filter"
        text = original.get("content") or original.get("refusal")
        content = text if isinstance(text, str) and text else None
        reasoning = original.get("reasoning_content")
        response_items = original.get("responseItems")
        items = response_items if isinstance(response_items, list) else []
        calls = original.pop("tool_calls", None)
    received(data.get("model"), data.get("created", data.get("created_at")), usage_raw)
    usage = client.normalizeUsage(usage_raw) if isinstance(usage_raw, dict) else None

    valid: list[types.ToolCall] = []
    if use_responses:
        valid = [item for item in calls if item["function"]["name"]]
    elif isinstance(calls, list):
        for item in calls:
            # 只消费本次 JSON 解码的私有数据，及时释放已经投影的函数字段。
            fn = item.pop("function", None) if isinstance(item, dict) else None
            if isinstance(fn, dict) and (name := fn.get("name")):
                valid.append(types._function_call(item.get("id", ""), name, fn.get("arguments", "")))
    del calls  # 在构建增量列表前释放原始工具数组。
    message = client._assistant_message(content, valid, reasoning if isinstance(reasoning, str) else None, items)
    usage_cb = opts.get("onUsage")
    if usage_cb is not None and usage is not None:
        usage_cb(cast(types.Usage, usage))
    finish_cb = opts.get("onFinishReason")
    if finish_cb is not None and finish_str is not None:
        finish_cb(finish_str)
    deltas: list[StreamDelta] = []
    if content:
        deltas.append({"kind": "content", "text": content})
    for i, call in enumerate(valid):
        deltas.append({"kind": "tool_call", "index": i, "name": call["function"]["name"]})
    return deltas, message, usage, finish_str


def streamChatResilient(
    opts: StreamChatOptions, *,
    transport: client.Transport | None = None,
    env: Mapping[str, str] | None = None,
    context: ResilientContext | None = None,
) -> ResilientResult:
    """执行可恢复的流式请求。只有产出前且可恢复的失败才退避重试，Retry-After 优先。

    重试额度耗尽且仍无产出时，可做一次非流式兜底。已有增量的流中断时返回部分结果，产出后空闲则报告明确错误。上下文、认证和受限状态按各自规则交回上层。
    """
    ctx = context if context is not None else ResilientContext()
    idle_ms = _resolveIdleMs(opts, env)
    timer_ms = _nodeTimerMs(idle_ms)
    retries = opts.get("maxRetries")
    max_retries = DEFAULT_MAX_RETRIES if retries is None else int(retries)
    delay_ms = opts.get("retryDelayMs")
    retry_delay_ms = float(DEFAULT_RETRY_DELAY_MS if delay_ms is None else delay_ms)
    background = bool(opts.get("background", False))
    idle_err_msg = idleErrorMessage(idle_ms)

    attempts: list[AttemptRecord] = []
    watchdog_triggered = False
    stream_error: type[Exception] | None = None
    stream_idle = False
    state_out = client._AttemptState()

    retained_names: set[str] | None = None

    def current_options() -> StreamChatOptions:
        nonlocal retained_names
        current = opts.copy()
        if ctx.messages_for_attempt and ctx.messages_for_tools is None:
            current["messages"] = ctx.messages_for_attempt()
        extra = current.get("extra", {})
        offered = extra.get("tools", current.get("tools"))
        if offered and ctx.available_tool_names is not None:
            available = ctx.available_tool_names()
            retained_names = available if retained_names is None else retained_names & available
            remaining = [tool for tool in offered if tool["function"]["name"] in retained_names]
            if len(remaining) != len(offered):
                # Preserve the original definitions/order; a retry can only drop a previously advertised tool.
                extra = extra.copy()
                extra.pop("tools", None)
                current["extra"] = extra
                current["tools"] = remaining
                choice = extra.get("tool_choice")
                if not remaining:
                    current.pop("tools", None)
                    current.pop("parallelToolCalls", None)
                    extra.pop("parallel_tool_calls", None)
                    extra.pop("tool_choice", None)
                elif (isinstance(choice, dict) and choice.get("type") == "function"
                      and choice.get("function", {}).get("name") not in retained_names):
                    extra.pop("tool_choice", None)
        if ctx.messages_for_tools:
            tools = current.get("extra", {}).get("tools", current.get("tools")) or []
            current["messages"] = ctx.messages_for_tools(tools)
        return current

    def record(outcome: str, http_status: int | None, retry_ms: float | None,
               error: str | None, idle: bool, count: int = 0, yielded: bool = False) -> None:
        rec = AttemptRecord(
            index=attempt, kind="fallback" if stream_error is not None else "stream", http_status=http_status,
            retry_after_ms=retry_ms, deltas_count=count, yielded_any=yielded, replayed=False,
            outcome=outcome, idle_triggered=idle, error=error,
            classification="sent-but-outcome-unknown" if yielded and stream_error is None else "no-output-before-failure",
        )
        attempts.append(rec)
        if ctx.on_attempt is not None:
            ctx.on_attempt(rec)

    def emit(
        outcome: Literal["complete", "partial", "fatal", "cancelled", "idle"],
        http_status: int | None = None, retry_ms: float | None = None, *,
        data: client._AttemptData | None = None,
        failure: Exception | None = None, cause: str | None = None, idle: bool = False,
        yielded: bool = False,
    ) -> ResilientResult:
        deltas, message, usage, finish = data if data is not None else client._AttemptState().partial()
        failed = failure is not None
        error = str(failure) if failed else None
        record(outcome, http_status, retry_ms, cause if cause is not None else error,
               idle, len(deltas), yielded or bool(deltas))
        return ResilientResult(
            status="failed" if failed else ("complete" if outcome == "complete" else "partial"),
            deltas=deltas, message=message, usage=usage, finish_reason=finish,
            attempts=attempts, request_body=state_out.get("body", {}),
            error=error, error_exception=failure, error_status=http_status if failed else None,
            exit_code=int(failed), watchdog_triggered=watchdog_triggered,
            fallback_used=stream_error is not None, cancelled=outcome == "cancelled",
            replayed=any(a.replayed for a in attempts),
            content_duplicated=sum(1 for a in attempts if a.yielded_any) > 1,
        )

    def start_transport(watchdog: IdleWatchdog) -> client.Transport:
        """每次尝试独占连接和计时器，阻塞取消只影响该次请求。"""
        connections: list[http.client.HTTPConnection] = []
        sockets: list[socket.socket] = []

        def abort_connection() -> None:
            active = list(sockets)
            for connection in list(connections):
                connection_socket = connection.sock
                if connection_socket is not None:
                    active.append(connection_socket)
            for sock in active:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    # Windows 中 socket.makefile() 会持有套接字引用，普通 close 可能延迟。
                    # 对本次请求的套接字执行底层关闭，使阻塞的 recv 尽快返回。
                    getattr(sock, "_real_close")()
                except OSError:
                    pass

        def connect_address(
            address: tuple[str, int], timeout: float,
            source_address: tuple[str, int] | None = None,
        ) -> socket.socket:
            host, port = address
            try:
                ipaddress.ip_address(host)
            except ValueError:
                entries = _resolve_addresses(host, port, ctx, watchdog)
            else:
                # 常量 IP 直接使用，避免为数字地址启动 DNS 进程。
                entries = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM,
                                             0, socket.AI_NUMERICHOST)
            last_error: OSError | None = None
            for family, kind, proto, _canon, sockaddr in entries:
                watchdog.check()
                sock = socket.socket(family, kind, proto)
                sockets.append(sock)
                try:
                    sock.settimeout(timeout)
                    if source_address is not None:
                        sock.bind(source_address)
                    sock.connect(tuple(sockaddr))
                    watchdog.check()
                    return sock
                except OSError as exc:
                    last_error = exc
                    sock.close()
                except BaseException:
                    sock.close()
                    raise
            raise last_error or OSError("getaddrinfo returns an empty list")

        def register_connection(connection: http.client.HTTPConnection) -> None:
            connections.append(connection)
            # 连接钩子只挂到当前 CPython 3.11 实例，其他请求沿用各自的解析路径。
            connection._create_connection = connect_address  # type: ignore[attr-defined]

        watchdog.start(abort_connection)
        if transport is not None:
            return transport

        def observed_send(url: str, headers: dict[str, str], body: bytes) -> client.HttpResponse:
            return client.urllib_transport(
                url, headers, body, on_connection=register_connection, on_socket=sockets.append,
                timeout=timer_ms / 1000.0 + 1.0,
            )
        return observed_send

    attempt = 0
    while attempt < max_retries + 2:
        if (attempt or stream_error is not None) and ctx.reserve_retry is not None and not ctx.reserve_retry():
            return emit("fatal", failure=RuntimeError("恢复请求额度已用完。"))
        if stream_error is None:
            if ctx.cancel is not None and ctx.cancel():
                return emit("cancelled")
            state_out = client._AttemptState()
        watchdog = IdleWatchdog(timer_ms / 1000.0, ctx.clock, idle_err_msg, ctx.cancel)
        watchdog.arm()  # 空闲计时从连接建立之前开始。
        attempt_send = start_transport(watchdog)
        try:
            if stream_error is not None:
                # 非流式兜底先按 AbortSignal.timeout 的规则检查时长。
                # 该规则要求 uint32 范围内的整数，与流式定时器的截断规则不同。
                if not idle_ms.is_integer() or not 0 <= idle_ms <= 4294967295:
                    raise ValueError(
                        'The value of "delay" is out of range. '
                        'It must be an integer between 0 and 4294967295.'
                    )
                fallback_options = current_options()
                fb = _nonStreamingFallback(fallback_options, attempt_send, env)
                watchdog.check()
                if ctx.on_delta is not None:
                    thinking = fb[1].get("reasoningContent")
                    if client.desktop_thinking(fallback_options) and isinstance(thinking, str) and thinking:
                        ctx.on_delta({"kind": "reasoning", "text": thinking, "displayThinking": True})
                    for delta in fb[0]:
                        ctx.on_delta(delta)
                return emit("complete", 200, data=fb)
            result = client.runStreamAttempt(
                current_options(), transport=attempt_send, env=env,
                on_chunk=watchdog.check,
                on_effective_delta=watchdog.reset,
                on_delta=ctx.on_delta,
                state_out=state_out,
            )
            watchdog.check()
            watchdog.stop()
            cancelled = ctx.cancel is not None and ctx.cancel()
            return emit("cancelled" if cancelled and result.status == "partial" else result.status,
                        200, data=(result.deltas, result.message, result.usage, result.finish_reason))
        except Exception as caught:
            err = watchdog._failure(caught)
            if stream_error is None:
                watchdog.stop()
            elif watchdog.triggered:
                watchdog_triggered = True
                err = IdleTimeoutError(idle_err_msg)
            status_any = getattr(err, "status", None)
            status = status_any if isinstance(status_any, int) else None
            if stream_error is not None:
                if watchdog.cancelled or (ctx.cancel is not None and ctx.cancel()):
                    return emit("cancelled")
                if isContextLengthError(err):
                    return emit("fatal", status, failure=err)
                msg = idle_err_msg if stream_idle else (
                    f"连接 {opts.get('provider') or opts['baseUrl']} 失败"
                    f"(流式重试 {max_retries} 次 + 非流式兜底均失败:{err})"
                )
                if stream_idle or watchdog.triggered:
                    final_error: Exception = IdleTimeoutError(msg, status)
                elif issubclass(stream_error, (client.SseError, client.StreamError)):
                    final_error = stream_error(msg)
                elif status is not None:
                    final_error = client.ApiError(msg, status=status)
                else:
                    final_error = RuntimeError(msg)
                return emit("fatal", status, failure=final_error, cause=str(err), idle=stream_idle)
            idled_out = isinstance(err, IdleTimeoutError) or watchdog.triggered
            watchdog_triggered |= idled_out
            headers = {str(k): str(v) for k, v in types._object(getattr(err, "headers", None)).items()}
            retry_after_ms = retryAfterMs(headers, status) if status is not None else None
            # 只有已经发出的有效 StreamDelta 才算产出，仍在缓冲的工具片段不计入。
            deltas = state_out.get("deltas")
            had_output = isinstance(deltas, list) and bool(deltas)
            # 取消、超时、可恢复断流都保留已交付的增量，绝不重放。
            if (watchdog.cancelled or (ctx.cancel is not None and ctx.cancel())) and not idled_out:
                return emit("cancelled", status, retry_after_ms, data=state_out.partial(), cause=str(err))
            # 上下文超限交回会话，后台 529 不放大请求量。
            if (isContextLengthError(err) or (background and status == 529)
                    or not _recoverable(err, idled_out, status, retry_after_ms)):
                return emit("fatal", status, retry_after_ms, failure=err, yielded=had_output)
            if had_output:
                partial = state_out.partial()
                acc = state_out.get("acc")
                if (acc is not None and (acc.finish_reason or acc.terminated)
                        and not isinstance(err, client.SseError) and not watchdog.cancelled):
                    return emit("complete", status, data=partial)
                if idled_out:
                    return emit("idle", status, retry_after_ms, data=partial,
                                failure=IdleTimeoutError(idle_err_msg, status), idle=True)
                return emit("partial", status, retry_after_ms, data=partial, cause=str(err))

            # 只有产出前且可恢复时，才进入退避重试或非流式兜底。
            if attempt < max_retries:
                delay = (
                    retry_after_ms if retry_after_ms is not None
                    else backoffMs(retry_delay_ms, attempt, ctx.jitter_ms())
                )
                ctx.sleep(delay / 1000.0)
                record("retry", status, retry_after_ms, str(err), idled_out)
                attempt += 1
                continue
        except BaseException:
            if stream_error is None:
                watchdog.stop()
            raise
        finally:
            if stream_error is not None:
                watchdog.stop()
        # 兜底属于本次尝试，保留请求体、错误类型和空闲标记，但不让异常栈持有流式缓冲区。
        stream_error, stream_idle = type(err), idled_out
        del err

    return ResilientResult("failed", *state_out.partial(), attempts, {},
                           error="重试循环异常终止", exit_code=1)
