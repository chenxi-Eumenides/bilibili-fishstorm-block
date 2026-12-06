"""仓储层：SQLite 的全部读写集中在这里。

约定：
- 所有 SQL 一律 ``?`` 占位参数化，不拼接任何用户输入；
  唯一的「拼接」只有固定数量的 ``?`` 占位符串（IN 分块查询），值仍走参数；
- 单语句写入函数各自提交；``save_collection`` 用 ``with conn`` 保证多表写入原子性；
- 时间戳统一为 :func:`biliblock.db.utcnow` 的 ISO8601 格式（秒级、Z 后缀）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from itertools import groupby

from .db import utcnow
from .domain import AccountRecord, CommentRecord, VideoCollection

_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"

# IN 查询分块大小：避免超长 SQL，同时远低于 SQLite 默认 999 的变量上限
_CHUNK = 500

# 评分引擎取用的最大评论条数（最近优先）
_MAX_SCORING_COMMENTS = 20

# 申诉：累计 N 次后永久排除；每次记录后在下一次导出移出（pending）
_APPEAL_PERMANENT_COUNT = 3

# list_due_videos 的默认状态集：排除 in_progress / blocked
# （进行中的不该重复排队，blocked 是人工封存、不再自动采集）
_DUE_STATUSES_DEFAULT: tuple[str, ...] = ("queued", "partial", "failed", "complete")


def _iso_from_epoch(value: int | str | None) -> str | None:
    """epoch 秒 → ISO 字符串；None 原样返回；字符串视为已是 ISO，原样保留。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return datetime.fromtimestamp(int(value), tz=UTC).strftime(_ISO_FMT)


