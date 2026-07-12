"""SQLite-backed chat store for the /remote dashboard (stdlib only).

Sibling DB to ``tasks.db`` living at ``state_dir()/'chats.db'`` (override with
``ORCH_CHAT_DB_PATH`` for tests). Opened in WAL mode so a live API process and
concurrent readers don't block each other — same pattern as ``taskdb.py``.

Schema
  chats(id, title, created_ts, updated_ts)
  messages(id, chat_id, role[user|assistant], text, task_ids, ts)
  archive(id, chat_id, text, ts)   -- overflow spilled out of the active window

The ACTIVE context (what we feed back to the model) is capped at
``CONTEXT_CHAR_CAP`` (~20000 chars). When the sum of active message text
exceeds the cap, the OLDEST messages are moved into ``archive`` (nothing is
lost) until the active window is back under the cap. ``build_context`` returns
that capped active window as a single prompt string.

Stdlib only: sqlite3, json, os, time.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir

# Active-context budget in characters. Older messages beyond this are archived
# so the prompt we hand to `claude -p` stays bounded.
CONTEXT_CHAR_CAP = 20000


def _history_cap() -> int:
    """Live active-context budget from the settings store (config.json > env > default)."""
    try:
        from orchestrator.config import cfg as _c
        return int(_c("chat_history_cap", CONTEXT_CHAR_CAP))
    except Exception:
        return CONTEXT_CHAR_CAP

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL DEFAULT 'New chat',
    created_ts  REAL NOT NULL DEFAULT 0,
    updated_ts  REAL NOT NULL DEFAULT 0,
    summary     TEXT NOT NULL DEFAULT '',
    target      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    role        TEXT NOT NULL DEFAULT 'user',
    text        TEXT NOT NULL DEFAULT '',
    task_ids    TEXT NOT NULL DEFAULT '[]',
    attachments TEXT NOT NULL DEFAULT '[]',
    ts          REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, ts);
CREATE TABLE IF NOT EXISTS archive (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    text        TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL DEFAULT 0,
    summarized  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_archive_chat ON archive(chat_id, ts);
"""


def db_path() -> str:
    """Path to the chat sqlite db. Override with ORCH_CHAT_DB_PATH (tests)."""
    override = os.getenv("ORCH_CHAT_DB_PATH")
    if override:
        return override
    return str(state_dir() / "chats.db")


