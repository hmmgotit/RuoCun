"""定义工具和执行上下文。工具通过上下文使用当前回合绑定的目录、权限、取消状态和服务。"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict

from ..client.types import ImageData
from ..skills.types import Skill
from .web_response import WebAccess

if TYPE_CHECKING:
    from ..agent.agent_defs import AgentDefinition
    from ..agent.agent_mcp import AgentMcpRuntime
    from ..agent.background_types import WaitRequest
    from ..agent.response_recovery import RecoveryBudget
    from ..agent.tasks import TaskManager
    from ..agent.worktree import ActiveWorktree, Worktree
    from ..hooks.hooks import HookRuntime
    from ..lsp.manager import LspManager
    from ..memory.memory_audit import MemoryAuditSink
    from ..memory.project_clues import ReadReceipt
    from ..permissions.host_retry import HostRetry
    from ..platform.shell_lifetime import ShellTaskLifetime
    from ..platform.shell_plan import ShellExecutionPlan
    from ..session.cache_audit import CacheAuditSink
    from .agent import AgentRequest
    from .fetch_extract import PageExtraction
    from .managed_shell import ManagedShellManager
    from .registry import ToolRegistry, ToolSnapshot
    from .test_action import TestReceipt
    from .tool_audit import ToolAuditSink
    from .web_network import FetchImpl


def allowedInPlan(name: str, capability: str) -> bool:
    if name.startswith("mcp__") or capability in {"write", "exec"}:
        return False
    # 规划可使用既有规则批准的公开资料检索。其余联网入口可能在远端产生写入。
    return capability != "network" or name in {"WebFetch", "WebSearch"}


class ReadMeta(TypedDict):
    mtime: float
    size: int


class ToolRejected(ValueError):
    """工具在产生副作用前明确拒绝了调用，模型可按原因修正再试。"""


class ChoicePrompt(Protocol):
    async def __call__(self, question: str, options: list[str], multi: bool = False) -> str: ...


@dataclass
class ToolContext:
    workspaceRoot: str
    cwd: str | None = None
    createWorktree: Callable[[str], Worktree | None] | None = None
    activeWorktree: ActiveWorktree | None = None
    signal: threading.Event = field(default_factory=threading.Event)
    readFiles: set[str] = field(default_factory=set)
    readMeta: dict[str, ReadMeta] = field(default_factory=dict)
    pendingUnverifiedWrites: set[str] = field(default_factory=set)
    todoWriteRequired: dict[str, bool] | None = None
    approveExternalRead: Callable[[str], Awaitable[bool]] | None = None
    approveExternalWrite: Callable[[str], Awaitable[bool]] | None = None
    sessionModel: str | None = None
    currentImageData: ImageData | None = None
    headless: bool = False
    lang: str = "zh"
    todos: list[dict[str, str]] = field(default_factory=list)
    skills: list[Skill] = field(default_factory=list)
    recordSkillUse: Callable[[str], None] | None = None
    adaptSkill: Callable[[str], Awaitable[str]] | None = None
    setMode: Callable[[Literal["normal", "plan"]], None] | None = None
    planExitMode: Callable[[], str] | None = None
    askChoice: ChoicePrompt | None = None
    ask: Callable[[str], Awaitable[str]] | None = None
    notifyUser: Callable[[str], None] | None = None
    notificationEnv: Mapping[str, str] | None = None
    managedShell: ManagedShellManager | None = None
    subagentDepth: int = 0
    forkToolSnapshot: ToolSnapshot | None = None
    runAgent: Callable[[AgentRequest], Awaitable[str]] | None = None
    launchAgent: Callable[[AgentRequest], Awaitable[str]] | None = None
    agentRunsInBackground: Callable[[str], bool] | None = None
    taskManager: TaskManager | None = None
    toolHooks: HookRuntime | None = None
    toolAudit: ToolAuditSink | None = None
    cacheAudit: CacheAuditSink | None = None
    memoryAudit: MemoryAuditSink | None = None
    auditRedact: Callable[[str], str] | None = None
    mcpConfigDigest: str | None = None
    agentHookRuntime: Callable[[AgentDefinition], HookRuntime | None] | None = None
    agentMcpRuntime: Callable[[AgentDefinition, ToolRegistry, ToolContext], AgentMcpRuntime | None] | None = None
    sendToTask: Callable[[str, str], Awaitable[bool]] | None = None
    resumeAgent: Callable[[str, str], Awaitable[None]] | None = None
    messageParent: Callable[[str, Literal["progress", "attention"]], Awaitable[bool]] | None = None
    maxParallelAgents: int = 10
    requestTaskWait: Callable[[WaitRequest], str] | None = None
    rollbackTaskWait: Callable[[], None] | None = None
    onShellOutput: Callable[[Literal["stdout", "stderr"], str], None] | None = None
    getShellPlan: Callable[[str, str], ShellExecutionPlan] | None = None
    getLinuxShellPlan: Callable[[str, str], ShellExecutionPlan] | None = None
    protectedSettings: tuple[str, ...] = ()
    authorizeSandboxShell: Callable[..., Awaitable[ShellExecutionPlan]] | None = None
    shellTask: Callable[[], ShellTaskLifetime] | None = None
    hostRetry: HostRetry | None = None
    searchTools: Callable[[str], str] | None = None
    onFileAccessed: Callable[[str], None] | None = None
    onFileWritten: Callable[[str], None] | None = None
    onSkillsInstalled: Callable[[Literal["user", "project"]], None] | None = None
    fetchImpl: FetchImpl | None = None
    extractFromPage: Callable[[str, str], Awaitable[str | PageExtraction]] | None = None
    lsp: LspManager | None = None
    archiveRead: Callable[[str, int, int], Awaitable[dict[str, Any]]] | None = None
    sandboxEnabled: bool = True
    sessionSandboxEnabled: Callable[[], bool] | None = None
    projectMemoryView: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None
    projectHistoryView: Callable[
        [str, list[dict[str, Any]], Callable[[list[list[str]]], None]], list[dict[str, Any]]
    ] | None = None
    historySourceRefs: tuple[str, ...] = ()
    webAccess: WebAccess = field(default_factory=WebAccess)
    recoveryInput: str = ""
    recoveryBudget: RecoveryBudget | None = None
    stagedWrite: dict[str, str] | None = None
    persistFileRecoveryEvidence: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    toolCallId: str | None = None
    projectReadReceipts: dict[str, ReadReceipt] | None = None
    projectTestReceipts: dict[str, TestReceipt] | None = None
    projectSourceReadable: Callable[[str], bool] | None = None
    onProgress: Callable[[str, str | None], None] | None = None

    @property
    def executionRoot(self) -> str:
        return self.activeWorktree.worktree.root if self.activeWorktree is not None else self.workspaceRoot

    def currentSandboxEnabled(self) -> bool:
        return self.sessionSandboxEnabled() if self.sessionSandboxEnabled else self.sandboxEnabled


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    capability: Literal["read", "write", "exec", "plan", "network"]
    handler: Callable[[dict[str, Any], ToolContext], Awaitable[str]]
    descriptionEn: str | None = None
    apiParameters: dict[str, Any] | None = None
    checkPermissions: Callable[[str], Literal["deny", "ask"] | None] | None = None
    shouldDefer: bool = False
    persistentEffect: bool = False  # 需要独占执行并持久记录意图，原有能力标签仍用于权限判断。
    approvalScope: str | None = None  # 由本地只读适配器绑定的服务身份和操作。
    serviceCwd: str | None = field(default=None, compare=False, repr=False)  # 本地服务启动目录，仅供桌面审批。


ToolArgs = dict[str, Any]


def builtinTool(
    name: str, capability: Literal["read", "write", "exec", "plan", "network"],
    handler: Callable[[ToolArgs, ToolContext], Awaitable[str]],
    description: str, descriptionEn: str, fields: dict[str, dict[str, Any]], required: list[str] | None = None, *,
    shouldDefer: bool = False, persistentEffect: bool = False, apiParameters: dict[str, Any] | None = None,
) -> Tool:
    """声明使用标准对象参数的内置工具。每项声明有自己的必填字段表。"""
    from .schema import objectSchema

    schema = objectSchema(fields, [] if required is None else required)
    return Tool(name, description, schema, capability, handler, descriptionEn,
                apiParameters=apiParameters, shouldDefer=shouldDefer, persistentEffect=persistentEffect)
