# 架构设计

> 状态：设计稿（v0.1）。当前阶段先本地跑通，GitHub Actions 只做方案预留，功能稳定后再公开仓库并启用自动化。

## 1. 目标与非目标

### 目标

给定一批 B 站视频 BV 号，自动：

1. 采集评论区（主评论 + 楼中楼）的公开账号信息与评论文本；
2. 用可配置规则给账号打分，区分 `block` / `uncertain` / `pass`；
3. 把证据、判定、人工覆盖持久化到 SQLite，跨天累积、幂等去重；
4. 从数据库生成可导入文件（PiliPlus、CSV；canonical JSON 可选）；
5. 本地 CLI 可一键跑完整流程；未来由 GitHub Actions 每日定时执行并发布 Release。

### 非目标

- 不做「全站账号画像」，只处理用户提交/指定视频的评论区。
- 不自动调用官方拉黑接口，不替用户操作账号。
- 不承诺抓取完整。匿名访问存在分页/风控限制，结果必须标注采样完整度。
- 不发布昵称、签名、评论文本等个人信息到 Release，只发布 UID 与聚合统计。

## 2. 可行性结论

| 能力 | 结论 |
|---|---|
| 主评论分页 | 匿名可翻页：`pagination_str` 游标，实测连续 15 页正常 |
| 楼中楼分页 | 匿名可翻页：`pn` 页码，实测翻到 24 页（441 条）末尾 |
| 账号等级/昵称/签名 | 评论接口随回复返回，无需额外请求 |
| 空间动态补全 | 需要 WBI 签名，匿名常触发 `-352`，属尽力而为 |
| GitHub Actions 出口 IP | 共享云 IP 可能被 `-412` 整体拦截；必须支持匿名降级 + 风控即停 |
| 每日自动更新 | 可行，但允许「今天没跑成」，需记录状态并留待下次续跑 |
| PiliPlus 导入 | 已确认源码：`Set<int>`，纯 int JSON 数组，导入为合并去重，无条数上限检查 |

## 3. 系统上下文

```mermaid
flowchart LR
    U[用户 / Issue Form / CLI] --> Q[任务队列]
    Q --> C[采集器<br/>匿名 / 可选 Cookie]
    C -->|公开 API| B[B 站 API]
    C --> DB[(SQLite<br/>data 分支或本地)]
    DB --> S[评分 + 人工覆盖]
    S --> DB
    DB --> E[导出器]
    E --> P[PiliPlus int 数组]
    E --> CSV[CSV]
    E --> J[canonical JSON]
    E --> R[GitHub Release<br/>未来阶段]
```

数据流：

```mermaid
sequenceDiagram
    participant User
    participant CLI as CLI / Action
    participant DB as SQLite
    participant API as 哔哩哔哩
    participant Out as 导出文件

    User->>CLI: 提交 BV 列表
    CLI->>DB: 幂等登记 videos
    CLI->>API: 限速抓取主评论 + 楼中楼
    API-->>CLI: 数据 / 风控 / 部分结果
    CLI->>DB: upsert accounts / comments / observations / video_runs
    CLI->>DB: 按 rule_version 计算 verdicts
    CLI->>DB: 应用 manual_overrides
    CLI->>Out: 生成导出文件
    CLI->>DB: 记录 run 摘要与采样完整度
```

## 4. 模块划分

