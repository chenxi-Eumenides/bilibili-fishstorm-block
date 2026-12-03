"""B 站 API 的 HTTP 客户端：匿名即可访问，Cookie 可选，无需 WBI 签名。"""

from __future__ import annotations

from types import TracebackType

import httpx

from ..protocols import Params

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
    """httpx.Client 薄封装：统一请求头、JSON 解析与错误码归一。

    Cookie 只写入请求头，不会出现在异常消息或任何日志输出中。
    """

    def __init__(
        self,
        cookie: str = "",
        timeout: float = 20.0,
        user_agent: str | None = None,
    ) -> None:
        headers = {
            "User-Agent": user_agent or _DEFAULT_USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json",
        }
        if cookie:
            headers["Cookie"] = cookie
        self._http = httpx.Client(timeout=timeout, headers=headers)

    def get_json(self, url: str, params: Params) -> dict:
        """发起 GET 请求并解析 JSON 响应。

        - HTTP 层错误统一包成 BiliError（消息不含请求头）；
        - 业务 code 命中风控码抛 BiliRiskControl；
        - 其他非 0 code 抛 BiliError，消息含 code 与 message。
        """
        try:
            response = self._http.get(url, params=params)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise BiliError(f"HTTP request failed: {type(exc).__name__}: {exc}") from exc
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
