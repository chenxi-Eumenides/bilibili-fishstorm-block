"""编排层：采集 → 入库 → 评分 → 导出。

CLI 只负责解析参数；所有流程逻辑在这里，便于测试和复用。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import exporters as _exporters  # noqa: F401  触发导出器注册
from . import repository as repo
from .domain import VideoCollection
from .registry import Collector, Scorer, get_exporter


def _status_of(collection: VideoCollection) -> str:
    return "complete" if collection.reached_end else "partial"


def collect_videos(
    conn,
    *,
    run_id: str,
    collector: Collector,
    bvids: list[str],
    progress=None,
) -> list[dict]:
    """逐个采集并落库；单个视频失败不阻断其他视频。"""
    results = []
    for bvid in bvids:
        repo.upsert_video(conn, bvid=bvid, requested_by="service")
        started = time.monotonic()
        try:
            collection = collector.collect(bvid)
        except Exception as exc:  # 采集失败只记录，不中断批次
            repo.update_video_status(
                conn, bvid, "failed", run_id=run_id, error_code=type(exc).__name__
            )
            repo.save_video_run(
                conn,
                run_id=run_id,
                bvid=bvid,
                status="failed",
                sampling={"error": str(exc)[:300]},
                error_code=type(exc).__name__,
            )
            results.append(
                {"bvid": bvid, "status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            continue

        stats = repo.save_collection(conn, run_id=run_id, collection=collection)
        status = _status_of(collection)
        sampling = collection.sampling()
        sampling["duration_seconds"] = round(time.monotonic() - started, 1)
        repo.update_video_status(
            conn, bvid, status, run_id=run_id, error_code=collection.stop_reason or None
        )
        repo.save_video_run(conn, run_id=run_id, bvid=bvid, status=status, sampling=sampling)
        result = {"bvid": bvid, "status": status, **stats, "sampling": sampling}
        results.append(result)
        if progress:
            progress(result)
    return results


def score_accounts(conn, *, scorer: Scorer) -> dict:
    """对库中全部账号评分并写入 verdicts（按 scorer.version 版本化）。"""
    counts = {"block": 0, "uncertain": 0, "pass": 0, "visit": 0}
    for account in repo.accounts_for_scoring(conn):
        result = scorer.evaluate(account)
        counts[result["verdict"]] = counts.get(result["verdict"], 0) + 1
        repo.save_verdict(
            conn,
            uid=account["uid"],
            rule_version=scorer.version,
            score=result["score"],
            verdict=result["verdict"],
            matched=result["matched"],
        )
    return {"rule_version": scorer.version, "counts": counts}


def _select_rows(rows: list[dict], *, include_uncertain: bool) -> list[dict]:
    selected = [r for r in rows if r["verdict"] == "block"]
    if include_uncertain:
        selected += [r for r in rows if r["verdict"] == "uncertain"]
    selected.sort(key=lambda r: r["uid"])
    return selected


def export_all(
    conn,
    *,
    rule_version: str,
    outdir: str | Path,
    formats: list[str],
    include_uncertain: bool = False,
) -> dict:
    """从数据库导出指定格式；返回写入的文件与统计。"""
    rows = repo.export_rows(conn, rule_version)
    selected = _select_rows(rows, include_uncertain=include_uncertain)
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)

    generated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    files: dict[str, str] = {}
    for name in formats:
        spec = get_exporter(name)
        payload = spec.fn(selected, generated_at=generated_at, rule_version=rule_version)
        path = out / spec.filename
        path.write_bytes(payload)
        files[name] = str(path)

    by_verdict: dict[str, int] = {}
    for row in rows:
        by_verdict[row["verdict"]] = by_verdict.get(row["verdict"], 0) + 1
    return {
        "rule_version": rule_version,
        "selected": len(selected),
        "by_verdict": by_verdict,
        "files": files,
    }


def dump_summary(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False)
