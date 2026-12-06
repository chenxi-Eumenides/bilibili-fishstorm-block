"""评论级全信息 CSV 导出。

与主 CSV（一个账号一行）不同，这份文件**一条评论一行**，重复展示该评论
所属账号、判定、视频、观察、覆盖和申诉信息，适合人工核查证据。

只导出当前选中名单中的 UID；没有评论的历史归档 UID 不会出现在这里。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections.abc import Mapping, Sequence

from .csv import _matched_text

_HEADER = (
    "uid",
    "name",
    "level",
    "signature",
    "verdict",
    "score",
    "matched",
    "rule_version",
    "computed_at",
    "first_seen_at",
    "last_seen_at",
    "overridden",
    "override_decision",
    "override_reason",
    "appeal_count",
    "appeal_permanent",
    "appeal_pending",
    "archived",
    "aid",
    "bvid",
    "video_source",
    "video_status",
    "video_last_checked_at",
    "observation_count",
    "comment_id",
    "root_rpid",
    "comment_text",
    "comment_created_at",
    "comment_first_run_id",
    "comment_last_seen_at",
)

_CHUNK = 500


def _bool(value: object) -> str:
    """CSV 中用 true/false，避免 0/1 歧义。"""
    return "true" if value else "false"


def _query_chunk(
    conn: sqlite3.Connection, rule_version: str, uids: list[int]
) -> list[sqlite3.Row]:
    """查询一批 UID 的评论及关联信息。"""
    placeholders = ",".join("?" * len(uids))
    sql = f"""
        SELECT c.comment_id, c.uid, c.bvid, c.root_rpid, c.text AS comment_text,
               c.created_at AS comment_created_at,
               c.first_run_id AS comment_first_run_id,
               c.last_seen_at AS comment_last_seen_at,
               a.latest_name, a.latest_level, a.latest_signature,
               a.first_seen_at, a.last_seen_at,
               v.score AS auto_score, v.verdict AS auto_verdict,
               v.matched_json, v.rule_version AS auto_rule_version,
               v.computed_at,
               m.decision AS override_decision, m.reason AS override_reason,
               ap.count AS appeal_count, ap.permanent AS appeal_permanent,
               ap.pending AS appeal_pending,
               vid.aid, vid.source AS video_source, vid.status AS video_status,
               vid.last_checked_at AS video_last_checked_at,
               (SELECT COUNT(*) FROM observations o WHERE o.uid = c.uid)
                   AS observation_count,
               EXISTS(SELECT 1 FROM blocked_uids b WHERE b.uid = c.uid) AS archived
        FROM comments c
        JOIN accounts a ON a.uid = c.uid
        LEFT JOIN verdicts v ON v.uid = c.uid AND v.rule_version = ?
        LEFT JOIN manual_overrides m ON m.uid = c.uid
        LEFT JOIN appeals ap ON ap.uid = c.uid
        LEFT JOIN videos vid ON vid.bvid = c.bvid
        WHERE c.uid IN ({placeholders})
        ORDER BY c.uid ASC, c.bvid ASC, c.comment_id ASC
    """
    return list(conn.execute(sql, (rule_version, *uids)))


def format_csv_comments(
    rows: Sequence[Mapping],
    *,
    conn: sqlite3.Connection | None,
    rule_version: str,
    **_kwargs,
) -> bytes:
    """把选中账号的评论导出为一条评论一行的全信息 CSV。"""
    selected = {int(row["uid"]): row for row in rows}
    if conn is None or not selected:
        return (",".join(_HEADER)).encode("utf-8")

    uids = sorted(selected)
    records: list[tuple] = []
    for start in range(0, len(uids), _CHUNK):
        for row in _query_chunk(conn, rule_version, uids[start : start + _CHUNK]):
            uid = int(row["uid"])
            base = selected[uid]
            try:
                matched = json.loads(row["matched_json"]) if row["matched_json"] else []
            except (TypeError, ValueError):
                matched = []
            records.append(
                (
                    uid,
                    row["latest_name"] or base.get("name", ""),
                    "" if row["latest_level"] is None else row["latest_level"],
                    row["latest_signature"] or "",
                    base.get("verdict", row["auto_verdict"] or ""),
                    base.get("score", row["auto_score"] or 0),
                    _matched_text(matched),
                    base.get("rule_version") or row["auto_rule_version"] or rule_version,
                    row["computed_at"] or "",
                    row["first_seen_at"],
                    row["last_seen_at"],
                    _bool(base.get("overridden", False)),
                    row["override_decision"] or "",
                    row["override_reason"] or "",
                    int(row["appeal_count"] or 0),
                    _bool(row["appeal_permanent"]),
                    _bool(row["appeal_pending"]),
                    _bool(row["archived"]),
                    "" if row["aid"] is None else row["aid"],
                    row["bvid"],
                    row["video_source"] or "",
                    row["video_status"] or "",
                    row["video_last_checked_at"] or "",
                    int(row["observation_count"] or 0),
                    row["comment_id"],
                    row["root_rpid"] or "",
                    row["comment_text"],
                    row["comment_created_at"] or "",
                    row["comment_first_run_id"],
                    row["comment_last_seen_at"],
                )
            )

    records.sort(key=lambda r: (int(r[0]), str(r[19]), str(r[24])))
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(_HEADER)
    writer.writerows(records)
    text = buffer.getvalue()
    if text.endswith("\r\n"):
        text = text[:-2]
    return text.encode("utf-8")
