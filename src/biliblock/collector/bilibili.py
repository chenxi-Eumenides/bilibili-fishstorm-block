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
        max_total_main_pages: int | None = None,
        max_main_comments: int | None = None,
        max_total_replies: int | None = None,
        max_consecutive_empty_roots: int | None = None,
        include_replies: bool = True,
        mode: int = 3,
        policy: RiskPolicy | None = None,
        progress=None,
    ) -> None:
        self.policy = policy or load_risk_policy()
        self.auth_mode = "cookie" if cookie else "anonymous"
        self.max_main_pages = max_main_pages or self.policy.max_main_pages
        self.max_reply_pages = max_reply_pages or self.policy.max_reply_pages
        self.max_total_main_pages = (
            max_total_main_pages
            if max_total_main_pages is not None
            else self.policy.max_total_main_pages
        )
        # 采样上限：None 表示不限制；业务默认值由调用方（CLI）按每日参数传入，
        # 这里不写死业务值
        self.max_main_comments = max_main_comments
        self.max_total_replies = max_total_replies
        self.max_consecutive_empty_roots = max_consecutive_empty_roots
        self.include_replies = include_replies
        self.mode = mode
        self.progress = progress
        self._raw = BiliClient(cookie=cookie, retry=self.policy.retry)
        self._client = GuardedClient(self._raw, self.policy)

    def collect(self, bvid: str, *, cursor: dict | None = None, checkpoint=None):
        """采集一个视频；cursor/checkpoint 透传给底层分页逻辑。"""
        collection = collect_video(
            self._client,
            bvid,
            max_main_pages=self.max_main_pages,
            max_reply_pages=self.max_reply_pages,
            max_total_main_pages=self.max_total_main_pages,
            max_main_comments=self.max_main_comments,
            max_total_replies=self.max_total_replies,
            max_consecutive_empty_roots=self.max_consecutive_empty_roots,
            sleep=0.0,
            include_replies=self.include_replies,
            mode=self.mode,
            cursor=cursor,
            checkpoint=checkpoint,
            progress=self.progress,
        )
        collection.auth_mode = self.auth_mode
        collection.mode = self.mode
        collection.requests = self._client.requests_used
        return collection

    @property
    def requests_used(self) -> int:
        """本采集器累计发出的请求数。"""
        return self._client.requests_used

    def close(self) -> None:
        """关闭底层 HTTP 连接。"""
        self._client.close()
