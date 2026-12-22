"""执行一轮会话的核心循环。先准备请求并读模型响应，再按权限派发工具，把助手调用和工具结果成对保存后进入下一次请求。

请求、权限和存储由各自接口提供。压缩失败则保留旧上下文并停止本轮，见 ADR-0012。
"""

from __future__ import annotations

import asyncio
import copy
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Any, Protocol, cast

from ..client.resilient import (
    IdleTimeoutError,
    ResilientContext,
    ResilientResult,
    isContextLengthError,
    isRateLimitError,
    isRetryable,
    streamChatResilient,
)
from ..client.types import StreamChatOptions, StreamDelta, ToolCall, Usage
from ..json_codec import compactJson, jsonReader, textJson
from ..obs.backend import getObsMeta
from ..session.cache_audit import cachePrefixFingerprint
from ..session.messages import flushReadImages
from ..session.session import Session
from ..tools.execute import Registry
from ..tools.registry import ToolRegistry
from ..tools.staged_write import STAGE_TOOL
from ..tools.tool_batch import (
    ToolJournal,
    UnknownToolOutcome,
    executeToolBatch,
)
from ..tools.types import ToolContext
from ..tools.write_file import writeFileTool
from .background_runtime import WaitControl, currentWaitControl
from .background_types import WaitHandle
from .execution_memory import single_line_reply
from .model_recovery import ModelRecovery
from .response_recovery import (
    RecoveryBudget,
    ResponseRecovery,
    effect_key,
    summary_reservation,
)
from .tool_batch_feedback import ToolBatchFeedback
from .turn_options import (
    ContextHooks,
    ModelRecoveryHooks,
    ToolAuthorization,
    ToolFeedbackOptions,
    TurnEvents,
    TurnPolicy,
)


class Journal(ToolJournal, Protocol):
    async def save(self, session: Session) -> None: ...
    async def replace_context(self, session: Session, messages: list[dict[str, Any]], *, reset_prompt: bool = True) -> None: ...


@dataclass(frozen=True)
class TurnResult:
    status: str
    error: str = ""
    wait: WaitHandle | None = None


@dataclass(slots=True)
class _RequestStream:
    text: list[str] = field(default_factory=list)
    exposed: bool = False
    empty_truncation: bool = False
    matched: int = 0
    emitted: int = 0
    pending: str = ""

    def suffix(self, text: str, recovery: ResponseRecovery) -> str:
        anchor = recovery.anchor
        if self.matched < 0:
            return ""
        remaining = anchor[self.matched:]
        common = min(len(text), len(remaining))
        if text[:common] != remaining[:common]:
            self.matched = -1
            return ""
        self.matched += common
        suffix = self.pending + text[common:]
        # 第二次复述也可能跨多个流式片段，排除它之前暂缓显示。
        if not self.emitted and suffix:
            for tail in recovery.echo_tails():
                if suffix.startswith(tail):
                    self.matched = -1
                    return ""
                if tail.startswith(suffix):
                    self.pending = suffix
                    return ""
            self.pending = ""
        self.emitted += len(suffix)
        return suffix


Request = Callable[[StreamChatOptions, ResilientContext], ResilientResult]
EMPTY_TRUNCATION_NOTE = files("ruocun.agent").joinpath("resources/empty-truncation.zh.txt").read_text("utf-8")
_FORCED_TOOLS = {"Write", "Edit", "NotebookEdit", "Bash"}
_TRANSIENT_MODEL_FAILURE = re.compile(r"\b5[0-9]{2}\b|overload|timeout|timed out|超时|连接.*失败|网络|非流式", re.I)


def _request(opts: StreamChatOptions, context: ResilientContext) -> ResilientResult:
    return streamChatResilient(opts, context=context)


_readJson = jsonReader("JSON不允许NaN或Infinity常量")


