"""仅在截断恢复时公布的内存拼装协议。完整文件仍只经内置 Write 提交。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..json_codec import compactJson

STAGE_TOOL = {"type": "function", "function": {
    "name": "StageWrite",
    "description": "仅用于分段创建一个新文件。每次仅发一段，index 从 1 递增，最后一段 final=true 后合并为一次 Write 申请。",
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "path": {"type": "string"}, "content": {"type": "string"},
        "index": {"type": "integer"}, "final": {"type": "boolean"},
    }, "required": ["path", "index", "content", "final"]},
}}


@dataclass
class StagedWrite:
    path: str = ""
    parts: list[str] = field(default_factory=list)

    def prompt(self) -> str:
        if not self.parts:
            return "超长新文件请用 StageWrite 分段创建。"
        return (f"新文件 {self.path!r} 已在内存接收 {len(self.parts)} 段，尚未提交。"
                f"仅输出 StageWrite 第 {len(self.parts)+1} 段。前段尾文（不要重复）为 "
                + repr(self.parts[-1][-512:]))

    def receive(self, calls: list[dict[str, Any]]) -> dict[str, str] | None:
        if len(calls) != 1 or calls[0]["function"]["name"] != "StageWrite":
            raise ValueError("分段写入期间一次只能提交一个 StageWrite。")
        part = json.loads(calls[0]["function"]["arguments"])
        if (not isinstance(part, dict) or set(part) != {"path", "index", "content", "final"}
                or type(part["index"]) is not int or part["index"] != len(self.parts)+1
                or not isinstance(part["path"], str) or not part["path"]
                or self.path and self.path != part["path"]
                or not isinstance(part["content"], str) or not part["content"]
                or type(part["final"]) is not bool):
            raise ValueError("分段路径、序号或内容无效。")
        self.path = part["path"]
        self.parts.append(part["content"])
        if not part["final"]:
            return None
        args = {"path": self.path, "content": "".join(self.parts)}
        calls[0]["function"] = {"name": "Write", "arguments": compactJson(args)}
        return args
