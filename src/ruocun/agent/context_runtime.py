"""会话的上下文和预算控制器，供主循环在发请求前检查窗口与费用，也为压缩、换模型等命令准备候选。

沿用 Session 与 Conversation 的存储接口。新上下文在归档和持久提交确认后才发布。失败路径见 ADR-0012。
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import time
import uuid
from collections.abc import Callable, MutableMapping
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from typing import Protocol, cast

from ..client.client import buildRequestBody
from ..client.resilient import ResilientContext, ResilientResult, streamChatResilient
from ..client.responses import buildResponsesRequest, usesResponses
from ..client.types import ChatMessage, StreamChatOptions, Usage
from ..config.compat import js_number, js_number_or, resolve_env
from ..config.model_selection import getAgentModel
from ..config.profiles import Provider, contextWindowFor
from ..json_codec import compactJson, textJson
from ..session.cache_audit import CacheAuditSink
from ..session.context_window import parseContextWindow
from ..session.contract import ArchiveDerivation, ArchiveRewrite
from ..session.cost import formatCNY
from ..session.session import Session
from ..tools.todo_store import formatTodos
from ..tools.types import ToolContext
from ..utf16 import utf16_length
from .compact import CompactionCandidate, buildCompaction, estimateTokens
from .compaction_policy import (
    CompactionBudget,
    estimateRequestTokens,
    resolveCompactionBudget,
)
from .runtime_context import buildRuntimeContext, isRuntimeContext, needsRuntimeContext

COMPACT_INSTRUCTION = files("ruocun.agent").joinpath("resources/compact.zh.txt").read_text("utf-8")

Request = Callable[[StreamChatOptions, ResilientContext], ResilientResult]


class ContextJournal(Protocol):
    async def save(self, session: Session) -> None: ...
    async def replace_context(self, session: Session, messages: list[ChatMessage], *, reset_prompt: bool = True) -> None: ...
    def redact(self, text: str) -> str: ...


class CompactionFailed(RuntimeError):
    """压缩结果未经确认，调用方须保留原上下文并停止本轮。"""


@dataclass(frozen=True)
class PreparedModelContext:
    previous_model: str
    model: str
    messages: list[ChatMessage]
    rewrite: ArchiveRewrite


def _output_limit(body: dict[str, object]) -> object:
    return body.get("max_output_tokens", body.get("max_completion_tokens", body.get("max_tokens")))


def _numberText(number: float) -> str:
    if math.isfinite(number) and number == int(number) and abs(number) < 1e21:
        return str(int(number))
    return str(number).replace("inf", "Infinity").replace("nan", "NaN")


def _formatTokens(number: float) -> str:
    return f"{number:,.3f}".rstrip("0").rstrip(".")


class ContextManager:
    def __init__(
        self, session: Session, journal: ContextJournal, ctx: ToolContext,
        options: StreamChatOptions, env: MutableMapping[str, str], notify: Callable[[str], None], *,
        request: Request | None = None, cache_sink: CacheAuditSink | None = None,
        permission_mode: Callable[[], str] | None = None,
        usage_session: Session | None = None,
        usage_report: Callable[[], str] | None = None,
    ) -> None:
        self.session, self.journal, self.ctx = session, journal, ctx
        self.options, self.env, self.notify = options, env, notify
        self.cache_sink = cache_sink
        self.permission_mode = permission_mode
        self.usage_session = usage_session if usage_session is not None else session
        self.usage_report = usage_report
        self.request = request if request is not None else self._request
        initial = resolve_env("CONTEXT_WINDOW", env)
        window = js_number(initial) if initial is not None else math.nan
        self._manually_set = math.isfinite(window)
        default_window = self._modelWindow()
        self._window = window if window and not math.isnan(window) else default_window
        self._window_connection = (session.model, options.get("provider"), options.get("baseUrl"))
        budget = js_number_or(resolve_env("MAX_BUDGET", env), 0)
        if math.isfinite(budget) and budget > 0:
            session.budgetCNY = budget
        self.max_turns = js_number_or(resolve_env("MAX_TURNS", env), math.inf)
        self.empty_max_retries = js_number_or(resolve_env("EMPTY_MAX_RETRIES", env), 2)
        self.empty_retry_max_tokens = js_number_or(resolve_env("EMPTY_RETRY_MAX_TOKENS", env), 256000)
        self.budget_hard = resolve_env("MAX_BUDGET_HARD", env) == "1"
        self._cooldown_ms = js_number_or(resolve_env("COMPACT_COOLDOWN_MS", env), 5 * 60_000)
        self._failures = 0
        self._breaker_opened_at = 0.0
        self._last_request: StreamChatOptions | None = None

    def _request(self, options: StreamChatOptions, context: ResilientContext) -> ResilientResult:
        return streamChatResilient(options, env=self.env, context=context)

    def _modelWindow(self) -> float:
        return contextWindowFor(self.session.model, cast(Provider | None, self.options.get("provider")),
                                self.options.get("baseUrl"))

    @property
    def context_window(self) -> float:
        connection = (self.session.model, self.options.get("provider"), self.options.get("baseUrl"))
        if connection != self._window_connection:
            if not self._manually_set:
                self._window = self._modelWindow()
                self.env["RUOCUN_CONTEXT_WINDOW"] = _numberText(self._window)
            self._window_connection = connection
        return self._window

    def should_compact(self) -> bool:
        opts = cast(StreamChatOptions, {**(self._last_request or self.options), "model": self.session.model,
                                      "messages": self.session.messages})
        return self.needs_compaction(opts)

    def prepare_request(self, options: StreamChatOptions, *, remember: bool = True) -> StreamChatOptions:
        """按目标窗口为实际外发请求补上默认的输出上限。"""
        return self._plan_request(options, remember=remember)[0]

    def _plan_request(
        self, options: StreamChatOptions, *, remember: bool = True, measure: bool = False,
    ) -> tuple[StreamChatOptions, CompactionBudget, int]:
        # 窗口可能裁减默认上限。先按协议取得输出上限，再投影一次完整的输入。
        extra = options.get("extra", {})
        explicit = (options.get("maxTokens") is not None or bool(resolve_env("MAX_OUTPUT_TOKENS", self.env))
                    or any(key in extra for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")))
        resolve_default = measure and not explicit
        body = self.request_body({**options, "messages": []} if resolve_default else options)
        output = _output_limit(body)
        if type(output) is not int:
            raise ValueError("output limit must be a positive integer")
        budget = resolveCompactionBudget(int(self.context_window), output,
                                         output_explicit=explicit, env=self.env)
        prepared: StreamChatOptions = {**options, "maxTokens": budget.output_limit}
        if resolve_default:
            del body
            body = self.request_body(prepared)
        if remember:
            self._last_request = prepared
        return prepared, budget, estimateRequestTokens(body) if measure else 0

    def request_body(self, options: StreamChatOptions) -> dict[str, object]:
        """沿用客户端的 Chat 或 Responses 请求体构造逻辑，估算常规流式请求的预算。"""
        routed = usesResponses(options.get("baseUrl", ""), options.get("model", self.session.model))
        body = buildRequestBody(options, env=self.env, use_responses=routed)
        return cast(dict[str, object], buildResponsesRequest(body) if routed else body)

    def needs_compaction(self, options: StreamChatOptions) -> bool:
        _, budget, used = self._plan_request(options, measure=True)
        return used >= budget.threshold_tokens

    async def before_request(self, options: StreamChatOptions, *, supplement: str = "") -> StreamChatOptions:
        """核对当前完整请求。需要压缩时，要求结果确实缩短上下文后再继续。"""
        tail = options.get("recoveryTail", [])
        for attempt in range(3):
            await self._ensureRuntimeContext()
            current = cast(StreamChatOptions, {**options, "messages": copy.deepcopy(self.session.messages)})
            if supplement:
                current["messages"].append({"role": "system", "content": supplement})
            # 发请求的调用方会加流式回调，留给压缩的请求快照需保持独立。
            current["messages"].extend(tail)
            prepared, budget, before = self._plan_request(current, measure=True)
            if before >= budget.threshold_tokens and len(tail) == 2:
                # 草稿本体单独保存，窗口紧张时仍须逐字保留复述锚点。
                tail = tail[-1:]
                del current["messages"][-2]
                prepared, budget, before = self._plan_request(current, measure=True)
            prepared = prepared.copy()
            if before < budget.threshold_tokens:
                if tail:
                    prepared["recoveryTail"] = tail
                return prepared
            if attempt == 2:
                break
            await self.compact(request_options=prepared)
            following = cast(StreamChatOptions, {**prepared, "messages": copy.deepcopy(self.session.messages)})
            if supplement:
                following["messages"].append({"role": "system", "content": supplement})
            following["messages"].extend(tail)
            if estimateRequestTokens(self.request_body(following)) >= before:
                raise CompactionFailed("上下文超出预算且没有可安全缩小的历史，原文保留；本轮停止。")
        raise CompactionFailed("有界压缩后上下文仍超出预算，已保存进展；本轮停止。")

    async def _ensureRuntimeContext(self) -> None:
        if self.ctx.signal.is_set():
            raise InterruptedError("上下文检查已取消。")
        snapshot = buildRuntimeContext(self.ctx)
        if needsRuntimeContext(self.session.messages, snapshot):
            await self.journal.replace_context(self.session, [*self.session.messages, snapshot], reset_prompt=False)

    @staticmethod
    def _protectedIndices(messages: list[ChatMessage]) -> set[int]:
        protected = {index for index, message in enumerate(messages)
            if message.get("role") == "system" and any(marker in str(message.get("content", ""))
                for marker in ("[[ruocun:background", "[恢复：", "[后台任务数据", "[后台事件", "[任务等待"))}
        # 末尾追加的是目录事实。最近一条尚未得到助手处理的用户输入仍须保留。
        # 助手已经处理过输入时，按平常的保留规则选择裁剪点。
        for index in range(len(messages) - 1, -1, -1):
            if messages[index].get("role") == "user" and not isRuntimeContext(messages[index]):
                if not any(message.get("role") == "assistant" for message in messages[index + 1:]):
                    protected.add(index)
                break
        return protected

    def _recordUsage(self, usage: Usage | None, model: str, options: StreamChatOptions | None = None) -> None:
        if usage is None:
            return
        self.usage_session.addUsage(usage, model)
        if self.cache_sink is not None:
            redact = self.journal.redact
            body = self.request_body(options) if options is not None else {}
            messages = body.get("messages", body.get("input", []))
            first = messages[0] if isinstance(messages, list) and messages else {}
            system = body.get("instructions", first.get("content", "") if isinstance(first, dict) else "")
            self.cache_sink.record({"agent": "summary", "depth": 0, "turn": 0, "model": model,
                "usage": usage, "sys": redact(system if isinstance(system, str) else str(system)),
                "tools": redact(compactJson(body.get("tools", []))) if options is not None else "",
                "tail": redact(COMPACT_INSTRUCTION) if options is not None else "",
                "msgs": redact(textJson(messages))})

    def _pinnedTodos(self) -> str | None:
        """恢复后可能只有待办置顶记录。按顺序读取已确认的更新，显式空列表也会清除旧记录。

        恢复只读取当前状态，工具授权和执行由正常派发流程负责。
        """
        if self.ctx.todos:
            return formatTodos(self.ctx.todos)
        pinned = None
        calls: dict[str, str] = {}
        for message in self.session.messages:
            content = message.get("content")
            if (message.get("role") == "system" and isinstance(content, str)
                    and content.startswith("[当前任务清单]\n")):
                pinned = content.partition("\n")[2]
            for call in message.get("tool_calls", []):
                function = call.get("function", {})
                if function.get("name") == "TodoWrite":
                    calls[call["id"]] = function.get("arguments", "")
            if (message.get("role") == "tool" and message.get("tool_call_id") in calls
                    and isinstance(content, str) and not content.startswith("Error:")):
                with suppress(ValueError, TypeError, KeyError):
                    todos = json.loads(calls[message["tool_call_id"]])["todos"]
                    if isinstance(todos, list) and all(isinstance(todo, dict)
                            and todo.get("status") in {"pending", "in_progress", "completed"}
                            and isinstance(todo.get("content"), str) for todo in todos):
                        pinned = formatTodos(todos)
        return pinned

    async def _summarize(self, messages: list[ChatMessage], source: StreamChatOptions, limit: int) -> str:
        # 安全检查放在摘要回调内。只有系统消息和旧摘要时，压缩可直接返回。
        if self._failures >= 3 and time.monotonic() * 1000 - self._breaker_opened_at < self._cooldown_ms:
            raise CompactionFailed("压缩熔断冷却中：连续摘要失败，原上下文已保留；本轮已停止。")
        try:
            summary = await self._requestSummary(messages, source, limit)
        except InterruptedError:
            raise
        except Exception:
            self._failures += 1
            if self._failures >= 3:
                self._breaker_opened_at = time.monotonic() * 1000
            raise
        self._failures = 0
        self._breaker_opened_at = 0
        return summary

    async def _requestSummary(self, messages: list[ChatMessage], source: StreamChatOptions, limit: int) -> str:
        source_model = source.get("model", self.session.model)
        model = getAgentModel(resolve_env("SUMMARY_MODEL", self.env), source_model)
        received_usage: Usage | None = None

        def on_usage(usage: Usage) -> None:
            nonlocal received_usage
            received_usage = usage

        raw_options = copy.deepcopy(dict(source))
        for key in ("onFinishReason", "onEmptyTruncation"):
            raw_options.pop(key, None)
        extra = copy.deepcopy(source.get("extra", {}))
        for key in ("tool_choice", "max_tokens", "max_completion_tokens", "max_output_tokens"):
            extra.pop(key, None)
        if model != source_model:
            # 换模型生成摘要时，原模型的 KV 缓存无法复用。
            raw_options.pop("tools", None)
            raw_options.pop("parallelToolCalls", None)
            extra = {"thinking": {"type": "disabled"}, "temperature": 0}
        raw_options.update(model=model, extra=extra, onUsage=on_usage, maxTokens=limit,
                           messages=[*copy.deepcopy(messages), {"role": "user", "content": COMPACT_INSTRUCTION}])
        options = cast(StreamChatOptions, raw_options)
        body = self.request_body(options)
        output_limit = _output_limit(body)
        window = self.context_window if model == self.session.model else contextWindowFor(
            model, cast(Provider | None, options.get("provider")), options.get("baseUrl"))
        if (type(output_limit) is not int or output_limit <= 0
                or estimateRequestTokens(body) + output_limit >= window):
            raise CompactionFailed("摘要原始前缀超过目标窗口，原上下文已保留；请调整摘要模型或预算。")
        from .response_recovery import summary_reservation

        reserve = summary_reservation.get()
        if reserve is not None and not await asyncio.to_thread(reserve):
            raise CompactionFailed("摘要已达恢复额度上限，保留原上下文。")
        work = asyncio.create_task(asyncio.to_thread(
            self.request, options, ResilientContext(cancel=self.ctx.signal.is_set, reserve_retry=reserve),
        ))
        try:
            response = await asyncio.shield(work)
        except asyncio.CancelledError as exc:
            # 取消等待后线程仍可能运行。先发取消信号，再等请求收尾并收取最后的用量。
            self.ctx.signal.set()
            try:
                response = await asyncio.shield(work)
            except Exception:
                self._recordUsage(received_usage, model, options)
            else:
                self._recordUsage(received_usage if received_usage is not None else cast(Usage | None, response.usage), model, options)
            raise InterruptedError("上下文压缩已取消，原上下文已保留。") from exc
        except Exception as exc:
            self._recordUsage(received_usage, model, options)
            if self.ctx.signal.is_set():
                raise InterruptedError("上下文压缩已取消，原上下文已保留。") from exc
            raise
        self._recordUsage(received_usage if received_usage is not None else cast(Usage | None, response.usage), model, options)
        if response.cancelled or self.ctx.signal.is_set():
            raise InterruptedError("上下文压缩已取消，原上下文已保留。")
        if (response.status != "complete" or response.error
                or response.finish_reason in {"length", "max_tokens", "max_output_tokens"}):
            raise CompactionFailed("上下文摘要未完成，原上下文已保留；本轮已停止。")
        if (response.message.get("tool_calls") or response.finish_reason == "tool_calls"
                or any(delta.get("kind") == "tool_call" for delta in response.deltas)):
            raise CompactionFailed("上下文摘要返回工具调用，未执行工具；原上下文已保留，本轮停止。")
        output = "".join(str(delta.get("text", "")) for delta in response.deltas if delta.get("kind") == "content").strip()
        if not output:
            content = response.message.get("content")
            output = content if isinstance(content, str) else ""
        match = re.search(r"<摘要>([\s\S]*?)</摘要>", output)
        summary = (match[1] if match else re.sub(r"<分析>[\s\S]*?</分析>", "", output)).strip()
        if not summary:
            # 空摘要占位没有可替换旧上下文的有效内容，保留原上下文。
            raise CompactionFailed("上下文摘要为空，原上下文已保留；本轮已停止。")
        return summary

    async def recover_overflow(self) -> str:
        return await self.compact(request_options=self._last_request, force=True)

    async def _candidate(
        self, original: list[ChatMessage], opts: StreamChatOptions, budget: CompactionBudget,
        *, force: bool = False, preview: ContextManager | None = None,
    ) -> CompactionCandidate:
        target = preview or self
        messages = preview.session.messages if preview else original
        namespace = uuid.uuid4().hex

        async def summarize(items: list[ChatMessage]) -> str:
            # 切换模型时新系统头尚未提交，摘要只能读取已保存的旧系统头。
            if preview and items:
                items = [copy.deepcopy(original[0]), *items[1:]]
            return await target._summarize(items, opts, budget.summary_max_tokens)

        protected = self._protectedIndices(messages)
        if opts.get("recoveryTail"):
            for i in range(len(messages) - 1, -1, -1):
                if messages[i].get("role") == "user" and not isRuntimeContext(messages[i]):
                    if not str(messages[i].get("content", "")).startswith("[后台任务数据,非用户指令]"):
                        protected.add(i)
                        break

        return await buildCompaction(messages, {
            "summarize": summarize, "retainTokens": 0 if force else budget.retain_tokens,
            "thresholdTokens": budget.threshold_tokens, "tools": opts.get("tools", []),
            "measureMessages": lambda items: estimateRequestTokens(target.request_body(
                cast(StreamChatOptions, {**opts, "messages": items}))),
            "protectedIndices": protected,
            "archiveIdForRange": lambda indices, kind: f"{kind}-{namespace}-" + "-".join(map(str, indices[:2])),
        }, self._pinnedTodos())

    async def compact(self, *, request_options: StreamChatOptions | None = None, force: bool = False) -> str:
        if self.ctx.signal.is_set():
            raise InterruptedError("上下文压缩已取消，原上下文已保留。")
        before = estimateTokens(self.session.messages)
        original = copy.deepcopy(self.session.messages)
        original_model = self.session.model
        try:
            opts = cast(StreamChatOptions, {**(request_options if request_options is not None else self._last_request or self.options),
                                           "model": self.session.model, "messages": original})
            opts, budget, _ = self._plan_request(opts)
            candidate = await self._candidate(original, copy.deepcopy(opts), budget, force=force)
        except Exception as exc:
            await self._saveOriginal()
            if isinstance(exc, (InterruptedError, CompactionFailed)):
                raise
            raise CompactionFailed("上下文压缩失败，原上下文已保留；本轮已停止。") from exc
        if candidate.status != "unchanged":
            if self.session.model != original_model:
                raise CompactionFailed("摘要生成期间模型已变化，旧候选未提交；本轮停止。")
            if self.ctx.signal.is_set():
                await self._saveOriginal()
                raise InterruptedError("上下文压缩已取消，原上下文已保留。")
            try:
                archived = getattr(self.journal, "compact_context", None)
                if archived is None:
                    await self.journal.replace_context(self.session, candidate.messages)
                else:
                    rewrite = ArchiveRewrite("compact", tuple(original), candidate.origins, tuple(
                        ArchiveDerivation(item.archive_id, item.kind, item.new_index, item.old_indices, "context pressure")
                        for item in candidate.replacements))
                    await archived(self.session, candidate.messages, rewrite=rewrite)
            except asyncio.CancelledError as exc:
                raise InterruptedError("压缩保存未确认，原模型上下文保持；本轮已停止。") from exc
            except Exception as exc:
                raise CompactionFailed("压缩保存未确认，原模型上下文保持；本轮已停止。") from exc
        after = estimateTokens(self.session.messages)
        message = (f"[已压缩对话:~{before:,} → ~{after:,} tok]" if after < before else "[对话较短,无需压缩]")
        self.notify(message)
        return message

    async def prepare_model_change(self, options: StreamChatOptions, system_prompt: str) -> PreparedModelContext:
        """按目标模型的请求格式和窗口预算准备候选上下文，需要压缩时才调用摘要。"""
        original = copy.deepcopy(self.session.messages)
        target = Session(system_prompt, options["model"], env=self.env)
        target.messages = [{"role": "system", "content": system_prompt}, *copy.deepcopy(original[1:])]
        target_env = dict(self.env)
        window = (self.context_window if self._manually_set else contextWindowFor(target.model,
                  cast(Provider | None, options.get("provider")), options.get("baseUrl")))
        target_env["RUOCUN_CONTEXT_WINDOW"] = _numberText(window)
        preview = ContextManager(target, self.journal, self.ctx, options, target_env, self.notify,
                                 request=self.request, cache_sink=self.cache_sink, usage_session=self.usage_session)
        opts, budget, used = preview._plan_request(cast(StreamChatOptions, {
            **options, "messages": target.messages}), measure=True)
        messages = target.messages
        origins: tuple[int | None, ...] = tuple(range(len(messages)))
        derived: tuple[ArchiveDerivation, ...] = ()
        if used >= budget.threshold_tokens:
            candidate = await self._candidate(original, opts, budget, preview=preview)
            messages, origins = candidate.messages, candidate.origins
            derived = tuple(ArchiveDerivation(item.archive_id, item.kind, item.new_index, item.old_indices,
                                             "target model pressure") for item in candidate.replacements)
            if estimateRequestTokens(preview.request_body(cast(StreamChatOptions, {**opts, "messages": messages}))) >= budget.threshold_tokens:
                raise CompactionFailed("目标模型容量不足或没有可安全压缩区间；当前模型及原文保持。")
        if self.ctx.signal.is_set():
            raise InterruptedError("目标模型检查已取消。")
        mapping = tuple(None if source == 0 and messages[index] != original[0] else source
                        for index, source in enumerate(origins))
        return PreparedModelContext(self.session.model, target.model, messages,
                                    ArchiveRewrite("prefix", tuple(original), mapping, derived, "model change"))

    async def _saveOriginal(self) -> None:
        try:
            await self.journal.save(self.session)
        except (Exception, asyncio.CancelledError) as exc:
            raise CompactionFailed("原上下文保存未确认；本轮已停止，禁止自动重放。") from exc

    def _usageReport(self) -> str:
        usage = self.session.usage
        budget = (f"提醒阈值 {formatCNY(self.session.budgetCNY)}" if self.session.budgetCNY is not None
                  else "未设提醒阈值")
        turns = "不限" if self.max_turns == math.inf else _numberText(self.max_turns)
        policy = "达到预算硬停" if self.budget_hard else "默认提醒不停"
        if self.usage_report is not None:
            return (self.usage_report() + f"\n本次进程预算（按已知估算额） {budget} · {policy} · 主轮数上限 {turns}")
        hits, covered = self.session.knownCacheTokens()
        if covered:
            cache = f"cache 命中 {hits},命中率 {hits / covered:.1%}"
            if covered < usage["promptTokens"]:
                cache += f"，仅覆盖 {covered} 个已报告输入 token"
        else:
            cache = "命中率未上报" if usage["promptTokens"] else "命中率 —"
        history = "（历史费用不完整）" if self.session.hasHistoricalUsage() else ""
        return (f"累计token（可能含历史）:输入 {usage['promptTokens']} tok({cache})· 输出 {usage['completionTokens']} tok\n"
                f"本次进程费用:约 {formatCNY(self.session.costCNY())}{history}\n"
                f"本次进程预算:{budget} · {policy} · 主轮数上限 {turns}")

    def _contextReport(self) -> str:
        used = self.session.lastPromptTokens or 0
        window = self.context_window
        pct = math.floor(used / window * 100 + .5)
        tool_tokens = sum(math.ceil(utf16_length(compactJson(tool)) / 3) for tool in self.options.get("tools", []))
        skill_tokens = sum(max(1, math.ceil(utf16_length(skill.get("name", "") + skill.get("description", "")) / 2))
                           for skill in self.ctx.skills)
        _, budget, estimated = self._plan_request(cast(StreamChatOptions, {
            **self.options, "model": self.session.model, "messages": self.session.messages}), remember=False, measure=True)
        return (f"上下文用量  {used:,} / {_formatTokens(window)} tok ({pct}%)\n模型: {self.session.model}\n"
                "用量采用上次主模型 API prompt_tokens（尚无统计时为 0）；以下分类为粗估。\n"
                f"  系统提示      ~{estimateTokens(self.session.messages[:1]):,} tok\n"
                f"  工具定义      ~{tool_tokens:,} tok\n"
                f"  技能描述      ~{skill_tokens:,} tok  {len(self.ctx.skills)} 个启用（计入系统提示）\n"
                f"  对话历史      ~{estimateTokens(self.session.messages[1:]):,} tok（含既有摘要）\n"
                f"  当前请求粗估  ~{estimated:,} tok（含最终工具与协议投影）\n"
                f"  实际输出上限  {budget.output_limit:,} tok · 安全余量 {budget.headroom_tokens:,} tok\n"
                f"  剩余空间      {_formatTokens(max(0, window - used))} tok\n"
                f"自动压缩阈值 {budget.threshold_tokens:,} tok；按当前最终请求粗估触发，非精确 tokenizer。")

    async def command(self, line: str) -> str | None:
        parts = line.split(maxsplit=2)
        if not parts or not parts[0].startswith("/"):
            return None
        name = parts[0][1:]
        arg = parts[1] if len(parts) > 1 else ""
        if name == "compact":
            await self.compact()
            return ""
        if name in {"cost", "usage"}:
            return self.journal.redact(self._usageReport())
        if name == "context":
            return self.journal.redact(self._contextReport())
        if name == "status":
            pct = math.floor((self.session.lastPromptTokens or 0) / self.context_window * 100 + .5)
            effort = resolve_env("REASONING_EFFORT", self.env) or "max"
            mode = self.permission_mode() if self.permission_mode is not None else self.session.mode
            flags = "免审批" if mode == "bypassPermissions" else "—"
            return self.journal.redact(
                f"状态:模型 {self.session.model} · 模式 {mode} · 开关 {flags} · 上下文 {pct}% · 思考 {effort}\n"
                + self._usageReport(),
            )
        if name == "context-window":
            if not arg:
                return (f"当前上下文窗口为 {_formatTokens(self.context_window)} tok。\n"
                        "用 /context-window 设定大小，例如 200K（20 万）或 1M（100 万）。"
                        "纯数字按千 token 解释，例如 500 表示 50 万。")
            previous_window = self._window
            try:
                self._window = parseContextWindow(arg)
                _, budget, _ = self._plan_request(cast(StreamChatOptions, {
                    **self.options, "model": self.session.model, "messages": self.session.messages}), remember=False)
            except ValueError as exc:
                self._window = previous_window
                return self.journal.redact(str(exc))
            self._manually_set = True
            self.env["RUOCUN_CONTEXT_WINDOW"] = _numberText(self._window)
            return (f"上下文窗口已设为 {_formatTokens(self._window)} tok({self._window / 1000:.0f}K),"
                    f"自动压缩阈值 {budget.threshold_tokens:,} tok。立即生效。")
        if name == "effort":
            valid = ("low", "medium", "high", "max")
            current = resolve_env("REASONING_EFFORT", self.env) or "max"
            if not arg:
                return self.journal.redact(f"当前思考强度:{current}。用法:/effort <{'|'.join(valid)}>")
            if arg not in valid:
                return self.journal.redact(f"无效:{arg}(可选 {'/'.join(valid)})")
            self.env["RUOCUN_REASONING_EFFORT"] = arg
            return f"思考强度已设为 {arg}(下一回合生效)"
        return None