```text
.
├── pyproject.toml
├── README.md
├── config/
│   └── rules.yaml              # 评分规则
├── src/biliblock/
│   ├── cli.py                  # 命令入口：collect / score / export / run / override
│   ├── service.py              # 编排：采集 → 评分 → 导出
│   ├── registry.py             # collector / scorer / exporter 注册表
│   ├── protocols.py            # JsonClient、Params 等跨层协议
│   ├── risk.py                 # 限速器、请求预算、GuardedClient
│   ├── config.py               # 路径、环境变量、运行配置
│   ├── db.py                   # SQLite 连接、迁移、事务
│   ├── repository.py           # 幂等 upsert、查询、人工覆盖
│   ├── domain.py               # dataclass：Video / Account / Comment / Verdict / Run
│   ├── rules.py                # YAML 规则加载与校验
│   ├── scoring.py              # 计分引擎
│   ├── scorers.py              # 内置 RuleScorer
│   ├── collector/
│   │   ├── client.py           # HTTP 客户端、风控码识别
│   │   ├── comments.py         # 主评论 + 楼中楼分页
│   │   └── bilibili.py         # 内置采集器（限速 + 预算）
│   ├── exporters/
│   │   ├── piliplus.py         # 纯 int JSON 数组
│   │   ├── canonical.py        # uids.json
│   │   └── csv.py              # CSV
├── docs/
│   ├── architecture.md         # 本文件
│   └── feasibility.md          # API/格式调研结论
└── tests/
    ├── test_scoring.py
    ├── test_rules.py
    ├── test_export.py
    └── fixtures/api_responses/ # 脱敏录制的离线回归数据
```

设计原则：

- **采集与存储分离**：collector 只返回数据 + 状态，写库由 repository 负责，便于离线测试。
- **评分纯函数化**：输入 account dict + RuleSet，输出 verdict，不碰网络与数据库。
- **导出白名单**：formatter 只输出允许字段，避免把个人资料带进 Release。
- **规则外置**：改规则不动代码，但每次改规则必须跑 `selftest` + 回归测试。

## 5. 数据模型

权威数据库为 SQLite。本地默认 `data/biliblock.sqlite3`；未来放 `data` 分支的 `state/biliblock.sqlite3`。

