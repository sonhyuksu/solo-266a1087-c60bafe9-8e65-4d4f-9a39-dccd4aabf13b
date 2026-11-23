"""SQLite 存储：当前名录、备份文件登记、恢复记录。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- 当前名录（按编号可查）
CREATE TABLE IF NOT EXISTS gazetteer (
  id      TEXT PRIMARY KEY,
  name    TEXT NOT NULL,
  village TEXT NOT NULL
);
-- 上传过的备份 ZIP（原包整包保存在 archive_path）
-- status: staging = 正在接收/登记，尚不可用；ready = 原包完整落盘且已登记
CREATE TABLE IF NOT EXISTS uploads (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  filename       TEXT NOT NULL,
  uploaded_at    TEXT NOT NULL,
  note           TEXT NOT NULL DEFAULT '',
  status         TEXT NOT NULL DEFAULT 'ready',
  archive_path   TEXT,
  archive_sha256 TEXT,
  archive_size   INTEGER
);
-- 清单登记的各正式版名录摘要
CREATE TABLE IF NOT EXISTS version_digests (
  version   TEXT NOT NULL,
  sha256    TEXT NOT NULL,
  upload_id INTEGER NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
  PRIMARY KEY (version, sha256, upload_id)
);
-- 清单登记的全量文件（版号）
-- archive_path/member_path 指向批次原包及包内路径；stored_path 仅旧批次使用。
-- issue 说明材料为何不可用（包内缺失、超过大小上限、路径非法）。
CREATE TABLE IF NOT EXISTS full_files (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  upload_id   INTEGER NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
  version     TEXT NOT NULL,
  arcname     TEXT NOT NULL,
  stored_path TEXT,
  archive_path TEXT,
  member_path TEXT,
  issue       TEXT NOT NULL DEFAULT '',
  present     INTEGER NOT NULL DEFAULT 1
);
-- 清单登记的增量文件（起止版）
CREATE TABLE IF NOT EXISTS increments (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  upload_id    INTEGER NOT NULL REFERENCES uploads(id) ON DELETE CASCADE,
  from_version TEXT NOT NULL,
  to_version   TEXT NOT NULL,
  arcname      TEXT NOT NULL,
  stored_path  TEXT,
  archive_path TEXT,
  member_path  TEXT,
  issue        TEXT NOT NULL DEFAULT '',
  present      INTEGER NOT NULL DEFAULT 1
);
-- 恢复记录（成功与失败都留痕）
-- warnings: 换链成功、但有备份包/文件不可用时的提示（批次与包内路径）
CREATE TABLE IF NOT EXISTS recoveries (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  target_version TEXT NOT NULL,
  status         TEXT NOT NULL,           -- success / failed
  reason         TEXT NOT NULL DEFAULT '',
  warnings       TEXT NOT NULL DEFAULT '',
  created_at     TEXT NOT NULL
);
-- 本次恢复实际使用的备份文件
CREATE TABLE IF NOT EXISTS recovery_files (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  recovery_id  INTEGER NOT NULL REFERENCES recoveries(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL,             -- full / increment
  version_span TEXT NOT NULL,             -- 版号 或 起止版
  source       TEXT NOT NULL              -- 备份文件来源
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"], timeout=30)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        # WAL + busy timeout：一个请求写原包/登记时，其他上传与恢复仍可读写。
        # 个别文件系统（如部分网络卷）不支持 WAL，退回到默认日志模式。
        try:
            g.db.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            pass
        g.db.execute("PRAGMA synchronous = NORMAL")
        g.db.execute("PRAGMA busy_timeout = 30000")
    return g.db


def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    _migrate(db)
    db.commit()


# 旧库补列（旧批次的散文件记录保持可用，无需人工迁移）
_ADDED_COLUMNS = {
    "uploads": {"status": "TEXT NOT NULL DEFAULT 'ready'",
                "archive_path": "TEXT",
                "archive_sha256": "TEXT",
                "archive_size": "INTEGER"},
    "full_files": {"archive_path": "TEXT", "member_path": "TEXT",
                   "issue": "TEXT NOT NULL DEFAULT ''"},
    "increments": {"archive_path": "TEXT", "member_path": "TEXT",
                   "issue": "TEXT NOT NULL DEFAULT ''"},
    "recoveries": {"warnings": "TEXT NOT NULL DEFAULT ''"},
}


def _migrate(db):
    for table, columns in _ADDED_COLUMNS.items():
        have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_app(app):
    app.teardown_appcontext(close_db)
