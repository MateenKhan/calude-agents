"""Bridge between the /remote chat and LIVE orchestrator agents (tmux).

Lets the dashboard (a) list the currently running agents with their current
task + signal state, and (b) inject a message straight into an agent's tmux
session and read back its recent pane output (ANSI-stripped).

Reuses the existing agent-manager helpers — no new deps:
  tmux_helper.list_sessions / session_exists / send_keys / capture_output
  orchestrator.signals.read_signal
  orchestrator.tasks.active_for_agent  (falls back to taskdb)
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import tmux_helper
from orchestrator import signals
from orchestrator.paths import main_repo_root, state_dir, normalize_agent_id

try:  # file-based task store (what active_for_agent reads)
    from orchestrator import tasks as _filetasks
except Exception:  # pragma: no cover
    _filetasks = None  # type: ignore

try:  # sqlite task store (what the API serves) — used as a fallback
    from orchestrator import taskdb as _taskdb
except Exception:  # pragma: no cover
    _taskdb = None  # type: ignore

# Strip CSI/OSC escape sequences and stray carriage returns from pane captures.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r")

_ACTIVE_STATUSES = {"assigned", "in_progress", "review"}


def strip_ansi(text: Optional[str]) -> str:
    return _ANSI_RE.sub("", text or "")


def _active_task(agent_id: str) -> Optional[Dict[str, Any]]:
    if _filetasks is not None:
        try:
            t = _filetasks.active_for_agent(agent_id)
            if t:
                return {"id": t.get("id"), "status": t.get("status"), "title": t.get("title", "")}
        except Exception:
            pass
    if _taskdb is not None:
        try:
            for t in _taskdb.list():
                if t.get("agent") == agent_id and t.get("status") in _ACTIVE_STATUSES:
                    return {"id": t.get("id"), "status": t.get("status"), "title": t.get("title", "")}
        except Exception:
            pass
    return None


def _labels_path() -> Path:
    return state_dir() / "agent_labels.json"


def load_labels() -> Dict[str, str]:
    try:
        return json.loads(_labels_path().read_text())
    except (OSError, ValueError):
        return {}


def set_label(agent_id: str, label: str) -> Dict[str, str]:
    """Store a DISPLAY label for an agent (never touches tmux/worktree/branch)."""
    aid = normalize_agent_id(agent_id)
    labels = load_labels()
    label = (label or "").strip()[:80]
    if label:
        labels[aid] = label
    else:
        labels.pop(aid, None)
    try:
        _labels_path().write_text(json.dumps(labels, indent=2))
    except OSError:
        pass
    return labels


# ── Per-agent model/effort OVERRIDE (manual, set from the UI) ──────────────────
# Wins over the task's brain-assigned model at LAUNCH time (agent_override ->
# task.model -> default). For CENTRAL agents this map is read directly by dispatch;
# for CLIENT agents the override is pushed to the worker via a relay 'set_model'
# command (the client keeps its own copy). Empty model+effort clears the override.
def _agent_models_path() -> Path:
    return state_dir() / "agent_models.json"


def load_agent_models() -> Dict[str, Dict[str, str]]:
    try:
        return json.loads(_agent_models_path().read_text())
    except (OSError, ValueError):
        return {}


def set_agent_model(agent_id: str, model: str = "", effort: str = "") -> Dict[str, Dict[str, str]]:
    """Store/clear a CENTRAL agent's model+effort override. Returns the full map."""
    aid = normalize_agent_id(agent_id)
    models = load_agent_models()
    model = (model or "").strip()
    effort = (effort or "").strip()
    if model or effort:
        models[aid] = {"model": model, "effort": effort}
    else:
        models.pop(aid, None)
    try:
        _agent_models_path().write_text(json.dumps(models, indent=2))
    except OSError:
        pass
    return models


def get_agent_model(agent_id: str) -> Optional[Dict[str, str]]:
    """The central agent's model/effort override, or None if it runs on the task's."""
    return load_agent_models().get(normalize_agent_id(agent_id))


