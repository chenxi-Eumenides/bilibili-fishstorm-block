#!/usr/bin/env python3
"""PiliPlus 楼中楼 AI 账号「批量本地拉黑」工具（API 优先，极简命令集）。

流程（每批只需 2~4 次 UI 操作）：
    fetch  →  score  →  build  →  （App 从剪贴板导入）  →  verify  →  report

命令：
    fetch    API 抓整楼楼中楼（含 UID/等级/签名）→ accounts.jsonl
    score    计分 → out/{verdicts,uncertain,visit,summary}[,review.md]
    build    确定项 → confirmed.txt + out/failed.jsonl + import/import_<时间>.json
    verify   两份导出 diff → out/verification.json
    report   汇总 → out/report.md
    selftest 带断言的回归自测

数据目录默认 /sdcard/Download/DSH-Go/pili-block（--data 或 PIBLOCK_DATA 覆盖）。

规则（直接改 RULES，改完跑 selftest）：
  等级 1-2 级 +7、3 级 +5；名称 肥鱼|白饭 +10、家的.{0,4}鱼 +5、鲸|魚|鱼|鲸鱼 +3；
  评论 「…」+10、这…比…还/更 +10、真正…该…的是 +10、本喵 +10；
       不是…是(可带逗号) +7、这…我认 +7、比…实在 +7、用得准 +7；本鱼 +5、—— +3；不过 +1、实在 +1；
  动态 ^【…】+7。阈值 CONFIRM=10（≥确定）/ SUSPECT=7（7~9 可疑）。
  口径：同规则同字段只计一次；多评论取最高分；动态前 3 条任一命中；名称规则可叠加。

API 要点：
  - 匿名调 /x/v2/reply/reply 只给第 1 页；带登录 cookie 才能翻完整楼。
  - cookie 来自 PiliPlus：设置 → 关于 → 导入/导出登录信息 → 导出文件至本地。
  - 每页间隔 1.5s，失败不重试（-352/-412 风控）。
"""
import argparse, glob, json, os, re, sys, time, urllib.request

DATA_DIR = os.environ.get("PIBLOCK_DATA", "/sdcard/Download/DSH-Go/pili-block")

CONFIRM = 10
SUSPECT = 7
MAX_DYNAMIC_BONUS = 7
MAX_SIGNATURE_BONUS = 0

RULES = [
    {"id": "lv_le2", "field": "level", "weight": 7, "test": ("<=", 2)},
    {"id": "lv_eq3", "field": "level", "weight": 5, "test": ("==", 3)},
    {"id": "name_10", "field": "name", "weight": 10, "regex": r"肥鱼|白饭"},
    {"id": "name_5",  "field": "name", "weight": 5,  "regex": r"家的.{0,4}鱼"},
    {"id": "name_3",  "field": "name", "weight": 3,  "regex": r"鲸|魚|鱼|鲸鱼"},
    {"id": "cmt_10_bracket", "field": "comment", "weight": 10, "regex": r"「[^「」]{1,30}」"},
    {"id": "cmt_10_bi_hai",  "field": "comment", "weight": 10, "regex": r"这.{1,8}比.{1,8}还"},
    {"id": "cmt_10_bi_geng", "field": "comment", "weight": 10, "regex": r"这.{1,8}比.{1,8}更"},
    {"id": "cmt_10_yinggai", "field": "comment", "weight": 10, "regex": r"真正.{1,6}该.{1,6}的是"},
    {"id": "cmt_10_benmiao", "field": "comment", "weight": 10, "regex": r"本喵"},
    # +7：固定词之间的 xx 允许 0~1 个逗号（[，,]? 可选）
    {"id": "cmt_7_bushi",    "field": "comment", "weight": 7,  "regex": r"不是[^。！？\n]{1,10}[，,]?是"},
    {"id": "cmt_7_wo_ren",   "field": "comment", "weight": 7,  "regex": r"这[^。！？\n]{1,12}[，,]?我认"},
    {"id": "cmt_7_bi_shizai","field": "comment", "weight": 7,  "regex": r"比[^。！？\n]{1,12}[，,]?实在"},
    {"id": "cmt_7_zhun",     "field": "comment", "weight": 7,  "regex": r"用得准"},
    {"id": "cmt_5_benyu",    "field": "comment", "weight": 5,  "regex": r"本鱼"},
    {"id": "cmt_3_dash",     "field": "comment", "weight": 3,  "regex": r"——"},
    {"id": "cmt_1_buguo",    "field": "comment", "weight": 1,  "regex": r"不过"},
    {"id": "cmt_1_shizai",   "field": "comment", "weight": 1,  "regex": r"实在"},
    {"id": "dyn_bracket", "field": "dynamic", "weight": 7, "regex": r"^【[^】]{1,40}】"},
    {"id": "sign_todo", "field": "signature", "weight": 0, "regex": r".+"},
    {"id": "uid_todo",  "field": "uid",       "weight": 0, "regex": r"^\d{15,}$"},
]
FIELD_ORDER = ("level", "name", "comment", "dynamic", "signature", "uid")
LIST_FIELDS = ("comments", "dynamics")
UA = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Mobile Safari/537.36")


