"""编排层与注册表的集成测试（不联网）。"""

from __future__ import annotations

import json
from pathlib import Path

from biliblock import repository as repo
from biliblock.collector.bilibili import BilibiliCollector  # noqa: F401  触发注册
from biliblock.db import connect
from biliblock.domain import AccountRecord, CommentRecord, VideoCollection
from biliblock.exporters import format_piliplus  # noqa: F401  触发注册
from biliblock.registry import collector_names, exporter_names, scorer_names
from biliblock.risk import BudgetExceeded
from biliblock.rules import load_rules
from biliblock.scorers import RuleScorer
from biliblock.service import collect_videos, export_all, score_accounts


class FakeCollector:
    name = "fake"

    def __init__(self, payload: dict[str, VideoCollection]) -> None:
        self.payload = payload

    def collect(self, bvid: str, *, cursor=None, checkpoint=None) -> VideoCollection:
        collection = self.payload[bvid]
        if checkpoint is not None:
            checkpoint(collection.cursor)
        return collection


def _collection(bvid: str) -> VideoCollection:
    collection = VideoCollection(bvid=bvid, aid=1, reached_end=True, stop_reason="main_end")
    collection.accounts = {
        1001: AccountRecord(uid=1001, name="肥鱼本鱼", level=2),
        1002: AccountRecord(uid=1002, name="普通用户", level=6),
    }
    collection.comments = [
        CommentRecord(comment_id="c1", uid=1001, bvid=bvid, text="「这话不对」", is_root=True),
        CommentRecord(comment_id="c2", uid=1002, bvid=bvid, text="路过看看", is_root=True),
    ]
    collection.main_pages = 1
    collection.main_comments = 2
    collection.requests = 1
    return collection


def test_registry_has_builtins() -> None:
    assert "bilibili" in collector_names()
    assert "rules" in scorer_names()
    assert {"piliplus", "csv", "csv-comments", "bilimiao", "canonical"} <= set(
        exporter_names()
    )


