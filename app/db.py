"""Tiny SQLite persistence layer: stream definitions and scheduled replacements."""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from . import settings

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _private(path) -> None:
    """Owner-only permissions: the database holds backup and SRT secrets (SQLite gives its -wal/-shm
    files the same mode as the database)."""
    import os
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o600)
        except OSError:
            pass


def init() -> None:
    global _conn
    _conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _private(settings.DB_PATH)
    with _lock:
        _conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS streams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config TEXT NOT NULL,
                desired TEXT NOT NULL DEFAULT 'off',
                created TEXT NOT NULL,
                updated TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS analysis (
                kind TEXT NOT NULL,
                oid INTEGER NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (kind, oid)
            );
            CREATE TABLE IF NOT EXISTS restreams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                config TEXT NOT NULL,
                desired TEXT NOT NULL DEFAULT 'off',
                created TEXT NOT NULL,
                updated TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS replacements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id INTEGER NOT NULL,
                file TEXT NOT NULL,
                at TEXT,
                loops INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                created TEXT NOT NULL,
                applied TEXT,
                note TEXT
            );
            """
        )
        _conn.commit()


def _q(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        cur = _conn.execute(sql, args)
        rows = cur.fetchall()
        _conn.commit()
        return rows


def _x(sql: str, args: tuple = ()) -> int:
    with _lock:
        cur = _conn.execute(sql, args)
        _conn.commit()
        return cur.lastrowid


# ---- streams ---------------------------------------------------------------

def list_streams() -> list[dict[str, Any]]:
    return [
        {"id": r["id"], "config": json.loads(r["config"]), "desired": r["desired"]}
        for r in _q("SELECT * FROM streams ORDER BY id")
    ]


def get_stream(sid: int) -> Optional[dict[str, Any]]:
    rows = _q("SELECT * FROM streams WHERE id=?", (sid,))
    if not rows:
        return None
    r = rows[0]
    return {"id": r["id"], "config": json.loads(r["config"]), "desired": r["desired"]}


def create_stream(config: dict) -> int:
    t = now_iso()
    return _x(
        "INSERT INTO streams(config, desired, created, updated) VALUES (?,?,?,?)",
        (json.dumps(config), "off", t, t),
    )


def update_stream(sid: int, config: dict) -> None:
    _x("UPDATE streams SET config=?, updated=? WHERE id=?", (json.dumps(config), now_iso(), sid))


def set_desired(sid: int, desired: str) -> None:
    _x("UPDATE streams SET desired=?, updated=? WHERE id=?", (desired, now_iso(), sid))


def delete_stream(sid: int) -> None:
    _x("DELETE FROM streams WHERE id=?", (sid,))
    _x("UPDATE replacements SET status='cancelled' WHERE stream_id=? AND status='pending'", (sid,))


# ---- replacements ----------------------------------------------------------

def _rep(r: sqlite3.Row) -> dict:
    return dict(r)


def list_replacements(stream_id: Optional[int] = None, include_done: bool = True) -> list[dict]:
    sql = "SELECT * FROM replacements"
    cond, args = [], []
    if stream_id is not None:
        cond.append("stream_id=?")
        args.append(stream_id)
    if not include_done:
        cond.append("status='pending'")
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY COALESCE(at, created) DESC LIMIT 500"
    return [_rep(r) for r in _q(sql, tuple(args))]


def pending_replacements() -> list[dict]:
    return [_rep(r) for r in _q("SELECT * FROM replacements WHERE status='pending' ORDER BY COALESCE(at, created)")]


def add_replacement(stream_id: int, file: str, at: Optional[str], loops: Optional[int]) -> int:
    return _x(
        "INSERT INTO replacements(stream_id, file, at, loops, status, created) VALUES (?,?,?,?,?,?)",
        (stream_id, file, at, loops, "pending", now_iso()),
    )


def finish_replacement(rid: int, status: str, note: str = "") -> None:
    _x("UPDATE replacements SET status=?, applied=?, note=? WHERE id=?", (status, now_iso(), note, rid))


def get_replacement(rid: int) -> Optional[dict]:
    rows = _q("SELECT * FROM replacements WHERE id=?", (rid,))
    return _rep(rows[0]) if rows else None


# ---- restreams -------------------------------------------------------------

def _rs(r: sqlite3.Row) -> dict:
    return {"id": r["id"], "config": json.loads(r["config"]), "desired": r["desired"]}


def list_restreams() -> list[dict]:
    return [_rs(r) for r in _q("SELECT * FROM restreams ORDER BY id")]


def get_restream(rid: int) -> Optional[dict]:
    rows = _q("SELECT * FROM restreams WHERE id=?", (rid,))
    return _rs(rows[0]) if rows else None


def create_restream(config: dict) -> int:
    t = now_iso()
    return _x("INSERT INTO restreams(config, desired, created, updated) VALUES (?,?,?,?)",
              (json.dumps(config), "off", t, t))


def update_restream(rid: int, config: dict) -> None:
    _x("UPDATE restreams SET config=?, updated=? WHERE id=?", (json.dumps(config), now_iso(), rid))


def set_restream_desired(rid: int, desired: str) -> None:
    _x("UPDATE restreams SET desired=?, updated=? WHERE id=?", (desired, now_iso(), rid))


def delete_restream(rid: int) -> None:
    _x("DELETE FROM restreams WHERE id=?", (rid,))


# ---- analysis toggles ------------------------------------------------------

def analysis_enabled() -> list[tuple[str, int]]:
    return [(r["kind"], r["oid"]) for r in _q("SELECT kind, oid FROM analysis WHERE enabled=1")]


def set_analysis(kind: str, oid: int, enabled: bool) -> None:
    _x("INSERT INTO analysis(kind, oid, enabled) VALUES (?,?,?) "
       "ON CONFLICT(kind, oid) DO UPDATE SET enabled=excluded.enabled", (kind, oid, int(enabled)))


# ---- key/value settings (NTP, backup, ...) ---------------------------------

def get_setting(key: str, default: Any = None) -> Any:
    rows = _q("SELECT value FROM settings WHERE key=?", (key,))
    return json.loads(rows[0]["value"]) if rows else default


def set_setting(key: str, value: Any) -> None:
    _x("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
       (key, json.dumps(value)))


# ---- whole-database operations (backup / restore) --------------------------

def snapshot(dest) -> None:
    """Consistent copy of the live database (SQLite online backup API)."""
    with _lock:
        out = sqlite3.connect(str(dest))
        try:
            _conn.backup(out)
        finally:
            out.close()
    _private(dest)


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.commit()
            _conn.close()
            _conn = None