def _dump(obj: object) -> str:
    """dict/list → JSON 文本（键排序、不转义中文），同内容必得同文本。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _row_to_dict(row: sqlite3.Row) -> dict:
    """sqlite3.Row → 普通 dict。"""
    return {key: row[key] for key in row.keys()}


# ---------------------------------------------------------------- 视频


def upsert_video(
    conn: sqlite3.Connection,
    *,
    bvid: str,
    aid: int | None = None,
    requested_by: str | None = None,
    issue_number: int | None = None,
    locator_type: str | None = None,
    locator_value: str | None = None,
    status: str = "queued",
    source: str | None = None,
) -> None:
    """注册/更新视频。重复调用幂等：未提供的字段不覆盖已有值。

    默认状态 ``queued`` 不回退已有状态；显式传入其他状态才覆盖
    （状态流转的主入口是 :func:`update_video_status`）。
    ``source`` 记录登记来源（cli / popular / issue）：传 None 保留旧值，
    即首次登记的来源不会被后续不带你源的调用覆盖。
    """
    now = utcnow()
    conn.execute(
        """
        INSERT INTO videos (bvid, aid, status, requested_at, requested_by, issue_number,
                            locator_type, locator_value, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(bvid) DO UPDATE SET
          aid = COALESCE(excluded.aid, aid),
          requested_by = COALESCE(excluded.requested_by, requested_by),
          issue_number = COALESCE(excluded.issue_number, issue_number),
          locator_type = COALESCE(excluded.locator_type, locator_type),
          locator_value = COALESCE(excluded.locator_value, locator_value),
          source = COALESCE(source, excluded.source),
          status = CASE WHEN excluded.status = 'queued' THEN status
                        ELSE excluded.status END,
          updated_at = excluded.updated_at
        """,
        (
            bvid,
            aid,
            status,
            now,
            requested_by,
            issue_number,
            locator_type,
            locator_value,
            source,
            now,
        ),
    )
    conn.commit()


def update_video_status(
    conn: sqlite3.Connection,
    bvid: str,
    status: str,
    *,
    run_id: str | None = None,
    error_code: str | None = None,
) -> None:
    """更新视频状态；run_id 未提供时保留旧值，error_code 直接覆盖（成功时传 None 即清除）。"""
    conn.execute(
        """
        UPDATE videos
        SET status = ?,
            last_run_id = COALESCE(?, last_run_id),
            last_error_code = ?,
            updated_at = ?
        WHERE bvid = ?
        """,
        (status, run_id, error_code, utcnow(), bvid),
    )
    conn.commit()


def link_issue_video(
    conn: sqlite3.Connection, *, issue_number: int, bvid: str, at: str | None = None
) -> None:
    """把视频关联到 Issue（多对多，重复调用幂等）。"""
    conn.execute(
        "INSERT OR IGNORE INTO issue_videos (issue_number, bvid, created_at) VALUES (?, ?, ?)",
        (issue_number, bvid, at or utcnow()),
    )
    conn.commit()


def issues_for_bvid(conn: sqlite3.Connection, bvid: str) -> list[int]:
    """返回关联到该视频的 Issue 号（升序）。"""
    return [
        int(row[0])
        for row in conn.execute(
            "SELECT issue_number FROM issue_videos WHERE bvid = ? ORDER BY issue_number",
            (bvid,),
        )
    ]


def get_video(conn: sqlite3.Connection, bvid: str) -> dict | None:
    """按 bvid 取视频行，不存在返回 None。"""
    row = conn.execute("SELECT * FROM videos WHERE bvid = ?", (bvid,)).fetchone()
    return _row_to_dict(row) if row else None


def list_videos(
    conn: sqlite3.Connection, *, status: str | None = None, limit: int | None = None
) -> list[dict]:
    """列出视频，按登记时间升序；可按状态过滤、限制条数。

    返回完整行 dict，含 source / last_checked_at / check_count。
    """
    sql = "SELECT * FROM videos"
    params: list[object] = []
    if status is not None:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY requested_at ASC, bvid ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [_row_to_dict(row) for row in conn.execute(sql, params)]


def _parse_iso(value: str) -> datetime:
    """按统一格式解析 UTC 时间戳；格式不符抛 ``ValueError``。

    统一走 ``strptime`` + UTC 语义，不依赖本地时区
    （naive datetime 之间的比较即 UTC 时间的比较）。
    """
    return datetime.strptime(value, _ISO_FMT)


def mark_checked(conn: sqlite3.Connection, bvid: str, *, checked_at: str | None = None) -> None:
    """记录一次采集尝试（成功或失败都算）。

    刷新 ``last_checked_at``、``check_count`` 加一、``updated_at`` 同步更新。
    ``checked_at`` 供测试或补录指定时间，缺省取当前 UTC。
    """
    now = utcnow()
    conn.execute(
        """
        UPDATE videos
        SET last_checked_at = ?,
            check_count = check_count + 1,
            updated_at = ?
        WHERE bvid = ?
        """,
        (checked_at or now, now, bvid),
    )
    conn.commit()


def is_due(conn: sqlite3.Connection, bvid: str, *, min_interval_hours: float) -> bool:
    """判断视频是否到期、需要（重新）检查。

    - 视频不存在或从未检查过（last_checked_at 为 NULL）→ True；
    - last_checked_at 早于 ``now - min_interval_hours`` → True；
    - last_checked_at 是损坏的时间字符串 → True（宁可多查一次也不漏检）。
    时间解析/比较统一按 UTC，与 :func:`biliblock.db.utcnow` 格式一致。
    """
    row = conn.execute(
        "SELECT last_checked_at FROM videos WHERE bvid = ?", (bvid,)
    ).fetchone()
    if row is None or row[0] is None:
        return True
    try:
        last = _parse_iso(str(row[0]))
    except ValueError:
        return True
    threshold = _parse_iso(utcnow()) - timedelta(hours=min_interval_hours)
    return last < threshold


def list_due_videos(
    conn: sqlite3.Connection,
    *,
    min_interval_hours: float,
    limit: int | None = None,
    statuses: tuple[str, ...] = _DUE_STATUSES_DEFAULT,
    sources: tuple[str, ...] | None = None,
) -> list[dict]:
    """列出到期待检查的视频（完整行 dict），供调度器按序消费。

    - 只取指定状态（默认 queued/partial/failed/complete，
      排除 in_progress 与 blocked）；
    - 排序：从未检查过的最优先（``last_checked_at IS NULL DESC``），
      其后按 last_checked_at、requested_at 升序（最久没查的排前面）；
    - 到期判断与 :func:`is_due` 口径一致：NULL、早于阈值、
      或格式损坏（NOT GLOB 统一时间形状）都视为到期；
      时间阈值用 UTC 字符串比较（该格式下字典序即时间序）；
    - sources 非空时只取指定来源（cli/popular/issue）。
    """
    threshold = (_parse_iso(utcnow()) - timedelta(hours=min_interval_hours)).strftime(_ISO_FMT)
    placeholders = ",".join("?" * len(statuses))
    sql = f"""
        SELECT * FROM videos
        WHERE status IN ({placeholders})
          AND (
            last_checked_at IS NULL
            OR last_checked_at < ?
            OR last_checked_at NOT GLOB
               '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z'
          )
    """
    params: list[object] = [*statuses, threshold]
    if sources:
        src_placeholders = ",".join("?" * len(sources))
        sql += f" AND source IN ({src_placeholders})"
        params.extend(sources)
    sql += " ORDER BY last_checked_at IS NULL DESC, last_checked_at ASC, requested_at ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [_row_to_dict(row) for row in conn.execute(sql, params)]


def list_resumable_videos(conn: sqlite3.Connection, *, limit: int | None = None) -> list[dict]:
    """列出采集中断/失败的视频（partial/failed），用于每日先续跑。

    与到期复查不同：这里只关心没跑完的视频，不判断新鲜度。
    """
    sql = """
        SELECT * FROM videos
        WHERE status IN ('partial', 'failed')
        ORDER BY COALESCE(last_checked_at, requested_at) ASC
    """
    params: list[object] = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [_row_to_dict(row) for row in conn.execute(sql, params)]


def count_requests_since(conn: sqlite3.Connection, requested_by: str, since: str) -> int:
    """统计某提交者在 since 之后登记的视频数（用于每日配额）。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE requested_by = ? AND requested_at >= ?",
        (requested_by, since),
    ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------- 运行批次


def start_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    mode: str,
    rule_version: str,
    started_at: str | None = None,
) -> None:
    """登记一次运行批次；同 run_id 重复调用会重置为 running（幂等重启）。"""
    conn.execute(
        """
        INSERT INTO runs (run_id, started_at, finished_at, mode, status, rule_version, summary_json)
        VALUES (?, COALESCE(?, ?), NULL, ?, 'running', ?, '{}')
        ON CONFLICT(run_id) DO UPDATE SET
          started_at = excluded.started_at,
          finished_at = NULL,
          mode = excluded.mode,
          status = 'running',
          rule_version = excluded.rule_version,
          summary_json = '{}'
        """,
        (run_id, started_at, utcnow(), mode, rule_version),
    )
    conn.commit()


