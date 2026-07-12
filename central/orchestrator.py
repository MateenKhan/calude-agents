#!/usr/bin/env python3
"""Top-level orchestrator entry point.

Routes to the orchestrator subsystems and resolves the agent-facing `me` alias
so an agent can report its own status without knowing its id:

  python3 orchestrator.py signal me --state working --step "extruding front face"
  python3 orchestrator.py signal me --state stuck --needs-help "extrude dir wrong"
  python3 orchestrator.py signal me --state done --task 123

Groups (each forwards to the matching orchestrator.<group> CLI):
  worktree | signals | resources | gate | core | fleet | learn
Convenience:
  signal ...  ==  signals set ...
  me          ->  resolved from $AGENT_ID or the current tmux session name
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

GROUPS = {"worktree", "signals", "resources", "gate", "core", "fleet", "learn", "tasks", "dispatch"}


def resolve_me(token: str) -> str:
    if token != "me":
        return token
    env = os.environ.get("AGENT_ID")
    if env:
        return env
    try:
        r = subprocess.run(["tmux", "display-message", "-p", "#S"], capture_output=True, text=True)
        s = r.stdout.strip()
        if s:
            return s[len("agent-"):] if s.startswith("agent-") else s
    except Exception:
        pass
    return token


def _dispatch(group: str, rest: list) -> int:
    rest = [resolve_me(a) for a in rest]
    mod = __import__(f"orchestrator.{group}", fromlist=["_main"])
    return mod._main(rest)


def main(argv: list) -> int:
    if not argv:
        print(__doc__)
        return 2
    group = argv[0]
    rest = argv[1:]
    if group == "signal":  # alias: signal <agent> ... -> signals set <agent> ...
        return _dispatch("signals", ["set", *rest])
    if group == "app-broken":  # a scout wakes the orchestrator to fix the dev server
        from orchestrator import resilience
        detail = " ".join(rest).strip() or "app reported broken by an agent"
        resilience.report_app_broken(detail)
        print("app-broken reported — the orchestrator will restart the dev server on its next tick.")
        return 0
    if group in GROUPS:
        return _dispatch(group, rest)
    print(f"unknown group '{group}'. one of: signal, {', '.join(sorted(GROUPS))}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
