"""Full command-level logging for agents.

The tmux pane log (``logs.start_pane_log``) only captures the rendered Claude
Code TUI, which collapses tool calls to one-line summaries ("Ran 2 shell
commands") — the actual command strings and their stdout/stderr never make it
into ``.orchestrator/logs/<task>-<agent>.log``.

Claude Code's own per-session transcript (``~/.claude/projects/<enc-cwd>/*.jsonl``)
records every tool call verbatim: the ``tool_use`` (Bash command + description,
Edit/Write file path, …) and its ``tool_result`` (stdout/stderr/interrupted).
This module renders that black box into a readable, append-only companion log:

    .orchestrator/logs/<task>-<agent>.commands.log

It is regenerated idempotently from the transcript (guarded by the transcript's
mtime) so the supervisor loop can call it every tick cheaply. Stdlib only.
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.paths import normalize_agent_id
from orchestrator.logs import _log_dir, task_log_path

try:
    from orchestrator.logsvc import strip_ansi
except Exception:  # pragma: no cover - defensive
    def strip_ansi(t: Optional[str]) -> str:
        return t or ""

# Bound a single tool result so one giant build log can't blow up the file.
_MAX_OUTPUT_CHARS = 12000
_MAX_OUTPUT_LINES = 240


# --------------------------------------------------------------------------- #
# Locating the agent's active transcript
# --------------------------------------------------------------------------- #
def _projects_root() -> Path:
    return Path(os.path.expanduser("~/.claude/projects"))


def project_dirs_for_agent(agent_id: str) -> List[Path]:
    """Claude Code encodes the cwd into the project dir name (``/`` and ``.`` ->
    ``-``). An agent runs in ``…/.claude/worktrees/agent-<id>``, so the dir name
    ends with ``agent-<id>``. Glob for it rather than reconstructing the exact
    encoding (robust to encoding quirks)."""
    aid = normalize_agent_id(agent_id)
    root = _projects_root()
    if not root.is_dir():
        return []
    hits = [Path(p) for p in glob.glob(str(root / f"*agent-{aid}"))]
    return [p for p in hits if p.is_dir()]


def active_transcript(agent_id: str) -> Optional[Path]:
    """Newest ``.jsonl`` across the agent's project dir(s) = its live session."""
    newest: Optional[Path] = None
    newest_m = -1.0
    for d in project_dirs_for_agent(agent_id):
        for p in d.glob("*.jsonl"):
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m > newest_m:
                newest_m, newest = m, p
    return newest


# --------------------------------------------------------------------------- #
# Rendering the transcript into a command history
# --------------------------------------------------------------------------- #
def _hhmmss(ts: Optional[str]) -> str:
    # ISO like "2026-07-11T03:18:15.922Z" -> "03:18:15"; best-effort.
    if isinstance(ts, str) and len(ts) >= 19 and ts[10] == "T":
        return ts[11:19]
    return "--:--:--"


def _trim(text: str) -> str:
    text = strip_ansi(text)
    lines = text.splitlines()
    clipped = False
    if len(lines) > _MAX_OUTPUT_LINES:
        lines = lines[:_MAX_OUTPUT_LINES]
        clipped = True
    out = "\n".join(lines)
    if len(out) > _MAX_OUTPUT_CHARS:
        out = out[:_MAX_OUTPUT_CHARS]
        clipped = True
    if clipped:
        out += "\n… [truncated]"
    return out


def _result_text(content: Any, tur: Any) -> Tuple[str, bool]:
    """Best-effort (output_text, is_error) from a tool_result + toolUseResult."""
    err = False
    if isinstance(tur, dict):
        if tur.get("interrupted"):
            err = True
        parts: List[str] = []
        so = tur.get("stdout")
        se = tur.get("stderr")
        if so:
            parts.append(str(so))
        if se:
            parts.append("[stderr]\n" + str(se))
        if parts:
            return "\n".join(parts), err
    # Fall back to the content the model saw.
    if isinstance(content, str):
        return content, err
    if isinstance(content, list):
        chunks = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    chunks.append(str(c.get("text", "")))
                if c.get("is_error"):
                    err = True
        return "\n".join(chunks), err
    return "", err


