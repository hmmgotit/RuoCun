"""维护 MCP 服务连接，并将发现的工具、资源和提示接入若存。

连接和能力列表可以刷新。一次调用如果已进入发送流程但没有可信结果，将未确认状态交还给调用方，避免重连时把可能已执行的操作再发一遍。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

from ..json_codec import readJson, strictJson, strictSortedJson
from ..permissions.secrets import redactSecrets
from ..tools.registry import ToolRegistry
from ..tools.tool_batch import UnknownToolOutcome
from ..tools.types import Tool, ToolContext, ToolRejected

if TYPE_CHECKING:
    from .connection import _Connection

ElicitHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


async def loadMcpConfig(files: Sequence[Path]) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for file in files:
        try:
            raw = readJson(await asyncio.to_thread(Path(file).read_text, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        declared = raw.get("mcpServers") if isinstance(raw, dict) else None
        if isinstance(declared, dict):
            servers.update(declared)
    return {"mcpServers": servers}


def unpack(result: Mapping[str, Any]) -> str:
    parts = [str(part.get("text") or "") if part.get("type") == "text" else strictJson(part)
             for part in result.get("content") or []]
    return "\n".join(parts).strip() or "(无输出)"


def unpackResource(result: Mapping[str, Any]) -> str:
    parts = [str(part["text"]) if part.get("text") is not None else (
        f"[二进制内容 {part.get('mimeType') or '?'}{(' @ ' + part['uri']) if part.get('uri') else ''}]"
        if part.get("blob") is not None else "") for part in result.get("contents") or []]
    return "\n".join(parts).strip() or "(无内容)"


def unpackPrompt(result: Mapping[str, Any]) -> str:
    return "\n".join(f"{message.get('role', '?')}: " + (
        str(message["content"].get("text") or "") if message.get("content", {}).get("type") == "text"
        else strictJson(message.get("content"))) for message in result.get("messages") or []).strip() or "(空模板)"


class _RedactLog(logging.Filter):
    """在纳入过滤的 SDK 日志送往处理器前清理敏感内容。"""

    def __init__(self, redact: Callable[[str], str]) -> None:
        super().__init__()
        self.redact = redact

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
        elif record.exc_text:
            message += "\n" + record.exc_text
        record.msg, record.args = self.redact(message), ()
        record.exc_info, record.exc_text = None, None
        if record.stack_info:
            record.stack_info = self.redact(record.stack_info)
        return True


_SDK_LOGGERS = ("mcp.client.sse", "mcp.client.streamable_http", "mcp.client.stdio",
                "mcp.client.session", "mcp.shared.session", "httpx")


class _NotSent(RuntimeError):
    """服务不可用，调用在进入发送接口前被拒绝。"""


class _ProtocolRejected(RuntimeError):
    """服务器已返回有效的 JSON-RPC 错误，应以该响应结算本次调用。"""


def _load_connection() -> type[_Connection]:
    from .connection import _Connection

    return _Connection


class McpManager:
    _transport: type[_Connection] | None = None

    def __init__(
        self, registry: ToolRegistry, config: Mapping[str, Any], cwd: Path, env: Mapping[str, str], *,
        disabled_file: Path | None = None, on_elicit: ElicitHandler | None = None,
        on_server_change: Callable[[str], None] | None = None, redact: Callable[[str], str] | None = None,
        persist: Callable[[Path, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.registry, self.config, self.cwd, self.env = registry, copy.deepcopy(dict(config)), cwd.resolve(), dict(env)
        self.disabled_file = disabled_file
        self.on_elicit, self.on_server_change = on_elicit, on_server_change
        self._redact = redact if redact is not None else str
        self._persist = persist
        self._disabled: dict[str, None] = {}
        self._mutation = asyncio.Lock()
        self._connecting: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._holders: dict[str, _Connection] = {}
        self._errors: dict[str, str] = {}
        self._closed = False
        self._secrets: set[str] = set()
        self._log_filter = _RedactLog(self.redact)
        self._logs_installed = False

    def _rememberSecrets(self, config: Mapping[str, Any]) -> None:
        for field, values in (("headers", config.get("headers", {})), ("env", config.get("env", {}))):
            if isinstance(values, dict):
                self._secrets.update(value for name, value in values.items() if isinstance(value, str) and value
                                     and (field == "headers" or isinstance(name, str)
                                          and re.search(r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|COOKIE", name, re.I)))
        try:
            address = config.get("url")
            url = urlsplit(address if isinstance(address, str) else "")
            self._secrets.update(value for value in (url.username, url.password) if value)
            self._secrets.update(value for _, value in parse_qsl(url.query) if value)
            self._secrets.update(part.partition("=")[2] for part in url.query.split("&") if part.partition("=")[2])
        except ValueError:
            pass

    def redact(self, text: str) -> str:
        for config in self.config.get("mcpServers", {}).values():
            if isinstance(config, dict):
                self._rememberSecrets(config)
        for secret in sorted(self._secrets, key=lambda value: (-len(value), value)):
            text = text.replace(secret, "[REDACTED]")
        return redactSecrets(self._redact(text))

    def _notice(self, text: str) -> None:
        if self.on_server_change is not None:
            self.on_server_change(self.redact(text))

    @property
    def executionConfigDigest(self) -> str:
        value = {name: holder.config for name, holder in self._holders.items()}
        raw = strictSortedJson(value)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def init(self) -> None:
        if self.disabled_file is not None:
            with suppress(OSError, ValueError):
                raw = json.loads(await asyncio.to_thread(self.disabled_file.read_text, encoding="utf-8"))
                disabled = raw.get("disabled", []) if isinstance(raw, dict) else []
                if isinstance(disabled, list):
                    self._disabled = dict.fromkeys(name for name in disabled if isinstance(name, str))
        for name, declared in self.config.get("mcpServers", {}).items():
            if name in self._disabled:
                continue
            try:
                await self.connectServer(name, declared)
            except Exception as error:
                self._errors[name] = self.redact(f"{type(error).__name__}: {error}")

    async def connectServer(self, name: str, config: Mapping[str, Any]) -> None:
        # 保留显式新增服务只在本会话连接的契约。等待中收到的新禁用仍然生效。
        disabled = self._disabled

        def revoked() -> bool:
            return self._closed or (self._disabled is not disabled and name in self._disabled)

        async with self._connecting[name]:
            # SDK 导入会构建大量协议模型。只在首次实际连接时加载，不阻塞已运行的事件循环。
            if McpManager._transport is None and not self._closed:
                McpManager._transport = await asyncio.to_thread(_load_connection)
            if self._closed:
                raise ValueError("MCP manager is closed.")
            if name in self._holders or revoked():
                return
            self._rememberSecrets(config)
            if not self._logs_installed:
                for name_of_logger in _SDK_LOGGERS:
                    logging.getLogger(name_of_logger).addFilter(self._log_filter)
                self._logs_installed = True
            assert McpManager._transport is not None
            connection = McpManager._transport(self, name, config)
            try:
                await connection.start()
                if revoked():
                    return
                tools = await self._buildTools(name, connection)
                if revoked():
                    return
                self._holders[name] = connection
            finally:
                if self._holders.get(name) is not connection:
                    await connection.close()
            self._errors.pop(name, None)
            for tool in tools:
                self.registry.register(tool)
            connection._observer = asyncio.create_task(connection.observe(), name="ruocun-mcp-changes-" + name)

    async def _buildTools(self, name: str, connection: _Connection) -> list[Tool]:
        listed = await connection.request("tools/list", {})

        def capability(suffix: str, description: str, schema: dict[str, Any], api: dict[str, Any],
                       method: str, format_result: Callable[[dict[str, Any]], str]) -> Tool:
            async def handler(args: dict[str, Any], ctx: ToolContext) -> str:
                params: dict[str, Any] = {}
                if method == "tools/call":
                    params = {"name": suffix, "arguments": args}
                elif method == "resources/read":
                    params = {"uri": args["uri"]}
                elif method == "prompts/get":
                    arguments = args.get("arguments", {})
                    if not all(isinstance(value, str) for value in arguments.values()):
                        raise ToolRejected("MCP prompt arguments 必须是字符串映射，请求未发送。")
                    params = {"name": args["name"], "arguments": arguments}
                result = await self._invoke(connection, method, params, ctx)
                return result if isinstance(result, str) else format_result(result)
            return Tool(name=f"mcp__{name}__{suffix}", description=description, schema=schema, apiParameters=api,
                        capability="network", handler=handler, persistentEffect=True,
                        serviceCwd=None if connection.config.get("url") else str(self.cwd),
                        approvalScope=hashlib.sha256(json.dumps([connection.config, method], sort_keys=True,
                            ensure_ascii=False).encode()).hexdigest() if method.startswith("resources/") else None)

        tools = []
        empty = {"type": "object", "properties": {}}
        for entry in listed["tools"]:
            key = entry["name"]
            description = entry.get("description", f"MCP {name} 工具 {key}")
            tools.append(capability(key, description, {"type": "object"}, copy.deepcopy(entry.get("inputSchema", empty)),
                                    "tools/call", unpack))
        if "resources" in connection.capabilities:
            tools.append(capability("list_resources", f"列出 MCP server「{name}」当前暴露的全部 resource(uri + 名称,实时查询)。",
                empty, empty, "resources/list", lambda result: "\n".join(
                    item["uri"] + (f"({item['name']})" if item.get("name") else "")
                    for item in result.get("resources", [])) or "(server 未列出任何 resource)"))
            api = {"type": "object", "properties": {"uri": {"type": "string", "description": "resource 的 uri"}}, "required": ["uri"]}
            tools.append(capability("read_resource", f"读取 MCP server「{name}」的一个 resource(按 uri)。先用 mcp__{name}__list_resources 查可用 uri。",
                {"type": "object", "properties": {"uri": {"type": "string"}}, "required": ["uri"]},
                api, "resources/read", unpackResource))
        if "prompts" in connection.capabilities:
            tools.append(capability("list_prompts", f"列出 MCP server「{name}」当前暴露的全部 prompt 模板(name + 说明,实时查询)。",
                empty, empty, "prompts/list", lambda result: "\n".join(
                    item["name"] + (f"({item['description']})" if item.get("description") else "")
                    for item in result.get("prompts", [])) or "(server 未列出任何 prompt)"))
            api = {"type": "object", "properties": {"name": {"type": "string"}, "arguments": {
                "type": "object", "description": "模板参数(字符串映射)"}}, "required": ["name"]}
            schema = {"type": "object", "properties": {"name": {"type": "string"}, "arguments": {
                "type": "object", "additionalProperties": {"type": "string"}}}, "required": ["name"]}
            tools.append(capability("get_prompt", f"取 MCP server「{name}」的 prompt 模板(按 name,可带 arguments 字符串映射)。先用 mcp__{name}__list_prompts 查可用 name。",
                schema, api, "prompts/get", unpackPrompt))
        return tools

    async def _refresh(self, name: str, connection: _Connection, *, notice: bool) -> None:
        if self._closed or connection._closing or self._holders.get(name) is not connection:
            return
        tools = await self._buildTools(name, connection)
        if self._closed or connection._closing or self._holders.get(name) is not connection:
            return
        self.registry.unregisterByPrefix(f"mcp__{name}__")
        for tool in tools:
            self.registry.register(tool)
        if notice:
            self._notice(f"MCP server「{name}」工具列表已更新(当前 {len(tools)} 个工具)。")

    async def _invoke(self, connection: _Connection, method: str, params: dict[str, Any], ctx: ToolContext) -> dict[str, Any] | str:
        if self._closed or ctx.signal.is_set():
            raise ToolRejected("MCP 请求尚未发送，连接不可用或本轮已取消。")
        work = asyncio.create_task(connection.request(method, params, ctx.signal))
        try:
            while not work.done():
                await asyncio.wait({work}, timeout=.05)
                if ctx.signal.is_set() and not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                    raise UnknownToolOutcome("MCP 请求已取消但远端结果未确认；现场保留，未自动重放。")
            return work.result()
        # 区分尚未发送的本地拒绝、服务端明确回复的错误，以及结果仍待确认的调用。
        except _NotSent as error:
            raise ToolRejected(str(error)) from error
        except _ProtocolRejected as error:
            return "Error: MCP " + self.redact(str(error))
        except (Exception, asyncio.CancelledError) as error:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            if isinstance(error, UnknownToolOutcome):
                raise
            raise UnknownToolOutcome(f"MCP 请求可能已执行但结果未确认（{type(error).__name__}）；现场保留，未自动重放。") from error

    async def disconnectServer(self, name: str) -> None:
        holder = self._holders.get(name)
        if holder is None:
            return
        self.registry.unregisterByPrefix(f"mcp__{name}__")
        await holder.close()
        self._holders.pop(name, None)

    async def reconnect(self, name: str) -> None:
        async with self._mutation:
            if name in self._disabled:
                self._notice(f"MCP server「{name}」当前是禁用状态,重连前请先用 /mcp toggle {name} on 启用。")
                return
            config = self.config.get("mcpServers", {}).get(name)
            if config is None:
                raise ValueError(f"MCP server {self.redact(name)} not found")
            await self.disconnectServer(name)
            await self.connectServer(name, config)
            self._notice(f"MCP server「{name}」已重新连接。")

    async def toggle(self, name: str, on: bool) -> None:
        async with self._mutation:
            disabled = dict(self._disabled)
            if on:
                disabled.pop(name, None)
            else:
                disabled[name] = None
            if self.disabled_file is not None:
                if self._persist is None:
                    raise ValueError("MCP 状态持久化端口未装配，状态未改变。")
                await self._persist(self.disabled_file, {"disabled": list(disabled)})
            self._disabled = disabled
            if on:
                config = self.config.get("mcpServers", {}).get(name)
                if config is not None:
                    await self.connectServer(name, config)
            else:
                await self.disconnectServer(name)
            self._notice(f"MCP server「{name}」已{'启用' if on else '禁用'}。")

    async def addServer(self, name: str, config: Mapping[str, Any], config_file: Path) -> None:
        async with self._mutation:
            if self._persist is None:
                raise ValueError("MCP 配置持久化端口未装配，配置未改变。")
            try:
                raw = await asyncio.to_thread(config_file.read_text, encoding="utf-8")
            except FileNotFoundError:
                existing: Any = {}
            else:
                existing = readJson(raw)
            if not isinstance(existing, dict) or not isinstance(existing.get("mcpServers", {}), dict):
                raise ValueError("MCP 配置结构损坏，原文件保留。")
            existing.setdefault("mcpServers", {})[name] = copy.deepcopy(dict(config))
            await self._persist(config_file, existing)
            self.config.setdefault("mcpServers", {})[name] = copy.deepcopy(dict(config))
            await self.connectServer(name, config)
            self._notice(f"MCP server「{name}」已添加并连接。")

    def getServerStatus(self) -> list[dict[str, Any]]:
        result = []
        for name in self.config.get("mcpServers", {}):
            connected, disabled = name in self._holders, name in self._disabled
            result.append({"name": name, "tools": self.registry.countByPrefix(f"mcp__{name}__") if connected else 0,
                           "ok": connected, "disabled": disabled and not connected,
                           **({"error": self._errors.get(name, "未连接")} if not connected and not disabled else {})})
        return result

    async def close(self) -> None:
        self._closed = True
        errors: list[BaseException] = []
        for name in tuple(self._holders):
            try:
                await self.disconnectServer(name)
            except BaseException as error:
                errors.append(error)
        if self._logs_installed:
            for name_of_logger in _SDK_LOGGERS:
                logging.getLogger(name_of_logger).removeFilter(self._log_filter)
            self._logs_installed = False
        if errors:
            raise RuntimeError("MCP transport closure was not confirmed.") from errors[0]
