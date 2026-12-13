"""把会话事件整理为已完成的转录项和正在变化的实时区域。

组件生成展示文本并通过注入的入口提交，终端读写由输入代理管理。
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Protocol, cast

from prompt_toolkit.utils import get_cwidth

from ...config.profiles import Provider
from ...i18n.i18n import getLang, t
from ..capabilities import Capabilities
from ..input_text import normalizeSurrogates
from ..markdown import renderMarkdown
from ..onboarding.select import SelectItem
from ..theme import PALETTES, colorPrefix, paint
from ..width import clip_columns, displayWidth, padEnd
from .format import parseTodoResult
from .types import AccountActions, LiveState, TranscriptItem

_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]+")
_SGR = re.compile(r"\x1b\[[0-9;]*m")
_VT = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.")
_VERBS = {"Read": "readFile", "ListDir": "listDir", "Grep": "grepFiles", "Glob": "fileSearch", "Bash": "execShell",
          "BashOutput": "execPoll", "KillShell": "execKill", "Write": "writeFile", "Edit": "editFile", "MultiEdit": "multiEdit",
          "WebSearch": "webSearch", "WebFetch": "fetchUrl", "MemoryWrite": "memoryWrite", "TodoWrite": "todoWrite",
          "AskUserQuestion": "askUser", "Agent": "agent", "agent": "agent"}
_SHELL_STATUS = re.compile(r"^\[(?:exit (?P<code>-?\d+)|超时|已中断)(?:\]|[;,])")


def clean_text(value: str) -> str:
    """清除原文中的终端控制序列，只有渲染器生成的样式可以控制终端。"""
    if value.isprintable():
        return value
    text = normalizeSurrogates(value)
    return _CONTROLS.sub("", _VT.sub("", text))


def wrap_panel_text(text: str, columns: int) -> list[str]:
    rows: list[str] = []
    for line in clean_text(text).expandtabs(4).splitlines():
        start = used = 0
        for index, char in enumerate(line):
            width = get_cwidth(char)
            if used and used + width > columns:
                rows.append(line[start:index])
                start, used = index, 0
            used += width
        rows.append(line[start:])
    return rows


def panel_line(text: str, columns: int) -> str:
    line = clean_text(text).replace("\n", " ").replace("\t", " ")
    return clip_columns(line, max(1, columns - 4), get_cwidth)


def scroll_offset(key: str, offset: int, page: int, maximum: int) -> int:
    delta = {"up": -1, "down": 1, "pageup": -page, "pagedown": page}.get(key, 0)
    return max(0, min(maximum, offset + delta))


def tail(text: str, maximum: int, cols: int = 80) -> str:
    end = len(text)
    width = max(1, cols)
    while True:
        start = text.rfind("\n", 0, end) + 1
        maximum -= max(1, (displayWidth(text[start:end]) + width - 1) // width)
        if maximum < 0:
            return "…\n" + text[end + 1:]
        if not start:
            return text
        end = start - 1


def _verb(name: str) -> str:
    return t("ui.verb." + _VERBS[name]) if name in _VERBS else name


def activityLabel(name: str, raw: str) -> str:
    try:
        parsed = json.loads(raw)
        args = parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        args = {}
    def text(key: str) -> str:
        value = args.get(key)
        return clean_text(value) if isinstance(value, str) else ""
    if name in {"Read", "ListDir", "Write", "Edit", "MultiEdit"}:
        extra = f" :{args['offset']}" if name == "Read" and args.get("offset") else ""
        return f"{_verb(name)} {text('path') or ('.' if name == 'ListDir' else '')}{extra}"
    if name in {"Grep", "WebSearch"}:
        value = json.dumps(text("pattern" if name == "Grep" else "query"), ensure_ascii=False)
        return f"{_verb(name)} {value}" + (f" ({text('glob')})" if name == "Grep" and text("glob") else "")
    if name in {"Glob", "WebFetch"}:
        return f"{_verb(name)} {text('glob' if name == 'Glob' else 'url')}"
    if name == "Bash":
        return "$ " + text("command")[:80].partition("\n")[0]
    if name in {"BashOutput", "KillShell", "TodoWrite"}:
        return t("ui.tool." + _VERBS[name])
    if name == "MemoryWrite":
        return f"{_verb(name)} {text('text')[:50]}"
    if name == "Skill":
        return f"Skill({text('name') or '?'})"
    if name == "Agent":
        return t("ui.tool.agentParallel", len(args["tasks"])) if isinstance(args.get("tasks"), list) else t("ui.tool.agentOne", text("task")[:50])
    return _verb(name)


_DETAIL = {"Read": "lines", "ListDir": "items", "Grep": "matches", "Glob": "found", "WebSearch": "results"}


def resultDetail(name: str, ok: bool, content: str, shell_status: str = "") -> str:
    if not ok or name == "WebSearch" and content.startswith(("订阅源补充 · ", "Publisher feed · ")):
        return shell_status[:120] if not ok and shell_status else content[:120].partition("\n")[0]
    if name in _DETAIL:
        if name != "Read" and content.startswith("("):
            return content
        return t("ui.detail." + _DETAIL[name], content.count("\n\n" if name == "WebSearch" else "\n") + 1)
    if name == "Write":
        end = content.find("\n")
        count = re.search(r"[(（](\d+) (?:行|lines?)[)）]", content if end < 0 else content[:end])
        return t("ui.detail.lines", int(count[1])) if count else ""
    if name == "WebFetch":
        if re.match(r"[^\n]*\nhttps?://\S+ \(HTTP \d{3}\)(?:\n|\Z)", content):
            return content[:120].partition("\n")[0]
        return t("ui.detail.chars", len(content))
    if name == "Skill":
        if content.startswith("未找到"):
            return content[:80].partition("\n")[0]
        match = re.search(r"^# Skill:\s*(.+)$", content, re.M)
        return t("ui.tool.skillLoaded", " " + match[1].strip() if match else "")
    return ""


class App:
    """保存可重放的转录项和当前显示状态。转录项提交到终端滚动历史，模型执行、调度和持久化由各自的模块处理。"""

    def __init__(self, commit: Callable[[str], None], *, caps: Capabilities, background: str = "dark", verbose: bool = False,
                 commit_item: Callable[[TranscriptItem], None] | None = None) -> None:
        self._commit = commit
        self._commit_item = commit_item
        self.caps, self.background, self.expanded = caps, background, verbose
        self.items: list[TranscriptItem] = []
        self.turn_start = 0
        self.live = LiveState()

    def _paint(self, text: str, semantic: str) -> str:
        return paint(text, semantic, self.caps, self.background)

    def _panel(self, text: str) -> str:
        if self.caps.tier == "none":
            return text
        prefix = colorPrefix(PALETTES[self.background]["panel"], self.caps.tier, 48)
        return prefix + self._paint(text, "ink") + "\x1b[49m"

    def _push(self, kind: str, **data: Any) -> None:
        item = TranscriptItem(len(self.items) + 1, kind, data)
        self.items.append(item)
        if self._commit_item is None:
            if text := self.transcript_text(item):
                self._commit(text)
        else:
            self._commit_item(item)

    def reasoning(self, chunk: str) -> None:
        self.live.reasoning += clean_text(chunk)

    def content(self, chunk: str) -> None:
        self.live.content += clean_text(chunk)

    def shell_output(self, stream: str, chunk: str) -> None:
        if not chunk or stream not in {"stdout", "stderr"}:
            return
        text = clean_text(chunk)
        previous = self.live.shell_tail
        if self.live.shell_stream != stream:
            previous += ("\n" if previous and not previous.endswith("\n") else "") + f"[{stream}] "
        self.live.shell_stream = stream
        self.live.shell_tail = "".join((previous + text)[-4096:].splitlines(keepends=True)[-30:])

    def toolStart(self, call: dict[str, Any]) -> None:
        name = clean_text(str(call.get("name", "")))
        self.live.tools.append(name)
        self.live.toolCount += 1

    def assistantDone(self, message: dict[str, Any]) -> None:
        reasoning = self.live.reasoning or message.get("reasoning_content", "") or ""
        if isinstance(reasoning, str) and reasoning.strip():
            self._push("reasoning", text=clean_text(reasoning))
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            self._push("assistant", text=clean_text(content), final=not bool(message.get("tool_calls")))
        self.live.reasoning = self.live.content = ""

    def toolResult(self, call: dict[str, Any], message: dict[str, Any]) -> None:
        function = call.get("function", {})
        name = clean_text(str(function.get("name", "")))
        raw = clean_text(str(function.get("arguments", "")))
        content = clean_text(message.get("content", "")) if isinstance(message.get("content"), str) else ""
        ok = not content.startswith(("Error", "拒绝写入"))
        shell_status = ""
        if name in {"Bash", "BashOutput"}:
            for line in reversed(content.splitlines()):
                if marker := _SHELL_STATUS.match(line):
                    shell_status, ok = line, marker["code"] == "0"
                    break
        try:
            args = json.loads(raw) if ok and name in {"Edit", "MultiEdit", "TodoWrite"} else None
            if isinstance(args, dict):
                if name == "TodoWrite":
                    self._push("todo", items=parseTodoResult(content))
                else:
                    rows = [line for block in re.findall(r"```diff\n([\s\S]*?)\n```", content) for line in block.split("\n")]
                    edits = args.get("edits", []) if name == "MultiEdit" else []
                    removed = [""] * len(edits) if edits else clean_text(str(args.get("old_string", ""))).removesuffix("\n").split("\n")
                    added = [""] * len(edits) if edits else clean_text(str(args.get("new_string", ""))).removesuffix("\n").split("\n")
                    self._push("diff", path=clean_text(str(args.get("path", ""))), rows=rows, removed=removed, added=added)
        except (ValueError, TypeError):
            args = None
        if not isinstance(args, dict):
            displayed = content.removesuffix("\n[exit 0]") if name == "Bash" else content
            self._push("tool", name=name, label=clean_text(activityLabel(name, raw)), detail=resultDetail(name, ok, displayed, shell_status), ok=ok,
                       output=displayed.split("\n") if displayed.strip() else [], rawArgs=raw)
        if name in self.live.tools:
            self.live.tools.remove(name)
        if name in {"Bash", "BashOutput"}:
            self.live.shell_tail = self.live.shell_stream = ""

    def notice(self, text: str) -> None:
        if text.strip():
            self._push("notice", text=clean_text(text.strip()))

    def userMessage(self, text: str) -> None:
        self.flush_live()
        self.turn_start = len(self.items)
        self._push("user", text=clean_text(text))

    def emit(self, kind: str, **payload: Any) -> None:
        if kind in ("content", "reasoning"):
            (self.content if kind == "content" else self.reasoning)(str(payload["text"]))
        elif kind in ("notice", "user_message"):
            (self.notice if kind == "notice" else self.userMessage)(str(payload["text"]))
        elif kind == "assistant_done":
            self.assistantDone(payload["message"])
        elif kind == "shell_output":
            self.shell_output(str(payload["stream"]), str(payload["text"]))
        elif kind in {"error", "permission_mode"}:
            self._push(kind, text=clean_text(str(payload["text"])))
        elif kind == "tool_start":
            self.toolStart(payload)
        elif kind == "tool_result":
            self.toolResult(payload["call"], payload["message"])
        elif kind == "flush":
            self.flush_live()
        else:
            raise ValueError("未知终端事件")

    def flush_live(self) -> None:
        # 取消或失败可能没有保存事件。保留已经逐字显示的内容，并把它提交为一个转录项。
        if self.live.reasoning.strip() or self.live.content.strip():
            self.assistantDone({"content": self.live.content})
        self.live = LiveState()

    def render_item(self, item: TranscriptItem, *, expanded: bool | None = None) -> str:
        data, kind = item.data, item.kind
        expanded = self.expanded if expanded is None else expanded
        if kind == "assistant":
            if not data.get("final", True) and not expanded:
                return self._paint("→ " + panel_line(data["text"], self.caps.columns), "ink")
            value = renderMarkdown(data["text"], self.caps.columns)
            label = self._paint(t("ui.turn.answer"), "jade") + "\n" if data.get("final", True) else ""
            return "\n" + label + (_SGR.sub("", value) if self.caps.tier == "none" else value)
        if kind == "user":
            return "\n" + "\n".join(self._panel("  " + padEnd(line or " ", max(1, self.caps.columns - 2))) for line in data["text"].split("\n"))
        if kind == "reasoning":
            return self._paint(t("ui.reasoning.label") + "\n" + data["text"], "dim") if expanded else ""
        if kind == "notice":
            return self._paint(data["text"], "dim")
        if kind == "error":
            return self._paint("! " + t("ui.turn.failed") + " · " + data["text"], "vermilion")
        if kind == "permission_mode":
            return self._paint(data["text"], "jade")
        if kind == "todo":
            if not expanded:
                done = sum(value["status"] == "completed" for value in data["items"])
                return self._paint("✓ " + t("ui.turn.tasks", done, len(data["items"])), "jade")
            icons = {"pending": "☐", "in_progress": "▶", "completed": "☑"}
            return "\n" + self._paint(t("ui.row.todoTitle"), "jade") + "\n" + "\n".join(
                self._paint("  " + icons[value["status"]] + " " + value["content"],
                            "dim" if value["status"] == "completed" else "gold" if value["status"] == "in_progress" else "ink") for value in data["items"])
        if kind == "diff":
            header = f"✓ {t('ui.row.edit')} {data['path']} (-{len(data['removed'])} +{len(data['added'])})"
            if not expanded:
                return self._paint(panel_line(header, self.caps.columns), "jade")
            rows = data["rows"] or [*("- " + line for line in data["removed"]), *("+ " + line for line in data["added"])]
            output = [self._paint(header, "jade")]
            output.extend(self._paint("  " + line, "jade" if line.startswith("+") else "vermilion" if line.startswith("-") else "dim") for line in rows)
            return "\n".join(output)
        if kind == "tool":
            output = data["output"]
            detail = data["detail"]
            if data["ok"]:
                label = "✓ " + data["label"] + (" · " + detail if detail else "")
                if (not expanded and detail and data.get("name") in {"WebSearch", "WebFetch"}
                        and get_cwidth(label) > self.caps.columns - 4):
                    brief = f"✓ {_verb(data['name'])} · {detail}"
                    label = brief if get_cwidth(brief) <= self.caps.columns - 4 else "✓ " + detail
                header = self._paint(label if expanded else panel_line(label, self.caps.columns), "jade")
            else:
                label = "! " + t("ui.turn.failed") + " · " + data["label"]
                header = self._paint((label if expanded else panel_line(label, self.caps.columns)) +
                                     ("\n  " + detail if detail else ""), "vermilion")
            lines = [header]
            if expanded:
                if data["rawArgs"]:
                    lines.append(self._paint("  ⎿ " + t("ui.row.args") + " " + data["rawArgs"], "dim"))
                lines.extend(self._paint(("  ⎿ " if index == 0 else "    ") + line, "dim") for index, line in enumerate(output))
            return "\n".join(lines)
        return ""

    def transcript_text(self, item: TranscriptItem) -> str:
        text = self.render_item(item)
        return text + "\n" if text else ""

    def toggle_expanded(self) -> None:
        self.expanded = not self.expanded
        self._commit(self._paint(t("ui.notice.expandAll" if self.expanded else "ui.notice.collapseAll"), "dim") + "\n")
        if self.expanded:
            for item in self.items[self.turn_start:]:
                if item.kind in {"tool", "reasoning", "diff", "todo"}:
                    self._commit(self.render_item(item, expanded=True) + "\n")

    def live_text(self, columns: int, rows: int, tick: int = 0, *, working: bool = False) -> str:
        maximum = max(4, min(12, rows - 10))
        text = self.live.content or self.live.reasoning
        parts = []
        if self.expanded and text:
            parts.append(tail(text, max(1, maximum - 2), columns))
        if self.live.tools or self.live.shell_tail:
            tool = self.live.tools[-1] if self.live.tools else "Bash"
            label = t("ui.activity.toolRequest", _verb(tool))
        elif text:
            label = t("ui.activity.replying" if self.live.content else "ui.activity.thinking")
        elif working:
            label = t("ui.activity.working")
        else:
            return ""
        parts.append(self._paint("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[tick % 10] + " " + label, "jade"))
        return "\n".join(parts)

    def replay(self) -> str:
        return "".join(self.transcript_text(item) for item in self.items)

    def restore_history(self, messages: Sequence[Mapping[str, Any]]) -> None:
        calls: dict[str, dict[str, Any]] = {}
        for message in messages:
            role, content = message.get("role"), message.get("content")
            if role == "user":
                if isinstance(content, str):
                    self.userMessage(content)
                elif isinstance(content, list):
                    self.userMessage("\n".join(str(part.get("text", "[image]")) for part in content if isinstance(part, dict)))
            elif role == "assistant":
                self.assistantDone(dict(message))
                for call in message.get("tool_calls", []) or []:
                    if isinstance(call, dict) and isinstance(call.get("id"), str):
                        calls[call["id"]] = call
            elif role == "tool" and message.get("tool_call_id") in calls:
                self.toolResult(calls[message["tool_call_id"]], dict(message))

    def replace_history(self, messages: Sequence[Mapping[str, Any]]) -> None:
        self.items.clear()
        self.turn_start = 0
        self.live = LiveState()
        # 重建内部展示记录时暂时关闭终端提交，由调用方决定何时重绘。
        commit_item = self._commit_item
        self._commit_item = lambda _item: None
        try:
            self.restore_history(messages)
        finally:
            self._commit_item = commit_item


class HistoryPanel:
    """临时展示转录中已有的用户回合，供用户浏览或选择。"""

    def __init__(self, view: App) -> None:
        self.view = view
        self.items = tuple(view.items)
        self.users = [index for index, item in enumerate(self.items) if item.kind == "user"]
        self.index = len(self.users) - 1
        self.review: tuple[TranscriptItem, ...] | None = None
        self.offset = 0
        self._columns = 0
        self._lines: list[str] = []

    def handle(self, key: str, rows: int) -> None:
        if self.review is not None:
            page = max(1, rows - 6)
            self.offset = scroll_offset(key, self.offset, page, len(self._lines) - page)
        elif key == "enter" and self.index >= 0:
            start = self.users[self.index]
            end = self.users[self.index + 1] if self.index + 1 < len(self.users) else len(self.items)
            self.review = self.items[start:end]
        elif key in {"up", "down"}:
            self.index = scroll_offset(key, self.index, 1, len(self.users) - 1)

    def render(self, columns: int, rows: int) -> str:
        zh = getLang() == "zh"
        page = max(1, rows - 6)
        if self.review is not None:
            if self._columns != columns:
                self._columns = columns
                self._lines = [line for item in self.review for line in clean_text(self.view.render_item(item)).splitlines()]
            start = min(self.offset, max(0, len(self._lines) - page))
            title = (f"↻ 回看历史对话(共 {len(self.review)} 条记录) · Esc 返回当前对话" if zh else
                     f"↻ Conversation review ({len(self.review)} entries) · Esc back")
            lines = [title, *self._lines[start:start + page]]
        else:
            title = (f"对话导航(共 {len(self.users)} 条用户消息) · ↑↓ 选择 · ⏎ 跳转 · Esc 关闭" if zh else
                     f"Conversation history ({len(self.users)} user messages) · ↑↓ select · Enter review · Esc close")
            start = max(0, min(self.index - page // 2, len(self.users) - page))
            lines = [title, *(f"{'❯ ' if i == self.index else '  '}{i + 1}. {self.items[item].data['text']}"
                              for i, item in enumerate(self.users[start:start + page], start))]
        return "\n".join(panel_line(line, columns) for line in lines)


class ModalUI(Protocol):
    async def select(self, title: str, items: Sequence[SelectItem], *, initial_index: int = 0, wrap: bool = False,
                     refresh: Callable[[], Awaitable[Sequence[SelectItem]]] | None = None) -> str | None: ...
    async def ask_text(self, prompt: str, *, secret: bool = False, cancelled: Callable[[], bool] | None = None) -> str | None: ...
    def emit_event(self, kind: str, **payload: Any) -> None: ...


async def runAccountPicker(ui: ModalUI, actions: AccountActions) -> str:
    rows = list(actions.listAccounts())
    if rows:
        deleting = False
        while True:
            items: list[SelectItem] = [{"label": ("● " if row.get("active") else "  ") + str(row["name"]) + " · " + str(row.get("detail", "")),
                                       "value": "account:" + str(index)} for index, row in enumerate(rows)]
            if not deleting:
                items.extend([{"label": t("ui.account.addNew"), "value": "add"}, {"label": t("ui.account.deleteEntry"), "value": "delete"}])
            answer = await ui.select(t("ui.account.deleteTitle" if deleting else "ui.account.switchTitle"), items)
            if answer is None:
                if deleting:
                    deleting = False
                    continue
                return ""
            if answer == "add":
                break
            if answer == "delete":
                deleting = True
                continue
            row = rows[int(answer.removeprefix("account:"))]
            name = str(row["name"])
            if deleting:
                await actions.removeAccount(name)
                return t("ui.account.removed", name)
            switched = await actions.switchAccount(name)
            return t("ui.account.switched", name) if switched else t("ui.notice.error", "Account not found")
    providers = ["deepseek", "qianfan", "volcengine", "zhipu", "custom"]
    provider = await ui.select(t("ui.account.providerPickerTitle"),
                               [{"label": t("ui.account.providerLabel." + value), "value": value} for value in providers])
    if provider is None:
        return t("ui.notice.cancelled")
    base_url: str | None = None
    if provider == "custom":
        base_url = (await ui.ask_text(t("ui.account.baseUrlPrompt")) or "").strip()
        if not base_url:
            return t("ui.notice.cancelled")
    key = (await ui.ask_text(t("ui.account.pastePrompt", t("ui.account.providerLabel." + provider)), secret=True) or "").strip()
    if not key:
        return t("ui.notice.cancelled")
    model = None
    if provider == "custom":
        assert base_url is not None
        ui.emit_event("notice", text=t("ui.account.fetchingModels"))
        models = await actions.fetchGatewayModels(base_url, key) if actions.fetchGatewayModels else []
        if models:
            model = await ui.select(t("ui.account.gatewayModelTitle"), [{"label": value, "value": value} for value in models])
        else:
            model = (await ui.ask_text(t("ui.account.modelPrompt")) or "").strip()
        if not model:
            return t("ui.notice.cancelled")
    name_answer = await ui.ask_text(t("ui.account.namePrompt"))
    if name_answer is None:
        return t("ui.notice.cancelled")
    name = name_answer.strip()
    ui.emit_event("notice", text=t("ui.account.validating"))
    result = await actions.addAccount(key, name or None, cast(Provider, "deepseek" if provider == "custom" else provider), base_url, model)
    if result.get("ok"):
        return t("ui.account.added", str(result.get("name", "")))
    reason = result.get("reason")
    reason = t("validate.reason." + str(reason)) if reason in {"invalid", "unreachable", "http"} else str(reason or "unknown")
    return t("ui.account.addFailed", reason)


async def runModelPicker(
    ui: ModalUI, listModels: Callable[[], Sequence[dict[str, Any]]],
    switchModel: Callable[[str], Awaitable[str | None]],
    listGatewayModels: Callable[[], Awaitable[list[str] | None]] | None = None,
) -> str:
    rows = list(listModels())
    if not rows:
        return t("ui.model.none")
    initial = next((index for index, row in enumerate(rows) if row.get("active")), 0)
    current = str(rows[initial]["model"])
    async def refreshed() -> Sequence[SelectItem]:
        models = await listGatewayModels() if listGatewayModels else None
        return [{"label": ("● " if value == current else "  ") + value, "value": value} for value in models] if models else []
    chosen = await ui.select(t("ui.model.pickerTitle"),
                             [{"label": ("● " if row.get("active") else "  ") + str(row["model"]), "value": str(row["model"])} for row in rows],
                             initial_index=initial, refresh=refreshed if listGatewayModels else None)
    return (await switchModel(chosen) or "") if chosen is not None else ""