def _render_tool_use(name: str, inp: Dict[str, Any]) -> Tuple[str, bool]:
    """(header_line, is_bash). Bash gets full command; others a concise 1-liner."""
    if name == "Bash":
        desc = inp.get("description")
        cmd = str(inp.get("command", "")).rstrip()
        head = "$ " + cmd
        if desc:
            head = f"# {desc}\n{head}"
        return head, True
    if name in ("Edit", "Write", "NotebookEdit"):
        fp = inp.get("file_path") or inp.get("notebook_path") or "?"
        extra = " (replace_all)" if inp.get("replace_all") else ""
        return f"[{name}] {fp}{extra}", False
    if name in ("Read", "Grep", "Glob"):
        key = inp.get("file_path") or inp.get("pattern") or inp.get("path") or ""
        return f"[{name}] {key}", False
    # Generic: name + compact input.
    try:
        compact = json.dumps(inp, ensure_ascii=False)
    except Exception:
        compact = str(inp)
    if len(compact) > 200:
        compact = compact[:200] + "…"
    return f"[{name}] {compact}", False


def render(jsonl_path: Path) -> str:
    """Render a transcript file into a readable command/tool history."""
    pending: Dict[str, Dict[str, Any]] = {}  # tool_use_id -> {ts,name,input}
    blocks: List[str] = []
    try:
        fh = open(jsonl_path, "r", errors="replace")
    except OSError as e:
        return f"(transcript unavailable: {e})\n"
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            msg = d.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            ts = d.get("timestamp")
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    tid = c.get("id")
                    if tid:
                        pending[tid] = {"ts": ts, "name": c.get("name", "?"),
                                        "input": c.get("input") or {}}
                elif c.get("type") == "tool_result":
                    tid = c.get("tool_use_id")
                    u = pending.pop(tid, None)
                    if u is None:
                        continue  # result whose tool_use predates this file
                    head, is_bash = _render_tool_use(u["name"], u["input"])
                    out, err = _result_text(c.get("content"), d.get("toolUseResult"))
                    stamp = _hhmmss(u["ts"])
                    flag = "  ✗ ERROR" if err else ""
                    sep = "─" * 60
                    body = _trim(out).rstrip()
                    block = f"{sep}\n[{stamp}] {head}{flag}"
                    if is_bash or body:
                        block += "\n" + (body if body else "(no output)")
                    blocks.append(block)
    if not blocks:
        return "(no completed tool calls in transcript yet)\n"
    return "\n".join(blocks) + "\n"


# --------------------------------------------------------------------------- #
# Public: write / refresh the companion command log
# --------------------------------------------------------------------------- #
def commands_log_path(task_id: str, agent_id: str) -> Path:
    return task_log_path(task_id, agent_id).with_suffix(".commands.log")


def _note_failure(agent_id: str, task_id: str, reason: str) -> None:
    """Record a mirror failure so a frozen command log is never invisible.

    Appends one line to ``.orchestrator/logs/cmdlog-errors.log``. Best-effort:
    logging must never itself raise into the supervisor tick."""
    try:
        from orchestrator.logsvc import logs_dir
        p = logs_dir() / "cmdlog-errors.log"
        with open(p, "a") as fh:
            fh.write(f"agent={normalize_agent_id(agent_id)} task={task_id} reason={reason}\n")
    except Exception:
        pass


def mirror(agent_id: str, task_id: str, *, force: bool = False) -> Optional[str]:
    """Regenerate ``<task>-<agent>.commands.log`` from the agent's live
    transcript. Cheap: skips the rewrite if the transcript hasn't changed since
    the last mirror (mtime sidecar). Best-effort; never raises. On failure it
    records the reason to ``cmdlog-errors.log`` so a stale log is diagnosable
    (a frozen command log used to be completely silent)."""
    try:
        tpath = active_transcript(agent_id)
        if tpath is None:
            _note_failure(agent_id, task_id, "no_transcript_found")
            return None
        out = commands_log_path(task_id, agent_id)
        pos = out.with_suffix(".pos")  # "<transcript>\t<mtime>"
        m = tpath.stat().st_mtime
        stamp = f"{tpath}\t{m}"
        if not force and pos.is_file():
            try:
                if pos.read_text().strip() == stamp:
                    return str(out)
            except OSError:
                pass
        _log_dir()  # ensure dir exists
        header = (f"# Full tool/command history for task {task_id} / agent "
                  f"{normalize_agent_id(agent_id)}\n# source: {tpath.name}\n"
                  f"# (auto-generated from the Claude Code session transcript)\n\n")
        # A HANDOFF (for failed/abandoned tasks) is folded in at the very BOTTOM
        # so it's the first thing visible when the log opens at its tail.
        out.write_text(header + render(tpath) + _handoff_footer(task_id, agent_id))
        pos.write_text(stamp)
        return str(out)
    except Exception as e:
        _note_failure(agent_id, task_id, f"exception:{type(e).__name__}:{e}")
        return None


