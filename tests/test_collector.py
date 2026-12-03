"""采集器测试：解析函数与 collect_video 行为。

全部使用假 client（FakeClient），不发任何真实网络请求。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from biliblock.collector import BiliClient, BiliError, BiliRiskControl, collect_video, resolve_aid
from biliblock.collector.comments import parse_main_page, parse_reply_page

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "api_responses"
BVID = "BV1FAKE0000"
AID = 234567890


def load_fixture(name: str) -> dict[str, Any]:
    """读取一份 API 响应 fixture。"""
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


class FakeClient(BiliClient):
    """测试替身：按入队顺序返回预设响应（或抛出预设异常），并记录每次调用。

    不调用 super().__init__()，因此不会创建真实 HTTP 连接。
    """

    def __init__(
        self,
        responses: list[dict[str, Any] | Exception] | None = None,
        default: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._queue = list(responses or [])
        self._default = default

    def get_json(self, url: str, params: Mapping[str, object]) -> dict[str, Any]:
        self.calls.append({"url": url, "params": dict(params)})
        if self._queue:
            item: Any = self._queue.pop(0)
        elif self._default is not None:
            item = self._default
        else:
            raise AssertionError("FakeClient 响应队列已耗尽")
        if isinstance(item, Exception):
            raise item
        return item


def make_root_reply(
    rpid: int,
    mid: str,
    message: str,
    *,
    rcount: int = 0,
    uname: str = "测试用户",
    sign: str = "",
    level: int = 1,
    ctime: int = 1700000000,
) -> dict[str, Any]:
    """构造一条主评论 reply JSON。"""
    return {
        "rpid": rpid,
        "oid": AID,
        "type": 1,
        "mid": int(mid) if mid.isdigit() else 0,
        "root": 0,
        "parent": 0,
        "dialog": 0,
        "like": 0,
        "member": {
            "mid": mid,
            "uname": uname,
            "sex": "保密",
            "sign": sign,
            "avatar": "http://i0.hdslb.com/bfs/face/fake.jpg",
            "level_info": {
                "current_level": level,
                "current_min": 0,
                "current_exp": 0,
                "next_exp": 0,
            },
            "rank": "10000",
            "official_verify": {"type": -1, "desc": "", "role": 0, "title": "", "url": ""},
        },
        "content": {"message": message, "plat": 1, "device": "phone"},
        "ctime": ctime,
        "rcount": rcount,
    }


def make_main_payload(
    replies: list[dict[str, Any]],
    *,
    is_end: bool = False,
    next_offset: str | None = None,
) -> dict[str, Any]:
    """构造 reply/main 一页的响应。"""
    cursor: dict[str, Any] = {"is_end": is_end, "all_count": len(replies)}
    if next_offset is not None:
        cursor["pagination_reply"] = {"next_offset": next_offset}
    return {"code": 0, "message": "0", "ttl": 1, "data": {"cursor": cursor, "replies": replies}}


def make_sub_payload(root_rpid: int, count: int, total: int, *, start: int = 0) -> dict[str, Any]:
    """构造 reply/reply 一页的响应，count 为本页条数，total 为楼中楼总数。"""
    replies = []
    for i in range(count):
        n = start + i
        replies.append(
            {
                "rpid": 320000000 + n,
                "oid": AID,
                "type": 1,
                "mid": 2200 + n,
                "root": root_rpid,
                "parent": root_rpid,
                "dialog": root_rpid,
                "like": 0,
                "member": {
                    "mid": str(2200 + n),
                    "uname": f"测试回复者{n}",
                    "sex": "保密",
                    "sign": "",
                    "level_info": {
                        "current_level": 2,
                        "current_min": 0,
                        "current_exp": 0,
                        "next_exp": 0,
                    },
                },
                "content": {"message": f"楼中楼测试回复 {n}", "plat": 1, "device": "phone"},
                "ctime": 1700000300 + n,
                "rcount": 0,
            }
        )
    return {
        "code": 0,
        "message": "0",
        "ttl": 1,
        "data": {
            "page": {"num": 1, "size": 20, "count": total, "acount": total},
            "replies": replies,
        },
    }


# ---------- 异常类型 ----------


def test_risk_control_is_bili_error() -> None:
    assert issubclass(BiliRiskControl, BiliError)
    exc = BiliRiskControl(-412, "请求被风控拦截")
    assert exc.code == -412
    assert exc.message == "请求被风控拦截"


# ---------- 解析：主评论 ----------


def test_parse_main_page_fields() -> None:
    page = parse_main_page(load_fixture("main_page_1.json"), BVID)

    # 第 4 条 member.mid 被遮蔽（«测试屏蔽»），应被跳过
    assert len(page.comments) == 3
    assert len(page.accounts) == 3

    first = page.comments[0]
    assert first.comment_id == "300000001"
    assert first.uid == 2001
    assert first.bvid == BVID
    assert first.text == "第一条测试评论"
    assert first.is_root is True
    assert first.root_rpid is None
    assert first.reply_count == 2
    assert first.created_at == 1700000101

    account = page.accounts[2001]
    assert account.name == "测试用户甲"
    assert account.level == 2
    assert account.signature == "签名甲"

    # 遮蔽 mid 不产生账号记录
    assert all(a.uid for a in page.accounts.values())

    assert page.next_offset == '{"offset":"FAKE-OFFSET-2"}'
    assert page.is_end is False
    assert page.all_count == 5


# ---------- 解析：楼中楼 ----------


def test_parse_reply_page_fields() -> None:
    page = parse_reply_page(load_fixture("reply_page_1.json"), BVID, "300000001")

    assert len(page.comments) == 2
    first = page.comments[0]
    assert first.comment_id == "310000001"
    assert first.uid == 2101
    assert first.bvid == BVID
    assert first.text == "楼中楼回复一"
    assert first.is_root is False
    assert first.root_rpid == "300000001"
    assert first.reply_count is None
    assert first.created_at == 1700000201

    assert page.accounts[2101].name == "测试回复者一"
    assert page.accounts[2101].signature == "回复签名一"

    assert page.all_count == 2
    assert page.next_offset is None
    assert page.is_end is False


def test_parse_reply_page_empty_is_end() -> None:
    page = parse_reply_page(load_fixture("reply_page_empty.json"), BVID, "300000005")
    assert page.comments == []
    assert page.is_end is True
    assert page.all_count == 0


# ---------- resolve_aid ----------


def test_resolve_aid_success() -> None:
    client = FakeClient([load_fixture("view.json")])
    assert resolve_aid(client, BVID) == AID
    assert client.calls[0]["url"].endswith("/x/web-interface/view")
    assert client.calls[0]["params"] == {"bvid": BVID}


def test_resolve_aid_missing_aid_raises() -> None:
    # code=0 但 data 缺少 aid
    payload = {"code": 0, "message": "0", "data": {"bvid": BVID}}
    with pytest.raises(BiliError):
        resolve_aid(FakeClient([payload]), BVID)


def test_resolve_aid_api_error_raises() -> None:
    payload = {"code": -400, "message": "请求错误", "data": {}}
    with pytest.raises(BiliError):
        resolve_aid(FakeClient([payload]), BVID)


# ---------- collect_video：完整流程 ----------


def test_collect_video_full_flow() -> None:
    responses: list[dict[str, Any] | Exception] = [
        load_fixture("main_page_1.json"),
        load_fixture("main_page_2.json"),
        load_fixture("reply_page_1.json"),  # R1（rcount=2）：一页取完
        make_sub_payload(300000002, 20, 25),  # R2 第 1 页
        make_sub_payload(300000002, 5, 25, start=20),  # R2 第 2 页，取满 25 条
        load_fixture("reply_page_empty.json"),  # R5：空页停止
    ]
    labels: list[str] = []
    client = FakeClient(responses)

    result = collect_video(client, BVID, aid=AID, sleep=0, progress=labels.append)

    # 主评论：第 1 页 4 条回复（1 条遮蔽 mid 被跳过）+ 第 2 页 1 条
    assert result.aid == AID
    assert result.main_pages == 2
    assert result.main_comments == 4
    assert result.reached_end is True
    assert result.stop_reason == ""
    assert result.errors == []

    # 楼中楼：2 + 25 + 0 条，共 4 页
    assert result.reply_pages == 4
    assert result.reply_comments == 27
    assert len(result.comments) == 31
    assert len(result.accounts) == 31

    # 调用序列：2 次主评论 + 4 次楼中楼（未重复请求 view，因已传 aid）
    assert len(client.calls) == 6
    assert client.calls[0]["url"].endswith("/x/v2/reply/main")
    assert client.calls[0]["params"]["oid"] == AID
    assert client.calls[0]["params"]["pagination_str"] == '{"offset":""}'
    assert (
        client.calls[1]["params"]["pagination_str"]
        == '{"offset":"{\\"offset\\":\\"FAKE-OFFSET-2\\"}"}'
    )
    reply_calls = [c for c in client.calls if c["url"].endswith("/x/v2/reply/reply")]
    assert [c["params"]["root"] for c in reply_calls] == [
        "300000001",
        "300000002",
        "300000002",
        "300000005",
    ]
    assert [c["params"]["pn"] for c in reply_calls] == [1, 1, 2, 1]

    assert labels == [
        "main p1: 3",
        "main p2: 1",
        "reply 300000001 p1: 2",
        "reply 300000002 p1: 20",
        "reply 300000002 p2: 5",
        "reply 300000005 p1: 0",
    ]

    # 完成后游标：主评论完成、楼中楼根评论全部移除，采样计数完整
    assert result.cursor == {
        "main_done": True,
        "main_offset": "",
        "main_pages_total": 2,
        "main_comments_total": 4,
        "reply_comments_total": 27,
        "empty_streak": 0,
        "roots": [],
    }
    assert result.mode == 3
    assert result.sampling()["mode"] == 3


# ---------- collect_video：停止条件 ----------


def test_collect_video_max_main_pages() -> None:
    # 每次都返回同一非末页 → 命中页数上限
    loop_page = make_main_payload(
        [make_root_reply(300100001, "3001", "循环测试评论")],
        is_end=False,
        next_offset="LOOP",
    )
    client = FakeClient(default=loop_page)

    result = collect_video(client, BVID, aid=AID, max_main_pages=3, include_replies=False, sleep=0)

    assert result.main_pages == 3
    assert result.main_comments == 3
    assert result.stop_reason == "page_limit"
    assert result.reached_end is False
    assert len(client.calls) == 3


def test_collect_video_max_reply_pages() -> None:
    # 主评论一页到 is_end；楼中楼永远有下一页 → 命中每条主评论的页数上限
    main_page = make_main_payload(
        [make_root_reply(300000005, "2005", "楼中楼上限测试", rcount=999)],
        is_end=True,
    )
    client = FakeClient([main_page], default=make_sub_payload(300000005, 20, 9999))

    result = collect_video(client, BVID, aid=AID, max_reply_pages=2, sleep=0)

    assert result.reached_end is True
    assert result.reply_pages == 2
    assert result.reply_comments == 40
    assert result.stop_reason == ""
    assert len(client.calls) == 3


def test_collect_video_stops_on_empty_main_page() -> None:
    # 空页且未标记 is_end → 停止且不再请求下一页
    empty_page = make_main_payload([], is_end=False, next_offset="SHOULD-NOT-USE")
    client = FakeClient([empty_page])

    result = collect_video(client, BVID, aid=AID, sleep=0, include_replies=False)

    assert result.main_pages == 1
    assert result.main_comments == 0
    assert result.reached_end is False
    assert result.stop_reason == ""
    assert len(client.calls) == 1


def test_collect_video_without_replies() -> None:
    client = FakeClient(
        [
            load_fixture("main_page_1.json"),
            load_fixture("main_page_2.json"),
        ]
    )

    result = collect_video(client, BVID, aid=AID, sleep=0, include_replies=False)

    assert result.main_pages == 2
    assert result.main_comments == 4
    assert result.reply_pages == 0
    assert result.reply_comments == 0
    assert all("/x/v2/reply/reply" not in c["url"] for c in client.calls)


# ---------- collect_video：采样上限（主评论条数 / 连续空评论 / 总回复数） ----------


def test_collect_video_max_main_comments_truncates_pages() -> None:
    """主评论条数上限：3 页各 20 条，只取前 40 条，第 3 页不再请求。"""
    pages = []
    for i in range(3):
        replies = [
            make_root_reply(300700000 + i * 20 + j, "3501", f"评论 p{i}-{j}")
            for j in range(20)
        ]
        pages.append(
            make_main_payload(
                replies,
                is_end=(i == 2),
                next_offset=None if i == 2 else f"OFFSET-{i + 2}",
            )
        )
    client = FakeClient(pages)

    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_main_comments=40,
    )

    # 第 3 页数据未请求：前 2 页累计 40 条即触发上限
    assert len(client.calls) == 2
    assert result.main_pages == 2
    assert result.main_comments == 40
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert len(result.comments) == 40
    assert result.cursor["main_done"] is True
    assert result.cursor["main_comments_total"] == 40
    assert result.cursor["main_pages_total"] == 2


def test_collect_video_max_main_comments_truncates_mid_page() -> None:
    """条数上限落在页中间：只保留剩余条数，账号同步裁剪。"""
    replies = [
        make_root_reply(300800000 + j, str(3601 + j), f"评论 {j}")
        for j in range(20)
    ]
    page = make_main_payload(replies, is_end=False, next_offset="OFFSET-2")
    client = FakeClient([page])

    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_main_comments=5,
    )

    assert result.main_comments == 5
    assert [c.text for c in result.comments] == [f"评论 {j}" for j in range(5)]
    # 账号只保留被计入评论的 uid
    assert set(result.accounts) == {3601 + j for j in range(5)}
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert result.cursor["main_comments_total"] == 5


def test_collect_video_stops_on_consecutive_empty_roots() -> None:
    """连续无回复主评论达到阈值：停止请求后续主评论页，已登记楼中楼仍处理。

    第 1 页：1 条带回复 + 5 条无回复（streak=5）；
    第 2 页：5 条无回复（streak 达到 10 → 触发提前停止，整页保留）；
    第 3 页不应请求；带回复评论的楼中楼仍翻完。
    """
    root_with_replies = 300900000
    page1 = make_main_payload(
        [make_root_reply(root_with_replies, "3701", "有回复评论", rcount=20)]
        + [
            make_root_reply(300900100 + j, "3702", f"无回复 {j}")
            for j in range(5)
        ],
        is_end=False,
        next_offset="OFFSET-2",
    )
    page2 = make_main_payload(
        [
            make_root_reply(300900200 + j, "3703", f"第二页无回复 {j}")
            for j in range(5)
        ],
        is_end=False,
        next_offset="OFFSET-3",
    )
    reply_p1 = make_sub_payload(root_with_replies, 20, 20)

    client = FakeClient([page1, page2, reply_p1])
    checkpoints: list[dict] = []

    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        max_consecutive_empty_roots=10,
        checkpoint=checkpoints.append,
    )

    # 只请求了 2 页主评论（第 3 页不再请求）+ 1 页楼中楼
    main_calls = [c for c in client.calls if c["url"].endswith("/x/v2/reply/main")]
    reply_calls = [c for c in client.calls if c["url"].endswith("/x/v2/reply/reply")]
    assert len(main_calls) == 2
    assert len(reply_calls) == 1
    assert result.main_pages == 2
    assert result.main_comments == 11
    assert result.reply_pages == 1
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    # 连续无回复计数持久化：第 1 页结尾 5，第 2 页累计到 10
    assert checkpoints[0]["empty_streak"] == 5
    assert result.cursor["empty_streak"] == 10
    assert result.cursor["main_done"] is True
    assert result.cursor["roots"] == []


def test_collect_video_max_reply_pages_per_root_ten() -> None:
    """每条主评论楼中楼最多 10 页：达到页数上限后根评论完成。"""
    main_page = make_main_payload(
        [make_root_reply(301000001, "3801", "十条楼中楼", rcount=999)],
        is_end=True,
    )
    client = FakeClient(
        [main_page], default=make_sub_payload(301000001, 20, 9999)
    )

    result = collect_video(
        client, BVID, aid=AID, sleep=0, max_reply_pages=10
    )

    reply_calls = [c for c in client.calls if c["url"].endswith("/x/v2/reply/reply")]
    assert len(reply_calls) == 10
    assert [c["params"]["pn"] for c in reply_calls] == list(range(1, 11))
    assert result.reply_pages == 10
    assert result.reply_comments == 200
    assert result.reached_end is True
    assert result.stop_reason == ""
    assert result.cursor["roots"] == []
    assert result.cursor["reply_comments_total"] == 200


def test_collect_video_max_total_replies_clears_remaining_roots() -> None:
    """单视频总回复上限：达到后清空剩余 roots，本轮结束不再请求。"""
    root_a = 301100001
    root_b = 301100002
    main_page = make_main_payload(
        [
            make_root_reply(root_a, "3901", "评论甲", rcount=999),
            make_root_reply(root_b, "3902", "评论乙", rcount=999),
        ],
        is_end=True,
    )
    client = FakeClient(
        [main_page],
        default=make_sub_payload(root_a, 20, 9999),
    )

    result = collect_video(
        client, BVID, aid=AID, sleep=0, max_total_replies=30
    )

    # 根 A 翻 2 页累计 40 条（>= 30）后触发上限，根 B 从未请求
    reply_calls = [c for c in client.calls if c["url"].endswith("/x/v2/reply/reply")]
    assert [c["params"]["root"] for c in reply_calls] == [str(root_a), str(root_a)]
    assert result.reply_pages == 2
    assert result.reply_comments == 40
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert result.cursor["reply_comments_total"] == 40
    assert result.cursor["main_done"] is True
    assert result.cursor["roots"] == []


def test_sample_counts_resume_from_cursor_without_double_counting() -> None:
    """续跑：主评论条数 / 楼中楼回复总数 / 连续空评论计数均从游标恢复。"""
    # 主评论条数：游标已计入 30 条，上限 40 → 本页 20 条只保留 10 条
    replies = [
        make_root_reply(301200000 + j, "4001", f"续跑评论 {j}") for j in range(20)
    ]
    page = make_main_payload(replies, is_end=False, next_offset="OFFSET-X")
    cursor = {
        "main_done": False,
        "main_offset": "OFFSET-X",
        "main_pages_total": 2,
        "main_comments_total": 30,
        "reply_comments_total": 0,
        "empty_streak": 0,
        "roots": [],
    }
    client = FakeClient([page])
    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_main_comments=40,
        cursor=cursor,
    )

    assert result.main_comments == 10
    assert len(result.comments) == 10
    assert result.cursor["main_comments_total"] == 40
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert len(client.calls) == 1


def test_reply_total_and_empty_streak_resume_from_cursor() -> None:
    """续跑：楼中楼总回复数与连续空评论计数从游标恢复，不重复计数。"""
    # 楼中楼总数：游标已计入 1990，上限 2000 → 本页 20 条计入后触发清空
    # （游标 main_done=True，主评论零请求，因此不入队主评论响应）
    root_rpid = 301300001
    reply_p1 = make_sub_payload(root_rpid, 20, 999)
    cursor = {
        "main_done": True,
        "main_offset": "",
        "main_pages_total": 1,
        "main_comments_total": 1,
        "reply_comments_total": 1990,
        "empty_streak": 0,
        "roots": [
            {"rpid": str(root_rpid), "next_pn": 1, "count": 999, "pages_done": 0}
        ],
    }
    client = FakeClient([reply_p1])
    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        max_total_replies=2000,
        cursor=cursor,
    )

    assert result.reply_comments == 20
    assert result.cursor["reply_comments_total"] == 2010
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert result.cursor["roots"] == []
    assert len(client.calls) == 1

    # 连续空评论：游标已有 streak=8，阈值 10 → 本页 2 条无回复即触发停止
    page = make_main_payload(
        [
            make_root_reply(301300100, "4102", "空评论一"),
            make_root_reply(301300101, "4103", "空评论二"),
        ],
        is_end=False,
        next_offset="OFFSET-Y",
    )
    cursor2 = {
        "main_done": False,
        "main_offset": "OFFSET-Y",
        "main_pages_total": 3,
        "main_comments_total": 20,
        "reply_comments_total": 0,
        "empty_streak": 8,
        "roots": [],
    }
    client2 = FakeClient([page])
    result2 = collect_video(
        client2,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_consecutive_empty_roots=10,
        cursor=cursor2,
    )

    assert result2.main_comments == 2
    assert result2.cursor["empty_streak"] == 10
    assert result2.stop_reason == "sample_limit"
    assert result2.reached_end is True
    assert len(client2.calls) == 1  # 不再请求后续页


def test_legacy_cursor_missing_count_fields_padded_to_zero() -> None:
    """旧游标缺新计数字段：补 0 继续采集，不回退、不重复计数。"""
    page = make_main_payload(
        [make_root_reply(301400001, "4201", "旧游标续跑")],
        is_end=True,
    )
    legacy_cursor = {
        "main_done": False,
        "main_offset": "",
        "main_pages_total": 2,
        "roots": [],
    }
    client = FakeClient([page])

    result = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        cursor=legacy_cursor,
        max_main_comments=40,
    )

    # 旧游标从 0 开始累计本次抓到的 1 条主评论（该评论无回复，streak 同步 +1）
    assert result.main_pages == 1
    assert result.main_comments == 1
    assert result.cursor["main_comments_total"] == 1
    assert result.cursor["reply_comments_total"] == 0
    assert result.cursor["empty_streak"] == 1
    assert result.reached_end is True


# ---------- collect_video：风控 ----------


def test_collect_video_risk_control_keeps_partial() -> None:
    client = FakeClient(
        [
            load_fixture("main_page_1.json"),
            BiliRiskControl(-412, "请求被风控拦截"),
        ]
    )

    result = collect_video(client, BVID, aid=AID, sleep=0)

    assert result.stop_reason == "risk_control:-412"
    assert result.main_pages == 1
    assert result.main_comments == 3
    assert result.reached_end is False
    assert any("-412" in e for e in result.errors)
    # 不继续翻页，也不进入楼中楼（第 1 页存在 rcount>0 的根评论）
    assert len(client.calls) == 2


def test_collect_video_risk_control_on_resolve() -> None:
    client = FakeClient([BiliRiskControl(-352, "请求被风控拦截")])

    result = collect_video(client, BVID, sleep=0)

    assert result.stop_reason == "risk_control:-352"
    assert result.aid == 0
    assert result.main_pages == 0
    assert any("-352" in e for e in result.errors)


# ---------- collect_video：BV 解析失败 ----------


def test_collect_video_bv_resolve_failure_raises() -> None:
    # 业务 code 非 0：resolve_aid 抛出 BiliError 且不被 collect_video 吞掉
    client = FakeClient([{"code": -400, "message": "请求错误", "data": {}}])
    with pytest.raises(BiliError):
        collect_video(client, BVID, sleep=0)


def test_collect_video_bv_resolve_missing_aid_raises() -> None:
    client = FakeClient([{"code": 0, "message": "0", "data": {"bvid": BVID}}])
    with pytest.raises(BiliError):
        collect_video(client, BVID, sleep=0)


# ---------- collect_video：其他错误 ----------


def test_collect_video_error_keeps_partial() -> None:
    client = FakeClient(
        [
            load_fixture("main_page_1.json"),
            BiliError("bili api error: code=-509, message=请求异常"),
        ]
    )

    result = collect_video(client, BVID, aid=AID, sleep=0)

    assert result.stop_reason == "error"
    assert result.main_pages == 1
    assert result.main_comments == 3
    assert result.reached_end is False
    assert result.errors and "code=-509" in result.errors[0]
    assert len(client.calls) == 2


def test_collect_video_error_during_replies_keeps_partial() -> None:
    client = FakeClient(
        [
            load_fixture("main_page_2.json"),  # 单页主评论，直接 is_end
            make_sub_payload(300000005, 20, 40),  # 楼中楼第 1 页，还差 20 条
            BiliError("bili api error: code=-509, message=请求异常"),
        ]
    )

    result = collect_video(client, BVID, aid=AID, sleep=0)

    assert result.reached_end is False  # 楼中楼未翻完：游标保留，待续跑
    assert result.main_pages == 1
    assert result.reply_pages == 1
    assert result.reply_comments == 20
    assert result.stop_reason == "error"
    assert len(result.errors) == 1
    # 游标保留楼中楼进度：根评论 300000005 已翻 1 页，下次从 pn=2 继续
    assert result.cursor["main_done"] is True
    assert result.cursor["roots"] == [
        {"rpid": "300000005", "next_pn": 2, "count": 40, "pages_done": 1}
    ]
