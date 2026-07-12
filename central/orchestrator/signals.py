"""Structured agent <-> orchestrator signalling.

Agents write a small JSON status file instead of the orchestrator scraping the
tmux pane with regex. This is the reliable channel for "I'm working on X",
"I'm stuck", "I need help", "I'm done".

  signal file : <repo>/.orchestrator/signals/<agent_id>.json

The orchestrator reads the structured signal FIRST; if it is missing or stale it
falls back to the tmux runtime-state scrape (runtime_state via tmux_helper).

Agent-facing one-liner (put in the agent's role prompt):
  python3 <scripts>/orchestrator.py signal me --state working --step "extruding front face"
  python3 <scripts>/orchestrator.py signal me --state stuck --needs-help "extrude direction is wrong, tried X and Y"
  python3 <scripts>/orchestrator.py signal me --state done --task 123

CLI:
  python3 -m orchestrator.signals set <agent> [--state ...] [--step ...] [--needs-help ...] [--blocker ...] [--task ...]
  python3 -m orchestrator.signals get <agent>
  python3 -m orchestrator.signals effective <agent>   # merged signal + tmux fallback
  python3 -m orchestrator.signals list
  python3 -m orchestrator.signals clear <agent>
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir, normalize_agent_id

# Controlled vocabulary agents may report. Kept aligned with runtime_state where
# it overlaps (idle/busy/blocked/stuck/error) plus lifecycle states.
AGENT_STATES = {
    "starting",   # booting / loading its prompt
    "working",    # actively executing a task
    "waiting",    # waiting on the orchestrator / a dependency
    "stuck",      # cannot proceed, wants help
    "blocked",    # blocked by approval / external
    "done",       # claims task complete (subject to verification gate)
    "error",      # hit an error it couldn't recover
    "idle",       # no task assigned
}

# A signal older than this (seconds) is considered stale; orchestrator falls
# back to the tmux runtime-state scrape.
DEFAULT_STALE_AFTER = 150.0


def _signal_path(agent_id: str) -> Path:
    ensure_state_dirs()
    return state_dir() / "signals" / f"{normalize_agent_id(agent_id)}.json"


def _atomic_write(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # atomic on POSIX
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def write_signal(
    agent_id: str,
    *,
    state: Optional[str] = None,
    step: Optional[str] = None,
    needs_help: Optional[str] = None,
    blocker: Optional[str] = None,
    task_id: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Merge-update the agent's signal. Only provided fields change."""
    aid = normalize_agent_id(agent_id)
    path = _signal_path(aid)
    cur: Dict[str, Any] = {}
    if path.exists():
        try:
            cur = json.loads(path.read_text())
        except (ValueError, OSError):
            cur = {}

    cur["agent_id"] = aid
    if state is not None:
        st = state.strip().lower()
        cur["state"] = st if st in AGENT_STATES else "idle"
        cur["state_valid"] = st in AGENT_STATES
    if step is not None:
        cur["step"] = step
    if needs_help is not None:
        # Empty string clears the flag.
        cur["needs_help"] = needs_help or None
    if blocker is not None:
        cur["blocker"] = blocker or None
    if task_id is not None:
        cur["task_id"] = task_id or None
    if extra:
        cur.setdefault("extra", {}).update(extra)

    cur["ts"] = float(now if now is not None else time.time())
    _atomic_write(path, cur)

    # Event-driven "doorbell": the agent proactively rings the orchestrator on
    # actionable states so it reacts within seconds (primary path). The
    # orchestrator's periodic sweep is the FALLBACK for agents that die/hang
    # silently and cannot ring for themselves.
    st = (state or "").strip().lower()
    if st in {"done", "stuck", "blocked", "error"} or needs_help:
        try:
            ring_doorbell(aid, cur.get("state"), needs_help or blocker or "")
        except OSError:
            pass
    return cur


def _events_path() -> Path:
    ensure_state_dirs()
    return state_dir() / "events.jsonl"


def ring_doorbell(agent_id: str, kind: Optional[str], detail: str = "",
                  now: Optional[float] = None) -> None:
    """Append an event so a waiting orchestrator wakes immediately."""
    rec = {"ts": float(now if now is not None else time.time()),
           "agent": normalize_agent_id(agent_id), "kind": kind, "detail": detail}
    with open(_events_path(), "a") as f:
        f.write(json.dumps(rec) + "\n")


