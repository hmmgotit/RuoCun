"""在 AcceptedInput.payload 中保存用户原文和模型投影。

用户可见历史读取原文。发送模型请求时可使用处理后的内容，旧格式仍可以作为原文读取。
"""

from __future__ import annotations

import json
from typing import Any, cast

from ..json_codec import jsonReader

Content = str | list[dict[str, Any]]
_KIND = "ruocun-queued-projection-v1"
_HUMAN = "ruocun-human-submission-v1"


def packQueuedInput(original: Content, model: Content | None = None, *, human: bool = False) -> str:
    value: object = original
    if human or model is not None:
        value = {"kind": _HUMAN if human else _KIND, "original": original}
        if model is not None:
            value["model"] = model
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


_readJson = jsonReader("排队输入不是有效JSON。")


def _human(value: object) -> bool:
    return (isinstance(value, dict) and value.get("kind") == _HUMAN
            and set(value) in ({"kind", "original"}, {"kind", "original", "model"}))


def isHumanSubmission(payload: str) -> bool:
    return _human(_readJson(payload))


def _fields(payload: str) -> tuple[object, object, bool]:
    value = _readJson(payload)
    if not isinstance(value, dict):
        return value, value, False
    human = _human(value)
    if not human and not (value.get("kind") == _KIND and set(value) == {"kind", "original", "model"}):
        raise ValueError("排队输入的投影格式无法恢复，保留原记录。")
    return value["original"], value.get("model", value["original"]), human


def inputContent(value: object) -> Content:
    if not isinstance(value, (str, list)):
        raise ValueError("排队输入内容无法恢复，保留原记录。")
    return cast(Content, value)


def unpackInput(payload: str, *, project: bool) -> tuple[Content, object, bool]:
    """原文先校验。模型投影仅在实际使用时校验，旧格式和无投影的输入共用只读原文。"""
    original, model, human = _fields(payload)
    return inputContent(original), model if project else None, human


def originalInput(payload: str) -> Content:
    return inputContent(_fields(payload)[0])


def modelInput(payload: str) -> Content:
    return inputContent(_fields(payload)[1])
