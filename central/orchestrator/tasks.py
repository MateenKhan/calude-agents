"""Task queue for autonomous dispatch — with hard caps so nothing loops forever.

A task is a bug/feature with enough detail for an agent to act on it. The
orchestrator dispatches queued tasks to agents, supervises them through the gate,
and drives EVERY task to a TERMINAL state (done / failed / abandoned). Caps:

  MAX_REOPENS          - gate REOPENs before we give up -> failed  (3-strike cutoff)
  MAX_DISPATCH_ATTEMPTS- (re)starts of an agent before giving up   -> failed
  MAX_STUCK_TICKS      - consecutive stuck/error ticks             -> failed
  TASK_DEADLINE_SECONDS- wall-clock budget per task                -> abandoned

These guarantee no task — and therefore no supervisor loop — is stuck forever.

Store: the SINGLE sqlite DB at ``state_dir()/'tasks.db'`` (the same file the API
and ``taskdb.py`` use) — one source of truth. This module keeps its exact public
API (create/get/save/update/list_tasks/pending/active_for_agent/is_terminal +
constants + ThinTaskError validation), but persists to sqlite via ``taskdb``
instead of per-task JSON files. The legacy JSON files under
``<repo>/.orchestrator/tasks/<id>.json`` are kept as a read-only BACKUP and are
migrated into sqlite on first use (idempotent, JSON-wins-only-if-newer).

CLI:
  python3 -m orchestrator.tasks create --title "..." --detail "..." [--base vps-dev] [--deadline 7200]
  python3 -m orchestrator.tasks list [--status queued]
  python3 -m orchestrator.tasks get <id>
  python3 -m orchestrator.tasks cancel <id>
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator import taskdb
from orchestrator.paths import ensure_state_dirs, state_dir

# ---- Caps (meaningful cutoffs; every task reaches a terminal state) ----------
MAX_REOPENS = 3
MAX_DISPATCH_ATTEMPTS = 3
MAX_STUCK_TICKS = 3
TASK_DEADLINE_SECONDS = 7200  # 2h wall-clock

# A fix-task must be a FULL spec, not a one-liner. Reject thin details + require
# the labelled sections a fixer needs to work without re-discovering the bug.
MIN_FIX_DETAIL = int(os.getenv("ORCH_MIN_FIX_DETAIL", "250"))
# Required content, matched as case-insensitive SUBSTRINGS so both the terse
# labels (REPRO/EXPECTED/…) and the plain-language template headings satisfy them:
#   REPRO   ⊂ "STEPS TO REPRODUCE"      EXPECTED ⊂ "WHAT SHOULD HAPPEN (EXPECTED)"
#   ACTUAL  ⊂ "WHAT ACTUALLY HAPPENS"   FILES    ⊂ "FILES TO OPEN"
#   VERIFY  ⊂ "HOW TO VERIFY THE FIX"
REQUIRED_FIX_SECTIONS = ("REPRO", "EXPECTED", "ACTUAL", "FILES", "VERIFY")
# Watermark: keep at least this many UNASSIGNED (queued) fix-tasks ready at all times.
MIN_FIX_BACKLOG = int(os.getenv("ORCH_MIN_FIX_BACKLOG", "10"))


# The canonical validator + exception now live in taskdb (the single DB choke
# point) so every write path — CLI, HTTP POST, client finder, scout — shares ONE
# content-aware rule and none can bypass it. Re-exported here for back-compat.
ThinTaskError = taskdb.ThinTaskError


def _validate_fix_detail(detail: str) -> None:
    """Back-compat shim → the canonical taskdb validator (fix-kind rules)."""
    taskdb.validate_new_task("", detail, "fix")

QUEUED, ASSIGNED, IN_PROGRESS, REVIEW = "queued", "assigned", "in_progress", "review"
DONE, FAILED, ABANDONED = "done", "failed", "abandoned"
TERMINAL = {DONE, FAILED, ABANDONED}
ACTIVE = {ASSIGNED, IN_PROGRESS, REVIEW}


def _tasks_dir() -> Path:
    """Directory of legacy per-task JSON files — now a read-only BACKUP.

    Kept so the JSON snapshots aren't lost; it is the migration source, never a
    write target. The live store is the sqlite DB (see ``taskdb``).
    """
    ensure_state_dirs()
    d = state_dir() / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---- One-time JSON->sqlite migration (idempotent, switchover-safe) -----------
_STORE_READY = False


def _migrate_json_backup() -> int:
    """Upsert the legacy JSON task backups into sqlite. Returns #tasks written.

    Idempotent + safe to re-run at any time: a JSON task is written ONLY when its
    id is missing from the DB, or its ``updated_ts`` is strictly newer than the
    DB copy. So it (a) syncs any divergence at switchover with JSON winning, (b)
    is a no-op on the second run (timestamps match), and (c) never clobbers state
    the live system wrote to the DB after switchover (those bump updated_ts to
    now, which is newer than the frozen JSON backup).
    """
    d = state_dir() / "tasks"
    if not d.exists():
        return 0
    existing = {t["id"]: float(t.get("updated_ts") or 0) for t in taskdb.list()}
    written = 0
    for p in sorted(d.glob("t*.json")):
        try:
            t = json.loads(p.read_text())
        except (ValueError, OSError):
            continue
        tid = t.get("id")
        if not tid:
            continue
        if tid in existing:
            try:
                if float(t.get("updated_ts") or 0) <= existing[tid]:
                    continue  # DB copy is same-or-newer -> keep it
            except (ValueError, TypeError):
                pass
        taskdb.upsert(t)
        written += 1
    return written


def _ensure_store() -> None:
    """Init the sqlite schema and run the JSON->sqlite migration once/process."""
    global _STORE_READY
    if _STORE_READY:
        return
    taskdb.init_db()
    _migrate_json_backup()
    _STORE_READY = True


def create(title: str, *, detail: str = "", base: str = "vps-dev",
           deadline_seconds: int = TASK_DEADLINE_SECONDS, priority: int = 0,
           kind: str = "fix", agent: Optional[str] = None,
           model: Optional[str] = None, parent_id: Optional[str] = None,
           now: Optional[float] = None) -> Dict[str, Any]:
    # Template enforcement (fix spec / feature brief / probe-title reject) now lives
    # in taskdb.create — the one choke point — so it can't be bypassed. It raises
    # ThinTaskError, which the CLI (_main) turns into a friendly REJECTED message.
    _ensure_store()
    # taskdb.create allocates the next sequential id (t0001…) atomically inside a
    # BEGIN IMMEDIATE txn, stamps created/updated/deadline, and seeds history —
    # identical to the old JSON path, but on the single sqlite store.
    return taskdb.create(
        title, detail=detail, base=base, deadline_seconds=deadline_seconds,
        priority=priority, kind=kind, agent=agent, model=model,
        parent_id=parent_id, now=now,
    )


def get(task_id: str) -> Optional[Dict[str, Any]]:
    _ensure_store()
    return taskdb.get(task_id)


def save(task: Dict[str, Any]) -> None:
    _ensure_store()
    taskdb.upsert(task)


def update(task_id: str, *, event: Optional[str] = None, now: Optional[float] = None,
           **fields: Any) -> Optional[Dict[str, Any]]:
    task = get(task_id)
    if task is None:
        return None
    task.update(fields)
    task["updated_ts"] = float(now if now is not None else time.time())
    if event:
        task.setdefault("history", []).append({"ts": task["updated_ts"], "event": event})
        task["history"] = task["history"][-50:]
    save(task)
    return task


def list_tasks(status: Optional[str] = None) -> List[Dict[str, Any]]:
    _ensure_store()
    out = taskdb.list(status=status)
    # Preserve the historical id-ascending order (old impl globbed sorted files).
    return sorted(out, key=lambda t: t["id"])


def pending(kinds: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    ts = [t for t in list_tasks(QUEUED)
          if kinds is None or t.get("kind", "fix") in kinds]
    return sorted(ts, key=lambda t: (-int(t.get("priority", 0)), t["id"]))


def active_for_agent(agent_id: str) -> Optional[Dict[str, Any]]:
    for t in list_tasks():
        if t.get("agent") == agent_id and t.get("status") in ACTIVE:
            return t
    return None


def is_terminal(task: Dict[str, Any]) -> bool:
    return task.get("status") in TERMINAL


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.tasks")
    sub = parser.add_subparsers(dest="cmd", required=True)
    pc = sub.add_parser("create")
    pc.add_argument("--title", required=True)
    pc.add_argument("--detail", default="")
    pc.add_argument("--base", default="vps-dev")
    pc.add_argument("--deadline", type=int, default=TASK_DEADLINE_SECONDS)
    pc.add_argument("--priority", type=int, default=0)
    pc.add_argument("--kind", default="fix", choices=["fix", "discover", "feature"])
    pc.add_argument("--agent", default=None)
    pc.add_argument("--parent-id", dest="parent_id", default=None,
                    help="parent feature task id (for planner-filed child tasks)")
    pl = sub.add_parser("list")
    pl.add_argument("--status", default=None)
    pg = sub.add_parser("get")
    pg.add_argument("id")
    px = sub.add_parser("cancel")
    px.add_argument("id")

    args = parser.parse_args(argv)
    if args.cmd == "create":
        try:
            print(json.dumps(create(args.title, detail=args.detail, base=args.base,
                                     deadline_seconds=args.deadline, priority=args.priority,
                                     kind=args.kind, agent=args.agent,
                                     parent_id=args.parent_id), indent=2))
        except ThinTaskError as exc:
            print(f"REJECTED: {exc}\nRe-run tasks create with a fuller --detail.")
            return 2
    elif args.cmd == "list":
        print(json.dumps([{k: t.get(k) for k in ("id", "title", "status", "substatus",
              "summary", "agent", "model", "effort", "reopens", "dispatch_attempts",
              "stuck_ticks")} for t in list_tasks(args.status)], indent=2))
    elif args.cmd == "get":
        print(json.dumps(get(args.id), indent=2))
    elif args.cmd == "cancel":
        t = update(args.id, status=ABANDONED, event="cancelled")
        print(json.dumps({"cancelled": bool(t), "id": args.id}))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