def finish_run(conn: sqlite3.Connection, run_id: str, *, status: str, summary: dict) -> None:
    """收尾一次运行批次，写入完成时间、状态与汇总（JSON）。"""
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = ?, summary_json = ? WHERE run_id = ?",
        (utcnow(), status, _dump(summary), run_id),
    )
    conn.commit()


# ---------------------------------------------------------------- 采集落库


def save_collection(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    collection: VideoCollection,
    sampled_at: str | None = None,
) -> dict:
    """把一次采集结果整体落库（单事务、可重复调用、幂等）。

    步骤：
      1. upsert 视频行（aid、status：翻到结尾 → complete，否则 partial）；
      2. upsert 账号（首次写 first_seen_at；之后只刷新快照与 last_seen_at）；
      3. upsert 评论（comment_id 冲突 → 更新 last_seen_at / root_rpid / text）；
      4. 写观察记录 observations（dynamics_json 置 NULL，主键冲突即忽略）。

    返回 ``{"accounts", "comments", "new_comments"}``：
    accounts 为去重后的账号数，comments 为去重后的评论数，
    new_comments 为本次真正新增（此前库中不存在）的评论数。
    """
    ts = sampled_at or utcnow()
    video_status = "complete" if collection.reached_end else "partial"

    # 同一 comment_id 只保留一条（主页与楼中楼可能各出现一次）
    comments: dict[str, CommentRecord] = {c.comment_id: c for c in collection.comments}

    # 账号按 uid 去重（collection.accounts 本身就是 dict，这里再兜底一次）
    by_uid: dict[int, AccountRecord] = {}
    for account in collection.accounts.values():
        by_uid[account.uid] = account
    # 评论作者缺快照时补最小账号行，满足外键约束
    for comment in comments.values():
        if comment.uid not in by_uid:
            by_uid[comment.uid] = AccountRecord(uid=comment.uid)
    accounts = sorted(by_uid.values(), key=lambda a: a.uid)

    # 预先统计「本次真正新增」的评论与账号：分块 IN 查询库中已有的 id
    comment_ids = list(comments)
    existing: set[str] = set()
    for start in range(0, len(comment_ids), _CHUNK):
        chunk = comment_ids[start : start + _CHUNK]
        placeholders = ",".join("?" * len(chunk))
        sql = f"SELECT comment_id FROM comments WHERE comment_id IN ({placeholders})"
        existing.update(row[0] for row in conn.execute(sql, chunk))
    new_count = sum(1 for cid in comment_ids if cid not in existing)

    account_uids = [account.uid for account in accounts]
    existing_uids: set[int] = set()
    for start in range(0, len(account_uids), _CHUNK):
        uid_chunk = account_uids[start : start + _CHUNK]
        placeholders = ",".join("?" * len(uid_chunk))
        sql = f"SELECT uid FROM accounts WHERE uid IN ({placeholders})"
        existing_uids.update(int(row[0]) for row in conn.execute(sql, uid_chunk))
    new_accounts = sum(1 for uid in account_uids if uid not in existing_uids)

    with conn:
        # 1. 视频行必须先存在（评论/观察记录的外键依赖）。
        #    ON CONFLICT 分支只更新 aid/status/updated_at，
        #    刻意不触碰 source / last_checked_at / check_count：
        #    采集落库不等于「登记」，来源与检查统计应保留调度层的值。
        conn.execute(
            """
            INSERT INTO videos (bvid, aid, status, requested_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(bvid) DO UPDATE SET
              aid = COALESCE(excluded.aid, aid),
              status = excluded.status,
              updated_at = excluded.updated_at
            """,
            (collection.bvid, collection.aid, video_status, ts, ts),
        )
        # 2. 账号快照
        if accounts:
            conn.executemany(
                """
                INSERT INTO accounts (uid, latest_name, latest_level, latest_signature,
                                      first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                  latest_name = COALESCE(excluded.latest_name, latest_name),
                  latest_level = COALESCE(excluded.latest_level, latest_level),
                  latest_signature = COALESCE(excluded.latest_signature, latest_signature),
                  last_seen_at = excluded.last_seen_at
                """,
                [(a.uid, a.name, a.level, a.signature, ts, ts) for a in accounts],
            )
        # 3. 评论
        if comments:
            conn.executemany(
                """
                INSERT INTO comments (comment_id, uid, bvid, root_rpid, text, created_at,
                                      first_run_id, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(comment_id) DO UPDATE SET
                  last_seen_at = excluded.last_seen_at,
                  root_rpid = COALESCE(excluded.root_rpid, root_rpid),
                  text = excluded.text,
                  created_at = COALESCE(created_at, excluded.created_at)
                """,
                [
                    (
                        c.comment_id,
                        c.uid,
                        collection.bvid,
                        c.root_rpid,
                        c.text,
                        _iso_from_epoch(c.created_at),
                        run_id,
                        ts,
                    )
                    for c in comments.values()
                ],
            )
        # 4. 观察记录（每次采集一条账号快照；动态留待访问阶段补充）
        if accounts:
            conn.executemany(
                """
                INSERT INTO observations (uid, bvid, run_id, level, name, signature,
                                          dynamics_json, sampled_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(uid, bvid, run_id) DO NOTHING
                """,
                [
                    (a.uid, collection.bvid, run_id, a.level, a.name, a.signature, ts)
                    for a in accounts
                ],
            )
    return {
        "accounts": len(accounts),
        "new_accounts": new_accounts,
        "comments": len(comments),
        "new_comments": new_count,
    }


