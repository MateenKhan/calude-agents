"""Resource governor — start/stop/resume agents by available system resources.

Reads real pressure (os.getloadavg + /proc/meminfo) and PAUSES the lowest-priority
agents when the box is overloaded, RESUMING them when pressure clears.

Pause uses the cgroup v2 FREEZER (cgroup.freeze), not SIGSTOP. SIGSTOP does not
work for tmux-hosted processes: the tmux server is their parent and auto-continues
stopped panes, so an external SIGSTOP never sticks. The cgroup freezer is a
kernel-level cgroup STATE (not a signal), so tmux cannot override it. Freezing is
lossless — the Claude/Codex CLI keeps its full in-memory session and continues
exactly where it left off on thaw. Strictly better than kill+restart (which loses
context). Freezing a cgroup also freezes every child the agent later spawns.

Stdlib-only: no psutil. Process tree is walked via /proc; freeze via /sys/fs/cgroup.

CLI:
  python3 -m orchestrator.resources pressure
  python3 -m orchestrator.resources subtree <agent>
  python3 -m orchestrator.resources pause <agent>
  python3 -m orchestrator.resources resume <agent>
  python3 -m orchestrator.resources paused
  python3 -m orchestrator.resources govern [--max N] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Set

from orchestrator.paths import normalize_agent_id


# ---------------------------------------------------------------------------
# Thresholds (hysteresis: separate pause/resume bands so we don't flap)
# ---------------------------------------------------------------------------
def _cfg(key, default):
    # Read the central settings store at USE time (instantiation) so UI edits
    # take effect live. Falls back to the hardcoded default if config is absent.
    try:
        from orchestrator.config import cfg as _c
        return _c(key, default)
    except Exception:
        return default


@dataclass
class GovernorConfig:
    # Tunables resolve via the central settings store (config.json > ORCH_* env >
    # default) at instantiation, which happens per governor tick — so edits are live.
    ncpu: int = os.cpu_count() or 4
    high_load_ratio: float = field(default_factory=lambda: float(_cfg("high_load_ratio", 1.8)))
    low_load_ratio: float = field(default_factory=lambda: float(_cfg("low_load_ratio", 1.4)))
    min_mem_mb: int = field(default_factory=lambda: int(_cfg("min_mem_mb", 2000)))
    ok_mem_mb: int = field(default_factory=lambda: int(os.getenv("ORCH_OK_MEM_MB", "3000")))
    max_active: Optional[int] = field(default_factory=lambda: int(_cfg("max_active", 3)))

    def resolved_max_active(self) -> int:
        if self.max_active is not None:
            return max(0, self.max_active)
        # Leave one core for the orchestrator + host.
        return max(1, self.ncpu - 1)


# ---------------------------------------------------------------------------
# System pressure
# ---------------------------------------------------------------------------
def mem_available_mb() -> Optional[int]:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb // 1024
    except (OSError, ValueError):
        return None
    return None


@dataclass
class Pressure:
    load1: float
    load5: float
    load15: float
    ncpu: int
    load_ratio: float
    mem_available_mb: Optional[int]

    def overloaded(self, cfg: GovernorConfig) -> bool:
        if self.load_ratio >= cfg.high_load_ratio:
            return True
        if self.mem_available_mb is not None and self.mem_available_mb < cfg.min_mem_mb:
            return True
        return False

    def relieved(self, cfg: GovernorConfig) -> bool:
        load_ok = self.load_ratio <= cfg.low_load_ratio
        mem_ok = self.mem_available_mb is None or self.mem_available_mb >= cfg.ok_mem_mb
        return load_ok and mem_ok


def read_pressure(cfg: Optional[GovernorConfig] = None) -> Pressure:
    cfg = cfg or GovernorConfig()
    try:
        l1, l5, l15 = os.getloadavg()
    except (OSError, AttributeError):
        l1 = l5 = l15 = 0.0
    ncpu = cfg.ncpu
    return Pressure(
        load1=round(l1, 2), load5=round(l5, 2), load15=round(l15, 2),
        ncpu=ncpu, load_ratio=round(l1 / ncpu, 3) if ncpu else 0.0,
        mem_available_mb=mem_available_mb(),
    )


# ---------------------------------------------------------------------------
# Process tree (via /proc) + pause/resume
# ---------------------------------------------------------------------------
def _ppid_of(pid: int) -> Optional[int]:
    """Parse ppid from /proc/<pid>/stat, robust to spaces/parens in comm."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
    except OSError:
        return None
    # comm is in parens and may contain spaces/parens; ppid is the field after
    # the final ')'.
    rparen = data.rfind(")")
    if rparen == -1:
        return None
    rest = data[rparen + 2:].split()
    # rest[0] = state, rest[1] = ppid
    if len(rest) < 2:
        return None
    try:
        return int(rest[1])
    except ValueError:
        return None


