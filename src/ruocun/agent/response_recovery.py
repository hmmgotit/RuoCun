"""仅在请求副本中引用草稿。只有核验后的正文可以进入正式历史。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from ..client.types import ChatMessage
from ..memory.project_projection import mark_derived, memory_versions
from ..tools.staged_write import StagedWrite

# 仅限当前恢复操作触发的摘要。子线程和并行子代理各自使用调用方上下文。
summary_reservation: ContextVar[Callable[[], bool] | None] = ContextVar("summary_reservation", default=None)


_ANCHOR_SIZE = 128
_MIN_OVERLAP = 64


class RecoveryBudget:
    """同一用户回合共享。子代理最多花 15 次，主代理可用其余全部余额。"""

    def __init__(self, used: int = 0, children: int = 0) -> None:
        self.used = used
        self.children = children
        self._lock = Lock()

    def restore(self, checkpoint: dict[str, Any]) -> None:
        # 各代理记录的是同一组累积计数，取最新值，不能重置或相加。
        with self._lock:
            self.used = max(self.used, checkpoint["used"])
            self.children = max(self.children, checkpoint["children"])

    def take(self, step: ResponseRecovery, child: bool) -> bool:
        with self._lock:
            if step.attempts >= 5 or self.used >= 20 or (child and self.children >= 15):
                return False
            step.attempts += 1
            self.used += 1
            self.children += int(child)
            return True


@dataclass
class ResponseRecovery:
    text: str = ""
    attempts: int = 0
    stalled: int = 0
    network: bool = False
    tools: bool = False
    duplicate: bool = False
    restarted: bool = False
    minimal: bool = False
    effects: set[str] = field(default_factory=set)
    checking: bool = False
    stage: StagedWrite = field(default_factory=StagedWrite)
    sources: list[list[str]] = field(default_factory=list)

    def remember_batch(self, messages: list[ChatMessage]) -> None:
        """工具回执核验后接续时，旧版检查点没有生成步骤的操作指纹。"""
        self.checking = True
        for message in reversed(messages):
            if message.get("role") == "user":
                break
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or ():
                    function = call.get("function", {})
                    self.effects.add(effect_key(function.get("name", ""), function.get("arguments", "")))

    def projection(self, tail_size: int) -> Callable[[list[ChatMessage], Callable[[list[ChatMessage]], list[ChatMessage]]], list[ChatMessage]]:
        # 在每一次实际发送前用同一权限视图核对草稿来源。临时指令也可能带有尾文。
        prior = [(key, version) for key, version in self.sources]
        withdrawn = False

        def project(messages: list[ChatMessage], view: Callable[[list[ChatMessage]], list[ChatMessage]]) -> list[ChatMessage]:
            nonlocal withdrawn
            if tail_size and prior:
                probe = {"role": "system", "content": mark_derived("ok", prior)}
                if withdrawn or view([probe])[0]["content"] != "ok":
                    withdrawn = True
                    self.text = ""
                    self.stage = StagedWrite()
                    self.tools = False
                    self.restarted = True
                    messages = messages[:-tail_size]
            sources = dict.fromkeys([*(prior if not withdrawn else []), *memory_versions(messages)])
            self.sources = [list(pair) for pair in sources]
            return view(messages)

        return project

    def draft(self) -> ChatMessage:
        message: ChatMessage = {"role": "assistant", "content": self.text}
        if self.sources:
            message["ruocun_history_refs"] = self.sources
        return message

    def checkpoint(self, budget: RecoveryBudget, turns: int, restarts: int) -> dict[str, Any]:
        # 每次异常只留已确认的正文，绝不保存半截参数或分段文件。
        return {"text": self.text, "attempts": self.attempts, "tools": self.tools,
                "stalled": self.stalled, "used": budget.used, "children": budget.children,
                "turns": turns, "restarts": restarts, "effects": sorted(self.effects),
                "checking": self.checking, "sources": self.sources}

    @property
    def active(self) -> bool:
        return bool(self.text or self.tools or self.restarted)

    @property
    def rewriting(self) -> bool:
        return self.stalled >= 2

    @property
    def anchor(self) -> str:
        return self.text[-_ANCHOR_SIZE:]

    def instruction(self) -> str:
        if self.duplicate:
            return ("本次恢复重复了已有回执的操作，本批没有派发。请核对原工具结果，"
                    "写文件先用 Read 核实现状。不要重复已完成、已拒绝或结果不明的操作。")
        if self.tools:
            smaller = "上次拆分仍失败，请改用更小的单步操作。" if self.stalled >= 2 else ""
            return ("上一批工具调用在生成时中断，整批尚未派发。请拆分任务，每次只提交一个完整的小操作。"
                    "已有的工具结果继续有效，勿重复已完成的操作。已有文件优先使用局部 Edit。" + smaller)
        if not self.text:
            return "上次模型响应中断，请继续原任务。"
        if self.rewriting:
            return "请按原任务重新生成完整回答，不再接续中断片段。"
        if self.stalled:
            tail = min(self.line_tails(), key=lambda s: abs(len(s) - _ANCHOR_SIZE), default=self.anchor)
            return ("上次未能对齐。请从下列片段的第一行开始，先逐字输出整个片段一次，再直接续写。"
                    "保留所有缩进和换行，最后半行也要复制。不要添加前言或代码围栏。\n" + tail)
        return "上次回答中断。请逐字复述下列末尾片段并直接续写，保持原格式，不添加前言。\n" + self.anchor

    def tails(self) -> Iterator[str]:
        # 优先固定尾文。失配后按从长到短尝试附近行首，保留缩进和换行。
        yield self.anchor
        yield from self.line_tails()

    def echo_tails(self) -> Iterator[str]:
        # 短草稿可能本来就需要重复字符，不能据此认定为二次复述。
        if len(self.text) >= _MIN_OVERLAP:
            yield from self.tails()

    def line_tails(self) -> Iterator[str]:
        end = len(self.text)
        anchor_size = len(self.anchor)
        for start in range(max(0, end - 2 * _ANCHOR_SIZE), end - _MIN_OVERLAP + 1):
            if (not start or self.text[start - 1] == "\n") and end - start != anchor_size:
                yield self.text[start:]

    def merge(self, content: str) -> str | None:
        if self.rewriting:
            return content if content and not self.text.startswith(content) else None
        for overlap in self.tails():
            if not content.startswith(overlap):
                continue
            if overlap != self.anchor and (overlap.isspace()
                    or self.text.find(overlap) != len(self.text) - len(overlap)
                    or content.find(overlap, 1) != -1):
                return None
            suffix = content[len(overlap):]
            if not suffix or any(suffix.startswith(tail) for tail in self.echo_tails()):
                return None
            return self.text + suffix
        return None


def effect_key(name: str, raw: str) -> str:
    """仅保留已派发操作的指纹，跨过后台投递、只读核验和上下文压缩。"""
    try:
        args = json.loads(raw)
    except (TypeError, ValueError):
        args = raw
    if name == "Bash" and isinstance(args, dict):
        args = {k: v for k, v in args.items() if k not in {"description", "timeout_ms", "timeout"}}
    return hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
