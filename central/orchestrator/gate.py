"""Verification gate — independently re-check an agent's "completed" work.

When an agent claims a task is done, we do NOT trust it. A fresh check runs:

  1. Evidence gathering (in the agent's OWN worktree):
       - diff vs the base branch (stat + numstat + untracked files)
       - "did anything meaningful change?" guard
  2. Deterministic checks (pnpm ONLY — never npm):
       - typecheck / build / test, each with a timeout; pass/fail captured
  3. LLM reviewer (fresh `claude -p`, no memory of doing the work):
       - given the task + diff + check results, returns a JSON verdict:
         ACCEPT or REOPEN with concrete reasons / missing items / risks

Final verdict = REOPEN if the meaningful-change guard fails, OR any required
check fails, OR the LLM says REOPEN. Otherwise ACCEPT.

CLI:
  python3 -m orchestrator.gate verify <agent> [--task "..."] [--base main]
      [--dir PATH] [--no-llm] [--no-checks] [--check "name=cmd" ...] [--model M]
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import main_repo_root, normalize_agent_id

# pnpm-only default checks. Each runs only if the named script exists in
# package.json (so we never invoke a missing script), with a hard timeout.
DEFAULT_CHECKS: List[Dict[str, Any]] = [
    {"name": "typecheck", "script": "typecheck", "cmd": ["pnpm", "-s", "typecheck"], "timeout": 300, "required": True},
    {"name": "build", "script": "build", "cmd": ["pnpm", "-s", "build"], "timeout": 600, "required": True},
    # NOTE: the FULL `pnpm test:e2e` suite is intentionally NOT a default gate check:
    # it's slow, hits the Playwright version skew, and a timeout would make the LLM
    # falsely REOPEN a good fix. The fixer runs its OWN targeted spec (reviewed by the
    # LLM via the diff). Pass it explicitly with --check for a full-suite gate.
]

_MAX_DIFF_LINES = 700  # cap diff sent to the reviewer to keep it focused


def _run(cmd: List[str], cwd: Path, timeout: int) -> Dict[str, Any]:
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return {"cmd": " ".join(cmd), "code": p.returncode,
                "stdout": p.stdout[-4000:], "stderr": p.stderr[-4000:], "timed_out": False}
    except subprocess.TimeoutExpired as exc:
        return {"cmd": " ".join(cmd), "code": 124, "stdout": (exc.stdout or b"")[-2000:] if isinstance(exc.stdout, bytes) else str(exc.stdout or "")[-2000:],
                "stderr": "TIMEOUT", "timed_out": True}
    except FileNotFoundError as exc:
        return {"cmd": " ".join(cmd), "code": 127, "stdout": "", "stderr": f"not_found:{exc}", "timed_out": False}


def _git(args: List[str], cwd: Path) -> str:
    p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def _work_dir(agent_id: str, override: Optional[str]) -> Path:
    if override:
        return Path(override)
    try:
        from orchestrator.worktree import worktree_path, status
        st = status(agent_id)
        if st.exists:
            return worktree_path(agent_id)
    except Exception:
        pass
    return main_repo_root()


def _package_scripts(cwd: Path) -> Dict[str, Any]:
    pkg = cwd / "package.json"
    if not pkg.exists():
        return {}
    try:
        return json.loads(pkg.read_text()).get("scripts", {}) or {}
    except (ValueError, OSError):
        return {}


# ---------------------------------------------------------------------------
# 1) Evidence
# ---------------------------------------------------------------------------
@dataclass
class Evidence:
    agent_id: str
    work_dir: str
    base: str
    changed_files: List[str] = field(default_factory=list)
    untracked_files: List[str] = field(default_factory=list)
    stat: str = ""
    insertions: int = 0
    deletions: int = 0
    diff_text: str = ""
    meaningful: bool = False


def gather_evidence(agent_id: str, base: str, work_dir: Path) -> Evidence:
    numstat = _git(["diff", "--numstat", base], work_dir)
    files: List[str] = []
    ins = dels = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a, d, f = parts
            files.append(f)
            ins += int(a) if a.isdigit() else 0
            dels += int(d) if d.isdigit() else 0

    untracked = [l for l in _git(["ls-files", "--others", "--exclude-standard"], work_dir).splitlines() if l.strip()]
    stat = _git(["diff", "--stat", base], work_dir).strip()

    diff_text = _git(["diff", base], work_dir)
    # Untracked files don't appear in `git diff base`; append their contents so
    # the reviewer sees new-file code (agents often leave new files uncommitted).
    for f in untracked[:40]:
        fp = work_dir / f
        try:
            if fp.is_file() and fp.stat().st_size <= 200_000:
                body = subprocess.run(
                    ["git", "diff", "--no-index", "--", "/dev/null", f],
                    cwd=str(work_dir), capture_output=True, text=True,
                ).stdout  # exit 1 is expected for --no-index with differences
                diff_text += "\n" + body
        except OSError:
            continue
    lines = diff_text.splitlines()
    if len(lines) > _MAX_DIFF_LINES:
        diff_text = "\n".join(lines[:_MAX_DIFF_LINES]) + f"\n... [diff truncated at {_MAX_DIFF_LINES} lines] ..."

    meaningful = bool(files) or bool(untracked)
    return Evidence(
        agent_id=normalize_agent_id(agent_id), work_dir=str(work_dir), base=base,
        changed_files=files, untracked_files=untracked, stat=stat,
        insertions=ins, deletions=dels, diff_text=diff_text, meaningful=meaningful,
    )


# ---------------------------------------------------------------------------
# 2) Deterministic checks (pnpm only)
# ---------------------------------------------------------------------------
def run_checks(work_dir: Path, checks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    scripts = _package_scripts(work_dir)
    results: List[Dict[str, Any]] = []
    for chk in checks:
        script = chk.get("script")
        if script and script not in scripts:
            results.append({"name": chk["name"], "skipped": True, "reason": f"no '{script}' script",
                            "passed": None, "required": chk.get("required", False)})
            continue
        # Live per-check timeout from the settings store (falls back to the
        # check's baked-in value). build/typecheck are individually tunable.
        _tmo = chk.get("timeout", 300)
        try:
            from orchestrator.config import cfg as _c
            _name = chk.get("name")
            if _name == "build":
                _tmo = int(_c("gate_build_timeout", _tmo))
            elif _name == "typecheck":
                _tmo = int(_c("gate_typecheck_timeout", _tmo))
        except Exception:
            pass
        r = _run(chk["cmd"], work_dir, _tmo)
        results.append({"name": chk["name"], "skipped": False, "passed": r["code"] == 0,
                        "required": chk.get("required", False), **r})
    return results


# ---------------------------------------------------------------------------
# 3) LLM reviewer (fresh claude -p)
# ---------------------------------------------------------------------------
_REVIEW_PROMPT = """You are an adversarial REVIEWER agent. Another agent claims it finished a task. \
You did NOT do the work and have no stake in it. Your job: decide if the work was really done \
correctly and completely, or if it is a blunder / regression / half-done / off-target.

