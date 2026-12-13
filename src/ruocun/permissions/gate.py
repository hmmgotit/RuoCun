"""把规则判断和工具的权限检查合并，再处理需要审批的调用。

自动模式允许注入的分类器先判安全调用。明确拒绝携带原因，审批服务故障在交互会话中交由用户单次接手。
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

from ..approval.types import (
    ApprovalPrompt,
    ApprovalRequest,
    BatchDecisions,
    GateDecision,
)
from ..client.types import ChatMessage
from ..tools.types import Tool
from .bash.types import BashParser
from .engine import decide, decideAsync
from .identity import rememberRule
from .rules import CallIdentity, parseRule, ruleMatches
from .settings import PermissionMode, PermissionsConfig


@dataclass(frozen=True)
class ClassifierDenial:
    reason: str


Classifier = Callable[[str, str, list[ChatMessage]], Awaitable[bool | ClassifierDenial]]
MessageSource = Callable[[], list[ChatMessage]]
ApprovalSource = Literal["classifier", "human"]


class PermissionGate:
    def __init__(
        self, getMode: Callable[[], PermissionMode], getRules: Callable[[], PermissionsConfig],
        prompt: ApprovalPrompt, onRemember: Callable[[str], Awaitable[None]],
        addSessionAllow: Callable[[str], None], classify: Classifier | None = None,
        getMessages: MessageSource | None = None, *, parseBash: BashParser | None = None,
        interactive: bool = True,
        canClassify: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.getMode, self.getRules, self.prompt = getMode, getRules, prompt
        self.onRemember, self.addSessionAllow = onRemember, addSessionAllow
        self.classify = classify
        self.getMessages = getMessages if getMessages is not None else lambda: []
        self.parseBash = parseBash
        self.canClassify = canClassify
        self.interactive = interactive
        self._lastSources: ContextVar[dict[str, ApprovalSource] | None] = ContextVar("approval_sources", default=None)

    def lastApprovalSource(self, id: str) -> ApprovalSource | None:
        sources = self._lastSources.get()
        return sources.get(id) if sources is not None else None

    def _toolCheck(self, decision: GateDecision, argsJson: str, tool: Tool) -> GateDecision:
        if decision == "deny":
            return decision
        checked = tool.checkPermissions(argsJson) if tool.checkPermissions else None
        if checked == "deny" or checked == "ask" and decision == "allow" and self.getMode() != "bypassPermissions":
            return checked
        return decision

    def decide(self, toolName: str, argsJson: str, tool: Tool) -> GateDecision:
        decision = decide({"toolName": toolName, "argsJson": argsJson, "capability": tool.capability, "mode": self.getMode(), "rules": self.getRules()})
        if toolName.startswith("mcp__") and decision != "deny" and self.getMode() != "bypassPermissions":
            rules = self.getRules()
            exact = rememberRule(toolName, argsJson, tool.approvalScope)
            identity: CallIdentity = {"ccTool": toolName, "value": parseRule(exact).get("specifier", "") if exact else ""}
            if self.getMode() == "plan" or any(ruleMatches(parseRule(r), identity) for r in rules["deny"]):
                decision = "deny"
            elif exact and exact in rules["allow"] and not any(ruleMatches(parseRule(r), identity) for r in rules["ask"]):
                decision = "allow"
            else:
                decision = "ask"
        return self._toolCheck(decision, argsJson, tool)

    async def decideAsync(self, toolName: str, argsJson: str, tool: Tool) -> GateDecision:
        if toolName != "Bash":
            return self.decide(toolName, argsJson, tool)
        decision = await decideAsync({"toolName": toolName, "argsJson": argsJson, "capability": tool.capability, "mode": self.getMode(), "rules": self.getRules()}, parseBash=self.parseBash)
        return self._toolCheck(decision, argsJson, tool)

    async def requestBatch(self, requests: list[ApprovalRequest], *, forceHuman: set[str] | None = None,
                           current: Callable[[str], bool] | None = None) -> BatchDecisions:
        sources: dict[str, ApprovalSource] = {}
        self._lastSources.set(sources)
        out = BatchDecisions()
        toAsk = requests
        if self.getMode() == "auto":
            needHuman: list[ApprovalRequest] = []
            for request in requests:
                if (forceHuman is not None and request["id"] in forceHuman
                        or self.canClassify is not None and not self.canClassify(request["toolName"], request.get("argsJson", ""))):
                    needHuman.append(request)
                    continue
                try:
                    if self.classify is None:
                        raise RuntimeError("未配置自动审批服务")
                    verdict = await self.classify(request["toolName"], request.get("argsJson", ""), self.getMessages())
                except Exception:
                    if self.interactive:
                        needHuman.append({**request, "noPersist": True, "summary": "自动审批服务未完成判断，请确认本次调用。\n" + request["summary"]})
                        continue
                    verdict = False
                    out.reasons[request["id"]] = "自动审批服务未完成判断，无人值守会话已停止本次调用。"
                else:
                    if verdict is not True:
                        out.reasons[request["id"]] = verdict.reason if isinstance(verdict, ClassifierDenial) else "自动审批拒绝了本次调用。"
                out[request["id"]] = verdict is True
                sources[request["id"]] = "classifier"
            if not needHuman:
                return out
            toAsk = needHuman
        if not self.interactive:
            for request in toAsk:
                out[request["id"]] = False
                out.reasons[request["id"]] = "本次操作需要人工确认，无人值守会话已停止执行。"
            return out
        decisions = await self.prompt(toAsk)
        for request in toAsk:
            decision = decisions.get(request["id"], "deny")
            if request.get("onceOnly") and decision != "once":
                decision = "deny"
            if current is not None and not current(request["id"]):
                out[request["id"]] = False
                continue
            if decision in ("always", "session") and "argsJson" in request and not request.get("noPersist"):
                rule = rememberRule(request["toolName"], request["argsJson"], request.get("approvalScope"))
                if rule:
                    self.addSessionAllow(rule)
                    if decision == "always":
                        await self.onRemember(rule)
            sources[request["id"]] = "human"
            out[request["id"]] = decision != "deny"
        return out
