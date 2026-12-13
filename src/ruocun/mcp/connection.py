"""首次连接时才载入 MCP SDK。通信、响应归属及连接生命周期均由这里处理。"""

from __future__ import annotations

import asyncio
import copy
import os
import shutil
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from anyio.abc import ObjectReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from pydantic import model_serializer

from ..version import __version__
from .mcp import _NotSent, _ProtocolRejected

if TYPE_CHECKING:
    from .mcp import McpManager


_REQUEST_TIMEOUT = timedelta(seconds=60)


class _FetchClient(httpx.AsyncClient):
    """跟随重定向，请求头如何随跳转转交由 HTTPX 处理。"""

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return await super().send(request, **{**kwargs, "follow_redirects": True})


class _ReadResourceParams(types.ReadResourceRequestParams):
    # 资源 URI 是服务端识别原资源的字符串，仅校验类型，保留原有写法。
    uri: Any


class _ReadResourceRequest(types.ClientRequest):
    @model_serializer
    def wire(self) -> dict[str, Any]:
        # 直接序列化原字符串，避免 SDK 转换 URI 后妨碍服务端匹配。
        root = cast(types.ReadResourceRequest, self.root)
        return {"method": "resources/read", "params": {"uri": root.params.uri}}


class _ReadTap(ObjectReceiveStream[SessionMessage | Exception]):
    """在 SDK 校验公开返回值之前观测收到的协议响应。"""

    def __init__(self, stream: Any, owner: _Connection) -> None:
        self.stream, self.owner = stream, owner

    async def __aenter__(self) -> _ReadTap:
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, kind: Any, error: Any, trace: Any) -> None:
        await self.stream.__aexit__(kind, error, trace)

    async def aclose(self) -> None:
        await self.stream.aclose()

    async def receive(self) -> Any:
        try:
            message = await self.stream.receive()
        except (EndOfStream, BrokenResourceError, ClosedResourceError) as error:
            self.owner.unavailable(error)
            raise
        if not isinstance(message, Exception):
            raw = message.message.root
            if isinstance(raw, types.JSONRPCError):
                self.owner.wire_error = raw.error.model_dump(mode="json", exclude_none=True)
            elif isinstance(raw, types.JSONRPCResponse):
                self.owner.wire_result = copy.deepcopy(raw.result)
        return message


_REQUESTS: dict[str, tuple[Callable[[dict[str, Any]], types.ClientRequestType], type[types.Result]]] = {
    "tools/list": (lambda _: types.ListToolsRequest(), types.ListToolsResult),
    "resources/list": (lambda _: types.ListResourcesRequest(), types.ListResourcesResult),
    "prompts/list": (lambda _: types.ListPromptsRequest(), types.ListPromptsResult),
    "tools/call": (lambda p: types.CallToolRequest(params=types.CallToolRequestParams(**p)), types.CallToolResult),
    "resources/read": (lambda p: types.ReadResourceRequest(params=_ReadResourceParams(**p)), types.ReadResourceResult),
    "prompts/get": (lambda p: types.GetPromptRequest(params=types.GetPromptRequestParams(**p)), types.GetPromptResult),
}
_CHANGED = {f"notifications/{method}_changed": method.partition("/")[0] for method in _REQUESTS if method.endswith("/list")}