TASK THE AGENT WAS GIVEN:
{task}

FILES CHANGED ({n_files} tracked, {n_untracked} new/untracked):
{files}

DIFF STAT:
{stat}

DIFF (may be truncated):
```diff
{diff}
```

DETERMINISTIC CHECK RESULTS (pnpm typecheck/build/test):
{checks}

Judge strictly. Consider: does the diff actually implement the task? Did it break or delete \
unrelated code? Is anything obviously missing (no tests, no error handling, TODOs left, stubbed)? \
Do the check results indicate failure?

Respond with ONE JSON object and nothing else:
{{"verdict": "ACCEPT" or "REOPEN", "confidence": 0.0-1.0, "reasons": ["..."], "missing": ["..."], "risks": ["..."]}}
"""


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    # Find the last balanced {...} block (the model may prepend prose).
    depth = 0
    start = -1
    best = None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start != -1:
                candidate = text[start:i + 1]
                try:
                    best = json.loads(candidate)
                except ValueError:
                    pass
    return best


def llm_review(task: str, evidence: Evidence, checks: List[Dict[str, Any]],
               model: Optional[str] = None, timeout: Optional[int] = None) -> Dict[str, Any]:
    if timeout is None:
        try:
            from orchestrator.config import cfg as _c
            timeout = int(_c("gate_llm_review_timeout", 240))
        except Exception:
            timeout = 240
    claude = shutil.which("claude") or "/root/.local/bin/claude"
    if not Path(claude).exists():
        return {"ok": False, "reason": "claude_cli_not_found", "verdict": None}

    checks_summary = "\n".join(
        f"- {c['name']}: " + ("SKIPPED (" + c.get("reason", "") + ")" if c.get("skipped")
                               else ("PASS" if c.get("passed") else "FAIL"))
        for c in checks
    ) or "(no checks run)"

    prompt = _REVIEW_PROMPT.format(
        task=task or "(no task description provided)",
        n_files=len(evidence.changed_files), n_untracked=len(evidence.untracked_files),
        files="\n".join(f"  {f}" for f in (evidence.changed_files + [u + " (new)" for u in evidence.untracked_files])[:60]) or "  (none)",
        stat=evidence.stat or "(empty)",
        diff=evidence.diff_text or "(empty diff)",
        checks=checks_summary,
    )

    cmd = [claude, "-p", prompt]
    if model:
        cmd += ["--model", model]
    try:
        # CRITICAL: run the reviewer IN THE AGENT'S WORKTREE, not main_repo_root
        # (main is on another branch). Otherwise the reviewer's own git/file reads
        # inspect the WRONG checkout and falsely REOPEN correct fixes.
        review_cwd = evidence.work_dir if evidence.work_dir and Path(evidence.work_dir).exists() else str(main_repo_root())
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=review_cwd)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "llm_timeout", "verdict": None}
    if p.returncode != 0:
        return {"ok": False, "reason": f"claude_exit_{p.returncode}", "stderr": p.stderr[-1000:], "verdict": None}

    parsed = _extract_json(p.stdout)
    if not parsed or "verdict" not in parsed:
        return {"ok": False, "reason": "unparseable_verdict", "raw": p.stdout[-1500:], "verdict": None}
    parsed["ok"] = True
    parsed["verdict"] = str(parsed.get("verdict", "")).upper()
    return parsed


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def verify(agent_id: str, *, task: str = "", base: str = "vps-dev",
           work_dir: Optional[str] = None, run_llm: bool = True, run_det_checks: bool = True,
           checks: Optional[List[Dict[str, Any]]] = None, model: Optional[str] = None) -> Dict[str, Any]:
    wd = _work_dir(agent_id, work_dir)
    evidence = gather_evidence(agent_id, base, wd)

    reasons: List[str] = []
    verdict = "ACCEPT"

    # Guard 1: meaningful change
    if not evidence.meaningful:
        verdict = "REOPEN"
        reasons.append("No meaningful change: diff vs base is empty and no new files.")

    # Guard 2: deterministic checks
    check_results: List[Dict[str, Any]] = []
    if run_det_checks and evidence.meaningful:
        check_results = run_checks(wd, checks or DEFAULT_CHECKS)
        for c in check_results:
            if c.get("required") and c.get("passed") is False:
                verdict = "REOPEN"
                reasons.append(f"Required check failed: {c['name']} (exit {c.get('code')}).")

    # Guard 3: LLM reviewer
    llm: Dict[str, Any] = {}
    if run_llm and evidence.meaningful:
        llm = llm_review(task, evidence, check_results, model=model)
        if llm.get("ok") and llm.get("verdict") == "REOPEN":
            verdict = "REOPEN"
            for r in (llm.get("reasons") or [])[:5]:
                reasons.append(f"Reviewer: {r}")
        elif not llm.get("ok"):
            reasons.append(f"LLM review unavailable ({llm.get('reason')}); relying on deterministic checks.")

    return {
        "agent_id": normalize_agent_id(agent_id),
        "verdict": verdict,
        "reasons": reasons,
        "evidence": {k: v for k, v in asdict(evidence).items() if k != "diff_text"},
        "checks": [{k: c.get(k) for k in ("name", "skipped", "passed", "required", "code", "timed_out")} for c in check_results],
        "llm": {k: llm.get(k) for k in ("ok", "verdict", "confidence", "reasons", "missing", "risks", "reason")} if llm else None,
    }


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.gate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("verify")
    p.add_argument("agent")
    p.add_argument("--task", default="")
    p.add_argument("--base", default="vps-dev")
    p.add_argument("--dir", default=None)
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--no-checks", action="store_true")
    p.add_argument("--model", default=None)
    p.add_argument("--check", action="append", default=[], help="extra check name=command")

    args = parser.parse_args(argv)
    if args.cmd == "verify":
        extra_checks = None
        if args.check:
            extra_checks = []
            for spec in args.check:
                name, _, cmd = spec.partition("=")
                extra_checks.append({"name": name, "cmd": cmd.split(), "timeout": 300, "required": True})
        out = verify(
            args.agent, task=args.task, base=args.base, work_dir=args.dir,
            run_llm=not args.no_llm, run_det_checks=not args.no_checks,
            checks=extra_checks, model=args.model,
        )
        print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
