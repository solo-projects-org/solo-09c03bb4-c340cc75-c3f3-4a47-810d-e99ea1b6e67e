"""SQLite persistence for the night-bus connection review desk.

All service-day times are stored as integer minutes since the service day's
midnight.  Times past midnight keep counting (25:10 -> 1510).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 接驳约定（沿用既有约定；等待上下限含两端）。
CREATE TABLE IF NOT EXISTS agreements (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stop         TEXT NOT NULL,
    arr_route    TEXT NOT NULL,
    arr_trip     TEXT NOT NULL,
    conn_route   TEXT NOT NULL,
    min_minutes  INTEGER NOT NULL,
    max_minutes  INTEGER NOT NULL,
    UNIQUE (stop, arr_route, arr_trip, conn_route)
);
CREATE INDEX IF NOT EXISTS idx_agreements_stop ON agreements(stop);
CREATE INDEX IF NOT EXISTS idx_agreements_routes ON agreements(arr_route, conn_route);

-- 实到分钟登记：按 站点 + 到达线路 + 班次 唯一，可更正（整行覆盖分钟）。
CREATE TABLE IF NOT EXISTS actual_arrivals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stop         TEXT NOT NULL,
    arr_route    TEXT NOT NULL,
    arr_trip     TEXT NOT NULL,
    arrival_min  INTEGER NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (stop, arr_route, arr_trip)
);
CREATE INDEX IF NOT EXISTS idx_actual_arrivals_lookup
    ON actual_arrivals(stop, arr_route, arr_trip);

-- 发车交班单：按 站点 + 接驳线路 提交；同站同线区间只能相邻，重叠退回。
CREATE TABLE IF NOT EXISTS handover_forms (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    form_no      TEXT NOT NULL UNIQUE,
    stop         TEXT NOT NULL,
    conn_route   TEXT NOT NULL,
    range_start  INTEGER NOT NULL,
    range_end    INTEGER NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    note         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_forms_stop_route ON handover_forms(stop, conn_route);

-- 交班单附带的实发记录（含班次号和实发分钟；零班次允许交单）。
CREATE TABLE IF NOT EXISTS departure_rows (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    form_id      INTEGER NOT NULL REFERENCES handover_forms(id) ON DELETE CASCADE,
    conn_trip    TEXT NOT NULL,
    departure_min INTEGER NOT NULL,
    UNIQUE (form_id, conn_trip)
);
CREATE INDEX IF NOT EXISTS idx_departure_form ON departure_rows(form_id, departure_min);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    kind        TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);
"""


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
