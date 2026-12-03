"""BV→AV 纯算法转换测试。"""
from __future__ import annotations

import pytest

from biliblock.collector.bv import bvid_to_aid


@pytest.mark.parametrize(
    ("bvid", "aid"),
    [
        ("BV1Y11kzrEMd", 117715977177853),
        ("BV1FR1azREux", 117709484335040),
        ("BV1GJ411x7h7", 80433022),
    ],
)
def test_bvid_to_aid_known_pairs(bvid: str, aid: int) -> None:
    assert bvid_to_aid(bvid) == aid


@pytest.mark.parametrize("bad", ["", "BV123", "av123", "BV1Y11kzrEM!", "bv1Y11kzrEMd"])
def test_bvid_to_aid_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        bvid_to_aid(bad)
