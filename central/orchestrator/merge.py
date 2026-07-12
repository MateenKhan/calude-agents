"""Safe auto-merge of an agent's accepted work into the base branch (vps-dev).

Only called AFTER the verification gate ACCEPTs. Two steps:
  1. Commit the agent's worktree changes onto its own branch (agent/<id>).
  2. Merge that branch into the base using git PLUMBING (merge-tree + commit-tree
     + update-ref) — no working tree needed, so it works even though `vps-dev`
     is checked out in another worktree, and it DETECTS conflicts instead of
     forcing them. On conflict we do NOT merge; the caller escalates.

update-ref uses compare-and-swap on the old base oid so a concurrent advance of
the base can't be silently clobbered.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from orchestrator.paths import main_repo_root, normalize_agent_id
from orchestrator.worktree import worktree_path, branch_name, status as wt_status


def _git(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def push_base(base: str = "vps-dev", remote: str = "origin") -> Dict[str, Any]:
    """Push the base branch to the remote. Does NOT force (a rejected push escalates)."""
    r = _git(["push", remote, base], main_repo_root())
    if r.returncode != 0:
        return {"pushed": False, "reason": (r.stderr or r.stdout).strip()[-300:]}
    return {"pushed": True, "remote": remote, "base": base}


def commit_worktree(agent_id: str, message: str) -> Dict[str, Any]:
    """Stage + commit everything in the agent's worktree onto its branch.

    Returns {"committed": bool, "reason": ...}. No-op (committed=False) when the
    worktree is clean.
    """
    wt = worktree_path(agent_id)
    if not wt.exists():
        return {"committed": False, "reason": "no_worktree"}
    if not _git(["status", "--porcelain"], wt).stdout.strip():
        return {"committed": False, "reason": "clean"}
    add = _git(["add", "-A"], wt)
    if add.returncode != 0:
        return {"committed": False, "reason": f"add_failed:{add.stderr.strip()}"}
    com = _git(["commit", "-m", message], wt)
    if com.returncode != 0:
        return {"committed": False, "reason": f"commit_failed:{com.stderr.strip()}"}
    head = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    return {"committed": True, "commit": head}


def merge_agent_to_base(agent_id: str, base: str = "vps-dev", *, task: str = "") -> Dict[str, Any]:
    """Merge agent/<id> into base via plumbing. Commits the worktree first."""
    repo = main_repo_root()
    aid = normalize_agent_id(agent_id)
    branch = branch_name(agent_id)

    st = wt_status(agent_id)
    if not st.exists:
        return {"merged": False, "reason": "no_worktree"}

    commit_res = commit_worktree(agent_id, f"[{aid}] {task or 'accepted work'} (gate ACCEPT)")

    # Resolve oids.
    base_oid = _git(["rev-parse", "--verify", f"refs/heads/{base}"], repo).stdout.strip()
    branch_oid = _git(["rev-parse", "--verify", f"refs/heads/{branch}"], repo).stdout.strip()
    if not base_oid or not branch_oid:
        return {"merged": False, "reason": "missing_ref", "commit": commit_res}

    # Already merged? (base already contains branch)
    if _git(["merge-base", "--is-ancestor", branch, base], repo).returncode == 0:
        return {"merged": True, "already": True, "commit": commit_res, "base_oid": base_oid}

    # Conflict-aware merge into a tree, no working dir needed.
    mt = _git(["merge-tree", "--write-tree", base, branch], repo)
    if mt.returncode not in (0, 1):
        return {"merged": False, "reason": f"merge_tree_error:{mt.stderr.strip() or mt.stdout.strip()}", "commit": commit_res}
    tree = mt.stdout.splitlines()[0].strip() if mt.stdout.strip() else ""
    if mt.returncode == 1 or not tree:
        # Conflicts — report the conflicting files section for escalation.
        return {"merged": False, "reason": "conflict", "info": mt.stdout[-1500:], "commit": commit_res}

    msg = f"orchestrator: merge {branch} into {base} (gate ACCEPT)\n\nTask: {task or '(unspecified)'}"
    ct = _git(["commit-tree", tree, "-p", base_oid, "-p", branch_oid, "-m", msg], repo)
    if ct.returncode != 0 or not ct.stdout.strip():
        return {"merged": False, "reason": f"commit_tree_failed:{ct.stderr.strip()}", "commit": commit_res}
    new_commit = ct.stdout.strip()

    # Compare-and-swap the base ref (fails if base advanced meanwhile).
    upd = _git(["update-ref", f"refs/heads/{base}", new_commit, base_oid], repo)
    if upd.returncode != 0:
        return {"merged": False, "reason": f"update_ref_failed:{upd.stderr.strip()}", "commit": commit_res}

    return {"merged": True, "commit": commit_res, "merge_commit": new_commit,
            "base": base, "branch": branch}


def _resolve_branch_oid(branch: str, repo: Path) -> str:
    """Resolve an arbitrary branch name to a commit oid, trying (in order) the
    ref as given, a local head, then the origin remote-tracking ref. This lets
    callers pass a bare worker branch (e.g. 'worker/w2/t0099') that only exists
    as origin/<branch> after a fetch."""
    for ref in (branch, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}", f"origin/{branch}"):
        oid = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], repo).stdout.strip()
        if oid:
            return oid
    return ""


def merge_branch_to_base(branch: str, base: str = "vps-dev", *, task: str = "") -> Dict[str, Any]:
    """Merge an ARBITRARY branch into base via the same git plumbing as
    merge_agent_to_base (merge-tree --write-tree -> commit-tree -> update-ref).

    Unlike merge_agent_to_base this does NOT touch a worktree — the branch is
    assumed already committed/pushed (e.g. a remote worker branch fetched into
    origin/<branch>). Conflict-aware; CAS on the old base oid so a concurrent
    advance of base can't be clobbered.
    """
    repo = main_repo_root()

    base_oid = _git(["rev-parse", "--verify", f"refs/heads/{base}"], repo).stdout.strip()
    branch_oid = _resolve_branch_oid(branch, repo)
    if not base_oid:
        return {"merged": False, "reason": f"missing_base_ref:{base}"}
    if not branch_oid:
        return {"merged": False, "reason": f"missing_branch_ref:{branch}"}

    # Already merged? (base already contains the branch tip)
    if _git(["merge-base", "--is-ancestor", branch_oid, base_oid], repo).returncode == 0:
        return {"merged": True, "already": True, "base_oid": base_oid,
                "base": base, "branch": branch, "branch_oid": branch_oid}

    # Conflict-aware merge into a tree, no working dir needed.
    mt = _git(["merge-tree", "--write-tree", base_oid, branch_oid], repo)
    if mt.returncode not in (0, 1):
        return {"merged": False, "reason": f"merge_tree_error:{mt.stderr.strip() or mt.stdout.strip()}"}
    tree = mt.stdout.splitlines()[0].strip() if mt.stdout.strip() else ""
    if mt.returncode == 1 or not tree:
        return {"merged": False, "reason": "conflict", "info": mt.stdout[-1500:]}

    msg = f"orchestrator: merge {branch} into {base} (review ACCEPT)\n\nTask: {task or '(unspecified)'}"
    ct = _git(["commit-tree", tree, "-p", base_oid, "-p", branch_oid, "-m", msg], repo)
    if ct.returncode != 0 or not ct.stdout.strip():
        return {"merged": False, "reason": f"commit_tree_failed:{ct.stderr.strip()}"}
    new_commit = ct.stdout.strip()

    # Compare-and-swap the base ref (fails if base advanced meanwhile).
    upd = _git(["update-ref", f"refs/heads/{base}", new_commit, base_oid], repo)
    if upd.returncode != 0:
        return {"merged": False, "reason": f"update_ref_failed:{upd.stderr.strip()}"}

    return {"merged": True, "merge_commit": new_commit, "base": base,
            "branch": branch, "branch_oid": branch_oid, "prev_base_oid": base_oid}


# Branches that must NEVER be auto-deleted (base + long-lived integration lines).
_PROTECTED_BRANCHES = {"vps-dev", "main", "master", "develop", "agent/cam"}


def delete_merged_branch(branch: str, base: str = "vps-dev",
                         remote: str = "origin") -> Dict[str, Any]:
    """Delete a per-task branch after it's been merged into ``base`` and pushed.

    Hard guards so this can never destroy live work:
      * refuses the base, protected integration branches, and ALL ``agent/*``
        branches — those are persistent worktree branches reused across tasks
        (deleting one would break a running central agent);
      * only deletes a branch it can VERIFY is an ancestor of ``base`` (i.e.
        already fully merged). A not-yet-merged branch is left intact.

    Deletes the local ref (if present) and the remote ref. Best-effort: a failed
    remote delete is reported in the result, never raised.
    """
    repo = main_repo_root()
    b = (branch or "").strip()
    if not b or b == base or b in _PROTECTED_BRANCHES or b.startswith("agent/"):
        return {"deleted": False, "reason": "protected", "branch": b}
    base_oid = _git(["rev-parse", "--verify", f"refs/heads/{base}"], repo).stdout.strip()
    branch_oid = _resolve_branch_oid(b, repo)
    if not base_oid or not branch_oid:
        return {"deleted": False, "reason": "missing_ref", "branch": b}
    # Only delete if the branch tip is already contained in base (truly merged).
    if _git(["merge-base", "--is-ancestor", branch_oid, base_oid], repo).returncode != 0:
        return {"deleted": False, "reason": "not_merged", "branch": b}
    out: Dict[str, Any] = {"deleted": True, "branch": b, "local": False, "remote": False}
    # Local ref (only if it exists as a local head).
    if _git(["rev-parse", "--verify", "--quiet", f"refs/heads/{b}"], repo).stdout.strip():
        out["local"] = _git(["branch", "-D", b], repo).returncode == 0
    # Remote ref.
    rp = _git(["push", remote, "--delete", b], repo)
    out["remote"] = rp.returncode == 0
    if not out["remote"]:
        out["remote_reason"] = (rp.stderr or rp.stdout).strip()[-200:]
    return out