```sql
PRAGMA foreign_keys = ON;

-- 待处理 / 已处理视频
CREATE TABLE videos (
  bvid            TEXT PRIMARY KEY,
  aid             INTEGER,
  status          TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued','in_progress','partial','complete','blocked','failed')),
  requested_at    TEXT NOT NULL,
  requested_by    TEXT,
  issue_number    INTEGER UNIQUE,
  locator_type    TEXT,          -- rpid / keyword / user / none
  locator_value   TEXT,
  last_run_id     TEXT,
  last_error_code TEXT,
  source          TEXT,                -- cli / popular / issue
  last_checked_at TEXT,                -- 最近一次采集尝试
  check_count     INTEGER NOT NULL DEFAULT 0,
  updated_at      TEXT NOT NULL
);

-- 一个 Issue 可提交多个视频（videos.issue_number 仅历史兼容）
CREATE TABLE issue_videos (
  issue_number INTEGER NOT NULL,
  bvid         TEXT NOT NULL REFERENCES videos(bvid),
  created_at   TEXT NOT NULL,
  PRIMARY KEY (issue_number, bvid)
);

-- 账号最新公开属性（只保留评分需要的最小字段）
CREATE TABLE accounts (
  uid              INTEGER PRIMARY KEY CHECK (uid > 0),
  latest_name      TEXT,
  latest_level     INTEGER,
  latest_signature TEXT,
  first_seen_at    TEXT NOT NULL,
  last_seen_at     TEXT NOT NULL
);

-- 评论证据
CREATE TABLE comments (
  comment_id   TEXT PRIMARY KEY,          -- 优先 rpid；缺失时用稳定哈希
  uid          INTEGER NOT NULL REFERENCES accounts(uid),
  bvid         TEXT NOT NULL REFERENCES videos(bvid),
  root_rpid    TEXT,
  text         TEXT NOT NULL,
  created_at   TEXT,
  first_run_id TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);
CREATE INDEX comments_uid_idx ON comments(uid);
CREATE INDEX comments_video_idx ON comments(bvid);

-- 每次采集观察到的账号快照（用于追溯判定依据）
CREATE TABLE observations (
  uid           INTEGER NOT NULL REFERENCES accounts(uid),
  bvid          TEXT NOT NULL REFERENCES videos(bvid),
  run_id        TEXT NOT NULL,
  level         INTEGER,
  name          TEXT,
  signature     TEXT,
  dynamics_json TEXT,                     -- 最多前 3 条
  sampled_at    TEXT NOT NULL,
  PRIMARY KEY (uid, bvid, run_id)
);

-- 判定结果：按规则版本保存，不覆盖历史
CREATE TABLE verdicts (
  uid          INTEGER NOT NULL REFERENCES accounts(uid),
  rule_version TEXT NOT NULL,
  score        INTEGER NOT NULL,
  verdict      TEXT NOT NULL CHECK (verdict IN ('block','uncertain','pass','visit')),
  matched_json TEXT NOT NULL,
  computed_at  TEXT NOT NULL,
  PRIMARY KEY (uid, rule_version)
);

-- 人工覆盖：优先级高于自动判定
CREATE TABLE manual_overrides (
  uid          INTEGER PRIMARY KEY REFERENCES accounts(uid),
  decision     TEXT NOT NULL CHECK (decision IN ('block','allow')),
  reason       TEXT NOT NULL,
  actor        TEXT NOT NULL,
  issue_number INTEGER,
  created_at   TEXT NOT NULL,
  expires_at   TEXT
);

-- 申诉：不参与评分，只在导出时过滤
CREATE TABLE appeals (
  uid       INTEGER PRIMARY KEY,
  count     INTEGER NOT NULL DEFAULT 0,
  first_at  TEXT NOT NULL,
  last_at   TEXT NOT NULL,
  permanent INTEGER NOT NULL DEFAULT 0,  -- count >= 3 时置 1
  pending   INTEGER NOT NULL DEFAULT 0   -- 下一次每日导出时移出，导出后清零
);

-- 超过 180 天的历史屏蔽 UID（只保留 UID）
CREATE TABLE blocked_uids (
  uid INTEGER PRIMARY KEY
);

-- 运行记录
CREATE TABLE runs (
  run_id       TEXT PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  mode         TEXT NOT NULL CHECK (mode IN ('anonymous','cookie')),
  status       TEXT NOT NULL,
  rule_version TEXT NOT NULL,
  summary_json TEXT NOT NULL
);

-- 每个视频在每次运行中的采集状态（断点续跑依据）
CREATE TABLE video_runs (
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  bvid          TEXT NOT NULL REFERENCES videos(bvid),
  status        TEXT NOT NULL,
  sampling_json TEXT NOT NULL,   -- 页数、是否到末页、未登录/风控、覆盖边界
  cursor_json   TEXT,            -- 已完成的页 / next_offset / pn
  error_code    TEXT,
  PRIMARY KEY (run_id, bvid)
);
```

幂等约定：

- UID 一律 int；遮罩 UID（`«银行卡 ****5319»`）只记录到失败报表，不入库、不猜测。
- 账号合并只按 UID，不按昵称（改昵称/重名会错误合并）。
- 同一评论重复抓到只更新 `last_seen_at`，不重复插入。
- 规则升级生成新的 `(uid, rule_version)` 记录，旧记录保留可审计；导出只看当前版本。

## 6. 采集层设计

### 认证模式

| 模式 | 行为 | 结果标记 |
|---|---|---|
| `anonymous` | 不带 Cookie；可选补 `buvid3/buvid4`。实测可翻完主评论与楼中楼 | 记录页数与结束原因 |
| `cookie` | 从环境变量 `BILIBLOCK_COOKIE` 或 `--cookie-file` 读取；不落库、不打印 | 提升风控容忍度，仍记录页数 |

CLI 与 CI 默认匿名；Cookie 仅作维护者手动兜底，不是必需项。

### 请求策略

- 单 worker 顺序请求，全局间隔 1.0s ± 0.3s（`config/risk.yaml`，命令行不能调小）。
- 单视频采样上限：主评论 40 条（2 页）、每楼 200 条（10 页）、总回复 2000 条；连续 10 条无回复主评论提前停止。
- 普通网络错误按 `risk.yaml` 的 `retry` 有限退避；`-352` / `-412` / `-799` **立即停止**当前批次并记录，不做同次重试。
- 断点续跑：`partial` 视频读取 `video_runs.cursor_json`，从上次主评论 offset / 楼中楼 pn 继续；每页 checkpoint 落库。达到采样上限视为完成，不再续跑。
- 新鲜度窗口：`videos.last_checked_at` + `--min-interval-hours`，窗口内跳过，避免重复抓取。
- 日志只输出 bvid、页数、条数、耗时、错误码，禁止输出 Cookie、原始响应、评论文本。

