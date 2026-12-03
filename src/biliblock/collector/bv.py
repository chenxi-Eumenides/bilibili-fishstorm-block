"""BV 号与 AV 号互转（纯算法，不依赖 view 接口）。

GitHub Actions 等机房 IP 会被 `view` 接口 412 拦截，但评论接口正常；
用本模块可直接算出 aid，避免第一个请求就失败。
"""
from __future__ import annotations

import re

_BASE = 58
_XOR = 23442827791579
_MASK = 2251799813685247
# 58 进制字母表（不是普通 base58，按 B 站 BV 算法固定顺序）
_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
_BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")

assert len(_ALPHABET) == _BASE


def bvid_to_aid(bvid: str) -> int:
    """把 BV 号转换成 AV 号（oid）。

    非标准 BV 号（长度/字符不符）抛 ValueError，由调用方决定是否回退到接口。
    """
    if not _BVID_RE.match(bvid):
        raise ValueError(f"invalid bvid: {bvid!r}")
    chars = list(bvid)
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    value = 0
    for ch in chars[3:]:
        value = value * _BASE + _ALPHABET.index(ch)
    return (value & _MASK) ^ _XOR
