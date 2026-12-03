-- biliblock SQLite schema v4
-- 幂等：所有写入使用 INSERT ... ON CONFLICT DO UPDATE / DO NOTHING。
-- v2 起 videos 表新增 source / last_checked_at / check_count 三列，
-- 旧库升级由 db.connect() 里的 ALTER TABLE 迁移处理（见 db.py）。
-- v3 新增 blocked_uids（超保留期 block 账号的 UID 档案）：
-- 建表语句幂等，旧库由 connect() 应用 schema.sql 时直接补建，无需列迁移。

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS videos (
  bvid            TEXT PRIMARY KEY,
  aid             INTEGER,
  status          TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued','in_progress','partial','complete','blocked','failed')),
  requested_at    TEXT NOT NULL,
  requested_by    TEXT,
  issue_number    INTEGER UNIQUE,
  locator_type    TEXT,
  locator_value   TEXT,
  last_run_id     TEXT,
  last_error_code TEXT,
  source          TEXT,                 -- 登记来源：cli / popular / issue
  last_checked_at TEXT,                 -- 最近一次采集尝试时间（成功或失败都更新）
  check_count     INTEGER NOT NULL DEFAULT 0,
  updated_at      TEXT NOT NULL
);

-- 到期检查查询（list_due_videos）走该索引
CREATE INDEX IF NOT EXISTS videos_last_checked_idx ON videos(last_checked_at);

-- 一个 Issue 可以提交多个视频；videos.issue_number 仅保留历史兼容
CREATE TABLE IF NOT EXISTS issue_videos (
  issue_number INTEGER NOT NULL,
  bvid         TEXT NOT NULL REFERENCES videos(bvid),
  created_at   TEXT NOT NULL,
  PRIMARY KEY (issue_number, bvid)
);
CREATE INDEX IF NOT EXISTS issue_videos_bvid_idx ON issue_videos(bvid);

CREATE TABLE IF NOT EXISTS accounts (
  uid              INTEGER PRIMARY KEY CHECK (uid > 0),
  latest_name      TEXT,
  latest_level     INTEGER,
  latest_signature TEXT,
  first_seen_at    TEXT NOT NULL,
  last_seen_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
  comment_id   TEXT PRIMARY KEY,
  uid          INTEGER NOT NULL REFERENCES accounts(uid),
  bvid         TEXT NOT NULL REFERENCES videos(bvid),
  root_rpid    TEXT,
  text         TEXT NOT NULL,
  created_at   TEXT,
  first_run_id TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS comments_uid_idx ON comments(uid);
CREATE INDEX IF NOT EXISTS comments_video_idx ON comments(bvid);

CREATE TABLE IF NOT EXISTS observations (
  uid           INTEGER NOT NULL REFERENCES accounts(uid),
  bvid          TEXT NOT NULL REFERENCES videos(bvid),
  run_id        TEXT NOT NULL,
  level         INTEGER,
  name          TEXT,
  signature     TEXT,
  dynamics_json TEXT,
  sampled_at    TEXT NOT NULL,
  PRIMARY KEY (uid, bvid, run_id)
);

CREATE TABLE IF NOT EXISTS verdicts (
  uid          INTEGER NOT NULL REFERENCES accounts(uid),
  rule_version TEXT NOT NULL,
  score        INTEGER NOT NULL,
  verdict      TEXT NOT NULL CHECK (verdict IN ('block','uncertain','pass','visit')),
  matched_json TEXT NOT NULL,
  computed_at  TEXT NOT NULL,
  PRIMARY KEY (uid, rule_version)
);

CREATE TABLE IF NOT EXISTS manual_overrides (
  uid          INTEGER PRIMARY KEY REFERENCES accounts(uid),
  decision     TEXT NOT NULL CHECK (decision IN ('block','allow')),
  reason       TEXT NOT NULL,
  actor        TEXT NOT NULL,
  issue_number INTEGER,
  created_at   TEXT NOT NULL,
  expires_at   TEXT
);

-- block 账号 UID 档案：账号超过保留期（默认 180 天）未出现后，
-- 资料/评论/观察/判定全部裁掉，只在这里留一个 UID 继续参与导出。
-- 刻意不带 accounts 外键：归档账号的 accounts 行可能已一并删除。
CREATE TABLE IF NOT EXISTS blocked_uids (
  uid INTEGER PRIMARY KEY
);

-- 申诉记录：不参与评分，只在导出时过滤。
-- pending=1：下一次每日导出时移出，导出后清除；count >= 3 永久排除。
CREATE TABLE IF NOT EXISTS appeals (
  uid       INTEGER PRIMARY KEY,
  count     INTEGER NOT NULL DEFAULT 0,
  first_at  TEXT NOT NULL,
  last_at   TEXT NOT NULL,
  permanent INTEGER NOT NULL DEFAULT 0,
  pending   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
  run_id       TEXT PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  mode         TEXT NOT NULL CHECK (mode IN ('anonymous','cookie')),
  status       TEXT NOT NULL,
  rule_version TEXT NOT NULL,
  summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS video_runs (
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  bvid          TEXT NOT NULL REFERENCES videos(bvid),
  status        TEXT NOT NULL,
  sampling_json TEXT NOT NULL DEFAULT '{}',
  cursor_json   TEXT,
  error_code    TEXT,
  PRIMARY KEY (run_id, bvid)
);
