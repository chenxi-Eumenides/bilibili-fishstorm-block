# 在线工作方式（GitHub）

> 本文描述启用 GitHub 自动化后的运行方式。当前仓库仍在本地，尚未创建远程仓库。

## 1. 工作流分工

| 文件 | 触发 | 权限 | 行为 |
|---|---|---|---|
| `ci.yml` | push / PR | 只读 | ruff、mypy、pytest |
| `issue-router.yml` | Issue opened | `issues: write`（申诉 job 额外 `contents: write`） | 视频提交只解析/回评/打 `request:queued`，不写库；UID 申诉立即处理并回评 |
| `daily-bili.yml` | 每天 07:17（Asia/Shanghai）+ 手动 | `contents: write` | 发现热门、续跑、采集、评分、导出、提交 data、发 Release |
| `manual-cookie-bili.yml` | 手动（需环境审批） | `contents: write` | 用 `BILI_COOKIE` 兜底采集，不参与定时 |

## 2. 每日流程

```text
07:17（Asia/Shanghai）
  ├─ discover 热门第 1 页（ps=20）→ 20 个新视频入队
  ├─ 取 partial/failed 全部续跑（不占 50 名额）
  ├─ 取 queued issue 最多 30 个
  ├─ popular 前 20 全取 + 后 30 中 pid_v2=1011 至多 10 个
  ├─ 分区榜（1010/1012 + 随机 2 个活跃分区）过滤 pid_v2=1011 至多 20 个
  ├─ 逐个采集（40 条主评论 + 每楼 200 条回复，单视频总回复 2000）
  ├─ 评分（7–9 分不导出）
  ├─ 裁剪数据库（非 block 删除；block 超过 180 天只留 UID）
  ├─ 导出 PiliPlus / CSV
  ├─ 提交 data 分支
  └─ 创建 Release daily-YYYY-MM-DD
```

### 配额与请求量

- 新视频默认配额上限：**popular 30（前 20 + 后 30 中 1011 至多 10）+ 分区榜 20（1010/1012 + 随机 2 个活跃分区，1011 过滤）+ Issue 30 = 总计最多 80 个**；未用完的名额不转给其他来源。
- 续跑不占新视频名额，但消耗请求预算。
- 单视频最多：2 页主评论（约 40 条）+ 每楼 10 页（200 条）+ 总回复 2000 条。
- 单视频最坏请求：2 + 2000/20 = **102 次**。
- 按 50 个视频估计最坏：**~5,100 次**（加发现阶段 4 次）；`max_requests_per_run: 6000`，约 **1.5–2 小时**。
- 连续 10 条无回复主评论会提前停止扫主评论。
- 达到 40 / 200 / 2000 上限是「采样完成」，不是 partial；只有风控、错误、预算中断才是 partial。
- 预算耗尽时停止批次，当前视频保持原状态，剩余视频保持 queued，次日继续。

## 3. data 分支

- 只保存 `state/biliblock.sqlite3` 与轻量摘要，不保存导出文件。
- 每日流水线、申诉、手动 Cookie 共用 `concurrency: data-write`，串行写库。
- 视频提交不写库，不占用该锁，可以与每日流水线并行。
- 首次运行由 `scripts/data_branch.sh` 自动创建 orphan `data` 分支。
- 提交身份 `github-actions[bot]`；push 失败不做 force push，交给下一次运行恢复。
- 历史增长与压缩策略见 [`database-size.md`](database-size.md)。

### 数据保留

每日评分后自动裁剪：

- 非 block 账号：评论、观察、判定、账号全部删除；
- block 账号：保留最近 180 天的资料、评论、观察、判定；
- 超过 180 天未出现的 block 账号：只把 UID 移入 `blocked_uids`，其余删除；
- 导出仍包含 `blocked_uids` 中的历史 UID（分数/时间/来源为空）；
- `manual_overrides`、`appeals` 只保留 UID 与计数；
- `videos`、`runs`、`video_runs` 保留（不含昵称/评论正文）。

## 4. Issue 提交流程

Issue Form 的标签固定为 `video-request`，字段：

- BV 号（必填，每行一个，最多 5 个）
- 其他参考信息（可选，理由/主评论定位等）

服务端行为（两步，视频提交不写数据库）：

1. **Issue opened**：路由工作流扫描正文，只接受**整行只有 BV**（允许前后空白）的行，
   去重取前 5 个；立即回评并打 `request:queued`。
   不要求使用模板或标签；普通 Issue 也可以直接提交。没有 BV 的普通 Issue 会被静默忽略。
   这一步不访问 B 站、不写 data 分支，因此可以随时提交，不受每日流水线影响。
2. **下一次每日任务开始时**：扫描 open 且带 `request:queued` 的 Issue，逐个 `enqueue`：
   - 新 BV 以 `source=issue` 入队；
   - 重复 BV 只建立 `issue_videos` 关联，不重复入队；
   - 成功后移除 `request:queued`，打 `request:accepted`；解析失败打 `request:invalid`。
3. 每日任务处理完该视频后回评结果（状态、本次账号/评论、该视频累计、Release）；
   `complete` 时打 `request:done` 并自动关闭；`partial` 保持打开。
4. 同一 Issue 不重复入队；重复提交只提示状态。

### 申诉（不审核）

Issue Form 标题 `[申诉] `，字段只有两个：

