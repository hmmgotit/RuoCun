"""用合成账户和本地服务验证 Responses 路由在同一对话中的工具往返。

演示保留正式端点的路径判定，再把 HTTP 传输定向到回环服务。记录服务收到的请求、发出的 SSE 事件和客户端转换后的结果，方便逐层核对。
"""

from __future__ import annotations

import json
import socket
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from .chat_demo import DemoServer, demo_options
from .client import client, responses


class ResponsesDemoError(RuntimeError):
    """演示配置、凭据或路由条件无效。"""


# 演示的合成事件面向固定的两轮对话。
_REASONING: dict[str, Any] = {
    "type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ciphertext",
}
_CALL_ARGUMENTS = '{"path":"中文.ts"}'
_CALL: dict[str, Any] = {
    "type": "function_call", "id": "fc_1", "call_id": "call_1",
    "name": "Read", "arguments": _CALL_ARGUMENTS,
}
_ANSWER: dict[str, Any] = {
    "type": "message", "content": [{"type": "output_text", "text": "完成"}],
}
_USAGE: dict[str, Any] = {
    "input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
    "input_tokens_details": {"cached_tokens": 80},
}
_TOOLS: list[dict[str, Any]] = [{
    "type": "function", "function": {
        "name": "Read", "description": "读取", "parameters": {"type": "object"},
    },
}]


def _completed(output: list[dict[str, Any]], *extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [*extra, {"type": "response.completed",
                     "response": {"output": output, "usage": _USAGE}}]


def _turn_events() -> list[list[dict[str, Any]]]:
    """为指定回合构造合成 Responses 事件。"""
    first = _completed([_REASONING, _CALL],
        {"type": "response.output_item.added", "output_index": 1,
         "item": {**_CALL, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "output_index": 1,
         "delta": '{"path":'},
        {"type": "response.function_call_arguments.delta", "output_index": 1,
         "delta": '"中文.ts"}'},
        {"type": "response.output_item.done", "output_index": 1, "item": _CALL},
    )
    second = _completed([_ANSWER],
        {"type": "response.output_text.delta", "delta": "完成"},
    )
    return [first, second]


def _encode_responses_sse(events: list[dict[str, Any]]) -> bytes:
    """将 Responses 事件编码为使用 CRLF 的 SSE 字节。"""
    parts: list[str] = []
    for event in events:
        parts.append("event: " + str(event["type"]) + "\r\ndata: "
                     + json.dumps(event, ensure_ascii=False) + "\r\n\r\n")
    return "".join(parts).encode("utf-8")


class SyntheticResponsesServer(DemoServer):
    def __init__(self, turns: list[list[dict[str, Any]]]) -> None:
        super().__init__(17)
        self.turns = turns

    def payload(self, turn: int) -> bytes:
        return self.sse_bytes(turn)

    def sse_bytes(self, turn: int) -> bytes:
        events = self.turns[min(turn - 1, len(self.turns) - 1)]
        return _encode_responses_sse(events)


def _loopback_transport(port: int) -> client.Transport:
    """将请求转到本地服务，并把收到的响应按 17 字节分片交回客户端。"""
    def transport(url: str, headers: dict[str, str], body: bytes) -> client.HttpResponse:
        # 先按正式地址检查 Responses 路由，再将有效的路径转往回环服务。
        if url != responses.RESPONSES_ENDPOINT:
            raise ResponsesDemoError("transport 收到非 Responses 端点 URL")
        local_url = f"http://127.0.0.1:{port}/responses"
        request = urllib.request.Request(
            local_url, data=body, headers=headers, method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            status = int(response.status)
        chunks = [raw[i:i + 17] for i in range(0, len(raw), 17)]
        return client.HttpResponse(status, {}, tuple(chunks))

    return transport


def run_responses_demo(
    config_dir: str | Path,
    prompt: str,
    *,
    environ: Mapping[str, str] | None = None,
    model_override: str | None = None,
) -> dict[str, Any]:
    env, resolved, opts = demo_options(config_dir, [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,test"}},
    ], environ, model_override, ResponsesDemoError, require_responses=True)
    model = opts["model"]
    turns = _turn_events()
    server = SyntheticResponsesServer(turns)
    with server.serving() as thread:
        port = int(server.server_address[1])
        transport = _loopback_transport(port)
        first = client.streamChat({**opts, "tools": _TOOLS}, transport=transport, env=env)
        # 第二次请求保留第一轮的响应项和工具结果，不再提供工具。
        opts["messages"] = [*opts["messages"], first.message,
                            {"role": "tool", "tool_call_id": "call_1", "content": "文件内容"}]
        second = client.streamChat(opts, transport=transport, env=env)
        results = first, second
        captured = list(server.captured)
        wire_ok = len(captured) == len(results) and all(
            entry.get("path") == "/responses" and entry.get("body") == result.request_body
            for entry, result in zip(captured, results, strict=True))
    try:
        socket_fileno = server.socket.fileno()
    except OSError:
        socket_fileno = -1
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            port_listening = True
    except OSError:
        port_listening = False

    return {
        "status": second.status,
        "route": "responses",
        "route_criteria": {
            "base_url": resolved["baseUrl"], "model": model,
            "uses_responses": True,
            "endpoint": responses.RESPONSES_ENDPOINT,
        },
        "answer": second.message.get("content"),
        # 保留服务端接到的请求体，便于核对编码后的内容。
        "request_golden": [result.request_body for result in results],
        # 保留服务端发出的事件序列，便于核对协议输入。
        "responses_events_golden": turns,
        # 保留客户端转换后的事件，便于查看统一接口的解析结果。
        "event_golden": [{"deltas": result.deltas, "finish_reason": result.finish_reason,
                          "usage": result.usage, "message": result.message} for result in results],
        "server_captured": captured,
        "wire_request_validated": wire_ok,
        "configured_base_url": resolved["baseUrl"],
        "local_endpoint": f"http://127.0.0.1:{port}/responses",
        "model": model,
        "provider": resolved["provider"],
        "selection": "native",
        "server_closed": not thread.is_alive(),
        "server_socket_fileno": socket_fileno,
        "port_not_listening": not port_listening,
        "port": port,
    }
