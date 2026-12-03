# 可行性调研

> 调研日期：2026-12-03
> 实测环境：本机（非 GitHub Actions 出口），Python 3.14，`urllib`，无任何 Cookie。

## 结论摘要

| 问题 | 结论 |
|---|---|
| 匿名能否翻主评论 | **能**。`/x/v2/reply/main` + `pagination_str` 游标翻页，实测连续 15 页（298 条）无中断 |
| 匿名能否翻楼中楼 | **能**。`/x/v2/reply/reply` + `pn` 页码，实测翻到第 24 页（441 条中的最后 1 条），第 25 页返回空 |
| 是否需要 Cookie | 评论读取**不需要**。PiliPlus 源码匿名分支显式 `cookie: ''` |
| 是否需要 WBI 签名 | `/x/v2/reply/main` 和 `/x/v2/reply/reply` **不需要**；`/x/v2/reply/wbi/main` 才需要 |
| 是否存在匿名总量上限 | 公开资料没有稳定结论；本次实测未触顶。不能承诺无限，需记录采样边界 |
| GitHub Actions 能否跑 | 未验证出口 IP。共享云 IP 有 `-412` 风险，需匿名降级 + 风控即停 |
| PiliPlus 导入格式 | 已源码确认：纯 int JSON 数组，合并去重，无条数上限检查 |

## 1. 实测记录

### 1.1 主评论分页

请求：

```text
GET https://api.bilibili.com/x/v2/reply/main
    ?oid={aid}&type=1&mode=3
    &pagination_str={"offset":"{上一页 next_offset}"}
```

首屏 `pagination_str={"offset":""}`。响应字段：

```json
{
  "data": {
    "replies": ["..."],
    "cursor": {
      "is_end": false,
      "all_count": 32409,
      "pagination_reply": { "next_offset": "CAEiAggC" }
    }
  }
}
```

实测（BV1Y11kzrEMd，aid=117715977177853，`mode=3` 热度序）：

- 第 1 页 20 条，第 3 页 19 条（有折叠/过滤），之后每页 20 条；
- 连续 15 页共 298 条，`is_end` 始终 false，`next_offset` 正常推进；
- 无 Cookie、无 WBI 签名、无 `buvid3`，未出现 `-352` / `-412` / `-799`；
- 请求间隔 1.0~1.5s。

### 1.2 楼中楼分页

请求：

```text
GET https://api.bilibili.com/x/v2/reply/reply
    ?oid={aid}&type=1&root={主评论rpid}&pn={页码}&ps=20&sort=1
```

实测（主评论 rpid=322029537777，`rcount=441`）：

- pn=1..22 每页 20 条，pn=23 返回 1 条，pn=24 返回 0 条；
- `page.count=441` 与实际条数一致；
- 同样无需 Cookie、无需签名。

> 与旧 Android skill 的结论（「匿名 reply/reply 只给第 1 页」）冲突。旧脚本当时可能未带 `sort=1`，或受当时接口/风控状态影响。以本次实测为准，但保留匿名降级开关。

### 1.3 待验证

- GitHub Actions 出口：**已实测**（2026-12-03）：`/x/web-interface/view` 返回 HTTP 412，
  但 `/x/v2/reply/main` 与 `/x/frontend/finger/spi` 返回 200。
  因此采集器不再依赖 view 接口，改用本地 BV→AID 算法转换（`collector/bv.py`）；probe 已成功采集。
- 高请求量下的阈值：15 页未触发风控，不代表 200 页安全。
- `mode=2`（时间序）与 `mode=3`（热度序）的差异；采集期间新评论会改变分页。
- 被折叠/审核删除的评论不会出现在列表中，`all_count` 与实际可得条数存在差异。

## 2. 接口与参数

### 2.1 主评论（匿名）

| 项 | 值 |
|---|---|
| URL | `https://api.bilibili.com/x/v2/reply/main` |
| 参数 | `oid`=aid，`type`=1（视频），`mode`=2/3，`pagination_str`=JSON 字符串 |
| 分页 | 读 `cursor.pagination_reply.next_offset`，原样作为下一页 offset |
| 结束 | `cursor.is_end == true` 或返回空 |
| 签名 | 不需要 |
| 备注 | `ps` 无效，固定约 20 条/页 |