def save_video_run(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    bvid: str,
    status: str,
    sampling: dict,
    cursor: dict | None = None,
    error_code: str | None = None,
) -> None:
    """记录某次运行中单个视频的采集结果（同 run_id+bvid 覆盖更新）。"""
    conn.execute(
        """
        INSERT INTO video_runs (run_id, bvid, status, sampling_json, cursor_json, error_code)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_id, bvid) DO UPDATE SET
          status = excluded.status,
          sampling_json = excluded.sampling_json,
          cursor_json = excluded.cursor_json,
          error_code = excluded.error_code
        """,
        (
            run_id,
            bvid,
            status,
            _dump(sampling),
            _dump(cursor) if cursor is not None else None,
            error_code,
        ),
    )
    conn.commit()


def latest_cursor(conn: sqlite3.Connection, bvid: str) -> dict | None:
    """取该视频最近一次采集留下的续传游标（增量采集的起点）。

    - 按 video_runs 的 rowid 倒序取最近一条非空 cursor_json；
    - 没有任何记录、游标为 NULL、JSON 损坏或解析结果不是 dict → None。
    """
    row = conn.execute(
        """
        SELECT cursor_json FROM video_runs
        WHERE bvid = ? AND cursor_json IS NOT NULL
        ORDER BY rowid DESC
        LIMIT 1
        """,
        (bvid,),
    ).fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


# ---------------------------------------------------------------- 评分与判定


def accounts_for_scoring(conn: sqlite3.Connection) -> list[dict]:
    """取出全部账号，整理成评分引擎 :func:`biliblock.scoring.score` 接受的形状。

    - comments：最近最多 20 条评论文本（按评论时间倒序）；
    - dynamics：恒为 []（动态在访问阶段另行抓取，采集阶段不落库）；
    - visited：存在 dynamics_json 非空的观察记录（即已访问过主页）；
    - review：人工复核覆盖（block→"block"，allow→"pass"），未复核为 None；
      expires_at 已过期的覆盖视为失效。
    """
    now = utcnow()
    # 人工复核：uid -> block/pass
    review: dict[int, str] = {}
    for row in conn.execute("SELECT uid, decision, expires_at FROM manual_overrides"):
        if row["expires_at"] is None or row["expires_at"] > now:
            review[row["uid"]] = "block" if row["decision"] == "block" else "pass"
    # 已访问过主页（有动态快照）的账号
    visited = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT uid FROM observations WHERE dynamics_json IS NOT NULL"
        )
    }
    # 每个账号最近 20 条评论（created_at 为 NULL 时排在其后，按 last_seen_at 兜底）
    comment_sql = (
        "SELECT uid, text FROM comments ORDER BY uid ASC, created_at DESC, last_seen_at DESC"
    )
    comments_by_uid: dict[int, list[str]] = {}
    for uid, rows in groupby(conn.execute(comment_sql), key=lambda row: row[0]):
        comments_by_uid[uid] = [row[1] for row in rows][:_MAX_SCORING_COMMENTS]

    result: list[dict] = []
    for row in conn.execute("SELECT * FROM accounts ORDER BY uid ASC"):
        uid = int(row["uid"])
        result.append(
            {
                "uid": uid,
                "name": row["latest_name"],
                "level": row["latest_level"],
                "signature": row["latest_signature"],
                "comments": comments_by_uid.get(uid, []),
                "dynamics": [],
                "visited": uid in visited,
                "review": review.get(uid),
            }
        )
    return result


