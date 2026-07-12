"""Supervisor loop — ties the subsystems together into an autonomous fleet.

One pass (`tick`) does, for every configured/running agent:
  1. Resource governor: pause/resume agents by load/mem/priority + active cap.
  2. Read effective state (structured signal first, tmux scrape fallback).
  3. React:
       - done   -> run the verification gate; ACCEPT (mark done) or REOPEN
                   (send reasons back to the agent, bump its reopen counter).
       - stuck / needs_help / blocked / error -> escalate (record + notify).
       - working/idle -> leave alone.
  4. Escalate to the human only on genuine trouble (stuck, repeated REOPEN,
     repeated errors) — full-auto otherwise.

State persists in <repo>/.orchestrator/state.json so counters survive restarts.

CLI:
  python3 -m orchestrator.core tick [--max N] [--base main] [--dry-run] [--no-gate]
  python3 -m orchestrator.core loop [--interval 30] [--max N] [--base main]
  python3 -m orchestrator.core escalations
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir, normalize_agent_id
from orchestrator import signals as sig
from orchestrator import resources as res

REOPEN_ESCALATE_AFTER = 2   # consecutive REOPENs before escalating to human
ERROR_ESCALATE_AFTER = 2    # consecutive error/stuck ticks before escalating


def _state_file() -> Path:
    ensure_state_dirs()
    return state_dir() / "state.json"


def load_state() -> Dict[str, Any]:
    p = _state_file()
    if p.exists():
        try:
            return json.loads(p.read_text())
        except (ValueError, OSError):
            pass
    return {"agents": {}, "escalations": []}


def save_state(st: Dict[str, Any]) -> None:
    _state_file().write_text(json.dumps(st, indent=2, sort_keys=True))


def _agent_rec(st: Dict[str, Any], agent_id: str) -> Dict[str, Any]:
    return st["agents"].setdefault(normalize_agent_id(agent_id), {
        "reopens": 0, "errors": 0, "last_verdict": None, "last_state": None,
    })


def _notify(kind: str, agent_id: str, detail: str, now: float) -> None:
    """Append a human-readable escalation to NOTIFICATIONS.md (tailable)."""
    try:
        import time as _t
        path = ensure_state_dirs() / "NOTIFICATIONS.md"
        stamp = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(now))
        line = f"- **[{stamp}] {kind}** — `{normalize_agent_id(agent_id)}`: {detail}\n"
        with open(path, "a") as f:
            f.write(line)
    except OSError:
        pass


def _escalate(st: Dict[str, Any], agent_id: str, kind: str, detail: str, now: float) -> Dict[str, Any]:
    ev = {"agent": normalize_agent_id(agent_id), "kind": kind, "detail": detail, "ts": now}
    st["escalations"].append(ev)
    st["escalations"] = st["escalations"][-200:]  # bound growth
    _notify(kind, agent_id, detail, now)
    return ev


def _launcher_for(agent_id: str) -> str:
    try:
        from agent_config import resolve_agent
        cfg = resolve_agent(normalize_agent_id(agent_id)) or {}
        return str(cfg.get("launcher", "") or "")
    except Exception:
        return ""


def _send_reopen(agent_id: str, reasons: List[str]) -> bool:
    """Send REOPEN reasons back into the agent's session (the talk-back channel)."""
    try:
        from tmux_helper import send_keys, session_exists
        aid = normalize_agent_id(agent_id)
        if not session_exists(aid):
            return False
        msg = ("Your task was REOPENED by the verification gate. Fix these before "
               "reporting done again:\n- " + "\n- ".join(reasons[:8]))
        return send_keys(aid, msg, send_enter=True)
    except Exception:
        return False


