"""内置 B 站采集器：匿名（可选 Cookie）+ 限速 + 请求预算。"""

from __future__ import annotations

from ..registry import register_collector
from ..risk import GuardedClient, RiskPolicy, load_risk_policy
from .client import BiliClient
from .comments import collect_video


@register_collector("bilibili")
class BilibiliCollector:
    """把 BiliClient、GuardedClient 与分页逻辑组装成一个可复用采集器。

    sleep 由 GuardedClient 统一控制（config/risk.yaml 的 min_interval_seconds），
    因此内部传 sleep=0，避免双重等待。
    """

    name = "bilibili"

    def __init__(
        self,
        *,
        cookie: str = "",
        max_main_pages: int | None = None,
        max_reply_pages: int | None = None,
        include_replies: bool = True,
        mode: int = 3,
        policy: RiskPolicy | None = None,
        progress=None,
    ) -> None:
        self.policy = policy or load_risk_policy()
        self.auth_mode = "cookie" if cookie else "anonymous"
        self.max_main_pages = max_main_pages or self.policy.max_main_pages
        self.max_reply_pages = max_reply_pages or self.policy.max_reply_pages
        self.include_replies = include_replies
        self.mode = mode
        self.progress = progress
        self._raw = BiliClient(cookie=cookie)
        self._client = GuardedClient(self._raw, self.policy)

    def collect(self, bvid: str):
        collection = collect_video(
            self._client,
            bvid,
            max_main_pages=self.max_main_pages,
            max_reply_pages=self.max_reply_pages,
            sleep=0.0,
            include_replies=self.include_replies,
            mode=self.mode,
            progress=self.progress,
        )
        collection.auth_mode = self.auth_mode
        collection.requests = self._client.requests_used
        return collection

    @property
    def requests_used(self) -> int:
        return self._client.requests_used

    def close(self) -> None:
        self._client.close()
