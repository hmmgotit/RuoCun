"""复用无状态的 JSON 编解码器，明确区分签名、消息和展示协议。"""

import json
from collections.abc import Callable
from typing import Any, NoReturn


def jsonReader(error: str) -> Callable[[str | bytes | bytearray], Any]:
    """拒绝非标准数值。保留标准库对 BOM、字节编码及非法入参的处理。"""
    def reject(value: str) -> NoReturn:
        raise ValueError(error.format(value))

    decode = json.JSONDecoder(parse_constant=reject).decode

    def read(text: str | bytes | bytearray) -> Any:
        if isinstance(text, str):
            if text.startswith("\ufeff"):
                raise json.JSONDecodeError("Unexpected UTF-8 BOM (decode using utf-8-sig)", text, 0)
        elif isinstance(text, (bytes, bytearray)):
            text = text.decode(json.detect_encoding(text), "surrogatepass")
        else:
            return json.loads(text, parse_constant=reject)
        return decode(text)

    return read


def _writer(*, strict: bool = False, ordered: bool = False,
            compact: bool = True, indent: int | None = None) -> Callable[[object], str]:
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":") if compact else None,
                              sort_keys=ordered, allow_nan=not strict, indent=indent).encode

    def write(value: object) -> str:
        return encode(value)

    return write


readJson = jsonReader("Invalid JSON constant: {}")
strictJson = _writer(strict=True)
strictSortedJson = _writer(strict=True, ordered=True)
sortedJson = _writer(ordered=True)
compactJson = _writer()
prettyJson = _writer(compact=False, indent=2)
textJson = _writer(compact=False)


def json_bytes(value: object) -> bytes:
    return strictJson(value).encode("utf-8", errors="backslashreplace")


def canonical(value: object) -> bytes:
    return strictSortedJson(value).encode("utf-8")