class _Connection:
    def __init__(self, owner: McpManager, name: str, config: Mapping[str, Any]) -> None:
        self.owner, self.name, self.config = owner, name, copy.deepcopy(dict(config))
        self.session: ClientSession | None = None
        self.capabilities: dict[str, Any] = {}
        self.wire_error: dict[str, Any] | None = None
        self.wire_result: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._task: asyncio.Task[None] | None = None
        self.error: BaseException | None = None
        self._changed = asyncio.Event()
        self._changes: set[str] = set()
        self._observer: asyncio.Task[None] | None = None
        self._closing = False
        self._unavailable = asyncio.Event()
        self.transport_error: BaseException | None = None

    def unavailable(self, error: BaseException) -> None:
        self.transport_error = error
        self._unavailable.set()

    def _parameters(self) -> StdioServerParameters:
        if self.config.get("url"):
            raise ValueError("HTTP/SSE transport is not connected in this stdio stage.")
        command = self.config.get("command", "")
        args = self.config.get("args", [])
        declared = self.config.get("env", {})
        if (not isinstance(command, str) or not command or not isinstance(args, list)
                or not all(isinstance(arg, str) for arg in args) or not isinstance(declared, dict)
                or not all(isinstance(key, str) and isinstance(value, str) for key, value in declared.items())):
            raise ValueError("MCP stdio command, args or env is invalid.")
        environment = {**self.owner.env, **declared}
        executable = Path(command)
        if not executable.is_absolute() and executable.parent != Path("."):
            executable = self.owner.cwd / executable
        elif not executable.is_absolute():
            found = shutil.which(command, path=environment.get("PATH"))
            if found is None:
                candidate = self.owner.cwd / command
                if not candidate.is_file():
                    raise FileNotFoundError("MCP command was not found.")
                found = str(candidate)
            executable = Path(found)
        resolved = str(executable.resolve())
        if not executable.is_file():
            raise FileNotFoundError("MCP command was not found.")
        return StdioServerParameters(command=resolved, args=args, env=environment,
                                     cwd=self.owner.cwd, encoding="utf-8", encoding_error_handler="strict")

    async def _elicit(self, context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        handler = self.owner.on_elicit
        if handler is None or not isinstance(params, types.ElicitRequestFormParams):
            return types.ElicitResult(action="decline")
        result = await handler(params.message, params.requestedSchema)
        return types.ElicitResult.model_validate(result)

    async def _message(self, message: Any) -> None:
        if isinstance(message, (httpx.TransportError, httpx.HTTPStatusError, OSError,
                                EndOfStream, BrokenResourceError, ClosedResourceError)):
            self.unavailable(message)
        elif isinstance(message, types.ServerNotification) and (kind := _CHANGED.get(message.root.method)):
            self._changes.add(kind)
            self._changed.set()

    async def observe(self) -> None:
        while True:
            await self._changed.wait()
            self._changed.clear()
            if self._closing:
                return
            changes, self._changes = self._changes, set()
            allowed = {kind for kind in changes if self.capabilities.get(kind, {}).get("listChanged")}
            if allowed:
                # 能力列表刷新失败时保留当前会话，等待下一次通知或刷新。
                with suppress(Exception):
                    await self.owner._refresh(self.name, self, notice="tools" in allowed)

    async def _serve(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                url = self.config.get("url")
                if url:
                    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                        raise ValueError("MCP HTTP URL must use http or https.")
                    headers = self.config.get("headers", {})
                    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
                        raise ValueError("MCP HTTP headers must be a string mapping.")
                    def http_client(headers: dict[str, str] | None = headers,
                                    timeout: httpx.Timeout | None = None,
                                    auth: httpx.Auth | None = None) -> httpx.AsyncClient:
                        return _FetchClient(headers=headers, timeout=httpx.Timeout(60), follow_redirects=True)

                    if self.config.get("type") == "sse":
                        streams = await stack.enter_async_context(sse_client(
                            url, headers=headers, timeout=60, sse_read_timeout=60,
                            httpx_client_factory=http_client,
                        ))
                    else:
                        client = await stack.enter_async_context(http_client())
                        streams = await stack.enter_async_context(streamable_http_client(url, http_client=client))
                else:
                    errlog = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
                    streams = await stack.enter_async_context(stdio_client(self._parameters(), errlog=errlog))
                session = await stack.enter_async_context(ClientSession(
                    cast(MemoryObjectReceiveStream[SessionMessage | Exception], _ReadTap(streams[0], self)),
                    streams[1], read_timeout_seconds=_REQUEST_TIMEOUT,
                    elicitation_callback=self._elicit,
                    message_handler=self._message,
                    client_info=types.Implementation(name="ruocun", version=__version__),
                ))
                initialized = await session.initialize()
                self.capabilities = initialized.capabilities.model_dump(mode="json", exclude_none=True)
                self.session = session
                self._ready.set_result(None)
                await self._stop.wait()
        except BaseException as error:
            self.error = error
            if not self._ready.done():
                self._ready.set_exception(error)
        finally:
            self.session = None
            self.unavailable(self.error or EndOfStream())

    async def start(self) -> None:
        self._task = asyncio.create_task(self._serve(), name="ruocun-mcp-" + self.name)
        await self._ready

    async def request(self, method: str, params: dict[str, Any], signal: Any = None) -> dict[str, Any]:
        async with self._lock:
            session = self.session
            if self._stop.is_set() or self._unavailable.is_set() or session is None or signal is not None and signal.is_set():
                raise _NotSent("MCP connection is not available; request was not sent.")
            self.wire_error, self.wire_result = None, None
            if (spec := _REQUESTS.get(method)) is None:
                raise _NotSent("Unsupported MCP request method.")
            build, response_type = spec
            envelope = _ReadResourceRequest if method == "resources/read" else types.ClientRequest
            request = envelope(build(params))
            try:
                async with asyncio.timeout(_REQUEST_TIMEOUT.total_seconds()):
                    sending = asyncio.create_task(session.send_request(request, response_type, request_read_timeout_seconds=_REQUEST_TIMEOUT))
                    disconnected = asyncio.create_task(self._unavailable.wait())
                    try:
                        done, _ = await asyncio.wait({sending, disconnected}, return_when=asyncio.FIRST_COMPLETED)
                        if sending not in done and self.wire_result is None and self.wire_error is None:
                            assert self.transport_error is not None
                            raise self.transport_error
                        await sending
                    finally:
                        for pending in (sending, disconnected):
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(sending, disconnected, return_exceptions=True)
            except McpError as error:
                if self.wire_error == error.error.model_dump(mode="json", exclude_none=True):
                    raise _ProtocolRejected(self.owner.redact(error.error.message)) from error
                raise
            result = self.wire_result
            if result is None:
                raise RuntimeError("MCP response had no verified wire result.")
            return copy.deepcopy(result)

    async def close(self) -> None:
        if self._observer is not None:
            self._closing = True
            self._changed.set()
            await self._observer
            self._observer = None
        self._stop.set()
        if self._task is not None:
            await self._task
        if self.error is not None and not self._ready.cancelled() and self._ready.done():
            # 连接建立失败已由 connectServer 记录和处理。
            if self._ready.exception() is None:
                raise RuntimeError("MCP transport closure was not confirmed.") from self.error
