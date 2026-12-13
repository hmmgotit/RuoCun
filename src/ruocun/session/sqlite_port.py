"""为已核验的 SQLite 运行库提供连接配置与事务助手。

同一存储线程打开、使用并关闭连接。写事务显式开始并提交，将事务体失败、回滚失败和提交未确认分别传给调用方。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, TypeVar

from .contract import StoreError

if TYPE_CHECKING:
    import sqlite3

_T = TypeVar("_T")


class RollbackError(StoreError):
    """事务体和回滚先后失败，原始异常保留在 __cause__ 中。"""


class CommitUnconfirmedError(StoreError):
    """提交调用报错，数据库是否已提交仍待确认。"""


def connect_database(path: Any, readonly: bool = False, *, cache_statements: bool = True) -> "sqlite3.Connection":
    """在调用方已核验的 SQLite 运行库上打开连接。

    禁用隐式事务，忙等待三秒。保留 sqlite3 默认的线程检查，由创建连接的存储线程继续使用它。
    """
    import sqlite3

    target = f"{Path(path).resolve().as_uri()}?mode=ro" if readonly else str(path)
    return sqlite3.connect(
        target,
        timeout=3.0,
        isolation_level=None,
        check_same_thread=True,
        uri=readonly,
        cached_statements=128 if cache_statements else 0,  # CPython 3.11 的默认值为 128。
    )


def configure_connection(con: "sqlite3.Connection") -> dict[str, Any]:
    """配置并读回 WAL、FULL 同步、三秒忙等待和外键检查。"""
    for setting in ("PRAGMA busy_timeout=3000", "PRAGMA foreign_keys=ON",
                    "PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL"):
        con.execute(setting)
    expected: dict[str, str | int] = {"journal_mode": "wal", "synchronous": 2, "busy_timeout": 3000, "foreign_keys": 1}
    config = {name: type(value)(con.execute(f"PRAGMA {name}").fetchone()[0]) for name, value in expected.items()}
    if config != expected:
        raise StoreError("SQLite 持久配置未生效（WAL/FULL/busy3000/foreign_keys）。")
    return config


# 会话和原文归档共用元数据表。写入端分别序列化，保留对非有限浮点数的不同约束。
_UPSERT_META = "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET json=excluded.json"


def _read_meta(con: sqlite3.Connection | sqlite3.Cursor, key: str) -> Any:
    row = con.execute("SELECT json FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def transaction(
    con: "sqlite3.Connection", body: Callable[[], _T], *, readonly: bool = False,
) -> _T:
    with _transaction(con, readonly=readonly):
        return body()


@contextmanager
def _transaction(con: sqlite3.Connection, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    """显式开启、提交或回滚写事务，并区分各阶段的失败。

    事务体抛出异常时先回滚，回滚失败则附带原错抛出 RollbackError。提交阶段报错时抛出 CommitUnconfirmedError，由调用方核查原事务状态。
    """
    con.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
    committing = False
    try:
        yield con
        committing = True
        con.execute("COMMIT")
    except BaseException as original:
        try:
            con.execute("ROLLBACK")
        except BaseException as rollback_error:
            if committing:
                raise CommitUnconfirmedError(f"COMMIT 结果未确认且 ROLLBACK 也失败：{rollback_error}") from original
            raise RollbackError(f"事务体失败且 ROLLBACK 也失败：{rollback_error}") from original
        if committing:
            raise CommitUnconfirmedError("COMMIT 结果未确认：不得推断已提交或已回滚，须用同一操作身份读回。") from original
        raise


__all__ = [
    "RollbackError",
    "CommitUnconfirmedError",
    "connect_database",
    "configure_connection",
    "transaction",
]
