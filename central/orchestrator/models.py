"""Model + effort policy for the orchestrator's tiered workflow.

ONE Opus brain does all the judgment (triage, verify findings, assign work,
decide retries) and NEVER writes code. Every dev/QA task runs on Sonnet or Haiku
only — chosen per-task by the brain and SAVED on the task (``model`` + ``effort``)
so it travels to whichever machine claims it (central OR the remote client).

Levers (see also taskdb.update): task.model, task.effort.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

# ── The single Opus brain (the ONLY Opus in the system) ───────────────────────
BRAIN_MODEL = "claude-opus-4-8"
BRAIN_EFFORT = "high"

# ── Dev/QA tiers — Sonnet/Haiku ONLY; Opus is never assigned to worker tasks ───
SONNET = "claude-sonnet-5"
HAIKU = "claude-haiku-4-5-20251001"
# Anything that isn't one of these is treated as "not allowed for a worker".
WORKER_MODELS = (SONNET, HAIKU)

# Signals that a task needs the stronger worker (Sonnet, high effort): real
# geometry/CAM/coordinate reasoning, multi-step logic, or anything already tricky.
_REASONING_HINTS = (
    "rotat", "pivot", "transform", "matrix", "coordinate", "geometr", "gcode",
    "g-code", "toolpath", "cam", "offset", "snap", "intersect", "lasso",
    "marquee", "fence", "boolean", "mesh", "extrude", "fillet", "chamfer",
    "spline", "arc", "bbox", "bounding", "aabb", "projectpoint", "ellipse",
    "circle", "polyline", "triangle", "scale", "wasm", "manifold", "simulat",
)
# Signals a small, localized, mechanical change where Haiku (high effort) suffices.
_MECHANICAL_HINTS = (
    "header", "undefined", "label", "typo", "import", "unit conversion",
    "rename", "constant", "hardcode", "comment", "off-by-one", "string",
    "console.", "message text", "tooltip",
)


def assign_model_effort(task: Dict[str, Any]) -> Tuple[str, str]:
    """Pick (model, effort) for a dev/QA task per the rubric. Returns Sonnet/Haiku
    ONLY — never Opus. The brain calls this, then writes it onto the task so both
    central and the client honor it."""
    reopens = int(task.get("reopens", 0) or 0)
    attempts = int(task.get("dispatch_attempts", 0) or 0)
    # Already reopened/retried -> it's proven tricky: strongest worker.
    if reopens >= 1 or attempts >= 2:
        return SONNET, "high"
    text = (str(task.get("title", "")) + " " + str(task.get("detail", ""))).lower()
    if any(h in text for h in _REASONING_HINTS):
        return SONNET, "high"
    if any(h in text for h in _MECHANICAL_HINTS):
        return HAIKU, "high"
    # Default: quality-first. These CAD tasks are mostly logic, so prefer Sonnet.
    return SONNET, "high"


def sanitize_worker_model(model: str) -> str:
    """Guardrail (safety net ONLY): a worker may never run Opus. TRUST the brain's
    per-task assignment — only coerce an Opus (or missing) model down to Sonnet.
    The model is assigned onto the task at creation (assign_model_effort in
    taskdb.create), so this should almost never have to change anything."""
    if not model:
        return SONNET
    return SONNET if "opus" in model.lower() else model
