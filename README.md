# biliblock

> GitHub 仓库名：`bilibili-fishstorm-block`

给定 B 站视频 BV 号，匿名采集评论区账号，按可配置规则打分，生成可直接导入的屏蔽名单。

> 当前状态：**本地 MVP 可用**（采集 → 入库 → 评分 → 导出全链路已跑通，138 个测试）。
> GitHub Actions 自动化暂未启用，功能稳定后再公开仓库并接入。

## 能做什么

```mermaid
flowchart LR
    BV[BV 号] --> C[匿名采集<br/>主评论 + 楼中楼]
    C --> DB[(SQLite)]
    DB --> S[规则评分]
    S --> DB
    DB --> E[导出]
    E --> P[PiliPlus JSON]
    E --> CSV[CSV]
    E --> J[canonical JSON]
```

- 匿名采集：实测可翻完主评论与楼中楼，不需要 Cookie，不需要 WBI 签名。
- 风控优先：限速、请求预算、风控码即停、普通错误有限重试，全部在 `config/risk.yaml`。
- 断点续跑：`partial` 视频下次从上次页继续，每页落库一次游标。
- 新鲜度窗口：默认跳过 48 小时内检查过的视频，避免重复抓取。
- 热门发现：每日取热门列表第 1 页（50 条）入队，按队列采集。
- 幂等入库：重复跑同一视频不会重复插入账号/评论。
- 申诉通道：提交 UID 立即从当前名单移除；累计 3 次后永久排除。
- 规则外置：昵称、等级、评论文本、动态多字段计分，改规则不动代码。
- 可审计：判定带规则版本、命中规则、来源视频、采样完整度。
- 可扩展：采集器 / 评分器 / 导出器都是注册表插件，见 [`docs/extending.md`](docs/extending.md)。

## 快速开始

```bash
uv sync --extra dev

# 初始化数据库（默认 data/biliblock.sqlite3）
uv run python -m biliblock init

# 采集 + 评分 + 导出
uv run python -m biliblock run --bvid BV1Y11kzrEMd --outdir dist

# 只看采集
uv run python -m biliblock collect --bvid BV1Y11kzrEMd --max-main-pages 2

# 重新评分 / 重新导出 / 查看状态
uv run python -m biliblock score
uv run python -m biliblock export --outdir dist
uv run python -m biliblock status
```

默认每页间隔 1.5s、单视频主评论最多 40 页、每个主评论楼中楼最多 40 页。
页数可用 `--max-main-pages` / `--max-reply-pages` 收紧；间隔在 `config/risk.yaml`，命令行不能调小。

### 每日热门流程

```bash
# 1. 取热门第 1 页（50 条）入队
uv run python -m biliblock discover --source popular

# 2. 处理到期队列：跳过 48 小时内检查过的，最多 50 个
uv run python -m biliblock run --queued --limit 50 --min-interval-hours 48
```

断点续跑：`partial` 的视频下次会从上次页继续，每页 checkpoint 一次。
重复检查的量化与规避见 [`docs/duplicates.md`](docs/duplicates.md)。
在线工作方式（Issue 提交、每日 50+50、data 分支、Release、Cookie 兜底）见 [`docs/online-workflow.md`](docs/online-workflow.md)。

### 人工复核

```bash
# 7~9 分默认不导出；确认后可人工拉黑
uv run python -m biliblock override --uid 123456 --decision block --reason "人工复核确认"
# 误判放行（不会再出现在导出中）
uv run python -m biliblock override --uid 123456 --decision allow --reason "正常用户"
# 申诉：立即移出名单，累计 3 次永久排除
uv run python -m biliblock appeal --uid 123456 --actor issue --issue-number 1
```

## 命令

