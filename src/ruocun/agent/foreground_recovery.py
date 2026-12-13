"""Determine whether a saved foreground tool batch can hand off to the model."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..session.contract import AcceptedInput, RecoveryView, ToolRecord
from ..session.inputs import isHumanSubmission, originalInput
from ..session.messages import projectToolResult


def recoveryBinding(key: str, *settings: Any) -> str:
    payload = json.dumps(settings, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hmac.new(key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class ForegroundRecovery:
    original: AcceptedInput
    turns: int
    latest: int
    calls: list[str]
    owner_epoch: int


def matchForegroundRecovery(view: RecoveryView, messages: Sequence[dict[str, Any]],
                            binding: str) -> ForegroundRecovery | None:
    marker = view.foreground_recovery
    if not isinstance(marker, dict) or marker.get("binding") != binding or view.checkpoint is None:
        return None
    turns, calls, epoch = marker.get("turns"), marker.get("calls"), marker.get("owner_epoch")
    if type(turns) is not int or turns <= 0 or type(epoch) is not int or not isinstance(calls, list) or not calls:
        return None
    if not all(isinstance(call, str) for call in calls) or len(set(calls)) != len(calls):
        return None
    latest = next((index for index in range(len(messages) - 1, -1, -1)
                   if messages[index].get("role") != "tool"), -1)
    if latest < 0 or messages[latest].get("role") != "assistant":
        return None
    assistant_calls = messages[latest].get("tool_calls", [])
    if [call.get("id") for call in assistant_calls] != calls:
        return None
    original = next((item for item in reversed(view.checkpoint.accepted_inputs) if item.state == "consumed"), None)
    if original is None or original.input_id != marker.get("input") or not isHumanSubmission(original.payload):
        return None
    return ForegroundRecovery(original, turns, latest, calls, epoch)


def _unsettled(view: RecoveryView) -> bool:
    return bool(view.pending_events or view.missing_attachments or any(run.status == "unknown" for run in view.runs))


def recoverForegroundBatch(view: RecoveryView, messages: Sequence[dict[str, Any]], binding: str,
                           max_turns: float) -> tuple[AcceptedInput, int] | None:
    saved = matchForegroundRecovery(view, messages, binding)
    if saved is None or saved.turns >= max_turns or _unsettled(view):
        return None
    calls, latest = saved.calls, saved.latest
    assistant_calls = messages[latest].get("tool_calls", [])
    records = {record.tool_ref.tool_call_id: record for record in view.tool_records if record.tool_ref.scope == "main"}
    runs = {run.run_ref: run for run in view.runs}
    supported = False
    for call, request in zip(calls, assistant_calls, strict=True):
        record = records.get(call)
        fn = request.get("function", {})
        script = fn.get("arguments")
        if (record is None or record.intent is None or record.state != "result_committed"
                or record.result is None or record.decision_ref is not None or record.name != fn.get("name")
                or record.intent.owner_epoch != saved.owner_epoch or not isinstance(script, str)
                or hashlib.sha256(script.encode("utf-8")).hexdigest() != record.intent.args_digest):
            return None
        if record.name in {"Write", "Edit"}:
            supported = True
            if record.file_evidence is None:
                return None
        elif record.name == "Bash":
            run = runs.get(record.intent.run_ref)
            if (run is None or run.kind != "shell" or run.snapshot.get("storage_link_version") != 1
                    or run.cancel_requested or run.status not in {"completed", "failed", "failed-before-grant"}
                    or run.snapshot.get("resolved_by_user") or run.snapshot.get("recovery_material_accepted")
                    or run.status != "failed-before-grant" and not run.snapshot.get("receipt_digest")):
                return None
            supported = True
        elif record.intent.side_effect:
            return None
    projected = {message.get("tool_call_id"): message for message in messages[latest + 1:]}
    if not supported or projected.keys() != set(calls) or len(messages) - latest - 1 != len(calls):
        return None
    for call in calls:
        result = records[call].result
        if result is None or projected[call].get("content") != projectToolResult(result, call).get("content"):
            return None
    return saved.original, saved.turns


def pendingEditForRecovery(saved: ForegroundRecovery, view: RecoveryView,
                           messages: Sequence[dict[str, Any]]) -> ToolRecord | None:
    pending = [record for record in view.tool_records if record.state != "result_committed"]
    if len(pending) != 1 or _unsettled(view):
        return None
    record, = pending
    call_id = record.tool_ref.tool_call_id
    intent = record.intent
    if (record.tool_ref.scope != "main" or call_id not in saved.calls or record.name != "Edit"
            or record.state != "outcome_unknown" or record.decision_ref is not None or intent is None
            or intent.owner_epoch != saved.owner_epoch or not intent.side_effect
            or (record.file_observation or {}).get("status") != "conflict"
            or not (record.file_evidence or {}).get("edit_merge")):
        return None
    function = messages[saved.latest]["tool_calls"][saved.calls.index(call_id)]["function"]
    script = function.get("arguments")
    if (function.get("name") != "Edit" or not isinstance(script, str)
            or hashlib.sha256(script.encode("utf-8")).hexdigest() != intent.args_digest):
        return None
    return record


def describeForegroundRecovery(saved: ForegroundRecovery, view: RecoveryView,
                               messages: Sequence[dict[str, Any]]) -> tuple[str, str]:
    """从原任务的已保存工具记录提取有限交接信息。"""
    requested = originalInput(saved.original.payload)
    if isinstance(requested, list):
        requested = "\n".join(str(part.get("text", "")) for part in requested if part.get("type") == "text")
    first = next((index for index in range(saved.latest, -1, -1) if messages[index].get("role") == "user"), 0)
    batch_ids = {call.get("id") for message in messages[first:saved.latest + 1]
                 for call in message.get("tool_calls", [])}
    records = [record for record in view.tool_records
               if record.tool_ref.scope == "main" and record.tool_ref.tool_call_id in batch_ids]
    completed = [record for record in records if record.state == "result_committed" and record.result is not None]
    progress = f"原回合已保存 {len(completed)} 条工具结果。"
    if completed:
        progress += " 涉及工具：" + "、".join(sorted({record.name for record in completed})) + "。"
    lines = [f"原任务：{requested[:4000]}", progress]
    for record in completed[-6:]:
        assert record.result is not None
        content = projectToolResult(record.result, record.tool_ref.tool_call_id).get("content", "")
        lines.append(f"已保存 {record.name} 的回执：{str(content)[:850]}")
    for record in [item for item in records if item.state != "result_committed"][-8:]:
        path = str((record.file_evidence or {}).get("relative_path", ""))[:500]
        reason = (record.file_observation or {}).get("reason", "执行结果待核实。")
        lines.append(f"未决 {record.name} {path}：{reason}")
    if view.missing_attachments:
        lines.append("原任务有缺失的附件。")
    return "\n".join(lines), progress
