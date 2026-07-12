# Agent Orchestrator

An autonomous, multi-agent system that **finds and fixes bugs in a codebase at scale**
using [Claude Code](https://claude.com/claude-code) agents.

A **central coordinator** keeps a queue of bug-tasks, dispatches them to a fleet of
Claude agents (on the central box and/or remote worker machines), **verifies** each fix
through a gate, and **merges** accepted work into your base branch — and it keeps itself
fed by a **discovery/finder** loop that hunts for new bugs when the queue runs dry.

One **Opus** model acts as the *brain* (triage, verification, decisions); all the code
work runs on cheaper **Sonnet / Haiku** agents. Everything is observable from a single
`/remote` dashboard page (tasks table, live logs, agent controls, chat).

---

## How it works

```
                    ┌──────────────────────── CENTRAL machine ────────────────────────┐
                    │                                                                  │
   /remote UI ──────┤  HTTP API (:8790)   ◄── claim / complete / file / heartbeat ──┐  │
   (dashboard)      │      │                                                        │  │
                    │  ┌───▼─────────┐   ┌───────────┐   ┌──────────────────────┐   │  │
                    │  │ task DB     │   │ the LOOP  │   │  verification GATE    │   │  │
                    │  │ (sqlite)    │◄─►│ dispatch  │──►│  (LLM review) + git   │   │  │
                    │  │ model/effort│   │ supervise │   │  merge → base branch  │   │  │
                    │  └─────────────┘   └─────┬─────┘   └──────────────────────┘   │  │
                    │                          │ spins local agents (tmux)          │  │
                    │                     ┌────▼────┐                               │  │
                    │                     │ agents  │  fix / find                   │  │
                    │                     └─────────┘                               │  │
                    └──────────────────────────────────────────────────────────────┼──┘
                                                                                    │ HTTP
        ┌───────────────── CLIENT machine(s) ─────────────────┐                     │
        │  worker loop ── claims tasks over HTTP ─────────────┼─────────────────────┘
        │      │  spins N Claude agents (node1..nodeN)         │
        │      ├─ fix:   run task → push branch → mark review  │
        │      └─ find:  when queue empty → file NEW bugs      │
        └─────────────────────────────────────────────────────┘
```

- **Central** owns the truth: the task DB, the HTTP API, the verification gate, and the
  git merge. It also runs its own local agents.
- **Clients** are pure workers. They `claim` tasks over HTTP, run Claude agents locally,
  push a branch per fix, and mark the task `review` — **central** gates + merges. Clients
  never merge; central stays the authority.
- The task **model + effort** live on each task row, so an assignment made by the brain is
  honored by **whichever machine** ends up running it.

---

## The agents — what exists and what each does

There are **two kinds of "agent"**:

### 1. Fleet agents (the workers that actually run Claude)

These are full Claude Code sessions. On central they run in **tmux**; on a client they are
spawned directly (`claude -p`). Their **role** is decided by which pool they're dispatched
from, not by the agent itself — so the *same* agent id can find *and* fix if you put it in
both pools.

| Role | What it does |
|------|--------------|
| **fixer** | Claims a `fix` task, works it end-to-end in a clean worktree, then signals done → its branch is pushed → the gate reviews → merge or reopen. The doer. |
| **scout / finder** | Runs a `discover` mission: drives/reads the real code to **find reproducible bugs** and **files them as new fix-tasks** (to the central DB). This is what refills the queue. |
| **planner** | Takes a `feature` brief and **decomposes** it into small child fix-tasks (doesn't write code itself). |

On a **client**, idle slots automatically switch from **fix → find** when the central
fix-queue is empty (self-refill), filing new bugs back to central over HTTP.

### 2. The brain (coordinator)

Not a tmux session — it's the **model tier** used for judgment: the verification **gate**,
task triage, model/effort assignment, and retry decisions. It **never writes code**. This
is the only place **Opus** is used.

### Agent config files (`central/agents/*.md`)

Each fleet agent is defined by a Markdown file with front-matter. The **filename** is the
immutable id (`EMP_1001.md` → `emp-1001`); the `name:` field is a display label. Add more
files to grow the pool. Example:

```markdown
---
name: fixer-1
---
(role/system-prompt notes for this agent)
```

---

## Model policy (tiered — the key idea)

Configured in `central/orchestrator/models.py`:

| Tier | Model | Used for |
|------|-------|----------|
| **Brain** | **Opus** (`claude-opus-4-8`) | the *only* Opus — gate/verify, triage, assign, retry decisions. Never writes code. |
| **Dev / QA** | **Sonnet** (`claude-sonnet-5`) or **Haiku** (`claude-haiku-4-5`) | all code work. A guardrail (`sanitize_worker_model`) **coerces any Opus assignment down to Sonnet**, so a worker can never run Opus. |
| **Finder** | **Haiku** | cheap bug discovery; findings are verified before becoming real tasks. |

**Model + effort are assigned per task at creation** (`assign_model_effort` rubric:
geometry/logic → Sonnet-high, mechanical → Haiku-high) and **saved on the task**. Workers
just read `task.model` / `task.effort` — no hardcoded fallback. You can also **override per
agent** live from the `/remote` UI (propagates to clients via the command channel).

To change the tiers or the rubric, edit `central/orchestrator/models.py`.

---

## Task lifecycle

```
 finder files bug ─► (verify) ─► QUEUED ─► claimed ─► dev runs it ─► push branch ─► REVIEW
                                                                                      │
                          reopen (bad) ◄── verification GATE (LLM + checks) ──► ACCEPT ┘
                               │                                                 │
                            re-QUEUE                                    git merge → base
                          (capped, then FAILED)                        + delete the branch
```

Terminal states: `done` (merged), `failed`, `abandoned`. Every failed/abandoned task can be
**classified** (`substatus` + one-line `summary`) so you can see *why* it's stuck — from the
CLI (`python3 -m orchestrator.classify`) or the **"Scan failed"** button on `/remote`.

---

## Prerequisites

**Central and every client need:**
- **Python 3.10+**, **git**, **tmux** (central drives agents via tmux)
- The **Claude Code CLI** (`claude`) installed and **logged in** (`claude` once, interactively)
- **Node 18+** and a package manager if the target repo builds a UI (agents self-verify)

> The central loop and the tmux-based worker are **POSIX** (Linux / macOS / WSL). The
> **client can also run on native Windows** via the Node worker (`ai-client.mjs`), which
> spawns `claude` directly instead of using tmux — see the client section.

---

## Running the CENTRAL

```bash
cd central
cp ../.env.example ../.env      # then edit: set ORCH_API_TOKEN (a long random secret)

# 1) start the HTTP API (task DB + endpoints the clients talk to)
ORCH_API_HOST=0.0.0.0 ORCH_API_PORT=8790 ORCH_API_TOKEN="<your-secret>" \
  python3 -m orchestrator.api &

# 2) start the autonomous loop (dispatch + supervise + gate + merge).
#    --scouts = finder pool, --fixers = fixer pool. Same id in both = merged role.
python3 orchestrator.py core run --scouts emp-1001 --fixers emp-1001,emp-1002 --interval 30
```

For production, run the loop under systemd — see
`central/cnc-orchestrator.service.example`. Run the API under a supervisor too (or add a
second unit). The task DB is a sqlite file under the state dir; it's created on first use.

**File a first bug to seed the queue** (or let a scout find them):

```bash
python3 orchestrator.py tasks create --kind fix --title "Button does nothing on click" \
  --detail "STEPS TO REPRODUCE: ...  WHAT SHOULD HAPPEN (EXPECTED): ...  \
WHAT ACTUALLY HAPPENS (ACTUAL): ...  FILES TO OPEN: ...  HOW TO VERIFY: ..."
```

> Fix-tasks are **template-enforced**: the detail must contain all five sections with real
> content, or it's rejected — this keeps junk out of the queue (see
> `orchestrator/taskdb.py::validate_new_task`).

---

## Running a CLIENT (worker machine)

The client is a single Node file (`client/ai-client.mjs`) launched by a wrapper:
`ai.sh` (Linux/macOS/WSL) or `ai.cmd` (Windows).

**Set the connection (env), then run:**

Linux / macOS / WSL:
```bash
export ORCH_API_URL="http://YOUR_CENTRAL_HOST:8790"
export ORCH_API_TOKEN="<the same secret as central>"
export WORKER_ID="w2"
export WORKER_CONCURRENCY=4          # number of agents
./ai
```

Windows (PowerShell):
```powershell
$env:ORCH_API_URL="http://YOUR_CENTRAL_HOST:8790"
$env:ORCH_API_TOKEN="<the same secret as central>"
$env:WORKER_ID="w2"
$env:WORKER_CONCURRENCY=4
.\ai
```

Sub-commands: `./ai finder 5` (spin 5 finder agents on demand), `./ai selftest` (verify
git + claude + API reachable).

When the queue empties the client auto-runs a **finder** to refill it. If Claude hits a
usage limit the client **requeues the task and backs off** (nothing is burned).

---

## Configuration reference

Everything is env-driven — see **`.env.example`** for the full list. The knobs you'll use
most:

| What you want | How |
|---|---|
| **Number of client agents** | `WORKER_CONCURRENCY=N` (client) |
| **Number of central agents / roles** | the `--scouts` / `--fixers` lists on `core run`. Same id in both = one agent that finds *and* fixes. |
| **Cap concurrent central agents** | `ORCH_MAX_ACTIVE` |
| **Which model a task uses** | assigned automatically per task; edit the rubric in `orchestrator/models.py`, or override **per agent** from the `/remote` UI |
| **Turn off client auto-find** | `WORKER_FINDER=0` |
| **Bugs per finder sweep** | `WORKER_FINDER_MAX_FINDINGS` |
| **Per-task timeout** | `WORKER_TASK_TIMEOUT` (seconds) |
| **Base branch to merge into** | `--base` when creating tasks (default `vps-dev`) |

---

## The `/remote` dashboard (`ui/RemotePage.tsx`)

A single React page — the operator console. It talks to the central API (proxied at
`/orch-api/*`). Drop it into any Vite/React app as a route (`/remote`) and proxy
`/orch-api` → `http://YOUR_CENTRAL_HOST:8790`. It gives you:

- **Tasks table** — status/substatus/summary, per-column dropdown filters, per-agent
  model/level dropdowns, a **"Scan failed"** button (classify why tasks are stuck)
- **Agents view** — live fleet by machine, with pause/resume/kill and model overrides
- **Logs** — per-task command logs with **live follow** (polls the tail every 5s, so it
  follows even remote logs that are re-shipped in full)
- **Chat** — talk to the orchestrator / an agent, attach task references

It's the only UI page; it has no secrets of its own.

---

## Security notes

- **No secrets are committed.** Set `ORCH_API_TOKEN` (a long random string) on central and
  every client — it's the shared `X-Orch-Token` the API checks on every request.
- The API binds `ORCH_API_HOST` (`0.0.0.0` to accept remote workers). **Put it behind a
  firewall / VPN / reverse proxy with TLS** — the token is the only auth, sent as a header.
- Agents run with `--dangerously-skip-permissions` inside disposable git worktrees;
  central still gates every change before it merges. Run workers on machines you trust.
- `WORKER_ID` must be unique per machine (it namespaces logs, branches, and commands).

---

## Project layout

```
agent-orchestrator/
├── README.md                 ← you are here
├── .env.example              ← copy to .env and configure
├── central/                  ← the coordinator (Python)
│   ├── orchestrator.py       ← CLI entry (core / tasks / fleet / gate / …)
│   ├── orchestrator/         ← the package: api, taskdb, dispatch, gate, merge,
│   │                            models (tiers), classify, resilience, worker, …
│   ├── commands/             ← agent-lifecycle CLI commands
│   ├── agents/               ← agent config files (EMP_*.md) — define the fleet
│   ├── main.py, tmux_helper.py, agent_config.py, cli_parser.py  ← launcher deps
│   └── cnc-orchestrator.service.example  ← systemd template
├── client/                   ← the worker
│   ├── ai-client.mjs         ← the Node worker (claims + fixes + finds)
│   ├── ai.sh                 ← launcher (Linux/macOS/WSL)
│   └── ai.cmd                ← launcher (Windows)
└── ui/
    └── RemotePage.tsx        ← the /remote dashboard page
```

---

*Built with Claude Code. Bring your own Anthropic API access / Claude subscription — each
agent is a `claude` process, so throughput is bounded by your plan's usage limits. Tune
`WORKER_CONCURRENCY` and the number of central agents to fit your quota.*