- UID（必填，只允许一个纯数字）
- 申诉理由（必填，仅记录，不审核）

1. 从正文提取纯数字 UID；
2. 只有当前确实在导出名单中的 UID 才会计数并移除；不在名单中则不记录；
3. `appeal` 记录次数，**不写入评分**，只在导出时过滤；
4. 第 1、2 次：下一次发布中移出；发布完成后清除临时标记，过期后再次扫到会重新加入；
5. 第 3 次：永久排除，之后不再加入；
6. 不立即改写当前 Release；统一在下一次每日发布生效；
7. 回评处理结果；如果数据库里还有该 UID 的记录，一并回复昵称、等级、判定、分数、首次/最近出现、来源视频、评论条数；
   超过 180 天只保留 UID 的，会提示「仅保留 UID」；打 `appeal:removed` / `appeal:permanent` / `appeal:not-listed` / `appeal:invalid` 标签；
8. 回评后自动关闭 Issue。

申诉不影响自动判定，因此临时窗口过期后不需要重跑规则，账号会按原 verdict 再次出现。

## 5. Release

- tag：`daily-YYYY-MM-DD`；同日重跑用 `gh release upload --clobber`。
- 资产：
  - `piliplus_blocklist_YYYY-MM-DD.json`（**全量** block，主文件）
  - `biliblock_blocklist_YYYY-MM-DD.csv`（账号级全量）
  - 评论级全信息 CSV 仅本地导出，不发布。
  - `bilimiao_blocklist_YYYY-MM-DD.txt`（Bilimiao 备份）
- 每日新增文件不再发布；需要时用 `--formats piliplus-new` 本地导出。
- canonical JSON 默认不发布；需要时用 `--formats canonical` 本地导出。
- 不上传 SQLite；数据库只在 data 分支。
- Release 说明包含：
  - 概览：今日处理视频、今日新增屏蔽、当前总屏蔽
  - 详细信息：累计处理视频、判定分布（中文）、运行耗时、失败/预算顺延、规则版本
  - 免责声明：算法筛选、未人工审核、导入自负；申诉走 Issue
- 不提供导入步骤；文件表只标注「适用软件」，便于以后增加更多客户端。

## 6. Cookie 兜底（可选）

定时任务永远匿名。只有 `manual-cookie-bili.yml` 使用 Cookie：

1. 仓库 Settings → Environments 新建 `bili-cookie`，添加 Required reviewers（维护者本人）。
2. Settings → Secrets and variables → Actions 新建 `BILI_COOKIE`，值为 `SESSDATA=...; bili_jct=...`。
3. 手动运行 `manual-cookie-bili.yml`，批准后才会注入。
4. 用完可删除 Secret 或轮换；不要把它写进 Issue、日志、Release。

安全边界：

- fork PR 无权访问 Secret；
- `workflow_dispatch` 输入框不能放 Cookie（会写进 run 元数据）；
- 拥有写权限的协作者可以改 workflow 读取 Secret，这是信任边界。

## 7. 首次启用清单

1. 创建仓库 `bilibili-fishstorm-block`，推送 main。
2. Settings → Actions → General → Workflow permissions 选 **Read and write**。
3. 运行 `CI`，确认 lint/mypy/pytest 通过。
4. 出口 IP 已验证：`view` 接口会 412，评论接口正常，采集器已改用本地 BV→AID 转换。
5. 手动运行 `daily`，确认 data 分支与 Release 生成。
6. 需要 Cookie 兜底时再建 `bili-cookie` 环境与 `BILI_COOKIE` Secret。
7. 确认 Issue Form 生效：提交一个测试 Issue，检查入队、回评、标签。

## 8. 故障处理

| 现象 | 原因 | 处理 |
|---|---|---|
| `stop_reason=risk_control:-412` | 出口 IP 被风控 | 接受本次部分数据；次日重试；必要时手动 Cookie |
| `-352` / `-799` | 频率/签名/IP | 停止，不重试；检查是否误改间隔 |
| 预算耗尽 | 50 个视频超过 6000 请求 | 调大 `max_requests_per_run` 或减少每日数量 |
| data push 失败 | 并发或远端更新 | 不做 force push；下次运行基于最新 data 重试 |
| Release 已存在 | 同日重跑 | `gh release upload --clobber` 覆盖资产 |
| 数据库过大 | 历史积累 | VACUUM、缩短保留期、压平 data 历史 |

## 9. 运维命令

```bash
# 查看数据分支状态（本地）
git fetch origin data && git show origin/data:state/biliblock.sqlite3 > /tmp/db.sqlite3
uv run python -m biliblock --db /tmp/db.sqlite3 status

# 手动清理 30 天前的 Release（示例）
gh release list --limit 100 | awk '$1 < "daily-'$(date -u -d '30 days ago' +%F)'" {print $1}' \
  | xargs -r -n1 gh release delete -y

# data 分支瘦身（季度，谨慎）：
# 新建 orphan 分支只保留最新 state/，force push 前先备份。
```

## 10. 成本

- 公开仓库：Actions 免费。
- 私有仓库：每月 2000 分钟；每日约 45 分钟，约 1350 分钟/月。
- 存储：50 视频/天约 13–17 MB/天，Git 压缩后约 4–5 MB/天；每季度压平一次可长期维持。
