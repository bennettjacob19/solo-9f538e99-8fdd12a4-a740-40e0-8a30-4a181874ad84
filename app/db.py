"""SQLite 连接与建表。

主库文件与副本文件完全独立：

主库（primary.sqlite3）
- ``commit_seq``     签发/有效交回/批写共用的单调提交序列
- ``ticket_seq``     工单号单调计数器（与提交序列独立）
- ``tickets``        工单登记行（单号、班组、闭区间、交回标记）
- ``coverage``       覆盖统计：按班组维护互不重叠的规范段，段内为有效工单数
- ``main_state``     当前生效的设备状态（撤销即删行）
- ``change_log``     批写的逐设备变更日志（被拦整批不写此表）
- ``commit_events``  回放流：每个提交一条或多条事件（签发/交回/批写），
                     副本只依赖它回放，不读工单明细/状态日志的业务语义

副本（replica.sqlite3）
- ``coverage_replica`` 回放得到的覆盖统计段（主库 coverage 的镜像）
- ``read_index``       回放得到的设备读索引（状态/撤销标记）
- ``replica_progress`` 最近一次完整落盘的提交号（重启接续点）
- ``replica_fault``    故障注入设置（演练用）
"""
from __future__ import annotations

import sqlite3
from typing import Iterator

from .config import get_paths


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    # WAL：查询/回放可以与写入并发；busy_timeout 兜底写锁等待。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


_PRIMARY_DDL = """
CREATE TABLE IF NOT EXISTS commit_seq (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    next_seq  INTEGER NOT NULL
);
INSERT OR IGNORE INTO commit_seq (id, next_seq) VALUES (1, 1);

CREATE TABLE IF NOT EXISTS ticket_seq (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    next_no  INTEGER NOT NULL
);
INSERT OR IGNORE INTO ticket_seq (id, next_no) VALUES (1, 1);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_no     INTEGER PRIMARY KEY,
    team_id       INTEGER NOT NULL,
    device_start  INTEGER NOT NULL,
    device_end    INTEGER NOT NULL,
    issue_seq     INTEGER NOT NULL,
    is_returned   INTEGER NOT NULL DEFAULT 0,
    return_seq    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tickets_team ON tickets(team_id);

CREATE TABLE IF NOT EXISTS coverage (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id       INTEGER NOT NULL,
    device_start  INTEGER NOT NULL,
    device_end    INTEGER NOT NULL,
    ticket_count  INTEGER NOT NULL CHECK (ticket_count > 0),
    UNIQUE (team_id, device_start, device_end)
);
CREATE INDEX IF NOT EXISTS idx_coverage_lookup
    ON coverage(team_id, device_start, device_end);

CREATE TABLE IF NOT EXISTS main_state (
    device_id     INTEGER PRIMARY KEY,
    status        TEXT NOT NULL,
    updated_seq   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS change_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    seq          INTEGER NOT NULL,
    device_id    INTEGER NOT NULL,
    team_id      INTEGER NOT NULL,
    op           TEXT NOT NULL CHECK (op IN ('register', 'correct', 'revoke')),
    old_status   TEXT,
    new_status   TEXT
);
CREATE INDEX IF NOT EXISTS idx_change_log_seq ON change_log(seq, id);
CREATE INDEX IF NOT EXISTS idx_change_log_device ON change_log(device_id, seq, id);

-- 统一回放流：kind ∈ issue / return / batch
CREATE TABLE IF NOT EXISTS commit_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    seq           INTEGER NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('issue', 'return', 'batch')),
    team_id       INTEGER NOT NULL,
    ticket_no     INTEGER,
    device_start  INTEGER,
    device_end    INTEGER,
    device_id     INTEGER,
    op            TEXT,
    new_status    TEXT
);
CREATE INDEX IF NOT EXISTS idx_commit_events_seq ON commit_events(seq, id);
"""

_REPLICA_DDL = """
CREATE TABLE IF NOT EXISTS coverage_replica (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id       INTEGER NOT NULL,
    device_start  INTEGER NOT NULL,
    device_end    INTEGER NOT NULL,
    ticket_count  INTEGER NOT NULL CHECK (ticket_count > 0),
    UNIQUE (team_id, device_start, device_end)
);
CREATE INDEX IF NOT EXISTS idx_coverage_replica_lookup
    ON coverage_replica(team_id, device_start, device_end);

CREATE TABLE IF NOT EXISTS read_index (
    device_id     INTEGER PRIMARY KEY,
    status        TEXT,            -- 撤销标记为 NULL（is_revoked=1）
    is_revoked    INTEGER NOT NULL DEFAULT 0,
    updated_seq   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS replica_progress (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    last_seq  INTEGER NOT NULL
);
INSERT OR IGNORE INTO replica_progress (id, last_seq) VALUES (1, 0);

CREATE TABLE IF NOT EXISTS replica_fault (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    fault_seq  INTEGER NOT NULL
);
"""


def init_primary(db_path: str | None = None) -> sqlite3.Connection:
    db_path = db_path or get_paths().primary
    conn = connect(db_path)
    conn.executescript(_PRIMARY_DDL)
    conn.commit()
    return conn


def init_replica(db_path: str | None = None) -> sqlite3.Connection:
    db_path = db_path or get_paths().replica
    conn = connect(db_path)
    conn.executescript(_REPLICA_DDL)
    conn.commit()
    return conn


def get_connections() -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection]]:
    """FastAPI 依赖：进程内共享连接（配合 RLock 与 busy_timeout）。"""
    from .state import state

    yield state.primary, state.replica
