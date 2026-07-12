"""Shared path/repo helpers for the orchestrator.

Makes the parent agent-manager `scripts/` dir importable so we can reuse
tmux_helper, agent_config, runtime_state, and repo_root without copying them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Optional

# scripts/ is the parent of this package; put it on sys.path so the existing
# agent-manager modules (tmux_helper, agent_config, ...) import cleanly.
_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


def scripts_dir() -> Path:
    return _SCRIPTS_DIR


def main_repo_root() -> Path:
    """Return the MAIN working tree root (never a linked worktree).

    `git worktree list --porcelain` lists the main worktree first, so we take
    that entry. Falls back to `--show-toplevel` if parsing fails.
    """
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            capture_output=True, text=True, cwd=str(_SCRIPTS_DIR),
        )
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                if line.startswith("worktree "):
                    return Path(line[len("worktree "):].strip())
    except Exception:
        pass

    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, cwd=str(_SCRIPTS_DIR),
    )
    if out.returncode == 0 and out.stdout.strip():
        return Path(out.stdout.strip())
    # Last resort: walk up until a .git is found.
    p = _SCRIPTS_DIR
    for cand in [p, *p.parents]:
        if (cand / ".git").exists():
            return cand
    return _SCRIPTS_DIR


def state_dir() -> Path:
    """Central orchestrator runtime state (signals, reviews, locks).

    Lives under the MAIN repo so every agent/worktree reads one shared copy.
    """
    d = main_repo_root() / ".orchestrator"
    return d


def ensure_state_dirs() -> Path:
    root = state_dir()
    for sub in ("", "signals", "reviews", "logs"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def agent_session_name(agent_id: str) -> str:
    """Match tmux_helper's convention: agent-<id> (lowercased)."""
    aid = str(agent_id).strip().lower()
    if aid == "main":
        return "main"
    return aid if aid.startswith("agent-") else f"agent-{aid}"


def normalize_agent_id(agent_id: str) -> str:
    """Bare agent id, matching the agent-manager convention (e.g. emp-0001).

    The agent-manager derives session ids as `file_id.lower().replace('_','-')`
    (so `EMP_0001` -> `emp-0001`, session `agent-emp-0001`). We must match that
    exactly, or worktree/signal/cgroup names and tmux lookups diverge.
    """
    aid = str(agent_id).strip().lower().replace("_", "-")
    if aid.startswith("agent-"):
        aid = aid[len("agent-"):]
    return aid
