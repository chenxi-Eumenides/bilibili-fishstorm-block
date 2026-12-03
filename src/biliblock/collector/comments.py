"""评论采集：主评论分页（reply/main）与楼中楼分页（reply/reply）。

两个接口匿名即可翻页：不需要 Cookie，也不需要 WBI 签名。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

from ..domain import AccountRecord, CommentRecord, ReplyPage, VideoCollection
from ..protocols import JsonClient
from ..scoring import norm_level, norm_uid
from .client import BiliError, BiliRiskControl

_MAIN_URL = "https://api.bilibili.com/x/v2/reply/main"
_REPLY_URL = "https://api.bilibili.com/x/v2/reply/reply"
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"

# 楼中楼每页条数（与官方默认一致）
_REPLY_PS = 20


def _as_int(value: object) -> int | None:
    """安全转 int：非数值（含 bool、None、字符串）返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def resolve_aid(client: JsonClient, bvid: str) -> int:
    """BV 号转 av 号（oid）。解析失败抛 BiliError。"""
    payload = client.get_json(_VIEW_URL, {"bvid": bvid})
    data = payload.get("data") or {}
    aid = data.get("aid") if isinstance(data, dict) else None
    if not isinstance(aid, int) or isinstance(aid, bool) or aid <= 0:
        raise BiliError(f"cannot resolve aid from view api for {bvid}")
    return aid


def _parse_reply(
    reply: dict,
    bvid: str,
    *,
    is_root: bool,
    root_rpid: str | None,
) -> tuple[CommentRecord | None, AccountRecord | None]:
    """把单条 reply JSON 解析为 (评论, 账号)。

    member.mid 非法（缺失或被遮蔽）时无法定位账号，跳过该条，返回 (None, None)。
    """
    rpid = reply.get("rpid")
    if rpid is None:
        return None, None
    member = reply.get("member") or {}
    uid, _masked = norm_uid(member.get("mid"))
    if uid is None:
        return None, None
    content = reply.get("content") or {}
    level_info = member.get("level_info") or {}
    account = AccountRecord(
        uid=uid,
        name=member.get("uname"),
        level=norm_level(level_info.get("current_level")),
        signature=member.get("sign"),
    )
    # reply_count 只对主评论有意义；楼中楼不填
    comment = CommentRecord(
        comment_id=str(rpid),
        uid=uid,
        bvid=bvid,
        text=str(content.get("message", "")),
        root_rpid=root_rpid,
        created_at=_as_int(reply.get("ctime")),
        is_root=is_root,
        reply_count=_as_int(reply.get("rcount")) if is_root else None,
    )
    return comment, account


def parse_main_page(payload: dict, bvid: str) -> ReplyPage:
    """解析 reply/main 的一页主评论。"""
    page = ReplyPage()
    data = payload.get("data") or {}
    for reply in data.get("replies") or []:
        comment, account = _parse_reply(reply, bvid, is_root=True, root_rpid=None)
        if comment is not None and account is not None:
            page.comments.append(comment)
            page.accounts[account.uid] = account
    cursor = data.get("cursor") or {}
    page.is_end = bool(cursor.get("is_end"))
    pagination_reply = cursor.get("pagination_reply") or {}
    next_offset = pagination_reply.get("next_offset")
    page.next_offset = str(next_offset) if next_offset else None
    page.all_count = _as_int(cursor.get("all_count"))
    return page


def parse_reply_page(payload: dict, bvid: str, root_rpid: str) -> ReplyPage:
    """解析 reply/reply 的一页楼中楼（pn 分页；is_end 仅表示本页为空）。"""
    page = ReplyPage()
    data = payload.get("data") or {}
    for reply in data.get("replies") or []:
        comment, account = _parse_reply(reply, bvid, is_root=False, root_rpid=root_rpid)
        if comment is not None and account is not None:
            page.comments.append(comment)
            page.accounts[account.uid] = account
    page_info = data.get("page") or {}
    page.all_count = _as_int(page_info.get("count"))
    page.next_offset = None
    page.is_end = not page.comments
    return page


def fetch_main_page(
    client: JsonClient,
    *,
    aid: int,
    bvid: str,
    offset: str = "",
    mode: int = 3,
) -> ReplyPage:
    """请求主评论一页。首屏 offset=""，后续传上一页的 next_offset。"""
    pagination_str = json.dumps({"offset": offset}, separators=(",", ":"))
    payload = client.get_json(
        _MAIN_URL,
        {"oid": aid, "type": 1, "mode": mode, "pagination_str": pagination_str},
    )
    return parse_main_page(payload, bvid)


