"""B 站热门列表 BV 发现：按页拉取 web-interface/popular，收集去重后的视频。

该接口匿名即可访问：不需要 Cookie，也不需要 WBI 签名。
只负责发现视频（bvid 等元信息），不写数据库、不打印。
"""

from __future__ import annotations

import time
import warnings
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass

from ..protocols import JsonClient

POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"
RANKING_V2_URL = "https://api.bilibili.com/x/web-interface/ranking/v2"

# 每页条数上限（与接口约束一致，超出按 50 处理）
MAX_PS = 50

# 现行活跃 UGC v2 排行榜分区别名（来自 B 站官方前端配置）
RANKING_RID_ALIASES: dict[str, int] = {
    "all": 0,
    "cinephile": 1001,
    "ent": 1002,
    "music": 1003,
    "dance": 1004,
    "douga": 1005,
    "kichiku": 1007,
    "game": 1008,
    "knowledge": 1010,
    "tech": 1012,
    "car": 1013,
    "fashion": 1014,
    "sports": 1018,
    "food": 1020,
    "animal": 1024,
}

# 现行活跃 UGC 排行榜分区 rid（不含全站 0，用于随机分区抽样）
ACTIVE_RANKING_RIDS: tuple[int, ...] = (
    1001, 1002, 1003, 1004, 1005, 1007, 1008,
    1010, 1012, 1013, 1014, 1018, 1020, 1024,
)

# 已实测停更冻结的旧/非榜 rid 及提示原因
FROZEN_RIDS: dict[int, str] = {
    36: "旧 v1 知识榜已停更（冻结于 2025-04），请改用 1010（知识）",
    188: "旧 v1 科技榜已停更（冻结于 2025-04），请改用 1012（科技数码）",
    1011: "v2 人工智能独立榜已停更（冻结于 2025-03），请改用 1010/1012 并配合 pid_v2=1011 过滤",
    1021: "v2 小剧场非活跃榜（已冻结于 2025-03）",
    1027: "v2 情感非活跃榜（已冻结于 2025-03）",
    1031: "v2 生活经验非活跃榜（已冻结于 2025-03）",
}

# 排行榜数据过旧判定阈值（天）
DEFAULT_STALE_DAYS = 30


@dataclass(frozen=True, slots=True)
class PopularVideo:
    """热门/排行榜列表中的一条视频元信息。"""

    bvid: str
    title: str
    owner: str
    pubdate: int | None
    view: int | None
    tid: int | None = None
    tname: str | None = None
    pid_v2: int | None = None
    pid_name_v2: str | None = None
    tid_v2: int | None = None
    tname_v2: str | None = None


def _as_int(value: object) -> int | None:
    """安全转 int：非数值（含 bool、None、字符串）返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def _as_str(value: object) -> str | None:
    """安全转 str：仅接受非空字符串，其余返回 None。"""
    if isinstance(value, str) and value:
        return value
    return None


def _parse_entry(entry: object) -> PopularVideo | None:
    """把单条 list 元素解析为 PopularVideo。

    关键字段缺失即跳过该条（返回 None）：
    - bvid 非法（缺失、非字符串或空串）：无法定位视频；
    - owner.name 缺失：无法定位 UP 主。
    stat 缺失不跳过：view 允许为 None；分区字段缺失时回退 None。
    B 站 JSON 新分区键名为 tidv2/tnamev2，同时兼容带下划线的写法。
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
    tid_v2_raw = entry.get("tidv2")
    if tid_v2_raw is None:
        tid_v2_raw = entry.get("tid_v2")
    tname_v2_raw = entry.get("tnamev2")
    if tname_v2_raw is None:
        tname_v2_raw = entry.get("tname_v2")
    return PopularVideo(
        bvid=bvid,
        title=str(entry.get("title") or ""),
        owner=name,
        pubdate=_as_int(entry.get("pubdate")),
        view=view,
        tid=_as_int(entry.get("tid")),
        tname=_as_str(entry.get("tname")),
        pid_v2=_as_int(entry.get("pid_v2")),
        pid_name_v2=_as_str(entry.get("pid_name_v2")),
        tid_v2=_as_int(tid_v2_raw),
        tname_v2=_as_str(tname_v2_raw),
    )


def parse_rid(value: str | int) -> int:
    """把分区 rid 解析为整数：支持整数、数字字符串与别名（忽略大小写和首尾空格）。"""
    if isinstance(value, bool):
        raise ValueError(f"无效的分区 rid: {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"无效的分区 rid: {value!r}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"无效的分区 rid: {value!r}")
    token = value.strip()
    if not token:
        raise ValueError("无效的分区 rid: 空字符串")
    if token.isdigit():
        return int(token)
    alias = RANKING_RID_ALIASES.get(token.lower())
    if alias is None:
        raise ValueError(f"无效的分区 rid: {value!r}")
    return alias


