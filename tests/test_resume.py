"""断点续跑测试：游标语义、checkpoint 行为、损坏游标回退。

全部使用假 client（FakeClient，复用 test_collector 的构造工具），不发真实网络请求。
"""

from __future__ import annotations

import pytest
from test_collector import (
    AID,
    BVID,
    FakeClient,
    make_main_payload,
    make_root_reply,
    make_sub_payload,
)

from biliblock.collector import collect_video

# ---------- 主评论续跑：checkpoint 崩溃后从保存的游标继续 ----------


def test_resume_main_pages_after_checkpoint_crash() -> None:
    page1 = make_main_payload(
        [make_root_reply(300100001, "3001", "第一页评论")],
        is_end=False,
        next_offset="OFFSET-2",
    )
    page2 = make_main_payload(
        [make_root_reply(300100002, "3002", "第二页评论")],
        is_end=False,
        next_offset="OFFSET-3",
    )
    page3 = make_main_payload(
        [make_root_reply(300100003, "3003", "第三页评论")],
        is_end=True,
    )

    checkpoints: list[dict] = []

    def crashing_checkpoint(snapshot: dict) -> None:
        checkpoints.append(snapshot)
        if len(checkpoints) >= 2:
            raise RuntimeError("模拟进程崩溃")

    # 第一次运行：抓完第 1、2 页后在 checkpoint 处崩溃
    client1 = FakeClient([page1, page2])
    with pytest.raises(RuntimeError):
        collect_video(
            client1,
            BVID,
            aid=AID,
            sleep=0,
            include_replies=False,
            checkpoint=crashing_checkpoint,
        )
    assert len(checkpoints) == 2  # 第 1、2 页各保存一次

    saved = checkpoints[1]
    assert saved["main_done"] is False
    assert saved["main_offset"] == "OFFSET-3"
    assert saved["main_pages_total"] == 2

    # 续跑：只抓第 3 页，不重抓第 1、2 页；本次 comments 只含新页
    client2 = FakeClient([page3])
    result = collect_video(
        client2, BVID, aid=AID, sleep=0, include_replies=False, cursor=dict(saved)
    )

    assert result.main_pages == 1
    assert result.main_comments == 1
    assert [c.text for c in result.comments] == ["第三页评论"]
    assert result.reached_end is True
    assert result.stop_reason == ""
    assert len(client2.calls) == 1
    assert client2.calls[0]["params"]["pagination_str"] == '{"offset":"OFFSET-3"}'
    assert result.cursor["main_done"] is True
    assert result.cursor["main_offset"] == ""
    assert result.cursor["main_pages_total"] == 3


# ---------- 楼中楼续跑：从 next_pn 继续 ----------


def test_resume_reply_pages_from_next_pn() -> None:
    root_rpid = 300200001
    main_page = make_main_payload(
        [make_root_reply(root_rpid, "3101", "带楼中楼的评论", rcount=40)],
        is_end=True,
    )
    reply_p1 = make_sub_payload(root_rpid, 20, 40, start=0)
    reply_p2 = make_sub_payload(root_rpid, 20, 40, start=20)

    checkpoints: list[dict] = []

    def crashing_checkpoint(snapshot: dict) -> None:
        checkpoints.append(snapshot)
        if len(checkpoints) >= 2:
            raise RuntimeError("模拟进程崩溃")

    # 第一次运行：主评论完成 + 楼中楼第 1 页后在 checkpoint 处崩溃
    client1 = FakeClient([main_page, reply_p1])
    with pytest.raises(RuntimeError):
        collect_video(client1, BVID, aid=AID, sleep=0, checkpoint=crashing_checkpoint)

    saved = checkpoints[1]
    assert saved["main_done"] is True
    assert saved["main_offset"] == ""
    assert saved["roots"] == [
        {"rpid": str(root_rpid), "next_pn": 2, "count": 40, "pages_done": 1}
    ]

    # 续跑：楼中楼直接从 pn=2 继续，主评论零请求
    client2 = FakeClient([reply_p2])
    result = collect_video(client2, BVID, aid=AID, sleep=0, cursor=dict(saved))

    assert result.main_pages == 0
    assert result.reply_pages == 1
    assert result.reply_comments == 20
    assert result.reached_end is True
    assert result.stop_reason == ""
    assert len(client2.calls) == 1
    assert client2.calls[0]["params"]["root"] == str(root_rpid)
    assert client2.calls[0]["params"]["pn"] == 2
    assert result.cursor["roots"] == []


# ---------- 全部完成后再次调用：零请求 ----------