# --------------------------------------------------------------------------- #
# Handoff: a plain-language "what happened / next steps" summary appended to the
# BOTTOM of a failed/abandoned task's command log (and generated by claude -p).
# --------------------------------------------------------------------------- #
def handoff_path(task_id: str, agent_id: str) -> Path:
    return commands_log_path(task_id, agent_id).with_suffix(".handoff.txt")


def _handoff_footer(task_id: str, agent_id: str) -> str:
    hp = handoff_path(task_id, agent_id)
    try:
        if hp.is_file():
            body = hp.read_text().strip()
            if body:
                bar = "═" * 64
                return (f"\n\n{bar}\n  🤝 HANDOFF — what happened & what's left "
                        f"(auto-generated)\n{bar}\n{body}\n")
    except OSError:
        pass
    return ""


def write_handoff(agent_id: str, task_id: str, text: str) -> Optional[str]:
    """Persist a handoff summary and fold it into the command log's bottom."""
    try:
        _log_dir()
        handoff_path(task_id, agent_id).write_text((text or "").strip() + "\n")
        return mirror(agent_id, task_id, force=True)  # re-render so it appears at the tail
    except Exception as e:
        _note_failure(agent_id, task_id, f"handoff_write:{type(e).__name__}:{e}")
        return None


def generate_handoff(agent_id: str, task_id: str, status: str,
                     resolution: str = "", reasons: Optional[List[str]] = None,
                     timeout: int = 150) -> str:
    """Run claude -p over the agent's command history to produce a concise handoff.

    Best-effort: returns a diagnostic string on failure (never raises), so the
    footer always has *something* explaining the outcome."""
    import subprocess
    from orchestrator.paths import main_repo_root
    cl = commands_log_path(task_id, agent_id)
    try:
        hist = cl.read_text()[-9000:]
    except OSError:
        hist = "(no command log captured)"
    reasons_s = "; ".join(str(r) for r in (reasons or [])[:5]) or "(none)"
    prompt = (
        f"You are writing a HANDOFF note for the next engineer who will pick up "
        f"task {task_id}, which ended as {status.upper()}.\n"
        f"Recorded resolution: {resolution or '(none)'}\n"
        f"Gate/blocker reasons: {reasons_s}\n\n"
        f"The agent's tool/command history (tail):\n{hist}\n\n"
        "Write a concise handoff in Markdown (<= 12 lines, no preamble):\n"
        "- What the agent was trying to do\n"
        "- What it actually changed (files/functions)\n"
        "- What it verified (and how)\n"
        "- WHERE IT GOT STUCK / why it failed\n"
        "- Concrete NEXT STEPS to finish the task"
    )
    bin_path = "/root/.local/bin/claude"
    try:
        p = subprocess.run(
            [bin_path, "-p", "--dangerously-skip-permissions"],
            input=prompt, capture_output=True, text=True, timeout=timeout,
            cwd=str(main_repo_root()),
        )
        out = (p.stdout or "").strip()
        if out:
            return out
        return (f"(handoff could not be generated — claude returned empty; "
                f"stderr: {(p.stderr or 'none')[:200]}). Resolution: {resolution}")
    except subprocess.TimeoutExpired:
        return (f"(handoff generation timed out after {timeout}s). "
                f"Resolution: {resolution}")
    except FileNotFoundError:
        return f"(handoff generator unavailable: claude CLI not found). Resolution: {resolution}"
    except Exception as e:  # pragma: no cover
        return f"(handoff generation error: {e}). Resolution: {resolution}"


def spawn_handoff(agent_id: str, task_id: str, status: str,
                  resolution: str = "", reasons: Optional[List[str]] = None) -> None:
    """Generate + store a handoff in a BACKGROUND thread so the supervisor tick
    never blocks on claude -p. Captures the full command history first."""
    import threading

    def _run() -> None:
        try:
            mirror(agent_id, task_id, force=True)  # capture the complete history
            text = generate_handoff(agent_id, task_id, status, resolution, reasons)
            write_handoff(agent_id, task_id, text)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def _main(argv: Optional[List[str]] = None) -> int:
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 3 and argv[0] in ("mirror", "backfill"):
        agent, task = argv[1], argv[2]
        p = mirror(agent, task, force=True)
        print(p or "(no transcript found for agent %s)" % agent)
        return 0 if p else 1
    print("usage: python3 -m orchestrator.cmdlog mirror <agent> <task>")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
