"""SQLite 连接层：打开连接、应用 schema、统一时间格式。

所有建表 DDL 都在 schema.sql 中；本模块只负责加载与连接参数，
不包含任何业务表操作（见 repository.py）。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

# schema.sql 与本模块同目录，随包一起分发
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

# 全库统一的 UTC 时间戳格式：ISO8601、秒级精度、Z 后缀
# （字符串排序即时间排序，便于 expires_at 之类的直接字符串比较）
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def utcnow() -> str:
    """当前 UTC 时间，格式统一为 ``2026-01-02T03:04:05Z``。"""
    return datetime.now(UTC).strftime(TIME_FORMAT)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建）数据库并应用 schema；重复调用安全。

    - 父目录不存在时自动创建；
    - ``check_same_thread=False`` 允许跨线程复用同一连接；
    - 查询结果以 ``sqlite3.Row`` 返回（支持按列名取值）；
    - 每个连接单独开启 ``PRAGMA foreign_keys=ON``（该 PRAGMA 不随库文件持久化）；
    - 建表语句全部是 ``CREATE TABLE IF NOT EXISTS``，二次 connect 幂等。
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()
    return conn