def _connect() -> sqlite3.Connection:
    ensure_state_dirs()
    conn = sqlite3.connect(db_path(), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    """Create chat tables + indexes (idempotent) and enable WAL."""
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        # Migration: add columns to pre-existing tables (idempotent).
        mcols = [r[1] for r in conn.execute("PRAGMA table_info(messages)")]
        if "attachments" not in mcols:
            conn.execute(
                "ALTER TABLE messages ADD COLUMN attachments TEXT NOT NULL DEFAULT '[]'"
            )
        ccols = [r[1] for r in conn.execute("PRAGMA table_info(chats)")]
        if "summary" not in ccols:
            conn.execute("ALTER TABLE chats ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
        if "target" not in ccols:
            # Which conversation partner this thread belongs to: an agent id, or
            # 'orchestrator'/'assistant'. Empty = legacy (treated as orchestrator).
            conn.execute("ALTER TABLE chats ADD COLUMN target TEXT NOT NULL DEFAULT ''")
        acols = [r[1] for r in conn.execute("PRAGMA table_info(archive)")]
        if "summarized" not in acols:
            conn.execute("ALTER TABLE archive ADD COLUMN summarized INTEGER NOT NULL DEFAULT 0")
    finally:
        conn.close()


# ---- chats -------------------------------------------------------------------
def create_chat(title: str = "New chat", *, target: str = "",
                now: Optional[float] = None) -> Dict[str, Any]:
    now = float(now if now is not None else time.time())
    conn = _connect()
    try:
        cur = conn.execute(
            "INSERT INTO chats (title, created_ts, updated_ts, target) VALUES (?,?,?,?)",
            (title or "New chat", now, now, (target or "")[:80]),
        )
        cid = cur.lastrowid
        return get_chat(cid)  # type: ignore[return-value]
    finally:
        conn.close()


def get_chat(chat_id: int) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_chats() -> List[Dict[str, Any]]:
    """All chats, most-recently-updated first, with a message count."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT c.*, "
            "  (SELECT COUNT(*) FROM messages m WHERE m.chat_id=c.id) AS message_count "
            "FROM chats c ORDER BY c.updated_ts DESC, c.id DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def rename_chat(chat_id: int, title: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Set a chat's title and bump updated_ts. Returns the chat or None."""
    now = float(now if now is not None else time.time())
    title = (title or "").strip()[:200] or "New chat"
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM chats WHERE id=?", (chat_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        conn.execute("UPDATE chats SET title=?, updated_ts=? WHERE id=?", (title, now, chat_id))
        conn.execute("COMMIT")
    finally:
        conn.close()
    return get_chat(chat_id)


def delete_chat(chat_id: int) -> bool:
    """Delete a chat and cascade its messages + archive rows."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM chats WHERE id=?", (chat_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return False
        conn.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM archive WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM chats WHERE id=?", (chat_id,))
        conn.execute("COMMIT")
        return True
    finally:
        conn.close()


# ---- messages ----------------------------------------------------------------
def add_message(chat_id: int, role: str, text: str,
                task_ids: Optional[List[str]] = None,
                attachments: Optional[List[Dict[str, Any]]] = None,
                *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Append a message, bump the chat's updated_ts, then enforce the cap."""
    now = float(now if now is not None else time.time())
    role = role if role in ("user", "assistant", "agent") else "user"
    tids = json.dumps(list(task_ids or []))
    atts = json.dumps(list(attachments or []))
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM chats WHERE id=?", (chat_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        cur = conn.execute(
            "INSERT INTO messages (chat_id, role, text, task_ids, attachments, ts) "
            "VALUES (?,?,?,?,?,?)",
            (chat_id, role, text, tids, atts, now),
        )
        mid = cur.lastrowid
        conn.execute("UPDATE chats SET updated_ts=? WHERE id=?", (now, chat_id))
        conn.execute("COMMIT")
    finally:
        conn.close()
    _enforce_cap(chat_id)
    return get_message(mid)


def get_message(message_id: int) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        return _row_to_message(row) if row else None
    finally:
        conn.close()


def _row_to_message(row: sqlite3.Row) -> Dict[str, Any]:
    m = dict(row)
    try:
        m["task_ids"] = json.loads(m.get("task_ids") or "[]")
    except (ValueError, TypeError):
        m["task_ids"] = []
    try:
        m["attachments"] = json.loads(m.get("attachments") or "[]")
    except (ValueError, TypeError):
        m["attachments"] = []
    return m


def get_messages(chat_id: int) -> List[Dict[str, Any]]:
    """Active (non-archived) messages for a chat, oldest first."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY ts ASC, id ASC",
            (chat_id,),
        ).fetchall()
        return [_row_to_message(r) for r in rows]
    finally:
        conn.close()


def get_messages_page(chat_id: int, limit: int = 10,
                      before: Optional[int] = None) -> Dict[str, Any]:
    """A page of messages for lazy-loading, newest-anchored.

    Returns the ``limit`` most-recent messages (oldest-first for display); pass
    ``before`` = the oldest currently-loaded message id to fetch the batch of
    OLDER messages immediately preceding it. ``has_more`` is True when messages
    older than the returned batch still exist.
    """
    limit = max(1, min(int(limit or 10), 200))
    conn = _connect()
    try:
        if before:
            rows = conn.execute(
                "SELECT * FROM messages WHERE chat_id=? AND id<? "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, int(before), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        rows = list(reversed(rows))  # ascending (oldest -> newest) for display
        has_more = False
        if rows:
            oldest_id = rows[0]["id"]
            has_more = conn.execute(
                "SELECT 1 FROM messages WHERE chat_id=? AND id<? LIMIT 1",
                (chat_id, oldest_id),
            ).fetchone() is not None
        return {"messages": [_row_to_message(r) for r in rows], "has_more": has_more}
    finally:
        conn.close()


def get_archive(chat_id: int) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM archive WHERE chat_id=? ORDER BY ts ASC, id ASC",
            (chat_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---- rolling summary ---------------------------------------------------------
def get_summary(chat_id: int) -> str:
    conn = _connect()
    try:
        row = conn.execute("SELECT summary FROM chats WHERE id=?", (chat_id,)).fetchone()
        return (row["summary"] if row and row["summary"] else "") if row else ""
    finally:
        conn.close()


def set_summary(chat_id: int, summary: str) -> None:
    conn = _connect()
    try:
        conn.execute("UPDATE chats SET summary=? WHERE id=?", ((summary or "")[:4000], chat_id))
    finally:
        conn.close()


def get_unsummarized_archive(chat_id: int) -> List[Dict[str, Any]]:
    """Archived (overflow) messages not yet folded into the running summary."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM archive WHERE chat_id=? AND summarized=0 ORDER BY ts ASC, id ASC",
            (chat_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def mark_archive_summarized(chat_id: int, ids: List[int]) -> None:
    if not ids:
        return
    conn = _connect()
    try:
        conn.executemany(
            "UPDATE archive SET summarized=1 WHERE id=? AND chat_id=?",
            [(i, chat_id) for i in ids],
        )
    finally:
        conn.close()


def _enforce_cap(chat_id: int) -> None:
    """Move oldest messages into ``archive`` until active text <= cap.

    The most recent message is always kept (so a just-posted message survives
    even if it alone is huge). Everything spilled is preserved verbatim in the
    archive table, so nothing is lost.
    """
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, role, text, ts FROM messages WHERE chat_id=? "
            "ORDER BY ts ASC, id ASC",
            (chat_id,),
        ).fetchall()
        total = sum(len(r["text"] or "") for r in rows)
        cap = _history_cap()
        i = 0
        # Keep at least the last message; spill from the oldest end.
        while total > cap and i < len(rows) - 1:
            r = rows[i]
            summary = f"[{r['role']}] {r['text']}"
            conn.execute(
                "INSERT INTO archive (chat_id, text, ts) VALUES (?,?,?)",
                (chat_id, summary, r["ts"]),
            )
            conn.execute("DELETE FROM messages WHERE id=?", (r["id"],))
            total -= len(r["text"] or "")
            i += 1
        conn.execute("COMMIT")
    finally:
        conn.close()


def active_context_chars(chat_id: int) -> int:
    """Total characters currently in the active (non-archived) window."""
    return sum(len(m["text"] or "") for m in get_messages(chat_id))


def build_context(chat_id: int, max_message_chars: int = CONTEXT_CHAR_CAP) -> str:
    """Return the capped active chat history as a single prompt string.

    Active messages are already held under ``CONTEXT_CHAR_CAP`` by
    ``_enforce_cap`` on every write. The running SUMMARY of older, archived turns
    (see ``roll_summary``) is prepended so long chats retain their important
    earlier context. Callers may pass a smaller ``max_message_chars`` to keep the
    prompt bounded (older detail is still covered by the summary).
    """
    msgs = get_messages(chat_id)
    msg_ctx = "\n".join(
        f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['text']}" for m in msgs
    )
    # Clamp applies ONLY to the active messages window (the summary is a bounded,
    # separate addition: total = summary[<=4k] + messages[<=max_message_chars]).
    cap = max(1000, int(max_message_chars))
    if len(msg_ctx) > cap:
        msg_ctx = msg_ctx[-cap:]
    summary = get_summary(chat_id)
    if summary:
        return (
            "SUMMARY OF EARLIER CONVERSATION (important points retained):\n"
            f"{summary}\n\n{msg_ctx}"
        )
    return msg_ctx


