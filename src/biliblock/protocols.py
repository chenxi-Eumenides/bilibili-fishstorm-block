"""跨层共享的轻量协议与类型别名。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

JsonValue = str | int | float | bool | None
Params = Mapping[str, JsonValue]


class JsonClient(Protocol):
    """任何能按 URL + 查询参数返回 JSON 的客户端。"""

    def get_json(self, url: str, params: Params) -> dict:
        """发起 GET 请求并返回解析后的 JSON 对象。"""
        ...
