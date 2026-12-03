"""评分引擎回归测试：用例全部迁移自旧脚本 piliblock.py 的 cmd_selftest。"""

from __future__ import annotations

from pathlib import Path

import pytest

from biliblock.rules import RuleSet, load_rules
from biliblock.scoring import decide, norm_level, norm_uid, partial_score, score

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = PROJECT_ROOT / "config" / "rules.yaml"


@pytest.fixture(scope="module")
def ruleset() -> RuleSet:
    return load_rules(RULES_PATH)


# ---- 旧脚本 rule_cases：单条评论的命中分 ----
# (说明, 评论文本, 期望分数)
RULE_CASES = [
    ("不是xx是xx（无逗号）", "不是AI是真人", 7),
    ("不是xx，是xx（有逗号）", "不是AI，是真人", 7),
    ("这xx我认", "这操作我认", 7),
    ("这xx，我认", "这操作，我认", 7),
    ("比xx实在", "比评测实在", 8),  # 7 + 实在 1
    ("用得准", "这词用得准", 7),
    ("本喵", "本喵来了", 10),
    ("不过", "不过挺好", 1),
    ("实在", "实在", 1),
]


@pytest.mark.parametrize(("label", "text", "want"), RULE_CASES, ids=[c[0] for c in RULE_CASES])
def test_rule_cases(ruleset: RuleSet, label: str, text: str, want: int) -> None:
    got, matched = score({"comments": [text]}, ruleset)
    assert got == want, f"{label}: 得分 {got}，期望 {want}"
    # 命中列表的分值之和应等于总分
    assert sum(m["weight"] for m in matched) == want


# ---- 旧脚本 cases：完整 decide 断言（verdict + score）----
# (说明, 账号, 期望判定, 期望分数)
DECIDE_CASES = [
    (
        "动态【】→7分可疑（阈值7）",
        {
            "uid": 1,
            "name": "来自火星的处长sama",
            "level": 6,
            "comments": ["抽象派评论 我服"],
            "dynamics": ["【二次元……】…", "【哦花哇哇哟！…", "【打电动时间dao】…"],
        },
        "uncertain",
        7,
    ),
    (
        "名称+等级+评论叠加→35分拉黑",
        {
            "uid": 2,
            "name": "家的肥鱼",
            "level": 2,
            "comments": ["这AI比人还像人", "文案——不是人写的"],
            "dynamics": ["今天天气不错"],
        },
        "block",
        35,
    ),
    (
        "部分字段→8分待补",
        {"uid": 3, "name": "小鲸", "level": 6, "comments": ["本鱼不同意"]},
        "visit",
        8,
    ),
    (
        "已visited→不再待补",
        {
            "uid": 4,
            "name": "小鲸",
            "level": 6,
            "comments": ["本鱼不同意"],
            "dynamics": [],
            "visited": True,
        },
        "uncertain",
        8,
    ),
    (
        "繁体魚→3分",
        {
            "uid": 5,
            "name": "大肥魚-",
            "level": 4,
            "comments": ["操作菜先係實機演示嘅靈魂"],
            "dynamics": [],
        },
        "visit",
        3,
    ),
]


@pytest.mark.parametrize(
    ("label", "account", "want_verdict", "want_score"),
    DECIDE_CASES,
    ids=[c[0] for c in DECIDE_CASES],
)
def test_decide_cases(
    ruleset: RuleSet, label: str, account: dict, want_verdict: str, want_score: int
) -> None:
    d = decide(account, ruleset)
    assert d["verdict"] == want_verdict, f"{label}: verdict={d['verdict']}"
    assert d["score"] == want_score, f"{label}: score={d['score']}"
    assert d["stage"] in ("full", "partial", "review")
    assert set(d) == {"uid", "verdict", "score", "matched", "stage"}


# ---- 旧脚本 norm_uid / norm_level 用例 ----
@pytest.mark.parametrize(
    ("label", "got", "want"),
    [
        ("遮罩 uid 不截尾号", norm_uid("«银行卡 ****5319»"), (None, "«银行卡 ****5319»")),
        ("数字串 uid", norm_uid("181091232"), (181091232, None)),
        ("等级文本归一", norm_level("硬核6级"), 6),
    ],
    ids=["masked-uid", "digit-uid", "text-level"],
)
def test_norm(label: str, got: tuple, want: tuple) -> None:
    assert got == want, f"{label}: {got!r}"


# ---- 补充：partial_score 与 review 优先（旧脚本语义的边界覆盖）----
def test_partial_score_ignores_dynamic_and_signature(ruleset: RuleSet) -> None:
    acct = {
        "level": 2,
        "name": "肥鱼",
        "comments": ["本鱼"],
        "dynamics": ["【命中】x"],
        "signature": "签名",
    }
    p, _ = partial_score(acct, ruleset)
    # level(7) + name(肥鱼 10 + 鱼 3) + 本鱼(5) = 25，动态/签名不参与
    assert p == 25


def test_decide_review_overrides(ruleset: RuleSet) -> None:
    # review=pass 时即使分数极高也放行，stage=review
    acct = {
        "uid": 9,
        "name": "家的肥鱼",
        "level": 2,
        "comments": ["这AI比人还像人"],
        "dynamics": ["【命中】x"],
        "review": "pass",
    }
    d = decide(acct, ruleset)
    assert d["verdict"] == "pass" and d["stage"] == "review"


def test_decide_matched_ids(ruleset: RuleSet) -> None:
    # 35 分用例的命中集合：名称三条 + 等级一条 + 评论一条
    acct = {
        "uid": 2,
        "name": "家的肥鱼",
        "level": 2,
        "comments": ["这AI比人还像人"],
        "dynamics": ["今天天气不错"],
    }
    d = decide(acct, ruleset)
    ids = [m["id"] for m in d["matched"]]
    assert set(ids) == {"name_10", "name_5", "name_3", "lv_le2", "cmt_10_bi_hai"}