来源：PiliPlus [`lib/http/reply.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/http/reply.dart)（匿名分支 `cookie: ''`、`NoAccount`）；`bilibili-API-collect` 评论区文档。

### 2.2 楼中楼

| 项 | 值 |
|---|---|
| URL | `https://api.bilibili.com/x/v2/reply/reply` |
| 参数 | `oid`=aid，`type`=1，`root`=主评论 rpid，`pn`=页码，`ps`=20，`sort`=1 |
| 结束 | 返回空数组；可用 `page.count` 预估页数 |
| 签名 | 不需要 |
| 备注 | `root` 用字符串更稳，避免大整数精度问题 |

来源：同上；实测 24 页到末尾。

### 2.3 辅助接口

| 用途 | 接口 | 说明 |
|---|---|---|
| BV → aid | `/x/web-interface/view?bvid=` | `data.aid` |
| 游客指纹 | `/x/frontend/finger/spi` | 返回 `b_3`/`b_4`，可设 `buvid3`/`buvid4`；实测非必需 |
| 账号资料 | `/x/space/wbi/acc/info` | WBI 签名，匿名常 `-352`，仅作可选补全 |
| 用户动态 | `/x/polymer/web-dynamic/v1/feed/space` | 可能风控，仅作可选补全 |
| 热门视频 | `/x/web-interface/popular` | 测试用，取样本 BV |

热门列表实测：`ps` 上限 50（>50 返回 `-400`）；按 `pn` 翻页，`data.no_more` 或空页结束。当前一次抓取到第 13 页 37 条（共 637 条），总量动态（约 400–1000 条）。`discover` 默认只取 1 页 50 条。

### 2.4 WBI 签名

仅在调用 `/x/v2/reply/wbi/main`、空间资料等接口时需要：

1. 从 `/x/web-interface/nav` 的 `data.wbi_img.img_url` / `sub_url` 取文件名；
2. 拼接后按 `mixinKeyEncTab` 重排，取前 32 位得 `mixin_key`；
3. 参数按 key 排序，加 `wts`（秒级时间戳），计算 `w_rid = md5(query + mixin_key)`。

参考实现：`bilibili-api-python`、`yt-dlp` 的 B 站 extractor。评论采集主路径不需要它。

## 3. 风控

| 错误码 | 含义 | 处理 |
|---|---|---|
| `-352` | 风控校验失败（UA/WBI/频率/IP） | 停止当前批次，记录，次日再试 |
| `-412` | 请求被拦截（IP 被风控） | 立即停止全部请求 |
| `-799` | 请求过于频繁 | 立即停止，退避 |

原则：

- 单 worker、串行请求，间隔 1.5~2s；
- 每视频设页数上限、每次运行设总请求预算；
- 风控码不重试、不换身份硬闯；
- 日志记录错误码与停止原因，不记录 Cookie/原始响应。

GitHub Actions 是共享云出口，`-412` 风险高于家庭宽带。需要：

- 匿名模式可独立运行；
- 失败不产出「今天没有可疑账号」的结论，只标记本次未完成；
- 可选 Cookie 模式作为维护者手动兜底。

## 4. 导入格式

### 4.1 PiliPlus（已源码确认）

[`lib/pages/blacklist/view.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/pages/blacklist/view.dart)：

```dart
showImportExportDialog<List>(
  context,
  title: '黑名单',
  localFileName: () => 'blackMids',
  onExport: () => Utils.jsonEncoder.convert(_blackListController.blackMids.toList()),
  onImport: (json) {
    final mids = Set<int>.from(json);
    _blackListController.blackMids.addAll(mids);
  },
);
```

结论：

- 文件内容：**顶层纯 int JSON 数组**，如 `[123456,789012]`；
- 不能是字符串数组（`Set<int>.from` 不做字符串转换）；
- 导入是**合并 + 去重**，不清空；
- 源码无条数上限检查；社区实测 300+ 可用；
- 导出文件名模式：`piliplus_blackMids_<数字时间戳>.json`。

### 4.2 其他格式

| 工具 | 是否能直接用 UID 名单 | 说明 |
|---|---|---|
| Bilibili-Evolved | 否 | 屏蔽的是 UP 主**名称**（`up` / `upRegex`），不是 UID；弹幕 `user` 匹配的是哈希 |
| BiliRoaming | 否 | `local_blacklist` 是模式名，不是 UID 名单 schema |
| 官方 App | 无导出格式 | 只有 `/x/relation/blacks` 读、`/x/relation/modify` 写（act=5 拉黑） |

因此 canonical 数据统一为 UID 集合，其他格式按需新增 formatter。

## 5. 数据与合规

- 只采集公开可见内容（评论、昵称、等级、签名、公开动态）；
- Release 只发布 UID 与聚合统计，不发布评论原文、签名、昵称；
- 评论文本仅本地/数据库留存，用于复核，建议保留 180 天；
- 遵守平台限速，收到风控立即停止；
- README 注明「启发式判定，不构成平台结论，导入前请自行复核」。

## 6. 参考来源

- PiliPlus 评论请求：[`lib/http/reply.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/http/reply.dart)
- PiliPlus 黑名单导入导出：[`lib/pages/blacklist/view.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/pages/blacklist/view.dart)
- PiliPlus 本地存储：[`lib/utils/storage_pref.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/utils/storage_pref.dart)
- PiliPlus 导入对话框：[`lib/common/widgets/dialog/export_import.dart`](https://github.com/bggRGjQaUbCoE/PiliPlus/blob/main/lib/common/widgets/dialog/export_import.dart)
- bilibili-API-collect 评论区文档：<https://github.com/SocialSisterYi/bilibili-API-collect/blob/master/docs/comment/read.md>
- 公共错误码：<https://sessionhu.github.io/bilibili-API-collect/docs/misc/errcode.html>
- WBI 签名参考：<https://github.com/Nemo2011/bilibili-api>
- 浏览器方案对照：<https://github.com/Ghauster/BilibiliCommentScraper>
