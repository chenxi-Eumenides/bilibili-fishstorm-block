"""BiliClient 网络层重试测试：全部使用 httpx.MockTransport，不发真实请求。"""

from __future__ import annotations

import httpx
import pytest

from biliblock.collector.client import BiliClient, BiliError, BiliRiskControl
from biliblock.risk import RetryPolicy

API_URL = "https://api.bilibili.com/x/test"


def _json_response(code: int, message: str = "0") -> httpx.Response:
    """构造业务 JSON 响应（HTTP 200）。"""
    return httpx.Response(200, json={"code": code, "message": message, "data": {}})


def _make_client(
    responses: list[httpx.Response | Exception | str],
    retry: RetryPolicy,
) -> tuple[BiliClient, list[httpx.Request]]:
    """按入队顺序返回响应/异常；"timeout" 哨兵模拟网络层超时。

    返回 (客户端, 已发起的请求列表)。
    """
    queue = list(responses)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not queue:
            raise AssertionError("MockTransport 响应队列已耗尽")
        item = queue.pop(0)
        if item == "timeout":
            raise httpx.ReadTimeout("read timed out", request=request)
        if isinstance(item, Exception):
            raise item
        return item

    transport = httpx.MockTransport(handler)
    client = BiliClient(retry=retry, transport=transport)
    return client, requests


def test_retry_on_503_then_success() -> None:
    # 503 两次后 200：重试成功，共发起 3 次请求
    retry = RetryPolicy(max_attempts=3, backoff_seconds=0.0)
    client, requests = _make_client(
        [httpx.Response(503), httpx.Response(503), _json_response(0)],
        retry,
    )
    try:
        payload = client.get_json(API_URL, {"id": 1})
        assert payload["code"] == 0
        assert len(requests) == 3
    finally:
        client.close()


def test_retry_exhausted_raises_bili_error() -> None:
    # 每次都 503：耗尽 max_attempts 后抛 BiliError，且消息不泄露 Cookie
    retry = RetryPolicy(max_attempts=2, backoff_seconds=0.0)
    client, requests = _make_client([httpx.Response(503), httpx.Response(503)], retry)
    try:
        with pytest.raises(BiliError) as exc_info:
            client.get_json(API_URL, {"id": 1})
        assert len(requests) == 2
        assert "Cookie" not in str(exc_info.value)
    finally:
        client.close()


def test_timeout_retried_then_success() -> None:
    # 网络层超时可重试：超时一次后成功
    retry = RetryPolicy(max_attempts=2, backoff_seconds=0.0)
    client, requests = _make_client(["timeout", _json_response(0)], retry)
    try:
        assert client.get_json(API_URL, {})["code"] == 0
        assert len(requests) == 2
    finally:
        client.close()


def test_risk_control_code_never_retried() -> None:
    # 业务 code=-412：立即抛 BiliRiskControl，只请求 1 次
    retry = RetryPolicy(max_attempts=3, backoff_seconds=0.0)
    client, requests = _make_client([_json_response(-412, "请求被风控拦截")], retry)
    try:
        with pytest.raises(BiliRiskControl) as exc_info:
            client.get_json(API_URL, {})
        assert exc_info.value.code == -412
        assert len(requests) == 1
    finally:
        client.close()


def test_other_business_code_not_retried() -> None:
    # 业务 code=-400：抛 BiliError，不重试，只请求 1 次
    retry = RetryPolicy(max_attempts=3, backoff_seconds=0.0)
    client, requests = _make_client([_json_response(-400, "请求错误")], retry)
    try:
        with pytest.raises(BiliError) as exc_info:
            client.get_json(API_URL, {})
        assert "code=-400" in str(exc_info.value)
        assert len(requests) == 1
    finally:
        client.close()


def test_status_not_in_retry_list_not_retried() -> None:
    # 404 不在 retry_on_status：立即抛 BiliError，不重试
    retry = RetryPolicy(max_attempts=3, backoff_seconds=0.0, retry_on_status=(503,))
    client, requests = _make_client([httpx.Response(404)], retry)
    try:
        with pytest.raises(BiliError):
            client.get_json(API_URL, {})
        assert len(requests) == 1
    finally:
        client.close()


def test_backoff_sleep_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    # 第 1 次失败后退避 backoff_seconds * 1，第 2 次成功
    sleeps: list[float] = []
    monkeypatch.setattr(
        "biliblock.collector.client.time.sleep",
        lambda seconds: sleeps.append(seconds),
    )
    retry = RetryPolicy(max_attempts=3, backoff_seconds=2.0)
    client, requests = _make_client([httpx.Response(503), _json_response(0)], retry)
    try:
        assert client.get_json(API_URL, {})["code"] == 0
        assert sleeps == [2.0]  # 只在失败后退避一次
        assert len(requests) == 2
    finally:
        client.close()