def save_verdict(
    conn: sqlite3.Connection,
    *,
    uid: int,
    rule_version: str,
    score: int,
    verdict: str,
    matched: list,
    computed_at: str | None = None,
) -> None:
    """写入（或覆盖）某账号在某规则版本下的判定结果。"""
    conn.execute(
        """
        INSERT INTO verdicts (uid, rule_version, score, verdict, matched_json, computed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(uid, rule_version) DO UPDATE SET
          score = excluded.score,
          verdict = excluded.verdict,
          matched_json = excluded.matched_json,
          computed_at = excluded.computed_at
        """,
        (uid, rule_version, score, verdict, _dump(matched), computed_at or utcnow()),
    )
    conn.commit()


def list_verdicts(conn: sqlite3.Connection, rule_version: str) -> list[dict]:
    """列出某规则版本的全部判定，按分数降序；matched_json 反序列化为 matched。"""
    rows = conn.execute(
        "SELECT * FROM verdicts WHERE rule_version = ? ORDER BY score DESC, uid ASC",
        (rule_version,),
    )
    out: list[dict] = []
    for row in rows:
        item = _row_to_dict(row)
        item["matched"] = json.loads(item.pop("matched_json"))
        out.append(item)
    return out


def upsert_override(
    conn: sqlite3.Connection,
    *,
    uid: int,
    decision: str,
    reason: str,
    actor: str,
    issue_number: int | None = None,
    expires_at: str | None = None,
) -> None:
    """写入人工复核决定（每 uid 只保留最新一条，重复调用覆盖）。"""
    conn.execute(
        """
        INSERT INTO manual_overrides (uid, decision, reason, actor, issue_number,
                                      created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(uid) DO UPDATE SET
          decision = excluded.decision,
          reason = excluded.reason,
          actor = excluded.actor,
          issue_number = excluded.issue_number,
          created_at = excluded.created_at,
          expires_at = excluded.expires_at
        """,
        (uid, decision, reason, actor, issue_number, utcnow(), expires_at),
    )
    conn.commit()


# ---------------------------------------------------------------- 每日裁剪


def _delete_uid_rows(conn: sqlite3.Connection, table: str, uids: list[int]) -> int:
    """按 uid 分块删除指定表的行，返回实际删除的行数。

    表名只接受本模块内部传入的常量（comments/observations/verdicts/accounts），
    uid 值一律走 ``?`` 参数化。
    """
    deleted = 0
    for start in range(0, len(uids), _CHUNK):
        chunk = uids[start : start + _CHUNK]
        placeholders = ",".join("?" * len(chunk))
        cursor = conn.execute(f"DELETE FROM {table} WHERE uid IN ({placeholders})", chunk)
        deleted += cursor.rowcount
    return deleted


