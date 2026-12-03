"""PiliPlus 导出格式测试。"""

from __future__ import annotations

import json

from biliblock.exporters.piliplus import format_piliplus


def test_dedup_and_sort() -> None:
    data = format_piliplus([3, 1, 3, 2])
    parsed = json.loads(data)
    assert parsed == [1, 2, 3]


def test_all_elements_are_int() -> None:
    parsed = json.loads(format_piliplus([10, "20", 30]))
    assert all(isinstance(x, int) and not isinstance(x, bool) for x in parsed)
    assert parsed == [10, 20, 30]


def test_stable_output() -> None:
    a = format_piliplus([3, 1, 3, 2])
    b = format_piliplus([2, 3, 1, 1])
    assert a == b


def test_compact_bytes() -> None:
    # 紧凑格式：无空白、末尾无换行
    assert format_piliplus([1, 2]) == b"[1,2]"


def test_empty() -> None:
    assert format_piliplus([]) == b"[]"
