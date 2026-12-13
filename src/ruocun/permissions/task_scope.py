"""Keep verified file effects with the accepted task that authorized them."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Sequence
from dataclasses import astuple, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..config.native_json import nativeJsonWriter, readNativeObjectForWrite
from ..platform.shell_lifetime import ShellTaskLifetime
from ..session.contract import AcceptedInput
from ..session.inputs import Content, isHumanSubmission, originalInput

if TYPE_CHECKING:
    from ..platform.shell_plan import ShellExecutionPlan


_RETRY = re.compile(r"(?:请\s*)?(?:继续(?:上(?:个|一项)任务)?|重试|再试一次|continue|retry|try again)[。.!！]?", re.I)
_DIRECT_FILE = re.compile(
    r"(?:请(?:帮我)?\s*|please\s+)?"
    r"(?P<action>读取|查看|编辑|修改|写入|保存到|导出到|read|edit|write|save to|export to)\s*"
    r"(?:(?:the\s+)?(?P<kind>文件夹|目录|文件|directory|folder|file)\s*)?"
    r"(?P<target>.+?)[。！!]?",
    re.I,
)


_REPORT_DELIVERY = re.compile(
    r"(?:请(?:帮我)?\s*)?(?:把|将)\s*(?:(?P<count>[一两二三四五六七八九1-9])份)?"
    r"(?:测试报告|报告|[日周月]报|报表)\s*(?P<action>新建到|创建到|导出到|保存到)\s*"
    r"(?P<kind>目录|文件夹|文件)?\s*(?P<target>.+?)[。！!]?"
)
_COUNTS = dict(zip("一二三四五六七八九", range(1, 10)), 两=2)


def canonical(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def acceptedText(content: Content, separator: str = "\n") -> str:
    return content if isinstance(content, str) else separator.join(
        str(part.get("text", "")) for part in content if part.get("type") == "text")


@dataclass(frozen=True, order=True)
class FileEffect:
    path: str
    write: bool
    directory: bool = False

    @classmethod
    def for_tool(cls, name: str, raw: str, cwd: Path) -> FileEffect | None:
        directory = name in {"ListDir", "Grep", "Glob"}
        if not directory and name not in {"Read", "Edit", "Write", "NotebookEdit"}:
            return None
        try:
            args = json.loads(raw)
        except ValueError:
            return None
        path = args.get("path", "." if directory else "") if isinstance(args, dict) else None
        if not isinstance(path, str) or not path:
            return None
        return cls(canonical(cwd / path), name in {"Edit", "Write", "NotebookEdit"}, directory)

    def covers(self, path: str, write: bool) -> bool:
        if self.write != write:
            return False
        if self.path == path:
            return True
        return self.directory and Path(path).is_relative_to(self.path)


@dataclass
class TaskScope:
    input_id: str = ""
    original: str = ""
    active: bool = True
    allows: set[FileEffect] = field(default_factory=set)
    denials: set[FileEffect] = field(default_factory=set)
    declined_roots: set[str] = field(default_factory=set)
    network_denials: set[str] = field(default_factory=set)
    written: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    new_output: str | None = None
    output_limit: int = 0
    output_claims: set[str] = field(default_factory=set)
    checkpoint: Path | None = None
    shell_roots: dict[str, tuple[int, int]] = field(default_factory=dict)
    shell_lifetime: ShellTaskLifetime = field(default_factory=ShellTaskLifetime)

    def save(self) -> None:
        if self.checkpoint is None or not self.active or not self.input_id:
            return
        body = {"version": 1, "input": self.input_id, "digest": hashlib.sha256(self.original.encode()).hexdigest(),
                "allowed": [astuple(item) for item in sorted(self.allows)],
                "denied": [astuple(item) for item in sorted(self.denials)],
                "declined": sorted(self.declined_roots), "network": sorted(self.network_denials)}
        with nativeJsonWriter(self.checkpoint) as publish:
            publish(json.dumps(body, ensure_ascii=False))

    @classmethod
    def recover(cls, checkpoint: Path, accepted: Sequence[AcceptedInput]) -> TaskScope | None:
        try:
            data = readNativeObjectForWrite(checkpoint)
            item = next(entry for entry in accepted if entry.state == "consumed" and entry.input_id == data.get("input")
                        and isHumanSubmission(entry.payload))
            original = acceptedText(originalInput(item.payload))
            if (data.get("version") != 1 or hashlib.sha256(original.encode()).hexdigest() != data.get("digest")
                    or any(entry.state == "consumed" and entry.seq > item.seq
                           and not _RETRY.fullmatch(acceptedText(originalInput(entry.payload)).strip()) for entry in accepted)):
                return None
            def local(path: str) -> str:
                if (not isinstance(path, str) or not Path(path).is_absolute() or Path(path).parent == Path(path)
                        or path.startswith(("//", "\\\\")) or canonical(path) != path):
                    raise ValueError("invalid task target")
                return path
            def effects(key: str) -> set[FileEffect]:
                values: set[FileEffect] = set()
                for path, write, directory in data[key]:
                    if type(write) is not bool or type(directory) is not bool:
                        raise ValueError("invalid task effect")
                    values.add(FileEffect(local(path), write, directory))
                return values
            scope = cls.from_input(item.input_id, original)
            allowed = effects("allowed")
            # The same original must still resolve to its original targets after a restart.
            if not scope.allows.issubset(allowed):
                return None
            # Re-derive positive grants only from the separately committed user input.
            # A checkpoint can narrow access but cannot grant a new destination.
            scope.denials = effects("denied")
            scope.declined_roots = {local(path) for path in data["declined"]}
            scope.network_denials = {str(key) for key in data.get("network", [])}
            if scope.output_limit:
                # More files need approval when prior deliveries cannot be verified after a restart.
                scope.output_limit = -1
            scope.checkpoint = checkpoint
            return scope
        except (OSError, ValueError, TypeError, AttributeError, KeyError, StopIteration):
            return None

    @staticmethod
    def fingerprint(path: str) -> tuple[int, int, int, int] | None:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def continues(self, original: str) -> bool:
        return self.active and bool(self.input_id) and _RETRY.fullmatch(original.strip()) is not None

    @classmethod
    def from_input(cls, input_id: str, original: str) -> TaskScope:
        scope = cls(input_id, original)
        text = original.strip()
        match = _DIRECT_FILE.fullmatch(text) or _REPORT_DELIVERY.fullmatch(text)
        if match is None:
            return scope
        value = match["target"].strip()
        quotes = {"\x60": "\x60", '"': '"', "'": "'", "“": "”", "‘": "’"}
        if value[:1] in quotes and value.endswith(quotes[value[0]]):
            value = value[1:-1]
        if (not Path(value).is_absolute() or value.startswith(("\\\\", "//"))
                or any(char in value for char in "\x00\r\n*?\"'<>|\x60")
                or Path(value).parent == Path(value)):
            return scope
        write = match["action"].casefold() not in {"读取", "查看", "read"}
        directory = (match["kind"] or "").casefold() in {"目录", "文件夹", "folder", "directory"}
        target = canonical(value)
        if Path(target).parent == Path(target):
            return scope
        if match.re is _REPORT_DELIVERY:
            count_text = match["count"] or "一"
            count = int(count_text) if count_text.isdecimal() else _COUNTS[count_text]
            directory = directory or count > 1 or Path(target).is_dir()
            if directory and not Path(target).is_dir():
                return scope
            if directory or match["action"] in {"创建到", "新建到"}:
                scope.new_output = target
                scope.output_limit = count if directory else 0
        scope.allows.add(FileEffect(target, write, directory))
        return scope

    def directory_decision(self, path: str) -> bool | None:
        if not self.active:
            return False
        if any(Path(root).is_relative_to(path) or Path(path).is_relative_to(root) for root in self.declined_roots):
            return False
        if any(effect.covers(path, True) or effect.write and Path(effect.path).is_relative_to(path)
               for effect in self.denials):
            return False
        if any(effect.directory and effect.path != self.new_output and effect.covers(path, True) for effect in self.allows):
            return True
        return None

    def denies_shell(self, plan: ShellExecutionPlan) -> bool:
        if not self.active or not self.denials:
            return False
        command = plan.command.strip()
        if plan.analysis.known and not plan.analysis.wrappers:
            if re.fullmatch(r"(?:echo(?:\s+[\w .,/-]+)?|pwd|ver)", command, re.I):
                return False
            if plan.dialect == "cmd":
                read = re.fullmatch(r'type\s+(?:"([^"%!^&|<>*?]+)"|([^\s"%!^&|<>*?]+))', command, re.I)
                if read:
                    path = canonical(Path(plan.cwd) / (read[1] or read[2]))
                    return self.decision(path, False) is False
        # The Windows backend enforces its base write roots; extra roots are checked separately.
        return any(not effect.write or plan.sandbox is None or plan.sandbox.allowsWrite(effect.path)
                   for effect in self.denials)

    def decision(self, path: str, write: bool, *, claim: bool = False) -> bool | None:
        if not self.active:
            return None
        if any(effect.covers(path, write) for effect in self.denials):
            return False
        if not any(effect.covers(path, write) for effect in self.allows):
            return None
        if write and self.new_output is not None and (path == self.new_output or Path(path).is_relative_to(self.new_output)):
            if os.path.lexists(path) and (path not in self.written or self.written[path] != self.fingerprint(path)):
                return None
            if self.output_limit:
                if (Path(path).parent != Path(self.new_output)
                        or path not in self.output_claims and len(self.output_claims) >= self.output_limit):
                    return None
                if claim:
                    self.output_claims.add(path)
        return True

    def blocks(self, target: FileEffect) -> bool:
        return any(denial.covers(target.path, target.write) or target.covers(denial.path, denial.write)
                   for denial in self.denials)


def networkEffect(name: str, raw: str, scope: str | None) -> str:
    args = json.loads(raw)
    target = args
    if name == "WebFetch":
        target = args.get("url")
    elif name == "WebSearch":
        target = args.get("query")
    elif scope and name.endswith("__read_resource"):
        target = args.get("uri")
    elif scope and name.endswith("__get_prompt"):
        target = args.get("name")
    # Unknown adapters are identifiable only by the complete validated call.
    value = json.dumps([name, scope, target], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()
