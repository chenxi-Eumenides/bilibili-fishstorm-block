"""B 站热门列表 BV 发现：按页拉取 web-interface/popular，收集去重后的视频。

该接口匿名即可访问：不需要 Cookie，也不需要 WBI 签名。
只负责发现视频（bvid 等元信息），不写数据库、不打印。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from ..protocols import JsonClient

POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"

# 每页条数上限（与接口约束一致，超出按 50 处理）
MAX_PS = 50


@dataclass(frozen=True, slots=True)
class PopularVideo:
    """热门列表中的一条视频元信息。"""

    bvid: str
    title: str
    owner: str
    pubdate: int | None
    view: int | None


def _as_int(value: object) -> int | None:
    """安全转 int：非数值（含 bool、None、字符串）返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _parse_entry(entry: object) -> PopularVideo | None:
    """把单条 list 元素解析为 PopularVideo。

    关键字段缺失即跳过该条（返回 None）：
    - bvid 非法（缺失、非字符串或空串）：无法定位视频；
    - owner.name 缺失：无法定位 UP 主。
    stat 缺失不跳过：view 允许为 None。
    """
    if not isinstance(entry, dict):
        return None
    bvid = entry.get("bvid")
    if not isinstance(bvid, str) or not bvid:
        return None
    owner = entry.get("owner")
    name = owner.get("name") if isinstance(owner, dict) else None
    if not isinstance(name, str):
        return None
    stat = entry.get("stat")
    view = _as_int(stat.get("view")) if isinstance(stat, dict) else None
    return PopularVideo(
        bvid=bvid,
        title=str(entry.get("title") or ""),
        owner=name,
        pubdate=_as_int(entry.get("pubdate")),
        view=view,
    )


def fetch_popular(
    client: JsonClient,
    *,
    max_pages: int = 1,
    ps: int = 20,
    sleep: float = 1.5,
    progress: Callable[[str], None] | None = None,
) -> list[PopularVideo]:
    """按页拉取热门列表，返回按出现顺序去重的视频。

    行为约定：
    - 请求 ?ps={ps}&pn={page}，ps 上限 MAX_PS（超出按 50）；
    - 每页解析 data.list，同一 bvid 只保留第一次出现；
    - 结束条件：data.no_more 为真、本页列表为空、或达到 max_pages；
    - BiliRiskControl / BiliError 直接向上抛（调用方决定是否停止）；
    - 页间 time.sleep(sleep)（sleep=0 时不等），每页回调
      progress(f"popular p{page}: {len(items)}")。
    """
    ps = min(ps, MAX_PS)
    seen: set[str] = set()
    videos: list[PopularVideo] = []
    for page in range(1, max_pages + 1):
        payload = client.get_json(POPULAR_URL, {"ps": ps, "pn": page})
        data = payload.get("data") or {}
        items = data.get("list") or []
        for entry in items:
            video = _parse_entry(entry)
            if video is None or video.bvid in seen:
                continue
            seen.add(video.bvid)
            videos.append(video)
        if progress is not None:
            progress(f"popular p{page}: {len(items)}")
        # 结束条件：no_more / 空页；否则翻下一页前等待
        if data.get("no_more") or not items:
            break
        if page < max_pages and sleep > 0:
            time.sleep(sleep)
    return videos
