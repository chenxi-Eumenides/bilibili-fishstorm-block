"""CSV 导出格式。

输出 UTF-8 编码的 CSV 文本：表头固定，`source_bvids` 列以分号连接，
行尾为 csv 模块惯用的 CRLF，末尾不附带空行。
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence

# 固定表头，与数据契约字段一一对应
_HEADER = (
    "uid",
    "name",
    "level",
    "verdict",
    "score",
    "matched",
    "rule_version",
    "source_bvids",
)


def _matched_text(matched: object) -> str:
    """把 matched 规则列表转成 ``id:weight;id:weight`` 文本。"""
    if not matched:
        return ""
    if isinstance(matched, str):
        return matched
    if not isinstance(matched, (list, tuple)):
        return ""
    parts: list[str] = []
    for item in matched:
        if isinstance(item, Mapping):
            rid = item.get("id", "")
            weight = item.get("weight")
            parts.append(f"{rid}:{weight}" if weight is not None else str(rid))
        else:
            parts.append(str(item))
    return ";".join(parts)


def format_csv(rows: Sequence[Mapping]) -> bytes:
    """把判定行序列化为 CSV bytes。

    - 按 uid 升序排列（formatter 不过滤、不改判定）；
    - `source_bvids` 以 ``;`` 连接为单个字段；
    - CRLF 行尾、末尾无空行，输出稳定可复现；
    - 空输入只返回表头。
    """
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)  # 默认 lineterminator="\r\n"
    writer.writerow(_HEADER)
    for row in sorted(rows, key=lambda r: int(r["uid"])):
        writer.writerow(
            (
                row["uid"],
                row.get("name", ""),
                "" if row.get("level") is None else row["level"],
                row["verdict"],
                row["score"],
                _matched_text(row.get("matched")),
                row.get("rule_version", ""),
                ";".join(row["source_bvids"]),
            )
        )
    # 去掉末尾行分隔符，避免出现多余空行
    text = buffer.getvalue()
    if text.endswith("\r\n"):
        text = text[:-2]
    return text.encode("utf-8")
