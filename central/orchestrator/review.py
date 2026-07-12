"""Central review-processor for the 2-machine orchestrator setup.

A remote WORKER machine claims a fix-task, does the work, PUSHES a git branch,
and marks the task `status='review'` with a `branch` field (e.g.
"worker/w2/t0099"). Central must then take it the rest of the way — nobody else
will. For each such task this module:

  1. `git fetch origin <branch>` into the main repo.
  2. Create/reset a dedicated review worktree at .claude/worktrees/_review,
     checked out (detached) to origin/<branch>. node_modules is symlinked from
     the main repo so pnpm build works without a fresh install.
  3. Run the verification GATE against that worktree
     (gate.verify(..., work_dir=<review_wt>)).
  4. ACCEPT -> merge the branch into base (vps-dev) via git plumbing, push base;
              mark the task done.
     REOPEN -> reopens++; at MAX_REOPENS the task fails, otherwise it goes back
              to `queued` (agent cleared) so a worker re-claims it. Reasons are
              recorded on the task + notified.

Without this processor, worker results just sit as unmerged remote branches.

CLI:
  python3 -m orchestrator.review process [--base vps-dev] [--dry-run] [--model M]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import main_repo_root
from orchestrator import tasks as T
from orchestrator.core import _notify
from orchestrator.gate import verify
from orchestrator.merge import merge_branch_to_base, push_base
from orchestrator.logs import save_gate_result

REVIEW_WT_NAME = "_review"


def review_worktree_path() -> Path:
    return main_repo_root() / ".claude" / "worktrees" / REVIEW_WT_NAME


def _git(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def _fetch_branch(branch: str, repo: Path) -> Dict[str, Any]:
    """Fetch the worker branch into the main repo (updates origin/<branch>)."""
    r = _git(["fetch", "origin", branch], repo)
    if r.returncode != 0:
        return {"fetched": False, "reason": (r.stderr or r.stdout).strip()[-300:]}
    return {"fetched": True, "branch": branch}


def _symlink_node_modules(wt: Path, repo: Path) -> None:
    """Symlink node_modules from the main repo so a build works without a full
    pnpm install in the throwaway review worktree (mirrors fleet.py's intent of
    reusing the shared install)."""
    src = repo / "node_modules"
    dst = wt / "node_modules"
    if not src.exists():
        return
    if dst.is_symlink() or dst.exists():
        return
    try:
        os.symlink(src, dst)
    except OSError:
        pass


def _registered_worktree(path: Path, repo: Path) -> bool:
    out = _git(["worktree", "list", "--porcelain"], repo)
    for line in out.stdout.splitlines():
        if line.startswith("worktree ") and Path(line[len("worktree "):].strip()) == path:
            return True
    return False


def _prepare_review_worktree(branch: str, repo: Path) -> Dict[str, Any]:
    """Create/reset the shared review worktree onto origin/<branch> (detached)."""
    wt = review_worktree_path()
    ref = f"origin/{branch}"
    wt.parent.mkdir(parents=True, exist_ok=True)

    if _registered_worktree(wt, repo):
        co = _git(["-C", str(wt), "checkout", "--force", "--detach", ref], repo)
        if co.returncode != 0:
            return {"ready": False, "reason": f"checkout_failed:{co.stderr.strip()[-200:]}"}
        _git(["-C", str(wt), "reset", "--hard", ref], repo)
        _git(["-C", str(wt), "clean", "-fd"], repo)  # keeps ignored node_modules symlink
    else:
        add = _git(["worktree", "add", "--force", "--detach", str(wt), ref], repo)
        if add.returncode != 0:
            return {"ready": False, "reason": f"worktree_add_failed:{add.stderr.strip()[-200:]}"}

    _symlink_node_modules(wt, repo)
    head = _git(["-C", str(wt), "rev-parse", "--short", "HEAD"], repo).stdout.strip()
    return {"ready": True, "path": str(wt), "head": head}


def _reopen_reasons_text(result: Dict[str, Any]) -> str:
    reasons = result.get("reasons") or []
    return "; ".join(str(r) for r in reasons[:6]) or "(no reasons given)"


def process_reviews(base: str = "vps-dev", model: Optional[str] = None,
                    dry_run: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Process every task with status=='review' and a non-empty `branch`.

    Returns a list of per-task action records.
    """
    now = float(now if now is not None else time.time())
    repo = main_repo_root()
    actions: List[Dict[str, Any]] = []

    for task in T.list_tasks(status=T.REVIEW):
        tid = task["id"]
        branch = (task.get("branch") or "").strip()
        if not branch:
            actions.append({"task": tid, "action": "skipped", "reason": "no_branch"})
            continue

        rec: Dict[str, Any] = {"task": tid, "branch": branch}

        # a) fetch
        fetched = _fetch_branch(branch, repo)
        rec["fetch"] = fetched
        if not fetched.get("fetched"):
            _notify("review_fetch_failed", "review",
                    f"task {tid}: could not fetch {branch}: {fetched.get('reason')}", now)
            rec["action"] = "fetch_failed"
            actions.append(rec)
            continue

        # b) review worktree onto origin/<branch>
        wt_res = _prepare_review_worktree(branch, repo)
        rec["worktree"] = wt_res
        if not wt_res.get("ready"):
            _notify("review_worktree_failed", "review",
                    f"task {tid}: review worktree not ready: {wt_res.get('reason')}", now)
            rec["action"] = "worktree_failed"
            actions.append(rec)
            continue

        if dry_run:
            rec["action"] = "would_review"
            actions.append(rec)
            continue

        # c) gate
        result = verify(
            "review", task=task.get("detail", "") or task.get("title", ""),
            base=base, work_dir=wt_res["path"], run_llm=True, run_det_checks=True,
            model=model,
        )
        save_gate_result(tid, result)
        rec["verdict"] = result.get("verdict")
        rec["reasons"] = result.get("reasons")

        if result.get("verdict") == "ACCEPT":
            # d) merge branch -> base, then push base
            m = merge_branch_to_base(branch, base, task=task.get("title", ""))
            rec["merge"] = {k: m.get(k) for k in ("merged", "already", "reason", "merge_commit")}
            if m.get("merged"):
                push = push_base(base)
                rec["push"] = push
                T.update(tid, status=T.DONE, branch=branch,
                         event=f"done:review_merged+pushed:{base}", now=now)
                if push.get("pushed"):
                    # Delete-on-merge: prune the per-task branch now that it's safely
                    # merged into base + pushed (guarded: never base/agent-*/unmerged).
                    from orchestrator.merge import delete_merged_branch
                    dl = delete_merged_branch(branch, base)
                    rec["branch_deleted"] = dl.get("deleted")
                    _notify("review_merged_pushed", "review",
                            f"task {tid} branch {branch} merged + pushed to {base}"
                            + (" (already)" if m.get("already") else "")
                            + ("; branch pruned" if dl.get("deleted") else ""), now)
                    rec["action"] = "accepted_merged_pushed"
                else:
                    _notify("review_push_failed", "review",
                            f"task {tid} merged into {base} but PUSH FAILED: {push.get('reason')}", now)
                    rec["action"] = "accepted_merged_pushfail"
            else:
                # merge blocked (e.g. conflict) — leave in review for a human.
                _notify("review_merge_blocked", "review",
                        f"task {tid} ACCEPTed but merge of {branch} into {base} blocked: {m.get('reason')}", now)
                rec["action"] = "accepted_merge_blocked"
        else:
            # e) REOPEN — bump the counter; fail at the cap, else re-queue.
            reasons_txt = _reopen_reasons_text(result)
            reopens = task.get("reopens", 0) + 1
            if reopens >= T.MAX_REOPENS:
                T.update(tid, status=T.FAILED, reopens=reopens, branch=branch,
                         event=f"failed:review_max_reopens({reopens}):{reasons_txt}", now=now)
                _notify("review_task_failed", "review",
                        f"task {tid} REOPENed {reopens}x by review gate (cutoff); reasons: {reasons_txt}", now)
                rec["action"] = "failed_max_reopens"
                rec["reopens"] = reopens
            else:
                # Back to queued so a worker re-claims; clear the agent binding.
                T.update(tid, status=T.QUEUED, agent=None, reopens=reopens, branch=branch,
                         event=f"reopened:review({reopens}):{reasons_txt}", now=now)
                _notify("review_reopened", "review",
                        f"task {tid} REOPENed by review gate ({reopens}); requeued. reasons: {reasons_txt}", now)
                rec["action"] = "reopened_requeued"
                rec["reopens"] = reopens

        actions.append(rec)

    return actions


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.review")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("process")
    p.add_argument("--base", default="vps-dev")
    p.add_argument("--model", default=None)
    p.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "process":
        out = process_reviews(base=args.base, model=args.model, dry_run=args.dry_run)
        print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
