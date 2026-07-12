"""SQLite-backed task store for the orchestrator queue (stdlib only).

This is an ADDITIVE alternative to the JSON-file store in ``tasks.py``. The DB
file lives on the CENTRAL machine at ``state_dir()/'tasks.db'`` and is opened in
WAL mode so concurrent readers/writers (a live API process + migrations) don't
block each other. Only the API process (``api.py``) is expected to touch it, so
REMOTE workers can claim/update/complete tasks over HTTP instead of the shared
filesystem.

Schema mirrors the JSON task exactly (see ``tasks.py``):
  id, kind[fix|discover], title, detail, base, priority,
  status[queued|in_progress|review|done|failed|abandoned], agent,
  reopens, dispatch_attempts, stuck_ticks,
  created_ts, updated_ts, deadline_ts, history[]
plus a new ``branch`` TEXT column for the worker's pushed git branch.

``history`` is stored as a JSON text column. ``claim_next`` uses a single
atomic ``UPDATE ... WHERE id=(SELECT ... LIMIT 1) RETURNING *`` (sqlite>=3.35)
so two concurrent workers can never grab the same task.

Stdlib only: sqlite3, json, os, time.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir

# ---- Task field defaults / vocab (mirrors tasks.py) --------------------------
TASK_DEADLINE_SECONDS = 7200  # 2h wall-clock, matches tasks.py

QUEUED, IN_PROGRESS, REVIEW = "queued", "in_progress", "review"
DONE, FAILED, ABANDONED = "done", "failed", "abandoned"

# Column order used for the table + INSERT/upsert. history is JSON text.
# ``machine`` records WHERE a task runs (central / a worker id); dispatch and
# worker set it later — it defaults to NULL and is exposed via get/list.
# ``model`` is an optional per-task LLM override (e.g. claude-opus-4-8); when
# NULL the default model is used for both the working agent and the gate review.
_COLUMNS = (
    "id", "kind", "title", "detail", "base", "priority", "status", "agent",
    "reopens", "dispatch_attempts", "stuck_ticks",
    "created_ts", "updated_ts", "deadline_ts", "branch", "machine", "model",
    "assigned_ts", "log_path", "parent_id", "resolution",
    "substatus", "summary", "effort",
    "history",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL DEFAULT 'fix',
    title             TEXT NOT NULL DEFAULT '',
    detail            TEXT NOT NULL DEFAULT '',
    base              TEXT NOT NULL DEFAULT 'vps-dev',
    priority          INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'queued',
    agent             TEXT,
    reopens           INTEGER NOT NULL DEFAULT 0,
    dispatch_attempts INTEGER NOT NULL DEFAULT 0,
    stuck_ticks       INTEGER NOT NULL DEFAULT 0,
    created_ts        REAL NOT NULL DEFAULT 0,
    updated_ts        REAL NOT NULL DEFAULT 0,
    deadline_ts       REAL NOT NULL DEFAULT 0,
    branch            TEXT,
    machine           TEXT,
    model             TEXT,
    assigned_ts       REAL,
    log_path          TEXT,
    parent_id         TEXT,
    resolution        TEXT,
    substatus         TEXT,
    summary           TEXT,
    effort            TEXT,
    history           TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_kind ON tasks(status, kind, priority);
"""

# Columns added after the table's first release; ``init_db`` backfills them on
# pre-existing DBs via ALTER TABLE (CREATE TABLE IF NOT EXISTS won't add them).
_ADDED_COLUMNS = (("machine", "TEXT"), ("model", "TEXT"),
                  ("assigned_ts", "REAL"), ("log_path", "TEXT"),
                  ("parent_id", "TEXT"), ("resolution", "TEXT"),
                  # substatus: a granular, log-derived status refining the coarse
                  # `status` (e.g. deadline_timeout, no_real_target, gate_reopen_loop).
                  # summary: a short (<=200 char) plain-English "what happened",
                  # so the queue is readable at a glance without opening logs.
                  ("substatus", "TEXT"), ("summary", "TEXT"),
                  # effort: per-task reasoning level (low|medium|high) the brain
                  # assigns alongside model — travels to whichever machine runs it.
                  ("effort", "TEXT"))


def db_path() -> str:
    """Path to the sqlite db. Override with ORCH_DB_PATH (used by tests)."""
    override = os.getenv("ORCH_DB_PATH")
    if override:
        return override
    return str(state_dir() / "tasks.db")


