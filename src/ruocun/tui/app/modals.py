"""保存选择、审批和输入面板的临时状态，接收输入代理转发的按键，并把选择结果交还调用者。"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from itertools import chain

from prompt_toolkit.buffer import Buffer

from ...approval.types import ApprovalRequest
from ...i18n.i18n import t
from ...skills.control import SkillControls
from ..onboarding.select import Select, SelectItem
from .app import clean_text, scroll_offset, wrap_panel_text


def _normalized(value: str) -> str:
    return re.sub(r"^\d+[.、)]\s*", "", value.strip()).lower()


class Modal:
    def __init__(self, title: str, items: Sequence[SelectItem] = (), *, initial: int = 0, wrap: bool = False) -> None:
        self.title = clean_text(title)
        self.selection = Select(items, initialIndex=initial, wrap=wrap)
        self.kind = "select"
        self.multi = self.finished = self.warn = self.cancelled = False
        self.value: str | None = None
        self.checked: set[int] = set()
        self.option_count = len(items)
        self.fill_index = self.done_index = self.discuss_index = -1
        self.controls: SkillControls | None = None
        self._skill_targets: list[tuple[str, bool]] = []
        self.show_bundled = self.changed = False

    @classmethod
    def choice(cls, question: str, options: Sequence[str], multi: bool) -> Modal:
        fill, discuss, done = t("ui.choice.fill"), t("ui.choice.discuss"), t("ui.choice.done")
        reserved = {_normalized(fill), _normalized(discuss), _normalized(done),
                    "其他", "其它", "以上都不是", "以上都不对", "都不是", "自定义", "自己输入", "手动输入",
                    "other", "none of the above", "none of these", "something else", "custom"}
        cleaned = [value for value in options if _normalized(value) not in reserved]
        extras = (done, fill, discuss) if multi else (fill, discuss)
        modal = cls(question, [{"label": label, "value": label} for label in chain(cleaned, extras)])
        modal.kind, modal.multi, modal.option_count = "choice", multi, len(cleaned)
        modal.done_index = len(cleaned) if multi else -1
        modal.fill_index = len(cleaned) + int(multi)
        modal.discuss_index = modal.fill_index + 1
        return modal

    @classmethod
    def approval(cls, request: ApprovalRequest, index: int, total: int) -> Modal:
        return ApprovalModal(request, index, total)

    @classmethod
    def skills(cls, controls: SkillControls) -> Modal:
        modal = cls("")
        modal.kind, modal.controls = "skills", controls
        modal.refresh_skills()
        return modal

    @property
    def typing(self) -> bool:
        return self.kind == "choice" and self.selection.index == self.fill_index

    def _finish(self, value: str | None) -> None:
        self.finished, self.value = True, value

    def refresh_skills(self) -> None:
        assert self.controls is not None
        all_rows = self.controls.listSkills()
        visible = all_rows if self.show_bundled else [row for row in all_rows if not row["source"].startswith("内置")]
        self._skill_targets = [(row["name"], row["on"]) for row in visible]
        self.selection.items = [{"label": f"{'● on ' if row['on'] else '○ off'} {row['name']} · {row['source']} · {row['detail'][:40]}",
                                 "value": row["name"]} for row in visible]
        self.selection.index = min(self.selection.index, max(0, len(visible) - 1))

    def handle(self, key: str, text: str, answer: Buffer) -> bool:
        if key == "escape":
            self.cancelled = True
            self._finish(None)
            return True
        if key in {"up", "down"}:
            self.selection.move(-1 if key == "up" else 1)
            if self.typing:
                answer.reset()
            return True
        index = self.selection.index
        editing = self.typing
        shortcut = not editing and len(text) == 1 and text in "123456789"
        if self.kind == "skills":
            assert self.controls is not None
            if text == "t":
                self.show_bundled = not self.show_bundled
                self.selection.index = 0
            elif scope := {"a": "all", "b": "bundled", "i": "installed"}.get(text.lower()):
                self.controls.batchSkills(scope, text.islower())
                self.changed = True
                self.show_bundled = self.show_bundled or scope == "bundled"
            elif key == "enter" or shortcut:
                index = int(text) - 1 if text.isdecimal() else index
                if not 0 <= index < len(self.selection.items):
                    return True
                name, enabled = self._skill_targets[index]
                self.controls.setSkillEnabled(str(name), not enabled)
                self.changed = True
            else:
                return True
            self.refresh_skills()
            return True
        if shortcut:
            index = int(text) - 1
            if index >= len(self.selection.items):
                return True
            self.selection.index = index
        elif key != "enter" and not (text == " " and self.multi and index < self.option_count):
            return not editing  # 自填时把普通按键交给输入框。
        if self.kind == "select" or (index < self.option_count and not self.multi):
            self._finish(self.selection.value)
        elif index < self.option_count:
            self.warn = False
            self.checked.symmetric_difference_update((index,))
        elif index == self.fill_index and not editing:
            answer.reset()
        elif shortcut and self.multi:
            return True  # 数字只定位到“完成”或“讨论”，仍须回车确认。
        elif index == self.discuss_index:
            self._finish(t("ui.choice.discussValue"))
        elif not self.multi:
            self._finish(answer.text.strip() or t("ui.choice.empty"))
        elif index == self.done_index and not self.checked:
            self.warn = True
        else:
            picked = [self.selection.items[i]["value"] for i in sorted(self.checked)]
            if editing and (custom := answer.text.strip()):
                picked.append(custom)
            result = ", ".join(picked)
            self._finish(result if result or not editing else t("ui.choice.noneSelected"))
        return True

    def render(self, answer: str, rows: int, columns: int = 80) -> str:
        labels = self.selection.items
        count, index = len(labels), self.selection.index
        normal = self.option_count if self.kind == "choice" else count
        extras = count - normal
        window = max(5, min(normal, rows - 15 - extras))
        start = max(0, min(index - window // 2, normal - window))
        lines = [self.title] if self.title else []
        if self.kind == "skills":
            assert self.controls is not None
            all_rows = self.controls.listSkills()
            bundled = sum(row["source"].startswith("内置") for row in all_rows)
            lines = [t("ui.skill.header", bundled, len(all_rows) - bundled, sum(row["on"] for row in all_rows),
                       t("ui.skill.showAll" if self.show_bundled else "ui.skill.showThird"))]
        if start:
            lines.append(t("ui.resume.more", start))
        if self.kind == "skills" and not labels:
            lines.append(t("ui.skill.empty", "" if self.show_bundled else t("ui.skill.thirdWord")))
        for item_index in chain(range(start, min(normal, start + window)), range(normal, count)):
            label = clean_text(labels[item_index]["label"])
            if self.kind == "choice":
                label = re.sub(r"^\s*(?:[A-Za-z]|\d+)[.)、]\s*", "", label)
                if item_index < self.option_count and self.multi:
                    label = ("[x] " if item_index in self.checked else "[ ] ") + label
                if item_index == self.fill_index and item_index == index:
                    label = clean_text(answer) or t("ui.choice.fillActive")
            lines.append(("❯ " if item_index == index else "  ") + f"{item_index + 1}. " + label)
        if start + window < normal:
            lines.append(t("ui.resume.moreBelow", normal - start - window))
        if self.kind == "choice":
            lines.append(t("ui.choice.hintFill" if self.typing else "ui.choice.hintMulti" if self.multi else "ui.choice.hintSingle"))
            if self.warn:
                lines.append(t("ui.choice.warn"))
        elif self.kind == "skills":
            lines.extend([t("ui.skill.help1"), t("ui.skill.help2")])
        return "\n".join(lines)


class ApprovalModal(Modal):
    def __init__(self, request: ApprovalRequest, index: int, total: int) -> None:
        super().__init__(t("ui.approval.title", f" ({index + 1}/{total})" if total > 1 else ""))
        self.kind = "approval"
        self.request = request
        self._once_only = bool(request.get("onceOnly") or request.get("noPersist"))
        self._width = self._offset = 0
        self._page = 1
        self._lines: list[str] = []

    def handle(self, key: str, text: str, answer: Buffer) -> bool:
        if key == "escape":
            return super().handle(key, text, answer)
        if text == "y":
            self._finish("once")
        elif text == "n":
            self._finish("deny")
        elif text == "a" and not self._once_only and not self.request.get("dangerous"):
            self._finish("always")
        else:
            self._offset = scroll_offset(key, self._offset, self._page, len(self._lines) - self._page)
        return True

    def render(self, answer: str, rows: int, columns: int = 80) -> str:
        inner = max(1, columns - 2)  # 审批框两侧各占一列。
        width = max(1, inner - 2)
        if width != self._width:
            self._lines = wrap_panel_text(self.request["summary"], width)
            self._width = width
        key = ("noPersist" if self._once_only else "sensitive" if self.request.get("dangerous")
               else "sensitivePlain" if self.request.get("sensitive") else "normal")
        choices = t("ui.approval." + key)
        # 边框、输入行、状态行及最多四行的状态栏须始终可见。
        self._page = max(1, rows - 8 - len(wrap_panel_text(self.title, inner)) - len(wrap_panel_text(choices, inner)))
        length = len(self._lines)
        paged = length > self._page
        if paged:
            hint = t("ui.approval.navigation", length, length)
            self._page = max(1, self._page - len(wrap_panel_text(hint, inner)))
        self._offset = min(self._offset, max(0, length - self._page))
        end = min(length, self._offset + self._page)
        visible = [self.title, *("  " + line for line in self._lines[self._offset:end])]
        if paged:
            visible.append(t("ui.approval.navigation", end, length))
        return "\n".join([*visible, choices])


class SecretValidationModal(Modal):
    def __init__(self, title: str, validating: str, submit: Callable[[str], None]) -> None:
        super().__init__(title)
        self.validating = clean_text(validating)
        self.submit = submit
        self.busy = False

    @property
    def typing(self) -> bool:
        return not self.busy and not self.finished

    def handle(self, key: str, text: str, answer: Buffer) -> bool:
        if self.busy or key == "escape":
            return True
        if key == "enter" and answer.text:
            self.busy = True
            self.submit(answer.text)
        elif key in {"ctrl-c", "ctrl-d", "enter"}:
            self._finish(None)
        else:
            return False
        return True

    def render(self, answer: str, rows: int, columns: int = 80) -> str:
        return self.title + ("\n" + self.validating if self.busy else "")


class TrustModal(Modal):
    def handle(self, key: str, text: str, answer: Buffer) -> bool:
        if key in {"ctrl-c", "ctrl-d"}:
            self._finish(None)
        else:
            self._finish("yes" if key == "text" and text in {"y", "Y"} else "no")
        return True
