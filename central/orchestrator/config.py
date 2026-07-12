"""Central, editable orchestrator settings (stdlib only).

Resolution order for every tunable (be consistent):
    .orchestrator/config.json  (written by the Settings UI)  >  env (ORCH_*)  >  default

So a value edited in the UI (config.json) is authoritative and takes effect on
the next use, while any pre-existing ORCH_* env var still works as a fallback.

Read a value with ``cfg(key, default)`` AT USE TIME (not import time) so edits
apply live. Write with ``set_cfg`` / ``set_many`` (atomic).

``SETTINGS`` is the registry the /settings API + UI render: each row carries a
plain-English ``description``, its ``group``, min/max, and whether a change is
``live`` or needs a ``restart``.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from orchestrator.paths import ensure_state_dirs, state_dir


def config_path() -> str:
    override = os.getenv("ORCH_CONFIG_PATH")
    if override:
        return override
    return str(state_dir() / "config.json")


# ---- registry ----------------------------------------------------------------
# applies: "live" (picked up on the next tick/task/gate) | "restart" (needs a
# service restart). The description spells out any "next task/gate" nuance.
SETTINGS: List[Dict[str, Any]] = [
    # ── Resources / governor ──
    {"key": "high_load_ratio", "default": 1.8, "type": "float", "group": "Resources",
     "env": "ORCH_HIGH_LOAD_RATIO", "min": 0.1, "max": 8.0, "applies": "live",
     "description": "Throttle: pause spawning new agents when the 1-min load average / CPU count exceeds this. Higher tolerates more load before throttling."},
    {"key": "low_load_ratio", "default": 1.4, "type": "float", "group": "Resources",
     "env": "ORCH_LOW_LOAD_RATIO", "min": 0.1, "max": 8.0, "applies": "live",
     "description": "Recovery: resume paused agents once load / CPU drops back below this."},
    {"key": "min_mem_mb", "default": 2000, "type": "int", "group": "Resources",
     "env": "ORCH_MIN_MEM_MB", "min": 128, "max": 256000, "applies": "live",
     "description": "Refuse to spawn or resume agents when available RAM (MB) is below this."},
    {"key": "max_active", "default": 3, "type": "int", "group": "Resources",
     "env": "ORCH_MAX_ACTIVE", "min": 1, "max": 64, "applies": "live",
     "description": "Maximum number of agents allowed to work at the same time."},
    {"key": "min_fix_backlog", "default": 50, "type": "int", "group": "Resources",
     "env": "ORCH_MIN_FIX_BACKLOG", "min": 0, "max": 1000, "applies": "live",
     "description": "Keep at least this many queued fix-tasks; auto-discovery refills the backlog when it drops below."},

    # ── Task caps ──
    {"key": "task_deadline_seconds", "default": 7200, "type": "int", "group": "Caps",
     "env": "ORCH_TASK_DEADLINE_SECONDS", "min": 60, "max": 86400, "applies": "live",
     "description": "Wall-clock budget a task may run before it is abandoned (seconds). Applies to the next dispatched task."},
    {"key": "max_reopens", "default": 3, "type": "int", "group": "Caps",
     "env": "ORCH_MAX_REOPENS", "min": 0, "max": 20, "applies": "live",
     "description": "How many times the gate may REOPEN a task before it is failed. Applies to the next supervise tick."},
    {"key": "max_dispatch_attempts", "default": 3, "type": "int", "group": "Caps",
     "env": "ORCH_MAX_DISPATCH_ATTEMPTS", "min": 1, "max": 20, "applies": "live",
     "description": "How many agent-start attempts before a task is failed. Applies to the next dispatch pass."},
    {"key": "max_stuck_ticks", "default": 3, "type": "int", "group": "Caps",
     "env": "ORCH_MAX_STUCK_TICKS", "min": 1, "max": 50, "applies": "live",
     "description": "Consecutive stuck/error supervisor ticks a task may accumulate before it is failed."},

    # ── Gate ──
    {"key": "gate_build_timeout", "default": 600, "type": "int", "group": "Gate",
     "env": "ORCH_GATE_BUILD_TIMEOUT", "min": 30, "max": 3600, "applies": "live",
     "description": "Max seconds for the build step during gate verification. Applies to the next gate."},
    {"key": "gate_typecheck_timeout", "default": 300, "type": "int", "group": "Gate",
     "env": "ORCH_GATE_TYPECHECK_TIMEOUT", "min": 30, "max": 3600, "applies": "live",
     "description": "Max seconds for the typecheck step during gate verification. Applies to the next gate."},
    {"key": "gate_llm_review_timeout", "default": 240, "type": "int", "group": "Gate",
     "env": "ORCH_GATE_LLM_TIMEOUT", "min": 30, "max": 1200, "applies": "live",
     "description": "Max seconds for the LLM code review during the gate. Applies to the next gate."},

    # ── Chat ──
    {"key": "chat_claude_timeout", "default": 240, "type": "int", "group": "Chat",
     "env": "ORCH_CHAT_CLAUDE_TIMEOUT", "min": 30, "max": 1200, "applies": "live",
     "description": "Max seconds the /remote chat responder waits for `claude -p` before timing out."},
    {"key": "chat_history_cap", "default": 20000, "type": "int", "group": "Chat",
     "env": "ORCH_CHAT_HISTORY_CAP", "min": 2000, "max": 100000, "applies": "live",
     "description": "Active chat context budget in characters; older messages are summarized/archived past this."},

    # ── Loop ──
    {"key": "loop_interval_seconds", "default": 30, "type": "int", "group": "Loop",
     "env": "ORCH_LOOP_INTERVAL", "min": 2, "max": 3600, "applies": "restart",
     "description": "Supervisor loop fallback interval (seconds). Requires a service restart to take effect."},
]

_BY_KEY: Dict[str, Dict[str, Any]] = {s["key"]: s for s in SETTINGS}


def _load() -> Dict[str, Any]:
    try:
        with open(config_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _coerce(spec: Optional[Dict[str, Any]], value: Any) -> Any:
    t = (spec or {}).get("type")
    try:
        if t == "int":
            return int(float(value))
        if t == "float":
            return float(value)
    except (TypeError, ValueError):
        return value
    return value


def cfg(key: str, default: Any = None) -> Any:
    """Resolve a setting: config.json > env(ORCH_*) > registry default > passed default."""
    spec = _BY_KEY.get(key)
    data = _load()
    if key in data and data[key] is not None:
        return _coerce(spec, data[key])
    if spec:
        env = spec.get("env")
        if env and os.getenv(env) not in (None, ""):
            return _coerce(spec, os.getenv(env))
        if "default" in spec:
            return spec["default"]
    return default


def _atomic_write(data: Dict[str, Any]) -> None:
    ensure_state_dirs()
    path = config_path()
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


class SettingError(ValueError):
    pass


def _validate(key: str, value: Any) -> Any:
    spec = _BY_KEY.get(key)
    if spec is None:
        raise SettingError(f"unknown setting '{key}'")
    v = _coerce(spec, value)
    if spec["type"] in ("int", "float") and not isinstance(v, (int, float)):
        raise SettingError(f"'{key}' must be a number")
    lo, hi = spec.get("min"), spec.get("max")
    if lo is not None and v < lo:
        raise SettingError(f"'{key}' must be >= {lo}")
    if hi is not None and v > hi:
        raise SettingError(f"'{key}' must be <= {hi}")
    return v


def set_cfg(key: str, value: Any) -> Any:
    v = _validate(key, value)
    data = _load()
    data[key] = v
    _atomic_write(data)
    return v


def set_many(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Validate all first (atomic-ish), then write once. Raises on any invalid."""
    validated = {k: _validate(k, val) for k, val in updates.items()}
    data = _load()
    data.update(validated)
    _atomic_write(data)
    return validated


def registry() -> List[Dict[str, Any]]:
    """The registry with each row's CURRENT resolved value, for the API/UI."""
    out = []
    for s in SETTINGS:
        out.append({
            "key": s["key"], "group": s["group"], "type": s["type"],
            "default": s["default"], "value": cfg(s["key"]),
            "min": s.get("min"), "max": s.get("max"),
            "applies": s["applies"], "description": s["description"],
            "env": s.get("env"),
        })
    return out


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "get":
        print(json.dumps(registry(), indent=2))
    else:
        print("config at", config_path())