def tick(*, max_active: Optional[int] = None, base: str = "vps-dev",
         dry_run: bool = False, run_gate: bool = True, model: Optional[str] = None,
         now: Optional[float] = None) -> Dict[str, Any]:
    now = float(now if now is not None else time.time())
    st = load_state()

    # 1) Resource governor pass.
    gov = res.govern(res.GovernorConfig(max_active=max_active), dry_run=dry_run)

    agents = res.running_agents()
    per_agent: List[Dict[str, Any]] = []

    for aid in agents:
        rec = _agent_rec(st, aid)
        eff = sig.effective_state(aid, launcher=_launcher_for(aid), now=now)
        state = eff.get("state")
        rec["last_state"] = state
        action = "none"
        detail: Dict[str, Any] = {"state": state, "source": eff.get("source")}

        # Refresh the full-command companion log from the agent's live session
        # transcript (verbatim command inputs + stdout/stderr). Cheap: skips the
        # rewrite when the transcript hasn't changed since last tick.
        try:
            from orchestrator.tasks import active_for_agent
            from orchestrator.cmdlog import mirror as _mirror_cmds
            _cur = active_for_agent(aid)
            if _cur and _cur.get("id"):
                _mirror_cmds(aid, _cur["id"])
        except Exception:
            pass

        # Don't act on a frozen agent (it's paused for resources, not stuck).
        if res.is_paused(aid):
            action = "paused_skip"
            per_agent.append({"agent": aid, "action": action, **detail})
            continue

        if state == "done":
            sigobj = eff.get("signal") or {}
            task_desc = (sigobj.get("task_desc")
                         or (sigobj.get("extra") or {}).get("task_desc", "") or "")
            if not run_gate:
                action = "done_gate_skipped"
            else:
                from orchestrator.gate import verify
                result = verify(aid, task=task_desc, base=base,
                                run_llm=True, run_det_checks=True, model=model)
                rec["last_verdict"] = result["verdict"]
                detail["verdict"] = result["verdict"]
                detail["reasons"] = result["reasons"]
                if result["verdict"] == "ACCEPT":
                    rec["reopens"] = 0
                    action = "accepted"
                    if not dry_run:
                        from orchestrator.merge import merge_agent_to_base
                        m = merge_agent_to_base(aid, base, task=task_desc)
                        detail["merge"] = {k: m.get(k) for k in ("merged", "already", "reason", "merge_commit")}
                        if m.get("merged"):
                            action = "accepted_merged"
                            sig.write_signal(aid, state="idle", step=f"accepted+merged into {base}", now=now)
                        else:
                            action = "accepted_merge_blocked"
                            detail["escalated"] = _escalate(
                                st, aid, f"merge_{m.get('reason', 'failed')}",
                                f"ACCEPTed but auto-merge into {base} blocked: {m.get('reason')}", now)
                            sig.write_signal(aid, state="idle", step="accepted; merge needs attention", now=now)
                else:
                    rec["reopens"] += 1
                    action = "reopened"
                    if not dry_run:
                        _send_reopen(aid, result["reasons"])
                        sig.write_signal(aid, state="working", step="reopened by gate", now=now)
                    if rec["reopens"] >= REOPEN_ESCALATE_AFTER:
                        detail["escalated"] = _escalate(
                            st, aid, "repeated_reopen",
                            f"{rec['reopens']} consecutive REOPENs; reasons: {result['reasons'][:3]}", now)

        elif state in ("stuck", "error"):
            rec["errors"] += 1
            action = f"observed_{state}"
            if rec["errors"] >= ERROR_ESCALATE_AFTER or eff.get("needs_help"):
                detail["escalated"] = _escalate(
                    st, aid, state, eff.get("needs_help") or eff.get("blocker") or f"{state} for {rec['errors']} ticks", now)
                action = f"escalated_{state}"
        elif state == "blocked":
            action = "observed_blocked"
            detail["escalated"] = _escalate(st, aid, "blocked", eff.get("blocker") or "blocked", now)
        else:
            rec["errors"] = 0  # healthy tick resets error streak
            action = f"healthy_{state}"

        per_agent.append({"agent": aid, "action": action, **detail})

    st["last_tick"] = now
    if not dry_run:
        save_state(st)

    new_escalations = [e for e in st["escalations"] if e["ts"] == now]
    return {
        "ts": now,
        "governor": {"actions": gov["actions"], "pressure": gov["pressure"], "shedding": gov["shedding"]},
        "agents": per_agent,
        "new_escalations": new_escalations,
        "dry_run": dry_run,
    }


def _loop_interval(interval: float) -> float:
    # Resolved once at loop start (config.json > env > default); loop_interval is
    # a RESTART setting, so a change needs the service restarted to take effect.
    try:
        from orchestrator.config import cfg as _c
        return float(_c("loop_interval_seconds", interval))
    except Exception:
        return interval


