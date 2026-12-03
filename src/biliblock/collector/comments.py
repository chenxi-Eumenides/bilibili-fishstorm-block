"""评论采集：主评论分页（reply/main）与楼中楼分页（reply/reply）。

两个接口匿名即可翻页：不需要 Cookie，也不需要 WBI 签名。

断点续跑：collect_video 支持传入/产出 cursor 游标，记录主评论与楼中楼的翻页进度，
由调用方（如数据库 video_runs.cursor_json）跨运行持久化，实现「次日继续」。
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable

from ..domain import AccountRecord, CommentRecord, ReplyPage, VideoCollection
from ..protocols import JsonClient
from ..scoring import norm_level, norm_uid
from .bv import bvid_to_aid
from .client import BiliError, BiliRiskControl

_MAIN_URL = "https://api.bilibili.com/x/v2/reply/main"
_REPLY_URL = "https://api.bilibili.com/x/v2/reply/reply"
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"

# 楼中楼每页条数（与官方默认一致）
_REPLY_PS = 20


class _CheckpointError(Exception):
    """内部哨兵：包装 checkpoint 回调抛出的 BiliError，避免被采集错误处理吞掉。"""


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
    """BV 号转 av 号（oid）。

    优先用纯算法转换：机房 IP 访问 view 接口常被 412 拦截，而评论接口正常；
    非标准 BV 号才回退到 view 接口。解析失败抛 BiliError。
    """
    try:
        return bvid_to_aid(bvid)
    except ValueError:
        pass
    payload = client.get_json(_VIEW_URL, {"bvid": bvid})
    data = payload.get("data") or {}
    aid = data.get("aid") if isinstance(data, dict) else None
    if not isinstance(aid, int) or isinstance(aid, bool) or aid <= 0:
        raise BiliError(f"cannot resolve aid from view api for {bvid}")
    return aid


# ---------- 断点续跑游标 ----------


def _new_cursor() -> dict:
    """新建空游标。"""
    return {"main_done": False, "main_offset": "", "main_pages_total": 0, "roots": []}


def _normalize_cursor(raw: dict | None) -> dict:
    """校验并规范化游标；损坏（非 dict / 字段类型不对）时安全回退为新建游标。

    合法游标结构：
        {"main_done": bool, "main_offset": str, "main_pages_total": int >= 0,
         "roots": [{"rpid": str, "next_pn": int >= 1, "count": int|None,
                    "pages_done": int >= 0}, ...]}
    """
    if not isinstance(raw, dict):
        return _new_cursor()
    main_done = raw.get("main_done")
    main_offset = raw.get("main_offset")
    pages_total = raw.get("main_pages_total")
    roots_raw = raw.get("roots")
    if not isinstance(main_done, bool) or not isinstance(main_offset, str):
        return _new_cursor()
    if not isinstance(pages_total, int) or isinstance(pages_total, bool) or pages_total < 0:
        return _new_cursor()
    if not isinstance(roots_raw, list):
        return _new_cursor()
    roots: list[dict] = []
    for item in roots_raw:
        if not isinstance(item, dict):
            return _new_cursor()
        rpid = item.get("rpid")
        next_pn = item.get("next_pn")
        pages_done = item.get("pages_done")
        count = item.get("count")
        if not isinstance(rpid, str) or not rpid:
            return _new_cursor()
        if not isinstance(next_pn, int) or isinstance(next_pn, bool) or next_pn < 1:
            return _new_cursor()
        if not isinstance(pages_done, int) or isinstance(pages_done, bool) or pages_done < 0:
            return _new_cursor()
        if count is not None and (
            not isinstance(count, int) or isinstance(count, bool) or count < 0
        ):
            return _new_cursor()
        roots.append(
            {"rpid": rpid, "next_pn": next_pn, "count": count, "pages_done": pages_done}
        )
    # 约定：main_done=True 时 main_offset 置空（主评论无需再翻页）
    return {
        "main_done": main_done,
        "main_offset": "" if main_done else main_offset,
        "main_pages_total": pages_total,
        "roots": roots,
    }


def _merge_roots(roots: list[dict]) -> list[dict]:
    """按 rpid 去重合并根评论（历史游标可能出现重复）。

    同一 rpid 取较大的 next_pn / pages_done / count，即保留进度最靠前的记录。
    """
    merged: dict[str, dict] = {}
    for root in roots:
        existing = merged.get(root["rpid"])
        if existing is None:
            merged[root["rpid"]] = dict(root)
            continue
        existing["next_pn"] = max(existing["next_pn"], root["next_pn"])
        existing["pages_done"] = max(existing["pages_done"], root["pages_done"])
        if root["count"] is not None:
            existing["count"] = max(existing["count"] or 0, root["count"])
    return list(merged.values())


def _root_finished(root: dict, max_reply_pages: int) -> bool:
    """判断一条根评论的楼中楼是否已翻完。

    完成条件：累计页数达到 max_reply_pages 上限，或已取满 count 条
    （pages_done * _REPLY_PS >= count）。空页完成需请求后才能判断，不在此列。
    """
    if root["pages_done"] >= max_reply_pages:
        return True
    count = root["count"]
    return count is not None and root["pages_done"] * _REPLY_PS >= count


# ---------- 页面解析 ----------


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
    max_total_main_pages: int | None = None,
    sleep: float = 1.5,
    include_replies: bool = True,
    mode: int = 3,
    cursor: dict | None = None,
    checkpoint: Callable[[dict], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> VideoCollection:
    """采集一个视频的主评论与楼中楼，支持断点续跑。

    游标语义（跨运行由调用方持久化）：
    - main_offset：下一页主评论要用的 offset；主评论未完成（main_done=False）时有效；
    - main_pages_total：主评论已抓页数，跨运行累计；
    - roots：尚未翻完的楼中楼根评论，每翻完一页 next_pn += 1、pages_done += 1；
      翻完（空页 / pages_done >= max_reply_pages / 取满 count 条）后从列表移除；
      main_done=True 时 main_offset 置 ""。

    参数约定：
    - cursor=None 新建空游标；传入游标则从中继续，不重抓已完成的主评论页；
      损坏游标（非 dict / 字段类型不对）安全回退为新建游标；
    - 每完成一页（主评论或楼中楼）调用 checkpoint(deepcopy(cursor)) 供调用方落库；
      checkpoint 抛出的异常向上传播（不被当作采集错误吞掉）；
    - max_main_pages 是本次调用新增主评论页数上限，达到时 stop_reason="page_limit"，
      游标保留，可下次继续；
    - max_total_main_pages 是单视频累计主评论页上限；达到后主评论视为采样完成
      （stop_reason="sample_limit"），只继续处理已有楼中楼，不再续跑主评论；
      用于防止每日 1 页导致 partial 无限累积；None 表示不限制；
    - max_reply_pages 是每个根评论累计（跨运行）的楼中楼页数上限；
    - 主评论完成（main_done）且 roots 为空（或 include_replies=False）时 reached_end=True；
      若游标已全部完成，直接返回空 collection，不发任何请求。

    停止与错误：
    - 命中风控（-352/-412/-799）：立即停止整个采集（含楼中楼），
      stop_reason=f"risk_control:{code}"，游标保留已翻页进度；
    - 其他 BiliError：记录到 errors 后停止，stop_reason="error"，游标同样保留
      （不吞掉 KeyboardInterrupt）；
    - BV 解析失败：resolve_aid 抛出的 BiliError 直接向上传播，游标保持原样。

    注意：续跑时返回的 collection.comments 只含本次新抓到的评论；
    已完成页的评论由数据库已有数据兜底，不重复抓取。
    """
    cur = _normalize_cursor(cursor)
    cur["roots"] = _merge_roots(cur["roots"])
    collection = VideoCollection(bvid=bvid, aid=aid or 0, mode=mode, cursor=cur)

    def notify(label: str) -> None:
        if progress is not None:
            progress(label)

    def save() -> None:
        """每完成一页后保存检查点；传入深拷贝，避免调用方持有可变引用。"""
        if checkpoint is None:
            return
        try:
            checkpoint(copy.deepcopy(cur))
        except BiliError as exc:
            # 防止回调抛出的 BiliError 被下面的采集错误处理误吞：换身份重新抛出
            raise _CheckpointError(str(exc)) from exc

    # ---- 解析 aid：风控在此阶段命中按风控处理（游标保持原样），其余解析错误直接抛出 ----
    if aid is None:
        try:
            aid = resolve_aid(client, bvid)
        except BiliRiskControl as exc:
            collection.errors.append(f"resolve bvid: code={exc.code}, message={exc.message}")
            collection.stop_reason = f"risk_control:{exc.code}"
            return collection
        collection.aid = aid

    # ---- 游标已全部完成：不发任何请求，直接返回空 collection ----
    if cur["main_done"] and (not include_replies or not cur["roots"]):
        collection.reached_end = True
        return collection

    try:
        # ---- 主评论分页（续跑时从 main_offset 继续，不重抓已完成页）----
        pages_this_run = 0
        while not cur["main_done"]:
            if (
                max_total_main_pages is not None
                and cur["main_pages_total"] >= max_total_main_pages
            ):
                # 达到单视频累计页上限：视为采样完成，只处理已登记的楼中楼
                cur["main_done"] = True
                cur["main_offset"] = ""
                collection.stop_reason = "sample_limit"
                break
            if pages_this_run >= max_main_pages:
                collection.stop_reason = "page_limit"
                break
            page = fetch_main_page(
                client, aid=aid, bvid=bvid, offset=cur["main_offset"], mode=mode
            )
            collection.add_page(page)
            collection.main_pages += 1
            collection.main_comments += len(page.comments)
            cur["main_pages_total"] += 1
            pages_this_run += 1
            if include_replies:
                # 登记本页新增的、带楼中楼的根评论（跳过游标中已存在的 rpid）
                known = {r["rpid"] for r in cur["roots"]}
                for c in page.comments:
                    if (
                        c.is_root
                        and (c.reply_count or 0) > 0
                        and c.comment_id not in known
                    ):
                        cur["roots"].append(
                            {
                                "rpid": c.comment_id,
                                "next_pn": 1,
                                "count": c.reply_count,
                                "pages_done": 0,
                            }
                        )
                        known.add(c.comment_id)
            # 游标推进：is_end 或无下一偏移即主评论彻底完成；
            # 空页但存在下一偏移时只推进偏移并停止本轮，续跑从下一偏移继续
            if page.is_end or page.next_offset is None:
                cur["main_done"] = True
                cur["main_offset"] = ""
            else:
                cur["main_offset"] = page.next_offset
            main_stop = cur["main_done"] or not page.comments
            save()
            notify(f"main p{collection.main_pages}: {len(page.comments)}")
            if main_stop:
                break
            if sleep > 0:
                time.sleep(sleep)

        collection.reached_end = cur["main_done"] and (
            not include_replies or not cur["roots"]
        )

        # ---- 楼中楼分页（风控/错误中断主评论时不执行到这里）----
        if include_replies:
            while cur["roots"]:
                root = cur["roots"][0]
                if _root_finished(root, max_reply_pages):
                    # 历史游标里已翻完但未移除的根评论：跳过，不重复请求
                    cur["roots"].pop(0)
                    continue
                root_rpid = root["rpid"]
                pn = root["next_pn"]
                while True:
                    page = fetch_reply_page(
                        client, aid=aid, bvid=bvid, root_rpid=root_rpid, pn=pn
                    )
                    collection.add_page(page)
                    collection.reply_pages += 1
                    collection.reply_comments += len(page.comments)
                    root["pages_done"] += 1
                    root["next_pn"] = pn + 1
                    if page.all_count is not None:
                        root["count"] = page.all_count
                    # 空页，或累计页数/总条数已达上限，即完成当前楼中楼
                    finished = not page.comments or _root_finished(
                        root, max_reply_pages
                    )
                    if finished:
                        cur["roots"].pop(0)
                    save()
                    notify(f"reply {root_rpid} p{pn}: {len(page.comments)}")
                    if finished:
                        break
                    pn += 1
                    if sleep > 0:
                        time.sleep(sleep)
                if cur["main_done"] and not cur["roots"]:
                    collection.reached_end = True
    except _CheckpointError:
        raise
    except BiliRiskControl as exc:
        collection.errors.append(f"risk control: code={exc.code}, message={exc.message}")
        collection.stop_reason = f"risk_control:{exc.code}"
    except BiliError as exc:
        collection.errors.append(str(exc))
        collection.stop_reason = "error"
    return collection
