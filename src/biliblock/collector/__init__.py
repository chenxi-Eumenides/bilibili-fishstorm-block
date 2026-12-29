"""采集器：B 站匿名评论采集（无需 Cookie / WBI 签名）。"""

from __future__ import annotations

from .client import BiliClient, BiliError, BiliRiskControl
from .comments import collect_video, resolve_aid
from .popular import (
    ACTIVE_RANKING_RIDS,
    FROZEN_RIDS,
    RANKING_RID_ALIASES,
    RANKING_V2_URL,
    PopularVideo,
    fetch_popular,
    fetch_ranking,
    filter_videos,
    parse_rid,
    select_popular_daily,
)

__all__ = [
    "BiliClient",
    "BiliError",
    "BiliRiskControl",
    "ACTIVE_RANKING_RIDS",
    "FROZEN_RIDS",
    "PopularVideo",
    "RANKING_RID_ALIASES",
    "RANKING_V2_URL",
    "collect_video",
    "fetch_popular",
    "fetch_ranking",
    "filter_videos",
    "parse_rid",
    "resolve_aid",
    "select_popular_daily",
]
