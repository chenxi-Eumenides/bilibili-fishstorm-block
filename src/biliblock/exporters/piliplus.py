"""PiliPlus 拉黑名单导出格式。

PiliPlus 的「批量拉黑导入」接受一个 UTF-8 JSON 文件，
顶层为纯 UID 整数数组（去重、升序、紧凑无空白）。
"""

from __future__ import annotations

import json
from collections.abc import Iterable


def format_piliplus(uids: Iterable[int]) -> bytes:
    """把 UID 序列序列化为 PiliPlus 可导入的 JSON bytes。

    - 去重并按升序排列；
    - 紧凑格式（无多余空白），末尾不带换行，输出稳定可复现。
    """
    unique = sorted({int(u) for u in uids})
    text = json.dumps(unique, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8")
