"""SQLite 持久层：报送的两份表（含原始字节 BLOB）、核查结论与操作留痕。

数据库文件位于 ``$CENSUS_DATA_DIR/census.db``（默认项目根下 ``data/``），
Docker Compose 中将该目录挂载为命名卷，容器重建后报送与结论仍在。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import g

BASE_DIR = Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    d = Path(os.environ.get("CENSUS_DATA_DIR", str(BASE_DIR / "data")))
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return data_dir() / "census.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS table_versions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    role                TEXT NOT NULL CHECK (role IN ('csv', 'dbf')),
    source              TEXT NOT NULL DEFAULT 'upload',  -- upload / sample:issues / sample:clean
    original_filename   TEXT NOT NULL,
    sha256              TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    content             BLOB NOT NULL,                  -- 报送原始文件字节，原样留存
    encoding            TEXT NOT NULL,                  -- utf-8-sig / gb18030
    header_json         TEXT,                           -- 表头列名 JSON 数组
    record_count        INTEGER NOT NULL DEFAULT 0,     -- CSV 数据行 / DBF 记录数
    decode_error_count  INTEGER NOT NULL DEFAULT 0,
    note                TEXT,
    created_at          TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS checks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    csv_version_id    INTEGER NOT NULL REFERENCES table_versions(id),
    dbf_version_id    INTEGER NOT NULL REFERENCES table_versions(id),
    key_column        TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'running', -- running / done / failed
    consistent        INTEGER,                          -- 1=全部一致 0=存在问题 NULL=未完成
    result_json       TEXT,                             -- 完整核对结论
    error             TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at       TEXT,
    duration_ms       INTEGER
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    detail      TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_versions_role_id ON table_versions(role, id);
CREATE INDEX IF NOT EXISTS idx_checks_pair ON checks(csv_version_id, dbf_version_id);
CREATE INDEX IF NOT EXISTS idx_checks_status ON checks(status, id);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=20, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@contextmanager
def db_conn():
    """供后台线程 / 脚本使用的连接上下文（提交但不关闭由调用方? 这里关闭）。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as conn:
        conn.executescript(SCHEMA)


def get_db() -> sqlite3.Connection:
    """Flask 请求内复用同一连接。"""
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def add_audit(conn: sqlite3.Connection, kind: str, detail: str = "") -> None:
    conn.execute("INSERT INTO audit_events(kind, detail) VALUES (?, ?)", (kind, detail))
