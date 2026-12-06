"""SQLite 持久层：帧状态、领用、撤回记录。

- 所有写操作走单连接 + BEGIN IMMEDIATE 串行化，保证“入账时两帧仍合格且未领用”的
  原子性；多 worker 下由 SQLite 文件写锁兜底。
- 读操作使用独立短连接，WAL 模式下不会被写阻塞。
- 数据文件路径由环境变量 DB_PATH 控制，默认 /data/night.db。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

DB_PATH = os.environ.get("DB_PATH", "/data/night.db")

_WRITE_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_time_diff REAL NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS frames (
    frame_no        TEXT PRIMARY KEY,
    target          TEXT NOT NULL,
    filter          TEXT NOT NULL,
    midpoint_sec    REAL NOT NULL,
    qc              TEXT NOT NULL CHECK (qc IN ('good', 'waste')),
    active_claim_id INTEGER,
    version         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY (active_claim_id) REFERENCES claims (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_frames_pool
    ON frames (target, qc, active_claim_id);

CREATE TABLE IF NOT EXISTS claims (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    frame_b         TEXT NOT NULL,
    frame_v         TEXT NOT NULL,
    target          TEXT NOT NULL,
    midpoint_b      REAL NOT NULL,
    midpoint_v      REAL NOT NULL,
    time_diff       REAL NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('active', 'withdrawn')),
    withdraw_reason TEXT,
    created_at      TEXT NOT NULL,
    withdrawn_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_claims_status ON claims (status);
"""


def init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with get_connection() as conn:
        conn.executescript(SCHEMA)
        conn.commit()


@contextmanager
def read_tx() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.rollback()
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化的写事务：进程内加锁，库层 BEGIN IMMEDIATE 立即拿写锁。"""
    with _WRITE_LOCK:
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def utcnow() -> str:
    return _now()
