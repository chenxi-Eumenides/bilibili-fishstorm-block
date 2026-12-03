"""规则文件（config/rules.yaml）的加载与校验。

校验失败一律抛 ValueError，错误信息带上下文便于定位。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

# test 比较仅支持这两种操作符，且只允许用于 level 字段（与旧脚本一致）
_ALLOWED_TEST_OPS = ("lte", "eq")
_TEST_ONLY_FIELD = "level"


@dataclass(frozen=True)
class Rule:
    """单条评分规则。regex 与 test 二选一：test 用于数值比较，regex 用于文本匹配。"""

    id: str
    field: str
    weight: int
    regex: str | None = None
    test: tuple[str, int] | None = None


@dataclass(frozen=True)
class RuleSet:
    """规则全集：阈值、partial 上界参数、字段顺序与规则列表。"""

    version: str
    confirm: int
    suspect: int
    dynamic_limit: int
    max_dynamic_bonus: int
    max_signature_bonus: int
    fields: tuple[str, ...]
    rules: tuple[Rule, ...]


def _require(mapping: dict, key: str, ctx: str) -> object:
    """取必填键，缺失时抛 ValueError。"""
    if key not in mapping:
        raise ValueError(f"{ctx}: 缺少必填键 {key!r}")
    return mapping[key]


def _require_int(mapping: dict, key: str, ctx: str) -> int:
    """取必填且必须是非 bool 整数的键。"""
    v = _require(mapping, key, ctx)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError(f"{ctx}: {key!r} 必须是整数，实际为 {v!r}")
    return v


def _parse_rule(raw: object, fields: tuple[str, ...], index: int) -> Rule:
    """解析并校验单条规则。"""
    ctx = f"rules[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: 规则必须是映射，实际为 {raw!r}")
    rid = _require(raw, "id", ctx)
    if not isinstance(rid, str) or not rid:
        raise ValueError(f"{ctx}: id 必须是非空字符串")
    field = _require(raw, "field", ctx)
    if not isinstance(field, str) or field not in fields:
        raise ValueError(f"{ctx}: field {field!r} 不在 fields {list(fields)} 中")
    weight = _require_int(raw, "weight", ctx)
    if weight < 0:
        raise ValueError(f"{ctx}: weight 必须是非负整数，实际为 {weight}")

    regex = raw.get("regex")
    test = raw.get("test")
    if regex is not None and test is not None:
        raise ValueError(f"{ctx}: regex 与 test 不能同时存在")
    if regex is not None:
        if not isinstance(regex, str):
            raise ValueError(f"{ctx}: regex 必须是字符串")
        try:
            re.compile(regex)
        except re.error as e:
            raise ValueError(f"{ctx}: regex 编译失败 {regex!r}: {e}") from e
        return Rule(id=rid, field=field, weight=weight, regex=regex)
    if test is not None:
        if not isinstance(test, dict):
            raise ValueError(f"{ctx}: test 必须是映射 {{op, value}}")
        op = test.get("op")
        value = test.get("value")
        if op not in _ALLOWED_TEST_OPS:
            raise ValueError(
                f"{ctx}: test.op 只允许 {_ALLOWED_TEST_OPS}，实际为 {op!r}")
        if field != _TEST_ONLY_FIELD:
            raise ValueError(f"{ctx}: test 只允许用于 {_TEST_ONLY_FIELD} 字段，实际为 {field!r}")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{ctx}: test.value 必须是整数，实际为 {value!r}")
        return Rule(id=rid, field=field, weight=weight, test=(op, value))
    raise ValueError(f"{ctx}: 必须提供 regex 或 test 之一")


def load_rules(path: str | Path = "config/rules.yaml") -> RuleSet:
    """加载并校验规则文件，返回 RuleSet。"""
    p = Path(path)
    with open(p, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{p}: 顶层必须是映射")

    # ---- 阈值：confirm > suspect > 0 ----
    thresholds = _require(data, "thresholds", str(p))
    if not isinstance(thresholds, dict):
        raise ValueError(f"{p}: thresholds 必须是映射")
    confirm = _require_int(thresholds, "confirm", f"{p}: thresholds")
    suspect = _require_int(thresholds, "suspect", f"{p}: thresholds")
    if not (confirm > suspect > 0):
        raise ValueError(f"{p}: 阈值必须满足 confirm({confirm}) > suspect({suspect}) > 0")

    # ---- scoring 参数 ----
    scoring = _require(data, "scoring", str(p))
    if not isinstance(scoring, dict):
        raise ValueError(f"{p}: scoring 必须是映射")
    dynamic_limit = _require_int(scoring, "dynamic_limit", f"{p}: scoring")
    max_dynamic_bonus = _require_int(scoring, "max_dynamic_bonus", f"{p}: scoring")
    max_signature_bonus = _require_int(scoring, "max_signature_bonus", f"{p}: scoring")

    # ---- 字段顺序（决定计分顺序，需与旧脚本 FIELD_ORDER 一致）----
    fields_raw = _require(data, "fields", str(p))
    if (isinstance(fields_raw, list)
            and all(isinstance(x, str) and x for x in fields_raw)):
        fields = tuple(fields_raw)
    else:
        raise ValueError(f"{p}: fields 必须是非空字符串列表")

    # ---- 规则列表：id 唯一 + 单条校验 ----
    rules_raw = _require(data, "rules", str(p))
    if not isinstance(rules_raw, list) or not rules_raw:
        raise ValueError(f"{p}: rules 必须是非空列表")
    rules: list[Rule] = []
    seen_ids: set[str] = set()
    for i, raw in enumerate(rules_raw):
        rule = _parse_rule(raw, fields, i)
        if rule.id in seen_ids:
            raise ValueError(f"{p}: 规则 id 重复: {rule.id!r}")
        seen_ids.add(rule.id)
        rules.append(rule)

    version = data.get("rule_version", "")
    if not isinstance(version, str):
        raise ValueError(f"{p}: rule_version 必须是字符串")

    return RuleSet(
        version=version,
        confirm=confirm,
        suspect=suspect,
        dynamic_limit=dynamic_limit,
        max_dynamic_bonus=max_dynamic_bonus,
        max_signature_bonus=max_signature_bonus,
        fields=fields,
        rules=tuple(rules),
    )
