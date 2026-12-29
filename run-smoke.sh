#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
H="${HARNESS_ROOT:-$SCRIPT_DIR}"
if [ -n "${HARNESS_DEST:-}" ]; then
  DEST="$HARNESS_DEST"
elif [ -n "${USER:-}" ] && [ -d "/ssd_data1/users/${USER}" ] && [ -w "/ssd_data1/users/${USER}" ]; then
  DEST="/ssd_data1/users/${USER}/mc-harness-runs"
else
  DEST="$H/runs"
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_DIR="${SMOKE_RUN_DIR:-$DEST/mc-runs/four-agent-smoke-$STAMP}"
LOG="${SMOKE_LOG:-$DEST/mc-logs/four-agent-smoke-$STAMP.log}"
BACKUP_DIR="${SMOKE_BACKUP_DIR:-$DEST/server-data-backups}"
CONFIG="${SMOKE_CONFIG:-configs/smoke/minecraft-paper-smoke-20261022.yaml}"
SERVER_CONTAINER="${SMOKE_SERVER_CONTAINER:-minecraft-paper-server}"
STACK_PROJECT="${SMOKE_STACK_PROJECT:-${SERVER_CONTAINER%-server}}"

mkdir -p "$RUN_DIR" "$(dirname "$LOG")" "$BACKUP_DIR"
cd "$H"

PYTHON_BIN="${HARNESS_PYTHON:-}"
if [ -z "$PYTHON_BIN" ] && [ -n "${USER:-}" ] && [ -x "/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python" ]; then
  PYTHON_BIN="/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python"
fi
if [ -z "$PYTHON_BIN" ] && [ -x "$H/.venv/bin/python" ]; then
  PYTHON_BIN="$H/.venv/bin/python"
fi
if [ -z "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi
[ -n "$PYTHON_BIN" ] || { echo "$0: no usable Python interpreter" >&2; exit 2; }

ENGINE="${CONTAINER_ENGINE:-}"
if [ -z "$ENGINE" ]; then
  if command -v podman >/dev/null 2>&1 && { [ ! -r /var/run/docker.sock ] || [ ! -w /var/run/docker.sock ] || [ -f "$H/.env.worktree" ] || [ -n "${SLOT_BASE_PORT:-}" ]; }; then
    ENGINE=podman
  elif command -v docker >/dev/null 2>&1 && [ -r /var/run/docker.sock ] && [ -w /var/run/docker.sock ]; then
    ENGINE=docker
  elif command -v podman >/dev/null 2>&1; then
    ENGINE=podman
  else
    echo "$0: no usable container engine (podman/docker)" >&2
    exit 2
  fi
fi
export CONTAINER_ENGINE="$ENGINE"
CTR_BIN="$(command -v "$ENGINE")"

WORLD_PATH="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYWORLD' || true
import sys
from pathlib import Path
from minecraft_harness.config import load_config
print(Path(load_config(sys.argv[1])["server"]["world_dir"]).resolve())
PYWORLD
)"
WORLD_PATH="${WORLD_PATH:-$H/infra/server-data/world}"
WORLD_ROOT="$(dirname "$WORLD_PATH")"

{
  echo "START $(date -u +%FT%TZ) engine=$ENGINE run_dir=$RUN_DIR"
  if [ ! -s "$WORLD_ROOT/.harness-world.json" ] && [ -f "$WORLD_PATH/level.dat" ]; then
    PYTHONPATH="$H/src" "$PYTHON_BIN" - "$WORLD_PATH" <<'PYMARK'
import json, secrets, sys
from pathlib import Path
from minecraft_harness.environment import read_level
world = Path(sys.argv[1])
marker = world.parent / ".harness-world.json"
if not marker.exists():
    data = read_level(world / "level.dat")
    settings = data.get("WorldGenSettings") if isinstance(data.get("WorldGenSettings"), dict) else {}
    seed = settings.get("seed", data.get("RandomSeed"))
    if type(seed) is not int:
        raise SystemExit("level.dat missing integer seed")
    marker.write_text(json.dumps({"schema_version": 1, "world_id": secrets.token_hex(16),
                                  "origin": "new_random", "seed": seed}, indent=2) + "\n")
    marker.chmod(0o600)
PYMARK
  fi
  RC=0
  PYTHONPATH="$H/src" "$PYTHON_BIN" -m minecraft_harness.cli run \
    --config "$CONFIG" \
    --run-dir "$RUN_DIR" || RC=$?
  echo "SUPERVISOR_EXIT $(date -u +%FT%TZ) rc=$RC"
  if "$CTR_BIN" inspect -f '{{.State.Running}}' "$SERVER_CONTAINER" 2>/dev/null | grep -q true; then
    "$CTR_BIN" exec "$SERVER_CONTAINER" harness-control save >/dev/null 2>&1 || true
    "$CTR_BIN" stop --time 30 "$SERVER_CONTAINER" >/dev/null 2>&1 || true
  fi
  ARCHIVE="$BACKUP_DIR/world-smoke-$STAMP.tar.gz"
  tar -czf "$ARCHIVE" -C "$WORLD_ROOT" world logs 2>/dev/null || true
  echo "WORLD_ARCHIVE $ARCHIVE"
  if [ "$ENGINE" = podman ]; then
    PYTHONPATH="$H/src" "$PYTHON_BIN" -m minecraft_harness.cli stack down --engine podman --project "$STACK_PROJECT" >/dev/null 2>&1 || true
  else
    "$CTR_BIN" ps --filter "label=com.docker.compose.project=$STACK_PROJECT" -q | xargs -r "$CTR_BIN" stop --time 20 >/dev/null 2>&1 || true
  fi
  echo "DONE $(date -u +%FT%TZ)"
  exit "$RC"
} >> "$LOG" 2>&1
