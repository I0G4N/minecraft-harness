#!/usr/bin/env bash
# Detached Supervisor entrypoint (Docker container supervisor or Podman setsid host supervisor).
set -euo pipefail

CONFIG=${1:?config path}
RUN_DIR=${2:?run directory}
COMPOSE_FILE=${3:?compose file}
PROJECT=${4:?compose project}
ENV_FILE=${5:-}
LOG=${6:?log path}
DEST=${7:?deployment dir}
H=${8:?harness dir}
PYTHON=${9:-python3}

ENGINE="${CONTAINER_ENGINE:-}"
if [ -z "$ENGINE" ]; then
  if command -v podman >/dev/null 2>&1 && { [ ! -r /var/run/docker.sock ] || [ ! -w /var/run/docker.sock ]; }; then
    ENGINE=podman
  else
    ENGINE=docker
  fi
fi
export CONTAINER_ENGINE="$ENGINE"
CTR_BIN="$(command -v "$ENGINE" || printf '%s' "$ENGINE")"

mkdir -p "$(dirname "$LOG")"
exec >> "$LOG" 2>&1

CLEANED_UP=0
cleanup() {
  local rc="${1:-$?}"
  if [ "$CLEANED_UP" = 1 ]; then
    return 0
  fi
  CLEANED_UP=1
  trap - EXIT INT TERM
  echo "SUPERVISOR_CONTAINER_EXIT $(date -u +%FT%TZ) engine=$ENGINE rc=$rc"
  if "$CTR_BIN" inspect -f '{{.State.Running}}' "${PROJECT}-server" 2>/dev/null | grep -q true; then
    "$CTR_BIN" exec "${PROJECT}-server" harness-control save >/dev/null 2>&1 || true
    "$CTR_BIN" stop --time 45 "${PROJECT}-server" >/dev/null 2>&1 || true
  fi
  local worker_ids
  worker_ids="$("$CTR_BIN" ps -aq --filter "name=mc-worker-${PROJECT}-" 2>/dev/null || true)"
  if [ -n "$worker_ids" ]; then
    echo "SUPERVISOR_CONTAINER worker-cleanup $(printf '%s' "$worker_ids" | tr '\n' ' ')"
    # shellcheck disable=SC2086
    "$CTR_BIN" rm -f $worker_ids >/dev/null 2>&1 || true
  fi
  if [ "$ENGINE" = podman ]; then
    local stack_args=(stack down --engine podman --project "$PROJECT" --compose "$COMPOSE_FILE")
    if [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ]; then
      stack_args+=(--env-file "$ENV_FILE")
    fi
    "$PYTHON" -m minecraft_harness.cli "${stack_args[@]}" >/dev/null 2>&1 || true
  else
    if [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ]; then
      "$CTR_BIN" compose -p "$PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" down --remove-orphans >/dev/null 2>&1 || true
    else
      "$CTR_BIN" compose -p "$PROJECT" -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || true
    fi
  fi
  exit "$rc"
}
trap 'cleanup $?' EXIT
trap 'cleanup 130' INT
trap 'cleanup 143' TERM

case "$CONFIG" in
  /*) ;;
  *) CONFIG="$H/$CONFIG" ;;
esac
case "$COMPOSE_FILE" in
  /*) ;;
  *) COMPOSE_FILE="$H/$COMPOSE_FILE" ;;
esac

cd "$DEST"
echo "START $(date -u +%FT%TZ) engine=$ENGINE run_dir=$RUN_DIR"

SITE_PACKAGES=""
VENV_ROOT="$(dirname -- "$(dirname -- "$PYTHON")")"
for candidate in "$VENV_ROOT"/lib/python3.*/site-packages "$H"/.venv/lib/python3.*/site-packages; do
  if [ -d "$candidate" ]; then
    SITE_PACKAGES="$candidate"
    break
  fi
done
export PYTHONPATH="${H}/src${SITE_PACKAGES:+:$SITE_PACKAGES}${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1

RC=0
"$PYTHON" -m minecraft_harness.cli run --config "$CONFIG" --run-dir "$RUN_DIR" || RC=$?
cleanup "$RC"
