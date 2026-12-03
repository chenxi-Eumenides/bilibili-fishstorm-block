"""采集器：B 站匿名评论采集（无需 Cookie / WBI 签名）。"""

from __future__ import annotations

from .client import BiliClient, BiliError, BiliRiskControl
from .comments import collect_video, resolve_aid

__all__ = [
    "BiliClient",
    "BiliError",
    "BiliRiskControl",
    "collect_video",
    "resolve_aid",
]
