"""存储层测试：db 建库 + repository 读写。

全部用 tmp_path 建库、用领域模型构造数据，不联网。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from biliblock import db
from biliblock.domain import AccountRecord, CommentRecord, VideoCollection
from biliblock.repository import (
    accounts_for_scoring,
    export_rows,
    finish_run,
    get_video,
    list_verdicts,
    list_videos,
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
        "runs",
        "video_runs",
    } <= names
    # Row 工厂 + 外键已开启
    assert conn1.execute("SELECT 1 AS x").fetchone()["x"] == 1
    assert conn1.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn1.close()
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
    assert result == {"accounts": 2, "comments": 2, "new_comments": 2}

    row = conn.execute("SELECT * FROM comments WHERE comment_id = 'c1'").fetchone()
    assert row["text"] == "评论"
    assert row["first_run_id"] == "run-1"
    assert row["created_at"] == "2023-11-14T22:13:20Z"  # epoch → ISO

    video = get_video(conn, "BV1abc")
    assert video["aid"] == 111
    assert video["status"] == "complete"  # reached_end=True

    # 幂等：同一 collection 重复落库，新评论数为 0，行数不变
    result2 = save_collection(conn, run_id="run-1", collection=collection)
    assert result2 == {"accounts": 2, "comments": 2, "new_comments": 0}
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
