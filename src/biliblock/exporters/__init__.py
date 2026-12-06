"""黑名单导出器与注册表。

所有 formatter 输入统一为导出行列表（uid/verdict/score/first_seen_at/
last_seen_at/source_bvids/overridden），由注册表统一按名称查找与命名文件。
"""

from __future__ import annotations

from ..registry import register_exporter
from .bilimiao import format_bilimiao as _format_bilimiao
from .canonical import format_canonical as _format_canonical
from .csv import format_csv as _format_csv
from .csv_comments import format_csv_comments as _format_csv_comments
from .piliplus import format_piliplus as _format_piliplus

__all__ = [
    "format_bilimiao",
    "format_canonical",
    "format_csv",
    "format_csv_comments",
    "format_piliplus",
]


@register_exporter("piliplus", software="piliplus", extension=".json")
def export_piliplus(rows, **_kwargs) -> bytes:
    """PiliPlus 本地黑名单：纯 int JSON 数组。"""
    return _format_piliplus([row["uid"] for row in rows])


@register_exporter("bilimiao", software="bilimiao", extension=".txt")
def export_bilimiao(rows, *, generated_at="", **_kwargs) -> bytes:
    """Bilimiao 屏蔽设置备份：纯文本 UPPERS 段。"""
    return _format_bilimiao(rows, generated_at=generated_at)


@register_exporter("csv", software="biliblock", extension=".csv")
def export_csv(rows, **_kwargs) -> bytes:
    """CSV：便于人工审阅与其他工具消费。"""
    return _format_csv(rows)


@register_exporter("csv-comments", software="biliblock", extension=".csv", suffix="_comments")
def export_csv_comments(rows, *, conn=None, rule_version, **_kwargs) -> bytes:
    """评论级全信息 CSV：一条评论一行。"""
    return _format_csv_comments(rows, conn=conn, rule_version=rule_version)


@register_exporter("canonical", software="biliblock", extension=".json")
def export_canonical(rows, *, generated_at: str, rule_version: str, **_kwargs) -> bytes:
    """canonical JSON：带 schema 版本与规则版本，供扩展格式使用。"""
    return _format_canonical(rows, generated_at=generated_at, rule_version=rule_version)


@register_exporter("piliplus-new", software="piliplus", extension=".json", suffix="_new")
def export_piliplus_new(rows, *, new_rows=None, **_kwargs) -> bytes:
    """本次新发现的 UID（26 小时内首次出现），便于每日增量导入。"""
    return _format_piliplus([row["uid"] for row in (new_rows or [])])


# 保持旧导入路径可用
format_bilimiao = _format_bilimiao
format_canonical = _format_canonical
format_csv = _format_csv
format_csv_comments = _format_csv_comments
format_piliplus = _format_piliplus
