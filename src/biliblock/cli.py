"""命令行入口：init / collect / score / export / run / status。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import repository as repo
from .collector.bilibili import BilibiliCollector  # noqa: F401  触发采集器注册
from .db import connect
from .registry import collector_names, exporter_names, get_collector, scorer_names
from .risk import load_risk_policy
from .rules import load_rules
from .scorers import RuleScorer  # noqa: F401  触发评分器注册
from .service import collect_videos, export_all, score_accounts

DEFAULT_DB = "data/biliblock.sqlite3"
DEFAULT_RULES = "config/rules.yaml"
DEFAULT_RISK = "config/risk.yaml"


def _run_id() -> str:
    return f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{os.getpid()}"


def _load_cookie(path: str | None) -> str:
    """支持 PiliPlus 导出的登录信息 JSON，或环境变量 BILIBLOCK_COOKIE。"""
    if not path:
        return os.environ.get("BILIBLOCK_COOKIE", "")
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    def find(obj):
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
    return connect(args.db), load_rules(args.rules)


def _make_collector(args):
    cookie = _load_cookie(args.cookie_file)
    policy = load_risk_policy(args.risk)
    return get_collector(
        args.collector,
        cookie=cookie,
        max_main_pages=args.max_main_pages,
        max_reply_pages=args.max_reply_pages,
        include_replies=not args.no_replies,
        mode=args.mode,
        policy=policy,
        progress=lambda text: print(f"  {text}", file=sys.stderr),
    ), cookie


def cmd_init(args) -> int:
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


def _run_collect(args, conn, ruleset) -> tuple[int, dict]:
    collector, cookie = _make_collector(args)
    run_id = _run_id()
    repo.start_run(
        conn, run_id=run_id, mode="cookie" if cookie else "anonymous", rule_version=ruleset.version
    )
    try:
        results = collect_videos(conn, run_id=run_id, collector=collector, bvids=args.bvid)
    finally:
        collector.close()
    failed = [r for r in results if r["status"] == "failed"]
    status = "ok" if not failed else ("failed" if len(failed) == len(results) else "partial")
    summary = {
        "run_id": run_id,
        "mode": "cookie" if cookie else "anonymous",
        "requests": getattr(collector, "requests_used", 0),
        "videos": results,
    }
    repo.finish_run(conn, run_id, status=status, summary=summary)
    return (0 if not failed else 1), summary


def cmd_collect(args) -> int:
    conn, ruleset = _open(args)
    code, summary = _run_collect(args, conn, ruleset)
    print(json.dumps(summary, ensure_ascii=False))
    conn.close()
    return code


def _run_score(args, conn, ruleset) -> dict:
    if args.scorer != "rules":
        raise SystemExit(f"当前只内置 rules 评分器，指定为 {args.scorer!r}")
    return score_accounts(conn, scorer=RuleScorer(ruleset))


def cmd_score(args) -> int:
    conn, ruleset = _open(args)
    print(json.dumps(_run_score(args, conn, ruleset), ensure_ascii=False))
    conn.close()
    return 0


def cmd_export(args) -> int:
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
    conn, ruleset = _open(args)
    videos = conn.execute("SELECT status, COUNT(*) n FROM videos GROUP BY status").fetchall()
    verdicts = conn.execute(
        "SELECT verdict, COUNT(*) n FROM verdicts WHERE rule_version=? GROUP BY verdict",
        (ruleset.version,),
    ).fetchall()
    print(
        json.dumps(
            {
                "db": args.db,
                "rule_version": ruleset.version,
                "videos": {r["status"]: r["n"] for r in videos},
                "verdicts": {r["verdict"]: r["n"] for r in verdicts},
                "accounts": conn.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"],
                "comments": conn.execute("SELECT COUNT(*) n FROM comments").fetchone()["n"],
            },
            ensure_ascii=False,
        )
    )
    conn.close()
    return 0


def cmd_override(args) -> int:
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


def _add_collect_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--bvid", action="append", required=True, help="可重复指定")
    p.add_argument("--collector", default="bilibili", help="采集器名称")
    p.add_argument("--max-main-pages", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument("--max-reply-pages", type=int, default=None, help="默认取 risk.yaml")
    p.add_argument("--no-replies", action="store_true", help="不抓楼中楼")
    p.add_argument("--mode", type=int, default=3, choices=(2, 3), help="2=时间序 3=热度序")
    p.add_argument("--cookie-file", help="可选，PiliPlus 导出的登录信息 JSON")


def build_parser() -> argparse.ArgumentParser:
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

    p = sub.add_parser("score", help="对库中账号计分")
    p.add_argument("--scorer", default="rules", help="评分器名称")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("export", help="导出屏蔽名单")
    p.add_argument("--outdir", default="dist")
    p.add_argument("--formats", default="piliplus,csv,canonical")
    p.add_argument(
        "--include-uncertain", action="store_true", help="把 7~9 分也加入导出（默认不加）"
    )
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("run", help="采集 + 计分 + 导出")
    _add_collect_args(p)
    p.add_argument("--scorer", default="rules")
    p.add_argument("--outdir", default="dist")
    p.add_argument("--formats", default="piliplus,csv,canonical")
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
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
