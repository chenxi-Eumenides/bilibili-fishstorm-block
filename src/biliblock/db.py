"""SQLite 连接层：打开连接、应用 schema、迁移旧表、统一时间格式。

所有建表 DDL 都在 schema.sql 中；本模块负责加载、连接参数与
videos 表的增量列迁移，不包含任何业务表操作（见 repository.py）。
新增整表（如 v3 的 blocked_uids）只靠 schema.sql 的
CREATE TABLE IF NOT EXISTS 在 connect() 时补建，不需要额外迁移。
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

# videos 表的增量迁移：旧库缺失的列 → 对应 ALTER 语句。
# 顺序必须与 schema.sql 中列的定义顺序一致，保证新旧库列序相同。
# 注意：这些 ALTER 要在执行 schema.sql **之前**跑——
# schema.sql 里 videos_last_checked_idx 索引引用了 last_checked_at，
# 旧库缺列时直接建索引会报 no such column。
_VIDEOS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("source", "ALTER TABLE videos ADD COLUMN source TEXT"),
    ("last_checked_at", "ALTER TABLE videos ADD COLUMN last_checked_at TEXT"),
    ("check_count", "ALTER TABLE videos ADD COLUMN check_count INTEGER NOT NULL DEFAULT 0"),
)

_APPEALS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("pending", "ALTER TABLE appeals ADD COLUMN pending INTEGER NOT NULL DEFAULT 0"),
)


def utcnow() -> str:
    """当前 UTC 时间，格式统一为 ``2026-01-02T03:04:05Z``。"""
    return datetime.now(UTC).strftime(TIME_FORMAT)


def _migrate_table(
    conn: sqlite3.Connection, table: str, migrations: tuple[tuple[str, str], ...]
) -> None:
    """给旧库的指定表补齐新增列（幂等：已有列跳过）。"""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if not existing:
        return
    for column, ddl in migrations:
        if column not in existing:
            conn.execute(ddl)


def _migrate_videos(conn: sqlite3.Connection) -> None:
    """给旧库的 videos 表补齐新增列（幂等：已有列跳过）。"""
    _migrate_table(conn, "videos", _VIDEOS_MIGRATIONS)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建）数据库并应用 schema；重复调用安全。

    - 父目录不存在时自动创建；
    - ``check_same_thread=False`` 允许跨线程复用同一连接；
    - 查询结果以 ``sqlite3.Row`` 返回（支持按列名取值）；
    - 每个连接单独开启 ``PRAGMA foreign_keys=ON``（该 PRAGMA 不随库文件持久化）；
    - 先迁移 videos 表缺失列、再应用 schema.sql，新旧库都能平滑升级且幂等。
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    _migrate_videos(conn)
    _migrate_table(conn, "appeals", _APPEALS_MIGRATIONS)
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    # 旧库兼容：把 videos.issue_number 回填到 issue_videos 映射表
    conn.execute(
        """
        INSERT OR IGNORE INTO issue_videos (issue_number, bvid, created_at)
        SELECT issue_number, bvid, COALESCE(requested_at, updated_at)
        FROM videos WHERE issue_number IS NOT NULL
        """
    )
    conn.commit()
    return conn
