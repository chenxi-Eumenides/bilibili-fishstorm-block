"""CSV / canonical 导出格式测试。"""

from __future__ import annotations

import csv
import io
import json

import pytest

from biliblock.exporters.canonical import format_canonical
from biliblock.exporters.csv import format_csv


def _row(uid: int, **overrides: object) -> dict:
    """构造一行符合数据契约的判定记录，可通过关键字参数覆盖字段。"""
    row: dict = {
        "uid": uid,
        "name": "测试账号",
        "level": 3,
        "verdict": "block",
        "score": 90,
        "matched": [{"id": "level>=5", "weight": 10}],
        "rule_version": "v1",
        "first_seen_at": "2026-01-01T00:00:00+00:00",
        "last_seen_at": "2026-01-02T00:00:00+00:00",
        "source_bvids": [f"BV{uid}"],
        "overridden": False,
    }
    row.update(overrides)
    return row


# ---------- CSV ----------


def test_csv_header_exact() -> None:
    assert format_csv([]) == (
        b"uid,name,level,verdict,score,matched,rule_version,source_bvids"
    )


def test_csv_sorted_by_uid_and_crlf() -> None:
    text = format_csv([_row(3), _row(1), _row(2)]).decode("utf-8")
    lines = text.split("\r\n")
    # 末尾无空行：恰好 4 行（表头 + 3 条记录）
    assert len(lines) == 4
    assert lines[0] == "uid,name,level,verdict,score,matched,rule_version,source_bvids"
    assert [line.split(",")[0] for line in lines[1:]] == ["1", "2", "3"]


def test_csv_source_bvids_joined_by_semicolon() -> None:
    text = format_csv([_row(3, source_bvids=["BVc", "BVa"]), _row(1)]).decode("utf-8")
    lines = text.split("\r\n")
    assert lines[1].endswith("BV1")
    assert lines[2].endswith("BVc;BVa")
    assert "level>=5:10" in lines[1]


def test_csv_roundtrip_fields_match() -> None:
    rows = [
        _row(2, verdict="uncertain", score=50, source_bvids=["BVx", "BVy"]),
        _row(1, verdict="block", score=90),
    ]
    text = format_csv(rows).decode("utf-8")
    parsed = list(csv.reader(io.StringIO(text, newline="")))
    header, body = parsed[0], parsed[1:]
    assert header == [
        "uid",
        "name",
        "level",
        "verdict",
        "score",
        "matched",
        "rule_version",
        "source_bvids",
    ]
    by_uid = {int(r[0]): r for r in body}
    assert by_uid[1] == [
        "1",
        "测试账号",
        "3",
        "block",
        "90",
        "level>=5:10",
        "v1",
        "BV1",
    ]
    assert by_uid[2][3] == "uncertain"
    assert by_uid[2][4] == "50"
    assert by_uid[2][7] == "BVx;BVy"


# ---------- Canonical ----------


def test_canonical_top_level_schema() -> None:
    payload = json.loads(
        format_canonical([_row(1)], generated_at="2026-01-02T03:04:05Z", rule_version="v1")
    )
    assert set(payload) == {"schema_version", "generated_at", "rule_version", "accounts"}
    assert payload["schema_version"] == 1
    assert payload["generated_at"] == "2026-01-02T03:04:05Z"
    assert payload["rule_version"] == "v1"


def test_canonical_account_field_set_excludes_overridden() -> None:
    payload = json.loads(
        format_canonical([_row(7, overridden=True)], generated_at="t", rule_version="v")
    )
    (account,) = payload["accounts"]
    assert set(account) == {
        "uid",
        "verdict",
        "score",
        "first_seen_at",
        "last_seen_at",
        "source_bvids",
    }
    raw = format_canonical([_row(7, overridden=True)], generated_at="t", rule_version="v")
    assert b"overridden" not in raw


def test_canonical_sorted_by_uid() -> None:
    payload = json.loads(
        format_canonical([_row(3), _row(1), _row(2)], generated_at="t", rule_version="v")
    )
    assert [a["uid"] for a in payload["accounts"]] == [1, 2, 3]


def test_canonical_values_preserved() -> None:
    row = _row(2, verdict="visit", score=10, source_bvids=["BVa", "BVb"])
    payload = json.loads(format_canonical([row], generated_at="g", rule_version="r"))
    account = payload["accounts"][0]
    assert account["uid"] == 2
    assert account["verdict"] == "visit"
    assert account["score"] == 10
    assert account["first_seen_at"] == row["first_seen_at"]
    assert account["last_seen_at"] == row["last_seen_at"]
    assert account["source_bvids"] == ["BVa", "BVb"]


def test_canonical_formatting_properties() -> None:
    # indent=2、ensure_ascii=False、末尾恰好一个换行
    row = _row(1, source_bvids=["哔哩哔哩"])
    data = format_canonical([row], generated_at="t", rule_version="v")
    assert data.endswith(b"\n")
    assert not data.endswith(b"\n\n")
    assert '\n  "schema_version"' in data.decode("utf-8")
    assert "哔哩哔哩".encode() in data


def test_canonical_empty_input() -> None:
    payload = json.loads(format_canonical([], generated_at="t", rule_version="v"))
    assert payload["accounts"] == []


def test_canonical_missing_field_raises() -> None:
    with pytest.raises(KeyError):
        format_canonical([{"uid": 1}], generated_at="t", rule_version="v")