def sanitizeHistoryForResume(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为续写清理不可解析的 arguments，保留已有的推理和其余历史字段。"""
    cleaned = []
    for message in messages:
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            cleaned.append(message)
            continue
        updated = copy.deepcopy(message)
        for call in updated["tool_calls"]:
            function = call.get("function", {})
            try:
                _readJson(function.get("arguments") or "{}")
            except (ValueError, TypeError):
                function["arguments"] = "{}"
        cleaned.append(updated)
    return cleaned


def _safe_calls(raw: Any) -> tuple[list[ToolCall], list[tuple[str, str, str]], dict[str, str]]:
    """保存历史时把损坏的 JSON 参数归一为空对象，工具执行仍按原始参数校验。"""
    saved: list[ToolCall] = []
    calls: list[tuple[str, str, str]] = []
    names: dict[str, str] = {}
    if not isinstance(raw, list):
        raise ValueError("模型tool_calls必须为列表")
    for call in raw:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise ValueError("模型工具调用格式无效")
        fn = call["function"]
        call_id, name, args = call.get("id"), fn.get("name"), fn.get("arguments", "")
        if (not isinstance(call_id, str) or not call_id or not isinstance(name, str)
                or not name or not isinstance(args, str)):
            raise ValueError("模型工具调用缺少id、名称或JSON字符串参数")
        if call_id in names:
            raise ValueError("同一模型回答出现重复工具调用id")
        names[call_id] = name
        normalized = args
        try:
            _readJson(args)
        except ValueError:
            normalized = "{}"
        saved.append({"id": call_id, "type": "function", "function": {
            "name": name, "arguments": normalized,
        }})
        calls.append((call_id, name, args))
    return saved, calls, names


def attachHistoryRefs(ctx: ToolContext, message: dict[str, Any], refs: list[list[str]]) -> None:
    """消息保留全部版本引用，后续工具只使用历史原文来源。"""
    ctx.historySourceRefs = tuple(ref for ref, _ in refs if ref.startswith("hr-")) if refs else ()
    if refs:
        message["ruocun_history_refs"] = list(refs)


async def run_turn(
    session: Session, options: StreamChatOptions, registry: Registry, ctx: ToolContext, *,
    authorization: ToolAuthorization,
    request: Request = _request,
    journal: Journal | None = None,
    wait_control: WaitControl | None = None,
    tool_batch_scope: AbstractAsyncContextManager[None] | None = None,
    api_tools: Callable[[], list[dict[str, Any]]] | None = None,
    on_boundary: Callable[[], Awaitable[None]] | None = None,
    on_tool_boundary: Callable[[], Awaitable[None]] | None = None,
    env: Mapping[str, str] | None = None,
    events: TurnEvents = TurnEvents(),
    context_hooks: ContextHooks = ContextHooks(),
    policy: TurnPolicy = TurnPolicy(),
    recovery: ModelRecoveryHooks = ModelRecoveryHooks(),
    feedback: ToolFeedbackOptions = ToolFeedbackOptions(),
) -> TurnResult:
    """执行一个已保存用户输入的回合。造成副作用前须先提交相应执行意图。"""
    wait_control = (wait_control or currentWaitControl()) if ctx.subagentDepth == 0 else None
    saved_generation = policy.resume_generation
    recovery_state = ResponseRecovery()
    restarts = 0
    repeat = bool(saved_generation)
    user_id = events.human_input_id() if events.human_input_id else None
    if saved_generation:
        recovery_state = ResponseRecovery(text=saved_generation["text"], tools=saved_generation["tools"],
                                          attempts=saved_generation["attempts"], stalled=saved_generation["stalled"],
                                          restarted=True, effects=set(saved_generation.get("effects", [])),
                                          sources=saved_generation.get("sources", []))
        restarts = saved_generation["restarts"] + 1
        if ctx.recoveryBudget is None:
            ctx.recoveryBudget = RecoveryBudget()
        ctx.recoveryBudget.restore(saved_generation)
    elif ctx.recoveryBudget is None or not ctx.subagentDepth and not policy.completed_tool_batches:
        ctx.recoveryBudget = RecoveryBudget()
    if policy.completed_tool_batches and not saved_generation:
        recovery_state.remember_batch(session.messages)
    budget = ctx.recoveryBudget
    empty = 0
    turns = policy.completed_tool_batches  # 子代理的剩余轮数已从持久化任务扣除。
    context_retries = 0
    boundary = True
    budget_warned = False
    retry_reasoning = False
    forcing_unsupported = False
    recovery_env = env if env is not None else {}
    notice = events.notice
    report = events.recovery_notice or notice
    on_delta = events.on_delta
    compact = context_hooks.compact

    def reserve_retry() -> bool:
        if ctx.signal.is_set() or policy.budget_hard and session.overBudget():
            return False
        return budget.take(recovery_state, bool(ctx.subagentDepth))

    async def checkpoint_generation() -> None:
        if events.on_generation is not None and not ctx.signal.is_set():
            await events.on_generation(recovery_state.checkpoint(budget, turns, restarts))

    def reserve_wire_retry() -> bool:
        # 传输重试发生在请求线程。取得存储回执后才允许下一次发送。
        if not reserve_retry():
            return False
        if events.on_generation is not None:
            asyncio.run_coroutine_threadsafe(checkpoint_generation(), event_loop).result()
        return not ctx.signal.is_set()

    async def save() -> None:
        if journal is not None:
            try:
                await journal.save(session)
            except BaseException:
                if wait_control is not None and not wait_control.runtime.checkpointUnknown:
                    if wait_control.pending and session.messages and session.messages[-1].get("role") == "tool":
                        session.messages[-1]["content"] = "Error: 等待状态保存失败,未激活等待;后台结果仍待投递。"
                    wait_control.rollback()
                raise

    async def stop_recovery(reason: str, status: str = "failed") -> TurnResult:
        if recovery_state.text:
            session.messages.append(recovery_state.draft())
        await save()
        return TurnResult(status, reason)

    async def save_assistant_notice(text: str) -> None:
        assistant = {"role": "assistant", "content": text}
        session.messages.append(assistant)
        await save()
        if events.on_assistant_saved is not None:
            events.on_assistant_saved(assistant)

    def is_cancelled() -> bool:
        return ctx.signal.is_set()

    model_recovery = ModelRecovery(
        recovery_env,
        cancelled=is_cancelled,
        ask_choice=lambda: ctx.askChoice,
        save=save,
        save_assistant_notice=save_assistant_notice,
        notice=notice,
        hooks=recovery,
    )

    async def append_feedback(text: str) -> None:
        messages = [*session.messages, {"role": "system", "content": text}]
        if journal is None:
            session.messages = messages
        else:
            await journal.replace_context(session, messages, reset_prompt=False)

    tool_feedback = ToolBatchFeedback(
        recovery_env,
        cancelled=is_cancelled,
        append_feedback=append_feedback,
        notice=notice,
        options=feedback,
        productive_tools=_FORCED_TOOLS,
    )
    foreground = ctx.subagentDepth == 0 and not options.get("background")
    ctx.sessionModel = session.model
    ctx.forkToolSnapshot = None
    event_loop = asyncio.get_running_loop()
    active_request: _RequestStream | None = None

    def deliver(current: _RequestStream, value: StreamDelta) -> None:
        if (active_request is current and on_delta is not None and not ctx.signal.is_set()
                and (events.accepts_delta is None or events.accepts_delta())):
            on_delta(value)

    async def compress() -> TurnResult | None:
        assert compact is not None
        original = copy.deepcopy(session.messages)
        try:
            token = summary_reservation.set(reserve_wire_retry if recovery_state.active else None)
            try:
                await compact()
            finally:
                summary_reservation.reset(token)
        except InterruptedError:
            return TurnResult("cancelled", "压缩已取消，原上下文保留。")
        except Exception:
            # 压缩失败时保留原上下文，停止本轮的请求和工具派发。
            return TurnResult("compaction_failed", "摘要未确认，原上下文保留；本轮已停止，可修复后重试。")
        if ctx.signal.is_set():
            return TurnResult("cancelled", "本轮已取消。")
        if session.messages == original:
            return TurnResult("compaction_failed", "没有可安全缩小的历史，原文保留；本轮停止。")
        return None

    while not ctx.signal.is_set():
        if boundary:
            if turns >= policy.max_turns:
                await save()
                return TurnResult("turn_limit", "已达最大轮数，记录已保存。")
            if session.overBudget():
                if not budget_warned and notice:
                    notice(f"[成本提醒] 本次进程费用约 ¥{session.costCNY():.2f}，已达阈值 ¥{session.budgetCNY}。")
                budget_warned = True
                if policy.budget_hard:
                    await save()
                    return TurnResult("budget_limit", "已达显式硬预算上限，本轮停止。")
            if on_boundary is not None:
                await on_boundary()
                if ctx.signal.is_set():
                    break
            boundary = False
        if recovery_state.active:
            await checkpoint_generation()
        if recovery_state.active and on_boundary is not None and not ctx.subagentDepth:
            previous = len(session.messages)
            await on_boundary()
            if ctx.signal.is_set():
                break
            if (events.human_input_id() != user_id if events.human_input_id
                    else any(m.get("role") == "user" for m in session.messages[previous:])):
                user_id = events.human_input_id() if events.human_input_id else None
                recovery_state = ResponseRecovery()
                if notice:
                    notice("[已接纳新输入，停止拼接旧回答]")
        if repeat and not reserve_retry():
            if ctx.signal.is_set():
                break
            if policy.budget_hard and session.overBudget():
                return await stop_recovery("已达显式硬预算上限，本轮停止。", "budget_limit")
            return await stop_recovery("已达到恢复次数上限，未完成的回答已保存。")
        if recovery_state.active:
            if recovery_state.network:
                pause = await model_recovery.wait_for_network(recovery_state.attempts)
                if pause:
                    return await stop_recovery(pause[1], pause[0])
            if report:
                report(f"[正在自动续写 {recovery_state.attempts}/5]")
        opts = cast(StreamChatOptions, dict(options))
        opts["model"] = session.model
        opts["messages"] = copy.deepcopy(session.messages)
        opts["tools"] = api_tools() if api_tools is not None else registry.toApiTools()
        if opts["tools"]:
            opts["parallelToolCalls"] = True
        opts["extra"] = {**options.get("extra", {}), "reasoning_effort": policy.reasoning_effort}
        forced = retry_reasoning and not forcing_unsupported and bool(opts["tools"])
        if retry_reasoning:
            opts["extra"]["reasoning_effort"] = "low"
            opts["maxTokens"] = cast(int, policy.empty_retry_max_tokens)
            if forced:
                productive = [tool for tool in opts["tools"] if tool["function"]["name"] in _FORCED_TOOLS]
                opts["tools"] = productive or opts["tools"]
                opts["extra"]["tool_choice"] = "required"
        structured = single_line_reply(session.messages) or bool(opts["extra"].get("response_format"))
        if recovery_state.active and (structured or opts["extra"].get("tool_choice") == "none"):
            opts["tools"] = []
            opts["extra"].pop("tools", None)
            opts.pop("parallelToolCalls", None)
        staging = (recovery_state.tools and registry.get("Write") is writeFileTool
                   and any(t["function"]["name"] == "Write" for t in opts["tools"]))
        if recovery_state.active:
            if structured:
                recovery_state.stalled = 2
            instruction = recovery_state.instruction()
            if staging:
                opts["tools"] = [*opts["tools"], STAGE_TOOL]
                opts["parallelToolCalls"] = False
                instruction += recovery_state.stage.prompt()
            tail: list[dict[str, Any]] = []
            if recovery_state.text and not recovery_state.rewriting and not recovery_state.minimal:
                tail.append({"role": "assistant", "content": recovery_state.text[-16384:]})
            tail.append({"role": "user", "content": instruction})
            opts["recoveryTail"] = tail
            opts["messages"].extend(tail)
        if context_hooks.request_preflight is not None:
            try:
                token = summary_reservation.set(reserve_wire_retry if recovery_state.active else None)
                try:
                    opts = await context_hooks.request_preflight(opts)
                finally:
                    summary_reservation.reset(token)
            except InterruptedError:
                if recovery_state.active:
                    return await stop_recovery("上下文检查已取消，原文保留。", "cancelled")
                return TurnResult("cancelled", "上下文检查已取消，原文保留。")
            except Exception as preflight_error:
                if recovery_state.active:
                    return await stop_recovery("无法容纳必要的任务和续写内容，已保存进度。")
                return TurnResult("compaction_failed", f"上下文检查未完成，原文保留；本轮停止。{preflight_error}")
            if ctx.signal.is_set():
                break
        if (ctx.subagentDepth == 0 and isinstance(registry, ToolRegistry)
                and (ctx.runAgent is not None or ctx.launchAgent is not None)):
            ctx.forkToolSnapshot = registry.forkSnapshot([t for t in opts["tools"] if t is not STAGE_TOOL])
        if policy.budget_hard and session.overBudget():
            return await stop_recovery("已达显式硬预算上限，本轮停止。", "budget_limit")
        await checkpoint_generation()
        if ctx.signal.is_set():
            break
        repeat = True
        stream = _RequestStream()

        def on_empty_truncation(current: _RequestStream = stream) -> None:
            if active_request is current:
                current.empty_truncation = True

        opts["onEmptyTruncation"] = on_empty_truncation
        session.lastSentLength = len(session.messages)
        system = opts["messages"][0].get("content") if opts["messages"] else ""
        tools_raw = compactJson(opts["tools"])
        session.notePrefix(cachePrefixFingerprint(opts["model"], system if isinstance(system, str) else "", tools_raw))
        active_request = stream

        def receive_delta(value: StreamDelta, current: _RequestStream = stream) -> None:
            if active_request is not current:
                return
            kind = value.get("kind")
            if kind in {"content", "reasoning", "tool_call"}:
                current.exposed = True
            if kind == "content" and isinstance(value.get("text"), str):
                current.text.append(value["text"])
            if on_delta is None:
                return
            if kind == "content":
                if structured:
                    return
                if recovery_state.text and not recovery_state.tools:
                    if recovery_state.rewriting or recovery_state.restarted:
                        return
                    suffix = current.suffix(str(value.get("text", "")), recovery_state)
                    if not suffix:
                        return
                    value = {"kind": "content", "text": suffix}
            # 业务循环关闭后丢弃迟到的展示事件，可信结果由完成路径接收。
            with suppress(RuntimeError):
                event_loop.call_soon_threadsafe(deliver, current, value)

        request_error: Exception | None = None
        try:
            if wait_control is not None:
                wait_control.runtime.modelRequested()
            response = await asyncio.to_thread(
                request, opts, ResilientContext(cancel=ctx.signal.is_set, on_delta=receive_delta, reserve_retry=reserve_wire_retry,
                    project_generation=recovery_state.projection(len(opts.get("recoveryTail", []))),
                    available_tool_names=(lambda: {tool["function"]["name"] for tool in api_tools()}
                        | ({"StageWrite"} if staging else set())) if api_tools else None),
            )
        except Exception as exc:
            request_error, response = exc, None
        finally:
            active_request = None
        if response is not None and (response.usage or response.status == "complete"):
            session.addPrimaryUsage(cast(Usage | None, response.usage), opts["model"])
            if response.usage and ctx.cacheAudit is not None:
                redact = ctx.auditRedact or str
                identity = getObsMeta()
                record = {"agent": "sub" if ctx.subagentDepth else "main", "depth": ctx.subagentDepth,
                    "turn": turns, "model": opts["model"], "usage": cast(Usage, response.usage),
                    "sys": redact(system if isinstance(system, str) else ""), "tools": redact(tools_raw), "tail": ""}
                if ctx.subagentDepth:
                    record["subId"] = identity.get("runId", "")
                else:
                    record["msgs"] = redact(textJson(opts["messages"]))
                with suppress(Exception):  # 观测失败时，模型结果和工具派发照常完成。
                    ctx.cacheAudit.record(cast(Any, record))
        message = copy.deepcopy(response.message) if response is not None else {}
        content = message.get("content") or "".join(stream.text)
        cancelled = ctx.signal.is_set() or (response is not None and response.cancelled)
        if not cancelled and response is not None:
            if response.finish_reason in {"content_filter", "incomplete"}:
                return await stop_recovery("模型响应受限或中断原因不明，未执行本批工具。")
            network = response.status == "partial" or isinstance(response.error_exception, IdleTimeoutError)
            interrupted = network or response.finish_reason in {"length", "max_tokens", "max_output_tokens"}
            if network and not content and not message.get("tool_calls"):
                recovery_state.restarted |= not recovery_state.text
                recovery_state.network = True
                continue
            if interrupted and (message.get("tool_calls") or recovery_state.tools):
                recovery_state.stalled += int(recovery_state.tools)
                recovery_state.tools = True
                recovery_state.network = network
                recovery_state.text = recovery_state.text or content
                continue
            if recovery_state.active and response.status == "complete" and message.get("tool_calls"):
                offered = {t["function"]["name"] for t in opts.get("tools", [])}
                if any(not isinstance(c, dict) or not isinstance(c.get("function"), dict)
                       or c["function"].get("name") not in offered for c in message["tool_calls"]):
                    recovery_state.stalled += 1
                    continue
            if recovery_state.text and not recovery_state.tools and not message.get("tool_calls") and (response.status == "complete" or network):
                merged = recovery_state.merge(content)
                if merged is None:
                    recovery_state.stalled += 1
                    recovery_state.network = network
                    continue
                replaces = not merged.startswith(recovery_state.text) or recovery_state.restarted
                if replaces and report:
                    report("[以下为恢复后的完整回答]")
                suffix = merged if replaces else merged[len(recovery_state.text) + stream.emitted:]
                if suffix and on_delta is not None and not structured and not ctx.signal.is_set():
                    if events.accepts_delta is None or events.accepts_delta():
                        on_delta({"kind": "content", "text": suffix})
                content = merged
                recovery_state.stalled = 0
                recovery_state.restarted = False
            if interrupted and content and content.strip():
                recovery_state.text = content
                recovery_state.restarted = False
                recovery_state.network = network
                continue
        if cancelled or response is None or response.status != "complete":
            if cancelled:
                failure = "本轮已取消。"
            elif response is None:
                failure = f"模型请求失败：{type(request_error).__name__}"
            else:
                failure = response.error or "模型回答未完成，工具未执行。"
            if recovery_state.active and (cancelled or stream.exposed or content or message.get("tool_calls")):
                return await stop_recovery(failure, "cancelled" if cancelled else "failed")
            if (cancelled or stream.exposed or content or message.get("tool_calls") or
                    response is not None and (response.status == "partial" or response.deltas)):
                # 已显示的部分文字可以保存，未完成的工具调用不得派发。
                if content:
                    session.messages.append({"role": "assistant", "content": content})
                await save()
                return TurnResult("cancelled" if cancelled else "failed", failure)
            error = request_error or (response.error_exception if response is not None else None) or RuntimeError(failure)
            status = response.error_status if response is not None else getattr(error, "status", None)
            if isContextLengthError(error) or isContextLengthError(RuntimeError(failure)):
                await save()
                if recovery_state.active:
                    recovery_state.minimal = True
                if compact and context_retries < 2:
                    context_retries += 1
                    stopped = await compress()
                    if stopped:
                        return await stop_recovery(stopped.error, stopped.status) if recovery_state.active else stopped
                    continue
                return await stop_recovery("上下文仍达模型上限，记录已保留；请调整窗口或启动新会话。", "context_limit")
            if recovery_state.active:
                return await stop_recovery(failure)
            recover = None
            if foreground:
                if status == 429 or isRateLimitError(error):
                    recover = model_recovery.recover_rate_limit
                elif (isRetryable(error) or _TRANSIENT_MODEL_FAILURE.search(f"{type(error).__name__} {error}")
                      or isinstance(status, int) and 500 <= status <= 599):
                    recover = model_recovery.recover_unavailable
            if recover is not None:
                recovery_stopped = await recover()
                if recovery_stopped is not None:
                    return TurnResult(*recovery_stopped)
                continue
            if forced:
                forcing_unsupported = True
                if notice:
                    notice("[服务端不接受强制工具调用，回退成普通重试…]")
                continue
            await save()
            return TurnResult("failed", failure)
        staged: dict[str, str] | None = None
        model_recovery.reset()
        try:
            saved_calls, calls, names = _safe_calls(message.get("tool_calls", []))
            if recovery_state.active:
                for _, name, raw in calls:
                    if not isinstance(_readJson(raw), dict):
                        raise ValueError("工具参数不是完整对象。")
                    if name != "StageWrite":
                        registry.validate(name, raw)
            if staging and ("StageWrite" in names.values() or recovery_state.stage.parts):
                staged = recovery_state.stage.receive(saved_calls)
                if staged is None:
                    recovery_state.network = False
                    recovery_state.stalled = 0
                    continue
                saved_calls, calls, names = _safe_calls(saved_calls)
        except (ValueError, TypeError, KeyError) as exc:
            if recovery_state.active:
                recovery_state.tools = True
                recovery_state.stalled += 1
                continue
            await save()
            return TurnResult("failed", str(exc))
        effects = [effect_key(name, raw) for _, name, raw in calls if (tool := registry.get(name)) is not None
                   and (tool.persistentEffect or tool.capability in {"write", "exec"} or name.startswith("mcp__"))]
        checking = recovery_state.active or recovery_state.checking
        if checking and effects:
            if len(set(effects)) != len(effects) or recovery_state.effects.intersection(effects):
                recovery_state.duplicate = True
                recovery_state.tools = True
                recovery_state.stage.parts.clear()
                recovery_state.stage.path = ""
                continue
        if not (isinstance(content, str) and content.strip()) and not calls:
            empty += 1
            if empty > policy.empty_max_retries:
                await save()
                return TurnResult("failed", "模型连续返回空回答，已停止本轮。")
            retry_reasoning = stream.empty_truncation
            forcing_unsupported = False
            if retry_reasoning:
                note = EMPTY_TRUNCATION_NOTE if opts["tools"] else "上次生成耗完预算。请利用已有信息直接给出简短答复。"
                session.messages.append({"role": "system", "content": note})
                await save()
                if notice:
                    notice("[思考耗尽输出预算，提示收敛后重试…]")
            continue
        recovery_state.effects.update(effects)
        recovery_state = ResponseRecovery(effects=recovery_state.effects, checking=checking and not effects)
        empty = 0
        retry_reasoning = False
        forcing_unsupported = False
        context_retries = 0
        # 保留助手消息中的 Chat reasoningContent 与 Responses 加密推理项。
        # 后续请求需要这些历史，按角色和正文重建会丢失它们。
        message["role"] = "assistant"
        message["content"] = content
        if saved_calls:
            message["tool_calls"] = saved_calls
        if events.prepare_assistant is not None:
            events.prepare_assistant(message)
        session.messages.append(message)
        await save()
        if events.on_assistant_saved is not None:
            events.on_assistant_saved(message)
        if not calls:
            if structured and on_delta is not None:
                on_delta({"kind": "content", "text": content})
            return TurnResult("complete")

        if events.on_tool_batch_saved is not None and not ctx.signal.is_set():
            await events.on_tool_batch_saved(turns + 1, list(names))

        try:
            async with tool_batch_scope if tool_batch_scope is not None else nullcontext():
                batch = await executeToolBatch(
                    calls, registry, replace(ctx, stagedWrite=staged) if staged else ctx, approve=authorization.approve, journal=journal,
                    authorize=authorization.authorize, authorize_batch=authorization.authorize_batch,
                    call_scope=authorization.call_scope, permission_mode=authorization.permission_mode,
                    on_status=events.on_tool_status,
                )
        except UnknownToolOutcome as exc:
            return TurnResult("outcome_unknown", str(exc))
        if events.prepare_tool is not None:
            for tool_message in batch.messages:
                events.prepare_tool(tool_message)
        session.messages.extend(batch.messages)
        if wait_control is not None and wait_control.pending and journal is None:
            wait_control.rollback()
            return TurnResult("failed", "TaskWait 需要会话保存接口。")
        await save()
        if events.on_tool_message is not None:
            saved_by_id = {call["id"]: call for call in saved_calls}
            for tool_message in batch.messages:
                events.on_tool_message(saved_by_id[tool_message["tool_call_id"]], tool_message)
        if events.on_tool_result is not None:
            for tool_message in batch.messages:
                events.on_tool_result(names[tool_message["tool_call_id"]], tool_message["content"])
        if batch.approval_incomplete:
            return TurnResult("failed", "权限确认未完成，现场已保存，本轮已停止。")
        if wait_control is not None and wait_control.pending:
            if ctx.signal.is_set():
                wait_control.rollback()
                return TurnResult("cancelled", "本轮已取消。")
            handle = wait_control.commit()
            if handle is not None:
                return TurnResult("waiting", wait=handle)
        projected = flushReadImages(session.messages)
        if projected is not session.messages:
            if journal is None:
                session.messages = projected
            else:
                await journal.replace_context(session, projected, reset_prompt=False)
        if on_tool_boundary is not None and not ctx.signal.is_set():
            # 助手和工具结果配对、图片投影也已提交后，才发布工具批产生的会话状态。
            await on_tool_boundary()
        check_background = feedback.has_running_background
        running = check_background() if check_background is not None else False
        await tool_feedback.after_tool_batch(list(names.values()), batch.failure_messages(), running_background=running)
        if turns == policy.max_turns - 5 and notice:
            notice(f"[轮数提醒：接近最大轮数 {turns + 1}/{policy.max_turns:g}]")
        turns += 1
        repeat = False
        boundary = True
    if recovery_state.active:
        return await stop_recovery("本轮已取消。", "cancelled")
    return TurnResult("cancelled", "本轮已取消。")
