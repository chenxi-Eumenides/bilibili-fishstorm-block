"""存储层测试：db 建库 + repository 读写。

全部用 tmp_path 建库、用领域模型构造数据，不联网。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from biliblock import db
from biliblock.domain import AccountRecord, CommentRecord, VideoCollection
from biliblock.repository import (
    accounts_for_scoring,
    appeal_if_listed,
    clear_pending_appeals,
    count_requests_since,
    database_stats,
    export_rows,
    finish_run,
    get_video,
    is_due,
    issues_for_bvid,
    latest_cursor,
    link_issue_video,
    list_due_videos,
    list_resumable_videos,
    list_verdicts,
    list_videos,
    mark_checked,
    prune_data,
    record_appeal,
    save_collection,
    save_verdict,
    save_video_run,
    start_run,
    update_video_status,
    upsert_override,
    upsert_video,
)

RULE_VERSION = "test-v1"
EP0 = 1_700_000_000  # 对应 2023-11-14T22:13:20Z
PRUNE_NOW = "2026-06-01T00:00:00Z"  # prune_data 测试用的固定「今天」


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    """每个测试独立建库；路径含不存在的父目录，顺带覆盖「自动创建父目录」。"""
    connection = db.connect(tmp_path / "nested" / "biliblock.sqlite3")
    yield connection
    connection.close()


def _account(
    uid: int,
    name: str | None = "账号",
    level: int | None = 6,
    signature: str | None = "签名",
) -> AccountRecord:
    return AccountRecord(uid=uid, name=name, level=level, signature=signature)


def _comment(
    cid: str,
    uid: int,
    text: str = "评论",
    created_at: int | None = None,
    root_rpid: str | None = None,
) -> CommentRecord:
    return CommentRecord(
        comment_id=cid,
        uid=uid,
        bvid="BV1abc",
        text=text,
        root_rpid=root_rpid,
        created_at=created_at,
    )


def _collection(
    bvid: str = "BV1abc",
    aid: int = 111,
    *,
    accounts: dict[int, AccountRecord],
    comments: list[CommentRecord],
    reached_end: bool = True,
) -> VideoCollection:
    return VideoCollection(
        bvid=bvid,
        aid=aid,
        comments=comments,
        accounts=accounts,
        reached_end=reached_end,
        main_pages=1,
        main_comments=len(comments),
    )


# ---------------------------------------------------------------- db.connect / utcnow


def test_utcnow_seconds_and_z() -> None:
    ts = db.utcnow()
    assert len(ts) == 20 and ts.endswith("Z")
    assert datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")  # 可按统一格式解析


def test_connect_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite3"
    conn1 = db.connect(path)
    conn2 = db.connect(path)  # 第二次 connect：建表语句幂等
    names = {row[0] for row in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "videos",
        "accounts",
        "comments",
        "observations",
        "verdicts",
        "manual_overrides",
        "blocked_uids",
        "runs",
        "video_runs",
    } <= names
    # Row 工厂 + 外键已开启
    assert conn1.execute("SELECT 1 AS x").fetchone()["x"] == 1
    assert conn1.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn1.close()
    conn2.close()


_OLD_VIDEOS_DDL = """
CREATE TABLE IF NOT EXISTS videos (
  bvid            TEXT PRIMARY KEY,
  aid             INTEGER,
  status          TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued','in_progress','partial',
                                    'complete','blocked','failed')),
  requested_at    TEXT NOT NULL,
  requested_by    TEXT,
  issue_number    INTEGER UNIQUE,
  locator_type    TEXT,
  locator_value   TEXT,
  last_run_id     TEXT,
  last_error_code TEXT,
  updated_at      TEXT NOT NULL
);
"""


def test_migrate_old_videos_table(tmp_path: Path) -> None:
    """旧库（v1，无 source/last_checked_at/check_count）connect 后平滑升级。

    新列补齐、旧数据保留、默认值正确，且之后可正常写入新列。
    """
    path = tmp_path / "legacy" / "old.sqlite3"
    path.parent.mkdir(parents=True)  # sqlite3.connect 不会自动创建父目录
    legacy = sqlite3.connect(path)
    legacy.executescript(_OLD_VIDEOS_DDL)
    legacy.execute(
        "INSERT INTO videos (bvid, aid, status, requested_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("BV1old", 42, "complete", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"),
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    assert {"source", "last_checked_at", "check_count"} <= columns

    # 旧数据保留，新列取默认值
    video = get_video(conn, "BV1old")
    assert video is not None
    assert video["aid"] == 42
    assert video["status"] == "complete"
    assert video["requested_at"] == "2026-01-01T00:00:00Z"
    assert video["source"] is None
    assert video["last_checked_at"] is None
    assert video["check_count"] == 0

    # 迁移后的表可正常写入新列，且重复 connect 幂等
    upsert_video(conn, bvid="BV1old", source="cli")
    assert get_video(conn, "BV1old")["source"] == "cli"
    conn.close()
    conn2 = db.connect(path)
    assert get_video(conn2, "BV1old")["source"] == "cli"
    conn2.close()


# ---------------------------------------------------------------- videos


def test_upsert_video_idempotent_and_status(conn: sqlite3.Connection) -> None:
    upsert_video(
        conn,
        bvid="BV1abc",
        aid=111,
        requested_by="issue:1",
        issue_number=1,
        locator_type="search",
        locator_value="关键词",
        status="queued",
    )
    upsert_video(conn, bvid="BV1abc", aid=111, status="queued")  # 重复注册，幂等
    assert len(list_videos(conn)) == 1
    video = get_video(conn, "BV1abc")
    assert video is not None
    assert video["aid"] == 111
    assert video["issue_number"] == 1
    assert video["locator_type"] == "search"
    assert video["locator_value"] == "关键词"

    update_video_status(conn, "BV1abc", "complete", run_id="run-1")
    assert get_video(conn, "BV1abc")["status"] == "complete"
    assert get_video(conn, "BV1abc")["last_run_id"] == "run-1"

    # 带默认 status='queued' 的重复 upsert 不回退已有状态
    upsert_video(conn, bvid="BV1abc")
    assert get_video(conn, "BV1abc")["status"] == "complete"
    # 显式传入非默认状态可以覆盖
    upsert_video(conn, bvid="BV1abc", status="blocked")
    assert get_video(conn, "BV1abc")["status"] == "blocked"


def test_update_video_status_error_code(conn: sqlite3.Connection) -> None:
    upsert_video(conn, bvid="BV1abc")
    update_video_status(conn, "BV1abc", "failed", run_id="r1", error_code="HTTP_412")
    video = get_video(conn, "BV1abc")
    assert video["status"] == "failed"
    assert video["last_error_code"] == "HTTP_412"
    update_video_status(conn, "BV1abc", "complete", run_id="r2")  # 成功时清除错误码
    video = get_video(conn, "BV1abc")
    assert video["status"] == "complete"
    assert video["last_run_id"] == "r2"
    assert video["last_error_code"] is None


def test_list_videos_filter_and_limit(conn: sqlite3.Connection) -> None:
    upsert_video(conn, bvid="BV1a", status="queued")
    upsert_video(conn, bvid="BV1b", status="complete")
    upsert_video(conn, bvid="BV1c", status="complete")
    assert [v["bvid"] for v in list_videos(conn, status="complete")] == ["BV1b", "BV1c"]
    assert len(list_videos(conn, limit=2)) == 2
    assert {v["bvid"] for v in list_videos(conn)} == {"BV1a", "BV1b", "BV1c"}


def test_upsert_video_source_kept_on_none(conn: sqlite3.Connection) -> None:
    """source 首次写入后，不带你源的重复注册不覆盖旧值。"""
    upsert_video(conn, bvid="BV1abc", source="popular")
    assert get_video(conn, "BV1abc")["source"] == "popular"
    upsert_video(conn, bvid="BV1abc", aid=111)  # 不传 source → 保留
    assert get_video(conn, "BV1abc")["source"] == "popular"
    # 新视频不传 source → None
    upsert_video(conn, bvid="BV1xyz")
    assert get_video(conn, "BV1xyz")["source"] is None


def test_list_videos_includes_new_columns(conn: sqlite3.Connection) -> None:
    """list_videos / get_video 返回新增的 source / last_checked_at / check_count 列。"""
    upsert_video(conn, bvid="BV1abc", source="cli")
    videos = list_videos(conn)
    assert set(videos[0]) >= {"source", "last_checked_at", "check_count"}
    assert videos[0]["source"] == "cli"
    assert videos[0]["check_count"] == 0
    assert videos[0]["last_checked_at"] is None


def test_mark_checked_increments(conn: sqlite3.Connection) -> None:
    """每次 mark_checked：last_checked_at 刷新、check_count 递增。"""
    upsert_video(conn, bvid="BV1abc")
    mark_checked(conn, "BV1abc")
    first = get_video(conn, "BV1abc")
    assert first["check_count"] == 1
    assert first["last_checked_at"] is not None
    mark_checked(conn, "BV1abc")
    second = get_video(conn, "BV1abc")
    assert second["check_count"] == 2  # 连续两次计数为 2
    assert second["last_checked_at"] >= first["last_checked_at"]
    # 可指定 checked_at（补录场景）
    mark_checked(conn, "BV1abc", checked_at="2026-01-01T00:00:00Z")
    third = get_video(conn, "BV1abc")
    assert third["check_count"] == 3
    assert third["last_checked_at"] == "2026-01-01T00:00:00Z"


def test_is_due(conn: sqlite3.Connection) -> None:
    """到期判断：未检查/超间隔/损坏时间 → True；刚检查 → False。"""
    upsert_video(conn, bvid="BV1abc")
    assert is_due(conn, "BV1abc", min_interval_hours=2) is True  # 从未检查
    mark_checked(conn, "BV1abc")
    assert is_due(conn, "BV1abc", min_interval_hours=2) is False  # 刚检查

    # 把 last_checked_at 拨到 3 小时前，间隔 2 小时 → 到期
    three_hours_ago = (
        datetime.strptime(db.utcnow(), "%Y-%m-%dT%H:%M:%SZ") - timedelta(hours=3)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE videos SET last_checked_at = ? WHERE bvid = ?", (three_hours_ago, "BV1abc")
    )
    conn.commit()
    assert is_due(conn, "BV1abc", min_interval_hours=2) is True
    assert is_due(conn, "BV1abc", min_interval_hours=4) is False  # 间隔 4 小时则还没到

    # 损坏的时间字符串按「到期」处理：解析失败宁可多查一次也不漏检
    conn.execute(
        "UPDATE videos SET last_checked_at = 'not-a-time' WHERE bvid = ?", ("BV1abc",)
    )
    conn.commit()
    assert is_due(conn, "BV1abc", min_interval_hours=2) is True

    # 不存在的视频视为到期（走一次采集流程）
    assert is_due(conn, "BV1missing", min_interval_hours=2) is True


def test_list_due_videos_order_filter_limit(conn: sqlite3.Connection) -> None:
    """到期列表：NULL 优先、checked_at 升序、状态过滤、limit 截断。"""
    upsert_video(conn, bvid="BV1checked9", status="complete")  # 9 小时前检查 → 到期
    upsert_video(conn, bvid="BV1checked7", status="partial")  # 7 小时前检查 → 到期
    upsert_video(conn, bvid="BV1fresh", status="complete")  # 刚检查 → 未到期
    upsert_video(conn, bvid="BV1never", status="queued")  # 从未检查 → 最优先
    upsert_video(conn, bvid="BV1blocked", status="blocked")  # 默认状态集之外

    now = datetime.strptime(db.utcnow(), "%Y-%m-%dT%H:%M:%SZ")
    conn.executemany(
        "UPDATE videos SET last_checked_at = ? WHERE bvid = ?",
        [
            ((now - timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ"), "BV1checked9"),
            ((now - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ"), "BV1checked7"),
        ],
    )
    mark_checked(conn, "BV1fresh")

    due = list_due_videos(conn, min_interval_hours=6)
    assert [v["bvid"] for v in due] == ["BV1never", "BV1checked9", "BV1checked7"]
    # 返回完整 videos 行 dict
    assert set(due[0]) >= {
        "bvid", "status", "requested_at", "source", "last_checked_at", "check_count",
    }

    # limit 截断
    assert [v["bvid"] for v in list_due_videos(conn, min_interval_hours=6, limit=2)] == [
        "BV1never",
        "BV1checked9",
    ]

    # status 过滤：BV1never 是 queued，被 complete 过滤掉
    only_complete = list_due_videos(conn, min_interval_hours=6, statuses=("complete",))
    assert [v["bvid"] for v in only_complete] == ["BV1checked9"]

    # 损坏时间戳也视为到期，排进结果里
    conn.execute(
        "UPDATE videos SET last_checked_at = 'garbage' WHERE bvid = ?", ("BV1fresh",)
    )
    conn.commit()
    due = list_due_videos(conn, min_interval_hours=6)
    assert [v["bvid"] for v in due] == ["BV1never", "BV1checked9", "BV1checked7", "BV1fresh"]


def test_save_collection_preserves_check_fields(conn: sqlite3.Connection) -> None:
    """save_collection 更新视频状态，但不覆盖 source / last_checked_at / check_count。"""
    upsert_video(conn, bvid="BV1abc", source="issue", status="queued")
    mark_checked(conn, "BV1abc", checked_at="2026-01-01T00:00:00Z")
    collection = _collection(
        accounts={1: _account(1)}, comments=[_comment("c1", uid=1)], reached_end=False
    )
    save_collection(conn, run_id="run-1", collection=collection)
    video = get_video(conn, "BV1abc")
    assert video["status"] == "partial"  # 状态照常随采集推进
    assert video["source"] == "issue"
    assert video["check_count"] == 1
    assert video["last_checked_at"] == "2026-01-01T00:00:00Z"


# ---------------------------------------------------------------- save_collection


def test_save_collection_counts_and_dedup(conn: sqlite3.Connection) -> None:
    collection = VideoCollection(
        bvid="BV1abc",
        aid=111,
        comments=[
            _comment("c1", uid=1, created_at=EP0),
            _comment("c2", uid=2, text="路人"),
            _comment("c1", uid=1, created_at=EP0),  # 同 id 重复出现（主页 + 楼中楼各一次）
        ],
        accounts={1: _account(1), 2: _account(2, name="B", level=3)},
        main_pages=2,
        main_comments=3,
        reached_end=True,
    )
    result = save_collection(conn, run_id="run-1", collection=collection)
    # 重复的 c1 去重：评论计 2 条，且均为新增
    assert result == {"accounts": 2, "new_accounts": 2, "comments": 2, "new_comments": 2}

    row = conn.execute("SELECT * FROM comments WHERE comment_id = 'c1'").fetchone()
    assert row["text"] == "评论"
    assert row["first_run_id"] == "run-1"
    assert row["created_at"] == "2023-11-14T22:13:20Z"  # epoch → ISO

    video = get_video(conn, "BV1abc")
    assert video["aid"] == 111
    assert video["status"] == "complete"  # reached_end=True

    # 幂等：同一 collection 重复落库，新评论数为 0，行数不变
    result2 = save_collection(conn, run_id="run-1", collection=collection)
    assert result2 == {"accounts": 2, "new_accounts": 0, "comments": 2, "new_comments": 0}
    assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 2


def test_save_collection_partial_status(conn: sqlite3.Connection) -> None:
    collection = _collection(
        accounts={1: _account(1)}, comments=[_comment("c1", uid=1)], reached_end=False
    )
    save_collection(conn, run_id="run-1", collection=collection)
    assert get_video(conn, "BV1abc")["status"] == "partial"


def test_save_collection_updates_account_snapshot(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={1: _account(1, name="旧名", level=4)}, comments=[]),
    )
    first = conn.execute("SELECT * FROM accounts WHERE uid = 1").fetchone()
    save_collection(
        conn,
        run_id="run-2",
        collection=_collection(
            accounts={1: _account(1, name="新名", level=6, signature="新签名")}, comments=[]
        ),
    )
    row = conn.execute("SELECT * FROM accounts WHERE uid = 1").fetchone()
    # 快照字段刷新，first_seen_at 保留首次
    assert row["latest_name"] == "新名"
    assert row["latest_level"] == 6
    assert row["latest_signature"] == "新签名"
    assert row["first_seen_at"] == first["first_seen_at"]
    assert row["last_seen_at"] >= first["first_seen_at"]
    # 同一账号在两个 run 各留一条观察记录
    assert conn.execute("SELECT COUNT(*) FROM observations WHERE uid = 1").fetchone()[0] == 2


# ---------------------------------------------------------------- accounts_for_scoring


def test_accounts_for_scoring_shape_and_review(conn: sqlite3.Connection) -> None:
    collection = _collection(
        accounts={1: _account(1), 2: _account(2, name=None, level=None, signature=None)},
        comments=[
            _comment("c1", uid=1, text="旧", created_at=EP0),
            _comment("c2", uid=1, text="新", created_at=EP0 + 200),
            _comment("c3", uid=1, text="中", created_at=EP0 + 100),
            _comment("c4", uid=2, text="路人", created_at=EP0 + 300),
        ],
    )
    save_collection(conn, run_id="run-1", collection=collection)

    rows = {r["uid"]: r for r in accounts_for_scoring(conn)}
    assert set(rows) == {1, 2}
    account = rows[1]
    assert set(account) == {
        "uid",
        "name",
        "level",
        "signature",
        "comments",
        "dynamics",
        "visited",
        "review",
    }
    assert isinstance(account["uid"], int)
    assert account["name"] == "账号"
    assert account["level"] == 6
    assert account["signature"] == "签名"
    assert account["comments"] == ["新", "中", "旧"]  # 按 created_at 倒序
    assert account["dynamics"] == []
    assert account["visited"] is False  # dynamics_json 均为 NULL
    assert account["review"] is None

    # 人工复核映射：block → "block"，且只影响对应 uid
    upsert_override(conn, uid=1, decision="block", reason="人工拉黑", actor="admin", issue_number=7)
    rows = {r["uid"]: r for r in accounts_for_scoring(conn)}
    assert rows[1]["review"] == "block"
    assert rows[2]["review"] is None

    # 覆盖为 allow → "pass"
    upsert_override(conn, uid=1, decision="allow", reason="误伤", actor="admin")
    rows = {r["uid"]: r for r in accounts_for_scoring(conn)}
    assert rows[1]["review"] == "pass"

    # dynamics_json 非空的观察记录 → visited=True
    conn.execute("UPDATE observations SET dynamics_json = ? WHERE uid = 1", ('["动态1"]',))
    rows = {r["uid"]: r for r in accounts_for_scoring(conn)}
    assert rows[1]["visited"] is True
    assert rows[2]["visited"] is False


def test_accounts_for_scoring_comment_limit(conn: sqlite3.Connection) -> None:
    comments = [
        _comment(f"c{i:02d}", uid=1, text=f"评论{i:02d}", created_at=EP0 + i) for i in range(25)
    ]
    save_collection(
        conn, run_id="run-1", collection=_collection(accounts={1: _account(1)}, comments=comments)
    )
    accounts = accounts_for_scoring(conn)
    assert len(accounts) == 1
    latest = accounts[0]["comments"]
    assert len(latest) == 20
    assert latest[0] == "评论24"  # 最新在前
    assert latest[-1] == "评论05"


# ---------------------------------------------------------------- verdicts


def test_save_verdict_upsert(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={1: _account(1), 2: _account(2)}, comments=[]),
    )
    matched = [{"id": "comment_fish", "weight": 10}]
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=10, verdict="block", matched=matched)
    save_verdict(conn, uid=2, rule_version=RULE_VERSION, score=0, verdict="pass", matched=[])

    verdicts = list_verdicts(conn, RULE_VERSION)
    assert len(verdicts) == 2
    assert verdicts[0]["uid"] == 1 and verdicts[0]["score"] == 10  # 按分数降序

    # 同 (uid, rule_version) 覆盖更新，不新增行
    save_verdict(
        conn,
        uid=1,
        rule_version=RULE_VERSION,
        score=5,
        verdict="uncertain",
        matched=[{"id": "name_cat", "weight": 5}],
    )
    verdicts = list_verdicts(conn, RULE_VERSION)
    assert len(verdicts) == 2
    first = next(v for v in verdicts if v["uid"] == 1)
    assert first["score"] == 5
    assert first["verdict"] == "uncertain"
    assert first["matched"] == [{"id": "name_cat", "weight": 5}]
    # 其他规则版本查询为空
    assert list_verdicts(conn, "other-version") == []


# ---------------------------------------------------------------- prune_data（每日裁剪）


def _seed_account(conn: sqlite3.Connection, uid: int, *, last_seen_at: str) -> None:
    """直插 accounts 行，精确控制 last_seen_at（save_collection 只能写当前时间）。"""
    conn.execute(
        """
        INSERT INTO accounts (uid, latest_name, latest_level, latest_signature,
                              first_seen_at, last_seen_at)
        VALUES (?, '账号', 6, '签名', ?, ?)
        """,
        (uid, last_seen_at, last_seen_at),
    )
    conn.commit()


def _seed_comment(conn: sqlite3.Connection, cid: str, uid: int) -> None:
    """给指定 uid 直插一条评论（需先有 BV1abc 视频行）。"""
    conn.execute(
        """
        INSERT INTO comments (comment_id, uid, bvid, root_rpid, text, created_at,
                              first_run_id, last_seen_at)
        VALUES (?, ?, 'BV1abc', NULL, '评论', NULL, 'run-1', ?)
        """,
        (cid, uid, db.utcnow()),
    )
    conn.commit()


def _seed_observation(conn: sqlite3.Connection, uid: int) -> None:
    """给指定 uid 直插一条观察记录。"""
    conn.execute(
        """
        INSERT INTO observations (uid, bvid, run_id, level, name, signature,
                                  dynamics_json, sampled_at)
        VALUES (?, 'BV1abc', 'run-1', 6, '账号', '签名', NULL, ?)
        """,
        (uid, db.utcnow()),
    )
    conn.commit()


def test_prune_data_matrix_and_idempotent(conn: sqlite3.Connection) -> None:
    """prune_data 裁剪矩阵与幂等：
    - 近期 block 完整保留；超期 block 归档 blocked_uids（无覆盖连 accounts 行删）；
    - 非 block 无覆盖全删；有人工覆盖的保 accounts 行、只清数据；
    - block 判定 + 有效 allow 覆盖：allow 优先，不归档。
    """
    upsert_video(conn, bvid="BV1abc")
    now = datetime.strptime(PRUNE_NOW, "%Y-%m-%dT%H:%M:%SZ")
    cutoff = (now - timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_seen = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_seen = (now - timedelta(days=181)).strftime("%Y-%m-%dT%H:%M:%SZ")  # 早于保留线

    # uid → (last_seen_at, 自动判定, 人工覆盖 (decision, expires_at))
    plan = {
        101: (recent_seen, "block", None),           # 保留期内 block：完整保留
        102: (old_seen, "block", None),              # 超期 block 无覆盖：归档 + accounts 删
        103: (old_seen, "block", ("block", None)),   # 超期 block + block 覆盖：归档，accounts 留
        104: (old_seen, "pass", None),               # pass 无覆盖：全删
        105: (recent_seen, "uncertain", None),       # uncertain 无覆盖：全删（近期不豁免）
        106: (old_seen, None, ("allow", None)),      # 仅 allow 覆盖：accounts 留，数据删
        107: (old_seen, "block", ("allow", None)),   # block 判定 + 有效 allow：优先 allow 不归档
        108: (old_seen, None, None),                 # 无判定无覆盖的普通账号：全删
        109: (cutoff, "block", None),                # 恰好压线（== cutoff）：算保留期内
    }
    for uid, (seen, verdict, override) in plan.items():
        _seed_account(conn, uid, last_seen_at=seen)
        _seed_comment(conn, f"c{uid}", uid)
        _seed_observation(conn, uid)
        if verdict is not None:
            save_verdict(
                conn, uid=uid, rule_version=RULE_VERSION, score=10, verdict=verdict, matched=[]
            )
        if override is not None:
            upsert_override(
                conn,
                uid=uid,
                decision=override[0],
                reason="人工",
                actor="admin",
                expires_at=override[1],
            )

    stats = prune_data(conn, rule_version=RULE_VERSION, retention_days=180, now=PRUNE_NOW)
    assert stats == {
        "archived_uids": 2,        # 102、103
        "deleted_accounts": 4,     # 102、104、105、108
        "deleted_comments": 7,     # 除 101、109 外全部
        "deleted_observations": 7,
        "deleted_verdicts": 5,     # 102、103、104、105、107（106/108 无判定）
        "kept_block_accounts": 2,  # 101、109
        "blocked_uids_total": 2,
    }

    assert {row[0] for row in conn.execute("SELECT uid FROM accounts")} == {
        101, 103, 106, 107, 109,
    }
    assert {row[0] for row in conn.execute("SELECT uid FROM comments")} == {101, 109}
    assert {row[0] for row in conn.execute("SELECT uid FROM observations")} == {101, 109}
    assert {row[0] for row in conn.execute("SELECT uid FROM verdicts")} == {101, 109}
    assert {row[0] for row in conn.execute("SELECT uid FROM blocked_uids")} == {102, 103}
    # videos 不在裁剪范围
    assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 1

    # 幂等：第二次执行不再归档、不再删任何行
    assert prune_data(conn, rule_version=RULE_VERSION, retention_days=180, now=PRUNE_NOW) == {
        "archived_uids": 0,
        "deleted_accounts": 0,
        "deleted_comments": 0,
        "deleted_observations": 0,
        "deleted_verdicts": 0,
        "kept_block_accounts": 2,
        "blocked_uids_total": 2,
    }


def test_prune_data_default_retention_and_now(conn: sqlite3.Connection) -> None:
    """默认参数：retention_days=180、now 取当前 UTC；超期 block 一样归档。"""
    upsert_video(conn, bvid="BV1abc")
    stale = (
        datetime.strptime(db.utcnow(), "%Y-%m-%dT%H:%M:%SZ") - timedelta(days=181)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_account(conn, 1, last_seen_at=stale)
    _seed_comment(conn, "c1", uid=1)
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=10, verdict="block", matched=[])

    stats = prune_data(conn, rule_version=RULE_VERSION)  # 不传 now / retention_days
    assert stats["archived_uids"] == 1
    assert stats["kept_block_accounts"] == 0
    assert stats["blocked_uids_total"] == 1
    assert {row[0] for row in conn.execute("SELECT uid FROM blocked_uids")} == {1}
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 0


# ---------------------------------------------------------------- export_rows


def test_export_rows(conn: sqlite3.Connection) -> None:
    start_run(conn, run_id="run-1", mode="anonymous", rule_version=RULE_VERSION)
    accounts = {1: _account(1), 2: _account(2), 3: _account(3)}
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(bvid="BV1aaa", aid=1, accounts=accounts, comments=[]),
    )
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(bvid="BV1bbb", aid=2, accounts={1: _account(1)}, comments=[]),
    )
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])
    save_verdict(conn, uid=2, rule_version=RULE_VERSION, score=3, verdict="uncertain", matched=[])
    # uid=3 无自动判定，仅有人工 allow 覆盖
    upsert_override(conn, uid=3, decision="allow", reason="白名单", actor="admin")
    # uid=2 人工 block 覆盖自动 uncertain
    upsert_override(conn, uid=2, decision="block", reason="实锤", actor="admin")

    rows = {r["uid"]: r for r in export_rows(conn, RULE_VERSION)}
    assert set(rows) == {1, 2, 3}

    row1 = rows[1]
    assert row1["verdict"] == "block"
    assert row1["overridden"] is False
    assert row1["score"] == 42
    # source_bvids：两个视频来源聚合、去重、排序
    assert row1["source_bvids"] == ["BV1aaa", "BV1bbb"]

    row2 = rows[2]
    assert row2["verdict"] == "block"  # 人工覆盖
    assert row2["overridden"] is True

    row3 = rows[3]
    assert row3["verdict"] == "allow"  # allow 行也返回，过滤交给导出层
    assert row3["overridden"] is True
    assert row3["score"] == 0  # 无自动判定

    # 人工覆盖不绑定规则版本：换版本后仅覆盖行导出（block/allow 仍生效），
    # 自动判定（uid=1）只属于 test-v1，不再出现
    other = {r["uid"]: r for r in export_rows(conn, "other-version")}
    assert set(other) == {2, 3}
    assert other[2]["verdict"] == "block" and other[2]["overridden"] is True
    assert other[3]["verdict"] == "allow" and other[3]["overridden"] is True


def test_export_rows_expired_override_ignored(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={1: _account(1)}, comments=[]),
    )
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=1, verdict="pass", matched=[])
    # 已过期的人工 block 不再生效
    upsert_override(
        conn,
        uid=1,
        decision="block",
        reason="临时",
        actor="admin",
        expires_at="2000-01-01T00:00:00Z",
    )
    rows = export_rows(conn, RULE_VERSION)
    assert len(rows) == 1
    assert rows[0]["verdict"] == "pass"
    assert rows[0]["overridden"] is False


def test_export_rows_blocked_uid_archive(conn: sqlite3.Connection) -> None:
    """导出兼容：blocked_uids 历史档案补行、allow 优先、appeals 过滤仍生效。"""
    upsert_video(conn, bvid="BV1abc")
    # 活跃 block：完整数据，导出行不受影响
    _seed_account(conn, 10, last_seen_at=db.utcnow())
    _seed_comment(conn, "c10", uid=10)
    _seed_observation(conn, 10)
    save_verdict(conn, uid=10, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])
    # 纯历史档案 uid：只有 blocked_uids 一行（明细已裁掉、无 accounts 行）
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (20)")
    # 历史档案 + 有效 allow：allow 优先，不追加 block 档案行
    _seed_account(conn, 30, last_seen_at=db.utcnow())
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (30)")
    upsert_override(conn, uid=30, decision="allow", reason="误伤", actor="admin")
    # 历史档案 + 已过期 allow：allow 失效，档案行照常导出
    _seed_account(conn, 50, last_seen_at=db.utcnow())
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (50)")
    upsert_override(
        conn,
        uid=50,
        decision="allow",
        reason="旧白名单",
        actor="admin",
        expires_at="2000-01-01T00:00:00Z",
    )
    # 历史档案 + 申诉 pending：与普通 block 一样被移出
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (40)")
    record_appeal(conn, 40, at=db.utcnow())

    rows = export_rows(conn, RULE_VERSION)
    by_uid = {row["uid"]: row for row in rows}

    # 活跃 block 正常导出
    assert by_uid[10]["verdict"] == "block"
    assert by_uid[10]["score"] == 42
    assert by_uid[10]["source_bvids"] == ["BV1abc"]

    # 纯档案 uid：补一行 block，score=0、空时间、空来源
    assert by_uid[20] == {
        "uid": 20,
        "name": "",
        "level": None,
        "signature": "",
        "verdict": "block",
        "score": 0,
        "matched": [],
        "rule_version": RULE_VERSION,
        "computed_at": "",
        "first_seen_at": "",
        "last_seen_at": "",
        "source_bvids": [],
        "overridden": False,
    }

    # 有效 allow：不追加档案行（uid 30 以 allow 行出现，来自活跃账号查询）
    assert by_uid[30]["verdict"] == "allow"
    assert by_uid[30]["overridden"] is True

    # 已过期 allow：仍以 block 档案导出
    assert by_uid[50]["verdict"] == "block"
    assert by_uid[50]["overridden"] is False
    assert by_uid[50]["score"] == 0

    # 申诉 pending：档案 uid 同样移出
    assert 40 not in by_uid

    # 结果按 uid 升序
    assert [row["uid"] for row in rows] == [10, 20, 30, 50]


def test_database_stats_counts_blocked_uids(conn: sqlite3.Connection) -> None:
    """database_stats 含 blocked_uids 计数，导出统计把档案行计入 block。"""
    upsert_video(conn, bvid="BV1abc")
    _seed_account(conn, 1, last_seen_at=db.utcnow())
    _seed_comment(conn, "c1", uid=1)
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (77)")
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (88)")

    stats = database_stats(conn, RULE_VERSION)
    assert stats["blocked_uids"] == 2
    assert stats["accounts"] == 1
    assert stats["comments"] == 1
    assert stats["videos"] == 1
    assert stats["verdicts"] == {"block": 1}
    assert stats["exports"] == {"block": 3}  # 1 个活跃 block + 2 个历史档案


# ---------------------------------------------------------------- runs / video_runs


def test_run_lifecycle_and_video_run(conn: sqlite3.Connection) -> None:
    start_run(conn, run_id="run-1", mode="cookie", rule_version=RULE_VERSION)
    upsert_video(conn, bvid="BV1abc")
    save_video_run(
        conn,
        run_id="run-1",
        bvid="BV1abc",
        status="complete",
        sampling={"main_pages": 2, "reached_end": True},
        cursor={"offset": "0"},
    )
    # 同 (run_id, bvid) 覆盖更新
    save_video_run(
        conn,
        run_id="run-1",
        bvid="BV1abc",
        status="partial",
        sampling={},
        cursor=None,
        error_code="HTTP_412",
    )
    row = conn.execute("SELECT * FROM video_runs").fetchone()
    assert row["run_id"] == "run-1" and row["bvid"] == "BV1abc"
    assert row["status"] == "partial"
    assert json.loads(row["sampling_json"]) == {}
    assert row["cursor_json"] is None
    assert row["error_code"] == "HTTP_412"

    finish_run(conn, "run-1", status="done", summary={"videos": 1, "blocked": 2})
    run = conn.execute("SELECT * FROM runs WHERE run_id = 'run-1'").fetchone()
    assert run["status"] == "done"
    assert run["mode"] == "cookie"
    assert run["rule_version"] == RULE_VERSION
    assert run["started_at"] is not None
    assert run["finished_at"] is not None
    assert json.loads(run["summary_json"]) == {"videos": 1, "blocked": 2}


def test_latest_cursor(conn: sqlite3.Connection) -> None:
    """latest_cursor：取最近一次非空游标；无记录/损坏 JSON → None。"""
    upsert_video(conn, bvid="BV1abc")
    assert latest_cursor(conn, "BV1abc") is None  # 无任何 video_runs 记录

    start_run(conn, run_id="run-1", mode="anonymous", rule_version=RULE_VERSION)
    save_video_run(
        conn, run_id="run-1", bvid="BV1abc", status="partial",
        sampling={}, cursor={"offset": "10"},
    )
    start_run(conn, run_id="run-2", mode="anonymous", rule_version=RULE_VERSION)
    save_video_run(
        conn, run_id="run-2", bvid="BV1abc", status="partial",
        sampling={}, cursor={"offset": "20"},
    )
    assert latest_cursor(conn, "BV1abc") == {"offset": "20"}  # 最近一次

    # 最新一次游标为 NULL：跳过它，回退到更早的非空游标
    save_video_run(
        conn, run_id="run-2", bvid="BV1abc", status="complete",
        sampling={}, cursor=None,
    )
    assert latest_cursor(conn, "BV1abc") == {"offset": "10"}

    # 损坏的 JSON → None
    conn.execute(
        "UPDATE video_runs SET cursor_json = '{broken' WHERE run_id = 'run-1' AND bvid = 'BV1abc'"
    )
    conn.commit()
    assert latest_cursor(conn, "BV1abc") is None

    # 游标 JSON 不是对象（如数组）→ None
    start_run(conn, run_id="run-3", mode="anonymous", rule_version=RULE_VERSION)
    save_video_run(
        conn, run_id="run-3", bvid="BV1abc", status="partial",
        sampling={}, cursor={"offset": "30"},
    )
    conn.execute(
        "UPDATE video_runs SET cursor_json = '[1, 2]' WHERE run_id = 'run-3' AND bvid = 'BV1abc'"
    )
    conn.commit()
    assert latest_cursor(conn, "BV1abc") is None


def test_list_due_videos_filters_sources(tmp_path) -> None:
    conn = db.connect(tmp_path / "t.sqlite3")
    upsert_video(conn, bvid="BVissue", source="issue")
    upsert_video(conn, bvid="BVpopular", source="popular")
    upsert_video(conn, bvid="BVcli")

    only_issue = list_due_videos(
        conn, min_interval_hours=0, statuses=("queued",), sources=("issue",)
    )
    assert [row["bvid"] for row in only_issue] == ["BVissue"]

    only_popular = list_due_videos(
        conn, min_interval_hours=0, statuses=("queued",), sources=("popular",)
    )
    assert [row["bvid"] for row in only_popular] == ["BVpopular"]


def test_list_resumable_videos(tmp_path) -> None:
    conn = db.connect(tmp_path / "t.sqlite3")
    upsert_video(conn, bvid="BVdone", status="complete")
    upsert_video(conn, bvid="BVpartial", status="partial")
    upsert_video(conn, bvid="BVfailed", status="failed")
    upsert_video(conn, bvid="BVqueued", status="queued")

    assert {row["bvid"] for row in list_resumable_videos(conn)} == {"BVpartial", "BVfailed"}
    assert [row["bvid"] for row in list_resumable_videos(conn, limit=1)] == ["BVpartial"]


def test_count_requests_since(tmp_path) -> None:
    conn = db.connect(tmp_path / "t.sqlite3")
    upsert_video(conn, bvid="BV1", requested_by="alice")
    upsert_video(conn, bvid="BV2", requested_by="alice")
    upsert_video(conn, bvid="BV3", requested_by="bob")

    assert count_requests_since(conn, "alice", "2000-01-01T00:00:00Z") == 2
    assert count_requests_since(conn, "alice", "2999-01-01T00:00:00Z") == 0
    assert count_requests_since(conn, "bob", "2000-01-01T00:00:00Z") == 1


def test_source_not_overwritten_by_later_discovery(tmp_path) -> None:
    conn = db.connect(tmp_path / "t.sqlite3")
    upsert_video(conn, bvid="BVkeep", source="issue")
    upsert_video(conn, bvid="BVkeep", source="popular")
    assert get_video(conn, "BVkeep")["source"] == "issue"

    upsert_video(conn, bvid="BVnew", source="popular")
    assert get_video(conn, "BVnew")["source"] == "popular"


def test_appeal_temporary_then_permanent(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={1: _account(1)}, comments=[]),
    )
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])

    assert [r["uid"] for r in export_rows(conn, RULE_VERSION)] == [1]

    first = record_appeal(conn, 1)
    assert first["count"] == 1
    assert first["permanent"] is False
    assert first["pending"] is True
    assert export_rows(conn, RULE_VERSION) == []  # 下一次导出时移出

    # 模拟一次发布完成：清除临时标记，应允许再次加入
    assert clear_pending_appeals(conn) == 1
    assert [r["uid"] for r in export_rows(conn, RULE_VERSION)] == [1]

    second = record_appeal(conn, 1)
    assert second["count"] == 2
    assert export_rows(conn, RULE_VERSION) == []
    clear_pending_appeals(conn)

    third = record_appeal(conn, 1)
    assert third["count"] == 3
    assert third["permanent"] is True
    # 永久排除：清除 pending 也不返回
    clear_pending_appeals(conn)
    assert export_rows(conn, RULE_VERSION) == []


def test_appeal_only_counts_when_listed(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={1: _account(1)}, comments=[]),
    )
    save_verdict(conn, uid=1, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])

    # 不在名单中：不计数
    missing = appeal_if_listed(conn, 999999, rule_version=RULE_VERSION)
    assert missing["recorded"] is False
    assert missing["count"] == 0

    # 在名单中：计数一次，并立即影响后续导出（下一次发布生效）
    first = appeal_if_listed(conn, 1, rule_version=RULE_VERSION)
    assert first["recorded"] is True
    assert first["count"] == 1
    assert export_rows(conn, RULE_VERSION) == []

    # 已被移出：再次申诉不计入次数
    again = appeal_if_listed(conn, 1, rule_version=RULE_VERSION)
    assert again["recorded"] is False
    assert again["count"] == 1


def test_appeal_returns_account_snapshot(conn: sqlite3.Connection) -> None:
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(
            bvid="BV1snap",
            accounts={7: AccountRecord(uid=7, name="测试账号", level=3)},
            comments=[CommentRecord(comment_id="c-snap", uid=7, bvid="BV1snap", text="hi")],
        ),
    )
    save_verdict(conn, uid=7, rule_version=RULE_VERSION, score=42, verdict="block", matched=[])

    result = appeal_if_listed(conn, 7, rule_version=RULE_VERSION)
    assert result["recorded"] is True
    account = result["account"]
    assert account["name"] == "测试账号"
    assert account["level"] == 3
    assert account["verdict"] == "block"
    assert account["score"] == 42
    assert account["comments"] == 1
    assert account["source_bvids"] == ["BV1snap"]


def test_appeal_marks_archived_uid(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (8)")
    conn.commit()

    result = appeal_if_listed(conn, 8, rule_version=RULE_VERSION)
    assert result["recorded"] is True  # 档案 UID 仍在导出名单中，可被申诉
    assert result["archived"] is True
    assert result["account"] is None


def test_archived_uid_stays_blocked_even_if_rescored_pass(conn: sqlite3.Connection) -> None:
    """历史 block 档案 UID 即使后来重新出现并被判 pass，也仍以 block 导出。"""
    conn.execute("INSERT INTO blocked_uids (uid) VALUES (9)")
    save_collection(
        conn,
        run_id="run-1",
        collection=_collection(accounts={9: _account(9)}, comments=[]),
    )
    save_verdict(conn, uid=9, rule_version=RULE_VERSION, score=0, verdict="pass", matched=[])

    rows = {r["uid"]: r for r in export_rows(conn, RULE_VERSION)}
    assert rows[9]["verdict"] == "block"


def test_issue_video_many_to_many(conn: sqlite3.Connection) -> None:
    upsert_video(conn, bvid="BV1a", source="issue")
    upsert_video(conn, bvid="BV1b", source="issue")
    link_issue_video(conn, issue_number=42, bvid="BV1a")
    link_issue_video(conn, issue_number=42, bvid="BV1b")
    link_issue_video(conn, issue_number=42, bvid="BV1a")  # 幂等

    assert issues_for_bvid(conn, "BV1a") == [42]
    assert issues_for_bvid(conn, "BV1b") == [42]
    assert conn.execute("SELECT COUNT(*) FROM issue_videos").fetchone()[0] == 2
