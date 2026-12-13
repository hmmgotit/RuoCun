"""把本轮已完成与进行中的步骤放在可滚动的临时面板里。"""

from ...i18n.i18n import getLang, t
from .app import App, panel_line, scroll_offset, wrap_panel_text
from .types import TranscriptItem


class TurnDetailsPanel:
    def __init__(self, view: App) -> None:
        self.view = view
        self.offset = 0
        self._start: TranscriptItem | None = None
        self._layout: tuple[int, str] | None = None
        self._next = self._maximum = 0
        self._completed: list[str] = []
        self._live_key: tuple[str, str, tuple[str, ...], str] | None = None
        self._live: list[str] = []

    def handle(self, key: str, rows: int) -> None:
        self.offset = scroll_offset(key, self.offset, max(1, rows - 9), self._maximum)

    def render(self, columns: int, rows: int) -> str:
        width = max(1, columns - 4)
        start = self.view.turn_start
        items = self.view.items
        first = items[start] if start < len(items) else None
        layout = width, getLang()
        if self._start is not first or self._layout != layout:
            if self._start is not first:
                self.offset = 0
            self._start, self._layout = first, layout
            self._next = start
            self._completed.clear()
            self._live_key = None
        # 完成记录和实时输出分开缓存，追加时无需反复移动可能很长的实时区。
        for item in items[self._next:]:
            if item.kind != "user":
                self._completed.extend(wrap_panel_text(self.view.render_item(item, expanded=True).strip(), width))
        self._next = len(items)
        live = self.view.live
        key = (live.reasoning, live.content, tuple(live.tools), live.shell_tail)
        if key != self._live_key:
            self._live_key = key
            details: list[str] = []
            for label, text in (("ui.reasoning.label", live.reasoning), ("ui.activity.replying", live.content)):
                if text:
                    details.extend((t(label), text))
            if live.tools:
                details.append(self.view.live_text(columns, rows))
            if live.shell_tail:
                details.extend((t("ui.turn.shellTail"), live.shell_tail))
            self._live = wrap_panel_text("\n".join(details), width)
        boundary = len(self._completed)
        length = boundary + len(self._live)
        page = max(1, rows - 9)
        self._maximum = max(0, length - page)
        self.offset = min(self.offset, self._maximum)
        end = min(length, self.offset + page)
        visible = self._completed[self.offset:end]
        if end > boundary:
            visible.extend(self._live[max(0, self.offset - boundary):end - boundary])
        count = f" · {self.offset + 1}–{end}/{length}" if length > page else ""
        return "\n".join([panel_line(t("ui.turn.details") + count, columns),
                          *(visible or [t("ui.turn.empty")]), panel_line(t("ui.turn.navigation"), columns)])