| 命令 | 作用 |
|---|---|
| `init` | 建库，打印表与已注册组件 |
| `discover` | 取热门列表入队（默认 1 页 50 条） |
| `collect` | 采集评论并入库（`--bvid` 或 `--queued`） |
| `score` | 对库中全部账号评分 |
| `export` | 从数据库导出名单 |
| `run` | collect + score + export |
| `status` | 视频、到期、判定、账号、评论计数 |
| `override` | 人工 block/allow，优先于自动判定 |
| `appeal` | 记录 UID 申诉：立即移出，3 次后永久排除 |

通用参数：`--db`、`--rules config/rules.yaml`、`--risk config/risk.yaml`。

## 评分

规则见 [`config/rules.yaml`](config/rules.yaml)：

| 字段 | 规则示例 | 分值 |
|---|---|---|
| 等级 | 1–2 级 / 3 级 | +7 / +5 |
| 昵称 | `肥鱼`、`白饭` / `家的…鱼` / `鲸`、`鱼` | +10 / +5 / +3 |
| 评论 | `「…」`、`这…比…还`、`本喵` | +10 |
| 评论 | `不是…是`、`这…我认`、`用得准` | +7 |
| 动态 | `^【…】`（前 3 条） | +7 |

- `block`：≥ 10 分，进入导出。
- `uncertain`：7–9 分，**默认不导出**；可用 `override` 人工确认。
- `pass`：0–6 分，不导出。
- `visit`：字段不足、等待补动态，不导出。

## 导出格式

| 文件 | 说明 |
|---|---|
| `piliplus-blackMids.json` | 纯 int JSON 数组，PiliPlus 本地黑名单直接导入（合并去重） |
| `piliplus-new.json` | 最近 26 小时首次出现的新增 UID，便于每日增量导入 |
| `uids.csv` | uid、判定、分数、首次/最近发现、来源 BV |
| `canonical.json` | 带 schema 版本与规则版本，供其他工具/格式扩展 |

导出只包含 UID 与聚合元数据，不包含昵称、签名、评论原文。

## 采集与风控

`config/risk.yaml` 控制：

- `min_interval_seconds`：请求间隔（默认 1.5s）
- `max_requests_per_run`：单次运行请求预算（默认 2000）
- `max_main_pages_per_video` / `max_reply_pages_per_root`：页数上限
- `stop_codes`：`-352` / `-412` / `-799` 立即停止，不重试

每个视频的页数、条数、结束原因、请求数、耗时写入 `video_runs.sampling_json`。
实测（1 页主评论 + 每楼 1 页，BV1Y11kzrEMd）：

```text
22 请求 / 31.6s / 366 账号 / 406 评论
判定：block 6 / uncertain 6 / pass 354
```

## 目录

```text
config/
  rules.yaml            评分规则
  risk.yaml             限速/预算/风控码
src/biliblock/
  cli.py                命令行
  service.py            编排：采集 → 评分 → 导出
  registry.py           collector/scorer/exporter 注册表
  risk.py               限速器、请求预算、GuardedClient
  rules.py scoring.py   规则加载与评分引擎
  db.py repository.py   SQLite 与仓储
  collector/            匿名 HTTP 采集
  exporters/            piliplus / csv / canonical
docs/
  architecture.md       架构设计
  feasibility.md        API 与格式调研、匿名实测记录
  extending.md          扩展指南
  duplicates.md         重复检查评估与规避
  database-size.md      数据库大小与增长评估
  online-workflow.md    GitHub 在线工作方式
tests/                  138 个测试，无真实网络请求
```

## 已知限制

- 匿名采集会受 B 站风控与出口 IP 影响；失败时任务标记为 `partial`/`failed`，不代表「没有可疑账号」。
- GitHub Actions 已实测：view 接口会被 412 拦截，采集器已改为本地 BV→AID 转换，评论接口可正常访问。
- 热门列表每页最多 50 条，总量动态（当前约 600–700 条）；默认只取 1 页。
- 账号动态补全（把 7 分推到 10 分）尚未实现，当前 7–9 分一律留待人工复核。
- 评分是启发式，不构成平台结论；导入前请自行复核。