# ---------------------------------------------------------------- 基础工具

def data_path(*parts):
    return os.path.join(DATA_DIR, *parts)


def ensure_dirs():
    for sub in ("export", "import", "out"):
        os.makedirs(data_path(sub), exist_ok=True)


def norm_uid(v):
    """只接受纯数字；遮罩串（«银行卡 ****5319»）返回 None 并保留原文。"""
    if v is None or isinstance(v, bool):
        return None, None
    if isinstance(v, int):
        return v, None
    s = str(v).strip()
    if s.isdigit():
        return int(s), None
    return None, (s or None)


def norm_level(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.search(r"\d+", str(v))
    return int(m.group()) if m else None


def identity_key(a):
    uid, _ = norm_uid(a.get("uid"))
    if uid is not None:
        return ("uid", uid)
    name = (a.get("name") or "").strip()
    return ("name", name) if name else None


def merge_into(dst, src):
    """列表取并集，标量非空覆盖（None 不覆盖已有值）。"""
    for k, v in src.items():
        if k in LIST_FIELDS:
            cur = list(dst.get(k) or [])
            for x in (v or []):
                if x not in cur:
                    cur.append(x)
            if cur or k not in dst:
                dst[k] = cur
        elif v is not None:
            dst[k] = v
    return dst


def read_jsonl(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"警告: {os.path.basename(path)}:{n} JSON 解析失败，跳过", file=sys.stderr)


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=4)
    os.replace(tmp, path)


def load_json_array(path):
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"读取失败 {path}: {e}")
    if not isinstance(data, list):
        raise SystemExit(f"{path} 不是 JSON 数组")
    out = []
    for x in data:
        u, _ = norm_uid(x)
        if u is None:
            raise SystemExit(f"{path} 含非数字元素 {x!r}")
        out.append(u)
    return out


def export_sort_key(p):
    m = re.search(r"(\d{14})", os.path.basename(p))
    ts = m.group(1) if m else time.strftime("%Y%m%d%H%M%S", time.localtime(os.path.getmtime(p)))
    return (ts, os.path.getmtime(p))


def list_exports():
    return sorted(glob.glob(data_path("export", "*.json")), key=export_sort_key)


# ---------------------------------------------------------------- 计分引擎