def _connect() -> sqlite3.Connection:
    ensure_state_dirs()
    conn = sqlite3.connect(db_path(), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # WAL: concurrent readers don't block the single writer; survives reopen.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """Create the tasks table + indexes (idempotent) and enable WAL.

    Also backfills columns added after the table's first release (``machine``)
    on pre-existing DBs, so the schema matches ``tasks.py`` exactly.
    """
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        have = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        for name, decl in _ADDED_COLUMNS:
            if name not in have:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")
    finally:
        conn.close()


def _row_to_task(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    task = dict(row)
    raw = task.get("history") or "[]"
    try:
        task["history"] = json.loads(raw)
    except (ValueError, TypeError):
        task["history"] = []
    return task


def _next_id(conn: sqlite3.Connection) -> str:
    """Next id in the tXXXX sequence, derived from the current max in the db."""
    mx = 0
    for (tid,) in conn.execute("SELECT id FROM tasks WHERE id GLOB 't[0-9]*'"):
        try:
            mx = max(mx, int(str(tid)[1:]))
        except (ValueError, TypeError):
            continue
    return f"t{mx + 1:04d}"


# ---- Task template enforcement (the ONE canonical validator) -----------------
# Every real fix-task must be a full spec, not a one-liner. This lives at the DB
# choke point (``create``) so EVERY write path inherits it: the central CLI, the
# HTTP ``POST /tasks`` (client finders), scout auto-file, and scripts. Previously
# the rule was duplicated (and divergent) in ``tasks.py`` and ``api.py`` while the
# raw ``taskdb.create`` path had none — which let thin/fake tasks (probes,
# ``some/module.ts``, ``design X``) through.


class ThinTaskError(ValueError):
    """Raised when a new task doesn't meet the template requirements."""


# A required section is satisfied if ANY synonym appears (case-insensitive), so
# both the CLI template (REPRO/EXPECTED/…) and the finder template (STEPS TO
# REPRODUCE / WHAT SHOULD HAPPEN / …) pass.
_REQUIRED_FIX_SECTIONS = (
    ("repro steps", ("REPRO", "STEPS TO REPRODUCE")),
    ("expected",    ("EXPECTED", "SHOULD HAPPEN")),
    ("actual",      ("ACTUAL", "ACTUALLY HAPPENS")),
    ("files",       ("FILES",)),
    ("verify",      ("VERIFY",)),
)
# Floor is clamped so ORCH_MIN_FIX_DETAIL can't be lowered to 0 to game the check.
MIN_FIX_DETAIL = max(200, int(os.getenv("ORCH_MIN_FIX_DETAIL", "250")))
MIN_SECTION_BODY = 12       # non-whitespace chars required AFTER each heading
MIN_FEATURE_BRIEF = 40      # a feature brief must be more than "design X"
# High-precision reject for the throwaway probe/smoke/test titles this system's
# harnesses emit — kept conservative so real titles ("Test coverage for X") pass.
_PROBE_TITLE_RE = re.compile(
    r"^\s*(smoke\b|zz\b|test (full spec|feature|task|cleanup)\b)"
    r"|\b(dedup|plumbing|smoke)\s+probe\b",
    re.I,
)


def validate_new_task(title: str, detail: str, kind: str) -> None:
    """Raise ThinTaskError if a NEW task doesn't meet the template. Gated by kind:
    ``fix`` needs the full REPRO/EXPECTED/ACTUAL/FILES/VERIFY spec with real content;
    ``feature`` needs a non-trivial brief; ``discover`` is exempt. Probe/test titles
    are rejected for every kind so they never pollute the production queue."""
    if _PROBE_TITLE_RE.search(title or ""):
        raise ThinTaskError(
            f"title '{title}' looks like a test/probe placeholder — route smoke/probe "
            "harnesses at a throwaway ORCH_DB_PATH, not the production queue.")
    if kind == "feature":
        if len((detail or "").strip()) < MIN_FEATURE_BRIEF:
            raise ThinTaskError(
                f"feature brief too thin ({len((detail or '').strip())} chars, need "
                f">= {MIN_FEATURE_BRIEF}). Describe the feature, not a placeholder.")
        return
    if kind != "fix":
        return  # discover missions are exempt by design
    body = (detail or "").strip()
    if len(body) < MIN_FIX_DETAIL:
        raise ThinTaskError(
            f"fix-task detail too thin ({len(body)} chars, need >= {MIN_FIX_DETAIL}). "
            "Provide a full spec: STEPS TO REPRODUCE, EXPECTED, ACTUAL, FILES, VERIFY.")
    up = body.upper()
    matched = []  # (pos, heading_len, label) for the earliest synonym of each section
    missing = []
    for label, syns in _REQUIRED_FIX_SECTIONS:
        hits = [(up.index(s), len(s)) for s in syns if s in up]
        if not hits:
            missing.append(label)
        else:
            pos, hlen = min(hits)
            matched.append((pos, hlen, label))
    if missing:
        raise ThinTaskError(
            "fix-task detail missing required section(s): " + ", ".join(missing) +
            ". Needs STEPS TO REPRODUCE, EXPECTED, ACTUAL, FILES TO OPEN, HOW TO VERIFY.")
    # Content-aware: each section must have real body, not just a bare heading token
    # (this is what a structurally-valid-but-fake spec fails on).
    matched.sort()
    for i, (pos, hlen, label) in enumerate(matched):
        end = matched[i + 1][0] if i + 1 < len(matched) else len(body)
        seg = body[pos + hlen:end]
        if len(re.sub(r"\s+", "", seg)) < MIN_SECTION_BODY:
            raise ThinTaskError(
                f"fix-task section '{label}' has no real content after its heading "
                f"(need >= {MIN_SECTION_BODY} chars). Fill in every section.")


def create(title: str, *, detail: str = "", base: str = "vps-dev",
           deadline_seconds: int = TASK_DEADLINE_SECONDS, priority: int = 0,
           kind: str = "fix", agent: Optional[str] = None,
           branch: Optional[str] = None, machine: Optional[str] = None,
           model: Optional[str] = None, effort: Optional[str] = None,
           parent_id: Optional[str] = None,
           task_id: Optional[str] = None,
           now: Optional[float] = None) -> Dict[str, Any]:
    """Insert a new queued task and return it as a dict.

    Enforces the task template (raises ThinTaskError) — this is the single choke
    point every creation path funnels through, so the rule can't be bypassed. It
    also ASSIGNS the per-task model+effort here (the brain's rubric) so every
    fix-task carries its model from birth — workers just read task.model/effort,
    no hardcoded fallback needed downstream."""
    kind = kind if kind in ("fix", "discover", "feature") else "fix"
    validate_new_task(title, detail, kind)
    if kind == "fix":
        from orchestrator.models import assign_model_effort
        _m, _e = assign_model_effort({"title": title, "detail": detail})
        model = model or _m
        effort = effort or _e
    now = float(now if now is not None else time.time())
    conn = _connect()
    try:
        # Single write txn so id allocation + insert can't interleave.
        conn.execute("BEGIN IMMEDIATE")
        tid = task_id or _next_id(conn)
        history = [{"ts": now, "event": "created"}]
        conn.execute(
            "INSERT INTO tasks "
            "(id, kind, title, detail, base, priority, status, agent, "
            " reopens, dispatch_attempts, stuck_ticks, "
            " created_ts, updated_ts, deadline_ts, branch, machine, model, "
            " effort, parent_id, history) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, kind, title, detail,
             base, int(priority), QUEUED, agent, 0, 0, 0,
             now, now, now + max(60, deadline_seconds), branch, machine, model,
             effort, parent_id, json.dumps(history)),
        )
        conn.execute("COMMIT")
        return get(tid)  # type: ignore[return-value]
    finally:
        conn.close()


