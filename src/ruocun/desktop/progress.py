"""只在桌面进程内投影本轮可见进展，不缓存工具参数、输出或协议隐藏字段。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import Any, Literal

from ..trace import timestamp_ms
from ..utf16 import utf16_clip
from .preview import redact

ProgressStatus = Literal["running", "success", "failed", "denied", "cancelled", "returned", "sent", "submitted"]


class TurnProgress:
    def __init__(self, turn_id: str, input_id: str, redact_account: Callable[[str], str]) -> None:
        self.turn_id, self.input_id = turn_id, input_id
        self.started_at = timestamp_ms()
        self.ended_at: int | None = None
        self._redact = redact_account
        self._entries: deque[dict[str, Any]] = deque(maxlen=120)
        self._count = 0
        self._thinking: dict[str, Any] | None = None

    def end_thinking(self) -> None:
        if self._thinking is not None:
            self._thinking["endedAt"] = timestamp_ms()
            self._thinking = None

    def record(
        self, kind: Literal["update", "summary", "thinking", "tool", "agent"], text: str,
        call_id: str | None = None, *, status: ProgressStatus | None = None, agent_id: str | None = None,
    ) -> None:
        if self.ended_at is not None or not text:
            return
        # 后台代理事件可穿插在同一条流中。拼接后统一脱敏，不按轮耗时估算思考时长。
        limit = 18000 if kind == "thinking" else 4096
        if self._thinking is not None and self._thinking["kind"] == kind:
            old = self._thinking["text"]
            if len(old) < limit:
                self._thinking["text"] = old + text[:limit - len(old)]
            return
        if kind != "agent":
            self.end_thinking()
        safe_call = redact(self._redact(call_id))[:256] if call_id else None
        # 同一调用从执行中切换为终态，保留实际开始时间，不重复展示工具参数。
        if kind == "tool" and status and safe_call and safe_call == call_id:
            for previous in reversed(self._entries):
                if previous["kind"] == "tool" and previous.get("callId") == safe_call:
                    if previous.get("status") == "running":
                        previous["status"] = status
                        return
                    break
        self._count += 1
        entry = {"id": str(self._count), "at": timestamp_ms(), "kind": kind, "text": text[:limit]}
        if kind in ("summary", "thinking"):
            self._thinking = entry
        if safe_call:
            entry["callId"] = safe_call
        if status:
            entry["status"] = status
        if agent_id:
            entry["agentId"] = redact(self._redact(agent_id))[:256]
        self._entries.append(entry)

    def snapshot(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "turnId": self.turn_id, "inputId": self.input_id, "startedAt": self.started_at,
            "entries": [
                {**entry, "text": utf16_clip(redact(self._redact(entry["text"])),
                                            16000 if entry["kind"] == "thinking" else 2000, "…（已截断）")}
                for entry in self._entries if entry["text"].strip()
            ],
        }
        if self.ended_at is not None:
            result["endedAt"] = self.ended_at
        if self._count > len(self._entries):
            result["truncated"] = True
        return result
