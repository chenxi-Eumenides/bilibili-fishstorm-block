"""领域模型：采集层与存储层之间的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class AccountRecord:
    """账号的公开属性快照。"""

    uid: int
    name: str | None = None
    level: int | None = None
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class CommentRecord:
    """一条评论或楼中楼回复。"""

    comment_id: str
    uid: int
    bvid: str
    text: str
    root_rpid: str | None = None
    created_at: int | None = None
    is_root: bool = False
    reply_count: int | None = None


@dataclass(slots=True)
class ReplyPage:
    """一页评论/回复的解析结果。"""

    comments: list[CommentRecord] = field(default_factory=list)
    accounts: dict[int, AccountRecord] = field(default_factory=dict)
    next_offset: str | None = None
    is_end: bool = True
    all_count: int | None = None


@dataclass(slots=True)
class VideoCollection:
    """一个视频的完整采集结果与采样元信息。"""

    bvid: str
    aid: int
    comments: list[CommentRecord] = field(default_factory=list)
    accounts: dict[int, AccountRecord] = field(default_factory=dict)
    main_pages: int = 0
    main_comments: int = 0
    reply_pages: int = 0
    reply_comments: int = 0
    reached_end: bool = False
    stop_reason: str = ""
    auth_mode: str = "anonymous"
    requests: int = 0
    errors: list[str] = field(default_factory=list)
    # 采集模式（reply/main 的 mode 参数），默认按时间排序
    mode: int = 3
    # 断点续跑游标：记录主评论/楼中楼的翻页进度，跨运行由调用方持久化
    cursor: dict = field(default_factory=dict)

    def add_page(self, page: ReplyPage) -> None:
        """把一页解析结果合并进当前采集（评论追加、账号按 uid 覆盖）。"""
        self.comments.extend(page.comments)
        self.accounts.update(page.accounts)

    def sampling(self) -> dict:
        """返回采样元信息，写入 video_runs.sampling_json 供事后审计。"""
        return {
            "main_pages": self.main_pages,
            "main_comments": self.main_comments,
            "reply_pages": self.reply_pages,
            "reply_comments": self.reply_comments,
            "reached_end": self.reached_end,
            "stop_reason": self.stop_reason,
            "auth_mode": self.auth_mode,
            "requests": self.requests,
            "errors": self.errors,
            "mode": self.mode,
        }
