"""单个任务的一次性项目导航提示，从工具回执收集本题已使用的目标。"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..memory.history_evidence import task_history_query
from ..memory.memory_audit import MemoryAuditSink
from ..memory.project_clues import command_key, command_parts
from ..memory.project_navigation import matches_repository
from ..memory.project_store import ProjectMemory, ProjectRecord
from ..memory.project_test_invocation import pytest_launcher
from ..memory.retrieval import TaskRecallResult
from ..memory.secrets import redactSecrets
from ..tools.types import ToolContext

_FAILED_TEST = re.compile(r"(?im)^\s*(?:FAILED|ERROR)\s+(\S+::\S+)")
_ERROR = re.compile(r"(?im)^\s*(?:E\s+)?((?:[\w.]+(?:Error|Exception)|Error|fatal|error\[\w+\]):\s*[^\n]{1,240})")
_SYMBOL = re.compile(r"(?m)^(?:[^\n:]+:\d+[:-]|\d+\t)?\s*(?:(?:export|async|public|private|static)\s+)*"
                     r"(?:class|def|func|function|interface|struct|enum|fn)\s+([A-Za-z_]\w{1,79})\b")
_MISSING = re.compile(r"No such file or directory|FileNotFoundError|\[WinError [23]\]|找不到指定|文件不存在", re.I)


def _attempted_key(tool: str, raw: str, root: Path) -> str:
    try:
        args = json.loads(raw)
        if tool == "Read":
            relative = (root / Path(args["path"])).resolve().relative_to(root)
            return "path:" + relative.as_posix()
        if tool == "Bash" and "test" in args:
            test = args["test"]
            return command_key(test["cwd"], test["argv"])
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        pass
    return ""


def _action_outcome(row: ProjectRecord, used_key: str, attempted_key: str, content: str, exit_code: int | None) -> str:
    key = row.navigation_key()
    if key == used_key and key:
        if exit_code is None:
            return "path_read" if key.startswith("path:") else "test_attempt"
        previous = re.fullmatch(r"\[exit (-?\d+)\]", row.condition)
        if previous and exit_code != int(previous[1]):
            return "test_result_changed"
        return "test_executed"
    if key and key == attempted_key:
        return "path_missing" if key.startswith("path:") and _MISSING.search(content) else "unconfirmed"
    if row.kind == "command_clue" and used_key.startswith("command:"):
        old = command_parts(row.text)
        current = command_parts(used_key.removeprefix("command:"))
        if old and current and old[0] == current[0] == ".":
            launcher = pytest_launcher(old[1])
            if launcher and launcher == pytest_launcher(current[1]):
                return "test_entry_attempt" if exit_code is None else "test_entry_used"
    return "different_action"


@dataclass
class TaskClueRecall:
    project: ProjectMemory
    input_id: str
    query: str
    max_items: int = 2
    max_chars: int = 2400
    clue_readable: Callable[[str], bool] | None = None
    pending: TaskRecallResult = field(default_factory=TaskRecallResult, init=False)
    trigger: str = field(default="", init=False)
    trigger_call: str = field(default="", init=False)
    evidence: str = field(default="", init=False)
    used_keys: set[str] = field(default_factory=set, init=False)
    sent_ids: set[str] = field(default_factory=set, init=False)
    sent_rows: list[ProjectRecord] = field(default_factory=list, init=False)
    candidates: list[ProjectRecord] = field(default_factory=list, init=False)
    observed_calls: set[str] = field(default_factory=set, init=False)
    request: int = field(default=0, init=False)

    async def opening(self) -> TaskRecallResult:
        if self.trigger:
            return TaskRecallResult()
        self.trigger = "opening"
        return await self._lookup(self.query)

    async def _lookup(self, query: str) -> TaskRecallResult:
        from ..memory.project_search import buildProjectClueRecall

        self.pending = await buildProjectClueRecall(self.project, query, maxItems=self.max_items,
                                                     maxChars=self.max_chars, exclude_keys=self.used_keys,
                                                     clue_readable=self.clue_readable)
        self.candidates.clear()
        for identity, version in self.pending.versions:
            row = self.project.get(identity)
            if row is not None and str(row.version) == version:
                self.candidates.append(row)
        return self.pending

    def observe(self, *, call_id: str, tool: str, content: str, used_key: str = "", attempted_key: str = "",
                exit_code: int | None = None, symbols: Sequence[str] = ()) -> None:
        if used_key:
            self.used_keys.add(used_key)
        if self.trigger != "opening" or self.sent_ids or self.trigger_call:
            return
        signals = list(symbols)
        rejected = content.startswith("Error:") and any(reason in content[:160] for reason in
                    ("工具未执行", "此调用未执行", "工具参数无效", "未注册的工具", "未获授权访问", "权限确认未完成"))
        if not rejected and tool in {"Read", "Grep", "Bash", "RemoteCheck"}:
            sample = content[:8192] + ("\n" + content[-8192:] if len(content) > 8192 else "")
            if tool == "Grep" or tool == "Bash" and used_key.startswith("path:"):
                signals.extend(_SYMBOL.findall(sample))
            if tool != "Read" or not used_key:
                signals += _FAILED_TEST.findall(sample) + _ERROR.findall(sample)
            if _MISSING.search(sample) and attempted_key.startswith("path:") and not used_key:
                signals.append(attempted_key.removeprefix("path:"))
        for signal in signals:
            signal = redactSecrets(signal.strip())[:256]
            if signal and signal.casefold() not in self.query.casefold():
                self.trigger_call, self.evidence = call_id, signal
                break

    def record_tool(self, ctx: ToolContext, call: dict[str, Any], content: str, audit: MemoryAuditSink) -> None:
        call_id, function = call["id"], call["function"]
        tool = function["name"]
        root = self.project.cwd
        if Path(ctx.executionRoot).resolve() != root:
            for row in self.sent_rows:
                audit.clue_action(self.input_id, self.request, row.id, call_id, tool, "different_workspace")
            return
        read = (ctx.projectReadReceipts or {}).get(call_id) if tool in {"Read", "Grep"} else None
        check = (ctx.projectTestReceipts or {}).get(call_id) if tool == "Bash" else None
        used_key = ""
        exit_code = None
        symbols: tuple[str, ...] = ()
        if call_id not in self.observed_calls:
            if read is not None and read.workspace == str(root):
                used_key, symbols = "path:" + read.path, read.symbols
            elif check is not None and check.workspace == str(root):
                used_key, exit_code = command_key(check.cwd, check.argv), check.exit_code
        self.observed_calls.add(call_id)
        attempted = _attempted_key(tool, function["arguments"], root) if self.sent_rows else ""
        self.observe(call_id=call_id, tool=tool, content=content, used_key=used_key,
                     attempted_key=attempted, exit_code=exit_code, symbols=symbols)
        for row in self.sent_rows:
            outcome = _action_outcome(row, used_key, attempted, content, exit_code)
            audit.clue_action(self.input_id, self.request, row.id, call_id, tool, outcome, exit_code)

    async def followup(self) -> TaskRecallResult:
        if self.trigger != "opening" or not self.trigger_call or self.sent_ids:
            return TaskRecallResult()
        self.trigger = "followup"
        original = task_history_query(self.query)
        if not original or not matches_repository(original, self.project.cwd):
            return TaskRecallResult()
        return await self._lookup(self.evidence)

    def mark_sent(self, ids: Collection[str]) -> None:
        """记录最终出站投影中保留的版本。不会将候选误计为送达。"""
        self.sent_rows.clear()
        for row in self.candidates:
            if row.id in ids:
                self.sent_ids.add(row.id)
                self.sent_rows.append(row)
        self.candidates.clear()
        self.pending = TaskRecallResult()
