"""Fleet resilience — two self-healing powers for the central orchestrator.

1. APP AUTO-HEAL. Scouts discover bugs by DRIVING the real dev server (:5173).
   When that server breaks (vite optimize/HMR), scouts go blind and discovery
   stalls. A scout can now WAKE the orchestrator with `$ORCH app-broken "<why>"`;
   each tick we also self-check. On breakage we restart the dev server (rate-
   limited) and write a loud escalation to NOTIFICATIONS.md.

2. CLAUDE USAGE-LIMIT BACKOFF. When agents hit the usage/rate limit, dispatching
   more work is wasted — every task just fails and gets abandoned. We detect the
   limit in recent agent output, PAUSE dispatch for a backoff window, then auto-
   resume when the window passes. Nothing needs restarting.

State lives under .orchestrator/ (limit_pause.json, app_broken.flag, app_heal.json).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Optional

from orchestrator.paths import ensure_state_dirs, main_repo_root

APP_PORT = int(os.getenv("ORCH_APP_PORT", "5173"))
APP_URL = os.getenv("ORCH_APP_URL", f"http://localhost:{APP_PORT}/")
LIMIT_BACKOFF_S = max(60, int(os.getenv("ORCH_LIMIT_BACKOFF_MIN", "20")) * 60)
HEAL_COOLDOWN_S = max(60, int(os.getenv("ORCH_APP_HEAL_COOLDOWN_S", "300")))
# Safety margin added AFTER a parsed reset time before we wake the fleet, so we
# don't race the provider clock and wake a second too early (still limited).
RESET_SAFETY_S = max(0, int(os.getenv("ORCH_LIMIT_RESET_SAFETY_S", "120")))

# Signature of a REAL Claude usage/rate limit in agent output (mirrors the client
# worker). Deliberately specific — bare "429"/"rate limit" can appear in task
# content (coordinates, a task about rate-limiting) and must NOT pause the fleet.
# Includes the Claude Code TUI banners: "You've hit your weekly limit · resets 4am
# (UTC)" and "hit your session limit · resets 1:10am" plus the "/usage-credits" hint.
_LIMIT_RE = re.compile(
    r"usage limit reached|your limit will reset|"
    r"hit your (?:weekly|session|usage) limit|resets? .{0,20}\(utc\)|"
    r"/usage-credits|"
    r"rate_limit_error|overloaded_error|429 too many requests|"
    r"quota exceeded|insufficient credit",
    re.I,
)

# Pulls the reset clock time out of a limit banner:
#   "resets 4am (UTC)"  -> h=4  min=0  ampm=am  utc=True
#   "resets 1:10am"     -> h=1  min=10 ampm=am  utc=False
#   "your limit will reset at 11:30pm UTC" -> h=11 min=30 ampm=pm utc=True
_RESET_RE = re.compile(
    r"reset(?:s|\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)?\s*(\(?\s*utc\s*\)?)?",
    re.I,
)


def _parse_reset_epoch(text: str, now: float) -> Optional[float]:
    """Parse "resets <time> (UTC)" from a limit banner and return the epoch of the
    NEXT occurrence of that clock time (UTC if the banner says UTC, else local).

    Returns None if no reset time is present. For a WEEKLY cap the banner shows only
    the time (not the day), so this is a safe lower bound: if the fleet is still
    limited when it wakes, the next detection re-arms and re-parses — far better than
    thrashing every 20 minutes. Clamped to [now+60, now+8 days]."""
    import calendar
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    is_utc = bool(m.group(4))
    if hour > 23 or minute > 59:
        return None
    if ampm == "am":
        hour = 0 if hour == 12 else hour
    elif ampm == "pm":
        hour = 12 if hour == 12 else hour + 12
    if is_utc:
        g = time.gmtime(now)
        target = float(calendar.timegm((g.tm_year, g.tm_mon, g.tm_mday,
                                        hour, minute, 0, 0, 0, 0)))
    else:
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                              hour, minute, 0, 0, 0, -1))
    if target <= now:
        target += 86400.0  # already passed today -> next day
    # Clamp to a sane window.
    return min(max(target, now + 60.0), now + 8 * 86400.0)


def _sd() -> Path:
    return ensure_state_dirs()


def _pause_file() -> Path:
    return _sd() / "limit_pause.json"


def _heal_file() -> Path:
    return _sd() / "app_heal.json"


def _broken_flag() -> Path:
    return _sd() / "app_broken.flag"


def _notify(kind: str, detail: str) -> None:
    """Append a loud, human-readable line to NOTIFICATIONS.md (tailable)."""
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        with open(_sd() / "NOTIFICATIONS.md", "a") as f:
            f.write(f"- **[{stamp}] {kind}** — {detail}\n")
    except OSError:
        pass


# ── Claude usage-limit backoff ────────────────────────────────────────────────
def paused_until(now: Optional[float] = None) -> float:
    try:
        return float(json.loads(_pause_file().read_text()).get("until", 0))
    except (OSError, ValueError):
        return 0.0


def is_paused(now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    return now < paused_until(now)


def note_limit(source: str, now: Optional[float] = None,
               reset_hint: str = "") -> None:
    """Arm a dispatch pause. If ``reset_hint`` (the limit banner text) carries a real
    "resets <time> (UTC)", pause until THAT time (+safety margin); otherwise fall back
    to the fixed ~20-min backoff. This is what makes a WEEKLY cap wait until the actual
    reset instead of thrashing every 20 minutes."""
    now = time.time() if now is None else now
    parsed = _parse_reset_epoch(reset_hint, now) if reset_hint else None
    if parsed:
        until = parsed + RESET_SAFETY_S
        basis = "parsed reset time"
    else:
        until = now + LIMIT_BACKOFF_S
        basis = f"{LIMIT_BACKOFF_S // 60}min fallback backoff"
    try:
        _pause_file().write_text(json.dumps(
            {"until": until, "source": source, "ts": now,
             "basis": basis, "resumed": False}))
    except OSError:
        pass
    _notify(
        "claude_limit",
        f"usage limit hit ({source}); PAUSING dispatch via {basis}, "
        f"auto-resume at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(until))} "
        f"(will wake agent panes then).",
    )


def resume_fleet(now: Optional[float] = None) -> int:
    """Wake every running agent pane after a usage-limit pause elapses. A Claude
    session frozen at the limit does NOT self-resume — it sits at its prompt until
    something keystrokes it. We send a short nudge so it re-checks and continues its
    task. Returns the number of panes nudged."""
    try:
        from tmux_helper import list_sessions, send_keys
    except Exception:
        return 0
    msg = ("Your session was paused for a Claude usage limit which has now reset. "
           "Resume and continue your assigned task. If you have no active task or "
           "already finished it, report your status via the orchestrator signal CLI.")
    woke = 0
    try:
        sessions = list_sessions()
    except Exception:
        sessions = []
    for aid in sessions:
        if aid == "main":
            continue  # never nudge the human-facing main session
        try:
            if send_keys(aid, msg, send_enter=True):
                woke += 1
        except Exception:
            pass
    return woke


def _maybe_resume(now: float) -> None:
    """Once a pause's ``until`` passes, wake the fleet ONCE and mark it resumed."""
    try:
        data = json.loads(_pause_file().read_text())
    except (OSError, ValueError):
        return
    until = float(data.get("until", 0) or 0)
    if not until or data.get("resumed") or now < until:
        return
    woke = resume_fleet(now)
    data["resumed"] = True
    data["resumed_ts"] = now
    data["woke"] = woke
    try:
        _pause_file().write_text(json.dumps(data))
    except OSError:
        pass
    _notify("claude_resume",
            f"usage-limit pause elapsed; woke {woke} agent pane(s); dispatch re-enabled.")


