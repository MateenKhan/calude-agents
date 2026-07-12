"""Persistent per-task logging so failures are diagnosable after the fact.

- start_pane_log(): pipe an agent's tmux pane output to
  .orchestrator/logs/<task>-<agent>.log for the life of the task.
- save_gate_result(): persist the gate verdict + reasons per task.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from orchestrator.paths import state_dir, ensure_state_dirs, normalize_agent_id


def _log_dir() -> Path:
    ensure_state_dirs()
    d = state_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def task_log_path(task_id: str, agent_id: str) -> Path:
    return _log_dir() / f"{task_id}-{normalize_agent_id(agent_id)}.log"


def start_pane_log(agent_id: str, task_id: str) -> Optional[str]:
    """Continuously capture the agent's pane to a per-task log file."""
    try:
        from tmux_helper import _agent_pane_target
        target = _agent_pane_target(normalize_agent_id(agent_id))
        if not target:
            return None
        path = task_log_path(task_id, agent_id)
        with open(path, "a") as f:
            f.write(f"\n===== task {task_id} / agent {normalize_agent_id(agent_id)} =====\n")
        # -o: only start a pipe if one isn't already open (idempotent per dispatch).
        subprocess.run(["tmux", "pipe-pane", "-o", "-t", target, f"cat >> {path}"],
                       capture_output=True)
        return str(path)
    except Exception:
        return None


def save_gate_result(task_id: str, result: Dict[str, Any]) -> Optional[str]:
    """Persist the gate's verdict + reasons + check results for a task."""
    p = _log_dir() / f"{task_id}-gate.json"
    try:
        slim = {k: result.get(k) for k in ("verdict", "reasons", "checks", "llm")}
        with open(p, "w") as f:
            json.dump(slim, f, indent=2)
        return str(p)
    except OSError:
        return None
