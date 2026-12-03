# 扩展指南

三类组件通过 `src/biliblock/registry.py` 注册，CLI 与编排层只依赖协议，不依赖具体实现。

## 采集器 collector

协议：

```python
class Collector(Protocol):
    name: str
    def collect(
        self, bvid: str, *, cursor: dict | None = None,
        checkpoint: Callable[[dict], None] | None = None,
    ) -> VideoCollection: ...
```

内置：`bilibili`（匿名 HTTP，`collector/bilibili.py`）。
`cursor` 用于断点续跑，`checkpoint` 每页回调一次，调用方负责持久化。

新增一个采集器（例如 Cookie 模式、浏览器模式、录制回放）：

```python
# src/biliblock/collector/playback.py
from biliblock.domain import VideoCollection
from biliblock.registry import register_collector

@register_collector("playback")
class PlaybackCollector:
    name = "playback"

    def __init__(self, fixture_dir: str):
        self.fixture_dir = fixture_dir

    def collect(self, bvid: str, *, cursor=None, checkpoint=None) -> VideoCollection:
        ...
```

要求：

- 只返回 `VideoCollection`，不直接写库；
- 保留 `sampling()` 所需的页数、结束原因、错误信息；
- 风控/异常要么抛 `BiliRiskControl`，要么写入 `stop_reason`，不要静默重试；
- 通过 `GuardedClient` 叠加限速与预算，不要自己写 sleep 循环。

## 评分器 scorer

协议：

```python
class Scorer(Protocol):
    name: str
    def evaluate(self, account: dict) -> dict: ...
```

内置：`rules`（`scoring.decide` + `config/rules.yaml`）。

新增评分器（例如基于文本模型、跨账号相似度）：

```python
from biliblock.registry import register_scorer

@register_scorer("cluster")
class ClusterScorer:
    name = "cluster"

    def evaluate(self, account: dict) -> dict:
        return {"uid": account["uid"], "verdict": "block", "score": 12,
                "matched": [{"id": "same_text", "weight": 12}], "stage": "cluster"}
```

输出必须包含 `uid/verdict/score/matched`，`verdict` 只能是 `block/uncertain/pass/visit`。
每个判定写入 `(uid, scorer_name@version)` 对应规则版本，保证可回溯。

## 导出器 exporter

协议：`Callable[..., bytes]`。

内置：`piliplus`、`csv`、`canonical`。

新增格式：

```python
from biliblock.registry import register_exporter

@register_exporter("myclient", software="myclient", extension=".json")
def format_myclient(rows, **kwargs) -> bytes:
    ...
```

如果目标软件强制要求固定文件名，用 `required_filename="xxx.json"`；否则文件名自动为
`<software>_blocklist_<导出日期><suffix><extension>`。

输入行字段：`uid, verdict, score, first_seen_at, last_seen_at, source_bvids, overridden`。
formatter 不做过滤、不改判定；是否包含 `uncertain`/`allow` 由 service 决定。

## 风控策略

全部阈值在 `config/risk.yaml`：

| 配置 | 作用 |
|---|---|
| `min_interval_seconds` | 两次请求的最小间隔；只能调大，不能调小 |
| `max_requests_per_run` | 单次运行请求预算，超出停止并保留数据 |
| `max_total_main_pages_per_video` | 单视频累计主评论页上限，达到即采样完成 |
| `freshness_hours` | 同视频新鲜度窗口（默认 48h），`run --queued` 使用 |
| `max_main_pages_per_video` | 单视频主评论页数上限 |
| `max_reply_pages_per_root` | 单个主评论的楼中楼页数上限 |
| `stop_codes` | 收到即停止、不重试的业务码 |
| `retry` | 仅普通网络错误的重试与退避 |

运行结束后 `video_runs.sampling_json` 记录：

```json
{
  "auth_mode": "anonymous",
  "main_pages": 12,
  "main_comments": 236,
  "reply_pages": 80,
  "reply_comments": 1590,
  "reached_end": true,
  "stop_reason": "main_end",
  "requests": 92,
  "duration_seconds": 180.4
}
```

## 新增格式的检查清单

1. 只输出允许字段（UID、判定、时间、来源 BV），不输出昵称/签名/评论原文；
2. 有单元测试，覆盖空输入、排序、去重、编码；
3. 在 README 的格式表中登记；
4. 如果目标客户端格式未经验证，标注「实验性」。