def loop(*, interval: float = 30.0, **kwargs: Any) -> None:
    interval = _loop_interval(interval)
    print(f"[orchestrator] supervisor loop every {interval}s. Ctrl-C to stop.")
    while True:
        out = tick(**kwargs)
        acts = [a for a in out["agents"] if a["action"] not in ("healthy_idle", "healthy_working", "none")]
        gov = out["governor"]["actions"]
        stamp = time.strftime("%H:%M:%S")
        print(f"[{stamp}] agents={len(out['agents'])} gov={len(gov)} acted={len(acts)} "
              f"escalations={len(out['new_escalations'])}")
        for a in acts:
            print(f"    {a['agent']}: {a['action']} {a.get('verdict') or a.get('state') or ''}")
        for e in out["new_escalations"]:
            print(f"    !! ESCALATION [{e['kind']}] {e['agent']}: {e['detail']}")
        time.sleep(max(2.0, interval))


def auto_loop(candidates: List[str], *, interval: float = 30.0, **kwargs: Any) -> None:
    """Fully autonomous: dispatch queued tasks + supervise them to terminal state."""
    from orchestrator.dispatch import auto_tick
    from orchestrator.signals import doorbell_size
    interval = _loop_interval(interval)
    print(f"[orchestrator] AUTONOMOUS loop (event-driven, {interval}s fallback) over {candidates}. Ctrl-C to stop.")
    last_bell = doorbell_size()
    while True:
        out = auto_tick(candidates, **kwargs)
        stamp = time.strftime("%H:%M:%S")
        disp = [d for d in out["dispatched"] if d.get("action") == "dispatch"]
        acted = [s for s in out["supervised"] if not str(s.get("action", "")).startswith("healthy")]
        print(f"[{stamp}] open_tasks={out['open_tasks']} dispatched={len(disp)} acted={len(acted)} "
              f"load={out['pressure']['load_ratio']} mem={out['pressure']['mem_available_mb']}MB")
        for d in out["dispatched"]:
            if d.get("action") != "dispatch" and "deferred" in str(d.get("action", "")):
                print(f"    (dispatch deferred: {d.get('reason')})")
        for d in disp:
            print(f"    dispatch {d['task']} -> {d['agent']}")
        for s in acted:
            print(f"    {s.get('agent')} [{s.get('task')}]: {s.get('action')}")
        if out["open_tasks"] == 0 and not disp:
            print("    (no open tasks — idle)")
        # Event-driven wait: return as soon as an agent rings the doorbell,
        # else fall back to a full sweep after `interval` (catches silent deaths).
        deadline = time.time() + max(3.0, interval)
        while time.time() < deadline:
            cur = doorbell_size()
            if cur != last_bell:
                last_bell = cur
                print(f"    ~ doorbell: agent reported, reacting now")
                break
            time.sleep(2.0)


