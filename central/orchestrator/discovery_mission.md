QA DISCOVERY — replenish the fix-task backlog to at least {MIN_BACKLOG} queued bugs.
There are currently {PENDING} queued fix-tasks; file at least {NEED} more (keep going
until the backlog reaches {MIN_BACKLOG}). You FIND bugs and FILE them — you do NOT fix product code.

ORCH = python3 /root/code/remote_manufacturing/.claude/skills/agent-manager/scripts/orchestrator.py

## Setup
- Load the `cnc-forge-cad` skill first (coordinate model + gotchas).
- Drive the REAL app on the running dev server http://localhost:5173 (reuse it; NEVER 8443).
  Dismiss the startup WhatToBuildModal first: poll elementsFromPoint(760,460) until the topmost
  element is #canvas-container (require 2 consecutive clear reads — it can re-mount).

## STEP 0 — APP HEALTH PREFLIGHT (do this FIRST, before any probing)
You depend on the app being alive. Before anything else, confirm it actually loads:
load http://localhost:5173/, dismiss the modal, and check the canvas mounts with NO console
errors and NO failed/504 requests (e.g. `504 (Outdated Optimize Dep)` on a /node_modules/.vite/
deps/* request — a classic vite break that leaves a white/blank screen).
IF THE APP IS BROKEN — do NOT waste your sweep flailing against a dead app. WAKE THE ORCHESTRATOR
to fix it, then stop:
  $ORCH app-broken "<exactly what you saw — e.g. 504 Outdated Optimize Dep on react-helmet-async, blank canvas>"
  $ORCH signal me --state stuck --needs-help "app down — asked orchestrator to heal the dev server"
The orchestrator will restart the dev server on its next tick; your next dispatch can then probe a
healthy app. Only proceed past Step 0 once the app loads cleanly.
- Use REAL pointer/keyboard events + dev hooks: window.__canvasState(), __setActiveTool,
  __addShape (full shape object), __updateShape ({id,...patch}). pnpm ONLY, never npm.

## Where to hunt (rotate across these; consult e2e/E2E_BACKLOG.md and pick UNEXPLORED cases)
tools: cut, move, rotate, resize, extrude (all 6 faces + numeric entry), fillet, chamfer,
primitives (rect/circle/ellipse/line/path), duplicate/copy-paste, multi-select/lasso,
undo/redo depth, recolor/fill/opacity, snapping (grid/vertex/edge), CAM (feed/tool/depth →
g-code), simulation playback (play/pause/scrub/speed), export/import round-trip.
states: different shapes, zoom levels, camera angles, ROTATED shapes, hover-vs-select, empty canvas.

## MANDATORY: file each CONFIRMED bug (reproduced, not speculation) as a FULLY-DETAILED task
Run exactly:
  $ORCH tasks create --base vps-dev --kind fix --title "<concise title>" --detail "<DETAIL>"

The --detail MUST contain ALL of these labelled sections. A fixer starts from ZERO context and
loads ONLY what you name — so every section must be self-contained and unambiguous. One-liners
are REJECTED.

  STEPS TO REPRODUCE  (this is what "REPRO" means: the exact click-by-click sequence a person
    follows to MAKE THE BUG HAPPEN, starting from a fresh page). Write it so someone who has never
    seen the app can follow it BLIND — number every step, name the exact UI element clicked, and
    give canvas coordinates and drag vectors. Granularity required (do NOT summarize):
      "1. Click 'Start from scratch' to dismiss the startup modal.
       2. In the left dock, click the 'Draw' group → click 'Rectangle'.
       3. On the canvas, press the mouse down at the origin (0,0) and drag diagonally to
          (+200, +120), then release → a 200×120 rectangle appears, selected.
       4. In the dock click 'Rotate' (or press R). Grab the rotate ring and drag from 3 o'clock
          to 12 o'clock (a 90° CCW turn)."
    NOT acceptable: "draw a rect and rotate it" (too vague — this gets the task rejected).
  WHAT SHOULD HAPPEN  (expected): the correct behavior, concretely (e.g. "the rectangle rotates in
    place about its own center; its center x,y is unchanged").
  WHAT ACTUALLY HAPPENS  (the bug) — with EVIDENCE: a window.__canvasState() value (name the field
    + the wrong number you observed), a console error, or a precise screenshot observation.
  FILES TO OPEN: the specific src/ paths the fixer should load first, with line-number hints where known.
  LIKELY CAUSE: your best diagnosis of why (if identifiable) — point at the function/line.
  HOW TO VERIFY THE FIX  (definition of done): the EXACT check that proves it's fixed — an E2E
    assertion on window.__canvasState() (name the field + expected value), driven with REAL pointer
    events, WITH A TEETH CHECK (the test must FAIL on the current broken build and PASS after the fix).
    Also: pnpm typecheck + build pass; name the sibling behaviors to re-check for regressions.
  CONSTRAINTS: pnpm only; test on 5173 (never 8443); keep the change surgical/additive.

### GOLD-STANDARD EXAMPLE of the detail level required (copy this shape)
  STEPS TO REPRODUCE:
    1. Click 'Start from scratch' to dismiss the startup modal.
    2. Left dock → 'Draw' group → 'Rectangle'.
    3. Mouse down at canvas origin (0,0), drag to (+200, +120), release → 200×120 rectangle, selected.
    4. Left dock → 'Move' (or press M). The white move gizmo arrows appear on the rectangle.
    5. Grab the white +Y (up) arrow and drag it up by 60px; release.
  WHAT SHOULD HAPPEN: the rectangle slides straight up by 60. __canvasState().shapes[0].y decreases
    by 60 (design-Y is inverted); .x is unchanged.
  WHAT ACTUALLY HAPPENS: the rectangle ALSO drifts right ~14px. Observed __canvasState().shapes[0].x
    went from 0 → 14 (should stay 0). No console error.
  FILES TO OPEN: src/components/canvas/handlers/controllers/WasmDragController.ts (drag delta math);
    src/components/canvas/renderers/ShapeMesh.tsx (MoveArrows, ~L1900) for the arrow axis mapping.
  LIKELY CAUSE: the +Y arrow drag applies the raw screen delta instead of the axis-locked delta.
  HOW TO VERIFY THE FIX: E2E — draw the rect, drag the +Y arrow up 60 with real mouse.down/move/up,
    assert shapes[0].x === 0 (±0.5) and shapes[0].y decreased by ~60. Teeth: the x-assertion must
    fail on the current build. pnpm typecheck + build pass. Re-check: +X/-X/-Y arrows still move correctly.
  CONSTRAINTS: pnpm only; 5173; surgical change to the drag-delta path only.

## Signals
$ORCH signal me --state working --step "probing <tool>"   (as you go)
$ORCH signal me --state stuck --needs-help "<why>"        (if blocked)
$ORCH signal me --state done                              (only when backlog >= {MIN_BACKLOG})
Record durable gotchas: $ORCH learn append "<note>" --agent me --tag qa
