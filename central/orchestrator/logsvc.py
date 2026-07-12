"""Log listing / tail / search / live-stream for the /remote Logs tab.

Sources:
  * per-task pane logs: ``state_dir()/logs/*.log`` (heavy ANSI — stripped)
  * a synthetic "orchestrator" log = the systemd journal of
    ``cnc-orchestrator.service`` (journal prefix stripped)

Stdlib only (subprocess for journalctl). Live streaming is driven by the HTTP
handler; this module provides the line generators + tail/search helpers.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from orchestrator.paths import state_dir

ORCH_LOG_NAME = "orchestrator"
JOURNAL_UNIT = "cnc-orchestrator.service"

# Strip OSC, CSI/other escape sequences, charset selectors, and lone control
# chars (keep \t and \n) so TUI pane captures become best-effort readable.
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"      # OSC ... BEL/ST
    r"|\x1b[@-_][0-?]*[ -/]*[@-~]"            # CSI + other Fe escapes
    r"|\x1b[()][0-9A-Za-z]"                   # charset selectors  ESC ( B
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"      # C0 controls except \t \n
)

_JOURNAL_PREFIX_RE = re.compile(
    r"^[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\S+\s+[^:]+:\s?"
)


def strip_ansi(text: Optional[str]) -> str:
    return _ANSI_RE.sub("", text or "")


def _strip_journal_prefix(line: str) -> str:
    return _JOURNAL_PREFIX_RE.sub("", line)


def logs_dir() -> Path:
    return state_dir() / "logs"


def list_logs() -> List[Dict[str, Any]]:
    """Available logs: the orchestrator journal first, then *.log by recency."""
    out: List[Dict[str, Any]] = [{
        "name": ORCH_LOG_NAME, "size": None, "mtime": time.time(), "kind": "journal",
    }]
    d = logs_dir()
    if d.exists():
        files = []
        for p in d.glob("*.log"):
            try:
                st = p.stat()
            except OSError:
                continue
            # Distinguish the READABLE command history (rendered from the agent's
            # session transcript — verbatim commands + stdout/stderr) from the raw
            # tmux pane capture (collapsed ANSI TUI, mostly noise). The UI defaults
            # to and highlights "commands"; "pane" is the raw fallback.
            name = p.name
            kind = "commands" if name.endswith(".commands.log") else "pane"
            files.append({"name": name, "size": st.st_size, "mtime": st.st_mtime, "kind": kind})
        # Meaningful command logs first, then raw pane logs; each group by recency.
        files.sort(key=lambda x: (0 if x["kind"] == "commands" else 1, -x["mtime"]))
        out.extend(files)
    return out


def _safe_log_path(name: str) -> Optional[Path]:
    base = os.path.basename(name or "")
    if not base.endswith(".log"):
        return None
    p = logs_dir() / base
    return p if p.is_file() else None


def _tail_file(p: Path, n: int) -> str:
    """Return the last ``n`` lines of a file without reading it all."""
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            data = b""
            block = 65536
            while size > 0 and data.count(b"\n") <= n:
                step = min(block, size)
                size -= step
                f.seek(size)
                data = f.read(step) + data
        text = data.decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-n:])


def _journal_tail(n: int) -> str:
    try:
        p = subprocess.run(
            ["journalctl", "-u", JOURNAL_UNIT, "-n", str(n), "--no-pager", "-o", "short"],
            capture_output=True, text=True, timeout=15,
        )
        return "\n".join(_strip_journal_prefix(l) for l in p.stdout.splitlines())
    except Exception as e:  # pragma: no cover
        return f"(journal unavailable: {e})"


def read_log(name: str, tail: int = 500, q: Optional[str] = None) -> Optional[str]:
    """Tail + optional case-insensitive substring filter; ANSI stripped."""
    tail = max(1, min(int(tail or 500), 50000))
    if name == ORCH_LOG_NAME:
        text = _journal_tail(tail)
    else:
        p = _safe_log_path(name)
        if p is None:
            return None
        text = strip_ansi(_tail_file(p, tail))
    if q:
        ql = q.lower()
        text = "\n".join(l for l in text.splitlines() if ql in l.lower())
    return text


def read_log_window(name: str, limit: int = 500, before: int = 0,
                    q: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """A window of log lines for the viewer's open-at-bottom + scroll-up paging.

    ``before`` = how many newest lines the client already has. Returns the
    ``limit`` lines immediately OLDER than those (for prepend), or the newest
    ``limit`` when ``before`` is 0 (initial open). ``has_more`` is True when
    older lines beyond this window still exist. Lines are ANSI-stripped.
    """
    limit = max(1, min(int(limit or 500), 5000))
    before = max(0, int(before or 0))
    want = before + limit
    if name == ORCH_LOG_NAME:
        lines = _journal_tail(want).splitlines()
    else:
        p = _safe_log_path(name)
        if p is None:
            return None
        lines = strip_ansi(_tail_file(p, want)).splitlines()
    # `lines` = the last `want` lines (oldest→newest). The client already holds
    # the last `before`; the older chunk is everything before that.
    has_more = len(lines) >= want  # a full block came back → more likely exists above
    if before > 0:
        chunk = lines[: max(0, len(lines) - before)][-limit:]
    else:
        chunk = lines[-limit:]
    if q:
        ql = q.lower()
        chunk = [l for l in chunk if ql in l.lower()]
    return {"lines": chunk, "has_more": has_more}


def write_remote_log(name: str, content: str) -> bool:
    """Persist a log PUSHED by a remote worker into central's logs dir, so the
    /remote UI can show it like any local log. Guards against path traversal;
    only ``*.log`` basenames are accepted. Returns False on a bad name/content."""
    base = os.path.basename(name or "")
    if not base.endswith(".log") or "/" in (name or "") or not isinstance(content, str):
        return False
    d = logs_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        (d / base).write_text(content)
        return True
    except OSError:
        return False


def is_valid_log(name: str) -> bool:
    return name == ORCH_LOG_NAME or _safe_log_path(name) is not None


# ---- live streaming generators ----------------------------------------------
def stream_lines(name: str, should_stop: Callable[[], bool]) -> Iterator[str]:
    """Yield new lines as they arrive (journal -f, or a polled .log file)."""
    if name == ORCH_LOG_NAME:
        yield from _stream_journal(should_stop)
    else:
        p = _safe_log_path(name)
        if p is not None:
            yield from _stream_file(p, should_stop)


def _stream_journal(should_stop: Callable[[], bool]) -> Iterator[str]:
    proc = subprocess.Popen(
        ["journalctl", "-u", JOURNAL_UNIT, "-f", "-n", "50", "--no-pager", "-o", "short"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if should_stop():
                break
            yield _strip_journal_prefix(line.rstrip("\n"))
    finally:
        try:
            proc.terminate()
        except Exception:
            pass


def _stream_file(p: Path, should_stop: Callable[[], bool]) -> Iterator[str]:
    # Follow by byte offset (not a held file handle) so we correctly tail BOTH:
    #  * append-only logs (raw tmux pane capture) — size grows, read the delta;
    #  * REGENERATED logs (<task>-<agent>.commands.log, rewritten wholesale each
    #    supervisor tick with a stable prefix + new blocks) — reading the delta
    #    from the last offset yields exactly the newly-rendered commands.
    # On shrink (a new session truncated/replaced the file) reset to the start.
    try:
        pos = p.stat().st_size  # begin at current EOF: only emit NEW content
    except OSError:
        pos = 0
    idle = 0.0
    while not should_stop():
        try:
            size = p.stat().st_size
        except OSError:
            time.sleep(0.4)
            continue
        if size < pos:
            pos = 0  # file was replaced/truncated -> re-read from the top
        if size > pos:
            try:
                with open(p, "r", errors="replace") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
            except OSError:
                time.sleep(0.4)
                continue
            for line in chunk.splitlines():
                yield strip_ansi(line)
            idle = 0.0
        else:
            time.sleep(0.4)
            idle += 0.4
            if idle >= 15:  # periodic heartbeat so disconnects surface
                idle = 0.0
                yield "\0heartbeat"