def test_end_to_end_service(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    collector = FakeCollector({"BV1test": _collection("BV1test")})

    repo.start_run(conn, run_id="r1", mode="anonymous", rule_version=ruleset.version)
    results = collect_videos(conn, run_id="r1", collector=collector, bvids=["BV1test"])
    assert results[0]["status"] == "complete"
    assert results[0]["accounts"] == 2

    scored = score_accounts(conn, scorer=RuleScorer(ruleset))
    assert scored["counts"]["block"] == 1
    assert scored["counts"]["pass"] == 1

    outdir = tmp_path / "dist"
    exported = export_all(
        conn,
        rule_version=ruleset.version,
        outdir=outdir,
        formats=["piliplus", "csv", "canonical", "piliplus-new"],
    )
    assert exported["selected"] == 1
    files = exported["files"]
    data = json.loads(Path(files["piliplus"]).read_text())
    assert data == [1001]
    assert json.loads(Path(files["piliplus-new"]).read_text()) == [1001]
    assert Path(files["csv"]).exists()
    canonical = json.loads(Path(files["canonical"]).read_text())
    assert canonical["accounts"][0]["uid"] == 1001
    assert canonical["rule_version"] == ruleset.version
    # 文件名：软件名_blocklist_导出日期
    assert Path(files["piliplus"]).name.startswith("piliplus_blocklist_")
    assert Path(files["piliplus-new"]).name.endswith("_new.json")
    assert Path(files["csv"]).name.startswith("biliblock_blocklist_")
    assert Path(files["canonical"]).name.startswith("biliblock_blocklist_")


def test_uncertain_not_exported_by_default(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    # 昵称 +3、等级 +5 = 8 分，且带签名走 full 判定 → uncertain
    collection = VideoCollection(bvid="BV2", aid=2, reached_end=True)
    collection.accounts = {2001: AccountRecord(uid=2001, name="大鲸", level=3, signature="签名")}
    collection.comments = [
        CommentRecord(comment_id="c9", uid=2001, bvid="BV2", text="看不懂", is_root=True)
    ]
    repo.start_run(conn, run_id="r2", mode="anonymous", rule_version=ruleset.version)
    collect_videos(conn, run_id="r2", collector=FakeCollector({"BV2": collection}), bvids=["BV2"])
    scored = score_accounts(conn, scorer=RuleScorer(ruleset))
    assert scored["counts"]["uncertain"] == 1

    outdir = tmp_path / "dist"
    exported = export_all(conn, rule_version=ruleset.version, outdir=outdir, formats=["piliplus"])
    assert exported["selected"] == 0
    assert json.loads(Path(exported["files"]["piliplus"]).read_text()) == []


def test_repeated_collection_is_idempotent(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    collector = FakeCollector({"BV3": _collection("BV3")})
    repo.start_run(conn, run_id="r3", mode="anonymous", rule_version=ruleset.version)
    first = collect_videos(conn, run_id="r3", collector=collector, bvids=["BV3"])
    second = collect_videos(conn, run_id="r3", collector=collector, bvids=["BV3"])
    assert first[0]["new_comments"] == 2
    assert second[0]["new_comments"] == 0


class RecordingCollector:
    """记录 service 传入的 cursor，用于验证断点续跑接线。"""

    name = "recording"

    def __init__(self, bvid: str) -> None:
        self.bvid = bvid
        self.cursor = None

    def collect(self, bvid: str, *, cursor=None, checkpoint=None) -> VideoCollection:
        self.cursor = cursor
        collection = VideoCollection(bvid=bvid, aid=1, reached_end=True)
        collection.cursor = {"main_done": True, "main_offset": "", "roots": []}
        if checkpoint is not None:
            checkpoint(collection.cursor)
        return collection


def test_queued_video_resumes_from_stored_cursor(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    repo.upsert_video(conn, bvid="BV4", status="queued")
    repo.start_run(conn, run_id="old", mode="anonymous", rule_version=ruleset.version)
    repo.save_video_run(
        conn,
        run_id="old",
        bvid="BV4",
        status="in_progress",
        sampling={},
        cursor={"main_done": False, "main_offset": "CAEiAggC", "roots": []},
    )
    collector = RecordingCollector("BV4")

    repo.start_run(conn, run_id="new", mode="anonymous", rule_version=ruleset.version)
    collect_videos(conn, run_id="new", collector=collector, bvids=["BV4"])

    assert collector.cursor is not None
    assert collector.cursor["main_offset"] == "CAEiAggC"


def test_complete_video_ignores_stale_cursor(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    repo.upsert_video(conn, bvid="BV5", status="complete")
    repo.start_run(conn, run_id="old", mode="anonymous", rule_version=ruleset.version)
    repo.save_video_run(
        conn,
        run_id="old",
        bvid="BV5",
        status="partial",
        sampling={},
        cursor={"main_done": False, "main_offset": "X", "roots": []},
    )
    collector = RecordingCollector("BV5")

    repo.start_run(conn, run_id="new", mode="anonymous", rule_version=ruleset.version)
    collect_videos(conn, run_id="new", collector=collector, bvids=["BV5"])

    assert collector.cursor is None


class BudgetStopCollector:
    """第一个视频就耗尽预算，用于验证不会把剩余视频标记为 failed。"""

    name = "budget-stop"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def collect(self, bvid: str, *, cursor=None, checkpoint=None):
        self.calls.append(bvid)
        raise BudgetExceeded("预算耗尽")


def test_budget_exhausted_stops_batch_without_failing_rest(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    collector = BudgetStopCollector()
    repo.upsert_video(conn, bvid="BV2", status="queued")
    repo.start_run(conn, run_id="r-budget", mode="anonymous", rule_version=ruleset.version)

    results = collect_videos(
        conn, run_id="r-budget", collector=collector, bvids=["BV1", "BV2"]
    )

    assert [r["status"] for r in results] == ["budget_exhausted"]
    assert collector.calls == ["BV1"]
    assert repo.get_video(conn, "BV2")["status"] == "queued"


def test_new_selected_uses_utc_day_boundary(tmp_path: Path) -> None:
    """前一天首次出现的 block 账号不应计入今天的 new_selected。"""
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    collector = FakeCollector({"BVday": _collection("BVday")})
    repo.start_run(conn, run_id="r-day", mode="anonymous", rule_version=ruleset.version)
    collect_videos(conn, run_id="r-day", collector=collector, bvids=["BVday"])
    score_accounts(conn, scorer=RuleScorer(ruleset))

    # 把首次出现时间改到昨天
    conn.execute(
        "UPDATE accounts SET first_seen_at = '2000-01-01T00:00:00Z' WHERE uid = 1001"
    )
    conn.commit()

    outdir = tmp_path / "dist"
    exported = export_all(
        conn,
        rule_version=ruleset.version,
        outdir=outdir,
        formats=["piliplus", "piliplus-new"],
    )
    assert exported["selected"] == 1
    assert exported["new_selected"] == 0
    assert json.loads(Path(exported["files"]["piliplus-new"]).read_text()) == []


def test_csv_comments_one_row_per_comment(tmp_path: Path) -> None:
    """评论级 CSV 一条评论一行，并带账号/判定/视频信息。"""
    conn = connect(tmp_path / "t.sqlite3")
    ruleset = load_rules("config/rules.yaml")
    collector = FakeCollector({"BVc": _collection("BVc")})
    repo.start_run(conn, run_id="r-c", mode="anonymous", rule_version=ruleset.version)
    collect_videos(conn, run_id="r-c", collector=collector, bvids=["BVc"])
    score_accounts(conn, scorer=RuleScorer(ruleset))

    exported = export_all(
        conn,
        rule_version=ruleset.version,
        outdir=tmp_path / "dist",
        formats=["csv", "csv-comments"],
    )
    import csv as _csv
    import io as _io

    comment_csv = Path(exported["files"]["csv-comments"]).read_text(encoding="utf-8")
    parsed = list(_csv.reader(_io.StringIO(comment_csv, newline="")))
    header, body = parsed[0], parsed[1:]
    assert header[0] == "uid"
    assert "comment_text" in header
    assert "matched" in header
    assert "override_reason" in header
    # 只有 block 的 1001 有一条评论；pass 的 1002 不在导出名单
    assert len(body) == 1
    row = dict(zip(header, body[0], strict=True))
    assert row["uid"] == "1001"
    assert row["comment_text"] == "「这话不对」"
    assert row["bvid"] == "BVc"
    assert row["verdict"] == "block"