# The coordinator itself, exposed as a first-class chat target (NOT a tmux
# session). Messages to it route to the claude -p responder with full-system
# context. Kept out of list_live_agents() so it never affects capacity counts.
ORCHESTRATOR_ENTRY: Dict[str, Any] = {
    "id": "orchestrator",
    "label": "Orchestrator (coordinator)",
    "kind": "coordinator",
    "state": "active",
    "task": None,
    "step": None,
    "signal_task_id": None,
}


def list_targets() -> List[Dict[str, Any]]:
    """Chat targets: the synthetic orchestrator first, then live tmux agents."""
    return [dict(ORCHESTRATOR_ENTRY)] + list_live_agents()


def list_live_agents() -> List[Dict[str, Any]]:
    """Live agents (tmux sessions) with their current task + signal state."""
    try:
        sessions = tmux_helper.list_sessions()
    except Exception:
        sessions = []
    labels = load_labels()
    models = load_agent_models()
    out: List[Dict[str, Any]] = []
    for aid in sessions:
        if aid == "main":
            continue
        sig = signals.read_signal(aid) or {}
        ov = models.get(aid) or {}
        out.append({
            "id": aid,
            "label": labels.get(aid),
            "task": _active_task(aid),
            "state": sig.get("state"),
            "step": sig.get("step"),
            "signal_task_id": sig.get("task_id"),
            "model": ov.get("model") or None,
            "effort": ov.get("effort") or None,
        })
    return out


def list_remote_agents() -> List[Dict[str, Any]]:
    """Agents running on OTHER machines (remote workers). Central can't see their
    tmux sessions, but the shared task DB is authoritative: every task a worker
    claims is stamped with its ``machine`` (=WORKER_ID) and ``agent``. We derive
    the remote fleet from the tasks currently in flight on non-central machines."""
    try:
        from orchestrator import tasks as T
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for t in T.list_tasks():
        if t.get("status") not in ("in_progress", "review"):
            continue
        machine = t.get("machine")
        if not machine or machine == "central":
            continue  # central agents are covered by list_live_agents()
        agent = t.get("agent") or machine
        key = (machine, agent)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "id": agent,
            "label": None,
            "machine": machine,
            "kind": "remote",
            # We can't read a remote agent's live signal; infer from task status.
            "state": "working" if t.get("status") == "in_progress" else t.get("status"),
            "task": {"id": t["id"], "title": (t.get("title") or "")[:80]},
            "step": None,
            "assigned_ts": t.get("assigned_ts"),
        })
    return out


def list_all_agents() -> List[Dict[str, Any]]:
    """Every agent across the fleet for the monitoring view: central's live tmux
    agents (machine='central') + remote worker agents (from the task DB). Not a
    chat-target list — remote agents can't be injected into from here."""
    central = list_live_agents()
    for a in central:
        a["machine"] = "central"
        a["kind"] = "local"
    return central + list_remote_agents()


# ---- capacity / lifecycle (spin + stop) --------------------------------------
def _agents_dir() -> Path:
    return main_repo_root() / "agents"


def capacity() -> Dict[str, Any]:
    """Resource snapshot used to gate spinning new agents."""
    from orchestrator.resources import read_pressure, GovernorConfig
    cfg = GovernorConfig()
    p = read_pressure(cfg)
    active = len(list_live_agents())
    maxa = cfg.resolved_max_active()
    return {
        "load_ratio": p.load_ratio,
        "mem_mb": p.mem_available_mb,
        "active": active,
        "max": maxa,
        "overloaded": bool(p.overloaded(cfg)),
        "at_cap": active >= maxa,
        "high_load_ratio": cfg.high_load_ratio,
        "min_mem_mb": cfg.min_mem_mb,
    }


