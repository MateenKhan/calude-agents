# Orchestrator — autonomous multi-agent fleet supervisor

Sits on top of the `agent-manager` skill (imports `tmux_helper`/`agent_config`/
`runtime_state`, doesn't modify them). Stdlib-only. All commands run from
`.claude/skills/agent-manager/scripts/`.

`ORCH="python3 orchestrator.py"` (top-level dispatcher). Base branch = `vps-dev`.

## Subsystems
| Module | What it does |
|---|---|
| `worktree` | one git worktree + branch (`agent/<id>`) per agent — isolation |
| `signals` | structured agent↔orchestrator status (state/step/needs_help/blocker) |
| `resources` | resource governor: pause/resume by load/mem/priority via **cgroup v2 freezer** |
| `gate` | verification gate: meaningful-diff → `pnpm` checks → fresh `claude -p` reviewer → ACCEPT/REOPEN |
| `merge` | on ACCEPT, plumbing-merge the agent branch into `vps-dev` (conflict-aware) |
| `fleet` | start/stop an agent INSIDE its worktree (ensures worktree + `pnpm install`) |
| `core` | supervisor loop tying it all together + escalation |
| `learn` | Tier-1 shared memory: flock-append to `~/.claude/LEARNINGS.md` |

## Run a fleet
```bash
# 1. give each agent a Linux launcher (EMP_*.md must use `launcher: claude` or `codex`,
#    NOT the bundled Windows antigravity path).
# 2. start agents in their own worktrees:
$ORCH fleet start EMP_0001
$ORCH fleet start EMP_0002
# 3. run the supervisor (full-auto: govern resources, gate 'done' work, merge, escalate):
python3 -m orchestrator.core loop --interval 30 --max 3
```

## Agent-facing (put in each agent's role prompt)
```bash
$ORCH signal me --state working --step "extruding front face" --task 123
$ORCH signal me --state stuck --needs-help "extrude dir wrong; tried X and Y"
$ORCH signal me --state done          # a fresh reviewer re-checks before accept+merge
$ORCH learn append "gotcha ..." --agent me --tag cad
```

## Observe / operate
```bash
$ORCH signals list                 # everyone's status
$ORCH resources pressure           # load/mem snapshot
$ORCH resources govern --max 3     # one governor pass
$ORCH core tick                    # one supervisor pass
$ORCH core escalations             # things needing you
tail -f ../../../../.orchestrator/NOTIFICATIONS.md
```

## Shared memory
- **Tier 1** (read): every agent imports `@~/.claude/LEARNINGS.md` (in repo `CLAUDE.md`).
- **Tier 2** (semantic): OpenMemory MCP at `http://localhost:8080/mcp` (repo `.mcp.json`);
  service in `/root/openmemory` (`docker compose up -d`; localhost-bound). SQLite backend —
  switch `OM_METADATA_BACKEND=postgres` if concurrent writes hit `database is locked`.

## Notes
- Pause primitive is the cgroup v2 freezer (SIGSTOP can't hold a tmux pane — tmux auto-continues it).
- Escalation triggers: `stuck`+`needs_help`, ≥2 consecutive REOPENs, ≥2 error ticks, merge conflict.
- Never npm — pnpm only, including inside each worktree.
