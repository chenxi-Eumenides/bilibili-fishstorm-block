"""B 站 API 的 HTTP 客户端：匿名即可访问，Cookie 可选，无需 WBI 签名。"""

from __future__ import annotations

import time
from types import TracebackType

import httpx

from ..protocols import Params
from ..risk import RetryPolicy

# 命中即代表触发风控：调用方必须立即停止采集，不重试
RISK_CONTROL_CODES = frozenset({-352, -412, -799})

# 默认使用桌面 Chrome UA；匿名请求也需要浏览器请求头
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class BiliError(Exception):
    """B 站 API 调用失败（HTTP 层错误或业务 code 非 0）。"""


class BiliRiskControl(BiliError):
    """命中 B 站风控（code -352/-412/-799），调用方必须立即停止。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"bili risk control: code={code}, message={message}")
        self.code = code
        self.message = message


class BiliClient:
    """httpx.Client 薄封装：统一请求头、JSON 解析、错误码归一与网络层重试。

    Cookie 只写入请求头，不会出现在异常消息或任何日志输出中。
    """

    def __init__(
        self,
        cookie: str = "",
        timeout: float = 20.0,
        user_agent: str | None = None,
        retry: RetryPolicy | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {
            "User-Agent": user_agent or _DEFAULT_USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json",
        }
        if cookie:
            headers["Cookie"] = cookie
        self._retry = retry or RetryPolicy()
        # transport 仅用于测试注入（httpx.MockTransport），生产环境保持 None
        self._http = httpx.Client(timeout=timeout, headers=headers, transport=transport)

    def get_json(self, url: str, params: Params) -> dict:
        """发起 GET 请求并解析 JSON 响应。

        重试约定（按 RetryPolicy）：
        - 可重试：httpx.TimeoutException / httpx.TransportError 等网络层错误，
          以及状态码在 retry_on_status 中的 HTTPStatusError；
          共尝试 max_attempts 次（含首次），每次退避 backoff_seconds * attempt 秒；
        - 不重试：其他 HTTP 错误、HTTP 层耗尽重试后的失败，统一包成 BiliError
          （消息只含异常类型与描述，不含请求头/Cookie）；
        - 业务 code 命中风控码（-352/-412/-799）：立即抛 BiliRiskControl，永不重试；
        - 其他非 0 code：抛 BiliError（含 code 与 message），不重试。
        """
        response: httpx.Response | None = None
        last_error: Exception | None = None
        attempts = max(1, self._retry.max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                response = self._http.get(url, params=params)
                response.raise_for_status()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc  # 网络层错误：可重试
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in self._retry.retry_on_status:
                    # 状态码不在重试名单：立即失败
                    raise BiliError(
                        f"HTTP request failed: {type(exc).__name__}: {exc}"
                    ) from exc
                last_error = exc  # 状态码在重试名单：可重试
            except httpx.HTTPError as exc:
                # 其余 HTTP 错误（解码失败、重定向过多等）不重试
                raise BiliError(f"HTTP request failed: {type(exc).__name__}: {exc}") from exc
            else:
                last_error = None
                break
            if attempt < attempts:
                delay = self._retry.backoff_seconds * attempt
                if delay > 0:
                    time.sleep(delay)
        if last_error is not None or response is None:
            reason = type(last_error).__name__ if last_error is not None else "no response"
            raise BiliError(f"HTTP request failed: {reason}: {last_error}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BiliError(f"invalid JSON from {url}") from exc
        if not isinstance(payload, dict):
            raise BiliError(f"unexpected JSON payload from {url}")
        code = payload.get("code")
        message = str(payload.get("message", ""))
        if isinstance(code, int) and code in RISK_CONTROL_CODES:
            raise BiliRiskControl(code=code, message=message)
        if code != 0:
            raise BiliError(f"bili api error: code={code}, message={message}")
        return payload

    def close(self) -> None:
        """关闭底层 HTTP 连接。"""
        self._http.close()

    def __enter__(self) -> BiliClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