### 发现与队列

`discover --source popular` 只登记、不采集：

1. `fetch_popular` 取热门第 1 页（20 条，`ps` 上限 50，`no_more` 停止）；
2. `videos` 表按 bvid 幂等 upsert，`source='popular'`；
3. `run --queued` 按 `last_checked_at` 取到期视频（NULL 优先，最久未查优先）；
4. `--min-interval-hours` 默认取 `risk.yaml` 的 `freshness_hours`（48 小时），窗口内直接跳过；
5. `partial` 视频读取 `video_runs.cursor_json` 续跑。

热门列表总量动态（实测 400–1000 条），默认只取 1 页避免一次入队过多。

### 匿名完整性

匿名能否翻完主评论、楼中楼，取决于 B 站当前策略与出口 IP。设计上不承诺「全量」，而是：

- 记录 `sampled_pages`、`reached_end`、`stop_reason`、`auth_mode`；
- 导出附 `sampling-report.json`；
- README 明确「未采到 ≠ 没有可疑账号」。

## 7. 评分层

规则文件：`config/rules.yaml`，包含 `rule_version`、阈值、字段策略和规则列表：

- 等级 1-2 级 +7，3 级 +5；
- 昵称：`肥鱼|白饭` +10，`家的.{0,4}鱼` +5，`鲸|魚|鱼|鲸鱼` +3；
- 评论：`「…」`、`这…比…还/更`、`真正…该…的是`、`本喵` +10；`不是…是`、`这…我认`、`比…实在`、`用得准` +7；`本鱼` +5；`——` +3；`不过`、`实在` +1；
- 动态：`^【…】` +7，只看前 3 条；
- 阈值：确定 ≥10，可疑 7~9；partial 阶段 0 分直接放行，1~6 分标记 `visit` 等待补动态。

判定优先级：

```text
manual_override (block/allow)
  > review 字段（人工复核写回）
    > 自动规则（full / partial）
```

规则版本升级后重算全部账号，生成新版本 verdict；人工覆盖不变。

## 8. 导出层

统一从数据库读取 `CanonicalAccount`，再交给各 formatter：

```python
@dataclass(frozen=True)
class CanonicalAccount:
    uid: int
    verdict: str
    score: int
    rule_version: str
    first_seen_at: str
    last_seen_at: str
    source_bvids: tuple[str, ...]


def format_piliplus(accounts) -> bytes: ...      # 纯 int JSON 数组
def format_canonical_json(accounts) -> bytes: ...# 带少量元数据，便于其他工具消费
def format_csv(accounts) -> bytes: ...           # uid,verdict,score,first_seen,last_seen,source_bvids
```

发布策略（未来）：

- `piliplus_blocklist_YYYY-MM-DD.json`：全量，PiliPlus 直接导入。
- `piliplus_blocklist_YYYY-MM-DD_new.json`：本次新增（可选，默认不发布）。
- `biliblock_blocklist_YYYY-MM-DD.csv`：账号级 CSV，便于审阅。
- `biliblock_blocklist_YYYY-MM-DD_comments.csv`：评论级全信息 CSV，一条评论一行。
- `bilimiao_blocklist_YYYY-MM-DD.txt`：Bilimiao 屏蔽设置备份（UPPERS 纯文本）。
- `biliblock_blocklist_YYYY-MM-DD.json`：canonical 源数据（可选，默认不发布）。
- `biliblock.sqlite3`：完整数据库快照（可选，供研究者）。
- `sampling-report.json`：每个视频的采样完整度、错误码。
- Release tag：`daily-YYYY-MM-DD`；同日重跑用 `daily-YYYY-MM-DD.N`。

