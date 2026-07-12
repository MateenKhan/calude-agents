"""Autonomous dispatch — fire agents at queued tasks, supervise to terminal state.

`auto_tick` is one fully-autonomous pass (no human in the middle):
  1. resource governor (pause/resume by load/mem)               [resources.govern]
  2. dispatch queued tasks to free agents — RESOURCE-GATED:
        skip when the box is overloaded or the active cap is hit
  3. supervise each active task, enforcing hard CAPS so nothing loops forever:
        - deadline exceeded            -> abandoned + escalate + stop agent
        - state 'done'  -> gate.verify -> ACCEPT: merge to base, task done, stop
                                        REOPEN: reopens++, send reasons back;
                                                reopens >= MAX_REOPENS -> failed + escalate + stop
        - state stuck/error            -> stuck_ticks++; >= MAX_STUCK_TICKS -> failed + escalate + stop
        - healthy                      -> reset stuck streak

Every task reaches done / failed / abandoned; there is also a global
per-pass dispatch cap so the pass itself always terminates.

CLI (usually driven by `orchestrator.core auto`):
  python3 -m orchestrator.dispatch tick --agents emp-0001,emp-0002 [--max N] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import normalize_agent_id
from orchestrator import tasks as T
from orchestrator import signals as sig
from orchestrator import resources as res
from orchestrator.core import _notify, _launcher_for

MAX_DISPATCH_PER_PASS = 8  # global backstop so a single pass always terminates


def _cap(key: str, default: int) -> int:
    """Read a live task cap from the central settings store at use-time."""
    try:
        from orchestrator.config import cfg as _c
        return int(_c(key, default))
    except Exception:
        return default


def _free_agents(candidates: List[str]) -> List[str]:
    free = []
    for a in candidates:
        aid = normalize_agent_id(a)
        if T.active_for_agent(aid) is None:
            free.append(aid)
    return free


def _inject_task(agent_id: str, task: Dict[str, Any]) -> bool:
    """Hand the task (detail + rules) to the agent's session."""
    try:
        from tmux_helper import send_keys, session_exists
        from orchestrator.paths import scripts_dir
        aid = normalize_agent_id(agent_id)
        if not session_exists(aid):
            return False
        # Absolute path: the orchestrator lives in the main checkout, so agents in
        # worktrees (which may not contain it) can still signal.
        orch = str(scripts_dir() / "orchestrator.py")
        if task.get("kind") == "feature":
            # PLANNER mission: decompose the feature brief into child fix-tasks.
            msg = (
                f"FEATURE / DESIGN BRIEF [{task['id']}]: {task['title']}\n\n"
                f"{task.get('detail','')}\n\n"
                f"You are the PLANNER — do NOT implement this yourself. DECOMPOSE this feature "
                f"into 3-8 concrete, independent child sub-tasks. File EACH child as a fix-task:\n"
                f"  python3 {orch} tasks create --kind fix --parent-id {task['id']} "
                f"--title \"<sub-task title>\" --detail \"REPRO/CONTEXT: ... EXPECTED: ... "
                f"ACTUAL/NOW: ... FILES: ... VERIFY: ...\"\n"
                f"Each child --detail must be a full implementation + verification spec (what to build "
                f"and how to prove it works). Keep children small and buildable.\n"
                f"As you go: `python3 {orch} signal me --state working --step \"planning\" --task {task['id']}`.\n"
                f"When ALL children are filed, finish: `python3 {orch} signal me --state done "
                f"--step \"decomposed\" --task {task['id']}`. Load the cnc-forge-cad skill first."
            )
        else:
            msg = (
                f"NEW TASK [{task['id']}]: {task['title']}\n\n{task.get('detail','')}\n\n"
                f"Work in this worktree. Report status: `python3 {orch} signal me --state working "
                f"--step \"...\" --task {task['id']}`. If blocked: `--state stuck --needs-help \"...\"`.\n"
                f"HONEST DONE: only `--state done` when it truly builds/passes/does the task — a fresh "
                f"reviewer re-checks and REOPENs blunders. Load the cnc-forge-cad skill first."
            )
        return send_keys(aid, msg, send_enter=True)
    except Exception:
        return False