def fetch_reply_page(
    client: JsonClient,
    *,
    aid: int,
    bvid: str,
    root_rpid: str,
    pn: int,
    ps: int = _REPLY_PS,
) -> ReplyPage:
    """请求某条主评论的楼中楼一页；返回空页表示已取完。"""
    payload = client.get_json(
        _REPLY_URL,
        {"oid": aid, "type": 1, "root": root_rpid, "pn": pn, "ps": ps, "sort": 1},
    )
    return parse_reply_page(payload, bvid, root_rpid)


def collect_video(
    client: JsonClient,
    bvid: str,
    *,
    aid: int | None = None,
    max_main_pages: int = 40,
    max_reply_pages: int = 40,
    sleep: float = 1.5,
    include_replies: bool = True,
    mode: int = 3,
    progress: Callable[[str], None] | None = None,
) -> VideoCollection:
    """采集一个视频的主评论与楼中楼。

    行为约定：
    - 命中风控（-352/-412/-799）：立即停止整个采集（含楼中楼），
      stop_reason=f"risk_control:{code}"，返回已采集部分；
    - 其他 BiliError：记录到 errors 后停止当前视频，stop_reason="error"，
      保留已采集部分（不吞掉 KeyboardInterrupt）；
    - BV 解析失败：resolve_aid 抛出的 BiliError 直接向上传播，由调用方处理；
    - 主评论按 is_end / 无 next_offset / 空页 / max_main_pages 停止；
    - 楼中楼按空页 / 取满 page.count / max_reply_pages（每条主评论各自计）停止；
    - 页间 time.sleep(sleep)，页数与条数累计进 VideoCollection。
    """
    collection = VideoCollection(bvid=bvid, aid=aid or 0)

    def notify(label: str) -> None:
        if progress is not None:
            progress(label)

    # ---- 解析 aid：风控在此阶段命中按风控处理，其余解析错误直接抛出 ----
    if aid is None:
        try:
            aid = resolve_aid(client, bvid)
        except BiliRiskControl as exc:
            collection.errors.append(f"resolve bvid: code={exc.code}, message={exc.message}")
            collection.stop_reason = f"risk_control:{exc.code}"
            return collection
        collection.aid = aid

    # 待翻楼中楼的根评论 (rpid, reply_count)
    roots: list[tuple[str, int]] = []
    try:
        # ---- 主评论分页 ----
        offset = ""
        while True:
            if collection.main_pages >= max_main_pages:
                collection.stop_reason = "page_limit"
                break
            page = fetch_main_page(client, aid=aid, bvid=bvid, offset=offset, mode=mode)
            collection.add_page(page)
            collection.main_pages += 1
            collection.main_comments += len(page.comments)
            collection.reached_end = page.is_end
            notify(f"main p{collection.main_pages}: {len(page.comments)}")
            roots.extend(
                (c.comment_id, c.reply_count or 0)
                for c in page.comments
                if c.is_root and (c.reply_count or 0) > 0
            )
            # 结束条件：is_end / 无 next_offset / 空页
            if page.is_end or page.next_offset is None or not page.comments:
                break
            offset = page.next_offset
            if sleep > 0:
                time.sleep(sleep)

        # ---- 楼中楼分页（风控/错误中断主评论时不执行到这里）----
        if include_replies:
            for root_rpid, _reply_count in roots:
                for pn in range(1, max_reply_pages + 1):
                    page = fetch_reply_page(client, aid=aid, bvid=bvid, root_rpid=root_rpid, pn=pn)
                    collection.add_page(page)
                    collection.reply_pages += 1
                    collection.reply_comments += len(page.comments)
                    notify(f"reply {root_rpid} p{pn}: {len(page.comments)}")
                    # 空页，或已取满 page.count 条，即停止当前楼中楼
                    if not page.comments or (
                        page.all_count is not None and pn * _REPLY_PS >= page.all_count
                    ):
                        break
                    if sleep > 0:
                        time.sleep(sleep)
    except BiliRiskControl as exc:
        collection.errors.append(f"risk control: code={exc.code}, message={exc.message}")
        collection.stop_reason = f"risk_control:{exc.code}"
    except BiliError as exc:
        collection.errors.append(str(exc))
        collection.stop_reason = "error"
    return collection
