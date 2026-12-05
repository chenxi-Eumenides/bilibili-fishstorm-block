"""Bilimiao 文本备份格式测试。"""

from __future__ import annotations

from biliblock.exporters.bilimiao import format_bilimiao


def _row(uid: int, name: str = "") -> dict:
    return {
        "uid": uid,
        "name": name,
        "verdict": "block",
        "score": 10,
        "first_seen_at": "2026-01-01T00:00:00Z",
        "last_seen_at": "2026-01-02T00:00:00Z",
        "source_bvids": ["BV1"],
    }


def test_header_and_empty_sections() -> None:
    text = format_bilimiao([], generated_at="2026-12-05T00:00:00Z").decode()
    assert text.startswith("# bilimiao filter backup\n# version: 1.0\n")
    assert "# exportedAt: 2026-12-05T00:00:00Z\n" in text
    assert "## WORDS ##\n\n## UPPERS ##\n\n## TAGS ##\n" in text


def test_uid_only_keeps_leading_tab() -> None:
    text = format_bilimiao([_row(123)]).decode()
    assert "## UPPERS ##\n\tuid=123\n\n## TAGS ##" in text


def test_sorted_and_escaped_name() -> None:
    rows = [_row(2, "A B#C\\D\tE"), _row(1, "#开头")]
    text = format_bilimiao(rows).decode()
    assert "\tuid=1" in text  # 无昵称的 1 仍按 uid 排序在前？下面覆盖
    # 1 有昵称 "#开头"，应转义行首 #
    assert "\\#开头\tuid=1" in text
    assert "A\\ B#C\\\\D\\tE\tuid=2" in text
    # 2 在 1 之后
    assert text.index("uid=1") < text.index("uid=2")


def test_duplicate_uid_kept_once() -> None:
    text = format_bilimiao([_row(1, "A"), _row(1, "B")]).decode()
    uppers = text.split("## UPPERS ##", 1)[1].split("## TAGS ##", 1)[0]
    assert uppers.count("uid=1") == 1
    assert "A\tuid=1" in uppers
