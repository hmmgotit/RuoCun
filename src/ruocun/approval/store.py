"""从指定文件读取和追加长期允许的工具名。

读取失败时按空集合处理。追加前重新核对文件，保留无法解析或格式有误的原始数据。
"""
import os
from pathlib import Path

from ..json_codec import prettyJson, readJson


def _read(file: Path) -> str:
    with file.open("rb", buffering=0) as source:
        return source.read().decode("utf-8")


async def loadAlwaysApproved(file: str | Path) -> set[str]:
    try:
        values = readJson(_read(file if isinstance(file, Path) else Path(file)))
        return {value for value in values if isinstance(value, str)} if isinstance(values, list) else set()
    except (OSError, ValueError):
        return set()


async def appendAlwaysApproved(file: str | Path, toolName: str) -> None:
    path = file if isinstance(file, Path) else Path(file)
    missing = False
    try:
        values = readJson(_read(path))
    except FileNotFoundError:
        missing = True
        values = []
    # 原文件已经存在时，只有合法的字符串列表才能继续写入，避免用新列表覆盖损坏记录。
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{path}: 审批记录不是数组，保留原文件")
    if toolName in values:
        return
    current = list(dict.fromkeys(values))
    current.append(toolName)
    payload = prettyJson(current).encode("utf-8")
    if missing and not path.parent.is_dir():
        if os.name == "nt":
            # 项目规则回执也依赖此目录的受保护 ACL。
            from ..platform.windows.durable_file import write_first_private_file

            write_first_private_file(path, payload)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb" if missing else "wb") as output:
        output.write(payload)
