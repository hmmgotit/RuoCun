"""在内置工具使用的 JSON Schema 子集上校验调用参数，生成交给模型的工具参数结构。"""

from __future__ import annotations

import json
from copy import deepcopy
from importlib.resources import files
from typing import Any, Literal, TypedDict, Unpack


def toolText(name: str) -> dict[str, Any]:
    """从随包发布的内置文案读取独立参数和中英文描述。"""
    text: dict[str, Any] = json.loads(files("ruocun.tools").joinpath(f"resources/{name}.json").read_text("utf-8"))
    return text


def toJsonSchema(schema: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(schema)
    result.pop("$schema", None)
    return result


class _Bounds(TypedDict, total=False):
    minimum: float
    maximum: float
    minLength: int
    maxLength: int
    enum: list[str]


def parameter(kind: Literal["string", "integer", "number", "boolean"], description: str,
              **bounds: Unpack[_Bounds]) -> dict[str, Any]:
    return {"type": kind, **bounds, "description": description}


def objectSchema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def parseSchema(schema: dict[str, Any], args: Any) -> dict[str, Any]:
    """校验并返回工具参数，供后续审批和处理器共用。"""
    result = _validate(schema, args, "(root)")
    if not isinstance(result, dict):
        raise ValueError("参数需要 object")
    return result


_TYPES = {dict: "object", list: "array", str: "string", int: "number", float: "number",
          bool: "boolean", type(None): "null"}


def _kind(value: Any) -> str:
    # JSON 反序列化产生内置类型。直接调用仍接收它们的子类。
    kind = _TYPES.get(type(value))
    if kind is not None:
        return kind
    return next((name for cls, name in _TYPES.items() if isinstance(value, cls)), "object")


def _copy_argument(value: Any) -> Any:
    """只复制 JSON 容器，保持未声明字段与调用方隔离。"""
    if isinstance(value, dict):
        return {key: _copy_argument(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_argument(item) for item in value]
    return value


def _validate(schema: dict[str, Any], value: Any, field: str, *, check_only: bool = False) -> Any:
    """检查并返回隔离的参数副本。anyOf 只验证分支，归一化仍由外层 schema 决定。"""
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            try:
                _validate(branch, value, field, check_only=True)
            except ValueError:
                continue
            break
        else:
            raise ValueError(f"参数「{field}」不符合允许的类型")
    expected = schema.get("type")
    if expected:
        actual = _kind(value)
        if expected == "integer":
            valid = actual == "number" and (isinstance(value, int) or value.is_integer())
        else:
            valid = expected == actual and actual != "null" and (actual != "object" or isinstance(value, dict))
        if not valid:
            raise ValueError(f"参数「{field}」需要 {expected},收到 {actual}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"参数「{field}」校验失败:必须是 {schema['enum']}")
    if isinstance(value, str) and ("minLength" in schema or "maxLength" in schema):
        length = len(value.encode("utf-16-le", errors="surrogatepass")) // 2
        if "minLength" in schema and length < schema["minLength"]:
            raise ValueError(f"参数「{field}」校验失败:最小长度 {schema['minLength']}")
        if "maxLength" in schema and length > schema["maxLength"]:
            raise ValueError(f"参数「{field}」校验失败:最大长度 {schema['maxLength']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                raise ValueError(f"缺少必填参数「{name}」({props.get(name, {}).get('type', 'any')})")
        if schema.get("additionalProperties") is False:
            unknown = [name for name in value if name not in props]
            if unknown:
                raise ValueError(f"不接受参数 [{', '.join(unknown)}]——这些字段不在它的 schema 里")
        result = {}
        for name, item in value.items():
            if name in props:
                path = name if field == "(root)" else f"{field}.{name}"
                item = _validate(props[name], item, path, check_only=check_only)
            elif not check_only:
                item = _copy_argument(item)
            if not check_only:
                result[name] = item
        return result
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValueError(f"参数「{field}」校验失败:最少 {schema['minItems']} 项")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(f"参数「{field}」校验失败:最多 {schema['maxItems']} 项")
        items = schema.get("items", {})
        entries = []
        for index, item in enumerate(value):
            entry = _validate(items, item, f"{field}.{index}", check_only=check_only)
            if not check_only:
                entries.append(entry)
        return entries
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"参数「{field}」校验失败:最小值 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"参数「{field}」校验失败:最大值 {schema['maximum']}")
    return int(value) if expected == "integer" else value