def test_completed_cursor_returns_without_requests() -> None:
    root_rpid = 300300001
    main_page = make_main_payload(
        [make_root_reply(root_rpid, "3201", "唯一评论", rcount=20)],
        is_end=True,
    )
    reply_p1 = make_sub_payload(root_rpid, 20, 20, start=0)

    client1 = FakeClient([main_page, reply_p1])
    first = collect_video(client1, BVID, aid=AID, sleep=0)
    assert first.reached_end is True

    # 用最终游标再次采集：不发起任何请求
    client2 = FakeClient([])
    second = collect_video(client2, BVID, aid=AID, sleep=0, cursor=dict(first.cursor))

    assert second.reached_end is True
    assert second.comments == []
    assert second.main_pages == 0
    assert second.reply_pages == 0
    assert len(client2.calls) == 0
    assert second.stop_reason == ""


# ---------- 损坏游标：安全回退为新建游标 ----------


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "not-a-dict",
        ["也是", "列表"],
        {"main_done": "yes", "main_offset": "", "main_pages_total": 1, "roots": []},
        {"main_done": False, "main_offset": 123, "main_pages_total": 1, "roots": []},
        {"main_done": False, "main_offset": "", "main_pages_total": "1", "roots": []},
        {"main_done": False, "main_offset": "", "main_pages_total": 1, "roots": "x"},
        {
            "main_done": False,
            "main_offset": "",
            "main_pages_total": 1,
            "roots": [{"rpid": 123, "next_pn": 1, "count": 1, "pages_done": 0}],
        },
    ],
)
def test_corrupted_cursor_falls_back_to_fresh(bad_cursor: object) -> None:
    main_page = make_main_payload(
        [make_root_reply(300400001, "3301", "首屏评论")],
        is_end=True,
    )
    client = FakeClient([main_page])

    result = collect_video(
        client, BVID, aid=AID, sleep=0, include_replies=False, cursor=bad_cursor  # type: ignore[arg-type]
    )

    # 回退为新建游标：从第 1 页（offset=""）开始抓
    assert len(client.calls) == 1
    assert client.calls[0]["params"]["pagination_str"] == '{"offset":""}'
    assert result.main_pages == 1
    assert result.reached_end is True
    assert result.cursor["main_pages_total"] == 1


# ---------- 历史游标中重复 rpid：去重合并，取较大 next_pn ----------


def test_resume_dedupes_roots_by_rpid() -> None:
    root_rpid = 300600001
    cursor = {
        "main_done": True,
        "main_offset": "",
        "main_pages_total": 2,
        "roots": [
            {"rpid": str(root_rpid), "next_pn": 3, "count": 60, "pages_done": 2},
            {"rpid": str(root_rpid), "next_pn": 2, "count": 60, "pages_done": 1},
        ],
    }
    reply_p3 = make_sub_payload(root_rpid, 20, 60, start=40)

    client = FakeClient([reply_p3])
    result = collect_video(client, BVID, aid=AID, sleep=0, cursor=cursor)

    # 去重后从较大的 next_pn=3 继续，不重抓第 1、2 页
    assert client.calls[0]["params"]["pn"] == 3
    assert result.reply_pages == 1
    assert result.reply_comments == 20
    assert result.reached_end is True
    assert result.cursor["roots"] == []


# ---------- checkpoint 行为：每页一次、深拷贝快照 ----------


def test_checkpoint_called_once_per_page() -> None:
    root_a = 300500001
    root_b = 300500002
    responses = [
        make_main_payload(
            [
                make_root_reply(root_a, "3401", "评论甲", rcount=20),
                make_root_reply(root_b, "3402", "评论乙", rcount=20),
            ],
            is_end=True,
        ),
        make_sub_payload(root_a, 20, 20),
        make_sub_payload(root_b, 20, 20),
    ]
    checkpoints: list[dict] = []
    client = FakeClient(responses)

    result = collect_video(client, BVID, aid=AID, sleep=0, checkpoint=checkpoints.append)

    # 1 页主评论 + 2 页楼中楼 = 3 次检查点
    assert len(checkpoints) == 3
    assert result.main_pages == 1
    assert result.reply_pages == 2
    # 检查点是深拷贝：最终游标变化不影响已保存的快照
    assert len(checkpoints[0]["roots"]) == 2
    assert all(r["pages_done"] == 0 for r in checkpoints[0]["roots"])
    # 第 2 次检查点：根评论 A 已翻完移除，只剩 B
    assert [r["rpid"] for r in checkpoints[1]["roots"]] == [str(root_b)]
    # 最后一次检查点：全部完成
    assert checkpoints[-1]["main_done"] is True
    assert checkpoints[-1]["roots"] == []
    assert result.cursor["roots"] == []


