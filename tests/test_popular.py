"""热门列表采集测试：fetch_popular 的分页、去重与容错行为。

全部使用假 client（FakeClient），不发任何真实网络请求。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from biliblock.collector import BiliRiskControl, PopularVideo, fetch_popular
from biliblock.collector.popular import POPULAR_URL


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
