"""计算字符串所占的终端列数，并按显示宽度填充，适配宽字符。"""

from bisect import bisect_right
from collections.abc import Callable

# 成对的左闭右开区间。已越过奇数个边界的字符占两列。
_BOUNDARIES = (0x1100, 0x1160, 0x2E80, 0xA4D0, 0xAC00, 0xD7A4, 0xF900, 0xFB00, 0xFE30, 0xFE50,
               0xFF00, 0xFF61, 0xFFE0, 0xFFE7, 0x1F300, 0x1FB00, 0x20000, 0x3FFFE)


def displayWidth(text: str) -> int:
    if text.isascii():
        return len(text)
    return len(text) + sum(bisect_right(_BOUNDARIES, ord(char)) % 2 for char in text)


def clip_columns(text: str, columns: int, measure: Callable[[str], int] = displayWidth) -> str:
    """裁到列宽。欢迎卡中 ASCII 各占一列，面板已先清理控制符。"""
    if text.isascii() and isinstance(columns, int):
        return text[:max(0, columns)]
    for index, char in enumerate(text):
        columns -= measure(char)
        if columns < 0:
            return text[:index]
    return text


def padEnd(text: str, width: int) -> str:
    return text + " " * max(0, width - displayWidth(text))