_FIXER_BODY = (
    "# FIXER AGENT\n"
    "You are an autonomous fixer. A task will be injected. Do it fully in this "
    "worktree, then report status with the orchestrator CLI exactly as instructed "
    "in the task (use the absolute path given). Only signal `done` when the change "
    "is real and builds.\n"
)
_SCOUT_BODY = (
    "# SCOUT AGENT\n"
    "You are an autonomous scout. Discover and file real, verifiable bugs as tasks, "
    "then report status with the orchestrator CLI exactly as instructed.\n"
)


def _next_file_id(role: str) -> str:
    """Next EMP_* id — fixers in the 1xxx band, scouts in 2xxx."""
    lo, hi = (2000, 3000) if role in ("discover", "scout") else (1000, 2000)
    mx = lo
    for p in _agents_dir().glob("EMP_*.md"):
        m = re.match(r"EMP_(\d+)$", p.stem)
        if m:
            n = int(m.group(1))
            if lo <= n < hi:
                mx = max(mx, n)
    return f"EMP_{mx + 1}"


def _create_agent_config(role: str, name: Optional[str]) -> str:
    """Write a fresh EMP_*.md agent profile (launcher claude). Returns file_id."""
    file_id = _next_file_id(role)
    is_scout = role in ("discover", "scout")
    display = name or ("scout" if is_scout else "fixer")
    body = _SCOUT_BODY if is_scout else _FIXER_BODY
    front = (
        "---\n"
        f"name: {display}\n"
        "enabled: true\n"
        "working_directory: ${REPO_ROOT}\n"
        "launcher: claude\n"
        'launcher_args: ["--dangerously-skip-permissions"]\n'
        "priority: 10\n"
        "---\n"
    )
    path = _agents_dir() / f"{file_id}.md"
    path.write_text(front + body)
    return file_id


def spin_agent(name: Optional[str] = None, role: str = "fix") -> Dict[str, Any]:
    """Resource-gated spin: refuse when overloaded/at cap, else create + start."""
    cap = capacity()
    if cap["overloaded"] or cap["at_cap"]:
        return {"ok": False, "refused": True, **cap}
    file_id = _create_agent_config(role, name)
    aid = normalize_agent_id(file_id)  # EMP_1003 -> emp-1003
    from orchestrator import fleet
    res = fleet.start(aid)
    if name:
        set_label(aid, name)
    return {
        "ok": bool(res.get("session_up")),
        "refused": False,
        "agent": aid,
        "file_id": file_id,
        "session_up": bool(res.get("session_up")),
        "start": {k: res.get(k) for k in ("worktree", "branch", "session_up", "launch_code")},
        **capacity(),
    }


def stop_agent(agent_id: str, *, keep_worktree: bool = True) -> Dict[str, Any]:
    """Stop an agent (fleet.stop) to free capacity; keeps the worktree by default."""
    from orchestrator import fleet
    aid = normalize_agent_id(agent_id)
    res = fleet.stop(aid, keep_worktree=keep_worktree)
    # fleet.stop occasionally returns before the session is torn down — make the
    # kill deterministic with a direct tmux fallback so "Stop agent" is reliable.
    if tmux_helper.session_exists(aid):
        try:
            tmux_helper.stop_session(aid)
            time.sleep(0.5)
        except Exception:
            pass
    gone = not tmux_helper.session_exists(aid)
    return {"ok": gone, "agent": aid, "stopped": gone, **res}


def _task_counts() -> tuple:
    """(counts_by_status, total) — from taskdb, falling back to the file store."""
    rows: List[Dict[str, Any]] = []
    try:
        from orchestrator import taskdb
        rows = taskdb.list()
    except Exception:
        rows = []
    if not rows:
        try:
            from orchestrator import tasks as _ft
            rows = _ft.list_tasks()
        except Exception:
            rows = []
    counts: Dict[str, int] = {}
    for t in rows:
        s = t.get("status", "?")
        counts[s] = counts.get(s, 0) + 1
    return counts, len(rows)


