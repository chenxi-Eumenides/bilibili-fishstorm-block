"""Canonical JSON 导出格式。

自描述的规范快照：包含 schema 版本、生成时间、规则版本，
以及按 uid 升序排列的账号判定列表。
只保留数据契约字段，不输出导出过程元数据（如 overridden）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

SCHEMA_VERSION = 1

# 每个账号导出的字段集合（刻意不含 overridden）
_ACCOUNT_FIELDS = (
    "uid",
    "verdict",
    "score",
    "first_seen_at",
    "last_seen_at",
    "source_bvids",
)


def format_canonical(rows: Sequence[Mapping], *, generated_at: str, rule_version: str) -> bytes:
    """把判定行序列化为 canonical JSON bytes。

    - 按 uid 升序排列（formatter 不过滤、不改判定）；
    - ``ensure_ascii=False``、``indent=2``，末尾一个换行，输出稳定可复现；
    - 每行必须是包含全部契约字段的映射，缺失字段抛 KeyError。
    """
    accounts = [
        {field: row[field] for field in _ACCOUNT_FIELDS}
        for row in sorted(rows, key=lambda r: int(r["uid"]))
    ]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "rule_version": rule_version,
        "accounts": accounts,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return (text + "\n").encode("utf-8")
