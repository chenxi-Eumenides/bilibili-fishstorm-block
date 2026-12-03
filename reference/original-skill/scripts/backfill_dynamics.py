#!/usr/bin/env python3
"""给「可疑 / 待补」账号补空间前 3 条动态，并合并回 accounts.jsonl。

用法：
    python3 backfill_dynamics.py --cookie-file /tmp/cookie.json
    python3 backfill_dynamics.py --cookie-file /tmp/cookie.json --only uncertain
    python3 backfill_dynamics.py --cookie-file /tmp/cookie.json --uids 123,456
    python3 backfill_dynamics.py --cookie-file /tmp/cookie.json --data /sdcard/... --dry-run

依赖：pip install bilibili-api-python httpx
说明：每账号 1 次请求，默认间隔 1.5s；失败不重试（避免 -352/-412 风控）。
      动态以 `^【…】` 形式命中 dyn_bracket 规则（+7），多数可疑/待补账号会因此定档。
"""
import argparse, json, os, sys, time

DEFAULT_DATA = os.environ.get("PIBLOCK_DATA", "/sdcard/Download/DSH-Go/pili-block")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def load_cookie(path):
    data = json.load(open(path, encoding="utf-8"))

    def find(o):
        if isinstance(o, dict):
            c = o.get("cookies")
            if isinstance(c, dict) and any(k in c for k in ("SESSDATA", "bili_jct", "DedeUserID")):
                return c
            for v in o.values():
                r = find(v)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = find(v)
                if r:
                    return r
        return None

    c = find(data)
    if not c:
        raise SystemExit(f"{path} 里找不到 cookies（需 SESSDATA/bili_jct/DedeUserID）")
    return c


def main():
    ap = argparse.ArgumentParser(description="补空间前 3 条动态并合并进 accounts.jsonl")
    ap.add_argument("--cookie-file", dest="cookie_file", required=True,
                    help="PiliPlus 导出的登录信息 JSON")
    ap.add_argument("--data", default=DEFAULT_DATA, help=f"数据目录（默认 {DEFAULT_DATA}）")
    ap.add_argument("--only", choices=["uncertain", "visit", "both"], default="both",
                    help="补哪些账号（默认 uncertain+visit）")
    ap.add_argument("--uids", default="", help="直接指定 UID，逗号分隔（优先于 --only）")
    ap.add_argument("--sleep", type=float, default=1.5)
    ap.add_argument("--dry-run", dest="dry_run", action="store_true")
    args = ap.parse_args()

    try:
        from bilibili_api import user, sync
        from bilibili_api import Credential
    except ImportError as e:
        raise SystemExit(f"缺少依赖：{e}（pip install bilibili-api-python httpx）")

    c = load_cookie(args.cookie_file)
    cred = Credential(sessdata=c.get("SESSDATA"), bili_jct=c.get("bili_jct"),
                      dedeuserid=c.get("DedeUserID"), buvid3=c.get("buvid3"))

    uids = []
    if args.uids:
        uids = [int(x) for x in args.uids.split(",") if x.strip()]
    else:
        for name in ({"uncertain": ["uncertain"], "visit": ["visit"],
                      "both": ["uncertain", "visit"]}[args.only]):
            p = os.path.join(args.data, "out", f"{name}.jsonl")
            if not os.path.exists(p):
                continue
            for line in open(p, encoding="utf-8"):
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                u, _ = (r.get("uid"), None) if isinstance(r.get("uid"), int) else (None, None)
                if isinstance(r.get("uid"), str) and r["uid"].isdigit():
                    u = int(r["uid"])
                if u:
                    uids.append(u)
    uids = list(dict.fromkeys(uids))
    if not uids:
        raise SystemExit("没有要补的账号（uncertain/visit 为空，或 uid 缺失）")
    print(f"待补动态账号：{len(uids)} 个，间隔 {args.sleep}s", file=sys.stderr)

    got = {}
    for i, mid in enumerate(uids, 1):
        try:
            res = sync(user.User(mid, credential=cred).get_dynamics_new())
            texts = []
            for it in ((res or {}).get("items") or [])[:3]:
                md = (it.get("modules") or {}).get("module_dynamic") or {}
                t = (md.get("desc") or {}).get("text") or ""
                if t:
                    texts.append(t[:200])
            got[str(mid)] = texts
            print(f"[{i}/{len(uids)}] {mid} → {len(texts)} 条动态", file=sys.stderr)
        except Exception as e:
            print(f"[{i}/{len(uids)}] {mid} 失败：{type(e).__name__} {str(e)[:80]}", file=sys.stderr)
        time.sleep(args.sleep)

    if args.dry_run:
        print(json.dumps({k: v for k, v in list(got.items())[:5]}, ensure_ascii=False, indent=1))
        return

    db = os.path.join(args.data, "accounts.jsonl")
    rows = []
    for line in open(db, encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    hit = 0
    for a in rows:
        u = a.get("uid")
        key = str(u) if u is not None else None
        texts = got.get(key) if key else None
        if texts:
            cur = list(a.get("dynamics") or [])
            for t in texts:
                if t not in cur:
                    cur.append(t)
            a["dynamics"] = cur[:3]
            a["visited"] = True
            hit += 1
    with open(db, "w", encoding="utf-8") as f:
        for a in rows:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
    print(json.dumps({"accounts": len(rows), "updated": hit,
                      "fetched": len(got), "with_dynamics": sum(1 for v in got.values() if v)},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