class Engine:
    def __init__(self, confirm=CONFIRM, suspect=SUSPECT):
        self.rules = [dict(r) for r in RULES]
        for r in self.rules:
            if "regex" in r:
                r["_re"] = re.compile(r["regex"])
        self.confirm, self.suspect = confirm, suspect

    def _hit(self, rule, value):
        if value is None:
            return False
        if "test" in rule:
            op, num = rule["test"]
            if not isinstance(value, (int, float)):
                return False
            return value <= num if op == "<=" else value == num
        return bool(rule["_re"].search(str(value)))

    @staticmethod
    def _w(rules, rid):
        for r in rules:
            if r["id"] == rid:
                return r["weight"]
        return 0

    def score(self, acct):
        matched, total = [], 0
        for field in FIELD_ORDER:
            fr = [r for r in self.rules if r["field"] == field and r["weight"] > 0]
            if not fr:
                continue
            if field == "comment":
                best, ids = 0, []
                for c in (acct.get("comments") or []):
                    s, hit = 0, []
                    for r in fr:
                        if self._hit(r, c):
                            s += r["weight"]
                            hit.append(r["id"])
                    if s > best:
                        best, ids = s, hit
                total += best
                matched += [{"id": i, "weight": self._w(fr, i)} for i in ids]
            elif field == "dynamic":
                hit = []
                for d in (acct.get("dynamics") or [])[:3]:
                    for r in fr:
                        if self._hit(r, d) and r["id"] not in hit:
                            total += r["weight"]
                            hit.append(r["id"])
                matched += [{"id": i, "weight": self._w(fr, i)} for i in hit]
            else:
                for r in fr:
                    if self._hit(r, acct.get(field)):
                        total += r["weight"]
                        matched.append({"id": r["id"], "weight": r["weight"]})
        return total, matched

    def partial(self, acct):
        return self.score({"level": acct.get("level"), "name": acct.get("name"),
                           "comments": acct.get("comments")})

    def decide(self, acct):
        rv = acct.get("review")
        if rv in ("block", "pass"):
            score, matched = self.score(acct)
            return {"uid": acct.get("uid"), "verdict": rv, "score": score,
                    "matched": matched, "stage": "review"}
        full = bool(acct.get("visited")) or acct.get("signature") is not None \
            or bool(acct.get("dynamics"))
        if full:
            score, matched = self.score(acct)
            return {"uid": acct.get("uid"),
                    "verdict": "block" if score >= self.confirm else
                               "uncertain" if score >= self.suspect else "pass",
                    "score": score, "matched": matched, "stage": "full"}
        p, pm = self.partial(acct)
        if p >= self.confirm:
            return {"uid": acct.get("uid"), "verdict": "block", "score": p,
                    "matched": pm, "stage": "partial"}
        upper = p + MAX_DYNAMIC_BONUS + MAX_SIGNATURE_BONUS
        if p == 0 or upper < self.suspect:
            return {"uid": acct.get("uid"), "verdict": "pass", "score": p,
                    "matched": pm, "stage": "partial", "upper": upper}
        return {"uid": acct.get("uid"), "verdict": "visit", "score": p,
                "matched": pm, "stage": "partial", "upper": upper}


def load_engine():
    return Engine()


# ---------------------------------------------------------------- API 采集

def load_cookie(path):
    """从 PiliPlus 导出的登录信息 JSON 里提取 Cookie 串（不回显任何值）。"""
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"读取登录信息失败 {path}: {e}")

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
        raise SystemExit(f"{path} 中找不到 cookies（需含 SESSDATA/bili_jct/DedeUserID）")
    return "; ".join(f"{k}={v}" for k, v in c.items() if v)


def api_get(url, cookie, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": "https://www.bilibili.com/",
        "Accept": "application/json", "Cookie": cookie})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def find_root(aid, cookie, find=None, find_user=None, max_pages=40):
    nxt = 0
    for _ in range(max_pages):
        j = api_get(f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={aid}"
                    f"&mode=3&next={nxt}&ps=20", cookie)
        data = j.get("data") or {}
        for r in data.get("replies") or []:
            msg = (r.get("content") or {}).get("message", "")
            user = (r.get("member") or {}).get("uname", "")
            if (find and find in msg) or (find_user and find_user == user):
                return r["rpid"]
        cur = data.get("cursor") or {}
        nxt = cur.get("next")
        if not nxt or cur.get("is_end"):
            break
        time.sleep(1.2)
    return None