def prune_data(
    conn: sqlite3.Connection,
    *,
    rule_version: str,
    retention_days: int = 180,
    now: str | None = None,
) -> dict:
    """每日裁剪：只保留屏蔽数据 + ``retention_days`` 天保留期（单事务，异常整体回滚）。

    规则：
    - 非 block 账号（当前版本判定为 pass/uncertain/visit，或无判定）不留任何
      资料/评论/观察/判定；有人工覆盖的账号保留 accounts 行（manual_overrides
      外键需要），只清数据；
    - block 账号只保留最近 ``retention_days`` 天活跃的（accounts.last_seen_at
      >= cutoff），账号行缺失视同超期；超期 block 归档进 ``blocked_uids``
      （INSERT OR IGNORE 幂等），然后清掉评论/观察/判定；无人工覆盖的归档
      账号连 accounts 行一起删除；
    - uid 同时有 block 判定与有效 manual allow（未过期）时 allow 优先：
      保留 accounts 行、清掉判定/评论/观察，不进 blocked_uids；
    - 删除顺序 comments → observations → verdicts → accounts；
      videos / video_runs / runs / appeals 不受影响。

    返回统计 dict：archived_uids（本次新归档数）、deleted_accounts/comments/
    observations/verdicts（各表实际删除行数）、kept_block_accounts（保留完整
    数据的 block 账号数）、blocked_uids_total（档案表总量）。
    """
    now_str = now or utcnow()
    cutoff = (
        datetime.strptime(now_str, _ISO_FMT) - timedelta(days=retention_days)
    ).strftime(_ISO_FMT)

    # 裁剪范围内的 uid 及其关键属性：账号行 / 当前版本判定 / 人工覆盖
    accounts = {
        int(row["uid"]): row["last_seen_at"]
        for row in conn.execute("SELECT uid, last_seen_at FROM accounts")
    }
    overrides = {
        int(row["uid"]): (row["decision"], row["expires_at"])
        for row in conn.execute("SELECT uid, decision, expires_at FROM manual_overrides")
    }
    verdicts = {
        int(row["uid"]): row["verdict"]
        for row in conn.execute(
            "SELECT uid, verdict FROM verdicts WHERE rule_version = ?", (rule_version,)
        )
    }
    # 其他规则版本残留的判定 uid 也纳入清理范围（含极端的无账号行脏数据）
    universe: set[int] = (
        accounts.keys()
        | overrides.keys()
        | verdicts.keys()
        | {int(row[0]) for row in conn.execute("SELECT DISTINCT uid FROM verdicts")}
    )

    archived: list[int] = []   # 归档进 blocked_uids 的超期 block uid
    keep_block: list[int] = [] # 保留期内、完整保留数据的 block uid
    trim: list[int] = []       # 清数据但保留 accounts 行（有人工覆盖 / allow 优先）
    purge: list[int] = []      # 连 accounts 行一起删（无覆盖）
    for uid in sorted(universe):
        override = overrides.get(uid)
        allow_active = (
            override is not None
            and override[0] == "allow"
            and (override[1] is None or override[1] > now_str)
        )
        if verdicts.get(uid) == "block":
            if allow_active:
                # manual allow 优先于 block 判定：不归档，accounts 行留作外键
                trim.append(uid)
            elif uid in accounts and accounts[uid] >= cutoff:
                keep_block.append(uid)
            else:
                archived.append(uid)
                if override is None:
                    purge.append(uid)  # 无覆盖才删 accounts 行
        elif override is not None:
            trim.append(uid)  # 非 block 但有人工覆盖：accounts 行是外键依赖
        else:
            purge.append(uid)

    with conn:  # 单事务：任何一步失败整体回滚
        # 1. 归档 uid 写入 blocked_uids；先查重，统计「本次真正新增」的数量
        already_archived: set[int] = set()
        for start in range(0, len(archived), _CHUNK):
            chunk = archived[start : start + _CHUNK]
            placeholders = ",".join("?" * len(chunk))
            sql = f"SELECT uid FROM blocked_uids WHERE uid IN ({placeholders})"
            already_archived.update(int(row[0]) for row in conn.execute(sql, chunk))
        newly_archived = [uid for uid in archived if uid not in already_archived]
        conn.executemany(
            "INSERT OR IGNORE INTO blocked_uids (uid) VALUES (?)",
            [(uid,) for uid in newly_archived],
        )

        # 2. 清数据：comments → observations → verdicts（保留期内的 block 不动）
        data_delete = sorted(set(archived) | set(trim) | set(purge))
        deleted_comments = _delete_uid_rows(conn, "comments", data_delete)
        deleted_observations = _delete_uid_rows(conn, "observations", data_delete)
        deleted_verdicts = _delete_uid_rows(conn, "verdicts", data_delete)

        # 3. 最后删 accounts 行：归档无覆盖的 + 非 block 无覆盖的
        deleted_accounts = _delete_uid_rows(conn, "accounts", sorted(set(purge)))

    blocked_uids_total = int(conn.execute("SELECT COUNT(*) FROM blocked_uids").fetchone()[0])
    return {
        "archived_uids": len(newly_archived),
        "deleted_accounts": deleted_accounts,
        "deleted_comments": deleted_comments,
        "deleted_observations": deleted_observations,
        "deleted_verdicts": deleted_verdicts,
        "kept_block_accounts": len(keep_block),
        "blocked_uids_total": blocked_uids_total,
    }


# ---------------------------------------------------------------- 导出