def scan_for_limit(now: Optional[float] = None) -> bool:
    """If already paused, stay paused. Otherwise: if a just-elapsed pause hasn't woken
    the fleet yet, wake it; then scan RECENT agent command-logs for the usage-limit
    signature and, if found, arm a pause until the real reset time. Returns True if
    dispatch should stay paused this tick."""
    now = time.time() if now is None else now
    if is_paused(now):
        return True
    # Pause window elapsed but the frozen panes were never woken -> wake them now.
    _maybe_resume(now)
    try:
        from orchestrator.logsvc import logs_dir
        d = logs_dir()
    except Exception:
        return False
    try:
        logs = sorted(d.glob("*.commands.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return False
    for p in logs[:12]:
        try:
            if now - p.stat().st_mtime > 900:  # only logs touched in the last 15 min
                continue
            tail = p.read_text(errors="ignore")[-8000:]
        except OSError:
            continue
        if _LIMIT_RE.search(tail):
            note_limit(f"agent log {p.name}", now, reset_hint=tail)
            return True
    return False


# ── App auto-heal ─────────────────────────────────────────────────────────────
def report_app_broken(detail: str) -> None:
    """A scout's `$ORCH app-broken "<why>"` lands here — flag the app broken so the
    next orchestrator tick heals the dev server."""
    try:
        _broken_flag().write_text(json.dumps({"detail": detail, "ts": time.time()}))
    except OSError:
        pass
    _notify("app_broken", f"scout reported app broken: {detail}")


def _app_up() -> bool:
    try:
        with urllib.request.urlopen(APP_URL, timeout=5) as r:
            return 200 <= getattr(r, "status", 200) < 400
    except Exception:
        return False


def _port_listening() -> bool:
    try:
        out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True)
        return f":{APP_PORT}" in out.stdout
    except Exception:
        return False


def _last_heal() -> float:
    try:
        return float(json.loads(_heal_file().read_text()).get("ts", 0))
    except (OSError, ValueError):
        return 0.0


def heal_app(now: Optional[float] = None, reason: str = "") -> bool:
    """Restart the vite dev server on APP_PORT with a clean re-optimize. Rate-limited
    by HEAL_COOLDOWN_S so a flapping app can't cause a restart storm."""
    now = time.time() if now is None else now
    if now - _last_heal() < HEAL_COOLDOWN_S:
        return False
    root = str(main_repo_root())
    # Kill whatever currently holds APP_PORT.
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True)
        for line in out.stdout.splitlines():
            if f":{APP_PORT}" in line:
                m = re.search(r"pid=(\d+)", line)
                if m:
                    subprocess.run(["kill", m.group(1)])
    except Exception:
        pass
    time.sleep(2)
    # Restart dev:vite with a forced clean re-optimize, detached from us.
    try:
        logf = open(_sd() / "app_heal.out", "ab")
        subprocess.Popen(
            ["pnpm", "run", "dev:vite", "--", "--force", "--host"],
            cwd=root, stdout=logf, stderr=logf, start_new_session=True,
        )
    except Exception as e:
        _notify("app_heal_failed", f"could not start dev server: {e}")
        return False
    ok = False
    for _ in range(30):  # up to ~60s for it to bind + re-optimize
        time.sleep(2)
        if _port_listening() and _app_up():
            ok = True
            break
    try:
        _heal_file().write_text(json.dumps({"ts": now, "ok": ok, "reason": reason}))
    except OSError:
        pass
    _notify("app_heal", f"restarted dev server ({reason}) -> {'UP' if ok else 'STILL DOWN'}")
    return ok


def check_and_heal_app(now: Optional[float] = None) -> Optional[str]:
    """One tick of app-health. Heals if a scout flagged it broken, or if the port is
    down / the page won't load. Note: the subtle vite-504 (page 200 but deps fail) is
    only visible to a scout DRIVING the app — that's why the scout can flag it."""
    now = time.time() if now is None else now
    if _broken_flag().exists():
        try:
            _broken_flag().unlink()
        except OSError:
            pass
        healed = heal_app(now, reason="scout-reported")
        return f"heal(scout-reported)->{'up' if healed else 'down-or-cooldown'}"
    if not _port_listening() or not _app_up():
        healed = heal_app(now, reason="self-check")
        return f"heal(self-check)->{'up' if healed else 'down-or-cooldown'}"
    return None