def _norm_title(title: str) -> str:
    """Normalize a title for dedup: lowercase, collapse whitespace, drop most
    punctuation. So 'Circle center off by radius!' == 'circle center off by radius'."""
    import re as _re
    t = (title or "").lower().strip()
    t = _re.sub(r"[^a-z0-9]+", " ", t)   # punctuation/symbols -> space
    return _re.sub(r"\s+", " ", t).strip()


def find_open_by_title(title: str) -> Optional[Dict[str, Any]]:
    """Return an OPEN task (queued/in_progress/review) whose title matches `title`
    after normalization, else None. Used to dedup scout filings so many finders
    can't queue the same bug repeatedly. DONE/FAILED/ABANDONED are NOT open, so a
    genuinely-recurring bug can be re-filed after a prior attempt closed out."""
    norm = _norm_title(title)
    if not norm:
        return None
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status IN (?,?,?)",
            (QUEUED, IN_PROGRESS, REVIEW),
        ).fetchall()
    finally:
        conn.close()
    for r in rows:
        t = _row_to_task(r)
        if t and _norm_title(t.get("title", "")) == norm:
            return t
    return None


def get(task_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _row_to_task(row)
    finally:
        conn.close()


def list(status: Optional[str] = None,
         kind: Optional[str] = None) -> List[Dict[str, Any]]:  # noqa: A001
    """List tasks, optionally filtered by status and/or kind.

    Ordered highest-priority first (then id) to match the dispatch order.
    """
    where, params = [], []
    if status is not None:
        where.append("status=?")
        params.append(status)
    if kind is not None:
        where.append("kind=?")
        params.append(kind)
    sql = "SELECT * FROM tasks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY priority DESC, id ASC"
    conn = _connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_task(r) for r in rows]  # type: ignore[misc]
    finally:
        conn.close()


# Fields that may be set through update(); anything else is ignored so a stray
# HTTP body can't rewrite the id or corrupt the history column directly.
_UPDATABLE = {
    "kind", "title", "detail", "base", "priority", "status", "agent",
    "reopens", "dispatch_attempts", "stuck_ticks", "deadline_ts", "branch",
    "machine", "model", "assigned_ts", "log_path", "parent_id", "resolution",
    "substatus", "summary", "effort",
}