def _tail_notifications(n: int) -> List[str]:
    p = state_dir() / "NOTIFICATIONS.md"
    try:
        txt = p.read_text(errors="replace")
    except OSError:
        return []
    return [l for l in txt.splitlines() if l.strip()][-n:]


def system_snapshot(max_notif_lines: int = 15) -> str:
    """Compact coordinator's-eye view: task counts, fleet, escalations, host."""
    import socket
    lines = ["SYSTEM SNAPSHOT (live, for the coordinator):"]

    counts, total = _task_counts()
    order = ["done", "in_progress", "queued", "review", "failed", "abandoned"]
    merged = {s: counts.get(s, 0) for s in order}
    for k, v in counts.items():
        if k not in merged:
            merged[k] = v
    lines.append("Tasks: " + " ".join(f"{k}={v}" for k, v in merged.items()) + f" total={total}")

    agents = list_live_agents()
    lines.append(f"Fleet agents running: {len(agents)}")
    for a in agents:
        t = a.get("task")
        lbl = a.get("label") or a["id"]
        if t:
            lines.append(f"  - {lbl} [{a.get('state') or '?'}] {t.get('id')}: {(t.get('title') or '')[:80]}")
        else:
            lines.append(f"  - {lbl} [{a.get('state') or 'idle'}] (no active task)")

    notif = _tail_notifications(max_notif_lines)
    if notif:
        lines.append(f"Recent escalations (NOTIFICATIONS.md, last {len(notif)}):")
        lines.extend(f"  {l}" for l in notif)

    try:
        load1 = f"{os.getloadavg()[0]:.2f}"
    except Exception:
        load1 = "?"
    mem = None
    try:
        from orchestrator.resources import mem_available_mb
        mem = mem_available_mb()
    except Exception:
        pass
    lines.append(f"Machine: host={socket.gethostname()} load1={load1} ncpu={os.cpu_count()} mem_avail={mem}MB")
    lines.append("Responder: claude -p (Claude Code CLI, Anthropic Claude model)")
    return "\n".join(lines)


def send_to_agent(agent_id: str, text: str, *,
                  capture_lines: int = 60, settle: float = 2.5) -> Dict[str, Any]:
    """Inject `text` into the agent's tmux session; return recent pane output.

    NOTE: this interrupts whatever the agent is doing — the caller should warn
    the operator. Returns {ok, output, error}. `output` is ANSI-stripped.
    """
    if not tmux_helper.session_exists(agent_id):
        return {"ok": False,
                "error": f"agent session '{agent_id}' not found (stopped or never started)",
                "output": ""}
    # A frozen agent (paused by the resource governor for load/RAM) cannot run,
    # so injected keys are never processed AND the send_keys Enter-confirmation
    # (which waits for the pane to change) fails with "failed to inject keys".
    # Thaw it first so the operator can always reach a live agent; the governor
    # re-evaluates on its next tick.
    thawed = False
    try:
        from orchestrator import resources as _res
        if _res.is_paused(agent_id):
            _res.resume_agent(agent_id)
            thawed = True
            time.sleep(0.6)  # let the process schedule + its TUI catch up
    except Exception:
        pass
    try:
        ok = tmux_helper.send_keys(agent_id, text, send_enter=True)
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": f"send_keys failed for '{agent_id}': {e}", "output": ""}
    if not ok:
        return {"ok": False, "error": f"failed to inject keys into '{agent_id}'", "output": ""}
    # Give the agent a moment to echo + begin responding, then snapshot the pane.
    time.sleep(max(0.0, settle))
    raw = tmux_helper.capture_output(agent_id, lines=capture_lines)
    if raw is None:
        return {"ok": False,
                "error": f"pane capture failed for '{agent_id}' (session ended after inject?)",
                "output": ""}
    out = strip_ansi(raw).rstrip()
    if not out:
        return {"ok": True, "output": "",
                "error": (f"injected OK but no pane output captured within {settle:g}s "
                          "(agent may be busy or its TUI produced no visible output)")}
    return {"ok": True, "output": out, "error": None}
