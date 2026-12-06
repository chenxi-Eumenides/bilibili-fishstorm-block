# bilibili-fishstorm-block

自动采集 B 站评论区账号，按规则筛选后生成可导入的屏蔽名单。每日由 GitHub Actions 更新，并发布到 [Releases](../../releases)。

## 提交视频

1. 打开 [Issues](../../issues/new/choose) → 选择 **提交视频**。
2. 填写 BV 号（每行一个，最多 5 个）；其他参考信息可选。
3. 也可以直接新建普通 Issue，不需要选模板或加标签：只要某一行**只有 BV 号**，就会被当作提交。
4. 提交后立即收到确认；下一次每日任务开始时入队，处理完成后回评，`complete` 时自动关闭。

已存在的视频不会重复入队；7–9 分的可疑账号默认不进入名单。

## 申诉

1. 打开 [Issues](../../issues/new/choose) → 选择 **账号申诉**。
2. 只填一个 UID（纯数字），理由必填（仅记录，不审核）。
3. 自动处理，不人工审核：
   - 只有当前已在名单中的 UID 才会被移除并计为一次；不在名单中的不记录。
   - 第 1、2 次：下一次发布中移出；之后再次扫到会重新加入。
   - 第 3 次起：永久排除，不再加入。
   - 每次申诉需等 UID 重新回到名单后才会计入下一次。
4. 处理并回评后，Issue 自动关闭。

## 下载名单

在最新 Release 中下载：

| 文件 | 说明 |
|---|---|
| `piliplus_blocklist_YYYY-MM-DD.json` | 全量 UID，PiliPlus 本地黑名单直接导入 |
| `biliblock_blocklist_YYYY-MM-DD.csv` | 账号级 CSV（UID/昵称/等级/判定/命中规则等） |
| `bilimiao_blocklist_YYYY-MM-DD.txt` | Bilimiao 屏蔽设置备份（纯文本） |
| `biliblock_blocklist_YYYY-MM-DD_comments.csv` | 评论级全信息 CSV，一条评论一行 |

名单只包含 UID 与聚合信息，不包含昵称、签名、评论原文。导入前请自行复核。

文件名规则：目标软件有强制文件名要求的，按软件要求；其余统一为 `<软件名>_blocklist_<导出日期>`（如 `piliplus_blocklist_2026-12-03.json`）。

需要 canonical JSON 时，可在本地用 `--formats canonical` 额外导出。

## 文档

- [在线工作方式](docs/online-workflow.md)：Issue 流程、每日任务、data 分支、Release、Cookie 兜底
- [本地使用](docs/local-usage.md)：安装、命令、评分、导出、风控
- [评分规则](config/rules.yaml)
- [架构设计](docs/architecture.md) · [扩展指南](docs/extending.md)
- [API 可行性](docs/feasibility.md) · [重复检查](docs/duplicates.md) · [数据库容量](docs/database-size.md)

## 免责声明

结果为启发式筛查，采样可能不完整，不构成平台结论。请自行复核后再导入；禁止用于骚扰或网暴。
