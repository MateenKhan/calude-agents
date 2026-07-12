# Orchestrator Task Queue API (sqlite-backed)

A central, sqlite-backed CRUD HTTP API for the orchestrator task queue so a
**remote worker machine** can claim / update / complete tasks over HTTP. The
sqlite file stays on the **central** machine; only this API process touches it.

Stdlib only (`sqlite3`, `http.server`, `json`, `os`). **Additive** — the legacy
JSON store (`tasks.py`) and the live systemd service are untouched.

## Files
- `taskdb.py` — sqlite store. DB at `state_dir()/tasks.db`, WAL mode. Same
  fields as the JSON task plus a `branch` column; `history` is a JSON column.
- `api.py` — REST server on stdlib `http.server` (`ThreadingHTTPServer`).
- `migrate_tasks_to_db.py` — one-time idempotent importer of `*.json` tasks.

## Run
```bash
cd .claude/skills/agent-manager/scripts
ORCH_API_TOKEN=<secret> python3 -m orchestrator.api      # 127.0.0.1:8790
```
Env: `ORCH_API_TOKEN` (required for all but `/health`), `ORCH_API_HOST`
(default `127.0.0.1`), `ORCH_API_PORT` (default `8790`), `ORCH_DB_PATH`
(override db location; used by tests).

## Auth
Every route **except `GET /health`** requires header `X-Orch-Token` equal to
`$ORCH_API_TOKEN`. Missing/wrong token → `401`. If the token env is unset, all
protected routes are locked (401).

## Endpoints
| Method | Path | Body | Result |
|---|---|---|---|
| GET | `/health` | — | `200 {ok:true}` (no auth) |
| POST | `/tasks` | `{title*, detail, kind, base, priority, deadline_seconds, agent, branch}` | `201` task |
| GET | `/tasks?status=&kind=` | — | `200 {tasks:[...]}` |
| GET | `/tasks/{id}` | — | `200` task \| `404` |
| POST | `/tasks/claim` | `{kind, agent*}` | `200` claimed task \| `204` none queued |
| PATCH | `/tasks/{id}` | `{fields..., event}` | `200` task \| `404` |
| POST | `/tasks/{id}/complete` | `{status*, branch, notes}` | `200` task \| `404` |

`status` ∈ `queued|in_progress|review|done|failed|abandoned`;
`kind` ∈ `fix|discover`. `complete` accepts `review|done|failed|abandoned`.

## Atomic claim (why two workers never collide)
`claim_next` is a single statement:
```sql
UPDATE tasks SET status='in_progress', agent=?, deadline_ts=?, ...
WHERE id = (SELECT id FROM tasks
            WHERE status='queued' AND kind=?
            ORDER BY priority DESC, id LIMIT 1)
RETURNING *;
```
The row is selected and flipped in one write (WAL serializes writers), so
concurrent `POST /tasks/claim` calls are handed **different** tasks or `204`.

## curl example
```bash
B=http://127.0.0.1:8790; T=$ORCH_API_TOKEN
curl -s $B/health                                              # no token
curl -s -H "X-Orch-Token: $T" -d '{"title":"bug","detail":"REPRO/EXPECTED/ACTUAL/FILES/VERIFY"}' $B/tasks
curl -s -H "X-Orch-Token: $T" -d '{"kind":"fix","agent":"emp-remote-1"}' $B/tasks/claim
curl -s -X PATCH -H "X-Orch-Token: $T" -d '{"status":"review"}' $B/tasks/t0001
curl -s -H "X-Orch-Token: $T" -d '{"status":"done","branch":"agent/x","notes":"merged"}' $B/tasks/t0001/complete
```

## Migration
```bash
python3 -m orchestrator.migrate_tasks_to_db   # idempotent upsert by id
```
Reads every `.orchestrator/tasks/t*.json` into `tasks.db`. Re-running is safe.
