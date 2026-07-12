"""Worker-side client — runs on the SECOND machine.

Loop: claim a fix-task from the central API -> spin a local fixer agent in a
worktree -> wait for it to signal done -> commit + PUSH its branch to the git
remote -> mark the task 'review' on central (with the branch). The CENTRAL
machine then pulls that branch, runs the verification gate, and merges/reopens.

The worker does NOT gate or merge — central stays the authority.

Env:
  ORCH_API_URL    e.g. http://10.0.5.1:8790     (central task API)
  ORCH_API_TOKEN  shared secret (X-Orch-Token)
  WORKER_ID       this worker's id, e.g. w2
  ORCH_REMOTE     git remote to push to (default: origin)
  WORKER_AGENTS   comma agent ids to spin (default: <WORKER_ID>-a)
  POLL_SECONDS    idle poll interval (default 15)

Run:  python3 -m orchestrator.worker
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
import urllib.error
from typing import Any, Dict, Optional

# Baked-in defaults so a client is TRULY clone-and-run — no env setup.
# The repo is PRIVATE, so the central API URL + token are committed here directly.
# Every value is still env-overridable (ORCH_API_URL / ORCH_API_TOKEN /
# ~/.orch_api_token) — use those after a token rotation rather than editing code.
DEFAULT_API = "http://YOUR_CENTRAL_HOST:8790"
# Baked-in token so a client is TRULY clone-and-run (the repo is private). An env
# var or ~/.orch_api_token still OVERRIDES this — use those after a token rotation
# instead of editing code.
DEFAULT_TOKEN = ""


def _load_token() -> str:
    t = os.environ.get("ORCH_API_TOKEN", "").strip()
    if t:
        return t
    for p in (os.path.expanduser("~/.orch_api_token"), "/root/.orch_api_token"):
        try:
            with open(p) as fh:
                v = fh.read().strip()
                if v:
                    return v
        except OSError:
            pass
    return DEFAULT_TOKEN if DEFAULT_TOKEN != "__ORCH_API_" + "TOKEN__" else ""


API = os.environ.get("ORCH_API_URL", DEFAULT_API).rstrip("/")
TOKEN = _load_token()
WORKER_ID = os.environ.get("WORKER_ID", "w2")
REMOTE = os.environ.get("ORCH_REMOTE", "origin")
POLL = int(os.environ.get("POLL_SECONDS", "15"))
# Agent POOL (concurrency ceiling). The worker runs as many of these AT ONCE as
# system resources allow (governed like central) — up to the pool size AND the
# resource-based max_active. Defaults to the two committed fixer configs; add
# more agent configs to the pool for higher concurrency.
AGENTS = [a.strip() for a in os.environ.get("WORKER_AGENTS", "emp-1001,emp-1002").split(",") if a.strip()]
# Self-refill: when the central fix-queue runs dry, the worker runs its OWN finder
# (a QA-scout agent) that hunts confirmed bugs and files them to CENTRAL over HTTP,
# so the queue refills without needing the central orchestrator loop to be alive.
FINDER_ENABLED = os.environ.get("WORKER_FINDER", "1") != "0"
FINDER_TIMEOUT = int(os.environ.get("WORKER_FINDER_TIMEOUT", "3600"))  # per-sweep cap
FINDER_TARGET = int(os.environ.get("WORKER_FINDER_TARGET", "5"))       # bugs per sweep
# UI-set per-agent model/effort overrides, delivered via the relay 'set_model'
# command (_poll_commands) and applied at launch — wins over the task's model.
AGENT_MODEL_OVERRIDES: Dict[str, Dict[str, str]] = {}


def _api(method: str, path: str, body: Optional[Dict[str, Any]] = None) -> tuple:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, method=method, data=data,
                                 headers={"X-Orch-Token": TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:  # network hiccup
        return 0, {"error": str(e)}


def claim() -> Optional[Dict[str, Any]]:
    st, t = _api("POST", "/tasks/claim", {"kind": "fix", "agent": WORKER_ID})
    return t if st == 200 and t else None


def _push_log(tid: str, agent: str, *, force: bool = False, status_header: str = "") -> None:
    """Mirror this agent's readable command log and PUSH it to central so it
    shows on /remote (central can't see this box's tmux/filesystem otherwise).
    A LIVE STATUS header (heartbeat + rolling summary) is prepended so opening the
    log shows current state first. The name is namespaced with WORKER_ID."""
    try:
        from orchestrator.cmdlog import mirror, commands_log_path
        from orchestrator.paths import normalize_agent_id
        mirror(agent, tid, force=force)
        p = commands_log_path(tid, agent)
        if not p.is_file():
            return
        content = p.read_text(errors="replace")[-400_000:]  # bound the payload
        if status_header:
            content = status_header + "\n\n" + content
        name = f"{tid}-{WORKER_ID}-{normalize_agent_id(agent)}.commands.log"
        _api("POST", f"/logs/{name}", {"content": content})
    except Exception:
        pass  # log-shipping must never break the worker


def _run_task(task: Dict[str, Any], agent: str) -> Dict[str, Any]:
    """Spin a local fixer agent, wait for done, push its branch."""
    tid = task["id"]
    base = task.get("base", "vps-dev")
    from orchestrator.fleet import start
    from orchestrator.worktree import worktree_path, reset_worktree_to_base, branch_name
    from orchestrator import signals as sig

    from orchestrator.models import sanitize_worker_model
    # A UI-set per-agent override (pushed via 'set_model') WINS over the task's model;
    # else the task's brain-assigned model. Sonnet/Haiku only (never Opus).
    _ov = AGENT_MODEL_OVERRIDES.get(agent, {})
    start(agent, base=base,
          model=sanitize_worker_model(_ov.get("model") or task.get("model") or ""),
          effort=_ov.get("effort") or task.get("effort") or "high")
    reset_worktree_to_base(agent, base)  # clean slate per task
    # inject the task into the agent (reuse the central injector)
    from orchestrator.dispatch import _inject_task
    _inject_task(agent, task)
    sig.write_signal(agent, state="working", step=f"worker task {tid}")

    # wait for the agent to signal done / stuck (bounded). Each tick, ship the
    # command log + a LIVE STATUS header (heartbeat + rolling LLM summary) to
    # central so /remote shows near-live progress AND central can supervise/guide.
    deadline = time.time() + int(os.environ.get("WORKER_TASK_TIMEOUT", "5400"))
    summary_every = int(os.environ.get("WORKER_SUMMARY_SECONDS", "180"))  # LLM summary cadence
    start_ts = time.time()
    last_summary_ts = 0.0
    summary = "(generating first summary…)"
    state = "working"
    while time.time() < deadline:
        s = sig.read_signal(agent) or {}
        state = s.get("state", "working")
        step = s.get("step", "") or ""
        elapsed_min = int((time.time() - start_ts) / 60)
        if time.time() - last_summary_ts >= summary_every:
            try:
                from orchestrator.cmdlog import generate_handoff
                summary = generate_handoff(agent, tid, "in-progress (live)",
                                           resolution="live progress snapshot", timeout=90)
            except Exception:
                pass
            last_summary_ts = time.time()
        header = (f"════ LIVE STATUS · {WORKER_ID}:{agent} · task {tid} ════\n"
                  f"elapsed: {elapsed_min} min · state: {state} · step: {step}\n"
                  f"── rolling summary ──\n{summary}")
        _push_log(tid, agent, status_header=header)
        # HEARTBEAT: bump the task on central so it knows this worker is alive.
        # If these stop arriving, central's watchdog requeues the task.
        _api("PATCH", f"/tasks/{tid}",
             {"agent": f"{WORKER_ID}:{agent}", "worker_step": (step or state)[:200]})
        if state in ("done", "stuck", "error"):
            break
        time.sleep(10)
    _push_log(tid, agent, force=True,
              status_header=f"════ FINAL · {WORKER_ID}:{agent} · task {tid} · state {state} ════")

    wt = worktree_path(agent)
    if state != "done":
        return {"status": "abandoned", "branch": None, "note": f"agent {state} / timeout"}

    # commit + push the agent's branch to the remote
    branch = branch_name(agent)
    push_branch = f"worker/{WORKER_ID}/{tid}"
    subprocess.run(["git", "-C", str(wt), "add", "-A"], capture_output=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-m", f"[{WORKER_ID}] {tid} {task.get('title','')[:60]}"], capture_output=True)
    # push current branch to a task-unique remote branch
    p = subprocess.run(["git", "-C", str(wt), "push", REMOTE, f"HEAD:refs/heads/{push_branch}", "-f"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return {"status": "review", "branch": None, "note": f"push failed: {p.stderr[-200:]}"}
    return {"status": "review", "branch": push_branch, "note": "pushed for central gate"}


def _poll_commands(active: Dict[str, Any], lock: Any) -> None:
    """Execute control commands central queued for this worker (spin/pause/kill/
    resume/chat) and report results back. Best-effort; never breaks the loop."""
    st, data = _api("GET", f"/workers/{WORKER_ID}/commands/pending")
    if st != 200 or not data:
        return
    for cmd in data.get("commands", []):
        cid, kind = cmd.get("id"), cmd.get("kind")
        p = cmd.get("payload") or {}
        agent = str(p.get("agent") or "")
        if agent.startswith(f"{WORKER_ID}:"):
            agent = agent.split(":", 1)[1]  # UI may pass the display id "w2:emp-1001"
        status, result = "done", ""
        try:
            if kind == "chat":
                from orchestrator.agents_bridge import send_to_agent
                r = send_to_agent(agent, p.get("text", ""))
                result = r.get("output") or r.get("error") or "(no output)"
                status = "done" if r.get("ok") else "error"
            elif kind == "pause":
                from orchestrator import resources as res
                res.pause_agent(agent); result = f"paused {agent}"
            elif kind == "resume":
                from orchestrator import resources as res
                res.resume_agent(agent); result = f"resumed {agent}"
            elif kind == "kill":
                from orchestrator.fleet import stop
                stop(agent, keep_worktree=True)
                with lock:
                    active.pop(agent, None)
                result = f"killed {agent} (worktree kept)"
            elif kind == "spin":
                a = agent or f"{WORKER_ID}-x{len(AGENTS)+1}"
                if a not in AGENTS:
                    AGENTS.append(a)
                result = f"added {a} to pool (size {len(AGENTS)})"
            elif kind == "set_model":
                mdl = (p.get("model") or "").strip()
                eff = (p.get("effort") or "").strip()
                if mdl or eff:
                    AGENT_MODEL_OVERRIDES[agent] = {"model": mdl, "effort": eff}
                else:
                    AGENT_MODEL_OVERRIDES.pop(agent, None)
                result = f"model override for {agent}: {mdl or '(task default)'} / {eff or '(default)'}"
            else:
                status, result = "error", f"unknown command kind {kind!r}"
        except Exception as e:  # report, don't crash
            status, result = "error", f"{type(e).__name__}: {e}"
        _api("POST", f"/workers/commands/{cid}/result", {"status": status, "result": result})


def _complete(task: Dict[str, Any], agent: str) -> None:
    """Run one task on `agent` end-to-end and report the result to central."""
    tid = task["id"]
    # machine=<WORKER_ID>: record that THIS remote worker claimed/ran the task.
    # assigned_ts: when the agent STARTED working (distinct from created_ts).
    _api("PATCH", f"/tasks/{tid}",
         {"status": "in_progress", "agent": f"{WORKER_ID}:{agent}",
          "machine": WORKER_ID, "assigned_ts": time.time()})
    try:
        res = _run_task(task, agent)
    except Exception as e:  # never die on one task
        res = {"status": "abandoned", "branch": None, "note": f"worker error: {e}"}
    _api("POST", f"/tasks/{tid}/complete",
         {"status": res["status"], "branch": res.get("branch"), "notes": res.get("note")})
    print(f"[worker {WORKER_ID}] {tid} -> {res['status']} branch={res.get('branch')}", flush=True)


def file_task_to_central(title: str, detail: str, base: str = "vps-dev",
                         kind: str = "fix") -> tuple:
    """POST a discovered task to the CENTRAL server (saved in the central DB, not
    this machine's local one). Central enforces the template — a thin/fake filing
    returns HTTP 400. Also exposed as `python3 -m orchestrator.worker file ...`."""
    return _api("POST", "/tasks", {"title": title, "detail": detail,
                                   "base": base, "kind": kind})


def _finder_mission() -> str:
    """The QA-scout discovery mission. Crucially it files each confirmed bug to
    CENTRAL over HTTP (never the local CLI, which would write this box's local DB)."""
    return (
        "# CLIENT FINDER / QA SCOUT MISSION\n"
        "The central fix-queue is empty, so your job is to FIND real, reproducible "
        "bugs in the CAD/CAM app and FILE each one to the CENTRAL orchestrator so it "
        "is saved in the central task DB (claimable by every worker).\n\n"
        "## Find\n"
        "Drive the real app and/or import-eval the real source modules to CONFIRM each "
        "bug by actually reproducing it (load the cnc-forge-cad skill + the shared "
        "LEARNINGS first). Only file bugs you actually reproduced — no speculation.\n\n"
        "## FILE each confirmed bug to CENTRAL over HTTP — do NOT use the local CLI\n"
        "`orchestrator.py tasks create` writes THIS machine's LOCAL db — do NOT use it. "
        "POST to the central server instead. Write the body to a file (avoids shell "
        "escaping), then curl it:\n"
        "  cat > /tmp/bug.json <<'JSON'\n"
        "  {\"title\":\"<short bug title, NOT a test/probe placeholder>\",\n"
        "   \"kind\":\"fix\",\"base\":\"vps-dev\",\n"
        "   \"detail\":\"STEPS TO REPRODUCE: <click-by-click>  WHAT SHOULD HAPPEN "
        "(EXPECTED): <...>  WHAT ACTUALLY HAPPENS (ACTUAL): <evidence>  FILES TO OPEN: "
        "<path:symbol>  HOW TO VERIFY: <how to prove the fix>\"}\n"
        "  JSON\n"
        f"  curl -s -X POST '{API}/tasks' -H 'X-Orch-Token: {TOKEN}' "
        "-H 'Content-Type: application/json' -d @/tmp/bug.json\n\n"
        "Central ENFORCES the template: the filing is REJECTED (HTTP 400 \"thin_task\") "
        "unless `detail` is >=250 chars with ALL five sections filled with REAL content "
        "and the title is not a SMOKE/ZZ/test placeholder. On HTTP 201 it's saved (or "
        "200 \"deduped\" if it already exists). Read the response; if 400, enrich the "
        "detail and re-POST.\n\n"
        f"## Target: file at least {FINDER_TARGET} confirmed, fully-detailed bugs, then "
        "signal done. pnpm only; do NOT edit product source — you only find and file."
    )


def run_finder(agent: str) -> None:
    """Spin a local agent as a FINDER (QA scout): hunt bugs and file them to CENTRAL.
    Produces no branch — its output is fresh fix-tasks in the central DB that refill
    the queue for every worker. Bounded by FINDER_TIMEOUT; ships logs like a fix run."""
    from orchestrator import signals as sig
    tid = f"find-{WORKER_ID}"
    try:
        from orchestrator.fleet import start
        from orchestrator.worktree import reset_worktree_to_base
        from orchestrator.paths import scripts_dir, normalize_agent_id
        from tmux_helper import send_keys, session_exists
        from orchestrator.models import HAIKU
        # Finder = Haiku (cheap) at high effort — it files UNVERIFIED candidates that
        # the Opus brain / Sonnet QA verify before they become real tasks.
        start(agent, base="vps-dev", model=HAIKU, effort="high")
        reset_worktree_to_base(agent, "vps-dev")
        aid = normalize_agent_id(agent)
        orch = str(scripts_dir() / "orchestrator.py")
        sig.write_signal(agent, state="working", step="client finder sweep")
        mission = (_finder_mission() +
                   f"\n\nReport progress: `python3 {orch} signal me --state working "
                   f"--step \"finding\"`. When your bugs are filed (or you truly find "
                   f"none), finish: `python3 {orch} signal me --state done "
                   f"--step \"finder sweep complete\"`.")
        if session_exists(aid):
            send_keys(aid, mission, send_enter=True)
    except Exception as e:
        print(f"[worker {WORKER_ID}] finder start error: {e}", flush=True)
        return
    deadline = time.time() + FINDER_TIMEOUT
    while time.time() < deadline:
        s = sig.read_signal(agent) or {}
        st = s.get("state", "working")
        _push_log(tid, agent, status_header=f"════ FINDER · {WORKER_ID}:{agent} · {st} ════")
        if st in ("done", "stuck", "error"):
            break
        time.sleep(10)
    _push_log(tid, agent, force=True,
              status_header=f"════ FINDER FINAL · {WORKER_ID}:{agent} ════")
    print(f"[worker {WORKER_ID}] finder {agent} finished "
          f"({(sig.read_signal(agent) or {}).get('state')})", flush=True)


def loop() -> None:
    """Concurrent, resource-GOVERNED worker: run as many pool agents at once as
    system load/RAM allow (same governor central uses), up to the pool size and
    the resource-based max_active. Throttles claims when the box is overloaded."""
    if not TOKEN:
        raise SystemExit(
            "No API token found. Put the central token in ~/.orch_api_token "
            "(one line) or set ORCH_API_TOKEN. (API defaults to " + DEFAULT_API + ")"
        )
    import threading
    from orchestrator import resources as res

    active: Dict[str, "threading.Thread"] = {}   # agent id -> running thread
    roles: Dict[str, str] = {}                    # agent id -> 'fix' | 'find'
    lock = threading.Lock()

    def run_and_free(task: Dict[str, Any], agent: str) -> None:
        try:
            _complete(task, agent)
        finally:
            with lock:
                active.pop(agent, None)
                roles.pop(agent, None)

    def run_finder_and_free(agent: str) -> None:
        try:
            run_finder(agent)
        finally:
            with lock:
                active.pop(agent, None)
                roles.pop(agent, None)

    print(f"[worker {WORKER_ID}] concurrent loop; pool={AGENTS}; polling {API}", flush=True)
    while True:
        # Execute any control commands central queued for us (spin/pause/kill/chat).
        try:
            _poll_commands(active, lock)
        except Exception:
            pass
        cfg = res.GovernorConfig()
        try:
            pressure = res.read_pressure(cfg)
            overloaded = bool(pressure.overloaded(cfg))
            max_active = int(cfg.resolved_max_active())
        except Exception:
            overloaded, max_active = False, len(AGENTS)
        with lock:
            free = [a for a in AGENTS if a not in active]
            n_active = len(active)
            finder_running = any(r == "find" for r in roles.values())
        # Spin up ONLY when the box isn't overloaded, we're under the cap, and a
        # pool agent is free. This is the resource-based auto-scale.
        if not overloaded and n_active < max_active and free:
            task = claim()
            if task:
                agent = free[0]
                t = threading.Thread(target=run_and_free, args=(task, agent), daemon=True)
                with lock:
                    active[agent] = t
                    roles[agent] = "fix"
                t.start()
                print(f"[worker {WORKER_ID}] claimed {task['id']} -> {agent} "
                      f"(running {len(active)}/{min(max_active, len(AGENTS))})", flush=True)
                continue  # immediately try to fill remaining capacity
            # Fix queue EMPTY -> self-refill: run ONE finder that hunts bugs and files
            # them to CENTRAL, so the queue refills for every worker. Fixing always wins
            # (claim is tried first); at most one finder runs at a time.
            if FINDER_ENABLED and not finder_running:
                agent = free[0]
                t = threading.Thread(target=run_finder_and_free, args=(agent,), daemon=True)
                with lock:
                    active[agent] = t
                    roles[agent] = "find"
                t.start()
                print(f"[worker {WORKER_ID}] fix queue empty -> FINDER on {agent}", flush=True)
                continue
        # At capacity / overloaded / queue empty → wait. Poll faster while busy so
        # freed capacity is picked up promptly; slower when fully idle.
        time.sleep(POLL if n_active == 0 else max(2.0, POLL / 3.0))


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "file":
        # `python3 -m orchestrator.worker file --title ... --detail ...` — file a
        # discovered bug to CENTRAL over HTTP. Used by the finder mission / for tests.
        import argparse
        ap = argparse.ArgumentParser(prog="orchestrator.worker file")
        ap.add_argument("--title", required=True)
        ap.add_argument("--detail", required=True)
        ap.add_argument("--base", default="vps-dev")
        ap.add_argument("--kind", default="fix")
        a = ap.parse_args(sys.argv[2:])
        st, resp = file_task_to_central(a.title, a.detail, a.base, a.kind)
        print(json.dumps({"status": st, "resp": resp}))
        raise SystemExit(0 if st in (200, 201) else 1)
    loop()