def fetch_replies(aid, root, cookie, sleep=1.5, max_pages=40):
    rows = []
    for pn in range(1, max_pages + 1):
        j = api_get(f"https://api.bilibili.com/x/v2/reply/reply?type=1&oid={aid}"
                    f"&root={root}&ps=20&pn={pn}", cookie)
        rs = (j.get("data") or {}).get("replies") or []
        if not rs:
            break
        for r in rs:
            m = r.get("member") or {}
            rows.append({
                "uid": norm_uid(m.get("mid"))[0], "name": m.get("uname"),
                "level": (m.get("level_info") or {}).get("current_level"),
                "ip": None, "signature": m.get("sign") or None,
                "comments": [(r.get("content") or {}).get("message", "")][:1],
                "dynamics": [], "visited": True,
            })
        time.sleep(sleep)
    return rows


def merge_accounts(rows, db):
    """把 rows 并入 accounts.jsonl：uid 优先、其次昵称；返回统计。"""
    kept, index = [], {}
    for a in read_jsonl(db):
        kept.append(a)
        for k in (identity_key(a), ("name", (a.get("name") or "").strip())):
            if k and not (k[0] == "name" and not k[1]):
                index.setdefault(k, len(kept) - 1)
    added = merged = 0
    for r in rows:
        r["uid"] = norm_uid(r.get("uid"))[0]
        k = identity_key(r)
        idx = None
        for key in (k, ("name", (r.get("name") or "").strip())):
            if key and key in index:
                idx = index[key]
                break
        if idx is None:
            kept.append(r)
            idx = len(kept) - 1
            added += 1
        else:
            merge_into(kept[idx], r)
            merged += 1
        for key in (identity_key(kept[idx]), ("name", (kept[idx].get("name") or "").strip())):
            if key:
                index[key] = idx
    write_jsonl(db, kept)
    return added, merged, len(kept)


# ---------------------------------------------------------------- 命令

def cmd_fetch(args):
    cookie = load_cookie(args.cookie_file)
    aid = args.aid
    if not aid:
        if not args.bvid:
            raise SystemExit("需要 --aid 或 --bvid")
        j = api_get(f"https://api.bilibili.com/x/web-interface/view?bvid={args.bvid}", cookie)
        aid = (j.get("data") or {}).get("aid")
        if not aid:
            raise SystemExit(f"取 aid 失败: {j.get('code')} {j.get('message')}")
    root = args.root
    if not root:
        if not args.find and not args.find_user:
            raise SystemExit("需要 --root，或用 --find/--find-user 自动定位主评论")
        root = find_root(aid, cookie, args.find, args.find_user, args.max_scan_pages)
        if not root:
            raise SystemExit("没找到匹配的主评论，请用 --root <rpid> 指定")
    rows = fetch_replies(aid, int(root), cookie, sleep=args.sleep, max_pages=args.max_pages)
    if not rows:
        raise SystemExit("没抓到楼中楼（无权限 / 无回复 / 风控）")
    out = args.out or f"/tmp/fetch_{time.strftime('%Y%m%d%H%M%S')}.jsonl"
    write_jsonl(out, rows)
    res = {"aid": aid, "root": root, "replies": len(rows),
           "unique_uid": len({r["uid"] for r in rows if r.get("uid") is not None}), "out": out}
    if not args.no_add:
        added, merged, total = merge_accounts(rows, args.db or data_path("accounts.jsonl"))
        res.update({"added": added, "merged": merged, "db_total": total})
    print(json.dumps(res, ensure_ascii=False))