def _proc_state(pid: int) -> Optional[str]:
    """Single-char process state from /proc/<pid>/stat (R,S,D,T,Z,...)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
    except OSError:
        return None
    rparen = data.rfind(")")
    if rparen == -1:
        return None
    rest = data[rparen + 2:].split()
    return rest[0] if rest else None


def _all_pids() -> List[int]:
    pids = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            pids.append(int(name))
    return pids


def proc_subtree(root_pid: int) -> List[int]:
    """All pids in the subtree rooted at root_pid (inclusive), leaves first."""
    children: Dict[int, List[int]] = {}
    for pid in _all_pids():
        ppid = _ppid_of(pid)
        if ppid is not None:
            children.setdefault(ppid, []).append(pid)

    ordered: List[int] = []

    def walk(p: int) -> None:
        for c in children.get(p, []):
            walk(c)
        ordered.append(p)  # children before parent

    walk(root_pid)
    return ordered


def pane_pid(agent_id: str) -> Optional[int]:
    """The tmux pane's process (shell) pid for an agent, or None if not running."""
    try:
        from tmux_helper import _agent_pane_target  # reuse agent-manager
    except Exception:
        return None
    target = _agent_pane_target(normalize_agent_id(agent_id))
    if not target:
        return None
    out = subprocess.run(
        ["tmux", "display-message", "-p", "-t", target, "#{pane_pid}"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        return None
    txt = out.stdout.strip()
    return int(txt) if txt.isdigit() else None


# --- cgroup v2 freezer (the pause primitive tmux can't override) -----------
_CG_ROOT = Path("/sys/fs/cgroup")
_CG_BASE = _CG_ROOT / "orchestrator"


def cgroup_v2_available() -> bool:
    return (_CG_ROOT / "cgroup.controllers").exists() and (_CG_ROOT / "cgroup.procs").exists()


def _agent_cgroup(agent_id: str) -> Path:
    return _CG_BASE / f"agent-{normalize_agent_id(agent_id)}"


def _write_sys(path: Path, value: object) -> None:
    with open(path, "w") as f:
        f.write(str(value))


def ensure_agent_cgroup(agent_id: str) -> Optional[Path]:
    """Create the agent's leaf cgroup (and the orchestrator/ base). None if v2 absent."""
    if not cgroup_v2_available():
        return None
    cg = _agent_cgroup(agent_id)
    cg.mkdir(parents=True, exist_ok=True)
    return cg


def _move_subtree_into(cg: Path, root_pid: int) -> List[int]:
    """Move the whole current subtree into the cgroup. Future children inherit it."""
    moved: List[int] = []
    for pid in proc_subtree(root_pid):
        try:
            _write_sys(cg / "cgroup.procs", pid)
            moved.append(pid)
        except OSError:
            continue
    return moved


def pause_agent(agent_id: str) -> Dict[str, object]:
    """Freeze the agent via cgroup.freeze. Lossless — session preserved."""
    root = pane_pid(agent_id)
    if root is None:
        return {"ok": False, "reason": "not_running"}
    cg = ensure_agent_cgroup(agent_id)
    if cg is None:
        return {"ok": False, "reason": "cgroup_v2_unavailable"}
    moved = _move_subtree_into(cg, root)
    try:
        _write_sys(cg / "cgroup.freeze", 1)
    except OSError as exc:
        return {"ok": False, "reason": f"freeze_failed:{exc}", "moved": moved}
    return {"ok": True, "method": "cgroup_freeze", "cgroup": str(cg),
            "moved": moved, "root": root}


def resume_agent(agent_id: str) -> Dict[str, object]:
    """Thaw the agent via cgroup.freeze=0."""
    cg = _agent_cgroup(agent_id)
    if not cg.exists():
        return {"ok": True, "reason": "no_cgroup_nothing_to_resume"}
    try:
        _write_sys(cg / "cgroup.freeze", 0)
    except OSError as exc:
        return {"ok": False, "reason": f"thaw_failed:{exc}"}
    return {"ok": True, "method": "cgroup_thaw", "cgroup": str(cg)}


def is_paused(agent_id: str) -> bool:
    """True if the agent's cgroup is frozen."""
    fz = _agent_cgroup(agent_id) / "cgroup.freeze"
    if not fz.exists():
        return False
    try:
        return fz.read_text().strip() == "1"
    except OSError:
        return False


def reap_agent_cgroup(agent_id: str) -> bool:
    """Remove the agent's (empty) cgroup after the agent stops. Best-effort."""
    cg = _agent_cgroup(agent_id)
    if not cg.exists():
        return False
    try:
        _write_sys(cg / "cgroup.freeze", 0)  # never leave a frozen orphan
    except OSError:
        pass
    try:
        cg.rmdir()  # only succeeds when the cgroup has no member processes
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Governor decision
# ---------------------------------------------------------------------------
def running_agents() -> List[str]:
    try:
        from tmux_helper import list_sessions
        return [a for a in list_sessions() if a != "main"]
    except Exception:
        return []


def _priority(agent_id: str) -> int:
    """Higher = more important (keep running longer). Default 0."""
    try:
        from agent_config import resolve_agent
        cfg = resolve_agent(normalize_agent_id(agent_id)) or {}
        val = cfg.get("priority", 0)
        return int(val) if isinstance(val, (int, float, str)) and str(val).lstrip("-").isdigit() else 0
    except Exception:
        return 0


def govern(cfg: Optional[GovernorConfig] = None, dry_run: bool = False) -> Dict[str, object]:
    """One governor pass. Pause lowest-priority agents under pressure; resume
    highest-priority paused agents when relieved and under the active cap."""
    cfg = cfg or GovernorConfig()
    pressure = read_pressure(cfg)
    agents = running_agents()

    paused = [a for a in agents if is_paused(a)]
    active = [a for a in agents if a not in paused]
    max_active = cfg.resolved_max_active()

    actions: List[Dict[str, str]] = []

    # Sort: lowest priority first (paused first when shedding), highest first
    # (resumed first when relieving). Tie-break by id for determinism.
    active_by_prio = sorted(active, key=lambda a: (_priority(a), a))
    paused_by_prio = sorted(paused, key=lambda a: (-_priority(a), a))

    over_cap = len(active) - max_active
    # Never freeze the LAST running agent for load alone — only an over-cap forces
    # that. Otherwise a transient spike freezes everything and nothing progresses.
    if over_cap > 0:
        to_pause = over_cap
    elif pressure.overloaded(cfg) and len(active) > 1:
        to_pause = 1
    else:
        to_pause = 0
    shedding = to_pause > 0

    if shedding:
        for a in active_by_prio:
            if to_pause <= 0:
                break
            actions.append({"action": "pause", "agent": a, "priority": str(_priority(a))})
            if not dry_run:
                pause_agent(a)
            to_pause -= 1
    elif pressure.relieved(cfg):
        # Resume as long as we stay within the active cap.
        room = max_active - len(active)
        for a in paused_by_prio:
            if room <= 0:
                break
            actions.append({"action": "resume", "agent": a, "priority": str(_priority(a))})
            if not dry_run:
                resume_agent(a)
            room -= 1

    return {
        "pressure": asdict(pressure),
        "max_active": max_active,
        "active": active,
        "paused": paused,
        "shedding": shedding,
        "relieved": pressure.relieved(cfg),
        "dry_run": dry_run,
        "actions": actions,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.resources")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pressure")
    for name in ("subtree", "pause", "resume", "paused_check"):
        sp = sub.add_parser(name)
        sp.add_argument("agent")
    sub.add_parser("paused")
    p_gov = sub.add_parser("govern")
    p_gov.add_argument("--max", type=int, default=None)
    p_gov.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)

    if args.cmd == "pressure":
        print(json.dumps(asdict(read_pressure()), indent=2))
    elif args.cmd == "subtree":
        root = pane_pid(args.agent)
        print(json.dumps({"agent": args.agent, "pane_pid": root,
                          "subtree": proc_subtree(root) if root else []}, indent=2))
    elif args.cmd == "pause":
        print(json.dumps(pause_agent(args.agent), indent=2))
    elif args.cmd == "resume":
        print(json.dumps(resume_agent(args.agent), indent=2))
    elif args.cmd == "paused_check":
        print(json.dumps({"agent": args.agent, "paused": is_paused(args.agent)}))
    elif args.cmd == "paused":
        print(json.dumps([a for a in running_agents() if is_paused(a)]))
    elif args.cmd == "govern":
        cfg = GovernorConfig(max_active=args.max)
        print(json.dumps(govern(cfg, dry_run=args.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
