# biliblock

给定 B 站视频 BV 号，采集评论区账号，按可配置规则打分，生成可直接导入的屏蔽名单。

> 当前状态：**阶段 A（本地 MVP）**。评分引擎、规则配置、PiliPlus 导出已完成并有测试；采集与数据库正在实现。GitHub Actions 自动化暂不启用。

## 能做什么

```mermaid
flowchart LR
    BV[BV 号列表] --> C[采集评论区]
    C --> DB[(SQLite)]
    DB --> S[规则评分]
    S --> DB
    DB --> E[导出]
    E --> P[PiliPlus JSON]
    E --> CSV[CSV]
    E --> J[canonical JSON]
```

- 匿名采集：实测可翻主评论与楼中楼，不需要 Cookie。
- 规则可配置：昵称、等级、评论文本、动态多字段计分，阈值可调。
- 幂等入库：重复跑同一视频不会产生重复账号。
- 多格式导出：先支持 PiliPlus（纯 int 数组）与 CSV，后续按需扩展。
- 可审计：保留判定依据、规则版本、采样完整度。

## 快速开始

```bash
# 安装依赖
uv sync

# 跑测试
uv run pytest

# 评分（后续提供 CLI）
uv run biliblock score --in data/accounts.jsonl
```

## 目录

```text
config/rules.yaml           评分规则
src/biliblock/
  rules.py                  规则加载与校验
  scoring.py                计分引擎
  exporters/piliplus.py     PiliPlus 导入格式
docs/architecture.md        架构设计
docs/feasibility.md         API / 格式调研与实测记录
reference/original-skill/   原始 Android skill（来源存档）
tests/                      单元测试
```

## 评分规则

从原 Android skill 完整迁移，详见 [`config/rules.yaml`](config/rules.yaml)：

| 字段 | 规则示例 | 分值 |
|---|---|---|
| 等级 | 1–2 级 / 3 级 | +7 / +5 |
| 昵称 | `肥鱼`、`白饭` / `家的…鱼` / `鲸`、`鱼` | +10 / +5 / +3 |
| 评论 | `「…」`、`这…比…还`、`本喵` | +10 |
| 评论 | `不是…是`、`这…我认`、`用得准` | +7 |
| 动态 | `^【…】`（前 3 条） | +7 |

- 确定：≥ 10 分
- 可疑：7–9 分（需人工复核或补动态）
- 放行：0 分

## 导出格式

| 文件 | 用途 |
|---|---|
| `piliplus-blackMids.json` | 纯 int JSON 数组，PiliPlus 本地黑名单直接导入 |
| `uids.csv` | 人工审阅 / 其他工具 |
| `canonical.json` | 带来源与判定元数据，供扩展格式使用 |

PiliPlus 源码确认导入为合并去重、无条数上限检查。

## Roadmap

- [x] 项目骨架、规则配置、评分引擎、PiliPlus formatter、单测
- [ ] 匿名评论采集（主评论 + 楼中楼分页）
- [ ] SQLite 持久化与幂等入库
- [ ] CLI 端到端
- [ ] CSV / canonical 导出
- [ ] GitHub Issue 提交 + Actions 每日更新 + Release
- [ ] 人工复核与申诉流程

## 数据与隐私

- 只采集公开可见内容。
- 发布物只包含 UID 与聚合统计，不包含昵称、签名、评论原文。
- 评论文本仅本地留存用于复核。
- 结果基于启发式规则与有限采样，不构成平台结论；导入前请自行复核。

## 致谢

评分规则与流程来自 Android DSH skill `piliplus-block`（存档于 `reference/original-skill/`）。