def export_rows(conn: sqlite3.Connection, rule_version: str) -> list[dict]:
    """整理导出行：自动判定 + 人工覆盖合成最终 verdict，并补上历史 block 档案。

    - 基础 verdict 来自 verdicts 表（rule_version 精确匹配）；
    - 有效 manual_override 覆盖：block→"block"，allow→"allow"
      （allow 行也返回，是否过滤交给导出层）；
    - 只有覆盖、没有自动判定的账号也返回（score 记 0），
      覆盖已过期则退回自动判定；
    - source_bvids 从 observations 按 uid 聚合，去重排序；
    - ``blocked_uids`` 里的历史 block 档案（超出保留期、明细已裁掉的 uid）
      也追加导出：verdict=block、score=0、无时间与来源；已出现在结果里的
      uid 不重复追加，有效 manual allow 优先（allow 时不追加）；
    - 结果按 uid 升序。
    """
    now = utcnow()
    rows = conn.execute(
        """
        SELECT a.uid, a.latest_name AS name, a.latest_level AS level,
               a.latest_signature AS signature,
               a.first_seen_at, a.last_seen_at,
               v.score AS v_score, v.verdict AS v_verdict,
               v.matched_json AS v_matched, v.rule_version AS v_rule_version,
               v.computed_at AS v_computed_at,
               m.decision AS m_decision, m.expires_at AS m_expires_at
        FROM accounts a
        LEFT JOIN verdicts v ON v.uid = a.uid AND v.rule_version = ?
        LEFT JOIN manual_overrides m ON m.uid = a.uid
        WHERE v.uid IS NOT NULL OR m.uid IS NOT NULL
        ORDER BY a.uid ASC
        """,
        (rule_version,),
    )
    out: list[dict] = []
    uids: list[int] = []
    for row in rows:
        overridden = row["m_decision"] is not None and (
            row["m_expires_at"] is None or row["m_expires_at"] > now
        )
        if overridden:
            verdict = "block" if row["m_decision"] == "block" else "allow"
        else:
            verdict = row["v_verdict"]
        if verdict is None:
            # 覆盖已过期且没有该版本的自动判定：没有可导出的依据，跳过
            continue
        try:
            matched = json.loads(row["v_matched"]) if row["v_matched"] else []
        except (TypeError, ValueError):
            matched = []
        uids.append(int(row["uid"]))
        out.append(
            {
                "uid": int(row["uid"]),
                "name": row["name"] or "",
                "level": int(row["level"]) if row["level"] is not None else None,
                "signature": row["signature"] or "",
                "verdict": verdict,
                "score": int(row["v_score"]) if row["v_score"] is not None else 0,
                "matched": matched,
                "rule_version": row["v_rule_version"] or rule_version,
                "computed_at": row["v_computed_at"] or "",
                "first_seen_at": row["first_seen_at"],
                "last_seen_at": row["last_seen_at"],
                "source_bvids": [],  # 下方统一聚合
                "overridden": overridden,
            }
        )

    # source_bvids：observations 按 uid 聚合（分块 IN 查询），去重排序
    if uids:
        bvids: dict[int, set[str]] = {}
        for start in range(0, len(uids), _CHUNK):
            chunk = uids[start : start + _CHUNK]
            placeholders = ",".join("?" * len(chunk))
            sql = f"SELECT uid, bvid FROM observations WHERE uid IN ({placeholders})"
            for row in conn.execute(sql, chunk):
                bvids.setdefault(int(row[0]), set()).add(str(row[1]))
        for item in out:
            item["source_bvids"] = sorted(bvids.get(item["uid"], ()))

    # 历史 block 档案（blocked_uids）：活跃账号查询覆盖不到的 uid 也导出。
    # - 已在结果中的 uid 不重复追加（如仍有覆盖行的归档账号）；
    # - 有效 manual allow 优先：allow 账号不被 block 档案覆盖；
    # - 已过期的 allow 视同无覆盖，档案行照常导出。
    allow_uids = {
        int(row["uid"])
        for row in conn.execute("SELECT uid, decision, expires_at FROM manual_overrides")
        if row["decision"] == "allow" and (row["expires_at"] is None or row["expires_at"] > now)
    }
    archived_rows: dict[int, dict] = {}
    for row in conn.execute("SELECT uid FROM blocked_uids ORDER BY uid ASC"):
        uid = int(row["uid"])
        if uid in allow_uids:
            continue
        existing = next((item for item in out if item["uid"] == uid), None)
        if existing is not None and existing["verdict"] == "block":
            continue  # 已有更完整的 block 行
        if existing is not None:
            out.remove(existing)  # 档案优先：历史 block 不因新判定变 pass 而被移除
        archived_rows[uid] = {
            "uid": uid,
            "name": "",
            "level": None,
            "signature": "",
            "verdict": "block",
            "score": 0,
            "matched": [],
            "rule_version": rule_version,
            "computed_at": "",
            "first_seen_at": "",
            "last_seen_at": "",
            "source_bvids": [],
            "overridden": False,
        }
    out.extend(archived_rows.values())
    out.sort(key=lambda item: item["uid"])
    out.sort(key=lambda item: item["uid"])

    # 申诉过滤：永久排除，或申诉后 24 小时内临时移出（不影响评分结果）
    appeals = {
        int(row["uid"]): {
            "count": int(row["count"]),
            "permanent": bool(row["permanent"]),
            "pending": bool(row["pending"]),
        }
        for row in conn.execute("SELECT uid, count, permanent, pending FROM appeals")
    }
    if appeals:
        out = [item for item in out if not _appeal_suppressed(appeals.get(item["uid"]))]
    return out


def _appeal_suppressed(appeal: dict | None) -> bool:
    """判断某 UID 是否因申诉被排除。"""
    if not appeal:
        return False
    return appeal["permanent"] or appeal["pending"] or appeal["count"] >= _APPEAL_PERMANENT_COUNT


def account_snapshot(
    conn: sqlite3.Connection, uid: int, *, rule_version: str
) -> dict | None:
    """返回某 UID 的数据库摘要，供申诉回评使用；只有 UID 档案时返回 None。"""
    row = conn.execute(
        "SELECT uid, latest_name, latest_level, first_seen_at, last_seen_at "
        "FROM accounts WHERE uid = ?",
        (uid,),
    ).fetchone()
    if row is None:
        return None
    verdict_row = conn.execute(
        "SELECT verdict, score FROM verdicts WHERE uid = ? AND rule_version = ?",
        (uid, rule_version),
    ).fetchone()
    comments = int(
        conn.execute("SELECT COUNT(*) FROM comments WHERE uid = ?", (uid,)).fetchone()[0]
    )
    sources = [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT bvid FROM observations WHERE uid = ? ORDER BY bvid", (uid,)
        )
    ]
    return {
        "uid": int(row["uid"]),
        "name": row["latest_name"],
        "level": row["latest_level"],
        "verdict": verdict_row["verdict"] if verdict_row else None,
        "score": int(verdict_row["score"]) if verdict_row else 0,
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
        "comments": comments,
        "source_bvids": sources,
    }


