"""视图和工具预算沿用 UTF-16 单元。协议允许切到代理项中间时保留它。"""

import sys
from codecs import utf_16_le_decode, utf_16_le_encode


def utf16_hash(text: str) -> str:
    """对 UTF-16 代码单元做 32 位 DJB2 散列，供前缀和重复错误诊断复用。"""
    value = 5381
    # 按宿主字节序读取无符号 16 位单元，避免在 Python 循环里逐字节拼接。
    encoding = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
    for start in range(0, len(text), 4096):
        part = text[start:start + 4096]
        for code in part.encode("ascii") if part.isascii() else memoryview(part.encode(encoding, "surrogatepass")).cast("H"):
            value = (value * 33 + code) & 0xffffffff
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while value:
        value, remainder = divmod(value, 36)
        result = digits[remainder] + result
    return result or "0"


def utf16_length(text: str) -> int:
    return len(text) if str.isascii(text) else len(utf_16_le_encode(text, "surrogatepass")[0]) // 2


def utf16_slice(text: str, end: int) -> str:
    if str.isascii(text):
        return text[:end]
    # 每个码点至少占一个单元。只预切远超预算的正文，避免大段重复复制。
    if 0 <= end < len(text) // 4:
        text = text[:end]
    raw = utf_16_le_encode(text, "surrogatepass")[0][:end * 2]
    return utf_16_le_decode(raw, "surrogatepass", True)[0]


def utf16_clip(text: str, end: int, suffix: str) -> str:
    if len(text) > end:
        return utf16_slice(text, end) + suffix
    if str.isascii(text) or 2 * len(text) <= end:
        return text
    raw = utf_16_le_encode(text, "surrogatepass")[0]
    if len(raw) <= end * 2:
        return text
    raw = raw[:end * 2]
    return utf_16_le_decode(raw, "surrogatepass", True)[0] + suffix


def utf16_tail(text: str, size: int) -> str:
    if str.isascii(text):
        return text[-size:]
    if 0 < size < len(text) // 4:
        text = text[-size:]
    raw = utf_16_le_encode(text, "surrogatepass")[0][-size * 2:]
    return utf_16_le_decode(raw, "surrogatepass", True)[0]
