"""Tier-1 shared memory — an append-only LEARNINGS.md every agent imports.

One shared file at ~/.claude/LEARNINGS.md (absolute path so ALL worktrees import
the SAME file via `@~/.claude/LEARNINGS.md` in CLAUDE.md). Appends are serialized
with an exclusive flock so many agents writing at once never lose a write.

Keep it pruned (<~200 lines) — imported files load fully into every agent's
context at launch.

CLI:
  python3 -m orchestrator.learn append "note text" [--agent X] [--tag cad]
  python3 -m orchestrator.learn read
  python3 -m orchestrator.learn path
"""

from __future__ import annotations

import argparse
import fcntl
import time
from pathlib import Path
from typing import List, Optional


def learnings_path() -> Path:
    return Path.home() / ".claude" / "LEARNINGS.md"


def _ensure_header(f) -> None:
    f.seek(0, 2)  # end
    if f.tell() == 0:
        f.write("# Shared Agent Learnings\n\n"
                "Append-only, cross-agent memory. Each agent imports this via "
                "`@~/.claude/LEARNINGS.md`. Keep concise; prune stale notes.\n\n")


def append(note: str, *, agent: Optional[str] = None, tag: Optional[str] = None,
           now: Optional[float] = None) -> str:
    note = (note or "").strip()
    if not note:
        return ""
    path = learnings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now if now is not None else time.time()))
    meta = " ".join(x for x in (f"`{agent}`" if agent else "", f"#{tag}" if tag else "") if x)
    line = f"- **[{stamp}]** {meta + ' — ' if meta else ''}{note}\n"
    # Exclusive lock for the whole read-modify-append so concurrent writers queue.
    with open(path, "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            _ensure_header(f)
            f.write(line)
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return line.strip()


def read() -> str:
    path = learnings_path()
    return path.read_text() if path.exists() else ""


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator.learn")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_app = sub.add_parser("append")
    p_app.add_argument("note")
    p_app.add_argument("--agent")
    p_app.add_argument("--tag")
    sub.add_parser("read")
    sub.add_parser("path")

    args = parser.parse_args(argv)
    if args.cmd == "append":
        print(append(args.note, agent=args.agent, tag=args.tag))
    elif args.cmd == "read":
        print(read())
    elif args.cmd == "path":
        print(learnings_path())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
