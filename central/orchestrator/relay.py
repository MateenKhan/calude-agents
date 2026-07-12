"""Command relay: control remote-worker agents from central (over the poll link).

Central can't reach a client's tmux/filesystem directly (the client dials OUT to
central). So control is INVERTED: central ENQUEUES a command for a worker here;
the worker POLLS for pending commands, executes them locally (spin/pause/kill an
agent, or inject a chat message + capture the reply), and POSTs the result back.

kinds: 'chat' | 'pause' | 'resume' | 'kill' | 'spin'
payload (JSON): e.g. {"agent": "emp-1001", "text": "status?"} for chat.

Stdlib only (sqlite3, WAL) — sibling DB to tasks.db / chats.db.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | done | error
    result      TEXT NOT NULL DEFAULT '',
    created_ts  REAL NOT NULL DEFAULT 0,
    updated_ts  REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cmd_worker ON commands(worker_id, status, id);
"""

VALID_KINDS = ("chat", "pause", "resume", "kill", "spin", "set_model")


def db_path() -> str:
    return os.getenv("ORCH_RELAY_DB_PATH") or str(state_dir() / "relay.db")


def _connect() -> sqlite3.Connection:
    ensure_state_dirs()
    conn = sqlite3.connect(db_path(), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
    finally:
        conn.close()


def _row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    try:
        d["payload"] = json.loads(d.get("payload") or "{}")
    except (ValueError, TypeError):
        d["payload"] = {}
    return d


def enqueue(worker_id: str, kind: str, payload: Optional[Dict[str, Any]] = None,
            *, now: Optional[float] = None) -> Dict[str, Any]:
    if kind not in VALID_KINDS:
        raise ValueError(f"bad command kind {kind!r}; valid: {VALID_KINDS}")
    now = float(now if now is not None else time.time())
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO commands (worker_id, kind, payload, created_ts, updated_ts) "
            "VALUES (?,?,?,?,?)",
            (worker_id, kind, json.dumps(payload or {}), now, now),
        )
        return get(cur.lastrowid)  # type: ignore[return-value]
    finally:
        conn.close()


def get(cid: int) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        r = conn.execute("SELECT * FROM commands WHERE id=?", (cid,)).fetchone()
        return _row(r) if r else None
    finally:
        conn.close()


def pending(worker_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Pending commands for a worker, oldest first."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM commands WHERE worker_id=? AND status='pending' "
            "ORDER BY id ASC LIMIT ?",
            (worker_id, max(1, int(limit))),
        ).fetchall()
        return [_row(r) for r in rows]
    finally:
        conn.close()


def complete(cid: int, result: str, *, status: str = "done",
             now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    now = float(now if now is not None else time.time())
    status = status if status in ("done", "error") else "done"
    conn = _connect()
    try:
        conn.execute(
            "UPDATE commands SET status=?, result=?, updated_ts=? WHERE id=?",
            (status, (result or "")[:20000], now, cid),
        )
    finally:
        conn.close()
    return get(cid)


def recent(worker_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        if worker_id:
            rows = conn.execute(
                "SELECT * FROM commands WHERE worker_id=? ORDER BY id DESC LIMIT ?",
                (worker_id, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM commands ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_row(r) for r in rows]
    finally:
        conn.close()
