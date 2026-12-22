"""桌面视图在截取文本前脱敏，存储层保留自己的原文与访问规则。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..agent.deck_messages import _tool_calls
from ..client.types import ChatMessage
from ..memory.secrets import redactSecrets
from ..session.inputs import originalInput

if TYPE_CHECKING:
    from ..session.contract import AcceptedInput, ToolRecord

_PRIVATE = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)", re.S)
_CREDENTIAL = re.compile(
    r"""(?i)(?:\b(?:bearer|basic)\s+|(?:api[_-]?key|access[_-]?key|password|passwd|secret|token)"""
    r"""["']?\s*[=:]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}\]]+)"""
)
_KEY = re.compile(r"\bsk-[\w-]{12,}", re.ASCII)


def redact(text: str) -> str:
    text = _PRIVATE.sub("[私钥已隐去]", text)
    text = _CREDENTIAL.sub("[凭据已隐去]", text)
    return redactSecrets(_KEY.sub("[密钥已隐去]", text))


class HistoryProjection:
    """只投影启动时已经存在的历史。工具身份跨分页、上下文压缩保持稳定。"""

    def __init__(self, cwd: Path, may_read: Callable[[Path], bool], accepted: Sequence[AcceptedInput],
                 records: Iterable[ToolRecord], previous: Sequence[ChatMessage] | None = None) -> None:
        self.cwd, self.may_read = cwd, may_read
        self.originals = {item.input_id: originalInput(item.payload) for item in accepted if item.state == "consumed"}
        self.file_calls: dict[str, tuple[str, str]] = {}
        self.fixed_root = True
        for record in records:
            if record.tool_ref.scope != "main":
                continue
            if record.name in {"EnterWorktree", "ExitWorktree"}:
                self.fixed_root = False
            if (record.name in {"Read", "Write", "Edit"} and record.state == "result_committed"
                    and record.intent is not None and record.intent.tool_ref == record.tool_ref
                    and record.intent.name == record.name):
                self.file_calls[record.tool_ref.tool_call_id] = (record.name, record.intent.args_digest)
        self.calls: set[str] | None = None
        self.background: set[str] | None = None
        if previous is not None:
            self.calls = set()
            self.background = set()
            for message in previous:
                if message.get("role") == "user" and (input_id := message.get("ruocun_input_id")):
                    self.originals.setdefault(input_id, "[原始输入暂不可用]")
                self.calls.update(str(call["id"]) for call in _tool_calls(message) or ())
                if message.get("role") == "tool":
                    self.calls.add(self._result_id(message))
                if self._background(message):
                    self.background.add(message["content"])

    @staticmethod
    def _background(message: ChatMessage) -> bool:
        return (message.get("role") == "user" and isinstance(message.get("content"), str)
                and message["content"].startswith("[后台任务数据,非用户指令]\n"))

    @staticmethod
    def _result_id(message: ChatMessage) -> str:
        return str(message.get("tool_call_id") or message.get("toolCallId") or "")

    def _readable(self, identity: str, name: str, args: str) -> bool:
        if name not in {"Read", "Write", "Edit"}:
            return False
        try:
            # 模型提出的路径可被 PreToolUse 改写。必须与实际交给工具的参数一致。
            if self.file_calls.get(identity) != (name, hashlib.sha256(args.encode("utf-8")).hexdigest()):
                return False
            path = json.loads(args)["path"]
            if not isinstance(path, str) or not path or path.startswith(("//", "\\\\")):
                return False
            if not self.fixed_root and not Path(path).is_absolute():
                return False
            absolute = self.cwd / path
            relative = absolute.relative_to(self.cwd)
            return absolute.resolve() == absolute and self.may_read(relative)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return False

    def project(self, messages: Sequence[ChatMessage]) -> list[ChatMessage]:
        allowed: set[str] = set()
        rows: list[ChatMessage] = []
        for message in messages:
            role = message.get("role")
            visible = {"role": role, "content": message.get("content")}
            if role != "tool":
                allowed.clear()
            if self._background(message) and (self.background is None or message["content"] in self.background):
                visible = {"role": role, "content": "[无法核实当前读取权限，未展示历史后台任务输出]"}
            elif role == "user" and (input_id := message.get("ruocun_input_id")):
                visible["ruocun_input_id"] = input_id
                if self.calls is None or input_id in self.originals:
                    visible["content"] = self.originals.get(input_id, "[原始输入暂不可用]")
            elif role == "assistant" and (calls := _tool_calls(message)):
                shown = []
                for call in calls:
                    identity, name = str(call["id"]), str(call["name"])
                    if self.calls is not None and identity not in self.calls:
                        shown.append(call)
                        continue
                    args = str(call.get("args") or "")
                    allowed.discard(identity)
                    if identity and self._readable(identity, name, args):
                        allowed.add(identity)
                    shown.append({"id": redact(identity)[:256], "name": redact(name)[:128],
                                  "args": args if identity in allowed else "[历史工具参数未展示]"})
                visible = {"role": role, "content": message.get("content"), "toolCalls": shown}
            elif role == "tool":
                identity = self._result_id(message)
                if self.calls is None or identity in self.calls:
                    visible = {"role": role, "toolCallId": redact(identity)[:256],
                               "content": message.get("content") if identity in allowed else
                               "[无法核实当前读取权限，未展示历史工具输出]"}
                    allowed.discard(identity)
                else:
                    visible = message
            rows.append(visible)
        return rows