def test_max_total_main_pages_marks_sample_complete() -> None:
    """累计页上限达到后不再请求主评论，视为采样完成。"""
    page1 = make_main_payload(
        [make_root_reply(300100001, "3001", "第一页评论")],
        is_end=False,
        next_offset="OFFSET-2",
    )
    client = FakeClient([page1])

    collection = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_total_main_pages=1,
    )

    assert len(client.calls) == 1
    assert collection.stop_reason == "sample_limit"
    assert collection.reached_end is True
    assert collection.cursor["main_done"] is True
    assert collection.cursor["main_pages_total"] == 1


def test_max_total_main_pages_already_reached_returns_without_request() -> None:
    cursor = {
        "main_done": False,
        "main_offset": "OFFSET-2",
        "main_pages_total": 1,
        "roots": [],
    }
    client = FakeClient([])

    collection = collect_video(
        client,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        cursor=cursor,
        max_total_main_pages=1,
    )

    assert client.calls == []
    assert collection.reached_end is True
    assert collection.stop_reason == "sample_limit"


# ---------- 采样计数跨运行累计：崩溃后续跑不重复计数 ----------


def test_empty_streak_persists_across_crash() -> None:
    """连续无回复计数跨运行累计：崩溃点之后继续累加并触发提前停止。"""
    page1 = make_main_payload(
        [
            make_root_reply(301500000 + j, "4301", f"第一页无回复 {j}")
            for j in range(5)
        ],
        is_end=False,
        next_offset="OFFSET-2",
    )
    page2 = make_main_payload(
        [
            make_root_reply(301500100 + j, "4302", f"第二页无回复 {j}")
            for j in range(5)
        ],
        is_end=False,
        next_offset="OFFSET-3",
    )

    checkpoints: list[dict] = []

    def crashing_checkpoint(snapshot: dict) -> None:
        checkpoints.append(snapshot)
        raise RuntimeError("模拟进程崩溃")

    # 第 1 次运行：抓完第 1 页（5 条无回复，streak=5）后在 checkpoint 崩溃
    client1 = FakeClient([page1])
    with pytest.raises(RuntimeError):
        collect_video(
            client1,
            BVID,
            aid=AID,
            sleep=0,
            include_replies=False,
            checkpoint=crashing_checkpoint,
        )

    saved = checkpoints[0]
    assert saved["empty_streak"] == 5
    assert saved["main_comments_total"] == 5
    assert saved["reply_comments_total"] == 0

    # 第 2 次运行：阈值 10 → 第 2 页 5 条无回复后 streak 达到 10，提前停止
    client2 = FakeClient([page2])
    result = collect_video(
        client2,
        BVID,
        aid=AID,
        sleep=0,
        include_replies=False,
        max_consecutive_empty_roots=10,
        cursor=dict(saved),
    )

    assert result.main_comments == 5  # 只计入本次新抓的 5 条
    assert result.cursor["main_comments_total"] == 10
    assert result.cursor["empty_streak"] == 10
    assert result.stop_reason == "sample_limit"
    assert result.reached_end is True
    assert len(client2.calls) == 1  # 第 3 页不再请求


def test_resume_count_fields_invalid_values_padded_to_zero() -> None:
    """续跑游标的计数字段类型不对：仅该字段补 0，其余翻页进度保留。"""
    root_rpid = 301600001
    cursor = {
        "main_done": True,
        "main_offset": "",
        "main_pages_total": 2,
        "main_comments_total": "坏数据",
        "reply_comments_total": None,
        "empty_streak": -3,
        "roots": [
            {"rpid": str(root_rpid), "next_pn": 2, "count": 40, "pages_done": 1}
        ],
    }
    reply_p2 = make_sub_payload(root_rpid, 20, 40, start=20)

    client = FakeClient([reply_p2])
    result = collect_video(client, BVID, aid=AID, sleep=0, cursor=cursor)

    # 翻页进度不受影响：从 next_pn=2 继续；坏计数字段补 0 后只累计本次
    assert client.calls[0]["params"]["pn"] == 2
    assert result.reply_pages == 1
    assert result.reply_comments == 20
    assert result.cursor["main_comments_total"] == 0
    assert result.cursor["reply_comments_total"] == 20
    assert result.cursor["empty_streak"] == 0
    assert result.reached_end is True
