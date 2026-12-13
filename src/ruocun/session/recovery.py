"""恢复已中断会话，补齐已知工具结果并接受用户提供的恢复证据。

Shell 管理器先核实仍可接管的 runner，之后本模块装载后台状态。旧操作的结果仍未知时保留未决，用户授权继续代理时才派发新运行。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import threading
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..json_codec import prettyJson
from ..platform.file_contract import AtomicFileError
from ..platform.windows.versioned_edit import EditVersionChanged, replaceVersionedFile
from ..tools.file_recovery import (
    EditRecoveryCandidate,
    prepareEditRecoveryMerge,
    verifyEditRecoveryMergeResult,
    verifyFileRecoveryEvidence,
)
from ..tools.paths import runFileIO
from .contract import (
    RecoveryDecision,
    RunRecord,
    RunRef,
    StoreError,
    ToolRecord,
    ToolRef,
)
from .messages import projectToolResult
from .sqlite_port import CommitUnconfirmedError, RollbackError

if TYPE_CHECKING:
    from ..agent.background_runtime import BackgroundRuntime
    from ..tools.managed_shell import ManagedShellManager
    from .conversation import Conversation
    from .session import Session


def attachmentToolRef(path: str) -> ToolRef:
    token = base64.urlsafe_b64encode(path.encode('utf-8')).decode('ascii').rstrip('=')
    return ToolRef('recovery', 'attachment:' + token)


def repairToolPairs(
    messages: Sequence[dict[str, Any]], records: Sequence[ToolRecord] | None = None,
    scope: str = 'main',
) -> list[dict[str, Any]]:
    """保留助手消息及已知结果，为缺失结果补一条说明，并标明原操作未自动重放。"""
    by_id = {record.tool_ref.tool_call_id: record for record in records or () if record.tool_ref.scope == scope}
    output: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        message = copy.deepcopy(messages[index])
        index += 1
        output.append(message)
        calls = message.get('tool_calls') if message.get('role') == 'assistant' else None
        if not calls:
            continue
        existing: dict[str, dict[str, Any]] = {}
        while index < len(messages) and messages[index].get('role') == 'tool':
            item = messages[index]
            existing[str(item.get('tool_call_id'))] = copy.deepcopy(item)
            index += 1
        for call in calls:
            call_id = call['id']
            record = by_id.get(call_id)
            if call_id in existing and (record is None or record.file_observation is None):
                output.append(existing[call_id])
            elif record is not None and record.state == 'result_committed' and record.result is not None:
                output.append(projectToolResult(record.result, call_id))
            else:
                content = ('[恢复：结果未知] 操作可能已执行；必须先核实，禁止自动重试。'
                           if records is None or record is not None else
                           '[恢复：未执行] 此工具没有执行意图记录，未自动重放。')
                output.append({'role': 'tool', 'tool_call_id': call_id, 'content': content})
    return output


def isMutatingRecoveryCommand(line: str) -> bool:
    return line.strip().split(maxsplit=2)[:2] in [
        ['/recovery', 'resolve'], ['/recovery', 'decide'], ['/recovery', 'continue']]


@dataclass(frozen=True)
class AgentContinuation:
    decision_id: str
    previous: RunRecord
    new_run: RunRef
    instruction: str
    material: dict[str, Any]


ContinueAgent = Callable[[AgentContinuation], Awaitable[RunRecord]]
ValidateContinuation = Callable[[AgentContinuation], Awaitable[None]]
ActivateContinuation = Callable[[RunRef], Awaitable[None]]


@dataclass(frozen=True)
class EditMergeReport:
    reason: str
    verified: bool = False
    handoff: str | None = None


def publishEditRecoveryMerge(candidate: EditRecoveryCandidate, allowed: Callable[[], bool]) -> None:
    def still_allowed() -> bool:
        parents = reversed(candidate.path.parents[:len(candidate.directories)])
        identities = tuple((info.st_dev, info.st_ino) for info in (path.lstat() for path in parents))
        return identities == candidate.directories and allowed()

    replaceVersionedFile(candidate.path, candidate.identity, candidate.current, candidate.merged, still_allowed)


def _merge_verified(sha256: str) -> dict[str, str]:
    return {'status': 'merge_satisfied', 'source': 'workspace-read', 'currentSha256': sha256,
            'reason': '当前文件和恢复记录中的合并结果一致。'}


class RecoveryController:
    prepare_dispatch: Callable[[AgentContinuation, AsyncExitStack], Awaitable[ContinueAgent]] | None = None

    def __init__(
        self, conversation: Conversation, session: Session, background: BackgroundRuntime,
        shell_manager: ManagedShellManager | None = None, *, continue_agent: ContinueAgent | None = None,
        validate_continuation: ValidateContinuation | None = None,
        activate_continuation: ActivateContinuation | None = None, workspace_root: Path | None = None,
        may_read_file: Callable[[str], bool] | None = None,
    ) -> None:
        self.conversation, self.session, self.background = conversation, session, background
        self.shell_manager, self.continue_agent = shell_manager, continue_agent
        self.validate_continuation = validate_continuation
        self.activate_continuation = activate_continuation
        self.workspace_root = workspace_root
        self.may_read_file = may_read_file

    async def recover(self) -> None:
        """等 Shell 管理器核实原 runner 后，再整理恢复状态并绑定后台会话。"""
        await self.conversation.worker.enqueue_prepare_recovery(
            self.shell_manager.recovery_errors if self.shell_manager is not None else None).wait()
        if self.workspace_root is not None and self.may_read_file is not None:
            await self._verify_files(self.workspace_root, self.may_read_file)
        await self.background.bind()
        await self.conversation.refresh_recovery(self.session)

    async def _verify_files(self, workspace_root: Path, may_read_file: Callable[[str], bool]) -> None:
        view = await self.conversation.worker.load_recovery_view()
        marker = view.foreground_recovery or {}
        history = view.checkpoint.messages if view.checkpoint is not None else ()
        latest: dict[str, Any] = next((message for message in reversed(history) if message.get('role') != 'tool'), {})
        calls = [call['id'] for call in latest.get('tool_calls', [])] if latest.get('role') == 'assistant' else []
        pending = calls if self.conversation.was_running_at_open and calls == marker.get('calls') else []
        for record in view.tool_records:
            evidence = record.file_evidence
            prior_observation = record.file_observation or {}
            revisit = (record.tool_ref.scope == 'main' and record.tool_ref.tool_call_id in pending
                       and prior_observation.get('status') in {'target_satisfied', 'merge_satisfied'}
                       and record.decision_ref is None)
            if (record.state != 'outcome_unknown' and not revisit or record.name not in {'Write', 'Edit'}
                    or not isinstance(evidence, dict)):
                continue
            relative = evidence.get('relative_path')
            if isinstance(relative, str) and may_read_file(relative):
                merge = record.file_merge
                if merge is not None and await runFileIO(
                    verifyEditRecoveryMergeResult, evidence, workspace_root, merge.merged_sha256, may_read_file,
                ):
                    observation = _merge_verified(merge.merged_sha256)
                else:
                    outcome = await runFileIO(verifyFileRecoveryEvidence, evidence, workspace_root)
                    observation = {'status': outcome.status, 'reason': outcome.reason, 'source': 'workspace-read'}
                    if outcome.current_sha256 is not None:
                        observation['currentSha256'] = outcome.current_sha256
            else:
                observation = {'status': 'unverifiable', 'reason': '当前读取权限不允许自动核验目标。',
                               'source': 'read-permission'}
            await self.conversation.worker.enqueue_file_observation(record.tool_ref, evidence, observation).wait()

    async def merge_edit(self, input_id: str, record: ToolRecord, may_edit: Callable[[str, str], bool],
                         signal: threading.Event) -> EditMergeReport:
        root, may_read, evidence = self.workspace_root, self.may_read_file, record.file_evidence
        if root is None or may_read is None or evidence is None:
            return EditMergeReport("缺少可核验的原编辑材料。")
        assessment = await runFileIO(prepareEditRecoveryMerge, evidence, root, may_read, self.conversation.redact)
        candidate = assessment.candidate
        if candidate is None:
            return EditMergeReport(assessment.reason, handoff=assessment.handoff)
        relative = candidate.path.relative_to(root).as_posix()

        def allowed() -> bool:
            return not signal.is_set() and may_read(relative) and may_edit(relative, record.args)

        if not allowed():
            return EditMergeReport("当前权限未放行恢复写入，保留现有文件。")
        worker = self.conversation.worker
        if not await worker.enqueue_file_merge_intent(input_id, record.tool_ref, evidence,
                                                      candidate.current_sha256, candidate.merged_sha256).wait():
            return EditMergeReport("合并证据或会话状态已变化，保留现有文件。")
        if candidate.needs_write:
            try:
                await runFileIO(publishEditRecoveryMerge, candidate, allowed)
            except EditVersionChanged:
                return EditMergeReport("等待提交时文件或授权已变化，停止自动合并。")
            except (AtomicFileError, OSError):
                return EditMergeReport("未能确认版本保护下的提交，保留现场等待查证。")
        if not await runFileIO(verifyEditRecoveryMergeResult, evidence, root, candidate.merged_sha256, may_read):
            return EditMergeReport("提交后无法核对合并结果，保留现场等待查证。")
        await worker.enqueue_file_observation(record.tool_ref, evidence, _merge_verified(candidate.merged_sha256)).wait()
        return EditMergeReport(f"{relative}。{assessment.reason}", verified=True)

    async def startup_evidence(self) -> tuple[str, ...]:
        view = await self.conversation.background_view()
        lines: list[str] = []
        for record in view.tool_records:
            if record.state != 'outcome_unknown' or record.file_observation is None:
                continue
            evidence = record.file_evidence or {}
            details = self._file_conflict(record)
            lines.append(f"[恢复核验] {evidence.get('relative_path', '?')}。{record.file_observation['reason']}")
            if current := record.file_observation.get('currentSha256'):
                expected = str(evidence.get('after_sha256', ''))[:12]
                lines.append(f'当前 SHA-256 {current[:12]}…，预期 {expected}…。')
            lines.extend(details['options'])
        for run in view.runs:
            if run.kind == 'shell' and run.status == 'unknown' and run.snapshot.get('storage_link_version') == 1:
                task = run.run_ref.task_id
                phase = run.snapshot.get('phase', 'unknown')
                error = run.snapshot.get('error_type', '无可核验回执')
                lines.extend((f'[恢复核验] Shell {task} 的原执行待确认（{phase}，{error}）。',
                              f'已有独立证据时可登记：/recovery decide {task} <completed|failed|canceled> <证据>。',
                              '也可以用 /exit 保留未决记录。'))
        return tuple(lines)

    async def command(self, line: str, *, decision_id: str | None = None) -> str | None:
        line = line.strip()
        parts = line.split(maxsplit=4)
        if not parts or parts[0] != '/recovery':
            return None
        view = await self.conversation.background_view()
        if len(parts) == 1:
            report = {
                'tasks': [{'taskId': run.run_ref.task_id, 'runId': run.run_ref.run_id,
                           'kind': run.kind, 'status': run.status, 'cancelRequested': run.cancel_requested,
                           'resolvedByUser': bool(run.snapshot.get('resolved_by_user')),
                           'evidence': run.snapshot.get('user_evidence'),
                           'recovery': run.snapshot.get('recovery')} for run in view.runs],
                'unresolved': [{'scope': record.tool_ref.scope, 'id': record.tool_ref.tool_call_id,
                                 'tool': record.name, 'args': record.args,
                                 **self._file_conflict(record)} for record in view.tool_records
                               if record.state != 'result_committed'],
                'verifiedFiles': [{'scope': record.tool_ref.scope, 'id': record.tool_ref.tool_call_id,
                                   'path': (record.file_evidence or {}).get('relative_path'),
                                   'evidence': record.file_observation} for record in view.tool_records
                                  if (record.file_observation or {}).get('status') in {'target_satisfied', 'merge_satisfied'}],
                'missingAttachments': list(view.missing_attachments),
                'decisions': list(view.decisions),
                'blocked': self.conversation.blocked,
            }
            if (attempt := view.recovery_attempt) is not None:
                report['automaticContinuation'] = {'inputId': attempt.input_id, 'state': attempt.state,
                                                   'summary': attempt.summary}
            return self.conversation.redact(prettyJson(report)) + (
                '\n核实未决工具：/recovery resolve <scope> <toolCallId> <说明>'
                '\n核实执行：/recovery decide <taskId> <completed|failed|canceled> <证据>'
                '\n继续已中断代理：/recovery continue <taskId> <继续指令>')
        action = parts[1]
        if action == 'continue' and len(parts) >= 4:
            _, _, target, explanation = line.split(maxsplit=3)
            status = None
        elif action in {'resolve', 'decide'} and len(parts) == 5:
            _, _, target, status, explanation = parts
            if action == 'resolve':
                target, status = target + ':' + status, None
        else:
            raise ValueError('恢复命令格式无效；输入 /recovery 查看用法。')
        identifier = decision_id or 'recovery-v1:' + hashlib.sha256(
            (self.conversation.session_id + '\0' + line).encode('utf-8')).hexdigest()
        next_ref = RunRef(target, str(uuid.uuid5(uuid.NAMESPACE_URL, identifier))) if action == 'continue' else None
        decision = RecoveryDecision(identifier, action, target, explanation, line, status, next_ref)  # type: ignore[arg-type]
        prior = next((entry for entry in view.decisions if entry.get('request', {}).get('decision_id') == identifier), None)
        continuation: AgentContinuation | None = None
        if action == 'continue' and prior is None:
            if self.prepare_dispatch is None and self.continue_agent is None:
                raise ValueError('普通代理继续的真实dispatcher尚未装配（38/39/41）；未授权、未启动新执行，原现场保留。')
            if self.conversation.blocked or view.missing_attachments:
                raise ValueError('仍有未决操作或缺失附件，不能继续代理。')
            run = next((r for r in reversed(view.runs) if r.run_ref.task_id == target), None)
            if run is None or run.kind not in {'agent', 'fork'} or run.status != 'interrupted':
                raise ValueError('只能继续已中断的普通代理；Shell/monitor/manual不会转换成代理。')
            material = self._validate_agent_material(run)
            assert next_ref is not None
            continuation = AgentContinuation(identifier, run, next_ref, explanation, material)
            if self.validate_continuation is not None:
                await self.validate_continuation(continuation)
        # 准备资源只属于本次决定。重放、取消或提交失败在这里释放，首次确认才转给管理器。
        async with AsyncExitStack() as pending:
            dispatch = self.continue_agent
            if continuation is not None and self.prepare_dispatch is not None:
                dispatch = await self.prepare_dispatch(continuation, pending)
            try:
                async with self.shell_manager.recovery_decision_scope() if self.shell_manager is not None else nullcontext():
                    receipt = await self.conversation.commit_recovery(self.session, decision)
            except (CommitUnconfirmedError, RollbackError):
                raise
            except StoreError as error:
                raise ValueError(str(error)) from error
            if continuation is not None and not receipt.replayed:
                # 许可已提交，即使派发被取消也只能用同一身份核查。
                self.conversation.blocked = True
                assert dispatch is not None
                pending.pop_all()
                result = await dispatch(continuation)
                if result.run_ref != continuation.new_run or result.kind != continuation.previous.kind:
                    raise ValueError('继续执行器返回身份不符，保留已授权未知执行，禁止重试。')
                await self.conversation.publish_background(result, None)
        await self.background.bind()
        await self.conversation.refresh_recovery(self.session)
        if continuation is not None and not receipt.replayed and self.activate_continuation is not None:
            await self.activate_continuation(continuation.new_run)
        if action == 'continue':
            continued = next((run for run in (await self.conversation.background_view()).runs if run.run_ref == next_ref), None)
            if continued is None or continued.status == 'unknown':
                raise ValueError('继续许可已保存但执行结果未确认；同ID不会再次启动，保留现场。')
            assert next_ref is not None
            return f'已记录继续许可，新run: {next_ref.run_id}；状态: {continued.status}。'
        return '已记录恢复决定；未自动重放旧操作。请输入下一条指令。'

    @staticmethod
    def _file_conflict(record: ToolRecord) -> dict[str, Any]:
        if record.file_observation is None:
            return {}
        scope, call_id = record.tool_ref.scope, record.tool_ref.tool_call_id
        evidence = record.file_evidence or {}
        return {
            'path': evidence.get('relative_path'),
            'verification': record.file_observation,
            'previousSha256': evidence.get('before_sha256'),
            'expectedSha256': evidence.get('after_sha256'),
            'options': [
                f'接受工作区现状：/recovery resolve {scope} {call_id} 接受当前文件，原写入结果未确认',
                '保留未决，退出会话：/exit',
            ],
        }

    @staticmethod
    def _validate_agent_material(run: RunRecord) -> dict[str, Any]:
        raw = run.snapshot.get('recovery_material')
        if run.kind == 'fork' and (not isinstance(raw, dict) or not all(raw.get(key) for key in (
                'parentContext', 'exactTools', 'trimPolicy', 'pathIsolation'))):
            raise ValueError('fork缺少原父上下文或精确工具等现场；保留原转录，未授权继续。')
        if not isinstance(raw, dict):
            raise ValueError('代理恢复材料不足，未启动新执行。')
        material = copy.deepcopy(raw)
        names = ('model', 'agentType', 'definitionVersion', 'worktree')
        required = (*names, 'messages', 'permissions', 'budget')
        if any(key not in material for key in required):
            raise ValueError('代理恢复材料不完整，禁止使用当前默认配置猜测恢复。')
        if (not all(isinstance(material[key], str) and material[key] for key in names)
                or material['agentType'] in {'explore', 'plan'}
                or not isinstance(material['messages'], list) or not material['messages']
                or not all(isinstance(message, dict) for message in material['messages'])
                or material['messages'][0].get('role') != 'system'
                or not isinstance(material['permissions'], dict)
                or not isinstance(material['budget'], (int, float, type(None)))
                or not Path(material['worktree']).is_dir()):
            raise ValueError('原模型/定义/工作目录/消息/权限/预算材料无效，未启动新执行。')
        return material
