# 本地使用

> 在线自动化见 [online-workflow.md](online-workflow.md)。本地模式适合调试、补采、离线生成名单。

## 安装与初始化

```bash
uv sync --extra dev

# 初始化数据库（默认 data/biliblock.sqlite3）
uv run python -m biliblock init
```

## 常用命令

```bash
# 采集 + 评分 + 导出
uv run python -m biliblock run --bvid BV1Y11kzrEMd --outdir dist

# 只采集（可多个 --bvid）
uv run python -m biliblock collect --bvid BV1Y11kzrEMd --max-main-pages 2

# 重新评分 / 重新导出 / 查看状态
uv run python -m biliblock score
uv run python -m biliblock export --outdir dist
uv run python -m biliblock status
```

默认请求间隔 1.0s ± 0.3s；单视频采样上限为 40 主评论 / 每楼 200 回复 / 总回复 2000（`config/risk.yaml`）。
需要更深采样时显式调大 `--max-total-main-pages` / `--max-main-pages`。

### 热门发现与队列

```bash
# 取热门第 1 页（20 条）入队
uv run python -m biliblock discover --source popular

# 处理到期队列：跳过 48 小时内检查过的，最多 50 个
uv run python -m biliblock run --queued --limit 50 --min-interval-hours 48
```

### 人工复核与申诉

```bash
# 7~9 分默认不导出；确认后可人工拉黑
uv run python -m biliblock override --uid 123456 --decision block --reason "人工复核确认"
# 误判放行（不会再出现在导出中）
uv run python -m biliblock override --uid 123456 --decision allow --reason "正常用户"
# 申诉：仅对当前名单中的 UID 计数，下一次发布生效；累计 3 次永久排除
uv run python -m biliblock appeal --uid 123456 --actor issue --issue-number 1
```

## 命令表

| 命令 | 作用 |
|---|---|
| `init` | 建库，打印表与已注册组件 |
| `discover` | 取热门列表入队（默认 1 页 20 条） |
| `collect` | 采集评论并入库（`--bvid` 或 `--queued`） |
| `score` | 对库中全部账号评分 |
| `export` | 从数据库导出名单 |
| `run` | collect + score + export |
| `status` | 视频、到期、判定、账号、评论计数 |
| `override` | 人工 block/allow，优先于自动判定 |
| `appeal` | 记录 UID 申诉：立即移出，3 次后永久排除 |

通用参数：`--db`、`--rules config/rules.yaml`、`--risk config/risk.yaml`。

## 评分

规则见 [`config/rules.yaml`](../config/rules.yaml)：

| 字段 | 规则示例 | 分值 |
|---|---|---|
| 等级 | 1–2 级 / 3 级 | +7 / +5 |
| 昵称 | `肥鱼`、`白饭` / `家的…鱼` / `鲸`、`鱼` | +10 / +5 / +3 |
| 评论 | `「…」`、`这…比…还`、`本喵` | +10 |
| 评论 | `不是…是`、`这…我认`、`用得准` | +7 |
| 动态 | `^【…】`（前 3 条） | +7 |

- `block`：≥ 10 分，进入导出。
- `uncertain`：7–9 分，默认不导出。
- `pass`：0–6 分，不导出。
- `visit`：字段不足、等待补动态，不导出。

## 导出格式

| 文件 | 说明 |
|---|---|
| `piliplus_blocklist_YYYY-MM-DD.json` | 纯 int JSON 数组，PiliPlus 本地黑名单直接导入（合并去重） |
| `piliplus_blocklist_YYYY-MM-DD_new.json` | 可选，最近 26 小时新增；不在 Release 发布 |
| `biliblock_blocklist_YYYY-MM-DD.csv` | uid、昵称、等级、判定、分数、命中规则、规则版本、来源 BV |
| `biliblock_blocklist_YYYY-MM-DD_comments.csv` | 本地可选，评论级全信息，一条评论一行；不发布 |
| `bilimiao_blocklist_YYYY-MM-DD.txt` | Bilimiao 纯文本备份，UPPERS 段 |
| `biliblock_blocklist_YYYY-MM-DD.json` | canonical JSON，可选，默认不导出；用 `--formats canonical` |

导出只包含 UID 与聚合元数据，不包含昵称、签名、评论原文。

## 风控配置

`config/risk.yaml` 控制：

- `min_interval_seconds` / `jitter_seconds`：请求间隔 1.0s ± 0.3s
- `max_requests_per_run`：单次运行请求预算（默认 6000）
- `max_main_comments_per_video`：单视频主评论上限（默认 40）
- `max_total_replies_per_video`：单视频总回复上限（默认 2000）
- `max_reply_pages_per_root`：每楼主评论回复页上限（默认 10）
- `max_consecutive_empty_roots`：连续无回复主评论停止阈值（默认 10）
- `retention_days`：block 数据保留天数（默认 180），超过只留 UID
- `max_main_pages_per_video`：单次主评论页上限（默认 2）
- `freshness_hours`：`--queued` 的新鲜度窗口（默认 48h）
- `stop_codes`：`-352` / `-412` / `-799` 立即停止，不重试

采样信息写入 `video_runs.sampling_json`，包含页数、条数、停止原因、请求数、耗时。

## 代码结构与测试

```text
config/                  rules.yaml / risk.yaml
src/biliblock/
  cli.py                 命令行
  service.py             编排：采集 → 评分 → 导出
  registry.py            collector/scorer/exporter 注册表
  risk.py                限速器、请求预算、GuardedClient
  rules.py scoring.py    规则加载与评分引擎
  db.py repository.py    SQLite 与仓储
  collector/             匿名 HTTP 采集
  exporters/             piliplus / csv / canonical
tests/                   140 个测试，无真实网络请求
```

```bash
uv run pytest -q
uv run ruff check src tests
uv run mypy src
```

## 已知限制

- 匿名采集会受 B 站风控与出口 IP 影响；失败时任务标记为 `partial`/`failed`，不代表「没有可疑账号」。
- GitHub Actions 已实测：`view` 接口会被 412 拦截，采集器已改为本地 BV→AID 转换，评论接口可正常访问。
- 热门列表每页最多 50 条，总量动态；默认只取 20 条。
- 账号动态补全未实现，7–9 分一律不导出。
- 评分是启发式，不构成平台结论。
