#!/usr/bin/env bash
# Unified launcher — run THIS machine as the AI server (central) or a client (worker).
#
#   ./ai.sh client   → claim + fix tasks from the central queue. A resource-governed
#                   LOCAL fleet: spins as many agents as this box's CPU/RAM allow.
#   ./ai.sh server   → run central: the task API (:8790) + the supervisor loop
#                   (dispatch → gate → merge → push, + review of worker branches).
#
# Everything is env-overridable; sensible defaults are baked in.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS="$ROOT/.claude/skills/agent-manager/scripts"
export PYTHONPATH="$SCRIPTS${PYTHONPATH:+:$PYTHONPATH}"

role="${1:-}"
case "$role" in
  client)
    cd "$SCRIPTS"
    echo "[ai] starting CLIENT worker (resource-governed local fleet)"
    exec python3 -m orchestrator.worker
    ;;

  finder|find)
    # Spin a pool of code-analysis FINDER agents ON DEMAND to fill the central
    # task queue with freshly-discovered bugs. e.g. `./ai.sh finder 5`.
    cd "$ROOT"
    echo "[ai] starting FINDER pool (code-analysis; fills the central task queue)"
    exec node ai-client.mjs finder "${2:-}"
    ;;

  improve|orchestrator)
    # Your LOCAL orchestrator: an interactive Claude Code in this repo to
    # improve/debug the client. e.g. ask it "improve ai-client.mjs".
    cd "$ROOT"
    echo "[ai] opening your local orchestrator (Claude Code) in $ROOT"
    echo "[ai] ask it e.g.:  \"improve the client worker\"  or  \"why did the last task fail here?\""
    exec claude
    ;;

  server)
    # Auth token: env → ~/.orch_api_token → generate one (persisted).
    if [ -z "${ORCH_API_TOKEN:-}" ]; then
      if [ -f "$HOME/.orch_api_token" ]; then
        ORCH_API_TOKEN="$(cat "$HOME/.orch_api_token")"
      else
        ORCH_API_TOKEN="orch-$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
        echo "$ORCH_API_TOKEN" > "$HOME/.orch_api_token"
        echo "[ai] generated API token -> ~/.orch_api_token (share it with clients)"
      fi
    fi
    export ORCH_API_TOKEN
    export ORCH_API_HOST="${ORCH_API_HOST:-0.0.0.0}"
    export ORCH_API_PORT="${ORCH_API_PORT:-8790}"

    cd "$SCRIPTS"
    echo "[ai] starting central API on ${ORCH_API_HOST}:${ORCH_API_PORT}"
    python3 -m orchestrator.api &
    API_PID=$!
    trap 'kill "$API_PID" 2>/dev/null || true' EXIT INT TERM
    sleep 1
    echo "[ai] starting supervisor loop (scouts=${ORCH_SCOUTS:-emp-2001} fixers=${ORCH_FIXERS:-emp-1001,emp-1002})"
    python3 orchestrator.py core run \
      --scouts "${ORCH_SCOUTS:-emp-2001}" \
      --fixers "${ORCH_FIXERS:-emp-1001,emp-1002}" \
      --interval "${ORCH_INTERVAL:-30}"
    ;;

  *)
    echo "usage: ./ai.sh <role>"
    echo "  client       claim + fix tasks from the central queue (local governed fleet)"
    echo "  finder [N]   spin N finder agents to fill the central queue with new bugs"
    echo "  server       run the central task API + supervisor loop"
    echo ""
    echo "env overrides: ORCH_API_TOKEN, ORCH_API_URL (client), WORKER_ID, WORKER_AGENTS,"
    echo "               ORCH_API_HOST/PORT, ORCH_SCOUTS, ORCH_FIXERS, ORCH_INTERVAL"
    exit 1
    ;;
esac
