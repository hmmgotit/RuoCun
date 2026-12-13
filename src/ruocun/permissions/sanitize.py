"""识别隐藏控制字符、Unicode 规范化差异，并检查已规范化的路径边界。"""
from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def hasSuspiciousUnicode(text: str) -> bool:
    if str.isascii(text):
        return _CONTROL.search(text) is not None
    return ((not str.isprintable(text) and any(unicodedata.category(c) in {"Cf", "Co", "Cn", "Cc"}
                                               for c in text if c not in "\t\n\r"))
            or unicodedata.normalize("NFKC", text) != text)


def underRoots(target: str, roots: Iterable[str | Path], normalize: Callable[[str | Path], str],
               *, includeRoot: bool = True) -> bool:
    """按调用方的规则逐根规范化，保留首次命中和错误顺序。"""
    for value in roots:
        root = normalize(value)
        try:
            if os.path.commonpath((target, root)) == root and (includeRoot or target != root):
                return True
        except ValueError:  # 不同卷
            continue
    return False
