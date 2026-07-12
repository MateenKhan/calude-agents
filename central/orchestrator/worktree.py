"""Per-agent git worktree isolation.

Each agent works in its OWN git worktree + branch, so parallel agents can never
clobber each other's files (the failure mode CLAUDE.md keeps warning about).

Layout:
  worktree path : <repo>/.claude/worktrees/agent-<id>
  branch        : agent/<id>   (created off a base branch, default 'main')

CLI:
  python3 -m orchestrator.worktree list
  python3 -m orchestrator.worktree ensure <agent> [--base main]
  python3 -m orchestrator.worktree remove <agent> [--force]
  python3 -m orchestrator.worktree path <agent>
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional

from orchestrator.paths import main_repo_root, normalize_agent_id


def _git(*args: str, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        capture_output=True, text=True,
        cwd=str(cwd or main_repo_root()),
    )


def worktree_path(agent_id: str) -> Path:
    aid = normalize_agent_id(agent_id)
    return main_repo_root() / ".claude" / "worktrees" / f"agent-{aid}"


def branch_name(agent_id: str) -> str:
    return f"agent/{normalize_agent_id(agent_id)}"


@dataclass
class Worktree:
    agent_id: str
    path: str
    branch: str
    exists: bool
    head: Optional[str] = None
    dirty: Optional[bool] = None


def _branch_exists(branch: str) -> bool:
    return _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _registered_worktree_paths() -> Dict[str, str]:
    """Map absolute worktree path -> branch (from `git worktree list`)."""
    out = _git("worktree", "list", "--porcelain")
    result: Dict[str, str] = {}
    cur_path: Optional[str] = None
    for line in out.stdout.splitlines():
        if line.startswith("worktree "):
            cur_path = line[len("worktree "):].strip()
            result[cur_path] = ""
        elif line.startswith("branch ") and cur_path is not None:
            result[cur_path] = line[len("branch "):].strip().replace("refs/heads/", "")
    return result


def _is_dirty(path: Path) -> Optional[bool]:
    if not path.exists():
        return None
    out = _git("status", "--porcelain", cwd=path)
    if out.returncode != 0:
        return None
    return bool(out.stdout.strip())


def status(agent_id: str) -> Worktree:
    path = worktree_path(agent_id)
    branch = branch_name(agent_id)
    registered = _registered_worktree_paths()
    exists = str(path) in registered and path.exists()
    head = None
    if exists:
        h = _git("rev-parse", "--short", "HEAD", cwd=path)
        head = h.stdout.strip() if h.returncode == 0 else None
    return Worktree(
        agent_id=normalize_agent_id(agent_id),
        path=str(path),
        branch=branch,
        exists=exists,
        head=head,
        dirty=_is_dirty(path) if exists else None,
    )


def ensure_worktree(agent_id: str, base: str = "vps-dev") -> Worktree:
    """Create the agent's worktree+branch if missing; idempotent.

    - If the worktree already exists at the expected path, return it as-is.
    - If the branch already exists (from prior work), attach the worktree to it.
    - Otherwise create branch `agent/<id>` off `base`.
    """
    path = worktree_path(agent_id)
    branch = branch_name(agent_id)

    existing = status(agent_id)
    if existing.exists:
        return existing

    path.parent.mkdir(parents=True, exist_ok=True)

    if _branch_exists(branch):
        res = _git("worktree", "add", str(path), branch)
    else:
        # Prefer the base as-is; fall back to origin/<base> then current HEAD.
        base_ref = base
        if not _branch_exists(base):
            if _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base}").returncode == 0:
                base_ref = f"origin/{base}"
            else:
                base_ref = "HEAD"
        res = _git("worktree", "add", "-b", branch, str(path), base_ref)

    if res.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {agent_id}: {res.stderr.strip() or res.stdout.strip()}")

    return status(agent_id)


def reset_worktree_to_base(agent_id: str, base: str = "vps-dev") -> Dict[str, Any]:
    """Clean slate before a new task: discard the previous task's uncommitted
    changes so a failed task can't pollute/break the next one.
    Hard-resets the branch to `base` and removes untracked files (gitignored
    node_modules is preserved)."""
    wt = worktree_path(agent_id)
    if not wt.exists():
        return {"reset": False, "reason": "no_worktree"}
    r1 = _git("reset", "--hard", base, cwd=wt)
    _git("clean", "-fd", cwd=wt)  # remove untracked task junk; keeps ignored node_modules
    head = _git("rev-parse", "--short", "HEAD", cwd=wt).stdout.strip()
    return {"reset": r1.returncode == 0, "head": head, "base": base}


def remove_worktree(agent_id: str, force: bool = False) -> bool:
    """Remove the agent's worktree. Refuses if dirty unless force=True."""
    path = worktree_path(agent_id)
    st = status(agent_id)
    if not st.exists:
        # Best-effort prune of stale registration.
        _git("worktree", "prune")
        return False
    if st.dirty and not force:
        raise RuntimeError(
            f"worktree for {agent_id} has uncommitted changes; commit or pass --force"
        )
    args = ["worktree", "remove", str(path)]
    if force:
        args.append("--force")
    res = _git(*args)
    if res.returncode != 0:
        raise RuntimeError(f"git worktree remove failed: {res.stderr.strip() or res.stdout.strip()}")
    return True


def list_agent_worktrees() -> List[Worktree]:
    """List worktrees under .claude/worktrees/agent-*."""
    registered = _registered_worktree_paths()
    root = main_repo_root() / ".claude" / "worktrees"
    out: List[Worktree] = []
    for p, br in registered.items():
        pp = Path(p)
        try:
            rel = pp.relative_to(root)
        except ValueError:
            continue
        name = rel.parts[0] if rel.parts else pp.name
        if not name.startswith("agent-"):
            continue
        aid = name[len("agent-"):]
        out.append(Worktree(
            agent_id=aid, path=p, branch=br, exists=pp.exists(),
            head=None, dirty=_is_dirty(pp),
        ))
    return out


def _main(argv: Optional[List[str]] = None) -> int:
    import json
    parser = argparse.ArgumentParser(prog="orchestrator.worktree")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_ensure = sub.add_parser("ensure")
    p_ensure.add_argument("agent")
    p_ensure.add_argument("--base", default="vps-dev")
    p_remove = sub.add_parser("remove")
    p_remove.add_argument("agent")
    p_remove.add_argument("--force", action="store_true")
    p_path = sub.add_parser("path")
    p_path.add_argument("agent")
    p_status = sub.add_parser("status")
    p_status.add_argument("agent")

    args = parser.parse_args(argv)

    if args.cmd == "list":
        print(json.dumps([asdict(w) for w in list_agent_worktrees()], indent=2))
    elif args.cmd == "ensure":
        print(json.dumps(asdict(ensure_worktree(args.agent, base=args.base)), indent=2))
    elif args.cmd == "remove":
        ok = remove_worktree(args.agent, force=args.force)
        print(json.dumps({"removed": ok, "agent": normalize_agent_id(args.agent)}))
    elif args.cmd == "path":
        print(worktree_path(args.agent))
    elif args.cmd == "status":
        print(json.dumps(asdict(status(args.agent)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
