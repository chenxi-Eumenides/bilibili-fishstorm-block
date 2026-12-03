---
name: piliplus-block
description: 在 PiliPlus 评论区批量识别并「本地拉黑」AI 评论账号（API 优先、极简流程）：导出登录信息 → fetch 一键抓整楼楼中楼 → score 计分（确定≥10、可疑≥7）→ backfill_dynamics 用 API 补前 3 条动态 → 可疑账号交子代理判定写回 review → build 生成新增 UID → App「输入」粘贴导入（3~4 次点击）→ verify 核验 → report。用户说「清理评论区 AI 账号」「批量本地拉黑」「继续上一批候选」「核对黑名单」时加载。只能在主会话跑（子代理无执行权限）。
---

# PiliPlus 楼中楼批量本地拉黑（API 优先）

只处理**楼中楼**（线程页回复 + 楼主），计分后合入**本机**黑名单并核验。

## 1. 第 1 步（必做）：先触发一次触摸授权

**开工第一件事**：随便做一次无害触摸，把 DSH 的「触摸/操控允许框」提前引出来，
确认授权后再进正式流程。否则跑到一半需要点击时才弹框，人不在就会默认拒绝、流程卡死。

```text
mcp__phone__screen            # 先确认前台是什么
mcp__phone__key   key=home    # 无害触摸（或 tap 任意无害元素），触发一次操控
```

- 弹出「允许 DSH 操控 / 无障碍 / 显示在其他应用上层」之类的**系统确认框** → 用 `handoff`
  说明「请点允许」，让用户**当场授权**。
- 动作返回 `这一条手机动作已取消，没有执行` → 多半就是授权框刚被默认拒绝：
  **重试同一动作一次**；仍失败就 `handoff`，不要硬试。
- 授权确认后，再 `open com.example.piliplus` 进入正式流程。

> 一次授权通常持续到这个会话结束；中途若又出现「动作已取消」，重试一次或再 handoff。

## 2. 前置条件（否则一步都跑不动）

- **必须在主会话执行，不要委派给子代理**：子代理启动即固定为 workspace-write，而本机没有可用沙箱后端，
  任何 `python3` 都会被拒（`no sandbox backend is usable on this host`，提权会被自动拒绝）。
- 本会话需要 `danger-full-access`；`/sdcard` 必须可写。
- 依赖：`python3`；补动态另需 `pip install bilibili-api-python httpx`。
- 脚本绝对路径（`$DSH_HOME=/root/.dsh`）：
  ```sh
  S=/root/.dsh/skills/piliplus-block/scripts/piliblock.py
  D=/sdcard/Download/DSH-Go/pili-block
  ```
- 数据目录默认 `/sdcard/Download/DSH-Go/pili-block/`（共享存储；脚本内 `--data` 或 `PIBLOCK_DATA` 可覆盖）。

## 3. 一次性准备

### 3.1 登录信息（cookie）

PiliPlus → **我的** → 设置 → 关于 → **导入/导出登录信息** → 导出文件至本地。

> PiliPlus 首页底栏会自动隐藏，**向上滑动即可出现**，再点「我的」。

```sh
mv /sdcard/Download/piliplus_account_*.json /tmp/cookie.json && chmod 600 /tmp/cookie.json
```

里面是 `cookies`（`SESSDATA`/`bili_jct`/`DedeUserID`/`buvid3`），脚本自动提取，**不要回显内容**；用完 `rm`。

### 3.2 首次运行先建「基线导出」

`verify` 需要两份导出对比、`build` 靠"最新导出"排除已拉黑的 UID。所以第一次先做一次：

PiliPlus → 设置 → 隐私设置 → 黑名单管理 → 本地 → 导入/导出 → **导出文件至本地**
→ 存到 `Download/DSH-Go/pili-block`（或 Download 根）→ 跑一次 `verify --after <该文件>` 让它进 `export/`。

## 4. 起始状态：确认当前在哪个楼

- DSH 在前台时先 `mcp__phone__open com.example.piliplus`；用 `mcp__phone__screen` 核实。
- 从**视频页「简介」标签**取 BV（或 av 号）；从**「评论详情」**取主评论作者昵称/正文。
- 用户没给目标就停下问，**不要随机挑视频**。
- 拿到 BV + 主评论作者后，`--find-user` 一般能直接定位，不必手抄 rpid。

## 5. 命令（6 个 + 1 个补动态脚本）

```sh
python3 $S fetch  --bvid BV... --find-user "<主评论作者>" --cookie-file /tmp/cookie.json
python3 $S score  --review          # 确定≥10，可疑≥7
python3 $S build                    # confirmed.txt + failed.jsonl + import/*.json（默认只列新增）
python3 $S verify --after <导出文件> # 移入 export/ 并与上一份 diff
python3 $S report
python3 $S selftest

python3 /root/.dsh/skills/piliplus-block/scripts/backfill_dynamics.py \
        --cookie-file /tmp/cookie.json          # 给可疑/待补账号补前 3 条动态
```

常用参数：

