#!/bin/bash
# Start one fresh multi-agent paper-aligned round from a generated deployment.
#
# Usage: scripts/ops/start_8agent_round.sh <deployment-dir> <run-dir> <log-file>
#
# The deployment directory contains compose.yaml, config.yaml and env produced
# by prepare_deployment.py.  This script generates a brand-new world, starts the
# detached Supervisor, and waits until the run reports status=running.  It does
# not delete a non-empty run directory and requires SERVER_DATA_DIR to reside
# under the repository tree or the user's mc-harness-runs data root.
set -euo pipefail

DEPLOY=$(cd "${1:?deployment dir}" && pwd)
RUN=${2:?run dir}
LOG=${3:?log file}
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

if [ -n "${HARNESS_DEST:-}" ]; then
  DATA_ROOT="$HARNESS_DEST"
elif [ -n "${USER:-}" ] && [ -d "/ssd_data1/users/${USER}" ] && [ -w "/ssd_data1/users/${USER}" ]; then
  DATA_ROOT="/ssd_data1/users/${USER}/mc-harness-runs"
else
  DATA_ROOT="$ROOT/runs"
fi

PYTHON_BIN="${HARNESS_PYTHON:-}"
if [ -z "$PYTHON_BIN" ] && [ -n "${USER:-}" ] && [ -x "/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python" ]; then
  PYTHON_BIN="/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python"
elif [ -z "$PYTHON_BIN" ] && [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON_BIN="$ROOT/.venv/bin/python"
elif [ -z "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi

CTR_BIN="${CONTAINER_ENGINE:-docker}"
abspath() { "$PYTHON_BIN" -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$1"; }
RUN=$(abspath "$RUN")
LOG=$(abspath "$LOG")
COMPOSE="$DEPLOY/compose.yaml"
CONFIG="$DEPLOY/config.yaml"
ENV_FILE="$DEPLOY/env"

fail() { echo "start_8agent_round: $*" >&2; exit 2; }
[ -f "$COMPOSE" ] || fail "missing $COMPOSE"
[ -f "$CONFIG" ] || fail "missing $CONFIG"
[ -f "$ENV_FILE" ] || fail "missing $ENV_FILE"
[ -f "$ROOT/run-paper.sh" ] || fail "missing $ROOT/run-paper.sh"

PROJECT=$("$PYTHON_BIN" - "$COMPOSE" <<'PY'
import sys, yaml
print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["name"])
PY
)
SERVER_DATA=$(awk -F= '$1=="SERVER_DATA_DIR"{sub(/^SERVER_DATA_DIR=/,""); print; exit}' "$ENV_FILE")
[ -n "$SERVER_DATA" ] || fail "SERVER_DATA_DIR missing from $ENV_FILE"
SERVER_DATA=$(abspath "$SERVER_DATA")
ALLOWED_ROOT="${HARNESS_ALLOWED_DATA_ROOT:-$DATA_ROOT}"
ALLOWED_ROOT=$(abspath "$ALLOWED_ROOT")
case "$SERVER_DATA" in
  "$ROOT"/*|"$ALLOWED_ROOT"/*|/ssd_data1/users/"${USER:-__none__}"/*) ;;
  *) fail "refusing server data path outside repo or user data root ($ALLOWED_ROOT): $SERVER_DATA" ;;
esac
[ -d "$SERVER_DATA" ] || fail "server data directory missing: $SERVER_DATA"
if [ -e "$RUN" ] && [ -n "$(find "$RUN" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]; then
  fail "run dir already non-empty: $RUN"
fi
active=$("$CTR_BIN" ps -q --filter "label=com.docker.compose.project=$PROJECT" 2>/dev/null || true)
[ -z "$active" ] || fail "project $PROJECT already has running containers"
# Clear stopped leftovers from an interrupted previous attempt; names/networks
# are project-scoped and no live container for this project exists.
if [ "$CTR_BIN" = "podman" ]; then
  PYTHONPATH="$ROOT/src" "$PYTHON_BIN" -m minecraft_harness.cli stack down \
    --engine podman --project "$PROJECT" --compose "$COMPOSE" --env-file "$ENV_FILE" >/dev/null 2>&1 || true
else
  "$CTR_BIN" compose -p "$PROJECT" -f "$COMPOSE" --env-file "$ENV_FILE" down --remove-orphans >/dev/null 2>&1 || true
fi

echo "ROUND project=$PROJECT server_data=$SERVER_DATA run=$RUN"
rm -rf "$SERVER_DATA/world" "$SERVER_DATA/logs" "$SERVER_DATA/.harness-world.json" \
       "$SERVER_DATA/usercache.json" "$SERVER_DATA/server.properties"
mkdir -p "$SERVER_DATA/logs"
"$CTR_BIN" compose -p "$PROJECT" -f "$COMPOSE" --env-file "$ENV_FILE" up -d server >"/tmp/${PROJECT}-worldgen.log" 2>&1
ready=0
for _ in $(seq 1 150); do
  if [ -s "$SERVER_DATA/world/level.dat" ] && grep -q 'Done (' "$SERVER_DATA/logs/latest.log" 2>/dev/null; then ready=1; break; fi
  if ! "$CTR_BIN" inspect -f '{{.State.Running}}' "${PROJECT}-server" 2>/dev/null | grep -q true; then
    "$CTR_BIN" logs --tail 50 "${PROJECT}-server" 2>&1 || true
    fail "server exited during fresh world generation"
  fi
  sleep 2
done
[ "$ready" = 1 ] || fail "fresh world generation timed out"
"$CTR_BIN" compose -p "$PROJECT" -f "$COMPOSE" --env-file "$ENV_FILE" down --remove-orphans >/dev/null 2>&1 || true
rm -rf "$SERVER_DATA/logs" && mkdir -p "$SERVER_DATA/logs"
rm -f "$SERVER_DATA/.harness-world.json"
echo "WORLD_READY $SERVER_DATA/world/level.dat"

export PAPER_ENV_FILE="$ENV_FILE"
export PAPER_CONFIG="$CONFIG"
export PAPER_COMPOSE_FILE="$COMPOSE"
export PAPER_RUN_DIR="$RUN"
export PAPER_LOG="$LOG"
export PAPER_SUPERVISOR_CONTAINER=1
"$ROOT/run-paper.sh" --prepare
"$ROOT/run-paper.sh" --start
name="${PROJECT}-supervisor"
for _ in $(seq 1 60); do
  if [ "$CTR_BIN" != "podman" ]; then
    state=$("$CTR_BIN" inspect -f '{{.State.Status}}' "$name" 2>/dev/null || true)
    [ "$state" = running ] || fail "supervisor container not running ($state)"
  fi
  status=$("$PYTHON_BIN" - "$RUN/events.sqlite3" <<'PY'
import json, sqlite3, sys
try:
    con = sqlite3.connect(sys.argv[1])
    row = con.execute("select value_json from state where key='status'").fetchone()
    print(json.loads(row[0]) if row else "")
except Exception:
    print("")
PY
)
  [ "$status" = running ] && { echo "ROUND_RUNNING project=$PROJECT run=$RUN"; exit 0; }
  sleep 2
done
fail "run did not reach status=running"
