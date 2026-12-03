"""风控策略、限速器与请求预算测试。"""

from __future__ import annotations

import pytest

from biliblock.risk import (
    BudgetExceeded,
    GuardedClient,
    RateLimiter,
    RequestBudget,
    load_risk_policy,
)


def test_load_default_policy(tmp_path) -> None:
    policy = load_risk_policy(tmp_path / "missing.yaml")
    assert policy.min_interval == 1.0
    assert policy.jitter == 0.3
    assert policy.freshness_hours == 48.0
    assert -412 in policy.stop_codes


def test_project_risk_yaml_freshness_is_48() -> None:
    assert load_risk_policy("config/risk.yaml").freshness_hours == 48.0


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


def test_rate_limiter_waits_remaining_interval() -> None:
    fake = FakeClock()
    limiter = RateLimiter(2.0, clock=fake.clock, sleep=fake.sleep)
    limiter.wait()
    assert fake.slept == []
    fake.t += 0.5
    limiter.wait()
    assert fake.slept == [1.5]
    fake.t += 3.0
    limiter.wait()
    assert fake.slept == [1.5]


def test_budget_exhausts() -> None:
    budget = RequestBudget(max_requests=2)
    budget.consume()
    budget.consume()
    assert budget.remaining == 0
    with pytest.raises(BudgetExceeded):
        budget.consume()


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0
        self.closed = False

    def get_json(self, url, params):
        self.calls += 1
        return {"code": 0, "data": {"url": url}}

    def close(self):
        self.closed = True


def test_guarded_client_counts_and_closes() -> None:
    raw = FakeClient()
    policy = load_risk_policy("/nonexistent")
    guarded = GuardedClient(raw, policy)
    guarded.get_json("https://example.com", {})
    assert guarded.requests_used == 1
    guarded.close()
    assert raw.closed
