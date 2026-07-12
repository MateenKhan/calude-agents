"""Fleet launcher — start an agent INSIDE its own worktree.

Wraps the existing agent-manager `start` (does not modify it):
  1. ensure the agent's git worktree exists (off base = vps-dev).
  2. `pnpm install` in the worktree if node_modules is missing (pnpm store makes
     this cheap hardlinks — NEVER npm).
  3. launch via `main.py start <agent> --working-dir <worktree>` so the agent's
     tmux session runs with cwd = its worktree (the launcher's `cd` uses it).

Note: an agent's config must have a launcher that exists on THIS box (e.g.
`launcher: claude` or `codex`). The bundled EMP_0001/0002 use a Windows
`antigravity` path that will not run on Linux — give VPS agents a Linux launcher.

CLI:
  python3 -m orchestrator.fleet start <agent> [--base vps-dev] [--no-install]
  python3 -m orchestrator.fleet stop  <agent> [--keep-worktree]
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import scripts_dir, normalize_agent_id
from orchestrator.worktree import ensure_worktree, worktree_path


def pnpm_install(wt: Path, timeout: int = 1800) -> Dict[str, Any]:
    if (wt / "node_modules").exists():
        return {"installed": False, "reason": "already_present"}
    try:
        p = subprocess.run(["pnpm", "install"], cwd=str(wt), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"installed": False, "reason": "timeout"}
    except FileNotFoundError:
        return {"installed": False, "reason": "pnpm_not_found"}
    return {"installed": p.returncode == 0, "code": p.returncode, "stderr": p.stderr[-1200:]}


def start(agent_id: str, *, base: str = "vps-dev", do_install: bool = True,
          model: Optional[str] = None,
          effort: Optional[str] = None,
          extra_args: Optional[List[str]] = None) -> Dict[str, Any]:
    aid = normalize_agent_id(agent_id)
    wt = ensure_worktree(agent_id, base=base)
    wtp = worktree_path(agent_id)

    install: Dict[str, Any] = {"skipped": True}
    if do_install:
        install = pnpm_install(wtp)

    # main.py resolves agents case-sensitively by file_id (EMP_1001), but our
    # normalized id is lowercase (emp-1001). Pass whichever actually resolves.
    launch_id = aid
    try:
        from agent_config import resolve_agent
        if resolve_agent(aid) is None:
            cand = aid.upper().replace("-", "_")
            if resolve_agent(cand) is not None:
                launch_id = cand
    except Exception:
        pass

    cmd = ["python3", str(scripts_dir() / "main.py"), "start", launch_id, "--working-dir", str(wtp)]
    # Per-task model override: appended to the agent's launcher command as
    # `--model <model>` (e.g. `claude --model claude-opus-4-8 ...`) so a hard
    # task can be worked by a bigger model. main.py forwards each --launcher-arg
    # onto the launcher; the `=` form keeps argparse from eating the leading `--`.
    # When model is falsy we pass nothing and the agent's default model is used.
    if model:
        cmd += [f"--launcher-arg=--model", f"--launcher-arg={model}"]
    # Per-task reasoning level -> `claude --effort <low|medium|high|xhigh|max>`.
    if effort:
        cmd += [f"--launcher-arg=--effort", f"--launcher-arg={effort}"]
    if extra_args:
        cmd += extra_args
    launch = subprocess.run(cmd, capture_output=True, text=True)

    # main.py returns non-zero when the CLI prompt-wait times out (harmless for
    # non-CLI launchers), so trust whether the tmux session actually came up.
    session_up = False
    try:
        from tmux_helper import session_exists
        session_up = session_exists(aid)
    except Exception:
        pass

    return {
        "agent": aid, "worktree": str(wtp), "branch": wt.branch,
        "install": install,
        "session_up": session_up,
        "launch_code": launch.returncode,
        "launch_out": launch.stdout[-2000:], "launch_err": launch.stderr[-1200:],
    }


def stop(agent_id: str, *, keep_worktree: bool = True) -> Dict[str, Any]:
    aid = normalize_agent_id(agent_id)
    # Thaw + reap the resource cgroup first so we never leave a frozen orphan.
    try:
        from orchestrator.resources import reap_agent_cgroup
        reap_agent_cgroup(aid)
    except Exception:
        pass
    cmd = ["python3", str(scripts_dir() / "main.py"), "stop", aid]
    p = subprocess.run(cmd, capture_output=True, text=True)
    out: Dict[str, Any] = {"agent": aid, "stop_code": p.returncode, "stop_out": p.stdout[-1000:]}
    if not keep_worktree:
        try:
            from orchestrator.worktree import remove_worktree
            out["worktree_removed"] = remove_worktree(aid, force=False)
        except Exception as exc:  # keep dirty worktrees (unmerged work)
            out["worktree_removed"] = False
            out["worktree_reason"] = str(exc)
    return out


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.fleet")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start")
    p_start.add_argument("agent")
    p_start.add_argument("--base", default="vps-dev")
    p_start.add_argument("--no-install", action="store_true")
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("agent")
    p_stop.add_argument("--remove-worktree", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "start":
        print(json.dumps(start(args.agent, base=args.base, do_install=not args.no_install), indent=2))
    elif args.cmd == "stop":
        print(json.dumps(stop(args.agent, keep_worktree=not args.remove_worktree), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