def doorbell_size() -> int:
    p = _events_path()
    try:
        return p.stat().st_size
    except OSError:
        return 0


def read_signal(agent_id: str) -> Optional[Dict[str, Any]]:
    path = _signal_path(agent_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (ValueError, OSError):
        return None


def clear_signal(agent_id: str) -> bool:
    path = _signal_path(agent_id)
    if path.exists():
        path.unlink()
        return True
    return False


def list_signals() -> List[Dict[str, Any]]:
    d = state_dir() / "signals"
    if not d.exists():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(d.glob("*.json")):
        try:
            out.append(json.loads(p.read_text()))
        except (ValueError, OSError):
            continue
    return out


def signal_age(sig: Dict[str, Any], now: Optional[float] = None) -> Optional[float]:
    ts = sig.get("ts")
    if not isinstance(ts, (int, float)):
        return None
    return max(0.0, float(now if now is not None else time.time()) - float(ts))


def effective_state(
    agent_id: str,
    *,
    launcher: str = "",
    stale_after: float = DEFAULT_STALE_AFTER,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Merge the structured signal with the tmux runtime-state fallback.

    Returns a dict:
      state        — best-known state
      source       — 'signal' | 'tmux' | 'none'
      needs_help   — carried from signal if present
      signal       — raw signal (or None)
      runtime      — tmux runtime_state payload (or None)
      stale        — True if the signal existed but was too old to trust
    """
    sig = read_signal(agent_id)
    age = signal_age(sig, now=now) if sig else None
    stale = bool(sig is not None and age is not None and age > stale_after)

    # Fresh, explicit signal wins.
    if sig is not None and not stale and sig.get("state"):
        return {
            "agent_id": normalize_agent_id(agent_id),
            "state": sig.get("state"),
            "source": "signal",
            "age": age,
            "needs_help": sig.get("needs_help"),
            "blocker": sig.get("blocker"),
            "step": sig.get("step"),
            "task_id": sig.get("task_id"),
            "signal": sig,
            "runtime": None,
            "stale": False,
        }

    # Fall back to tmux runtime-state scrape.
    runtime: Optional[Dict[str, Any]] = None
    try:
        from tmux_helper import get_agent_runtime_state  # reuse agent-manager
        runtime = get_agent_runtime_state(normalize_agent_id(agent_id), launcher=launcher)
    except Exception as exc:  # noqa: BLE001 - defensive: never crash the loop
        runtime = {"state": "unknown", "reason": f"tmux_probe_failed:{exc}"}

    return {
        "agent_id": normalize_agent_id(agent_id),
        "state": (runtime or {}).get("state", "unknown"),
        "source": "tmux" if runtime else "none",
        "age": age,
        "needs_help": sig.get("needs_help") if sig else None,
        "blocker": sig.get("blocker") if sig else None,
        "step": sig.get("step") if sig else None,
        "task_id": sig.get("task_id") if sig else None,
        "signal": sig,
        "runtime": runtime,
        "stale": stale,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.signals")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_set = sub.add_parser("set")
    p_set.add_argument("agent")
    p_set.add_argument("--state")
    p_set.add_argument("--step")
    p_set.add_argument("--needs-help", dest="needs_help")
    p_set.add_argument("--blocker")
    p_set.add_argument("--task", dest="task_id")

    for name in ("get", "clear"):
        sp = sub.add_parser(name)
        sp.add_argument("agent")

    p_eff = sub.add_parser("effective")
    p_eff.add_argument("agent")
    p_eff.add_argument("--launcher", default="")

    sub.add_parser("list")

    args = parser.parse_args(argv)

    if args.cmd == "set":
        sig = write_signal(
            args.agent, state=args.state, step=args.step,
            needs_help=args.needs_help, blocker=args.blocker, task_id=args.task_id,
        )
        print(json.dumps(sig, indent=2))
    elif args.cmd == "get":
        print(json.dumps(read_signal(args.agent), indent=2))
    elif args.cmd == "clear":
        print(json.dumps({"cleared": clear_signal(args.agent)}))
    elif args.cmd == "effective":
        print(json.dumps(effective_state(args.agent, launcher=args.launcher), indent=2))
    elif args.cmd == "list":
        print(json.dumps(list_signals(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
