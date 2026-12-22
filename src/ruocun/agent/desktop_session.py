"""桌面端一次只接纳一轮。以执行身份和持久收据判定结束，前台空闲本身不构成确认。"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..trace import timestamp_ms

if TYPE_CHECKING:
    from ..desktop.changes import Baseline
    from ..desktop.preview import HistoryProjection
    from ..desktop.progress import ProgressStatus, TurnProgress
    from ..session.contract import AcceptedInput
    from ..session.conversation import Conversation
    from ..session.session import Session
    from ..session.usage_scope import SessionUsage
    from ..tools.execute import ToolObserver, ToolStatus
    from ..tools.managed_shell import ManagedShellManager
    from .background_runtime import BackgroundRuntime
    from .background_types import BackgroundEvent
    from .session_scheduler import SessionScheduler
    from .tasks import BgTask, TaskManager


async def capture_baseline(cwd: Path, may_read: Callable[[Path], bool]) -> Baseline | None:
    try:
        from ..desktop.changes import Baseline

        return await asyncio.to_thread(Baseline.capture, cwd, may_read)
    except Exception:
        return None


class DesktopSession:
    def __init__(
        self, *, scheduler: SessionScheduler, background: BackgroundRuntime, tasks: TaskManager,
        shell: ManagedShellManager, conversation: Conversation, sandbox: Callable[[], bool],
        accounting: SessionUsage, context_window: Callable[[], float],
        may_read: Callable[[Path], bool], pause: Callable[[], Awaitable[None]],
        end_task: Callable[[], Awaitable[None]], shutdown: asyncio.Event,
        uncertain: Callable[[], bool],
        first_id: str = "", first_baseline: Baseline | None = None,
    ) -> None:
        self.scheduler, self.background, self.tasks = scheduler, background, tasks
        self.shell, self.conversation, self.sandbox = shell, conversation, sandbox
        self._accounting, self._context_window = accounting, context_window
        self.may_read, self.pause, self.end_task = may_read, pause, end_task
        self.shutdown, self.uncertain = shutdown, uncertain
        self.phase, self.turn_id, self.warning = "idle", "", ""
        self.closing = self.sampling = self.finishing = False
        self.abandoned = False
        self._previous: set[str] = set()
        self._cancelling: set[str] = set()
        self._wake = asyncio.Event()
        self._watcher: asyncio.Task[None] | None = None
        self._comparison_lock = asyncio.Lock()
        self._first_id = first_id
        self._first_baseline = first_baseline
        self._baseline: Baseline | None = None
        self._frozen: dict[str, Any] | None = None
        self.history: HistoryProjection | None = None
        self.progress: TurnProgress | None = None
        self._rejected = False

    @property
    def busy(self) -> bool:
        return self.sampling or self.phase in {"running", "stopping", "unknown"}

    @property
    def can_abandon(self) -> bool:
        return (self.phase == "unknown" and not self.closing and not self.finishing and not self.sampling
                and self.scheduler.foreground_idle and self.tasks.executors_idle and self.shell.executors_idle
                and not self.background.running())

    def usage(self, session: Session) -> tuple[float, dict[str, float | bool | None]]:
        process_cost, report = self._accounting.cost_and_summary(session.reference_cost)
        window = self._context_window()
        # 未产生请求时账本的初始预算为 0，不能据此推断已经收到零费用回执。
        count = report.get("requestCount", 0)
        available = not report.get("unavailable") and count > 0
        legacy = bool(report.get("legacyPartial"))
        finished = count - report.get("pendingRequests", 0)
        return process_cost, {
            "contextUsed": session.lastPromptTokens,
            "contextWindow": window if math.isfinite(window) and window > 0 else None,
            "costCNY": report.get("costCNY") if available else None,
            "cachePercent": report.get("cachePercent") if available else None,
            "costPartial": legacy or bool(report.get("missingCostRequests")),
            "cachePartial": legacy or report.get("knownCacheRequests", 0) < finished,
            "settling": bool(report.get("settling")),
        }

    def snapshot(self) -> dict[str, Any]:
        status: dict[str, Any] = {"phase": self.phase, "busy": self.busy, "turnId": self.turn_id, "sandbox": self.sandbox()}
        if self.progress is not None:
            status["progress"] = self.progress.snapshot()
        if self.warning:
            status["warning"] = self.warning
            if self.phase == "unknown" and any(run.runId in self._previous for run in self.background.running()):
                status["warning"] = self.warning + "此前已有的独立任务仍在运行，桌面不会终止它，请等待其结束。"
        return status

    def events(self) -> list[BackgroundEvent]:
        # 恢复会话时已有的后台结果不能独自唤醒模型，也不能变成本轮的停止对象。
        if self.phase != "running" or self.finishing:
            return []
        return [event for event in self.background.events() if event.snapshot.runId not in self._previous]

    def changed(self) -> None:
        self._wake.set()

    def consumed(self, accepted: bool) -> None:
        self._rejected = not accepted
        if not accepted:
            self.progress = None

    def update(self, text: str, call_id: str | None) -> None:
        if self.progress is not None:
            self.progress.record("update", text, call_id)

    def tool_observer(self) -> ToolObserver:
        progress = self.progress

        def observe(name: str, call_id: str, status: ToolStatus) -> None:
            if progress is not None and progress is self.progress and name != "SendUserMessage":
                progress.record("tool", name, call_id, status=status)

        return observe

    def agent_event(self, task: BgTask, call_id: str, sent: bool) -> None:
        progress = self.progress
        if (progress is None or self.phase not in {"running", "stopping"} or task.runId in self._previous
                or task.kind not in {"agent", "fork"}):
            return
        # 同一任务可由 TaskSend 以新的运行身份接续。只展示类型与任务号，不投影指令、收件箱和输出。
        status: ProgressStatus
        if sent:
            status = "sent"
        elif task.status == "running":
            status = "running"
        elif task.status == "completed":
            status = "success"
        elif task.status == "canceled":
            status = "cancelled"
        elif task.status == "failed":
            status = "failed"
        else:
            status = "returned"
        progress.record("agent", (task.agentType or task.kind)[:80], call_id, status=status, agent_id=task.id)

    def _unknown(self) -> None:
        self.phase = "unknown"
        self.warning = "未能核实本轮执行或保存结果。待执行器空闲后可保留未决并退出，再用终端 /recovery 核对，勿重复发送。"

    async def submit(self, key: str, text: str, submit: Callable[[str], Awaitable[AcceptedInput | None]]) -> AcceptedInput | None:
        from ..desktop.progress import TurnProgress

        self.sampling = True
        try:
            view = await self.conversation.background_view()
            previous = {record.run_ref.run_id for record in view.runs}
            baseline = (self._first_baseline if key == self._first_id
                        else await capture_baseline(self.background.workspaceRoot, self.may_read))
            self._first_id, self._first_baseline = "", None
            item = await submit(text)
            if item is not None:
                self._baseline, self._previous = baseline, previous
                self._cancelling.clear()
                self.turn_id, self.phase, self.warning = key, "running", ""
                self.progress = TurnProgress(key, item.input_id, self.conversation.redact)
                self._rejected = False
                self._watcher = asyncio.create_task(self._watch(), name="ruocun-desktop-turn")
            return item
        except Exception:
            self._unknown()
            raise
        finally:
            self.sampling = False

    def request_stop(self) -> bool:
        if self.phase != "running":
            return False
        self.phase = "stopping"
        self._wake.set()
        return True

    async def cancel_background(self) -> None:
        for run in self.background.running():
            if run.runId in self._previous or run.runId in self._cancelling or run.status == "canceling":
                continue
            if run.kind == "shell":
                reply = await self.shell.cancel(run.runId)
                if reply.get("status") not in {"canceling", "completed", "canceled", "failed"}:
                    raise RuntimeError("受管命令停止未确认。")
            elif await self.tasks.cancel(run.taskId, run_id=run.runId) is None:
                continue
            self._cancelling.add(run.runId)

    def _check_health(self) -> None:
        if (self.uncertain() or self.conversation.blocked or self.background.fault is not None
                or self.background.checkpointUnknown):
            raise RuntimeError("会话或后台状态未确认。")

    async def _verify(self) -> None:
        await self.tasks.wait_executors(self._previous)
        view = await self.conversation.background_view()
        self._check_health()
        if (view.owner.owner_epoch != self.conversation.owner_epoch or view.checkpoint is None
                or view.checkpoint.session_id != self.background.sessionId
                or view.checkpoint.background_state not in {"idle", "paused"}
                or view.missing_attachments or self.conversation.queued_inputs()
                or any(tool.state != "result_committed" for tool in view.tool_records)):
            raise RuntimeError("执行记录尚未完整落盘。")
        for run in view.runs:
            if run.run_ref.run_id in self._previous or run.kind == "manual":
                continue
            if run.kind == "shell" and run.status == "failed-before-grant":
                continue
            if run.status not in {"completed", "failed", "canceled"}:
                raise RuntimeError("后台执行尚未结算。")
            if run.kind == "shell" and not (run.snapshot.get("closed") and run.snapshot.get("receipt_digest")):
                raise RuntimeError("缺少原执行的关闭收据。")

    async def _watch(self) -> None:
        paused = False
        try:
            while True:
                self._wake.clear()
                if self.phase == "stopping":
                    if not paused:
                        await self.pause()
                        paused = True
                    await self.cancel_background()
                self._check_health()
                state = self.scheduler.status()
                if (self.scheduler.foreground_settled
                        and not any(run.runId not in self._previous for run in self.background.running())):
                    break
                if state.state == "closed" or state.state == "paused" and state.queued:
                    raise RuntimeError("会话已关闭或输入仍未确认。")
                await self._wake.wait()
            self.finishing = True
            if paused:
                await self.end_task()
            await self._verify()
            async with self._comparison_lock:
                if not self._rejected:
                    self._frozen = await self._compare()
                else:
                    # 拒绝回执仍属于新指令，审查继续指向上一次已完成的轮次。
                    self.turn_id = self._frozen["turnId"] if self._frozen is not None else ""
                self._baseline = None
            if self._rejected:
                self.warning = "本轮输入未通过提交检查。" + ("保留上次审查结果。" if self._frozen else "")
            failed = self._rejected or self.scheduler.lastError is not None or state.state == "paused"
            # 收尾或冻结期间到达的停止请求同样等待上述证据，不再打断已提交的结束状态。
            self.phase = "stopped" if self.phase == "stopping" else "failed" if failed else "done"
            if self.progress is not None:
                self.progress.end_thinking()
                self.progress.ended_at = timestamp_ms()
        except Exception:
            self._unknown()
        finally:
            self.finishing = False

    async def _compare(self) -> dict[str, Any]:
        if self._baseline is not None:
            try:
                result = await asyncio.to_thread(self._baseline.compare)
                return {**result, "turnId": self.turn_id}
            except Exception:
                pass
        return {"files": [], "warnings": [], "turnId": self.turn_id,
                "unavailable": "工作区缺少可信基线或对比未完成，无法确定本轮变化。"}

    async def changes(self) -> dict[str, Any]:
        async with self._comparison_lock:
            if self._baseline is None and self._frozen is not None and self._frozen["turnId"] == self.turn_id:
                return self._frozen
            return await self._compare()

    async def dispose(self) -> None:
        if self._watcher is not None and not self._watcher.done():
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