def update(task_id: str, *, event: Optional[str] = None,
           now: Optional[float] = None, **fields: Any) -> Optional[Dict[str, Any]]:
    """Patch fields on a task, bump updated_ts, and append a history entry."""
    now = float(now if now is not None else time.time())
    sets, params = [], []
    for key, val in fields.items():
        if key in _UPDATABLE:
            sets.append(f"{key}=?")
            params.append(val)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        sets.append("updated_ts=?")
        params.append(now)
        if event:
            # Append atomically to the JSON history array (sqlite json1).
            sets.append(
                "history=json_insert(history,'$[#]',json_object('ts',?,'event',?))"
            )
            params.extend([now, event])
        params.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", params)
        conn.execute("COMMIT")
        return get(task_id)
    finally:
        conn.close()


def claim_next(kind: str, agent: str, *,
               deadline_seconds: int = TASK_DEADLINE_SECONDS,
               now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Atomically claim the highest-priority queued task of ``kind``.

    One UPDATE flips exactly one row queued->in_progress and stamps the agent +
    a fresh deadline. Because the row is selected and written in a single
    statement (and WAL serializes writers), two concurrent workers can NEVER be
    handed the same task. Returns the claimed task, or None if the queue is
    empty for that kind.
    """
    now = float(now if now is not None else time.time())
    deadline_ts = now + max(60, deadline_seconds)
    conn = _connect()
    try:
        row = conn.execute(
            "UPDATE tasks "
            "SET status='in_progress', agent=?, updated_ts=?, deadline_ts=?, "
            "    assigned_ts=?, "
            "    dispatch_attempts = dispatch_attempts + 1, "
            "    history = json_insert(history, '$[#]', "
            "        json_object('ts', ?, 'event', ?)) "
            "WHERE id = ("
            "    SELECT id FROM tasks "
            "    WHERE status='queued' AND kind=? "
            "    ORDER BY priority DESC, id ASC LIMIT 1"
            ") "
            "RETURNING *",
            (agent, now, deadline_ts, now, now, f"claimed:{agent}", kind),
        ).fetchone()
        return _row_to_task(row)
    finally:
        conn.close()


def complete(task_id: str, status: str, branch: Optional[str] = None,
             notes: str = "", *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Mark a task terminal/review with the worker's pushed branch + notes."""
    now = float(now if now is not None else time.time())
    event = f"{status}:{notes}" if notes else status
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        conn.execute(
            "UPDATE tasks "
            "SET status=?, branch=COALESCE(?, branch), updated_ts=?, "
            "    history = json_insert(history, '$[#]', "
            "        json_object('ts', ?, 'event', ?)) "
            "WHERE id=?",
            (status, branch, now, now, event, task_id),
        )
        conn.execute("COMMIT")
        return get(task_id)
    finally:
        conn.close()


def upsert(task: Dict[str, Any]) -> None:
    """Insert or replace a task from a full dict (used by the migrator)."""
    hist = task.get("history", [])
    if not isinstance(hist, str):
        hist = json.dumps(hist)
    vals = (
        task["id"],
        task.get("kind", "fix"),
        task.get("title", ""),
        task.get("detail", ""),
        task.get("base", "vps-dev"),
        int(task.get("priority", 0) or 0),
        task.get("status", QUEUED),
        task.get("agent"),
        int(task.get("reopens", 0) or 0),
        int(task.get("dispatch_attempts", 0) or 0),
        int(task.get("stuck_ticks", 0) or 0),
        float(task.get("created_ts", 0) or 0),
        float(task.get("updated_ts", 0) or 0),
        float(task.get("deadline_ts", 0) or 0),
        task.get("branch"),
        task.get("machine"),
        task.get("model"),
        task.get("assigned_ts"),
        task.get("log_path"),
        task.get("parent_id"),
        task.get("resolution"),
        task.get("substatus"),
        task.get("summary"),
        task.get("effort"),
        hist,
    )
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO tasks "
            "(id, kind, title, detail, base, priority, status, agent, "
            " reopens, dispatch_attempts, stuck_ticks, "
            " created_ts, updated_ts, deadline_ts, branch, machine, model, "
            " assigned_ts, log_path, parent_id, resolution, "
            " substatus, summary, effort, history) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            + ", ".join(f"{c}=excluded.{c}" for c in _COLUMNS if c != "id"),
            vals,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    # Tiny smoke CLI: `python3 -m orchestrator.taskdb init|list`
    import sys
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        for t in list():
            print(t["id"], t["status"], t["kind"], t.get("title", "")[:60])
    else:
        print("initialized", db_path())