def cmd_score(args):
    eng = load_engine()
    inp = args.inp or data_path("accounts.jsonl")
    if args.inp and not os.path.exists(inp):
        raise SystemExit(f"--in 不存在: {inp}")
    outdir = args.outdir or data_path("out")
    os.makedirs(outdir, exist_ok=True)
    buckets = {"block": [], "pass": [], "uncertain": [], "visit": []}
    for acct in read_jsonl(inp):
        d = eng.decide(acct)
        if d["verdict"] == "visit":
            buckets["visit"].append(dict(acct, _score=d["score"]))
        elif d["verdict"] == "uncertain":
            buckets["uncertain"].append({
                "uid": d["uid"], "verdict": "uncertain", "score": d["score"],
                "matched": d["matched"], "name": acct.get("name"),
                "level": acct.get("level"), "ip": acct.get("ip"),
                "signature": acct.get("signature"),
                "comments": (acct.get("comments") or [])[:3],
                "dynamics": (acct.get("dynamics") or [])[:3]})
        else:
            buckets[d["verdict"]].append(d)
    write_jsonl(os.path.join(outdir, "verdicts.jsonl"), buckets["block"] + buckets["pass"])
    write_jsonl(os.path.join(outdir, "uncertain.jsonl"), buckets["uncertain"])
    write_jsonl(os.path.join(outdir, "visit.jsonl"), buckets["visit"])
    summary = {"block": len(buckets["block"]), "pass": len(buckets["pass"]),
               "uncertain": len(buckets["uncertain"]), "visit": len(buckets["visit"]),
               "confirm": CONFIRM, "suspect": SUSPECT}
    write_json(os.path.join(outdir, "summary.json"), summary)
    print(json.dumps(summary, ensure_ascii=False))
    if args.review:
        write_review(inp, os.path.join(outdir, "review.md"))


