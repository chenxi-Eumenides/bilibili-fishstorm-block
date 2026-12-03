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

    # 完成后游标：主评论完成、楼中楼根评论全部移除
    assert result.cursor == {
        "main_done": True,
        "main_offset": "",
        "main_pages_total": 2,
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