| 命令 | 参数 | 说明 |
|---|---|---|
| fetch | `--bvid` / `--aid` | 二选一 |
| | `--root <rpid>` | 已知主评论 rpid 时直接指定 |
| | `--find` / `--find-user` | 按评论内容 / 作者昵称定位主评论 |
| | `--sleep 1.5` `--max-pages 40` `--max-scan-pages 40` | 请求节奏与上限（不要调小 sleep） |
| | `--no-add` | 只写 `/tmp/fetch_*.jsonl`，不入库 |
| | `--out` `--db` | 自定义输出/库路径 |
| score | `--in` `--outdir` `--review` | `--review` 同时写 `out/review.md` |
| build | `--with-base` `--no-filter` `--verdicts` `--out` | 默认只导"真正新增"；`--no-filter` 输出全部确定项 |
| verify | `--before` `--after` | `--after` 可直接给 Downloads 里的路径，会自动移入 `export/` |
| 通用 | `--data <目录>` | 覆盖 DATA_DIR |
| backfill_dynamics | `--only uncertain\|visit\|both` `--uids 1,2` `--dry-run` `--sleep` | 补动态 |

## 6. 每批流程

```
① fetch  0 UI  抓整楼 → accounts.jsonl（幂等合并）
② score  0 UI  确定 / 可疑(7~9) / 放行
③ 补动态 0 UI  可疑或待补账号 → backfill_dynamics → 再 score（多数会被【…】+7 推过线）
④ 复核   0 UI  剩下的可疑交子代理，判定写回 review 字段
⑤ build  0 UI  生成"真正新增"的 UID
⑥ 导入   3~4 击 App「输入」粘贴
⑦ 核验   1 次导出 + verify + report
```

- `fetch` 每条回复自带 `mid`(UID)/`uname`/`level_info`/`sign`；重复抓同一楼幂等。
- 子代理判定回写：把 `{"uid":..,"verdict":"block|pass","confidence":..,"why":".."}` 写到
  `/tmp/uncertain_reviewed.jsonl`，再把 verdict 写进对应账号的 `review` 字段；
  `score` 时 `decide()` 优先采用 `review`，不受阈值影响。

## 7. 导入（顺序：输入 > 剪贴板 > 文件）

App：设置 → 隐私设置 → 黑名单管理 → **本地** → 导入/导出 →

1. **`输入`（首选，3~4 击）**：弹出输入框 → 把 `import/*.json` 内容用 `mcp__phone__type` 填进去 → 确定。
   不受剪贴板限制，实测 300+ 个 UID 也可用。
2. `从剪贴板导入`：`mcp__phone__clipboard set` **要求 DSH 在前台**（后台写会被系统丢弃）；
   App 读剪贴板时可能弹**系统敏感确认（默认拒绝、一闪而过）**，所以点完要**立刻 `screen`**，有弹窗就点同意。
   被拒会提示「剪贴板无数据」或「解析 json 失败」。
3. `从本地文件导入`：文件 → 下载 → DSH-Go → pili-block → **长按** json（单击会被别的应用抢走）。

导入是**合并**：不会清空、同 UID 去重；重复导入同一批是安全的。

## 8. 核验

1. 导入/导出 → **导出文件至本地** → 存到 `Download/DSH-Go/pili-block` 或 Download 根。
2. `python3 $S verify --after <文件>`：自动移入 `export/`、重名自动改名，与上一份 diff。
   期望 `lost=0`；`added` 一般等于本次导入数。
3. `python3 $S report` 汇总。

## 9. 规则与阈值

- 阈值：`CONFIRM=10`（≥ 确定）、`SUSPECT=7`（7~9 可疑）。
- 口径：同规则同字段只计一次；多评论取最高分；动态前 3 条任一命中；名称规则可叠加；
  **0 分直接放行（不补动态）**，1~6 分才进「待补」。
- 等级 1-2 级 +7、3 级 +5；名称 `肥鱼|白饭 +10`、`家的.{0,4}鱼 +5`、`鲸|魚|鱼|鲸鱼 +3`；
  评论 `「…」+10`、`这…比…还/更 +10`、`真正…该…的是 +10`、`本喵 +10`；
  `不是…是 +7`、`这…我认 +7`、`比…实在 +7`、`用得准 +7`；`本鱼 +5`、`—— +3`；`不过 +1`、`实在 +1`；
  动态 `^【…】 +7`。
- xx 段容忍 0~1 个逗号（`不是xx是xx` / `不是xx，是xx` 都算）。
- 改规则改脚本 `RULES`，改完必跑 `selftest`。

## 10. 坑与容错

- 匿名的 `reply/reply` 只给第 1 页；**必须带登录 cookie**。
- 请求间隔 1.5~2s、失败**不重试**；`-352`/`-412` 是风控，停手过段时间再来。
- UID 一律存 int（脚本已在 fetch/merge 归一）；历史数据若混入字符串 UID 会导致 `review` 匹配不上。
- 遮罩 UID（`«银行卡 ****xxxx»`）**只记录不导入**：进 `out/failed.jsonl`，不猜、不从其它地方恢复。
- 手机点击偶发返回 `这一条手机动作已取消，没有执行` → **重试同一元素一次**通常即可。
- 屏幕读不到（`安全窗口（禁止截屏/读取）`）→ 用 `handoff` 让用户处理，不要硬试。
- 导出落在 Download 根不影响 `verify --after`（会自动移入 `export/`）。
- 幂等：重复 `fetch` 同一楼、重复导入同一批 UID 都安全。

## 11. 收尾清单

```sh
rm -f /tmp/cookie.json                     # 凭据
ls /sdcard/Download/piliplus_blackMids_*.json 2>/dev/null   # 应无残留（都进了 export/）
ls $D/piliplus_account_*.json 2>/dev/null  # 应无残留
```