def write_review(inp, out):
    eng = load_engine()
    rows = []
    for a in read_jsonl(inp):
        d = eng.decide(a)
        cmt = " / ".join((c or "")[:60] for c in (a.get("comments") or [])[:2])
        dyn = " | ".join(f"{i+1}:{(t or '')[:24]}" for i, t in enumerate((a.get("dynamics") or [])[:3]))
        rows.append((d["verdict"], d["score"], a.get("uid"), a.get("name"),
                     a.get("level"), "楼主" if a.get("op") else "回复",
                     d["matched"], cmt.replace("\n", " "), dyn.replace("\n", " ")))
    order = {"block": 0, "uncertain": 1, "visit": 2, "pass": 3}
    rows.sort(key=lambda r: (order.get(r[0], 9), -r[1]))
    lines = ["| 判定 | 分 | uid | 昵称 | 等级 | 位置 | 命中规则 | 评论 | 动态前3 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for v, s, uid, name, lv, role, m, cmt, dyn in rows:
        lines.append(f"| {v} | {s} | {uid} | {name} | {lv} | {role} | "
                     f"{','.join(x['id'] for x in m) or '-'} | {cmt} | {dyn} |")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    open(out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"review -> {out} ({len(rows)} 行)")


def cmd_build(args):
    """确定项 → confirmed.txt + failed.jsonl + import/*.json（一条命令完成）。"""
    verdicts = args.verdicts or data_path("out", "verdicts.jsonl")
    if not os.path.exists(verdicts):
        raise SystemExit(f"缺少 {verdicts}，先跑 score")
    eng = load_engine()
    accounts = list(read_jsonl(data_path("accounts.jsonl")))
    blocks = {}
    for a in accounts:
        d = eng.decide(a)
        if d["verdict"] == "block":
            blocks[id(a)] = d
    uids, failed = [], []
    for a in accounts:
        d = blocks.get(id(a))
        if not d:
            continue
        u, raw = norm_uid(a.get("uid"))
        if u is None:
            failed.append({"name": a.get("name"), "level": a.get("level"),
                           "ip": a.get("ip"), "uid_raw": raw or a.get("uid_raw"),
                           "comments": a.get("comments"), "score": d["score"],
                           "reason": "uid_masked（不导入，仅汇报）" if (raw or a.get("uid_raw"))
                           else "uid_missing（不导入，仅汇报）"})
        else:
            uids.append(u)
    uids = list(dict.fromkeys(uids))
    # 默认排除最新导出里已有的 UID（只导入真正新增的）
    already = 0
    if not args.no_filter:
        files = list_exports()
        if files:
            blocked = set(load_json_array(files[-1]))
            before = len(uids)
            uids = [u for u in uids if u not in blocked]
            already = before - len(uids)
    open(data_path("confirmed.txt"), "w", encoding="utf-8").write(
        "".join(f"{u}\n" for u in uids))
    write_jsonl(data_path("out", "failed.jsonl"), failed)
    if not uids:
        print(json.dumps({"confirmed": 0, "failed": len(failed),
                          "note": "无可导入 UID，未生成导入文件"}, ensure_ascii=False))
        return
    base = []
    if args.with_base:
        files = list_exports()
        if files:
            base = load_json_array(files[-1])
    seen, dup, out = set(base), 0, list(base)
    fresh = 0
    for u in uids:
        if u in seen:
            dup += 1
            continue
        seen.add(u)
        out.append(u)
        fresh += 1
    if fresh == 0:
        raise SystemExit(f"{len(uids)} 个 UID 都已在基线里（dup={dup}），无需导入")
    dst = args.out or data_path("import",
                                f"import_{time.strftime('%Y%m%d%H%M%S')}_{os.getpid()}.json")
    write_json(dst, out)
    print(json.dumps({"confirmed": len(uids) + already, "already_blocked": already,
                      "to_import": len(uids), "failed": len(failed),
                      "new": fresh, "dup": dup, "total": len(out), "out": dst},
                     ensure_ascii=False))


def cmd_verify(args):
    files = list_exports()
    after = args.after
    if after:
        after = os.path.abspath(after)
        if not after.startswith(os.path.abspath(data_path("export")) + os.sep):
            load_json_array(after)  # 先校验
            dst = data_path("export", os.path.basename(after))
            if os.path.exists(dst):
                stem, ext = os.path.splitext(os.path.basename(after))
                dst = data_path("export", f"{stem}_{time.strftime('%H%M%S')}{ext}")
            os.replace(after, dst) if os.path.exists(after) else None
            after = dst
        files = list_exports()
    if not after:
        if len(files) < 2:
            raise SystemExit(f"需要两份导出（export/ 现有 {len(files)} 份）")
        after = files[-1]
    before = args.before
    if not before:
        others = [f for f in files if os.path.abspath(f) != os.path.abspath(after)]
        if not others:
            raise SystemExit("缺少基准导出：需要 export/ 下至少两份，或用 --before 指定")
        before = others[-1]
    if os.path.abspath(before) == os.path.abspath(after):
        raise SystemExit("--before 与 --after 是同一个文件")
    b, a = load_json_array(before), load_json_array(after)
    added = [u for u in a if u not in set(b)]
    lost = [u for u in b if u not in set(a)]
    res = {"before_file": before, "after_file": after,
           "before": len(b), "after": len(a),
           "added_count": len(added), "lost_count": len(lost),
           "added": added[:30], "lost": lost[:30],
           "truncated": len(added) > 30 or len(lost) > 30}
    write_json(data_path("out", "verification.json"), res)
    print(json.dumps(res, ensure_ascii=False))


def cmd_report(args):
    eng = load_engine()
    accounts = list(read_jsonl(data_path("accounts.jsonl")))
    groups = {"block": [], "pass": [], "uncertain": [], "visit": []}
    for a in accounts:
        groups[eng.decide(a)["verdict"]].append((a, eng.decide(a)))
    failed = list(read_jsonl(data_path("out", "failed.jsonl")))
    ver = None
    vpath = data_path("out", "verification.json")
    if os.path.exists(vpath):
        try:
            ver = json.load(open(vpath, encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ver = None
    L = ["# PiliPlus 本地拉黑报告", ""]
    L.append(f"- 候选 {len(accounts)}：确定 {len(groups['block'])} / 可疑 {len(groups['uncertain'])}"
             f" / 放行 {len(groups['pass'])} / 待补 {len(groups['visit'])} / 导入失败 {len(failed)}")
    if ver:
        L.append(f"- 核验：{ver['before']} → {ver['after']}，added={ver['added_count']}，"
                 f"lost={ver['lost_count']}")
    L += ["", "## 已拉黑（确定且 UID 可导入）", ""]
    n = 0
    for a, d in groups["block"]:
        u, _ = norm_uid(a.get("uid"))
        if u is None:
            continue
        n += 1
        L.append(f"- {a['name']} · {a['level']}级 · uid={u} · {d['score']}分 · "
                 f"{','.join(m['id'] for m in d['matched'])}")
    if n == 0:
        L.append("（无）")
    if groups["uncertain"]:
        L += ["", "## 可疑（7~9 分）", ""]
        for a, d in groups["uncertain"]:
            L.append(f"- {a['name']} · {a.get('level')}级 · uid={a.get('uid')} · "
                     f"{d['score']}分 · {','.join(m['id'] for m in d['matched'])}")
    if failed:
        L += ["", "## 导入失败（仅汇报）", ""]
        for f in failed:
            L.append(f"- {f['name']} · {f['level']}级 · {f['score']}分 · {f['reason']}")
    if groups["visit"]:
        L += ["", "## 待补字段", ""]
        for a, d in groups["visit"]:
            L.append(f"- {a['name']} · {a['level']}级 · {d['score']}分 · 上界 {d.get('upper')}")
    out = args.out or data_path("out", "report.md")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    open(out, "w", encoding="utf-8").write("\n".join(L) + "\n")
    print(f"report -> {out} ({len(accounts)} 候选)")


def cmd_selftest(args):
    eng = load_engine()
    cases = [
        ("动态【】→7分可疑（阈值7）",
         {"uid": 1, "name": "来自火星的处长sama", "level": 6, "comments": ["抽象派评论 我服"],
          "dynamics": ["【二次元……】…", "【哦花哇哇哟！…", "【打电动时间dao】…"]}, "uncertain", 7),
        ("名称+等级+评论叠加→35分拉黑",
         {"uid": 2, "name": "家的肥鱼", "level": 2,
          "comments": ["这AI比人还像人", "文案——不是人写的"], "dynamics": ["今天天气不错"]},
         "block", 35),
        ("部分字段→8分待补",
         {"uid": 3, "name": "小鲸", "level": 6, "comments": ["本鱼不同意"]}, "visit", 8),
        ("已visited→不再待补",
         {"uid": 4, "name": "小鲸", "level": 6, "comments": ["本鱼不同意"],
          "dynamics": [], "visited": True}, "uncertain", 8),
        ("繁体魚→3分",
         {"uid": 5, "name": "大肥魚-", "level": 4, "comments": ["操作菜先係實機演示嘅靈魂"],
          "dynamics": []}, "visit", 3),
    ]
    failures = 0
    # 新增评论规则：固定词之间的 xx 允许 0~1 个逗号
    rule_cases = [
        ("不是xx是xx（无逗号）", "不是AI是真人", 7),
        ("不是xx，是xx（有逗号）", "不是AI，是真人", 7),
        ("这xx我认", "这操作我认", 7),
        ("这xx，我认", "这操作，我认", 7),
        ("比xx实在", "比评测实在", 8),      # 7 + 实在 1
        ("用得准", "这词用得准", 7),
        ("本喵", "本喵来了", 10),
        ("不过", "不过挺好", 1),
        ("实在", "实在", 1),
    ]
    for label, text, want in rule_cases:
        got, _ = eng.score({"comments": [text]})
        ok = got == want
        print(f"[{'OK' if ok else 'FAIL'}] {label}: {got}分（期望 {want}）")
        failures += 0 if ok else 1
    for label, acct, want_v, want_s in cases:
        d = eng.decide(acct)
        ok = d["verdict"] == want_v and d["score"] == want_s
        print(f"[{'OK' if ok else 'FAIL'}] {label}: {d['verdict']} {d['score']}分")
        failures += 0 if ok else 1
    for label, got, want in [
        ("遮罩 uid 不截尾号", norm_uid("«银行卡 ****5319»"), (None, "«银行卡 ****5319»")),
        ("数字串 uid", norm_uid("181091232"), (181091232, None)),
        ("等级文本归一", norm_level("硬核6级"), 6),
    ]:
        ok = got == want
        print(f"[{'OK' if ok else 'FAIL'}] {label}: {got!r}")
        failures += 0 if ok else 1
    dst = {"name": "x", "comments": ["a"], "uid": None, "dynamics": []}
    merge_into(dst, {"name": "x", "comments": ["a", "b"], "uid": 5, "level": 2, "dynamics": ["d"]})
    ok = dst["comments"] == ["a", "b"] and dst["uid"] == 5 and dst["dynamics"] == ["d"]
    print(f"[{'OK' if ok else 'FAIL'}] 合并回填: {dst}")
    failures += 0 if ok else 1
    if failures:
        raise SystemExit(f"selftest 失败 {failures} 项")
    print("selftest OK")


def main():
    global DATA_DIR
    argv = sys.argv[1:]
    if "--data" in argv:
        i = argv.index("--data")
        if i + 1 < len(argv):
            DATA_DIR = argv[i + 1]
            del argv[i:i + 2]
        else:
            raise SystemExit("--data 需要一个目录参数")
    ap = argparse.ArgumentParser(
        description="PiliPlus 楼中楼 AI 账号批量本地拉黑（API 优先：fetch→score→build→verify→report）",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("fetch", help="API 抓整楼楼中楼 → accounts.jsonl（默认同时入库）")
    p.add_argument("--bvid"), p.add_argument("--aid", type=int)
    p.add_argument("--root", type=int, help="主评论 rpid")
    p.add_argument("--find", help="主评论内容关键词")
    p.add_argument("--find-user", dest="find_user", help="主评论作者昵称")
    p.add_argument("--cookie-file", dest="cookie_file", required=True,
                   help="PiliPlus 导出的登录信息 JSON")
    p.add_argument("--out"), p.add_argument("--db")
    p.add_argument("--sleep", type=float, default=1.5)
    p.add_argument("--max-pages", dest="max_pages", type=int, default=40)
    p.add_argument("--max-scan-pages", dest="max_scan_pages", type=int, default=40)
    p.add_argument("--no-add", dest="no_add", action="store_true", help="只写 jsonl，不入库")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("score", help="计分 → out/{verdicts,uncertain,visit,summary}")
    p.add_argument("--in", dest="inp"), p.add_argument("--outdir")
    p.add_argument("--review", action="store_true", help="同时写 out/review.md")
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("build", help="确定项 → confirmed.txt + failed.jsonl + import/*.json")
    p.add_argument("--with-base", dest="with_base", action="store_true",
                   help="把最近一份导出作为基线一起写入")
    p.add_argument("--verdicts"), p.add_argument("--out")
    p.add_argument("--no-filter", dest="no_filter", action="store_true",
                   help="不过滤：连已在最新导出里的 UID 一起写（默认只写新增）")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("verify", help="两份导出 diff → out/verification.json")
    p.add_argument("--before"), p.add_argument("--after",
                   help="新导出文件（可直接给 Downloads 里的路径，会移入 export/）")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("report", help="汇总 → out/report.md")
    p.add_argument("--out")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("selftest", help="带断言的回归自测")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    if args.cmd != "selftest":
        ensure_dirs()
    args.func(args)


if __name__ == "__main__":
    main()