def run_loop(scouts: List[str], fixers: List[str], *, interval: float = 30.0,
             max_active: Optional[int] = None, model: Optional[str] = None) -> None:
    """Unified autonomous loop: reconcile orphans on startup, then route
    discover->scouts / fix->fixers and supervise everything (find→fix→verify→merge→push)."""
    from orchestrator.dispatch import auto_tick_roles, reconcile_orphans
    from orchestrator.signals import doorbell_size
    print(f"[orchestrator] RUN loop scouts={scouts} fixers={fixers} (event-driven, {interval}s fallback)")
    rec = reconcile_orphans()
    if rec:
        print(f"  startup reconcile (self-heal): {rec}")
    last_bell = doorbell_size()
    while True:
        # Central review-processor: pull worker branches marked status=review,
        # gate them, and merge/push (or reopen). Guarded so a failure here can
        # never kill the supervisor loop.
        try:
            from orchestrator.review import process_reviews
            rev = process_reviews(model=model)
            for r in rev:
                if r.get("action") not in (None, "skipped"):
                    print(f"    review {r.get('task')} [{r.get('branch')}]: "
                          f"{r.get('action')} {r.get('verdict') or ''}")
        except Exception as exc:
            print(f"    (review pass error, ignored: {exc})")
        # Remote watchdog ('cron' over ALL remote in-progress tasks): requeue
        # stale (dead-client) tasks, guide long-runners, kill past the hard cap.
        try:
            from orchestrator.dispatch import supervise_remote
            for r in supervise_remote():
                print(f"    remote {r.get('task')} [{r.get('machine')}]: {r.get('action')}"
                      f"{' ' + str(r.get('elapsed_min')) + 'min' if r.get('elapsed_min') else ''}")
        except Exception as exc:
            print(f"    (remote watchdog error, ignored: {exc})")
        out = auto_tick_roles(scouts, fixers, max_active=max_active, model=model)
        stamp = time.strftime("%H:%M:%S")
        disp = [d for d in out["dispatched"] if d.get("action") == "dispatch"]
        acted = [s for s in out["supervised"] if not str(s.get("action", "")).startswith("healthy")]
        print(f"[{stamp}] open={out['open_tasks']} disp={len(disp)} acted={len(acted)} "
              f"load={out['pressure']['load_ratio']} mem={out['pressure']['mem_available_mb']}MB")
        for d in out["dispatched"]:
            if "deferred" in str(d.get("action", "")):
                print(f"    (deferred: {d.get('reason')})")
        for d in disp:
            print(f"    dispatch {d['task']} -> {d['agent']}")
        for s in acted:
            print(f"    {s.get('agent')} [{s.get('task')}]: {s.get('action')}")
        deadline = time.time() + max(3.0, interval)
        while time.time() < deadline:
            cur = doorbell_size()
            if cur != last_bell:
                last_bell = cur
                print("    ~ doorbell: agent reported, reacting now")
                break
            time.sleep(2.0)


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.core")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run")
    p_run.add_argument("--scouts", default="", help="comma-separated scout agent ids")
    p_run.add_argument("--fixers", default="", help="comma-separated fixer agent ids")
    p_run.add_argument("--interval", type=float, default=30.0)
    p_run.add_argument("--max", type=int, default=None)
    p_run.add_argument("--model", default=None)

    p_tick = sub.add_parser("tick")
    p_tick.add_argument("--max", type=int, default=None)
    p_tick.add_argument("--base", default="vps-dev")
    p_tick.add_argument("--dry-run", action="store_true")
    p_tick.add_argument("--no-gate", action="store_true")
    p_tick.add_argument("--model", default=None)

    p_loop = sub.add_parser("loop")
    p_loop.add_argument("--interval", type=float, default=30.0)
    p_loop.add_argument("--max", type=int, default=None)
    p_loop.add_argument("--base", default="vps-dev")
    p_loop.add_argument("--no-gate", action="store_true")
    p_loop.add_argument("--model", default=None)

    p_auto = sub.add_parser("auto")
    p_auto.add_argument("--agents", default="", help="comma-separated candidate agent ids")
    p_auto.add_argument("--kinds", default="", help="comma-separated task kinds (fix,discover)")
    p_auto.add_argument("--interval", type=float, default=30.0)
    p_auto.add_argument("--max", type=int, default=None)
    p_auto.add_argument("--model", default=None)

    sub.add_parser("escalations")

    args = parser.parse_args(argv)

    if args.cmd == "run":
        scouts = [a for a in args.scouts.split(",") if a.strip()]
        fixers = [a for a in args.fixers.split(",") if a.strip()]
        run_loop(scouts, fixers, interval=args.interval, max_active=args.max, model=args.model)
    elif args.cmd == "auto":
        candidates = [a for a in args.agents.split(",") if a.strip()]
        kinds = [k for k in args.kinds.split(",") if k.strip()] or None
        auto_loop(candidates, interval=args.interval, kinds=kinds, max_active=args.max, model=args.model)
    elif args.cmd == "tick":
        print(json.dumps(tick(max_active=args.max, base=args.base, dry_run=args.dry_run,
                              run_gate=not args.no_gate, model=args.model), indent=2))
    elif args.cmd == "loop":
        loop(interval=args.interval, max_active=args.max, base=args.base,
             run_gate=not args.no_gate, model=args.model)
    elif args.cmd == "escalations":
        print(json.dumps(load_state().get("escalations", []), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