def dispatch_pending(candidates: List[str], cfg: res.GovernorConfig,
                     kinds: Optional[List[str]] = None, extra_busy: int = 0,
                     dry_run: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
    now = float(now if now is not None else time.time())
    actions: List[Dict[str, Any]] = []

    pressure = res.read_pressure(cfg)
    if pressure.overloaded(cfg):
        return [{"action": "dispatch_deferred", "reason": "resource_pressure",
                 "load_ratio": pressure.load_ratio, "mem_mb": pressure.mem_available_mb}]

    max_active = cfg.resolved_max_active()
    # extra_busy = agents busy in OTHER pools (keeps the active cap global).
    busy = extra_busy + sum(1 for a in candidates if T.active_for_agent(normalize_agent_id(a)) is not None)
    free = _free_agents(candidates)

    dispatched = 0
    for task in T.pending(kinds):
        if dispatched >= MAX_DISPATCH_PER_PASS or busy >= max_active or not free:
            break
        # Cap: too many start attempts already -> fail the task.
        if task.get("dispatch_attempts", 0) >= _cap("max_dispatch_attempts", 3):
            T.update(task["id"], status=T.FAILED, event="failed:max_dispatch_attempts",
                     resolution=(f"FAILED — could not start the agent after "
                                 f"{task.get('dispatch_attempts', 0)} attempts (the tmux/launcher "
                                 "start kept failing). No code was produced. Fix the agent's launcher "
                                 "config, then re-queue this task."), now=now)
            _notify("task_failed", task.get("agent") or "-",
                    f"task {task['id']} exceeded dispatch attempts", now)
            actions.append({"action": "task_failed", "task": task["id"], "reason": "max_dispatch_attempts"})
            continue

        agent = free.pop(0)
        actions.append({"action": "dispatch", "task": task["id"], "agent": agent, "dry_run": dry_run})
        if dry_run:
            busy += 1
            dispatched += 1
            continue

        from orchestrator.fleet import start
        from orchestrator.models import sanitize_worker_model
        from orchestrator.agents_bridge import get_agent_model
        # A manual per-agent override (set in the UI) WINS over the task's brain-
        # assigned model; else the task's. Workers run Sonnet/Haiku ONLY — the
        # guardrail coerces any Opus down to Sonnet so the single Opus stays the brain.
        _ov = get_agent_model(agent) or {}
        task_model = sanitize_worker_model(_ov.get("model") or task.get("model") or "")
        task_effort = _ov.get("effort") or task.get("effort") or "high"
        res_start = start(agent, base=task.get("base", "vps-dev"),
                          model=task_model, effort=task_effort)
        # Deadline clock starts NOW (at assignment), not at creation — a task
        # that waited in the queue still gets its full working window.
        # machine="central": this task was dispatched to a LOCAL agent on the
        # central box (remote workers stamp their own WORKER_ID instead).
        # assigned_ts = when the agent STARTED working (distinct from created_ts).
        T.update(task["id"], status=T.IN_PROGRESS, agent=agent, machine="central",
                 dispatch_attempts=task.get("dispatch_attempts", 0) + 1,
                 deadline_ts=now + _cap("task_deadline_seconds", 7200),
                 assigned_ts=now,
                 event=f"dispatched:{agent}", now=now)
        if res_start.get("session_up"):
            from orchestrator.logs import start_pane_log
            lp = start_pane_log(agent, task["id"])  # persist the agent's session to a per-task log
            # Also seed the full-command companion log; the tick loop refreshes it.
            # The pane log above only captures the collapsed TUI ("Ran N shell
            # commands"); cmdlog mirrors the session transcript's verbatim
            # command inputs + stdout/stderr into <task>-<agent>.commands.log.
            try:
                from orchestrator.cmdlog import mirror as _mirror_cmds
                _mirror_cmds(agent, task["id"])
            except Exception:
                pass
            log_name = Path(lp).name if lp else None
            if log_name:
                try:
                    T.update(task["id"], log_path=log_name, now=now)  # tasks.py writes taskdb
                except Exception:
                    pass
            _inject_task(agent, T.get(task["id"]))
            sig.write_signal(agent, state="working", step=f"task {task['id']}", now=now)
        else:
            # start failed; leave IN_PROGRESS with the incremented attempt — next pass retries
            # until MAX_DISPATCH_ATTEMPTS, then failed above.
            T.update(task["id"], status=T.QUEUED, agent=None, event="start_failed_requeued", now=now)
        busy += 1
        dispatched += 1

    return actions


def _spawn_handoff(agent_id: str, task_id: str, status: str,
                   resolution: str = "", reasons: Optional[List[str]] = None) -> None:
    """Kick off background handoff generation for a terminal task (best-effort).
    Runs BEFORE _stop_agent so the transcript is still fresh; claude -p happens
    on a daemon thread so the supervisor tick never blocks."""
    try:
        from orchestrator.cmdlog import spawn_handoff
        spawn_handoff(normalize_agent_id(agent_id), task_id, status, resolution, reasons)
    except Exception:
        pass


def _stop_agent(agent_id: str) -> None:
    aid = normalize_agent_id(agent_id)
    try:
        from orchestrator.fleet import stop
        stop(aid, keep_worktree=True)  # keep worktree for inspection
    except Exception:
        pass
    # Belt-and-suspenders: ensure the session is really gone even if the agent
    # has no resolvable config (main.py stop can't find it otherwise).
    try:
        from tmux_helper import stop_session, session_exists
        if session_exists(aid):
            stop_session(aid)
    except Exception:
        pass


def supervise_tasks(cfg: res.GovernorConfig, model: Optional[str] = None,
                    dry_run: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
    now = float(now if now is not None else time.time())
    out: List[Dict[str, Any]] = []

    for task in T.list_tasks():
        if task.get("status") not in T.ACTIVE:
            continue
        tid = task["id"]
        agent = task.get("agent")
        if not agent:
            continue

        # Keep the READABLE command log fresh every tick — verbatim command
        # inputs + stdout/stderr rendered from the agent's live session
        # transcript. This is the log the /remote UI shows; the raw tmux pane log
        # only captures the collapsed TUI ("Ran N shell commands"). Without a
        # per-tick refresh the companion log froze at dispatch time (regression:
        # the mirror was only seeded once at dispatch, never refreshed here).
        # Runs BEFORE the pause/deadline checks so a frozen or timing-out agent
        # still has an up-to-date log. Cheap: skips when the transcript is
        # unchanged (mtime sidecar). Failures are recorded, never silently lost.
        try:
            from orchestrator.cmdlog import mirror as _mirror_cmds
            _mirror_cmds(agent, tid)
        except Exception:
            pass

        # Cap: wall-clock deadline.
        if now >= task.get("deadline_ts", now + 1):
            _mins = int(_cap("task_deadline_seconds", 7200) / 60)
            _res_txt = (f"ABANDONED — the agent ran past its {_mins}-minute working "
                        "deadline without reporting done (still working, or silently "
                        "stuck). The agent was stopped. Review its command log for how "
                        "far it got, then re-queue if the work is still wanted.")
            T.update(tid, status=T.ABANDONED, event="abandoned:deadline",
                     resolution=_res_txt, now=now)
            _spawn_handoff(agent, tid, "abandoned", _res_txt)
            _notify("task_abandoned", agent, f"task {tid} hit its deadline", now)
            if not dry_run:
                _stop_agent(agent)
            out.append({"task": tid, "agent": agent, "action": "abandoned_deadline"})
            continue

        if res.is_paused(agent):
            out.append({"task": tid, "agent": agent, "action": "paused_skip"})
            continue

        eff = sig.effective_state(agent, launcher=_launcher_for(agent), now=now)
        st = eff.get("state")

        if st == "done" and task.get("kind") in ("discover", "feature"):
            # PRODUCERS (scouts + feature PLANNERS) file child fix-tasks; there is
            # no diff to gate/merge. Feature planners tag children with parent_id.
            if task.get("kind") == "feature":
                filed = [t for t in T.list_tasks() if t.get("parent_id") == tid]
                T.update(tid, status=T.DONE, event=f"decomposed:{len(filed)} children", now=now)
                _notify("feature_decomposed", agent,
                        f"feature {tid} planned; filed {len(filed)} child fix task(s)", now)
                action = "feature_decomposed"
            else:
                filed = [t for t in T.list_tasks()
                         if t.get("kind", "fix") == "fix" and t.get("created_ts", 0) >= task.get("created_ts", 0)]
                T.update(tid, status=T.DONE, event=f"discover_done:filed={len(filed)}", now=now)
                _notify("scout_done", agent, f"scout {tid} completed; filed {len(filed)} fix task(s)", now)
                action = "scout_done"
            if not dry_run:
                _stop_agent(agent)
            out.append({"task": tid, "agent": agent, "action": action, "filed": len(filed)})
            continue

        if st == "done":
            from orchestrator.gate import verify
            # Per-task model override drives the gate reviewer too (fall back to
            # the pass-level default when the task doesn't pin a model).
            result = verify(agent, task=task.get("detail", "") or task.get("title", ""),
                            base=task.get("base", "vps-dev"), run_llm=True,
                            run_det_checks=True, model=task.get("model") or model)
            from orchestrator.logs import save_gate_result
            save_gate_result(tid, result)  # persist verdict+reasons per task
            if result["verdict"] == "ACCEPT":
                from orchestrator.merge import merge_agent_to_base, push_base
                base = task.get("base", "vps-dev")
                m = merge_agent_to_base(agent, base, task=task.get("title", ""))
                if m.get("merged"):
                    # Merge succeeded -> push to remote (authorized: merge+push after every fix).
                    push = {"pushed": None} if dry_run else push_base(base)
                    if push.get("pushed"):
                        T.update(tid, status=T.DONE, event=f"done:merged+pushed:{base}",
                                 resolution=(f"DONE — the fix passed the verification gate, was merged "
                                             f"into {base}, and pushed to the remote. Ready for your review."),
                                 now=now)
                        _notify("merged_pushed", agent, f"task {tid} merged + pushed to {base}", now)
                        out.append({"task": tid, "agent": agent, "action": "accepted_merged_pushed"})
                    elif push.get("pushed") is None:
                        T.update(tid, status=T.DONE, event="done:merged(dryrun)", now=now)
                        out.append({"task": tid, "agent": agent, "action": "accepted_merged"})
                    else:
                        T.update(tid, status=T.DONE, event=f"done:merged,push_failed", now=now)
                        _notify("push_failed", agent, f"task {tid} merged but PUSH FAILED: {push.get('reason')}", now)
                        out.append({"task": tid, "agent": agent, "action": "accepted_merged_pushfail"})
                else:
                    T.update(tid, status=T.REVIEW, event=f"merge_blocked:{m.get('reason')}", now=now)
                    _notify("merge_blocked", agent, f"task {tid}: {m.get('reason')}", now)
                    out.append({"task": tid, "agent": agent, "action": "accepted_merge_blocked"})
                if not dry_run:
                    _stop_agent(agent)
            else:
                reopens = task.get("reopens", 0) + 1
                if reopens >= _cap("max_reopens", 3):
                    _why = "; ".join(str(r) for r in (result.get("reasons") or [])[:3]) or "no reasons given"
                    _res_txt = (f"FAILED — the agent reported done {reopens}× but the "
                                f"verification gate REOPENED it every time (cutoff reached). "
                                f"Last gate objections: {_why}. The fix was NOT merged.")
                    T.update(tid, status=T.FAILED, reopens=reopens,
                             event=f"failed:max_reopens({reopens})",
                             resolution=_res_txt, now=now)
                    _spawn_handoff(agent, tid, "failed", _res_txt, result.get("reasons"))
                    _notify("task_failed", agent,
                            f"task {tid} REOPENed {reopens}x (cutoff); reasons: {result['reasons'][:2]}", now)
                    if not dry_run:
                        _stop_agent(agent)
                    out.append({"task": tid, "agent": agent, "action": "failed_max_reopens", "reopens": reopens})
                else:
                    T.update(tid, reopens=reopens, event=f"reopened({reopens})", now=now)
                    if not dry_run:
                        from orchestrator.core import _send_reopen
                        _send_reopen(agent, result["reasons"])
                        sig.write_signal(agent, state="working", step="reopened by gate", now=now)
                    out.append({"task": tid, "agent": agent, "action": "reopened", "reopens": reopens})

        elif st in ("stuck", "error"):
            stuck = task.get("stuck_ticks", 0) + 1
            if stuck >= _cap("max_stuck_ticks", 3):
                _blk = eff.get("needs_help") or eff.get("blocker") or f"agent reported '{st}' with no detail"
                _res_txt = (f"FAILED — the agent was {st} for {stuck} consecutive checks "
                            f"without progress (cutoff reached) and was stopped. Blocker: {_blk}.")
                T.update(tid, status=T.FAILED, stuck_ticks=stuck, event=f"failed:stuck({stuck})",
                         resolution=_res_txt, now=now)
                _spawn_handoff(agent, tid, "failed", _res_txt, [_blk])
                _notify("task_failed", agent,
                        f"task {tid} {st} for {stuck} ticks (cutoff): {eff.get('needs_help') or ''}", now)
                if not dry_run:
                    _stop_agent(agent)
                out.append({"task": tid, "agent": agent, "action": f"failed_stuck", "stuck_ticks": stuck})
            else:
                T.update(tid, stuck_ticks=stuck, event=f"{st}({stuck})", now=now)
                if eff.get("needs_help"):
                    _notify(st, agent, f"task {tid}: {eff.get('needs_help')}", now)
                out.append({"task": tid, "agent": agent, "action": f"observed_{st}", "stuck_ticks": stuck})
        else:
            if task.get("stuck_ticks"):
                T.update(tid, stuck_ticks=0, now=now)  # healthy tick resets the streak
            out.append({"task": tid, "agent": agent, "action": f"healthy_{st}"})

    return out


def supervise_remote(now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Central watchdog over tasks worked by REMOTE clients (the 'cron' over all
    remote in-progress tasks). Central can't read a remote agent's signal, so it
    watches the HEARTBEAT (updated_ts, bumped by the worker each tick) and ELAPSED
    (assigned_ts) and acts:
      • heartbeat gone (client stopped/died) → requeue the task for re-dispatch
      • running past the guidance window → relay a guidance message to the agent
      • past the hard deadline → relay a kill + mark abandoned
    """
    now = float(now if now is not None else time.time())
    from orchestrator import relay
    out: List[Dict[str, Any]] = []
    stale_s = _cap("remote_stale_seconds", 300)
    guide_s = _cap("remote_guidance_seconds", 1200)
    hard_s = _cap("remote_hard_deadline_seconds", 3600)
    for t in T.list_tasks():
        if t.get("status") != T.IN_PROGRESS:
            continue
        machine = t.get("machine")
        if not machine or machine == "central":
            continue
        tid = t["id"]
        local_agent = (t.get("agent") or "").split(":", 1)[-1]
        updated = float(t.get("updated_ts") or 0)
        assigned = float(t.get("assigned_ts") or updated or now)
        stale, elapsed = now - updated, now - assigned
        if stale > stale_s:
            T.update(tid, status=T.QUEUED, agent=None, machine=None,
                     event=f"remote_stale_requeued(stale={int(stale)}s)", now=now)
            _notify("remote_stale", machine,
                    f"task {tid} lost its {machine} heartbeat ({int(stale)}s) — client stopped? requeued", now)
            out.append({"task": tid, "action": "remote_stale_requeued", "machine": machine})
            continue
        if elapsed > hard_s:
            try:
                relay.enqueue(machine, "kill", {"agent": local_agent})
            except Exception:
                pass
            T.update(tid, status=T.ABANDONED, event=f"remote_hard_deadline({int(elapsed)}s)",
                     resolution=(f"ABANDONED — remote agent on {machine} ran {int(elapsed/60)} min "
                                 "(hard cap); central relayed a kill."), now=now)
            _notify("remote_deadline", machine, f"task {tid} hit the remote hard deadline; killed", now)
            out.append({"task": tid, "action": "remote_killed_deadline", "machine": machine})
            continue
        if elapsed > guide_s:
            # Guide at most once per guidance window (dedupe against recent relays).
            recent = relay.recent(machine, limit=12)
            already = any(c.get("kind") == "chat" and tid in str(c.get("payload"))
                          and (now - float(c.get("created_ts") or 0)) < guide_s for c in recent)
            if not already:
                mins = int(elapsed / 60)
                try:
                    relay.enqueue(machine, "chat", {"agent": local_agent, "text": (
                        f"[orchestrator] You've been on {tid} for {mins} min. If you're stuck or "
                        "can't run the app, STOP looping: signal done with a short summary of what "
                        "you tried and the blocker, or ask for help. If you're close, wrap up now.")})
                except Exception:
                    pass
                out.append({"task": tid, "action": "remote_guided", "machine": machine, "elapsed_min": mins})
    return out


def auto_tick(candidates: List[str], *, kinds: Optional[List[str]] = None,
              max_active: Optional[int] = None, model: Optional[str] = None,
              dry_run: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
    cfg = res.GovernorConfig(max_active=max_active)
    gov = res.govern(cfg, dry_run=dry_run)
    dispatched = dispatch_pending(candidates, cfg, kinds=kinds, dry_run=dry_run, now=now)
    supervised = supervise_tasks(cfg, model=model, dry_run=dry_run, now=now)
    return {
        "pressure": gov["pressure"],
        "governor_actions": gov["actions"],
        "dispatched": dispatched,
        "supervised": supervised,
        "open_tasks": len([t for t in T.list_tasks() if t.get("status") not in T.TERMINAL]),
    }


def reconcile_orphans(now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Self-healing startup step: any ACTIVE task whose agent session is gone
    (crash / OOM / reboot) is re-queued for re-dispatch (or failed at the cap).
    Run ONCE at loop startup — the persisted task queue survives restarts, so the
    orchestrator rebuilds the fleet from it."""
    now = float(now if now is not None else time.time())
    out: List[Dict[str, Any]] = []
    try:
        from tmux_helper import session_exists
    except Exception:
        return out
    for t in T.list_tasks():
        if t.get("status") not in T.ACTIVE:
            continue
        # REMOTE tasks live on another machine — their agent is never a local tmux
        # session, so orphan-by-session-check would wrongly requeue a HEALTHY one.
        # supervise_remote() owns them (heartbeat-based), so skip them here.
        if (t.get("machine") or "central") != "central":
            continue
        agent = t.get("agent")
        alive = False
        try:
            alive = bool(agent) and session_exists(normalize_agent_id(agent))
        except Exception:
            alive = False
        if alive:
            continue
        if t.get("dispatch_attempts", 0) >= _cap("max_dispatch_attempts", 3):
            T.update(t["id"], status=T.FAILED, event="failed:orphan_max_attempts",
                     resolution=("FAILED — the agent's session vanished (crash / OOM / reboot) and "
                                 "the task had already used up its start attempts, so it was not "
                                 "retried. Re-queue manually if still wanted."), now=now)
            _notify("orphan_failed", agent or "-", f"task {t['id']} orphaned past dispatch cap", now)
            out.append({"task": t["id"], "action": "orphan_failed"})
        else:
            T.update(t["id"], status=T.QUEUED, agent=None, event="requeued:orphan_recover", now=now)
            out.append({"task": t["id"], "action": "orphan_requeued"})
    return out


def ensure_backlog(min_fix: Optional[int] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Keep the backlog topped up: if fewer than min_fix UNASSIGNED (queued) fix-tasks
    exist, queue a discovery sweep to refill it — proactively, before it empties.
    Only counts `queued` fix-tasks (in-progress ones don't count toward the 10).
    Skips if a discovery is already active (one sweep at a time)."""
    if min_fix is None:
        from orchestrator.config import cfg as _cfg
        min_fix = int(_cfg("min_fix_backlog", getattr(T, "MIN_FIX_BACKLOG", 50)))
    now = float(now if now is not None else time.time())
    allt = T.list_tasks()
    queued_fix = [t for t in allt if t.get("kind", "fix") == "fix" and t.get("status") == "queued"]
    active_discover = [t for t in allt if t.get("kind") == "discover" and t.get("status") in ("queued", "in_progress")]
    if len(queued_fix) >= min_fix or active_discover:
        return None
    need = min_fix - len(queued_fix)
    try:
        mission = (Path(__file__).parent / "discovery_mission.md").read_text()
    except OSError:
        mission = (f"Find and file at least {need} FULLY-DETAILED fix-tasks (kind=fix, with "
                   f"REPRO/EXPECTED/ACTUAL/FILES/VERIFY) to refill the backlog to {min_fix}.")
    mission = (mission.replace("{MIN_BACKLOG}", str(min_fix))
                      .replace("{PENDING}", str(len(queued_fix)))
                      .replace("{NEED}", str(need)))
    t = T.create(f"Auto-discovery: refill fix backlog to {min_fix} (need {need})",
                 detail=mission, base="vps-dev", kind="discover", deadline_seconds=7200)
    _notify("backlog_low", "-", f"queued fix-tasks={len(queued_fix)} < {min_fix}; queued discovery {t['id']}", now)
    return t


def auto_tick_roles(scouts: List[str], fixers: List[str], *, max_active: Optional[int] = None,
                    model: Optional[str] = None, dry_run: bool = False,
                    now: Optional[float] = None) -> Dict[str, Any]:
    """One unified pass: route discover->scouts, fix->fixers, supervise ALL once
    (avoids the double-supervise loophole of running two separate loops)."""
    cfg = res.GovernorConfig(max_active=max_active)
    gov = res.govern(cfg, dry_run=dry_run)
    _now = time.time() if now is None else now
    # Resilience: heal the app if a scout flagged it (or it's down), and back off
    # dispatch if agents are hitting the Claude usage limit (auto-resumes later).
    if not dry_run:
        try:
            from orchestrator import resilience
            resilience.check_and_heal_app(_now)
            if resilience.scan_for_limit(_now):
                return {
                    "pressure": gov["pressure"], "governor_actions": gov["actions"],
                    "dispatched": [], "supervised": [], "paused": "claude_limit",
                    "paused_until": resilience.paused_until(_now),
                    "open_tasks": len([t for t in T.list_tasks() if t.get("status") not in T.TERMINAL]),
                }
        except Exception:
            pass  # resilience is best-effort — never break the tick
    # Keep the queue stocked: replenish BEFORE it empties (>=10 unassigned fix-tasks).
    if not dry_run:
        ensure_backlog(now=now)
    # Fixers FIRST — clear the known backlog before discovering MORE bugs.
    scout_busy = sum(1 for a in scouts if T.active_for_agent(normalize_agent_id(a)) is not None)
    d_fix = dispatch_pending(fixers, cfg, kinds=["fix"], extra_busy=scout_busy,
                             dry_run=dry_run, now=now) if fixers else []
    # Recompute fixer occupancy AFTER fix dispatch so the global cap stays correct
    # (stale counts previously let both pools exceed max_active).
    fixer_busy = sum(1 for a in fixers if T.active_for_agent(normalize_agent_id(a)) is not None)
    # Scouts also run FEATURE planners (producer path, no gate) — features must
    # NOT go to fixers. Features first so a design brief gets decomposed promptly.
    d_disc = dispatch_pending(scouts, cfg, kinds=["feature", "discover"], extra_busy=fixer_busy,
                              dry_run=dry_run, now=now) if scouts else []
    supervised = supervise_tasks(cfg, model=model, dry_run=dry_run, now=now)
    return {
        "pressure": gov["pressure"], "governor_actions": gov["actions"],
        "dispatched": d_fix + d_disc, "supervised": supervised,
        "open_tasks": len([t for t in T.list_tasks() if t.get("status") not in T.TERMINAL]),
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.dispatch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tick")
    p.add_argument("--agents", default="", help="comma-separated candidate agent ids")
    p.add_argument("--kinds", default="", help="comma-separated task kinds (fix,discover)")
    p.add_argument("--max", type=int, default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "tick":
        candidates = [a for a in args.agents.split(",") if a.strip()]
        kinds = [k for k in args.kinds.split(",") if k.strip()] or None
        print(json.dumps(auto_tick(candidates, kinds=kinds, max_active=args.max, model=args.model,
                                   dry_run=args.dry_run), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
