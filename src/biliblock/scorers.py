"""内置评分器实现。"""

from __future__ import annotations

from .registry import register_scorer
from .rules import RuleSet
from .scoring import decide


@register_scorer("rules")
class RuleScorer:
    """基于 config/rules.yaml 的规则评分器。"""

    name = "rules"

    def __init__(self, ruleset: RuleSet) -> None:
        self.ruleset = ruleset
        self.version = ruleset.version

    def evaluate(self, account: dict) -> dict:
        """对单个账号证据计分并返回判定。"""
        return decide(account, self.ruleset)
