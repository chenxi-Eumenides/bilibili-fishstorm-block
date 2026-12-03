"""账号评分引擎：移植自旧脚本 piliblock.py 的 Engine 类。

计分口径（与旧脚本一致）：
  - 按 ruleset.fields 的顺序遍历字段，只计 weight > 0 的规则；
  - comment 字段：对每条评论分别计分，取最高分评论的命中集合；
  - dynamic 字段：只看前 dynamic_limit 条动态，同规则命中去重后累加；
  - 其余标量字段：命中即累加。
"""

from __future__ import annotations

import re
from typing import Any

from .rules import Rule, RuleSet


def norm_uid(value: Any) -> tuple[int | None, str | None]:
    """UID 归一：纯数字转 int；遮罩串（如 «银行卡 ****5319»）返回 (None, 原文)。"""
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, int):
        return value, None
    s = str(value).strip()
    if s.isdigit():
        return int(s), None
    return None, (s or None)


def norm_level(value: Any) -> int | None:
    """等级归一：数值直接取整；文本取其中第一个连续数字（如「硬核6级」→ 6）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"\d+", str(value))
    return int(m.group()) if m else None


def _hit(rule: Rule, value: Any) -> bool:
    """单规则单值是否命中。None 一律不命中（与旧脚本 _hit 一致）。"""
    if value is None:
        return False
    if rule.test is not None:
        op, num = rule.test
        if not isinstance(value, (int, float)):
            return False
        return value <= num if op == "lte" else value == num
    assert rule.regex is not None, "规则必须带 regex 或 test"
    return re.search(rule.regex, str(value)) is not None


def _weights(field_rules: list[Rule]) -> dict[str, int]:
    return {r.id: r.weight for r in field_rules}


def score(account: dict, ruleset: RuleSet) -> tuple[int, list[dict]]:
    """全量计分：返回 (总分, 命中列表 [{"id", "weight"}, ...])。"""
    total = 0
    matched: list[dict] = []
    for field in ruleset.fields:
        field_rules = [r for r in ruleset.rules if r.field == field and r.weight > 0]
        if not field_rules:
            continue
        weights = _weights(field_rules)
        if field == "comment":
            # 多条评论取最高分的那一条评论的命中集合
            best, ids = 0, []
            for c in account.get("comments") or []:
                s, hit = 0, []
                for r in field_rules:
                    if _hit(r, c):
                        s += r.weight
                        hit.append(r.id)
                if s > best:
                    best, ids = s, hit
            total += best
            matched.extend({"id": i, "weight": weights[i]} for i in ids)
        elif field == "dynamic":
            # 只看前 dynamic_limit 条动态，同规则只计一次
            hit_ids: list[str] = []
            for d in (account.get("dynamics") or [])[: ruleset.dynamic_limit]:
                for r in field_rules:
                    if _hit(r, d) and r.id not in hit_ids:
                        total += r.weight
                        hit_ids.append(r.id)
            matched.extend({"id": i, "weight": weights[i]} for i in hit_ids)
        else:
            for r in field_rules:
                if _hit(r, account.get(field)):
                    total += r.weight
                    matched.append({"id": r.id, "weight": r.weight})
    return total, matched


def partial_score(account: dict, ruleset: RuleSet) -> tuple[int, list[dict]]:
    """部分计分：只用 level / name / comments 三个字段。"""
    return score(
        {
            "level": account.get("level"),
            "name": account.get("name"),
            "comments": account.get("comments"),
        },
        ruleset,
    )


def decide(account: dict, ruleset: RuleSet) -> dict:
    """综合判定，返回 {"uid", "verdict", "score", "matched", "stage"}。

    verdict ∈ block / uncertain / pass / visit：
      - review 字段为 block/pass 时优先采用（stage=review）；
      - 有 visited、签名非 None 或动态非空 → full 判定（block/uncertain/pass）；
      - 否则 partial 判定：>= confirm 直接 block；
        p==0 或 上界(p+动态/签名加成上限) < suspect → pass；
        其余 → visit（需要补充动态/签名再判定）。
    """
    uid = account.get("uid")

    # 人工复核结果优先于自动判定
    review = account.get("review")
    if review in ("block", "pass"):
        s, m = score(account, ruleset)
        return {"uid": uid, "verdict": review, "score": s, "matched": m, "stage": "review"}

    # 是否具备全量判定条件
    full = (
        bool(account.get("visited"))
        or account.get("signature") is not None
        or bool(account.get("dynamics"))
    )
    if full:
        s, m = score(account, ruleset)
        if s >= ruleset.confirm:
            verdict = "block"
        elif s >= ruleset.suspect:
            verdict = "uncertain"
        else:
            verdict = "pass"
        return {"uid": uid, "verdict": verdict, "score": s, "matched": m, "stage": "full"}

    # 部分字段判定
    p, pm = partial_score(account, ruleset)
    if p >= ruleset.confirm:
        return {"uid": uid, "verdict": "block", "score": p, "matched": pm, "stage": "partial"}
    upper = p + ruleset.max_dynamic_bonus + ruleset.max_signature_bonus
    if p == 0 or upper < ruleset.suspect:
        return {"uid": uid, "verdict": "pass", "score": p, "matched": pm, "stage": "partial"}
    return {"uid": uid, "verdict": "visit", "score": p, "matched": pm, "stage": "partial"}
