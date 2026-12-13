"""定义亮色和暗色终端的语义颜色，并按终端颜色能力生成样式。"""

from collections.abc import Mapping
from functools import lru_cache

from .capabilities import Capabilities

PALETTES = {
    "dark": {
        "ink": ((225, 232, 240), 254, "37"),
        "jade": ((128, 193, 170), 109, "36"),
        "vermilion": ((221, 104, 99), 167, "31"),
        "dim": ((151, 159, 172), 247, "90"),
        "gold": ((218, 181, 106), 179, "33"),
        "panel": ((45, 55, 69), 237, "100"),
    },
    "light": {
        "ink": ((25, 39, 54), 235, "30"),
        "jade": ((22, 97, 79), 23, "36"),
        "vermilion": ((153, 51, 52), 95, "31"),
        "dim": ((90, 104, 119), 60, "90"),
        "gold": ((124, 93, 33), 94, "33"),
        "panel": ((224, 233, 241), 254, "47"),
    },
}
_RESET_FOREGROUND = "\x1b[39m"


def semHex(sem: str, bg: str = "dark") -> str:
    rgb, _, _ = PALETTES[bg][sem]
    return "#" + bytes(rgb).hex()


@lru_cache(maxsize=64)
def colorPrefix(color: tuple[tuple[int, ...], int, str], tier: str, channel: int = 38) -> str:
    rgb, ansi256, ansi16 = color
    if tier == "truecolor":
        return f"\x1b[{channel};2;{rgb[0]};{rgb[1]};{rgb[2]}m"
    if tier == "ansi256":
        return f"\x1b[{channel};5;{ansi256}m"
    return f"\x1b[{ansi16}m"


def paint(text: str, sem: str, caps: Capabilities | Mapping[str, object], bg: str = "dark") -> str:
    color = PALETTES[bg][sem]
    tier = caps.tier if isinstance(caps, Capabilities) else str(caps["tier"])
    if tier == "none":
        return text
    prefix = f"\x1b[{color[2]}m" if tier == "ansi16" else colorPrefix(color, tier)
    return prefix + text + _RESET_FOREGROUND