新增格式只需增加 formatter，不改采集与评分。

## 9. CI 设计（已落文件，仓库公开后启用）

| Workflow | 触发 | 权限 | 行为 |
|---|---|---|---|
| `ci.yml` | push / PR | 只读 | ruff / mypy / pytest |
| `issue-router.yml` | `issues: opened` | `issues: write`（申诉 job 额外 `contents`） | 视频提交只解析/回评/打队列标签；UID 申诉写库；每个 Issue 一条运行 |
| `daily-bili.yml` | 每天 23:00 UTC + 手动 | `contents: write` | 热门 50 + Issue 50 + 续跑 → 评分 → 导出 → 提交 data → Release |
| `manual-cookie-bili.yml` | 手动（环境审批） | `contents: write` | 维护者用 `BILI_COOKIE` 兜底，不参与定时 |

安全约束：

- 每日流水线、申诉、手动 Cookie 共用一个 `concurrency: data-write`；视频提交不写库，不占锁。
- 不在 `pull_request_target` 或不可信输入上执行代码。
- `BILI_COOKIE` 只放 Environment Secret，需人工批准；定时任务不引用。
- Issue 只入队，不直接触发带凭据的采集。

## 10. 实施路线

### 阶段 A：本地 MVP（已完成）

- [x] 目录与依赖初始化
- [x] 规则 YAML + 评分引擎 + PiliPlus formatter + 单测
- [x] HTTP 客户端与匿名评论采集（主评论 + 楼中楼分页）
- [x] SQLite schema / repository / 幂等入库
- [x] CLI：`collect` / `score` / `export` / `run` / `status` / `override`
- [x] 用真实 BV 跑通端到端，输出 PiliPlus 文件

验收：重复跑同一 BV 不产生重复账号；导出文件可直接导入 PiliPlus；风控时明确报错退出。

### 阶段 B：完整采集与多格式（大部分完成）

- [x] 楼中楼完整翻页（匿名实测可翻到末页）
- [ ] Cookie 模式实机验证
- [ ] WBI 签名 + 动态补全（可选）
- [x] CSV / canonical JSON 导出
- [x] 断点续跑、请求预算、采样报告
- [x] 普通网络错误重试（`config/risk.yaml`）
- [x] 热门列表发现（默认 1 页 50 条）
- [x] 检查时间与新鲜度窗口
- [x] 录制响应的离线回归测试

### 阶段 C：公开与自动化（文件已就绪，待建远程仓库）

- [x] Issue Form（`.github/ISSUE_TEMPLATE/submit-video.yml`）
- [x] `data` 分支脚本（`scripts/data_branch.sh`）
- [x] issue / daily / manual-cookie workflow
- [x] Release 自动发布
- [x] 创建远程仓库并跑通 daily
- [ ] 7–9 分复核流程（当前决定：不处理可疑层）
- [x] 免责声明与容量评估文档

## 11. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 匿名被风控或采样不全 | 记录 `sampled_pages`/`is_end`/停止原因；风控即停；Cookie 仅作兜底 |
| 云 IP 被 `-412` | 低频、单 worker、风控即停；失败不算数据结论 |
| Cookie 泄露 | 默认不用；只走 Secret/本地文件；日志与导出白名单 |
| 误判伤及正常用户 | `uncertain` 不进导出；支持人工 allow 覆盖；发布前复核 |
| 规则过拟合 | 规则版本化；保留证据；持续用新样本回归 |
| 仓库/数据库膨胀 | 评论证据保留期（建议 180 天）；只存必要字段 |
| 被用于网暴 | 只发布 UID；不发布评论与个人信息；Issue 需填理由；提供申诉 |

## 12. 待拍板

1. `uncertain`（7~9 分）是否允许在人工确认后进入导出；当前设计默认不进入。
2. 证据保留期是否就定 180 天。
3. 仓库名与 License（当前 `pyproject.toml` 暂填 MIT）。
4. 首批测试样本 BV 从哪来（用户指定 / 热门榜 / Issue 提交）。