def filter_videos(
    videos: Iterable[PopularVideo],
    *,
    pids_v2: Collection[int] | None = None,
    tids_v2: Collection[int] | None = None,
) -> list[PopularVideo]:
    """按 pid_v2 / tid_v2 白名单过滤；两者同时给出时取交集，均为空时原样返回。"""
    items = list(videos)
    pid_set = set(pids_v2) if pids_v2 else None
    tid_set = set(tids_v2) if tids_v2 else None
    if pid_set is None and tid_set is None:
        return items
    result: list[PopularVideo] = []
    for video in items:
        if pid_set is not None and video.pid_v2 not in pid_set:
            continue
        if tid_set is not None and video.tid_v2 not in tid_set:
            continue
        result.append(video)
    return result


def select_popular_daily(
    videos: Iterable[PopularVideo],
    *,
    head_limit: int = 20,
    tail_ai_limit: int = 10,
) -> list[PopularVideo]:
    """每日 popular 检查选择：前 head_limit 条全部保留，其后仅保留
    pid_v2==1011 且至多 tail_ai_limit 条。"""
    items = list(videos)
    selected: list[PopularVideo] = []
    seen: set[str] = set()
    for video in items[: max(0, head_limit)]:
        if video.bvid in seen:
            continue
        seen.add(video.bvid)
        selected.append(video)
    tail_ai = 0
    for video in items[max(0, head_limit):]:
        if tail_ai >= tail_ai_limit:
            break
        if video.pid_v2 != 1011 or video.bvid in seen:
            continue
        seen.add(video.bvid)
        selected.append(video)
        tail_ai += 1
    return selected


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


def _has_v2_filter(
    pids_v2: Collection[int] | None,
    tids_v2: Collection[int] | None,
) -> bool:
    """判断是否启用了 v2 分区过滤。"""
    return bool(pids_v2) or bool(tids_v2)


def fetch_ranking(
    client: JsonClient,
    *,
    rids: Sequence[int],
    rank_type: str = "all",
    limit: int | None = None,
    pids_v2: Collection[int] | None = None,
    tids_v2: Collection[int] | None = None,
    sleep: float = 1.5,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: float | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[PopularVideo]:
    """按分区 rid 拉取 v2 排行榜视频并在多分区之间轮询交错合并。

    行为约定：
    - rids 去重保序，空列表直接返回 []；
    - 冻结 rid 仍可请求，但会通过 warnings 与 progress 发出明确告警；
    - 每个 rid 请求 ranking/v2，解析 data.list；
    - 过滤前基于该 rid 全部视频的最大 pubdate 做时效校验，过旧时告警；
    - 按 pids_v2 / tids_v2 白名单过滤后再合并；
    - 多 rid 轮询交错并按 bvid 去重（保留首次出现），单 rid 保持原榜顺序；
    - limit > 0 时截断为前 limit 条；
    - BiliRiskControl / BiliError 直接向上抛。
    """
    unique_rids = list(dict.fromkeys(rids))
    if not unique_rids:
        return []
    current_ts = time.time() if now is None else now
    filtering = _has_v2_filter(pids_v2, tids_v2)
    per_rid: list[list[PopularVideo]] = []
    for index, rid in enumerate(unique_rids):
        frozen_reason = FROZEN_RIDS.get(rid)
        if frozen_reason is not None:
            message = f"ranking rid={rid} 已冻结：{frozen_reason}"
            warnings.warn(message, UserWarning, stacklevel=2)
            if progress is not None:
                progress(f"warning: {message}")
        payload = client.get_json(RANKING_V2_URL, {"rid": rid, "type": rank_type})
        data = payload.get("data") or {}
        items = data.get("list") or []
        parsed: list[PopularVideo] = []
        for entry in items:
            video = _parse_entry(entry)
            if video is not None:
                parsed.append(video)
        # 时效校验：在过滤前基于全部解析出的视频判断，避免过滤后样本过少误判
        if stale_days > 0:
            pubdates = [v.pubdate for v in parsed if v.pubdate is not None]
            if pubdates:
                max_pubdate = max(pubdates)
                age_days = (current_ts - max_pubdate) / 86400
                if current_ts - max_pubdate > stale_days * 86400:
                    message = (
                        f"ranking rid={rid} 数据可能过旧：最新 pubdate={max_pubdate}，"
                        f"距今约 {age_days:.1f} 天，超过阈值 {stale_days} 天"
                    )
                    warnings.warn(message, UserWarning, stacklevel=2)
                    if progress is not None:
                        progress(f"warning: {message}")
        filtered = filter_videos(parsed, pids_v2=pids_v2, tids_v2=tids_v2)
        if progress is not None:
            if filtering:
                progress(f"ranking rid={rid}: {len(filtered)}/{len(parsed)}")
            else:
                progress(f"ranking rid={rid}: {len(parsed)}")
        per_rid.append(filtered)
        if index < len(unique_rids) - 1 and sleep > 0:
            time.sleep(sleep)

    # 轮询交错合并：依次取各 rid 的第 0、1、2… 条，按 bvid 去重保留首次出现
    seen: set[str] = set()
    merged: list[PopularVideo] = []
    max_len = max((len(videos) for videos in per_rid), default=0)
    for position in range(max_len):
        for videos in per_rid:
            if position < len(videos):
                video = videos[position]
                if video.bvid in seen:
                    continue
                seen.add(video.bvid)
                merged.append(video)
    if limit is not None and limit > 0:
        return merged[:limit]
    return merged