# ---- uploads -----------------------------------------------------------------
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def uploads_dir(chat_id: int) -> "os.PathLike":
    d = state_dir() / "chat_uploads" / str(chat_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_name(filename: str) -> str:
    base = os.path.basename(filename or "file")
    base = "".join(c for c in base if c.isalnum() or c in "._- ").strip() or "file"
    return base[:120]


def is_image_name(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in _IMAGE_EXTS


def save_upload(chat_id: int, filename: str, data: bytes) -> Dict[str, Any]:
    """Persist an uploaded file under chat_uploads/<chat>/ and return a ref."""
    orig = os.path.basename(filename or "file")
    unique = f"{int(time.time() * 1000)}_{_safe_name(filename)}"
    path = os.path.join(str(uploads_dir(chat_id)), unique)
    with open(path, "wb") as fh:
        fh.write(data)
    return {"name": unique, "orig": orig, "path": path,
            "size": len(data), "is_image": is_image_name(unique)}


def upload_path(chat_id: int, name: str) -> Optional[str]:
    """Resolve a stored upload path, guarding against path traversal."""
    safe = os.path.basename(name or "")
    if not safe:
        return None
    p = os.path.join(str(uploads_dir(chat_id)), safe)
    return p if os.path.isfile(p) else None


if __name__ == "__main__":
    import sys
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        for c in list_chats():
            print(c["id"], c.get("title"), "msgs=", c.get("message_count"))
    else:
        print("initialized", db_path())
