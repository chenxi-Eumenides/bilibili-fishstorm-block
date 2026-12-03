"""风控策略、请求预算与限速器。

设计目标：
- 采集器只负责「怎么取数据」，限速与预算由独立组件负责，便于替换/测试；
- 任何风控码都只上报，不在这里重试；
- 所有阈值集中放在 config/risk.yaml，命令行只能收紧不能放宽。

用法：
    policy = load_risk_policy("config/risk.yaml")
    guarded = GuardedClient(BiliClient(), policy)
    collect_video(guarded, bvid, sleep=0)  # 间隔由 RateLimiter 保证
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .protocols import JsonClient, Params

DEFAULT_RISK_PATH = "config/risk.yaml"


class BudgetExceeded(RuntimeError):
    """单次运行的请求预算用尽。"""


@dataclass(frozen=True)
class RetryPolicy:
    """普通网络错误的重试策略；风控码永远不重试。"""

    max_attempts: int = 2
    backoff_seconds: float = 3.0
    retry_on_status: tuple[int, ...] = (429, 500, 502, 503, 504)


@dataclass(frozen=True)
class RiskPolicy:
    min_interval: float = 1.0
    jitter: float = 0.3
    max_requests_per_run: int = 2000
    max_main_pages: int = 2
    max_reply_pages: int = 10
    max_total_main_pages: int = 2
    max_main_comments: int = 40
    max_total_replies: int = 2000
    max_consecutive_empty_roots: int = 10
    retention_days: int = 180
    freshness_hours: float = 48.0
    stop_codes: tuple[int, ...] = (-352, -412, -799)
    retry: RetryPolicy = field(default_factory=RetryPolicy)


def load_risk_policy(path: str | Path = DEFAULT_RISK_PATH) -> RiskPolicy:
    """加载并校验风控配置。缺失文件时返回默认值（便于测试）。"""
    p = Path(path)
    if not p.exists():
        return RiskPolicy()
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{p}: 顶层必须是映射")

    def positive_float(key: str, default: float) -> float:
        """取正数配置，非法时抛 ValueError。"""
        value = raw.get(key, default)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{p}: {key} 必须是正数")
        return float(value)

    def non_negative_float(key: str, default: float) -> float:
        """取非负浮点配置，非法时抛 ValueError。"""
        value = raw.get(key, default)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{p}: {key} 必须是非负数")
        return float(value)

    def positive_int(key: str, default: int) -> int:
        """取正整数配置，非法时抛 ValueError。"""
        value = raw.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{p}: {key} 必须是正整数")
        return value

    retry_raw = raw.get("retry") or {}
    if not isinstance(retry_raw, dict):
        raise ValueError(f"{p}: retry 必须是映射")
    retry = RetryPolicy(
        max_attempts=int(retry_raw.get("max_attempts", 2)),
        backoff_seconds=float(retry_raw.get("backoff_seconds", 3.0)),
        retry_on_status=tuple(int(x) for x in retry_raw.get("retry_on_status", [])),
    )

    stop_codes = tuple(int(x) for x in raw.get("stop_codes", [-352, -412, -799]))
    return RiskPolicy(
        min_interval=positive_float("min_interval_seconds", 1.0),
        jitter=non_negative_float("jitter_seconds", 0.3),
        max_requests_per_run=positive_int("max_requests_per_run", 2000),
        max_main_pages=positive_int("max_main_pages_per_video", 2),
        max_reply_pages=positive_int("max_reply_pages_per_root", 10),
        max_total_main_pages=positive_int("max_total_main_pages_per_video", 2),
        max_main_comments=positive_int("max_main_comments_per_video", 40),
        max_total_replies=positive_int("max_total_replies_per_video", 2000),
        max_consecutive_empty_roots=positive_int("max_consecutive_empty_roots", 10),
        retention_days=positive_int("retention_days", 180),
        freshness_hours=positive_float("freshness_hours", 48.0),
        stop_codes=stop_codes,
        retry=retry,
    )


class RateLimiter:
    """保证两次请求之间的间隔约为 min_interval ± jitter 秒。"""

    def __init__(
        self,
        min_interval: float,
        *,
        jitter: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = min_interval
        self.jitter = jitter
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None

    def wait(self) -> None:
        """确保距上次请求已过 min_interval ± jitter 秒（下限 0.1 秒）。"""
        target = self.min_interval
        if self.jitter > 0:
            target += random.uniform(-self.jitter, self.jitter)
        target = max(0.1, target)
        if self._last is not None:
            elapsed = self._clock() - self._last
            if elapsed < target:
                self._sleep(target - elapsed)
        self._last = self._clock()


@dataclass
class RequestBudget:
    """单次运行的请求计数与上限。"""

    max_requests: int
    used: int = 0

    def consume(self) -> None:
        """消耗一次请求额度；超出上限抛 BudgetExceeded。"""
        if self.used >= self.max_requests:
            raise BudgetExceeded(f"本次运行请求数已达上限 {self.max_requests}")
        self.used += 1

    @property
    def remaining(self) -> int:
        """剩余可用请求数。"""
        return max(0, self.max_requests - self.used)


class GuardedClient:
    """给任意带 get_json 的客户端叠加限速与预算。

    采集器只依赖 `get_json(url, params)`，因此可以透明替换底层客户端
    （匿名 HTTP、Cookie HTTP、录制回放等）。
    """

    def __init__(self, client: JsonClient, policy: RiskPolicy) -> None:
        self._client = client
        self._limiter = RateLimiter(policy.min_interval, jitter=policy.jitter)
        self._budget = RequestBudget(policy.max_requests_per_run)

    def get_json(self, url: str, params: Params) -> dict:
        """先扣预算、再限速，然后转发给底层客户端。"""
        self._budget.consume()
        self._limiter.wait()
        return self._client.get_json(url, params)

    def close(self) -> None:
        """关闭底层客户端（若有 close 方法）。"""
        close = getattr(self._client, "close", None)
        if close:
            close()

    def __enter__(self) -> GuardedClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def requests_used(self) -> int:
        """已消耗的请求数。"""
        return self._budget.used
