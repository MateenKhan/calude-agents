"""Claude-CLI responder for the /remote chat feature (stdlib + claude CLI).

Given a chat id, the new user text, and a list of selected task ids, build a
prompt that pins the SELECTED tasks (id/status/detail/reopens/why) plus the
capped chat history, run ``claude -p`` headless, and return the reply text.

No new python deps — only subprocess + the local ``claude`` binary.
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import List, Optional, Tuple

from orchestrator import chatdb, taskdb
from orchestrator.paths import main_repo_root, state_dir

# Where the headless claude binary lives (see task brief).
CLAUDE_BIN = "/root/.local/bin/claude"
# Coordinator answers can involve big prompts (large logs + long history) — give
# them plenty of headroom; the summarizer stays snappy at 90s.
CLAUDE_TIMEOUT_SECONDS = 240
# Per-task log tail fed into the prompt so the responder can analyse logs with
# ZERO file access (it's sandboxed to scripts/ without an approve UI). Kept small
# so many-selected logs + history don't balloon the prompt.
LOG_TAIL_LINES = 400
LOG_MAX_CHARS = 2500
# Cap the chat-history portion of the prompt; older detail is covered by the
# rolling summary, so this keeps the total prompt bounded.
HISTORY_MAX_CHARS = 12000


def _repo_root() -> str:
    try:
        return str(main_repo_root())
    except Exception:
        return "/root/code/remote_manufacturing"


def _run_claude(prompt: str, timeout: int = CLAUDE_TIMEOUT_SECONDS) -> dict:
    """Run `claude -p` with skip-permissions + repo cwd.

    Returns a structured result so callers can distinguish outcomes:
      {"status": "ok"|"timeout"|"error"|"empty", "out": str, "err": str}

    --dangerously-skip-permissions (like the fleet agents) so it never hits a
    permission wall with no approve UI; cwd = repo root so any file it does
    touch resolves and isn't blocked.
    """
    try:
        proc = subprocess.run(
            [CLAUDE_BIN, "--dangerously-skip-permissions", "-p", prompt],
            capture_output=True, text=True, timeout=timeout, cwd=_repo_root(),
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "out": "", "err": "", "code": None}
    except FileNotFoundError:
        return {"status": "error", "out": "", "err": "claude CLI not found", "code": None}
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    code = proc.returncode
    if code != 0:
        return {"status": "error", "out": out, "err": err or "(no stderr)", "code": code}
    if not out:
        # exit 0 but empty stdout — capture stderr even here so the cause shows.
        return {"status": "empty", "out": "", "err": err, "code": code}
    return {"status": "ok", "out": out, "err": err, "code": code}


def _log_responder_failure(chat_id, outcome: str, code, stderr: str,
                           prompt_len: int, timeout: int) -> None:
    """Append a diagnosable record of a failed responder call to
    state_dir()/logs/responder-errors.log (best-effort, never raises)."""
    try:
        d = state_dir() / "logs"
        d.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        one_line = (stderr or "none").replace("\n", " ")[:800]
        with open(d / "responder-errors.log", "a") as f:
            f.write(f"[{ts}] chat={chat_id} outcome={outcome} exit={code} "
                    f"prompt_chars={prompt_len} timeout={timeout}s stderr={one_line}\n")
    except Exception:
        pass


def _task_log_text(task: dict) -> Optional[Tuple[str, str]]:
    """Return (log_name, tail_text) for a task's pane log, or None.

    Uses the stamped ``log_path`` or a matching ``<id>-*.log`` in the logs dir.
    Content is fed into the prompt (not read by the model) so no file access is
    needed. ANSI-stripped + bounded so the prompt stays reasonable.
    """
    try:
        from orchestrator import logsvc
    except Exception:
        return None
    name = task.get("log_path")
    if name:
        name = os.path.basename(name)
    if not name:
        tid = task.get("id", "")
        try:
            for entry in logsvc.list_logs():
                nm = entry.get("name", "")
                if nm.startswith(f"{tid}-") and nm.endswith(".log"):
                    name = nm
                    break
        except Exception:
            name = None
    if not name:
        return None
    txt = logsvc.read_log(name, tail=LOG_TAIL_LINES)
    if not txt:
        return None
    if len(txt) > LOG_MAX_CHARS:
        txt = "…(truncated)…\n" + txt[-LOG_MAX_CHARS:]  # keep the most recent tail
    return (name, txt)


def _why_text(task: dict) -> Optional[str]:
    status = task.get("status")
    if status == "failed":
        return "Failed — hit the quality/verification gate cutoff after repeated attempts."
    if status == "abandoned":
        return "Abandoned — task passed its deadline before completing."
    return None


def _render_task(task_id: str) -> str:
    t = taskdb.get(task_id)
    if t is None:
        return f"- {task_id}: (not found in the task store)"
    parts = [
        f"Task {t.get('id')}",
        f"  title:  {t.get('title', '')}",
        f"  status: {t.get('status', '')}",
        f"  kind:   {t.get('kind', '')}",
        f"  agent:  {t.get('agent') or '—'}",
        f"  reopens: {t.get('reopens', 0)}",
        f"  dispatch_attempts: {t.get('dispatch_attempts', 0)}",
    ]
    why = _why_text(t)
    if why:
        parts.append(f"  why:    {why}")
    detail = (t.get("detail") or "").strip()
    if detail:
        # Keep each task's detail bounded so many-selected doesn't explode.
        if len(detail) > 4000:
            detail = detail[:4000] + " …(truncated)"
        parts.append("  detail:")
        for line in detail.splitlines():
            parts.append("    " + line)
    # Feed the task's LOG content directly into the prompt so the responder can
    # analyse it without any file access (no permission wall / approve UI).
    log = _task_log_text(t)
    if log:
        name, txt = log
        parts.append(f"  LOG for {t.get('id')} ({name}, last {LOG_TAIL_LINES} lines, ANSI-stripped):")
        for line in txt.splitlines():
            parts.append("    " + line)
    return "\n".join(parts)


def build_prompt(chat_id: int, user_text: str, task_ids: List[str],
                 attachments: Optional[List[dict]] = None,
                 system_snapshot: Optional[str] = None) -> str:
    task_ids = list(task_ids or [])
    if task_ids:
        tasks_block = "\n\n".join(_render_task(tid) for tid in task_ids)
        selected = (
            f"The user has SELECTED these {len(task_ids)} task(s) to talk about:\n\n"
            f"{tasks_block}"
        )
    else:
        selected = "The user has not selected any specific tasks for this message."

    history = chatdb.build_context(chat_id, max_message_chars=HISTORY_MAX_CHARS).strip()
    history_block = (
        f"Conversation so far:\n{history}\n\n" if history else ""
    )

    # Attachments: `claude -p` reads images referenced with @<abspath>, so pass
    # image paths through directly (vision). Non-images are just named.
    attach_note = ""
    image_refs = ""
    atts = attachments or []
    if atts:
        names = ", ".join(a.get("orig") or a.get("name") for a in atts)
        attach_note = f"The user attached screenshot(s)/file(s): {names}.\n\n"
        paths = []
        for a in atts:
            p = chatdb.upload_path(chat_id, a.get("name", ""))
            if p and chatdb.is_image_name(a.get("name", "")):
                paths.append(f"@{p}")
        if paths:
            image_refs = "\n\nAttached image(s): " + " ".join(paths)

    snapshot_block = f"{system_snapshot.strip()}\n\n" if system_snapshot else ""

    return (
        "You are the orchestrator / coordinator assistant for a remote task queue. "
        "You have a coordinator's-eye view of the whole system (task counts, the "
        "running agent fleet, escalations). Help the operator understand and reason "
        "about the queue and the fleet — status, why tasks failed or were abandoned, "
        "what agents are doing, what to do next. Be concise and concrete, and refer "
        "to tasks by id when relevant.\n\n"
        f"{snapshot_block}"
        f"{selected}\n\n"
        f"{attach_note}"
        f"{history_block}"
        f"New user message: {user_text}"
        f"{image_refs}\n\n"
        "Reply as the assistant:"
    )


def respond(chat_id: int, user_text: str, task_ids: List[str],
            attachments: Optional[List[dict]] = None) -> str:
    """Run claude -p on the built prompt; return the reply (or an error string)."""
    # Full-system snapshot so the coordinator/assistant can answer about the
    # whole system (counts, fleet, escalations), not just the selected tasks.
    snapshot = None
    try:
        from orchestrator import agents_bridge
        snapshot = agents_bridge.system_snapshot()
    except Exception:
        snapshot = None
    prompt = build_prompt(chat_id, user_text, task_ids, attachments, system_snapshot=snapshot)
    try:
        from orchestrator.config import cfg as _cfg
        timeout = int(_cfg("chat_claude_timeout", CLAUDE_TIMEOUT_SECONDS))
    except Exception:
        timeout = CLAUDE_TIMEOUT_SECONDS
    prompt_len = len(prompt)
    r = _run_claude(prompt, timeout=timeout)
    if r["status"] == "ok":
        return r["out"]
    # Every non-ok outcome: log a diagnosable record + surface the REAL cause.
    _log_responder_failure(chat_id, r["status"], r.get("code"), r.get("err", ""),
                           prompt_len, timeout)
    if r["status"] == "timeout":
        return (f"(responder timed out after {timeout}s — prompt was ~{prompt_len} chars; "
                "ask shorter or deselect the big log)")
    if r["status"] == "error":
        code = r.get("code")
        code_s = code if code is not None else "n/a"
        return f"(responder error: exit {code_s} — {(r.get('err') or 'no stderr')[:400]})"
    # empty: exit 0 but no stdout — include stderr + exit + prompt size.
    code = r.get("code")
    code_s = code if code is not None else "0"
    return (f"(responder returned empty; stderr: {(r.get('err') or 'none')[:400]}; "
            f"exit {code_s}; prompt ~{prompt_len} chars)")


def roll_summary(chat_id: int) -> bool:
    """Fold any newly-archived (overflow) messages into the chat's running
    summary via claude -p, keeping ONLY important points. Returns True if the
    summary was updated. Bounded to <= 4000 chars (enforced by chatdb).
    """
    rows = chatdb.get_unsummarized_archive(chat_id)
    if not rows:
        return False
    prev = chatdb.get_summary(chat_id)
    older = "\n".join(r.get("text", "") for r in rows)
    if len(older) > 14000:
        older = older[-14000:]  # bound the input we hand to claude
    prompt = (
        "You maintain a running SUMMARY of an ongoing operator<->orchestrator chat "
        "about a task queue. Fold the OLDER MESSAGES below into the EXISTING SUMMARY. "
        "Keep ONLY important decisions, facts, task ids/context, and conclusions; drop "
        "greetings, small talk, and redundant text. Return ONLY the updated summary "
        "(no preamble), 3500 chars max.\n\n"
        f"EXISTING SUMMARY:\n{prev or '(none yet)'}\n\n"
        f"OLDER MESSAGES TO FOLD IN:\n{older}\n\nUpdated summary:"
    )
    r = _run_claude(prompt, timeout=90)
    updated = False
    if r["status"] == "ok" and r["out"]:
        chatdb.set_summary(chat_id, r["out"][:4000])
        updated = True
    elif r["status"] != "ok":
        _log_responder_failure(chat_id, f"summary_{r['status']}", r.get("code"),
                               r.get("err", ""), len(prompt), 90)
    # Mark processed regardless (raw text stays in the archive table) so we never
    # re-summarise the same rows unboundedly.
    chatdb.mark_archive_summarized(chat_id, [r["id"] for r in rows])
    return updated
