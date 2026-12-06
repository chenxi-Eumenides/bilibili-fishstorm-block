"""编排层：采集 → 入库 → 评分 → 导出。

CLI 只负责解析参数；所有流程逻辑在这里，便于测试和复用。
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from pathlib import Path

from . import exporters as _exporters  # noqa: F401  触发导出器注册
from . import repository as repo
from .domain import VideoCollection
from .registry import Collector, Scorer, exporter_filename, get_exporter
from .risk import BudgetExceeded


def _status_of(collection: VideoCollection) -> str:
    return "complete" if collection.reached_end else "partial"


def register_discovered(conn, videos: Iterable, *, source: str = "popular") -> dict:
    """把发现到的视频批量入队（按 bvid 幂等，不覆盖已有状态）。"""
    total = new = 0
    for video in videos:
        bvid = video.bvid
        total += 1
        if repo.get_video(conn, bvid) is None:
            new += 1
        repo.upsert_video(conn, bvid=bvid, source=source, status="queued")
    return {"source": source, "total": total, "new": new, "existing": total - new}


def collect_videos(
    conn,
    *,
    run_id: str,
    collector: Collector,
    bvids: list[str],
    min_interval_hours: float = 0.0,
    progress=None,
) -> list[dict]:
    """逐个采集并落库；单视频失败不阻断其他视频。

    断点续跑：partial 状态的视频会读取最近一次游标，从上次页继续；
    每翻完一页 checkpoint 一次，进程中断最多丢一页进度。
    新鲜度：min_interval_hours > 0 时，窗口内已检查过的视频直接跳过。
    """
    results = []
    for bvid in bvids:
        repo.upsert_video(conn, bvid=bvid, requested_by="service")
        if min_interval_hours > 0 and not repo.is_due(
            conn, bvid, min_interval_hours=min_interval_hours
        ):
            results.append({"bvid": bvid, "status": "skipped", "reason": "fresh"})
            continue

        video = repo.get_video(conn, bvid) or {}
        # 未完成的视频（queued/partial/failed/in_progress）都可能有游标；
        # 进程被强杀时视频状态仍是 queued，因此不能只看 partial。
        cursor = None
        if video.get("status") != "complete":
            cursor = repo.latest_cursor(conn, bvid)

        def checkpoint(current: dict, _bvid: str = bvid) -> None:
            """每页完成后把游标落库，进程中断最多丢一页进度。"""
            repo.save_video_run(
                conn,
                run_id=run_id,
                bvid=_bvid,
                status="in_progress",
                sampling={},
                cursor=current,
            )

        started = time.monotonic()
        try:
            collection = collector.collect(bvid, cursor=cursor, checkpoint=checkpoint)
        except BudgetExceeded as exc:
            # 预算耗尽：当前视频保持原状态（queued/partial），剩余视频不标记失败，顺延到下次
            results.append(
                {
                    "bvid": bvid,
                    "status": "budget_exhausted",
                    "error": str(exc)[:300],
                }
            )
            break
        except Exception as exc:  # 采集失败只记录，不中断批次
            repo.mark_checked(conn, bvid)
            repo.update_video_status(
                conn, bvid, "failed", run_id=run_id, error_code=type(exc).__name__
            )
            repo.save_video_run(
                conn,
                run_id=run_id,
                bvid=bvid,
                status="failed",
                sampling={"error": str(exc)[:300]},
                cursor=cursor,
                error_code=type(exc).__name__,
            )
            results.append(
                {
                    "bvid": bvid,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                }
            )
            continue

        stats = repo.save_collection(conn, run_id=run_id, collection=collection)
        status = _status_of(collection)
        sampling = collection.sampling()
        sampling["duration_seconds"] = round(time.monotonic() - started, 1)
        sampling["resumed"] = cursor is not None
        repo.mark_checked(conn, bvid)
        repo.update_video_status(
            conn, bvid, status, run_id=run_id, error_code=collection.stop_reason or None
        )
        repo.save_video_run(
            conn,
            run_id=run_id,
            bvid=bvid,
            status=status,
            sampling=sampling,
            cursor=collection.cursor,
        )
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


def _new_rows(rows: list[dict], *, date: str | None = None) -> list[dict]:
    """首次出现在指定 UTC 日期（默认今天）的行，用于每日增量统计/导出。

    用「当天 00:00」而不是「最近 26 小时」，避免延迟运行时把前一天的批次算成新增。
    """
    day = date or time.strftime("%Y-%m-%d", time.gmtime())
    cutoff = f"{day}T00:00:00Z"
    return [row for row in rows if (row.get("first_seen_at") or "") >= cutoff]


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
    export_date = time.strftime("%Y-%m-%d", time.gmtime())
    new_rows = _new_rows(selected)
    files: dict[str, str] = {}
    for name in formats:
        spec = get_exporter(name)
        payload = spec.fn(
            selected,
            generated_at=generated_at,
            rule_version=rule_version,
            new_rows=new_rows,
            conn=conn,
        )
        path = out / exporter_filename(spec, date=export_date)
        path.write_bytes(payload)
        files[name] = str(path)

    by_verdict: dict[str, int] = {}
    for row in rows:
        by_verdict[row["verdict"]] = by_verdict.get(row["verdict"], 0) + 1
    return {
        "rule_version": rule_version,
        "selected": len(selected),
        "new_selected": len(new_rows),
        "by_verdict": by_verdict,
        "files": files,
    }
