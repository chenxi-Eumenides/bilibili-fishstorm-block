"""命令行入口：init / collect / score / export / run / status。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import repository as repo
from .collector import BiliClient, fetch_popular
from .collector.bilibili import BilibiliCollector  # noqa: F401  触发采集器注册
from .db import connect
from .registry import collector_names, exporter_names, get_collector, scorer_names
from .risk import GuardedClient, load_risk_policy
from .rules import load_rules
from .scorers import RuleScorer  # noqa: F401  触发评分器注册
from .service import collect_videos, export_all, register_discovered, score_accounts

DEFAULT_DB = "data/biliblock.sqlite3"
DEFAULT_RULES = "config/rules.yaml"
DEFAULT_RISK = "config/risk.yaml"


def _run_id() -> str:
    """生成一次运行批次的 ID（UTC 时间戳 + 进程号，便于日志定位）。"""
    return f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"


def _load_cookie(path: str | None) -> str:
    """支持 PiliPlus 导出的登录信息 JSON，或环境变量 BILIBLOCK_COOKIE。"""
    if not path:
        return os.environ.get("BILIBLOCK_COOKIE", "")
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    def find(obj):
        """递归查找第一个含 SESSDATA/bili_jct 的 cookies 字典。"""
        if isinstance(obj, dict):
            cookies = obj.get("cookies")
            if isinstance(cookies, dict) and any(k in cookies for k in ("SESSDATA", "bili_jct")):
                return cookies
            for value in obj.values():
                found = find(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = find(value)
                if found:
                    return found
        return None

    cookies = find(data)
    if not cookies:
        raise SystemExit(f"{path} 中找不到 cookies（需要 SESSDATA/bili_jct/DedeUserID）")
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


def _open(args):
    """打开数据库并加载规则，返回 (conn, ruleset)。"""
    return connect(args.db), load_rules(args.rules)


def _make_collector(args, policy=None):
    """按 CLI 参数构造采集器，返回 (collector, cookie)。"""
    cookie = _load_cookie(args.cookie_file)
    if policy is None:
        policy = load_risk_policy(args.risk)
    return get_collector(
        args.collector,
        cookie=cookie,
        max_main_pages=args.max_main_pages,
        max_reply_pages=args.max_reply_pages,
        max_main_comments=args.max_main_comments or policy.max_main_comments,
        max_total_replies=args.max_total_replies or policy.max_total_replies,
        max_consecutive_empty_roots=(
            args.max_consecutive_empty_roots or policy.max_consecutive_empty_roots
        ),
        include_replies=not args.no_replies,
        mode=args.mode,
        policy=policy,
        progress=lambda text: print(f"  {text}", file=sys.stderr),
    ), cookie


def cmd_init(args) -> int:
    """建库并打印表结构与已注册的采集器/评分器/导出器。"""
    conn, ruleset = _open(args)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print(
        json.dumps(
            {
                "db": str(Path(args.db).resolve()),
                "tables": [r["name"] for r in rows],
                "rule_version": ruleset.version,
                "collectors": list(collector_names()),
                "scorers": list(scorer_names()),
                "exporters": list(exporter_names()),
            },
            ensure_ascii=False,
        )
    )
    conn.close()
    return 0


def _resolve_bvids(args, conn, policy) -> tuple[list[str], float]:
    """决定本次要处理的 BV 列表与新鲜度窗口。

    - --queued：取到期队列，默认窗口取 risk.yaml 的 freshness_hours；
    - 显式 --bvid：默认不做新鲜度跳过（用户明确要求检查）。
    """
    if args.queued:
        interval = (
            policy.freshness_hours
            if args.min_interval_hours is None
            else args.min_interval_hours
        )
        rows = repo.list_due_videos(conn, min_interval_hours=interval, limit=args.limit)
        return [row["bvid"] for row in rows], interval
    if not args.bvid:
        raise SystemExit("需要 --bvid 或 --queued")
    interval = 0.0 if args.min_interval_hours is None else args.min_interval_hours
    return list(dict.fromkeys(args.bvid)), interval


def _run_collect(args, conn, ruleset) -> tuple[int, dict]:
    """执行采集流程，返回 (退出码, 运行摘要)。"""
    policy = load_risk_policy(args.risk)
    bvids, interval = _resolve_bvids(args, conn, policy)
    if not bvids:
        return 0, {"run_id": None, "videos": [], "note": "没有到期视频"}
    collector, cookie = _make_collector(args, policy)
    run_id = _run_id()
    repo.start_run(
        conn, run_id=run_id, mode="cookie" if cookie else "anonymous", rule_version=ruleset.version
    )
    try:
        results = collect_videos(
            conn,
            run_id=run_id,
            collector=collector,
            bvids=bvids,
            min_interval_hours=interval,
        )
    finally:
        collector.close()
    failed = [r for r in results if r["status"] == "failed"]
    stopped = [r for r in results if r["status"] == "budget_exhausted"]
    checked = [
        r for r in results
        if r["status"] not in ("failed", "skipped", "budget_exhausted")
    ]
    status = "ok" if not failed and not stopped else (
        "failed" if failed and len(failed) == len(results) else "partial"
    )
    summary = {
        "run_id": run_id,
        "mode": "cookie" if cookie else "anonymous",
        "requests": getattr(collector, "requests_used", 0),
        "min_interval_hours": interval,
        "checked": len(checked),
        "skipped": len(results) - len(checked) - len(failed) - len(stopped),
        "failed": len(failed),
        "budget_exhausted": len(stopped),
        "videos": results,
    }
    repo.finish_run(conn, run_id, status=status, summary=summary)
    return (0 if not failed else 1), summary


def cmd_discover(args) -> int:
    """发现热门视频并入队（只登记，不采集）。"""
    conn, _ruleset = _open(args)
    if args.source != "popular":
        conn.close()
        raise SystemExit(f"未知发现源: {args.source}（当前支持 popular）")
    policy = load_risk_policy(args.risk)

    def progress(text: str) -> None:
        print(f"  {text}", file=sys.stderr)

    with GuardedClient(BiliClient(), policy) as client:
        videos = fetch_popular(
            client,
            max_pages=args.max_pages,
            ps=args.ps,
            sleep=0.0,
            progress=progress,
        )
    result = register_discovered(conn, videos, source=args.source)
    print(json.dumps(result, ensure_ascii=False))
    conn.close()
    return 0


def cmd_collect(args) -> int:
    """采集指定 BV 或到期队列。"""
    conn, ruleset = _open(args)
    code, summary = _run_collect(args, conn, ruleset)
    print(json.dumps(summary, ensure_ascii=False))
    conn.close()
    return code


def _run_score(args, conn, ruleset) -> dict:
    """执行评分流程并返回统计。"""
    if args.scorer != "rules":
        raise SystemExit(f"当前只内置 rules 评分器，指定为 {args.scorer!r}")
    return score_accounts(conn, scorer=RuleScorer(ruleset))


def cmd_score(args) -> int:
    """对库中全部账号重新评分。"""
    conn, ruleset = _open(args)
    print(json.dumps(_run_score(args, conn, ruleset), ensure_ascii=False))
    conn.close()
    return 0


def cmd_export(args) -> int:
    """从数据库导出名单文件。"""
    conn, ruleset = _open(args)
    formats = [x.strip() for x in args.formats.split(",") if x.strip()]
    result = export_all(
        conn,
        rule_version=ruleset.version,
        outdir=args.outdir,
        formats=formats,
        include_uncertain=args.include_uncertain,
    )
    print(json.dumps(result, ensure_ascii=False))
    conn.close()
    return 0


def cmd_run(args) -> int:
    """采集 + 评分 + 导出。"""
    conn, ruleset = _open(args)
    code, summary = _run_collect(args, conn, ruleset)
    summary["score"] = _run_score(args, conn, ruleset)
    formats = [x.strip() for x in args.formats.split(",") if x.strip()]
    summary["export"] = export_all(
        conn,
        rule_version=ruleset.version,
        outdir=args.outdir,
        formats=formats,
        include_uncertain=args.include_uncertain,
    )
    print(json.dumps(summary, ensure_ascii=False))
    conn.close()
    return code


def cmd_status(args) -> int:
    """打印库状态：视频状态、到期数量、判定、账号、评论计数。"""
    conn, ruleset = _open(args)
    policy = load_risk_policy(args.risk)
    videos = conn.execute("SELECT status, COUNT(*) n FROM videos GROUP BY status").fetchall()
    verdicts = conn.execute(
        "SELECT verdict, COUNT(*) n FROM verdicts WHERE rule_version=? GROUP BY verdict",
        (ruleset.version,),
    ).fetchall()
    cutoff = (datetime.now(UTC) - timedelta(hours=policy.freshness_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    never_checked = conn.execute(
        "SELECT COUNT(*) n FROM videos WHERE last_checked_at IS NULL"
    ).fetchone()["n"]
    due = conn.execute(
        "SELECT COUNT(*) n FROM videos "
        "WHERE last_checked_at IS NULL OR last_checked_at < ?",
        (cutoff,),
    ).fetchone()["n"]
    print(
        json.dumps(
            {
                "db": args.db,
                "rule_version": ruleset.version,
                "videos": {r["status"]: r["n"] for r in videos},
                "never_checked": never_checked,
                "due": due,
                "freshness_hours": policy.freshness_hours,
                "verdicts": {r["verdict"]: r["n"] for r in verdicts},
                "accounts": conn.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"],
                "comments": conn.execute("SELECT COUNT(*) n FROM comments").fetchone()["n"],
                "appeals": conn.execute("SELECT COUNT(*) n FROM appeals").fetchone()["n"],
            },
            ensure_ascii=False,
        )
    )
    conn.close()
    return 0


def cmd_override(args) -> int:
    """写入人工覆盖（block/allow），要求账号已在库中。"""
    conn, _ruleset = _open(args)
    exists = conn.execute("SELECT 1 FROM accounts WHERE uid = ?", (args.uid,)).fetchone()
    if not exists:
        conn.close()
        raise SystemExit(f"uid {args.uid} 不在库中（先采集该账号再设置覆盖）")
    repo.upsert_override(
        conn,
        uid=args.uid,
        decision=args.decision,
        reason=args.reason,
        actor=args.actor,
        issue_number=args.issue_number,
        expires_at=args.expires_at,
    )
    print(json.dumps({"uid": args.uid, "decision": args.decision,
                      "reason": args.reason, "actor": args.actor}, ensure_ascii=False))
    conn.close()
    return 0


BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")


def cmd_enqueue(args) -> int:
    """把 Issue/手工提交的 BV 登记进队列（不访问 B 站）。"""
    conn, _ruleset = _open(args)
    since = datetime.now(UTC).strftime("%Y-%m-%dT00:00:00Z")
    used = repo.count_requests_since(conn, args.requested_by, since) if args.requested_by else 0
    accepted: list[dict] = []
    rejected: list[dict] = []
    for bvid in dict.fromkeys(args.bvid):
        if not BVID_RE.match(bvid):
            rejected.append({"bvid": bvid, "reason": "invalid_bvid"})
            continue
        existing = repo.get_video(conn, bvid)
        if existing is not None:
            # 已存在（例如热门先入队）：仍绑定 Issue，完成后回评；不重复入队
            linked = False
            if args.issue_number and existing["status"] != "complete":
                repo.link_issue_video(
                    conn, issue_number=args.issue_number, bvid=bvid
                )
                linked = True
            rejected.append({
                "bvid": bvid,
                "reason": "duplicate",
                "status": existing["status"],
                "linked": linked,
            })
            continue
        if args.daily_quota and used >= args.daily_quota:
            rejected.append({"bvid": bvid, "reason": "quota_exceeded"})
            continue
        repo.upsert_video(
            conn,
            bvid=bvid,
            source=args.source,
            requested_by=args.requested_by,
            status="queued",
        )
        if args.issue_number:
            repo.link_issue_video(conn, issue_number=args.issue_number, bvid=bvid)
        accepted.append({"bvid": bvid})
        used += 1
    result = {
        "source": args.source,
        "accepted": accepted,
        "rejected": rejected,
        "quota_used": used,
        "quota": args.daily_quota,
    }
    print(json.dumps(result, ensure_ascii=False))
    conn.close()
    return 0


def cmd_daily(args) -> int:
    """每日流水线：发现热门 → 续跑未完成 → 50 Issue + 50 热门 → 评分 → 导出。"""
    conn, ruleset = _open(args)
    policy = load_risk_policy(args.risk)
    conn.commit()

    # 1. 热门发现（默认 1 页 50 条）
    discovered = {"total": 0, "new": 0}
    if not args.skip_discover:
        with GuardedClient(BiliClient(), policy) as client:
            videos = fetch_popular(
                client, max_pages=args.popular_pages, ps=20, sleep=0.0,
                progress=lambda text: print(f"  {text}", file=sys.stderr),
            )
        discovered = register_discovered(conn, videos, source="popular")

    # 2. 取队列：未完成的全部续跑，不占 100 名额；新视频按来源各 50
    resumable = [row["bvid"] for row in repo.list_resumable_videos(conn)]
    issue_queue = [
        row["bvid"]
        for row in repo.list_due_videos(
            conn, min_interval_hours=0, limit=args.issue_limit,
            statuses=("queued",), sources=("issue",),
        )
    ]
    popular_queue = [
        row["bvid"]
        for row in repo.list_due_videos(
            conn, min_interval_hours=0, limit=args.popular_limit,
            statuses=("queued",), sources=("popular",),
        )
    ]
    bvids = list(dict.fromkeys(resumable + issue_queue + popular_queue))

    summary: dict = {
        "run_id": None,
        "discovered": discovered,
        "queue": {
            "resumable": len(resumable),
            "issue": len(issue_queue),
            "popular": len(popular_queue),
            "total": len(bvids),
        },
        "issue_updates": [],
    }
    results: list[dict] = []
    if not bvids:
        summary["note"] = "没有要处理的视频"
    else:
        collector, cookie = _make_collector(args, policy)
        run_id = _run_id()
        repo.start_run(
            conn, run_id=run_id, mode="cookie" if cookie else "anonymous",
            rule_version=ruleset.version,
        )
        try:
            results = collect_videos(conn, run_id=run_id, collector=collector, bvids=bvids)
        finally:
            collector.close()
        failed = [r for r in results if r["status"] == "failed"]
        stopped = [r for r in results if r["status"] == "budget_exhausted"]
        repo.finish_run(
            conn, run_id,
            status="ok" if not failed and not stopped else "partial",
            summary={"videos": results},
        )
        summary.update({
            "run_id": run_id,
            "mode": "cookie" if cookie else "anonymous",
            "requests": getattr(collector, "requests_used", 0),
            "failed": len(failed),
            "budget_exhausted": len(stopped),
            "videos": results,
        })

    # 本次新增统计 + 需要回评的 Issue
    summary["new_accounts"] = sum(r.get("new_accounts", 0) for r in results)
    summary["new_comments"] = sum(r.get("new_comments", 0) for r in results)
    for result in results:
        video = repo.get_video(conn, result["bvid"])
        if not video:
            continue
        issues = repo.issues_for_bvid(conn, result["bvid"])
        if not issues and video.get("issue_number"):
            issues = [int(video["issue_number"])]
        if not issues:
            continue
        # 避免 partial 视频每天续跑时重复刷屏：首次处理与最终完成/失败才回评
        status = result["status"]
        check_count = int(video.get("check_count") or 0)
        if status not in ("complete", "failed") and check_count > 1:
            continue
        totals = repo.video_stats(conn, result["bvid"])
        for issue_number in issues:
            summary["issue_updates"].append({
                "issue_number": issue_number,
                "bvid": result["bvid"],
                "status": status,
                "accounts": result.get("accounts", 0),
                "video_accounts": totals["accounts"],
                "video_comments": totals["comments"],
                "new_accounts": result.get("new_accounts", 0),
                "new_comments": result.get("new_comments", 0),
                "stop_reason": result.get("sampling", {}).get("stop_reason", ""),
            })

    # 3. 评分后裁剪：普通账号删除，block 只保留 180 天内数据
    summary["score"] = score_accounts(conn, scorer=RuleScorer(ruleset))
    summary["pruned"] = repo.prune_data(
        conn, rule_version=ruleset.version, retention_days=policy.retention_days
    )
    formats = [x.strip() for x in args.formats.split(",") if x.strip()]
    summary["export"] = export_all(
        conn, rule_version=ruleset.version, outdir=args.outdir,
        formats=formats, include_uncertain=False,
    )
    # 发布完成后清除临时申诉标记：本次已移出，下次允许重新加入
    summary["appeals_cleared"] = repo.clear_pending_appeals(conn)
    summary["totals"] = repo.database_stats(conn, ruleset.version)
    print(json.dumps(summary, ensure_ascii=False))
    conn.close()
    return 0


def cmd_appeal(args) -> int:
    """记录申诉：仅当前在名单中的 UID 计数，下一次发布生效。"""
    conn, ruleset = _open(args)
    result = repo.appeal_if_listed(conn, args.uid, rule_version=ruleset.version)
    print(json.dumps(result, ensure_ascii=False))
    conn.close()
    return 0


def _add_collector_opts(p: argparse.ArgumentParser) -> None:
    """采集器通用参数（collect / run / daily 共用）。"""
    p.add_argument("--collector", default="bilibili", help="采集器名称")
    p.add_argument("--max-main-pages", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument("--max-reply-pages", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument(
        "--max-total-main-pages",
        type=int,
        default=None,
        help="单视频累计主评论页上限；默认取 risk.yaml",
    )
    p.add_argument("--max-main-comments", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument("--max-total-replies", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument(
        "--max-consecutive-empty-roots", type=int, default=None, help="默认取 risk.yaml"
    )
    p.add_argument("--no-replies", action="store_true", help="不抓楼中楼")
    p.add_argument("--mode", type=int, default=3, choices=(2, 3), help="2=时间序 3=热度序")
    p.add_argument("--cookie-file", help="可选，PiliPlus 导出的登录信息 JSON")


def _add_collect_args(p: argparse.ArgumentParser) -> None:
    """给 collect/run 子命令挂上采集相关参数。"""
    p.add_argument("--bvid", action="append", help="显式指定 BV，可重复")
    p.add_argument("--queued", action="store_true", help="处理数据库里到期的视频队列")
    p.add_argument("--limit", type=int, default=None, help="--queued 时最多处理多少个")
    p.add_argument(
        "--min-interval-hours",
        type=float,
        default=None,
        help="新鲜度窗口；--queued 默认 48 小时（risk.yaml），显式 --bvid 默认 0",
    )
    _add_collector_opts(p)


def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    ap = argparse.ArgumentParser(prog="biliblock", description="B 站评论区账号筛查与屏蔽名单生成")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--rules", default=DEFAULT_RULES)
    ap.add_argument("--risk", default=DEFAULT_RISK)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="初始化数据库并打印可用组件")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("collect", help="采集评论并入库")
    _add_collect_args(p)
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("discover", help="发现热门视频并入队（只登记，不采集）")
    p.add_argument("--source", default="popular", help="发现源，当前支持 popular")
    p.add_argument("--max-pages", type=int, default=1, help="最多翻几页（默认 1 页 = 50 条）")
    p.add_argument("--ps", type=int, default=20, help="每页条数，默认 20，上限 50")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("enqueue", help="登记 Issue/手工提交的 BV（不访问 B 站）")
    p.add_argument("--bvid", action="append", required=True)
    p.add_argument("--source", default="issue", help="来源标记，默认 issue")
    p.add_argument("--issue-number", type=int, default=None)
    p.add_argument("--requested-by", default=None, help="提交者，用于每日配额")
    p.add_argument("--daily-quota", type=int, default=0, help="每人每日最多登记数，0=不限")
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("daily", help="每日流水线：热门 + 队列 + 续跑 + 评分 + 导出")
    p.add_argument("--popular-pages", type=int, default=1)
    p.add_argument("--issue-limit", type=int, default=30)
    p.add_argument("--popular-limit", type=int, default=20)
    p.add_argument("--skip-discover", action="store_true", help="跳过热门发现（测试用）")
    p.add_argument("--outdir", default="dist")
    p.add_argument("--formats", default="piliplus,csv,bilimiao,csv-comments")
    _add_collector_opts(p)
    p.set_defaults(func=cmd_daily, max_main_pages=2, max_reply_pages=10)

    p = sub.add_parser("score", help="对库中账号计分")
    p.add_argument("--scorer", default="rules", help="评分器名称")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("export", help="导出屏蔽名单")
    p.add_argument("--outdir", default="dist")
    p.add_argument("--formats", default="piliplus,csv,bilimiao,csv-comments")
    p.add_argument(
        "--include-uncertain", action="store_true", help="把 7~9 分也加入导出（默认不加）"
    )
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("run", help="采集 + 计分 + 导出")
    _add_collect_args(p)
    p.add_argument("--scorer", default="rules")
    p.add_argument("--outdir", default="dist")
    p.add_argument("--formats", default="piliplus,csv,bilimiao,csv-comments")
    p.add_argument("--include-uncertain", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="查看库状态")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("override", help="人工设置 block/allow，优先于自动判定")
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--decision", choices=("block", "allow"), required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="cli")
    p.add_argument("--issue-number", type=int, default=None)
    p.add_argument("--expires-at", default=None, help="ISO8601，可省略")
    p.set_defaults(func=cmd_override)

    p = sub.add_parser("appeal", help="记录申诉：立即移出名单，3 次后永久排除")
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--actor", default="issue")
    p.add_argument("--issue-number", type=int, default=None)
    p.set_defaults(func=cmd_appeal)
    return ap


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：解析参数并分派到子命令。"""
    ap = build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
