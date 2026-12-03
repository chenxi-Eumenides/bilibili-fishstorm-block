"""规则加载与校验测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from biliblock.rules import load_rules

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = PROJECT_ROOT / "config" / "rules.yaml"

# 最小合法规则骨架，供非法用例在此基础上改坏
VALID_TEMPLATE = """\
schema_version: 1
rule_version: "0.0.1"
thresholds: {confirm: 10, suspect: 7}
scoring: {dynamic_limit: 3, max_dynamic_bonus: 7, max_signature_bonus: 0}
fields: [level, name, comment]
rules:
  - id: r1
    field: name
    weight: 1
    regex: "a"
  - id: r2
    field: comment
    weight: 2
    regex: "b"
"""


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "rules.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_load_real_rules() -> None:
    """真实 config/rules.yaml 加载成功且阈值/字段与旧脚本一致。"""
    rs = load_rules(RULES_PATH)
    assert rs.version == "1.0.0"
    assert (rs.confirm, rs.suspect) == (10, 7)
    assert rs.dynamic_limit == 3
    assert (rs.max_dynamic_bonus, rs.max_signature_bonus) == (7, 0)
    assert rs.fields == ("level", "name", "comment", "dynamic", "signature", "uid")
    ids = [r.id for r in rs.rules]
    assert len(ids) == len(set(ids))
    assert "lv_le2" in ids and "cmt_10_bracket" in ids and "dyn_bracket" in ids
    # level 的 test 规则解析正确
    lv = next(r for r in rs.rules if r.id == "lv_le2")
    assert lv.test == ("lte", 2)
    lv3 = next(r for r in rs.rules if r.id == "lv_eq3")
    assert lv3.test == ("eq", 3)


def test_load_missing_thresholds(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace("thresholds: {confirm: 10, suspect: 7}\n", ""))
    with pytest.raises(ValueError, match="thresholds"):
        load_rules(p)


def test_duplicate_rule_id(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace("id: r2", "id: r1"))
    with pytest.raises(ValueError, match="重复"):
        load_rules(p)


def test_invalid_regex(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace('regex: "a"', 'regex: "["'))
    with pytest.raises(ValueError, match="regex"):
        load_rules(p)


def test_negative_weight(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace("weight: 1", "weight: -1"))
    with pytest.raises(ValueError, match="weight"):
        load_rules(p)


def test_field_not_in_fields(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace("field: name", "field: nickname"))
    with pytest.raises(ValueError, match="nickname"):
        load_rules(p)


def test_bad_test_op(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        VALID_TEMPLATE.replace(
            "  - id: r2",
            "  - id: bad_op\n    field: level\n    weight: 3\n"
            "    test: {op: gt, value: 2}\n  - id: r2",
        ),
    )
    with pytest.raises(ValueError, match="test.op"):
        load_rules(p)


def test_test_only_for_level(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        VALID_TEMPLATE.replace(
            "  - id: r2",
            "  - id: bad_field\n    field: name\n    weight: 3\n"
            "    test: {op: lte, value: 2}\n  - id: r2",
        ),
    )
    with pytest.raises(ValueError, match="level"):
        load_rules(p)


def test_threshold_order_violation(tmp_path: Path) -> None:
    p = _write(tmp_path, VALID_TEMPLATE.replace("confirm: 10, suspect: 7",
                                                "confirm: 5, suspect: 7"))
    with pytest.raises(ValueError, match="confirm"):
        load_rules(p)