def appeal_if_listed(
    conn: sqlite3.Connection, uid: int, *, rule_version: str, at: str | None = None
) -> dict:
    """仅当 UID 当前确实在导出名单中时，才记录一次申诉。

    - 不在名单中：不计数、不改库；
    - 在名单中：计数 +1，下一次导出/发布时生效；
    - 累计 >= 3 次永久排除。
    """
    rows = export_rows(conn, rule_version)
    if not any(row["uid"] == uid and row["verdict"] == "block" for row in rows):
        current = conn.execute(
            "SELECT uid, count, permanent FROM appeals WHERE uid = ?", (uid,)
        ).fetchone()
        return {
            "uid": uid,
            "recorded": False,
            "reason": "not_listed",
            "count": int(current["count"]) if current else 0,
            "permanent": bool(current["permanent"]) if current else False,
            "account": account_snapshot(conn, uid, rule_version=rule_version),
            "archived": (
                conn.execute("SELECT 1 FROM blocked_uids WHERE uid = ?", (uid,)).fetchone()
                is not None
            ),
        }
    result = record_appeal(conn, uid, at=at)
    result["recorded"] = True
    result["was_listed"] = True
    result["account"] = account_snapshot(conn, uid, rule_version=rule_version)
    result["archived"] = (
        conn.execute("SELECT 1 FROM blocked_uids WHERE uid = ?", (uid,)).fetchone()
        is not None
    )
    return result


def record_appeal(conn: sqlite3.Connection, uid: int, *, at: str | None = None) -> dict:
    """记录一次申诉。

    - 累计次数 >= 3 时永久排除；
    - 否则最近 24 小时内从导出中移除，过期后允许再次被扫到并加入；
    - 申诉不写入 manual_overrides，不影响评分结果。
    """
    now = at or utcnow()
    conn.execute(
        """
        INSERT INTO appeals (uid, count, first_at, last_at, permanent, pending)
        VALUES (?, 1, ?, ?, 0, 1)
        ON CONFLICT(uid) DO UPDATE SET
          count = count + 1,
          last_at = excluded.last_at,
          pending = 1,
          permanent = CASE WHEN count + 1 >= ? THEN 1 ELSE permanent END
        """,
        (uid, now, now, _APPEAL_PERMANENT_COUNT),
    )
    conn.commit()
    row = conn.execute(
        "SELECT uid, count, first_at, last_at, permanent, pending "
        "FROM appeals WHERE uid = ?",
        (uid,),
    ).fetchone()
    return {
        "uid": int(row["uid"]),
        "count": int(row["count"]),
        "first_at": row["first_at"],
        "last_at": row["last_at"],
        "permanent": bool(row["permanent"]),
        "pending": bool(row["pending"]),
    }


def clear_pending_appeals(conn: sqlite3.Connection) -> int:
    """每日发布完成后清除临时申诉标记，使 UID 后续可以重新加入。

    永久排除（permanent=1）不受影响。
    """
    cursor = conn.execute("UPDATE appeals SET pending = 0 WHERE pending = 1")
    conn.commit()
    return cursor.rowcount


def database_stats(conn: sqlite3.Connection, rule_version: str) -> dict:
    """库的总量统计，用于 Release 说明与监控。

    - accounts/comments/videos/blocked_uids：全库累计；
    - verdicts：当前规则版本下的判定分布；
    - exports：按最终 verdict（含人工覆盖与 blocked_uids 历史档案）统计可导出行数。
    """
    counts = {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in ("accounts", "comments", "videos", "blocked_uids")
    }
    verdicts = {row[0]: int(row[1]) for row in conn.execute(
        "SELECT verdict, COUNT(*) FROM verdicts WHERE rule_version = ? GROUP BY verdict",
        (rule_version,),
    )}
    exports: dict[str, int] = {}
    for row in export_rows(conn, rule_version):
        exports[row["verdict"]] = exports.get(row["verdict"], 0) + 1
    return {**counts, "verdicts": verdicts, "exports": exports}


def video_stats(conn: sqlite3.Connection, bvid: str) -> dict:
    """某个视频累计采集到的账号数与评论数（跨运行）。"""
    row = conn.execute(
        "SELECT COUNT(DISTINCT uid) AS accounts, COUNT(*) AS comments "
        "FROM comments WHERE bvid = ?",
        (bvid,),
    ).fetchone()
    return {"accounts": int(row["accounts"]), "comments": int(row["comments"])}
