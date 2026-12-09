"""连接用户与工作区规则、工具权限判断和终端审批，并管理一次性授权。

调用方在这里汇集分类器和审计，同时负责工具参数校验、选择实际执行参数和计划模式硬限制。
写入规则时只改若存原生配置，兼容配置留作只读输入。
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from ..approval.stdin_prompt import makeApprovalPrompt
from ..approval.store import appendAlwaysApproved, loadAlwaysApproved
from ..approval.types import (
    ApprovalPrompt,
    ApprovalRequest,
    BatchDecisions,
    approvalChanged,
)
from ..config.compat import Compatibility, CompatibilitySource, auto_approve
from ..config.trust import hasProjectConfig, shouldTrustProject
from ..platform.sandbox_policy import (
    SandboxPolicy,
    createSandboxPolicy,
    sandboxEnvironment,
)
from ..platform.shell_lifetime import ShellLease, ShellTaskLifetime
from ..platform.shell_plan import ShellExecutionPlan, buildShellPlan, prepareShellPlan
from ..session.contract import AcceptedInput
from ..session.session import Session
from ..tools.push_branch import requestedPush
from ..tools.test_action import test_command_args, test_directory
from ..tools.tool_batch import BatchCall
from ..tools.types import Tool, ToolRejected
from .audit import auditDecision
from .engine import (
    decide,
    directlyRequestedSearch,
    isDangerousCall,
    isSensitiveCall,
    requiresCredentialApproval,
)
from .gate import Classifier, MessageSource, PermissionGate
from .host_retry import HostRequest, HostRetry, outputTarget
from .identity import deniedToolNames, rememberRule, toCcIdentity
from .perm_audit import PermAuditSink, PermDecision, createPermAuditSink
from .project_review import ProjectReview
from .project_review import entries as projectEntries
from .project_review import settings as reviewedSettings
from .rules import (
    CallIdentity,
    Decision,
    ParsedRule,
    evaluate,
    parseRule,
    recognizesGitPush,
    ruleMatches,
)
from .secrets import redactSecrets
from .settings import (
    PermissionMode,
    PermissionsConfig,
    RuleKind,
    _rejectConstant,
    appendRule,
    emptyPermissions,
    enterpriseSettingsPath,
    mergePermissions,
    narrowMode,
    parseSettings,
    removeRule,
)
from .task_scope import FileEffect, TaskScope, networkEffect
from .task_scope import canonical as _canonical

_GIT_PUSH: CallIdentity = {"ccTool": "Action", "value": "git.push"}
_KINDS: tuple[RuleKind, ...] = ("allow", "ask", "deny")


@dataclass
class _Tier:
    kind: str
    path: Path | None
    source: CompatibilitySource | None = None
    active: bool = True
    config: PermissionsConfig = field(default_factory=emptyPermissions)
    state: str = ""

    def isProject(self) -> bool:
        return self.kind in {"project", "local"} or self.source is not None and self.source.scope == "project"


@dataclass
class _CallGrants:
    task: TaskScope
    read: set[str] = field(default_factory=set)
    write: set[str] = field(default_factory=set)


def _under(path: str | Path, roots: Sequence[Path], *, includeRoot: bool = True) -> bool:
    absolute = _canonical(path)
    for root in roots:
        canonical = _canonical(root)
        try:
            if os.path.commonpath([absolute, canonical]) == canonical and (includeRoot or absolute != canonical):
                return True
        except ValueError:
            continue
    return False


def _approval_file(project: Path, user_root: Path) -> Path:
    project_id = hashlib.sha256(os.fsencode(_canonical(project))).hexdigest()
    return user_root / "permissions" / (project_id + ".json")


def isMutatingCommand(text: str) -> bool:
    parts = text.strip().split()
    if not parts:
        return False
    if parts[0] in ("/plan", "/bypass", "/yolo"):
        return True
    if parts[0] == "/mode":
        return len(parts) > 1 and parts[1] in ("auto", "default", "plan", "yolo", "bypass", "bypassPermissions", "全权放行")
    if parts[0] == "/permissions" and len(parts) == 3 and parts[1] == "approve":
        return True
    return (parts[0] == "/permissions" and len(parts) > 3
            and parts[1] in ("add", "remove") and parts[2] in ("allow", "ask", "deny"))


def _describe(tool: str, raw: str) -> str:
    # 把关键参数提炼成中文摘要，供终端审批展示。
    try:
        args = json.loads(raw, parse_constant=_rejectConstant)
    except ValueError:
        return tool + " " + raw.encode("utf-16-le", errors="surrogatepass")[:400].decode("utf-16-le", errors="surrogatepass")
    args = args if isinstance(args, dict) else {}
    def string(name: str) -> str:
        value = args.get(name)
        return value if isinstance(value, str) else ""
    if tool == "Bash":
        return "$ " + (string("command") or tool)
    if tool == "PushBranch":
        return f"推送 {string('branch')} {string('commit')} → {string('url')}" + (
            f"（覆盖 {string('expectedRemoteCommit')}）" if string("expectedRemoteCommit") else "")
    if tool == "SkillInstall":
        destination = "当前项目" if args.get("scope") == "project" else "用户技能目录"
        return f"安装技能 {string('source')} → {destination}"
    for name, fieldName, prefix in (("Write", "path", "写入"), ("Edit", "path", "编辑"), ("NotebookEdit", "path", "编辑笔记本"), ("WebFetch", "url", "抓取"), ("WebSearch", "query", "搜索")):
        if tool == name:
            return prefix + " " + string(fieldName)
    value = string("path") or string("command") or string("url") or string("query")
    return tool + " " + value if value else tool


class PermissionRuntime:
    def __init__(
        self, cwd: Path, session: Session, tiers: list[_Tier], prompt: ApprovalPrompt,
        interactive: bool, yolo: bool, readOnlyRoots: Sequence[Path], alwaysApproved: set[str],
        *, executionEnv: Mapping[str, str] | None = None, sandboxPolicy: SandboxPolicy | None = None,
        userRoot: Path | None = None,
    ) -> None:
        self.cwd, self.session, self._tiers = cwd, session, tiers
        source_env = dict(executionEnv if executionEnv is not None else os.environ)
        # Shell 策略按命令的实际启动目录准备，沙箱不可用时仍可使用会话。
        self.sandboxPolicy = sandboxPolicy
        self._executionEnv = (sandboxEnvironment(source_env, self.sandboxPolicy) if self.sandboxPolicy is not None
                              else dict(executionEnv) if executionEnv is not None else None)
        self.localSettingsFile = cwd / ".ruocun" / "settings.local.json"
        self._userRoot = userRoot if userRoot is not None else Path.home() / ".ruocun"
        self._ruleFiles = {self.localSettingsFile, cwd / ".ruocun/settings.json", self._userRoot / "settings.json",
                           *(tier.path for tier in tiers if tier.path is not None)}
        self.approvalsFile = _approval_file(cwd, self._userRoot)
        self.projectReview = ProjectReview(self.approvalsFile.with_suffix(".rules.json"))
        self.sourceStates: dict[str, str] = {}
        self._rules = emptyPermissions()
        self._sessionAllow: list[str] = []
        self._interactiveRules = emptyPermissions()
        self._ruleOwners: dict[str, _Tier] = {}
        self._override: PermissionMode | None = None
        self._planReturn: PermissionMode = "auto"
        self._parent: PermissionRuntime | None = None
        self._ceiling: PermissionMode = "bypassPermissions"
        self._yolo = yolo
        self._prompt, self._interactive = prompt, interactive
        self._readOnlyRoots = tuple(readOnlyRoots)
        self._fileApprovals = {entry for entry in alwaysApproved if entry.startswith(("file-read:", "file-write:"))}
        self._task = TaskScope()
        self.hostRetry = HostRetry(self.shellTask, self._allowHostTarget)
        self._retiringShells: set[ShellLease] = set()
        self._requestedPush: tuple[str, dict[str, str] | None] = ("", None)
        self._taskFile: Path | None = None
        self._pendingTask: TaskScope | None = None
        self._callGrants: ContextVar[_CallGrants | None] = ContextVar("permission_call_grants", default=None)
        self._audit: PermAuditSink | None = None
        self._auditDirectory: Path | None = None
        self._auditEnv: Mapping[str, str] = {}
        self._redact: Callable[[str], str] = redactSecrets
        self._shellPlans: ContextVar[Mapping[tuple[str, str, str], ShellExecutionPlan]] = ContextVar("shell_plans", default=MappingProxyType({}))
        self._approvedShellPlans: ContextVar[Mapping[tuple[str, str, str], ShellExecutionPlan]] = ContextVar("approved_shell_plans", default=MappingProxyType({}))
        self.gate = PermissionGate(self.getMode, self.getRules, prompt, self._remember, self._sessionAllow.append,
                                   canClassify=self._canClassify, interactive=self._interactive)

    def _canClassify(self, _name: str, _raw: str) -> bool:
        return self._task.active and bool(self._task.input_id)

    def getLinuxShellPlan(self, command: str, cwd: str) -> ShellExecutionPlan:
        return self.getShellPlan(command, cwd, "linux")

    @property
    def protectedSettings(self) -> tuple[str, ...]:
        return tuple(sorted(_canonical(file) for file in self._ruleFiles))

    def getShellPlan(self, command: str, cwd: str, shell: str = "native") -> ShellExecutionPlan:
        plan = self._approvedShellPlans.get().get((shell, command, _canonical(cwd)))
        if plan is None or _canonical(plan.cwd) != _canonical(cwd):
            raise ToolRejected("Shell执行计划未获批准或工作目录已改变，命令未执行。")
        return plan

    @staticmethod
    def _dangerousShell(plan: ShellExecutionPlan) -> bool:
        for command in plan.analysis.commands:
            if isDangerousCall("Bash", json.dumps({"command": command})):
                return True
            words = command.strip().split(maxsplit=1)
            name = Path(words[0]).stem.casefold() if words else ""
            if plan.dialect == "cmd" and name in {"format", "diskpart", "clear-disk", "initialize-disk"}:
                return True
            if name in {"remove-item", "del", "rd", "rmdir"} and re.search(r"[a-zA-Z]:[\\/](?:\*|\*\.\*)?(?:['\"]?\s|['\"]?$)", command):
                return True
        return False

    def _shellDecision(self, plan: ShellExecutionPlan) -> Decision:
        rules, mode = self.getRules(), self.getMode()
        bound = rememberRule("Bash", json.dumps({"command": plan.command}), self._shellScope(plan))
        if bound in rules["deny"]:
            return "deny"
        identities: list[CallIdentity] = [{"ccTool": "Bash", "value": command} for command in plan.analysis.commands]
        identities.append({"ccTool": "Bash", "value": plan.command})
        denyIdentities = identities
        denyRules = rules["deny"]
        if plan.dialect == "cmd":
            # Windows 命令和 cmdlet 名称不区分大小写，统一比较后拒绝规则也能命中大小写变体。
            denyIdentities = [{"ccTool": "Bash", "value": identity["value"].casefold()} for identity in identities]
            folded: list[str] = []
            for rule in denyRules:
                parsed = parseRule(rule)
                if parsed.get("tool") == "Bash" and "specifier" in parsed:
                    folded.append("Bash(" + parsed["specifier"].casefold() + ")")
                else:
                    folded.append(rule)
            denyRules = folded
        if any(ruleMatches(parseRule(rule), identity) for rule in denyRules for identity in denyIdentities):
            return "deny"
        if mode == "plan":
            return "deny"
        if mode == "bypassPermissions":
            return "allow"
        if not plan.analysis.known or self._dangerousShell(plan):
            return "ask"
        if bound in rules["ask"] or any(ruleMatches(parseRule(rule), identity) for rule in rules["ask"] for identity in identities):
            return "ask"
        if bound in rules["allow"]:
            return "allow"
        if evaluate(rules, _GIT_PUSH) == "allow" and self._plainGitPush(plan):
            return "allow"
        # 只有识别了实际命令语法，才使用整条命令的允许规则。
        if any(ruleMatches(parseRule(rule), {"ccTool": "Bash", "value": plan.command}) for rule in rules["allow"]):
            return "allow"
        if mode == "auto":
            read_names = {"echo", "dir", "type", "cd", "chdir", "ver", "vol"} if plan.dialect == "cmd" else {"echo", "pwd"}
            if (not plan.analysis.wrappers and all(command.split(maxsplit=1)[0].casefold() in read_names
                    for command in plan.analysis.commands) and not isSensitiveCall("Bash", json.dumps({"command": plan.command}))):
                return "allow"
            if _under(plan.cwd, [self.cwd]) and plan.isLocalProjectCheck():
                return "allow"
        return "ask"

    def _plainGitPush(self, plan: ShellExecutionPlan) -> bool:
        # 动作 allow 仅放行普通的单条推送。复合命令及改变 Git 执行配置的选项另审。
        if not plan.analysis.known or not re.fullmatch(
            r"git(?:\.exe)? +push(?: +(?:--dry-run|--porcelain|--set-upstream|-u))*"
            r"(?: +[a-zA-Z0-9][a-zA-Z0-9._/-]*){0,2}", plan.command.strip(),
        ):
            return False
        if plan.dialect == "cmd":
            wrappers = plan.analysis.wrappers
            executable = wrappers[0][7:] if len(wrappers) == 1 and wrappers[0].startswith("native ") else None
        else:
            executable = shutil.which("git", path=dict(plan.environment).get("PATH", os.defpath))
        return bool(executable and not _under(executable, [self.cwd]))

    @staticmethod
    def _shellScope(plan: ShellExecutionPlan) -> str:
        return json.dumps([_canonical(plan.cwd), plan.dialect, plan.argv[0], plan.wslDistribution], ensure_ascii=True)

    def bindClassifier(self, classify: Classifier, getMessages: MessageSource) -> None:
        def evidence() -> list[dict[str, object]]:
            activity = [message for message in getMessages()
                        if message.get("role") == "assistant" and message.get("tool_calls")]
            if self._task.active and self._task.input_id:
                activity.append({"role": "user", "content": self._task.original,
                                 "acceptedInput": self._task.input_id})
            return activity

        self.gate.classify, self.gate.getMessages = classify, evidence

    def acceptUserInput(self, input_id: str, original: str) -> None:
        """Only the owner of an accepted human submission can start or extend a task."""
        if input_id == self._task.input_id or self._task.continues(original):
            return
        if self._pendingTask is not None and self._pendingTask.continues(original):
            self._task, self._pendingTask = self._pendingTask, None
            return
        self.endTask()
        self._task = TaskScope.from_input(input_id, original)
        self._requestedPush = (input_id, requestedPush(self.cwd, original))
        self._task.checkpoint = self._taskFile
        self._task.save()

    def bindTaskRecovery(self, session_directory: Path, accepted: Sequence[AcceptedInput] = ()) -> None:
        self._taskFile = session_directory / "task-permissions.json"
        if accepted:
            self._pendingTask = TaskScope.recover(self._taskFile, accepted)

    def resumeAcceptedTask(self, input_id: str) -> bool:
        """只重建原始输入能推导的权限，沿用已保存的拒绝。"""
        if self._pendingTask is None or self._pendingTask.input_id != input_id:
            return False
        self._task, self._pendingTask = self._pendingTask, None
        return True

    def canResumeAcceptedTask(self, input_id: str) -> bool:
        return self._pendingTask is not None and self._pendingTask.active and self._pendingTask.input_id == input_id

    def hasAcceptedTask(self, input_id: str) -> bool:
        return bool(input_id and self._task.active and self._task.input_id == input_id)

    def mayReadForRecovery(self, relative_path: str) -> bool:
        """恢复核验不会发起审批，也不会读取当前要求人工许可的文件。"""
        effect = self._recoveryFileEffect("Read", relative_path)
        return effect is not None and (self._pendingTask is None or not self._pendingTask.blocks(effect))

    def mayRecallTestCommand(self, workspace: Path, cwd: str, argv: tuple[str, ...]) -> bool:
        """Check the observed invocation and its projected launcher without executing either."""
        from ..memory.project_test_invocation import pytest_launcher

        if not workspace.is_relative_to(self.cwd) or self.getMode() == "plan":
            return False
        try:
            directory = test_directory(workspace, cwd)
            for arg in argv[1:]:
                name = arg.partition("::")[0]
                if name.endswith(".py") or name.rstrip("/") in {"test", "tests"}:
                    target = (directory / name).resolve().relative_to(self.cwd)
                    if not self.mayReadForRecovery(target.as_posix()):
                        return False
            launcher = pytest_launcher(argv)
            for args in dict.fromkeys((argv, launcher) if launcher else (argv,)):
                command = test_command_args({"test": {"cwd": cwd, "argv": list(args)}})["command"]
                plan = buildShellPlan(command, str(directory), environ=self._executionEnv)
                matching = self._restrictionMatcher("Bash", json.dumps({"command": command}), plan)
                if (matching(self.getRules()["ask"]) or self._shellDecision(plan) != "allow"
                        or self._task.denies_shell(plan) or self._pendingTask and self._pendingTask.denies_shell(plan)):
                    return False
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def mayMergeForRecovery(self, input_id: str, relative_path: str, original_args: str) -> bool:
        """只允许原任务仍有效且常规权限门直接放行的局部 Edit。"""
        task = self._pendingTask
        if task is None or not task.active or task.input_id != input_id or self.getMode() == "plan":
            return False
        effect = self._recoveryFileEffect("Edit", relative_path)
        return (effect is not None and not task.blocks(effect) and not self._controlFile(effect.path)
                and not _under(effect.path, self._readOnlyRoots) and decide({
                    "toolName": "Edit", "argsJson": original_args, "capability": "write",
                    "mode": self.getMode(), "rules": self.getRules(),
                }) == "allow")

    def _recoveryFileEffect(self, tool: Literal["Read", "Edit"], relative_path: str) -> FileEffect | None:
        if not relative_path or Path(relative_path).is_absolute():
            return None
        absolute = self.cwd / relative_path
        try:
            canonical = absolute.resolve()
            canonical.relative_to(self.cwd.resolve())
        except (OSError, RuntimeError, ValueError):
            return None
        raw = json.dumps({"path": relative_path})
        matching = self._restrictionMatcher(tool, raw, None)
        rules = self.getRules()
        if requiresCredentialApproval(tool, raw, self.cwd) or matching(rules["deny"]) or matching(rules["ask"]):
            return None
        return FileEffect.for_tool(tool, json.dumps({"path": str(canonical)}), self.cwd)

    def shellTask(self) -> ShellTaskLifetime:
        return self._task.shell_lifetime

    async def waitForShellRevocation(self) -> None:
        pending = tuple(self._retiringShells)
        if pending:
            await asyncio.gather(*(asyncio.shield(lease.done) for lease in pending))
            self._retiringShells.difference_update(pending)

    def revokeShellTask(self) -> None:
        self._retiringShells.update(self._task.shell_lifetime.leases)
        self._task.shell_lifetime.revoke()
        self._task.shell_roots.clear()

    def endTask(self) -> None:
        self.hostRetry.clear()
        self._task.active = False
        self.revokeShellTask()
        self._pendingTask = None
        if self._taskFile is not None:
            self._taskFile.unlink(missing_ok=True)

    def recordFileWrite(self, absolute: str) -> None:
        task = self._task
        grant = self._callGrants.get()
        if (not task.input_id or not task.active or grant is not None and grant.task is not task
                or _under(absolute, [self.cwd])):
            return
        path = _canonical(absolute)
        version = task.fingerprint(path)
        if version is not None:
            task.written[path] = version

    def _protectedOutput(self, plan: ShellExecutionPlan, path: Path) -> bool:
        policy = plan.sandbox or createSandboxPolicy(plan.workspaceRoot or self.cwd, dict(plan.environment))
        roots = [*self._readOnlyRoots, Path(sys.prefix), Path(sys.base_prefix)]
        for name, value in plan.environment:
            if os.name == "nt" and name.casefold() in {"systemroot", "windir"}:
                roots.append(Path(value))
        return self._controlFile(_canonical(path)) or _under(path, roots) or bool(policy and policy.isProtected(str(path)))

    def _allowHostTarget(self, plan: ShellExecutionPlan, path: Path) -> bool:
        target = _canonical(path)
        policy = plan.sandbox or createSandboxPolicy(plan.workspaceRoot or self.cwd, dict(plan.environment))
        outside = not policy.allowsWrite(target) if policy else not _under(target, [Path(plan.workspaceRoot or self.cwd)])
        return bool(self._task.active and self._task.input_id and self.getMode() != "plan"
                    and outside and not self._protectedOutput(plan, path)
                    and not self._task.blocks(FileEffect(target, True))
                    and not any(Path(target).is_relative_to(root) for root in self._task.declined_roots)
                    and not self._task.denies_shell(replace(plan, sandbox=None))
                    and self._shellDecision(plan) != "deny")

    def _controlFile(self, path: str) -> bool:
        if any(Path(path).is_relative_to(bound) or bound.is_relative_to(path)
               for bound in (Path(_canonical(file)) for file in self._ruleFiles)):
            return True
        if _under(path, [self._userRoot / "permissions"]):
            return True
        return (self._task.checkpoint is not None and path == _canonical(self._task.checkpoint)
                or Path(path).name.casefold() == "task-permissions.json" and _under(path, [self._userRoot / "sessions"]))

    def bindAudit(self, sessionDir: str | Path, env: Mapping[str, str], *, redact: Callable[[str], str] = redactSecrets) -> None:
        self._auditEnv, self._redact = env, redact
        self._auditDirectory = Path(sessionDir)
        self._audit = createPermAuditSink(sessionDir, self.getMode, env)


    async def _reload(self) -> None:
        configs: list[PermissionsConfig] = []
        owners: dict[str, _Tier] = {}
        modeOwner: _Tier | None = None
        self.sourceStates.clear()
        for tier in self._tiers:
            if not tier.active:
                tier.state = "项目未信任，未加载"
            elif tier.path is None:
                continue
            else:
                try:
                    raw = tier.path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    tier.state = "缺失或不可读，未加载"
                    tier.config = emptyPermissions()
                else:
                    tier.config = parseSettings(raw)
                    try:
                        json.loads(raw, parse_constant=_rejectConstant)
                    except ValueError:
                        tier.state = "坏 JSON，按来源使用空权限配置"
                    else:
                        tier.state = "已参与合并"
        project_tiers = [tier for tier in self._tiers if tier.active and tier.isProject() and tier.path is not None]
        proposed = {entry for tier in project_tiers if tier.path is not None for entry in projectEntries(tier.path, tier.config)}
        base_mode: PermissionMode = "auto"
        for tier in self._tiers:
            if tier.isProject():
                break
            if tier.active and "defaultMode" in tier.config:
                base_mode = tier.config["defaultMode"]
        effective = self.projectReview.update(proposed, [str(t.path) for t in project_tiers], base_mode) if project_tiers else set()
        for tier in self._tiers:
            if tier.active:
                if tier.isProject() and tier.path is not None:
                    tier.config = reviewedSettings(tier.path, effective)
                configs.append(tier.config)
                for kind in _KINDS:
                    for rule in tier.config[kind]:
                        owners[f"{kind}:{rule}"] = tier
                if "defaultMode" in tier.config:
                    modeOwner = tier
        self._rules = mergePermissions(configs + [self._interactiveRules])
        localOwner = _Tier("local", self.localSettingsFile)
        for kind in _KINDS:
            for rule in self._interactiveRules[kind]:
                owners[f"{kind}:{rule}"] = localOwner
        self._ruleOwners = owners
        for tier in self._tiers:
            if tier.source is None:
                continue
            state = tier.state
            if state == "已参与合并":
                total = sum(len(tier.config[kind]) for kind in _KINDS)
                owned = sum(owners.get(f"{kind}:{rule}") is tier for kind in _KINDS for rule in tier.config[kind])
                state += f"：{total} 条规则，{owned} 条保留来源归属"
                if "defaultMode" in tier.config:
                    state += "；默认模式进入合并结果" if modeOwner is tier else "；默认模式被后层覆盖"
                if total != owned:
                    state += "；重复规则来源被后层覆盖"
            self.sourceStates[tier.source.id] = state

    def forAgent(self, cwd: Path, session: Session, mode: PermissionMode) -> PermissionRuntime:
        """子代理沿用父级规则和审批入口，模式、一次性状态和对话由子代理各自维护。"""
        mode = narrowMode(self.getMode(), mode)
        child = PermissionRuntime(cwd, session, [], self._prompt, self._interactive,
                                  mode == "bypassPermissions", self._readOnlyRoots,
                                  self._fileApprovals if _canonical(cwd) == _canonical(self.cwd) else set(),
                                  executionEnv=self._executionEnv, sandboxPolicy=self.sandboxPolicy, userRoot=self._userRoot)
        child._parent, child._ceiling = self, mode
        child._rules = copy.deepcopy(self.getRules())
        child._ruleFiles.update(self._ruleFiles)
        child._task = self._task
        child._rules["defaultMode"] = mode
        child._override = mode
        if self._auditDirectory is not None:
            child.bindAudit(self._auditDirectory, self._auditEnv, redact=self._redact)
        if self.gate.classify is not None:
            child.bindClassifier(self.gate.classify, lambda: session.messages)
        return child

    def externalAgentPolicy(self) -> dict[str, object]:
        """导出父级可持久的权限边界，一次性授权留在原执行上下文。"""
        return {
            "yolo": self._yolo, "externalRead": False, "externalWrite": False,
            **({"fileApprovals": sorted(self._fileApprovals)} if self._fileApprovals else {}),
            "additionalDirectories": sorted(_canonical(self.cwd / path) for path in self.getRules()["additionalDirectories"]),
            "readOnlyRoots": sorted(_canonical(path) for path in self._readOnlyRoots),
        }

    def getMode(self) -> PermissionMode:
        if self.session.mode == "plan":
            return "plan"
        mode: PermissionMode = "bypassPermissions" if self._yolo else self._override or self._rules.get("defaultMode", "auto")
        return narrowMode(mode, self._ceiling, self._parent.getMode()) if self._parent else mode

    def getRules(self) -> PermissionsConfig:
        rules: PermissionsConfig = {**self._rules, "allow": self._rules["allow"] + self._sessionAllow}
        if self._parent is not None:
            parent_rules = self._parent.getRules()
            rules["allow"] = list(dict.fromkeys([*parent_rules["allow"], *self._sessionAllow]))
            rules["additionalDirectories"] = [_canonical(self._parent.cwd / path) for path in parent_rules["additionalDirectories"]]
            for kind in ("deny", "ask"):
                rules[kind] = list(dict.fromkeys([*rules[kind], *parent_rules[kind]]))
        return rules

    def deniedTools(self) -> set[str]:
        return deniedToolNames(self.getRules()["deny"])

    def planExitMode(self) -> PermissionMode:
        return self._planReturn

    def setMode(self, mode: Literal["normal", "plan"]) -> None:
        if mode == "plan":
            if self.getMode() != "plan":
                self._planReturn = self.getMode()
            self.session.mode = "plan"
        elif self.getMode() == "plan":
            self.setDeckMode(self.planExitMode())

    def setDeckMode(self, mode: PermissionMode) -> None:
        if mode == "plan":
            self.setMode("plan")
            return
        self.session.mode = "normal"
        self._yolo = mode == "bypassPermissions"
        self._override = mode

    @staticmethod
    def isMutatingCommand(text: str) -> bool:
        return isMutatingCommand(text)

    async def _remember(self, rule: str) -> None:
        await appendRule(self.localSettingsFile, rule)
        self.projectReview.remember(self.localSettingsFile, "allow", rule)

    def _restrictionMatcher(self, name: str, raw: str, plan: ShellExecutionPlan | None,
                            scope: str | None = None, *, cwd: Path | None = None,
                            workspace: Path | None = None) -> Callable[[list[str]], set[str]]:
        identity = toCcIdentity(name, raw) or {"ccTool": name, "value": ""}
        identities: list[CallIdentity] = [identity]
        file_call = identity["ccTool"] in {"Read", "Write", "Edit"} and bool(identity["value"])
        if file_call:
            absolute = (cwd or self.cwd) / identity["value"]
            resolved = Path(os.path.realpath(absolute))
            root = (workspace or self.cwd).resolve()
            paths = {identity["value"], str(absolute), absolute.as_posix(), str(resolved), resolved.as_posix()}
            if resolved.is_relative_to(root):
                paths.add(resolved.relative_to(root).as_posix())
            identities = [{"ccTool": identity["ccTool"], "value": path} for path in paths]
        if plan is not None:
            identities.extend({"ccTool": "Bash", "value": part} for part in (*plan.analysis.commands, plan.command))
        if name == "PushBranch" or plan is not None and any(
            recognizesGitPush(part, windows=plan.dialect == "cmd") for part in plan.analysis.commands
        ):
            identities.append(_GIT_PUSH)
        exact = None
        if plan is not None:
            exact = rememberRule("Bash", raw, self._shellScope(plan))
        elif name.startswith("mcp__"):
            exact = rememberRule(name, raw, scope)

        def matches(rule: str) -> bool:
            parsed = parseRule(rule)
            if rule == exact or any(ruleMatches(parsed, item) for item in identities):
                return True
            if "specifier" not in parsed:
                return False
            tool = parsed["tool"]
            windows_file = file_call and os.name == "nt" and tool == identity["ccTool"]
            windows_command = plan is not None and plan.dialect == "cmd" and tool == "Bash"
            if not (windows_file or windows_command):
                return False
            def normalize(value: str) -> str:
                return (value.replace("\\", "/") if windows_file else value).casefold()
            folded: ParsedRule = {"tool": tool, "specifier": normalize(parsed["specifier"])}
            return any(ruleMatches(folded, {"ccTool": item["ccTool"], "value": normalize(item["value"])})
                       for item in identities if item["ccTool"] == tool)

        def matching(entries: list[str]) -> set[str]:
            return {rule for rule in entries if matches(rule)}
        return matching

    def _approvalCheck(self, matching: Callable[[list[str]], set[str]]) -> Callable[[], bool]:
        mode = self.getMode()
        previous_ask = matching(self.getRules()["ask"])
        def current() -> bool:
            now = self.getMode()
            rules = self.getRules()
            return (narrowMode(now, mode) == mode and not matching(rules["deny"])
                    and (now == "bypassPermissions" or not matching(rules["ask"]) - previous_ask))
        return current

    async def authorizeBatch(self, calls: Sequence[BatchCall], *, executionCwd: Path | None = None,
                             workspaceRoot: Path | None = None) -> dict[str, bool]:
        task = self._task
        effects: dict[str, FileEffect] = {}
        network_effects: dict[str, str] = {}
        decisions = BatchDecisions()
        requests: list[ApprovalRequest] = []
        force_human: set[str] = set()
        plans: dict[tuple[str, str, str], ShellExecutionPlan] = {}
        plan_keys: dict[str, tuple[str, str, str]] = {}
        unavailable: set[str] = set()
        host_requests: dict[str, tuple[str, HostRequest]] = {}
        guards: dict[str, Callable[[], bool]] = {}
        for call in calls:
            if call.tool.name in {"Bash", "Monitor"}:
                args = json.loads(call.raw_args)
                command = args.get("command")
                if not isinstance(command, str):
                    raise ValueError("Shell command must be a string")
                shell = args.get("shell", "native")
                if shell not in ("native", "linux") or shell == "linux" and call.tool.name != "Bash":
                    unavailable.add(call.call_id)
                    continue
                directory = executionCwd or self.cwd
                if call.tool.name == "Bash" and "test" in args:
                    try:
                        directory = test_directory(workspaceRoot or self.cwd, args["test"]["cwd"])
                    except (OSError, ValueError):
                        decisions.reasons[call.call_id] = "测试工作目录不可用。"
                        unavailable.add(call.call_id)
                        continue
                key = (shell, command, _canonical(directory))
                plan_keys[call.call_id] = key
                if key not in plans:
                    try:
                        prepared_plan = await prepareShellPlan(command, str(directory),
                                                               environ=self._executionEnv, shell=shell)
                    except (OSError, ValueError) as error:
                        detail = redactSecrets(self._redact(str(error)))
                        decisions.reasons[call.call_id] = f"Shell 执行环境准备失败：{detail or type(error).__name__}"
                        unavailable.add(call.call_id)
                        continue
                    policy = self.sandboxPolicy if prepared_plan.wslDistribution is None else None
                    workspace = str((workspaceRoot or self.cwd).resolve())
                    if policy is not None and tuple(map(_canonical, policy.writableRoots)) != (_canonical(workspace),):
                        policy = replace(policy, writableRoots=(_canonical(workspace),))
                    plans[key] = replace(prepared_plan, workspaceRoot=workspace, sandbox=policy or prepared_plan.sandbox,
                                         protectedSettings=self.protectedSettings)
        self._shellPlans.set(MappingProxyType(plans))
        self._approvedShellPlans.set(MappingProxyType({}))
        for call in calls:
            tool, raw = call.tool, call.raw_args
            if tool.name == "Config":
                config_args = json.loads(raw)
                key = config_args.get("setting", "").split(".")[0]
                if "value" in config_args and (self.getMode() == "plan" or self._parent and key in {"permissions", "sandbox"}):
                    decisions[call.call_id] = False
                    continue
            if call.call_id in unavailable:
                decisions[call.call_id] = False
                continue
            shell_args = json.loads(raw) if tool.name in {"Bash", "Monitor"} else {}
            plan = plans[plan_keys[call.call_id]] if call.call_id in plan_keys else None
            file_effect = FileEffect.for_tool(tool.name, raw, executionCwd or self.cwd)
            if tool.name == "Bash" and ("stdoutFile" in shell_args or "hostRetry" in shell_args):
                try:
                    target = outputTarget(shell_args)
                except ToolRejected:
                    decisions[call.call_id] = False
                    continue
                file_effect = FileEffect(_canonical(target), True)
                if plan is None or self._protectedOutput(plan, target):
                    decisions[call.call_id] = False
                    continue
                if "hostRetry" in shell_args:
                    host = self.hostRetry.take(shell_args, plan) if plan else None
                    if host is None:
                        decisions[call.call_id] = False
                        continue
                    host_requests[call.call_id] = (shell_args["hostRetry"], host)
            if file_effect is not None:
                effects[call.call_id] = file_effect
                if file_effect.write and self._controlFile(file_effect.path):
                    decisions[call.call_id] = False
                    continue
            if tool.capability == "network" or tool.name.startswith("mcp__"):
                network_effects[call.call_id] = networkEffect(tool.name, raw, tool.approvalScope)
                if network_effects[call.call_id] in task.network_denials:
                    decisions[call.call_id] = False
                    continue
            if task.input_id and (not task.active or file_effect is not None and task.blocks(file_effect)):
                decisions[call.call_id] = False
                continue
            sandbox_bypass = tool.name == "Bash" and shell_args.get("dangerouslyDisableSandbox") is True
            if sandbox_bypass or plan is not None and self._task.denies_shell(plan):
                decisions[call.call_id] = False
                continue
            if plan is not None and tool.name == "Bash":
                decision = self._shellDecision(plan)
                checked = tool.checkPermissions(raw) if tool.checkPermissions else None
                if checked == "deny" or checked == "ask" and decision == "allow" and self.getMode() != "bypassPermissions":
                    decision = checked
            else:
                decision = await self.gate.decideAsync(tool.name, raw, tool)
                if plan is not None and decision != "deny":
                    shell_decision = self._shellDecision(plan)
                    if shell_decision == "deny":
                        decision = "deny"
                    elif self.getMode() != "bypassPermissions" and (self._dangerousShell(plan) or not plan.analysis.known):
                        decision = "ask"
            if (tool.name == "WebSearch" and decision == "ask" and self.getMode() == "auto"
                    and task.active and directlyRequestedSearch(task.original, raw)):
                identity = toCcIdentity(tool.name, raw)
                if identity is not None and evaluate(self.getRules(), identity) is None:
                    decision = "allow"
            if tool.name == "PushBranch" and decision != "deny":
                identity = toCcIdentity(tool.name, raw)
                configured = evaluate(self.getRules(), identity) if identity else None
                if configured is None and evaluate(self.getRules(), _GIT_PUSH) == "allow":
                    configured = "allow"
                    decision = "allow"
                push = json.loads(raw)
                direct = self._requestedPush == (task.input_id, push)
                if direct and task.active and self.getMode() == "auto" and configured is None:
                    decision = "allow"
                elif self.getMode() != "bypassPermissions" and (configured != "allow" or "expectedRemoteCommit" in push):
                    decision = "ask"
            hook = call.hook_decision
            rules = self.getRules()
            matching = self._restrictionMatcher(tool.name, raw, plan, tool.approvalScope,
                                                cwd=executionCwd, workspace=workspaceRoot)
            guard = self._approvalCheck(matching)
            guards[call.call_id] = guard
            if hook == "deny" or matching(rules["deny"]):
                decision = "deny"
            elif decision != "deny" and self.getMode() != "bypassPermissions" and (hook == "ask" or matching(rules["ask"])):
                decision = "ask"
                force_human.add(call.call_id)
            credential = requiresCredentialApproval(tool.name, raw, executionCwd or self.cwd)
            if credential and decision != "deny" and self.getMode() != "bypassPermissions":
                decision = "ask"
                force_human.add(call.call_id)
            if ("stdoutFile" in shell_args and decision != "deny" and self.getMode() != "bypassPermissions"):
                decision = "ask"
                if call.call_id in host_requests and not self._interactive and (
                        self.getMode() != "auto" or call.call_id in force_human):
                    decision = "deny"
            if decision != "ask":
                decisions[call.call_id] = decision == "allow"
                continue
            dangerous = isDangerousCall(tool.name, raw)
            if plan is not None:
                dangerous = dangerous or self._dangerousShell(plan)
            sensitive = isSensitiveCall(tool.name, raw) or dangerous or credential
            summary = plan.summary() if plan is not None else _describe(tool.name, raw)
            if tool.name.startswith("mcp__"):
                params = json.loads(raw)
                # 只展示识别出的目标字段；正文、认证材料不进入审批摘要。
                fields = {"to", "recipient", "receiver", "project", "repository", "repo", "path", "uri", "channel", "destination"}
                targets = {k: v for k, v in params.items() if k.casefold() in fields and isinstance(v, (str, int))}
                summary = tool.name + " " + json.dumps(targets, ensure_ascii=False)
                summary += "（参数：" + "、".join(params) + "）"
            if credential:
                summary = "访问凭据原文：" + str((executionCwd or self.cwd) / json.loads(raw)["path"])
            if tool.name == "Bash" and "stdoutFile" in shell_args:
                summary += "\n标准输出新文件：" + shell_args["stdoutFile"]
            if call.call_id in host_requests:
                summary = ("仅本次在宿主执行，子进程将使用当前系统用户权限。\n"
                           f"任务 {task.input_id}  {task.original[:300]}\n工作目录 {plan.cwd if plan else self.cwd}。\n"
                           "原生沙箱拒绝创建标准输出文件，用户程序尚未启动。\n" + summary)
                host_args = {key: value for key, value in shell_args.items() if key != "hostRetry"}
                raw = json.dumps({**host_args, "executionLocation": "host",
                                  "denial": "sandbox denied creation of stdout before workload start",
                                  "taskId": task.input_id, "cwd": str(plan.cwd if plan else self.cwd)},
                                 ensure_ascii=False)
            scope = self._shellScope(plan) if plan is not None and tool.name == "Bash" else tool.approvalScope
            requests.append({
                "id": call.call_id, "toolName": tool.name, "capability": tool.capability,
                "summary": redactSecrets(self._redact(summary)), "argsJson": raw,
                "onceOnly": call.call_id in host_requests,
                "sensitive": sensitive,
                "approvalScope": scope,
                "dangerous": dangerous, "noPersist": ("stdoutFile" in shell_args or credential or rememberRule(tool.name, raw, scope) is None
                    or plan is not None and (not plan.analysis.known or bool(plan.analysis.wrappers))),
            })
        asked = {request["id"] for request in requests}
        def current(call_id: str) -> bool:
            return (task is self._task and (not task.input_id or task.active)
                    and (call_id not in effects or not task.blocks(effects[call_id]))
                    and network_effects.get(call_id) not in task.network_denials and guards[call_id]())

        if requests:
            answers = await self.gate.requestBatch(requests, forceHuman=force_human, current=current)
            decisions.update((request["id"], answers.get(request["id"], False)) for request in requests)
            decisions.reasons.update({key: redactSecrets(self._redact(reason)) for key, reason in answers.reasons.items()})
            if self._interactive and task.input_id and task.active:
                refused = {effects[key] for key in asked if key in effects and not decisions[key] and self.gate.lastApprovalSource(key) == "human"}
                refused_network = {network_effects[key] for key in asked if key in network_effects and not decisions[key] and self.gate.lastApprovalSource(key) == "human"}
                if refused or refused_network:
                    task.denials.update(refused)
                    task.network_denials.update(refused_network)
                    task.save()
        if task is not self._task or task.input_id and not task.active:
            return dict.fromkeys(decisions, False)
        for call_id in decisions:
            if decisions[call_id] and not current(call_id):
                decisions[call_id] = False
        for call_id, (token, request) in host_requests.items():
            if decisions.get(call_id):
                if request.task.closed:
                    decisions[call_id] = False
                else:
                    self.hostRetry.grant(token, request, partial(current, call_id))
        decisions.checks = {key: partial(current, key) for key in guards if decisions.get(key)}
        approved = {key for call_id, key in plan_keys.items() if decisions.get(call_id)}
        self._approvedShellPlans.set(MappingProxyType({key: plan for key, plan in plans.items() if key in approved}))
        if self._audit is not None:
            for call in calls:
                allowed = decisions.get(call.call_id, False)
                wasAsked = call.call_id in asked
                auditDecisionKind: PermDecision = ("ask-approved" if allowed else "ask-denied") if wasAsked else ("allow" if allowed else "deny")
                source = self.gate.lastApprovalSource(call.call_id) if wasAsked else "rule"
                self._audit.decided(call.tool.name, call.tool.capability, auditDecisionKind, source or "human")
                if call.tool.capability in ("write", "exec"):
                    audited_plan = plans.get(plan_keys[call.call_id]) if call.call_id in plan_keys else None
                    auditDecision(self.cwd, datetime.now(timezone.utc).isoformat(), {
                        "tool": call.tool.name, "capability": call.tool.capability,
                        "decision": "allow" if allowed else "deny",
                        "summary": self._redact(("单次宿主执行 " if call.call_id in host_requests else "")
                                                + (audited_plan.summary() if audited_plan else _describe(call.tool.name, call.raw_args))),
                    }, self._auditEnv)
        return decisions

    @contextmanager
    def callScope(self) -> Iterator[None]:
        """把工作区外路径的一次性授权限制在实际派发该操作的任务中。"""
        token = self._callGrants.set(_CallGrants(self._task))
        try:
            yield
        finally:
            self._callGrants.reset(token)

    async def authorize(self, tool: Tool, rawArgs: str) -> bool:
        # 保留先审批、再单独派发工具的调用方式。
        self._callGrants.set(_CallGrants(self._task))
        return (await self.authorizeBatch([BatchCall("tool", tool, rawArgs)]))["tool"]

    async def _approveExternal(self, absolute: str, *, write: bool) -> bool:
        grants = self._callGrants.get()
        if not self._task.active or grants is not None and grants.task is not self._task:
            return False
        once = (grants.write if write else grants.read) if grants is not None else None
        key = _canonical(absolute)
        if write and (self.getMode() == "plan" or self._controlFile(key)):
            return False
        task = self._task
        scoped = task.decision(key, write, claim=True)
        if scoped is not None:
            return scoped
        if not write and key in task.written and task.written[key] == task.fingerprint(key):
            return True
        entry = ("file-write:" if write else "file-read:") + key
        extra = [Path(os.path.abspath(self.cwd / path)) for path in self.getRules()["additionalDirectories"]]
        if self.getMode() == "bypassPermissions" or entry in self._fileApprovals or (once is not None and key in once) or _under(absolute, extra):
            return True
        if not write and _under(absolute, self._readOnlyRoots, includeRoot=False):
            return True
        if not self._interactive:
            return False
        id = "extw" if write else "ext"
        request: ApprovalRequest = {
            "id": id, "toolName": "写入(工作区外)" if write else "读取(工作区外)",
            "capability": "write" if write else "read",
            "summary": ("写入工作区外路径:" if write else "访问工作区外路径:") + absolute,
        }
        decision = (await self._prompt([request])).get(id, "deny")
        if (approvalChanged() or not task.active or task is not self._task or key != _canonical(absolute)
                or task.decision(key, write) is False):
            return False
        effect = FileEffect(key, write)
        if decision == "deny":
            if task.input_id:
                task.denials.add(effect)
                task.save()
            return False
        if decision == "always":
            await appendAlwaysApproved(self.approvalsFile, entry)
            self._fileApprovals.add(entry)
        if decision in ("always", "session"):
            task.allows.add(effect)
            task.save()
        elif once is not None:
            once.add(key)
        return True

    async def approveExternalRead(self, absolute: str) -> bool:
        return await self._approveExternal(absolute, write=False)

    async def approveExternalWrite(self, absolute: str) -> bool:
        return await self._approveExternal(absolute, write=True)

    async def authorizeSandboxShell(self, plan: ShellExecutionPlan, requested_roots: list[str],
                                    scope: str = "once", *, toolName: str = "Bash", description: str = "") -> ShellExecutionPlan:
        """冻结实际目录身份。任务授权仅在当前已接纳任务的命令间复用。"""
        if not requested_roots:
            return plan
        if scope not in {"once", "task", "background"} or scope == "task" and not self._task.input_id:
            raise ToolRejected("额外目录授权范围无效或尚无已接纳的任务。")
        shell = "linux" if plan.wslDistribution else "native"
        if ((shell, plan.command, _canonical(plan.cwd)) not in self._approvedShellPlans.get()
                and ("linux", plan.command, _canonical(plan.cwd)) in self._approvedShellPlans.get()):
            shell = "linux"
        approved = self.getShellPlan(plan.command, plan.cwd, shell)
        root_path = approved.workspaceRoot or str(self.cwd.resolve())
        policy = None if plan.wslDistribution else approved.sandbox or createSandboxPolicy(root_path, dict(approved.environment))
        expected = replace(approved, sandbox=policy, workspaceRoot=plan.workspaceRoot,
                           environment=tuple(sorted(sandboxEnvironment(dict(approved.environment), policy).items())))
        if (plan.workspaceRoot is not None and _canonical(plan.workspaceRoot) != _canonical(root_path)
                or plan != expected or plan.additionalWriteDirectories):
            raise ToolRejected("额外目录必须绑定已批准的工作区和 Shell 执行计划。")
        protected = (*self.protectedSettings, *map(str, self._readOnlyRoots),
                     *(policy.protectedRoots if policy else ()))
        def protected_root(root: str) -> bool:
            return (self._controlFile(root) or any(_under(root, [Path(item)]) or _under(item, [Path(root)])
                                                    for item in protected))
        if not isinstance(requested_roots, list):
            raise ToolRejected("额外写入目录必须是路径列表，命令未执行。")
        roots: list[str] = []
        task = self._task
        pending: list[tuple[str, ApprovalRequest]] = []
        mode = self.getMode()
        if mode == "plan":
            raise ToolRejected("Plan 不能增加 Shell 的可写目录。")
        force_human: set[str] = set()
        command_current = self._approvalCheck(self._restrictionMatcher(toolName, json.dumps({"command": plan.command}), plan))
        directory_checks: list[Callable[[], bool]] = []
        identities: dict[str, tuple[int, int]] = {}
        labels = {"once": "仅本次命令", "task": "当前任务内复用", "background": "仅本次后台进程树，允许跨过任务结束"}
        for requested in requested_roots:
            if (not isinstance(requested, str) or not requested or requested != requested.strip()
                    or "\0" in requested or not os.path.isabs(requested)):
                raise ToolRejected("额外写入目录必须是明确的绝对目录，命令未执行。")
            root = _canonical(requested)
            if not Path(root).is_dir() or root == _canonical(Path(root).anchor):
                raise ToolRejected("额外写入路径必须是已存在的目录且不能是磁盘根目录，命令未执行。")
            if protected_root(root):
                raise ToolRejected("额外写入目录与受保护路径重叠，命令未执行。")
            if _under(root, [Path(root_path)]) or _under(root_path, [Path(root)]) or policy and policy.allowsWrite(root):
                raise ToolRejected("该目录已在基本写入范围内，无需申请额外授权，命令未执行。")
            if any(_under(root, [Path(existing)]) or _under(existing, [Path(root)]) for existing in roots):
                raise ToolRejected("额外写入目录重复或相互包含，命令未执行。")
            roots.append(root)
            scoped = task.directory_decision(root)
            if scoped is False:
                raise ToolRejected("该额外目录与当前任务的授权冲突，命令未执行。")
            info = Path(root).stat()
            identities[root] = (info.st_dev, info.st_ino)
            directory: CallIdentity = {"ccTool": "SandboxWriteDirectory", "value": root}
            def directory_matches(entries: list[str], target: CallIdentity = directory) -> set[str]:
                return {entry for entry in entries if ruleMatches(parseRule(entry), target)}
            directory_checks.append(self._approvalCheck(directory_matches))
            directory_rule = evaluate(self.getRules(), directory)
            if directory_rule == "deny":
                raise ToolRejected("权限规则禁止向该目录授予 Shell 写入权限。")
            reusable = scope != "background" and (scoped is True or task.shell_roots.get(root) == identities[root])
            if mode == "bypassPermissions" or directory_rule == "allow" or reusable and directory_rule != "ask":
                continue
            summary = (f"沙箱增加写入目录（{labels[scope]}）：" + requested + "\n实际目标：" + root
                       + "\n任务：" + task.input_id + " " + task.original + "\n" + description + "\n" + plan.summary())
            request_id = "sandbox-shell-write" if not pending else f"sandbox-shell-write-{len(pending) + 1}"
            if directory_rule == "ask":
                force_human.add(request_id)
            details = {"tool": toolName, "command": plan.command, "cwd": plan.cwd, "workspace": root_path,
                       "taskId": task.input_id, "task": task.original, "directory": root, "description": description,
                       "writeScope": scope, "executionLocation": "sandbox"}
            pending.append((root, {"id": request_id, "toolName": "SandboxWriteDirectory", "capability": "exec",
                                   "summary": redactSecrets(self._redact(summary)), "sensitive": True, "noPersist": True,
                                   "onceOnly": True, "argsJson": json.dumps(details, ensure_ascii=False)}))
        if pending:
            if not self._interactive and (mode != "auto" or force_human):
                raise ToolRejected("本次额外目录要求人工确认，无人值守会话已停止执行。")
            answers = await self.gate.requestBatch([request for _, request in pending], forceHuman=force_human)
            if (not task.active or task is not self._task or approvalChanged()
                    or not command_current() or not all(check() for check in directory_checks)):
                raise ToolRejected("审批期间任务或权限模式已更换，命令未执行。")
            for root, request in pending:
                key = request["id"]
                if not answers.get(key):
                    if scope == "once" and task.input_id and self.gate.lastApprovalSource(key) == "human":
                        task.declined_roots.add(root)
                        task.save()
                    reason = answers.reasons.get(key) or "本次额外目录请求未获批准。"
                    raise ToolRejected(redactSecrets(self._redact(reason)))
        for requested, root in zip(requested_roots, roots):
            info = Path(root).stat()
            if (_canonical(requested) != root or not task.active or task is not self._task
                    or task.directory_decision(root) is False or protected_root(root)
                    or evaluate(self.getRules(), {"ccTool": "SandboxWriteDirectory", "value": root}) == "deny"
                    or (info.st_dev, info.st_ino) != identities[root]):
                raise ToolRejected("审批期间任务或额外目录已改变，命令未执行。")
        if scope == "task":
            task.shell_roots.update(identities)
        if policy is not None:
            policy = replace(policy, writableRoots=(*policy.writableRoots, *roots))
        return replace(plan, sandbox=policy, additionalWriteDirectories=tuple(roots))

    async def command(self, text: str) -> str | None:
        parts = text.strip().split()
        if not parts:
            return None
        name = parts[0]
        if name == "/plan":
            self.setMode("normal" if self.getMode() == "plan" else "plan")
            return f"当前权限模式为 {self.getMode()}。"
        if name in ("/bypass", "/yolo"):
            self.setDeckMode("auto" if self.getMode() == "bypassPermissions" else "bypassPermissions")
            return f"当前权限模式为 {self.getMode()}。"
        if name == "/mode":
            arg = parts[1] if len(parts) > 1 else ""
            choices = "default（人工审批）、auto（自动审批）、全权放行、plan（只读规划）"
            if not arg:
                return f"当前权限模式为 {self.getMode()}。使用 /mode 选择 {choices}。"
            if arg in {"yolo", "bypass", "bypassPermissions", "全权放行"}:
                self.setDeckMode("bypassPermissions")
            elif arg in {"default", "auto", "plan"}:
                self.setDeckMode(cast(PermissionMode, arg))
            else:
                return f"未知模式 {arg}。可选 {choices}。"
            return f"当前权限模式为 {self.getMode()}。"
        if name != "/permissions":
            return None
        sub = parts[1] if len(parts) > 1 else "list"
        if sub in {"review", "approve"}:
            await self._reload()
            if sub == "review":
                return self.projectReview.describe()
            if len(parts) != 3 or not self.projectReview.accept(parts[2]):
                return "变更已过期或没有待认可规则。请用 /permissions review 重新查看。"
            await self._reload()
            return "已认可本批项目权限规则。"
        if sub == "list":
            sections = []
            rules = self.getRules()
            for kind in ("deny", "ask", "allow"):
                rows = []
                for rule in rules[kind]:
                    owner = self._ruleOwners.get(f"{kind}:{rule}")
                    source = str(owner.path) if owner is not None and owner.path is not None else "session/cli"
                    rows.append(f"  {rule}  ({source})")
                sections.append(f"[{kind}]\n" + ("\n".join(rows) or "  (无)"))
            if self.projectReview.proposed != self.projectReview.approved:
                sections.append("项目有待认可变更，可用 /permissions review 查看。")
            return "权限规则:\n" + "\n".join(sections)
        if sub in ("add", "remove"):
            kindText = parts[2] if len(parts) > 2 else ""
            if kindText not in ("allow", "ask", "deny"):
                return "用法:/permissions add <allow|ask|deny> <规则>  或  /permissions remove <allow|ask|deny> <规则>"
            kind = cast(RuleKind, kindText)
            rule = " ".join(parts[3:])
            if not rule:
                return "缺少规则。用法:/permissions add deny Bash(rm:*)"
            if sub == "add":
                await appendRule(self.localSettingsFile, rule, kind)
                self.projectReview.remember(self.localSettingsFile, kind, rule)
                if rule not in self._interactiveRules[kind]:
                    self._interactiveRules[kind].append(rule)
                await self._reload()
                return f"✓ 已添加 {kind} 规则:{rule}(写入 {self.localSettingsFile})"
            owner = self._ruleOwners.get(f"{kind}:{rule}")
            if owner is None or owner.path is None:
                return f"✗ 规则不在任何已加载的 settings 文件中(可能是 session/CLI 规则,无法通过此命令删除):{rule}"
            if owner.source is not None or owner.kind == "managed":
                return f"✗ {owner.path} 为只读兼容/托管来源，未修改；请在原来源管理规则。"
            # 用户与项目设置重合时，后者可能拥有显示来源，写入仍遵守用户设置契约。
            user_settings = any(tier.kind == "user" and tier.path is not None
                                and _canonical(tier.path) == _canonical(owner.path) for tier in self._tiers)
            try:
                removed = await removeRule(owner.path, rule, kind, user_settings=user_settings)
            except ToolRejected:
                return "✗ 用户权限设置未确认，原文件已保留。"
            if not removed:
                return f"✗ 未在 {owner.path} 中找到规则:{rule}"
            if rule in self._interactiveRules[kind]:
                self._interactiveRules[kind].remove(rule)
            if owner.isProject():
                self.projectReview.remember(owner.path, kind, rule, remove=True)
            await self._reload()
            return f"✓ 已移除 {kind} 规则:{rule}(从 {owner.path})"
        return "用法:\n  /permissions list\n  /permissions add <allow|ask|deny> <规则>\n  /permissions remove <allow|ask|deny> <规则>"


async def createPermissionRuntime(
    cwd: Path, userRoot: Path, compatibility: Compatibility, session: Session,
    cliConfig: PermissionsConfig, ask: Callable[[str], Awaitable[str]], *,
    interactive: bool, env: Mapping[str, str], yolo: bool = False,
    readOnlyRoots: Sequence[str | Path] = (),
    controlFiles: Sequence[Path] = (),
    executionEnv: Mapping[str, str] | None = None,
    approvalPrompt: ApprovalPrompt | None = None,
    projectTrusted: bool | None = None,
    sandboxPolicy: SandboxPolicy | None = None,
) -> PermissionRuntime:
    cwd, userRoot = cwd.resolve(), userRoot.resolve()
    projectSources = [source for source in compatibility.sources if source.scope == "project" and source.resource in ("settings", "settings_local")]
    present = hasProjectConfig(cwd) or any(Path(source.path).exists() for source in projectSources)
    trusted = (projectTrusted if projectTrusted is not None else
               await shouldTrustProject(cwd, userRoot=userRoot, environ=env, projectConfigPresent=present))
    tiers: list[_Tier] = []
    def compatible(scope: str, resource: str, *, active: bool = True) -> None:
        tiers.extend(_Tier("compatible", Path(source.path), source, active) for source in compatibility.sources if source.scope == scope and source.resource == resource)
    compatible("user", "settings")
    tiers.append(_Tier("user", userRoot / "settings.json"))
    compatible("project", "settings", active=trusted)
    tiers.append(_Tier("project", cwd / ".ruocun/settings.json", active=trusted))
    compatible("project", "settings_local", active=trusted)
    tiers.append(_Tier("local", cwd / ".ruocun/settings.local.json", active=trusted))
    tiers.append(_Tier("cli", None, config=cliConfig))
    compatible("managed", "settings")
    managed = Path(enterpriseSettingsPath())
    if sys.platform == "win32" and env.get("ProgramData"):
        managed = Path(env["ProgramData"]) / "RuoCun/managed-settings.json"
    tiers.append(_Tier("managed", managed))
    prompt = approvalPrompt if approvalPrompt is not None and interactive else makeApprovalPrompt(ask, interactive)
    runtime = PermissionRuntime(cwd, session, tiers, prompt, interactive,
                                yolo or auto_approve(env), tuple(Path(root) for root in readOnlyRoots),
                                await loadAlwaysApproved(_approval_file(cwd, userRoot)), executionEnv=executionEnv,
                                sandboxPolicy=sandboxPolicy, userRoot=userRoot)
    runtime._ruleFiles.update(path.resolve() for path in controlFiles)
    await runtime._reload()
    if runtime._rules.get("defaultMode") == "plan":
        session.mode = "plan"
    elif runtime._rules.get("defaultMode") == "bypassPermissions":
        runtime._yolo = True
    return runtime
