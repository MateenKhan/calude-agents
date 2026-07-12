"""Heuristic classifier for failed/abandoned tasks — derive a granular ``substatus``
and a short ``summary`` from each task's terminal event + its shipped log, so the
queue shows WHY a task is stuck without opening logs.

Fast + free (no LLM): maps the abandonment event and a scan of the agent's log tail
to a controlled substatus. Exposed as:
  - ``scan()``           — classify every failed/abandoned task missing a substatus
  - CLI  ``python3 -m orchestrator.classify [--all]``
  - API  ``POST /tasks/scan-failed`` (see api.py) → the /remote "Scan failed" button
"""
from __future__ import annotations

import glob
import os
import re
from typing import Any, Dict, Optional, Tuple

from orchestrator import taskdb

_LIMIT_RE = re.compile(
    r"hit your (weekly|session|usage) limit|usage limit reached|"
    r"/usage-credits|your limit will reset|rate_limit_error|resets? .{0,20}\(", re.I)


def _logs_dir() -> str:
    try:
        from orchestrator.logsvc import logs_dir
        return str(logs_dir())
    except Exception:
        from orchestrator.paths import state_dir
        return str(state_dir() / "logs")


def _log_tail(tid: str, n: int = 6000) -> str:
    """Newest log for this task (pane or shipped command log), tail only."""
    files = glob.glob(os.path.join(_logs_dir(), f"{tid}-*"))
    files = [f for f in files if f.endswith(".log")]
    if not files:
        return ""
    newest = max(files, key=lambda p: os.path.getmtime(p))
    try:
        return open(newest, errors="ignore").read()[-n:]
    except OSError:
        return ""


def classify_one(task: Dict[str, Any]) -> Tuple[str, str]:
    """Return (substatus, summary) for one failed/abandoned task."""
    h = task.get("history") or []
    ev = (h[-1].get("event") if h else "") or ""
    low = ev.lower()
    tail = _log_tail(task["id"])
    limit_in_log = bool(_LIMIT_RE.search(tail))

    if "exited 1" in low or (("limit" in low or "credit" in low) and limit_in_log):
        return "session_limit", ("Agent hit the Claude session/usage limit and could "
                                 f"not finish ({ev}). It resumes after the limit resets.")
    if "exited null" in low or "crash" in low or "oom" in low:
        return "agent_crashed", f"The agent process was killed/crashed ({ev})."
    if "branch failed" in low or "worktree" in low or "already used" in low:
        return "worktree_conflict", ("Git worktree/branch collision on the worker — a "
                                     f"stale worktree still held the branch ({ev}).")
    if "merge" in low and ("conflict" in low or "blocked" in low):
        return "merge_conflict", f"The fix couldn't be merged into base ({ev})."
    if "deadline" in low:
        if limit_in_log:
            return "session_limit", ("Ran to the working deadline while stalled on the "
                                     "Claude session limit — no real progress.")
        return "deadline_timeout", ("Ran past the working deadline without reporting "
                                    "done (still working, or silently stuck).")
    if "stuck" in low:
        return "stuck_loop", f"Exceeded the consecutive stuck-tick cutoff ({ev})."
    if "max_dispatch" in low or "orphan" in low:
        return "max_dispatch_attempts", f"Could not start/keep the agent alive ({ev})."
    if limit_in_log:
        return "session_limit", "The agent's log shows a Claude usage-limit banner."
    return "other", ev or "Abandoned/failed for an unclassified reason — see its log."


def scan(only_missing: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
    """Classify failed/abandoned tasks. only_missing=True skips ones already tagged.
    Returns a summary {scanned, by_substatus}."""
    from collections import Counter
    # Categories the heuristic CANNOT re-derive (need a human/LLM judgment) — never
    # overwrite them, even on a full re-scan.
    manual_only = {"test_task", "already_fixed", "no_real_target", "duplicate"}
    counts: Counter = Counter()
    scanned = 0
    for t in taskdb.list():
        if t.get("status") not in ("failed", "abandoned"):
            continue
        if only_missing and t.get("substatus"):
            continue
        if t.get("substatus") in manual_only:
            continue
        ss, summ = classify_one(t)
        taskdb.update(t["id"], substatus=ss, summary=summ,
                      event=f"scan:{ss}", now=now)
        counts[ss] += 1
        scanned += 1
    return {"scanned": scanned, "by_substatus": dict(counts)}


if __name__ == "__main__":
    import json
    import sys
    res = scan(only_missing="--all" not in sys.argv)
    print(json.dumps(res, indent=2))
