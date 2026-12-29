"""热门列表采集测试：fetch_popular 的分页、去重与容错行为。

全部使用假 client（FakeClient），不发任何真实网络请求。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from biliblock import cli
from biliblock import repository as repo
from biliblock.collector import (
    ACTIVE_RANKING_RIDS,
    FROZEN_RIDS,
    BiliRiskControl,
    PopularVideo,
    fetch_popular,
    fetch_ranking,
    filter_videos,
    parse_rid,
    select_popular_daily,
)
from biliblock.collector.popular import (
    POPULAR_URL,
    RANKING_V2_URL,
    _parse_entry,
)
from biliblock.db import connect


class FakeClient:
    """测试替身：只实现 get_json，按入队顺序返回预设响应（或异常），并记录调用参数。"""

    def __init__(self, responses: list[dict[str, Any] | Exception]) -> None:
        self.calls: list[dict[str, Any]] = []
        self._queue = list(responses)

    def get_json(self, url: str, params: Mapping[str, object]) -> dict[str, Any]:
        self.calls.append({"url": url, "params": dict(params)})
        item: Any = self._queue.pop(0) if self._queue else None
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, dict) else {}


def make_entry(
    bvid: str,
    *,
    title: str = "测试标题",
    owner: str = "测试UP主",
    pubdate: int = 1700000000,
    view: int = 12345,
) -> dict[str, Any]:
    """构造 popular 接口 data.list 中的一条视频 JSON。"""
    return {
        "bvid": bvid,
        "title": title,
        "owner": {"mid": 42, "name": owner},
        "pubdate": pubdate,
        "stat": {"view": view, "danmaku": 0},
    }


def make_page(
    entries: list[dict[str, Any]],
    *,
    no_more: bool = False,
) -> dict[str, Any]:
    """构造 popular 一页的响应。"""
    return {
        "code": 0,
        "message": "0",
        "ttl": 1,
        "data": {"no_more": no_more, "list": entries},
    }


def test_two_pages_dedup_and_fields() -> None:
    """两页正常返回：按出现顺序去重，字段（owner/title/pubdate/view）解析正确。"""
    client = FakeClient(
        [
            make_page([make_entry("BV1", view=100), make_entry("BV2", view=200)]),
            make_page(
                [make_entry("BV2", view=999), make_entry("BV3", view=300)],
                no_more=True,
            ),
        ]
    )
    videos = fetch_popular(client, max_pages=2, sleep=0)
    # BV2 在第二页重复出现，只保留第一次
    assert [v.bvid for v in videos] == ["BV1", "BV2", "BV3"]
    first = videos[0]
    assert isinstance(first, PopularVideo)
    assert (first.title, first.owner, first.pubdate, first.view) == (
        "测试标题",
        "测试UP主",
        1700000000,
        100,
    )
    # 请求参数：两页分别为 pn=1 / pn=2，ps 默认 20
    assert [c["url"] for c in client.calls] == [POPULAR_URL, POPULAR_URL]
    assert client.calls[0]["params"] == {"ps": 20, "pn": 1}
    assert client.calls[1]["params"] == {"ps": 20, "pn": 2}


def test_no_more_stops_early() -> None:
    """no_more=True 提前停止：不再请求下一页。"""
    client = FakeClient([make_page([make_entry("BV1")], no_more=True)])
    videos = fetch_popular(client, max_pages=5, sleep=0)
    assert [v.bvid for v in videos] == ["BV1"]
    assert len(client.calls) == 1


def test_max_pages_limit() -> None:
    """达到 max_pages 即停止，即使接口未返回 no_more。"""
    client = FakeClient(
        [
            make_page([make_entry("BV1")]),
            make_page([make_entry("BV2")]),
            make_page([make_entry("BV3")]),
        ]
    )
    videos = fetch_popular(client, max_pages=2, sleep=0)
    assert [v.bvid for v in videos] == ["BV1", "BV2"]
    assert len(client.calls) == 2


@pytest.mark.parametrize(
    ("ps", "expected"),
    [(999, 50), (10, 10)],
    ids=["clamped", "as-is"],
)
def test_ps_clamped(ps: int, expected: int) -> None:
    """ps 超过 50 被压到 50；合理值原样传递。"""
    client = FakeClient([make_page([make_entry("BV1")], no_more=True)])
    fetch_popular(client, ps=ps, sleep=0)
    assert client.calls[0]["params"]["ps"] == expected


def test_empty_list_stops() -> None:
    """data.list 为空：立即停止，结果为空列表。"""
    client = FakeClient([make_page([], no_more=False)])
    videos = fetch_popular(client, max_pages=5, sleep=0)
    assert videos == []
    assert len(client.calls) == 1


def test_risk_control_propagates() -> None:
    """BiliRiskControl 直接向上抛，调用方可见 code。"""
    client = FakeClient([BiliRiskControl(code=-412, message="请求被拦截")])
    with pytest.raises(BiliRiskControl) as exc_info:
        fetch_popular(client, sleep=0)
    assert exc_info.value.code == -412


def test_progress_callback() -> None:
    """progress 收到页级文本 popular p{page}: {条数}。"""
    client = FakeClient(
        [
            make_page([make_entry("BV1"), make_entry("BV2")]),
            make_page([make_entry("BV3")], no_more=True),
        ]
    )
    messages: list[str] = []
    fetch_popular(client, max_pages=2, sleep=0, progress=messages.append)
    assert messages == ["popular p1: 2", "popular p2: 1"]


def test_missing_fields_skipped() -> None:
    """缺字段的条目被跳过且不崩溃：bvid 为空 / owner 缺失跳过，stat 缺失保留 view=None。"""
    entries: list[Any] = [
        make_entry("BV_OK"),
        make_entry(""),  # bvid 为空 → 跳过
        {**make_entry("BV_NO_OWNER"), "owner": None},  # owner 缺失 → 跳过
        {**make_entry("BV_NO_STAT"), "stat": None},  # stat 缺失 → 保留，view=None
        "not-a-dict",  # 非法元素 → 跳过
    ]
    client = FakeClient([make_page(entries, no_more=True)])
    videos = fetch_popular(client, sleep=0)
    assert [v.bvid for v in videos] == ["BV_OK", "BV_NO_STAT"]
    assert videos[1].view is None


# ---------------------------------------------------------------- 分区字段与辅助函数


def make_ranking_entry(
    bvid: str,
    *,
    pid_v2: int | None = 1010,
    tid_v2: int | None = 2096,
    pubdate: int = 1700000000,
    **extra: Any,
) -> dict[str, Any]:
    """构造 ranking/v2 接口 data.list 中的一条视频 JSON（含新分区字段）。"""
    entry = make_entry(bvid, pubdate=pubdate)
    entry.update({
        "tid": 36,
        "tname": "知识",
        "pid_v2": pid_v2,
        "pid_name_v2": "知识",
        "tidv2": tid_v2,
        "tnamev2": "科学科普",
    })
    entry.update(extra)
    return entry


def make_ranking_page(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """构造 ranking/v2 响应。"""
    return {"code": 0, "message": "0", "ttl": 1, "data": {"list": entries}}


def test_parse_entry_v2_fields_and_fallback() -> None:
    """新分区字段同步解析；tid_v2/tname_v2 可作为 tidv2/tnamev2 的回退；缺失为 None。"""
    full = _parse_entry(make_ranking_entry("BVfull"))
    assert full is not None
    assert (full.tid, full.tname) == (36, "知识")
    assert (full.pid_v2, full.pid_name_v2) == (1010, "知识")
    assert (full.tid_v2, full.tname_v2) == (2096, "科学科普")

    fallback_entry = make_ranking_entry("BVfb")
    fallback_entry.pop("tidv2")
    fallback_entry.pop("tnamev2")
    fallback_entry["tid_v2"] = 2097
    fallback_entry["tname_v2"] = "回退子分区"
    fb = _parse_entry(fallback_entry)
    assert fb is not None
    assert (fb.tid_v2, fb.tname_v2) == (2097, "回退子分区")

    bare = _parse_entry(make_entry("BVbare"))
    assert bare is not None
    assert (
        bare.tid,
        bare.tname,
        bare.pid_v2,
        bare.pid_name_v2,
        bare.tid_v2,
        bare.tname_v2,
    ) == (None, None, None, None, None, None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1010, 1010),
        ("1010", 1010),
        ("0", 0),
        ("knowledge", 1010),
        ("  Knowledge  ", 1010),
        ("TECH", 1012),
        ("all", 0),
    ],
)
def test_parse_rid_valid(raw: str | int, expected: int) -> None:
    assert parse_rid(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not-a-rid", "1010x", "-1", 0.5, True, -5],
)
def test_parse_rid_invalid(raw: Any) -> None:
    with pytest.raises(ValueError):
        parse_rid(raw)


def _video(bvid: str, pid_v2: int | None = 1010, tid_v2: int | None = 2096) -> PopularVideo:
    return PopularVideo(
        bvid=bvid,
        title="t",
        owner="u",
        pubdate=1700000000,
        view=1,
        pid_v2=pid_v2,
        tid_v2=tid_v2,
    )


def test_filter_videos_by_pid_tid_and_intersection() -> None:
    videos = [
        _video("BV1", pid_v2=1010, tid_v2=2096),
        _video("BV2", pid_v2=1011, tid_v2=2096),
        _video("BV3", pid_v2=1010, tid_v2=2097),
        _video("BVnone", pid_v2=None, tid_v2=None),
    ]
    assert [v.bvid for v in filter_videos(videos)] == ["BV1", "BV2", "BV3", "BVnone"]
    assert [v.bvid for v in filter_videos(videos, pids_v2={1011})] == ["BV2"]
    assert [v.bvid for v in filter_videos(videos, tids_v2={2097})] == ["BV3"]
    assert [
        v.bvid for v in filter_videos(videos, pids_v2={1010}, tids_v2={2096})
    ] == ["BV1"]


# ---------------------------------------------------------------- fetch_ranking


def test_fetch_ranking_single_rid_order_and_limit() -> None:
    """单 rid 严格保持原榜顺序，limit 截断前 N 条。"""
    client = FakeClient(
        [make_ranking_page([make_entry("BV1"), make_entry("BV2"), make_entry("BV3")])]
    )
    videos = fetch_ranking(client, rids=[1010], limit=2, sleep=0, now=1700000001)
    assert [v.bvid for v in videos] == ["BV1", "BV2"]
    assert client.calls[0]["url"] == RANKING_V2_URL
    assert client.calls[0]["params"] == {"rid": 1010, "type": "all"}


def test_fetch_ranking_multirid_round_robin_dedup_and_limit() -> None:
    """多 rid 轮询交错合并、按 bvid 去重保留首次出现，再按 limit 截断。"""
    client = FakeClient(
        [
            make_ranking_page([make_entry("A"), make_entry("B"), make_entry("C")]),
            make_ranking_page([make_entry("D"), make_entry("A"), make_entry("E")]),
        ]
    )
    videos = fetch_ranking(
        client, rids=[1010, 1012], sleep=0, now=1700000001
    )
    assert [v.bvid for v in videos] == ["A", "D", "B", "C", "E"]
    client2 = FakeClient(
        [
            make_ranking_page([make_entry("A"), make_entry("B"), make_entry("C")]),
            make_ranking_page([make_entry("D"), make_entry("A"), make_entry("E")]),
        ]
    )
    limited = fetch_ranking(
        client2, rids=[1010, 1012], limit=3, sleep=0, now=1700000001
    )
    assert [v.bvid for v in limited] == ["A", "D", "B"]


def test_fetch_ranking_filters_before_limit() -> None:
    """先按 pid_v2 过滤，再截断 limit；progress 显示过滤后/解析总数。"""
    client = FakeClient(
        [
            make_ranking_page([
                make_ranking_entry("BV1", pid_v2=1010),
                make_ranking_entry("BV2", pid_v2=1011),
                make_ranking_entry("BV3", pid_v2=1011),
            ])
        ]
    )
    messages: list[str] = []
    videos = fetch_ranking(
        client,
        rids=[1010],
        limit=1,
        pids_v2={1011},
        sleep=0,
        now=1700000001,
        progress=messages.append,
    )
    assert [v.bvid for v in videos] == ["BV2"]
    assert messages == ["ranking rid=1010: 2/3"]


def test_fetch_ranking_progress_without_filter() -> None:
    client = FakeClient([make_ranking_page([make_entry("BV1"), make_entry("BV2")])])
    messages: list[str] = []
    fetch_ranking(
        client, rids=[1010], sleep=0, now=1700000001, progress=messages.append
    )
    assert messages == ["ranking rid=1010: 2"]


@pytest.mark.parametrize("rid", [36, 188, 1011])
def test_fetch_ranking_frozen_rid_warns(rid: int) -> None:
    """冻结 rid 发出 UserWarning 与 progress 警告，但仍继续请求。"""
    client = FakeClient([make_ranking_page([make_entry("BV1")])])
    messages: list[str] = []
    with pytest.warns(UserWarning, match="已冻结"):
        videos = fetch_ranking(
            client,
            rids=[rid],
            sleep=0,
            now=1700000001,
            progress=messages.append,
        )
    assert [v.bvid for v in videos] == ["BV1"]
    assert len(client.calls) == 1
    assert any(
        msg.startswith(f"warning: ranking rid={rid}") and FROZEN_RIDS[rid] in msg
        for msg in messages
    )


def test_fetch_ranking_stale_pubdate_warns() -> None:
    """最大 pubdate 超过阈值天数时发出时效告警。"""
    now = 1700000000 + 40 * 86400
    client = FakeClient(
        [make_ranking_page([make_entry("BV1", pubdate=1700000000)])]
    )
    messages: list[str] = []
    with pytest.warns(UserWarning, match="过旧"):
        fetch_ranking(
            client, rids=[1010], sleep=0, now=now, progress=messages.append
        )
    assert any(msg.startswith("warning: ranking rid=1010") for msg in messages)


def test_fetch_ranking_fresh_pubdate_no_warning() -> None:
    import warnings as _warnings

    client = FakeClient(
        [make_ranking_page([make_entry("BV1", pubdate=1700000000)])]
    )
    with _warnings.catch_warnings():
        _warnings.simplefilter("error")
        videos = fetch_ranking(
            client, rids=[1010], sleep=0, now=1700000000 + 86400
        )
    assert [v.bvid for v in videos] == ["BV1"]


def test_fetch_ranking_risk_control_propagates() -> None:
    client = FakeClient([BiliRiskControl(code=-412, message="请求被拦截")])
    with pytest.raises(BiliRiskControl) as exc_info:
        fetch_ranking(client, rids=[1010], sleep=0)
    assert exc_info.value.code == -412


def test_fetch_ranking_sleeps_only_between_rids(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "biliblock.collector.popular.time.sleep", lambda seconds: sleeps.append(seconds)
    )
    pages = [
        make_ranking_page([make_entry("A")]),
        make_ranking_page([make_entry("B")]),
        make_ranking_page([make_entry("C")]),
    ]
    fetch_ranking(FakeClient(list(pages)), rids=[1010, 1012, 1010], sleep=1.5,
                  now=1700000001)
    assert sleeps == [1.5]


# ---------------------------------------------------------------- CLI 集成测试


class DummyClient:
    """不会联网的 BiliClient 替身；若真的被调用则立即失败。"""

    def get_json(self, url: str, params: Mapping[str, object]) -> dict[str, Any]:
        raise AssertionError(f"unexpected network call: {url} {params}")

    def close(self) -> None:
        pass


def test_cli_discover_ranking_registers_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "t.sqlite3"
    captured: dict[str, Any] = {}
    entries = [
        make_ranking_entry("BVr1", pid_v2=1011),
        make_ranking_entry("BVr2", pid_v2=1011),
    ]

    def fake_fetch_ranking(client, **kwargs):
        captured.update(kwargs)
        return [
            PopularVideo(
                bvid=e["bvid"],
                title=e["title"],
                owner=e["owner"]["name"],
                pubdate=e["pubdate"],
                view=123,
                pid_v2=e["pid_v2"],
                tid_v2=e.get("tidv2"),
            )
            for e in entries
        ]

    monkeypatch.setattr(cli, "BiliClient", DummyClient)
    monkeypatch.setattr(cli, "fetch_ranking", fake_fetch_ranking)
    code = cli.main([
        "--db", str(db_path),
        "--rules", "config/rules.yaml",
        "--risk", "config/risk.yaml",
        "discover",
        "--source", "ranking",
        "--rid", "1010,1012",
        "--limit", "2",
        "--pid-v2", "1011",
    ])
    assert code == 0
    assert captured["rids"] == [1010, 1012]
    assert captured["limit"] == 2
    assert captured["pids_v2"] == [1011]
    conn = connect(db_path)
    rows = conn.execute("SELECT bvid, source FROM videos ORDER BY bvid").fetchall()
    conn.close()
    assert [(r["bvid"], r["source"]) for r in rows] == [
        ("BVr1", "ranking"),
        ("BVr2", "ranking"),
    ]


class DummyCollector:
    def __init__(self) -> None:
        self.requests_used = 0

    def close(self) -> None:
        pass


def test_cli_daily_ranking_enqueues_and_consumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "t.sqlite3"
    captured: dict[str, Any] = {}
    ranking_videos = [
        PopularVideo(
            bvid="BVr1", title="t", owner="u", pubdate=1700000000, view=1,
            pid_v2=1010, tid_v2=2096,
        ),
        PopularVideo(
            bvid="BVr2", title="t", owner="u", pubdate=1700000000, view=1,
            pid_v2=1010, tid_v2=2096,
        ),
    ]
    collect_bvids: list[str] = []

    def fake_fetch_popular(client, **kwargs):
        return []

    def fake_fetch_ranking(client, **kwargs):
        captured.update(kwargs)
        return list(ranking_videos)

    def fake_collect(conn, *, run_id, collector, bvids, min_interval_hours=0.0,
                     progress=None):
        collect_bvids.extend(bvids)
        return []

    monkeypatch.setattr(cli, "BiliClient", DummyClient)
    monkeypatch.setattr(cli, "fetch_popular", fake_fetch_popular)
    monkeypatch.setattr(cli, "fetch_ranking", fake_fetch_ranking)
    monkeypatch.setattr(cli, "_make_collector", lambda args, policy=None: (
        DummyCollector(), ""
    ))
    monkeypatch.setattr(cli, "collect_videos", fake_collect)

    code = cli.main([
        "--db", str(db_path),
        "--rules", "config/rules.yaml",
        "--risk", "config/risk.yaml",
        "daily",
        "--ranking-rids", "1010",
        "--ranking-count", "2",
        "--ranking-limit", "2",
        "--outdir", str(tmp_path / "dist"),
        "--formats", "piliplus",
    ])
    assert code == 0
    assert captured["rids"] == [1010]
    assert captured["limit"] == 2
    assert collect_bvids == ["BVr1", "BVr2"]
    summary_line = capsys.readouterr().out.strip().splitlines()[-1]
    summary = json.loads(summary_line)
    assert summary["discovered_ranking"]["total"] == 2
    assert summary["discovered_ranking"]["new"] == 2
    assert summary["queue"]["ranking"] == 2
    assert summary["queue"]["total"] == 2
    conn = connect(db_path)
    rows = conn.execute("SELECT bvid, source, status FROM videos ORDER BY bvid").fetchall()
    conn.close()
    assert [(r["bvid"], r["source"], r["status"]) for r in rows] == [
        ("BVr1", "ranking", "queued"),
        ("BVr2", "ranking", "queued"),
    ]


def test_cli_daily_default_does_not_call_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "t.sqlite3"

    def fail_fetch_ranking(*args, **kwargs):
        raise AssertionError("默认每日流水线不应调用 fetch_ranking")

    monkeypatch.setattr(cli, "BiliClient", DummyClient)
    monkeypatch.setattr(cli, "fetch_popular", lambda client, **kwargs: [])
    monkeypatch.setattr(cli, "fetch_ranking", fail_fetch_ranking)

    code = cli.main([
        "--db", str(db_path),
        "--rules", "config/rules.yaml",
        "--risk", "config/risk.yaml",
        "daily",
        "--outdir", str(tmp_path / "dist"),
        "--formats", "piliplus",
    ])
    assert code == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["discovered"] == {"source": "popular", "total": 0, "new": 0,
                                     "existing": 0}
    assert summary["discovered_ranking"] == {"total": 0, "new": 0}
    assert summary["queue"]["ranking"] == 0
    assert summary["queue"]["total"] == 0


def test_select_popular_daily_head_and_tail_ai() -> None:
    head = [
        PopularVideo(f"BVH{i:02d}", "t", "u", 1, 1, pid_v2=1001)
        for i in range(20)
    ]
    tail = [
        PopularVideo(
            f"BVT{i:02d}", "t", "u", 1, 1,
            pid_v2=1011 if i < 12 else 1002,
        )
        for i in range(30)
    ]
    out = select_popular_daily(head + tail)
    assert len(out) == 30
    assert [v.bvid for v in out[:20]] == [f"BVH{i:02d}" for i in range(20)]
    assert [v.bvid for v in out[20:]] == [f"BVT{i:02d}" for i in range(10)]

    out_few = select_popular_daily(
        head + [PopularVideo("BVA1", "t", "u", 1, 1, pid_v2=1011)]
    )
    assert [v.bvid for v in out_few[20:]] == ["BVA1"]


def test_cli_daily_new_quota_and_random_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "t.sqlite3"
    conn = connect(db_path)
    for i in range(35):
        repo.upsert_video(conn, bvid=f"BVI{i:02d}", source="issue", status="queued")
    conn.close()

    popular_calls: list[dict[str, Any]] = []
    ranking_calls: list[dict[str, Any]] = []
    sample_pools: list[list[int]] = []
    collect_bvids: list[str] = []

    def fake_fetch_popular(client, **kwargs):
        popular_calls.append(kwargs)
        return [
            PopularVideo(
                f"BVP{i:02d}", "t", "u", 1700000000, 1,
                pid_v2=1011 if i >= 20 and i < 35 else 1001,
            )
            for i in range(50)
        ]

    def fake_fetch_ranking(client, **kwargs):
        ranking_calls.append(kwargs)
        return [
            PopularVideo(
                f"BVR{i:02d}", "t", "u", 1700000000, 1,
                pid_v2=1011, tid_v2=2096,
            )
            for i in range(20)
        ]

    def fake_sample(pool, k):
        sample_pools.append(list(pool))
        return list(pool[:k])

    def fake_collect(conn, *, run_id, collector, bvids, min_interval_hours=0.0,
                     progress=None):
        collect_bvids.extend(bvids)
        return []

    monkeypatch.setattr(cli, "BiliClient", DummyClient)
    monkeypatch.setattr(cli, "fetch_popular", fake_fetch_popular)
    monkeypatch.setattr(cli, "fetch_ranking", fake_fetch_ranking)
    monkeypatch.setattr(cli.random, "sample", fake_sample)
    monkeypatch.setattr(cli, "_make_collector", lambda args, policy=None: (
        DummyCollector(), ""
    ))
    monkeypatch.setattr(cli, "collect_videos", fake_collect)

    code = cli.main([
        "--db", str(db_path),
        "--rules", "config/rules.yaml",
        "--risk", "config/risk.yaml",
        "daily",
        "--popular-pages", "1",
        "--popular-limit", "30",
        "--issue-limit", "30",
        "--ranking-rids", "1010,1012",
        "--ranking-random-count", "2",
        "--ranking-count", "20",
        "--ranking-limit", "20",
        "--ranking-pids-v2", "1011",
        "--outdir", str(tmp_path / "dist"),
        "--formats", "piliplus",
    ])
    assert code == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert popular_calls and popular_calls[0]["ps"] == 50
    assert sample_pools == [
        [rid for rid in ACTIVE_RANKING_RIDS if rid not in (1010, 1012)]
    ]
    assert ranking_calls and ranking_calls[0]["rids"] == [1010, 1012, 1001, 1002]
    assert ranking_calls[0]["pids_v2"] == [1011]
    assert summary["ranking_rids"] == [1010, 1012, 1001, 1002]
    assert summary["discovered"]["total"] == 30
    assert summary["discovered_ranking"]["total"] == 20
    assert summary["queue"]["issue"] == 30
    assert summary["queue"]["popular"] == 30
    assert summary["queue"]["ranking"] == 20
    assert summary["queue"]["total"] == 80
    assert len(collect_bvids) == 80
    # popular 前 20 全选 + 后 30 中前 10 条 1011
    popular_bvids = [b for b in collect_bvids if b.startswith("BVP")]
    assert popular_bvids == (
        [f"BVP{i:02d}" for i in range(20)]
        + [f"BVP{i:02d}" for i in range(20, 30)]
    )
