#!/usr/bin/env bash
#SBATCH --job-name=mc-paper-run
#SBATCH --partition=cpu
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=12G
#SBATCH --time=24:00:00
#SBATCH --signal=B:TERM@300
#SBATCH --output=/ssd_data1/users/%u/logs/%x-%j.out
#SBATCH --error=/ssd_data1/users/%u/logs/%x-%j.err

# Production Slurm CPU long-run template for minecraft-harness on Rootless Podman.
#
# Cluster policy compliance (USER_GUIDE.md §3, §4.2, §4.4, §4.5, §5.2):
#   - Uses --partition=cpu with NO --gres=gpu and NO explicit --qos so Slurm
#     job_submit.lua auto-routes (4 vCPU / 12 GiB / 24h) to cpu_normal.
#   - Sends B:TERM@300 (300s grace window before the 24h wall limit or prod
#     preemption) and forwards SIGTERM to the Supervisor/run-paper.sh child for
#     clean world save, checkpointing, world backup, and Podman stack teardown.
#   - Re-submit with the same MC_RUN_DIR on the next 24h slice to seamlessly
#     resume from manifest.json + saved world state.
#
# Usage:
#   mkdir -p "/ssd_data1/users/${USER}/logs"
#   # Preflight only (no containers started):
#   sbatch --export=ALL,MC_ACTION=prepare scripts/slurm_paper_run.sbatch
#   # Or local dry-run preflight:
#   bash scripts/slurm_paper_run.sbatch --dry-run
#   # Production 24h slice (fresh start, or automatic resume if MC_RUN_DIR/manifest.json exists):
#   sbatch scripts/slurm_paper_run.sbatch
#   # Custom slot / project / config (e.g. Zhizengzeng deepseek-v4.1-flash-1214):
#   sbatch --export=ALL,MC_SLOT=2,MC_PROJECT=mc-paper-s2,MC_CONFIG=configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml \
#          scripts/slurm_paper_run.sbatch

set -euo pipefail

USER="${USER:-$(id -un)}"

MC_ACTION="${MC_ACTION:-start}"
MC_PREPARE_ONLY=0
if [ "$MC_ACTION" = "prepare" ]; then
  MC_PREPARE_ONLY=1
fi
for arg in "$@"; do
  case "$arg" in
    --dry-run|--prepare)
      MC_PREPARE_ONLY=1
      ;;
    --start)
      MC_ACTION="start"
      ;;
    --resume)
      MC_ACTION="resume"
      ;;
    -h|--help)
      cat <<'EOF'
Usage: slurm_paper_run.sbatch [--prepare | --dry-run | --start | --resume]

Environment overrides:
  MC_HARNESS_REPO     Repository root (default: /ssd_data1/users/$USER/repos/minecraft-harness)
  MC_HARNESS_VENV     Python venv path (default: /ssd_data1/users/$USER/envs/minecraft-harness)
  MC_SLOT             podman-wt-env slot 0..9 (default: 1)
  MC_PROJECT          Stack/run project slug (default: mc-paper-s${MC_SLOT})
  MC_CONFIG           Experiment YAML config (default: ${REPO_DIR}/configs/paper/minecraft-paper-runner-20261022.yaml;
                      e.g. configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml or
                      configs/smoke/minecraft-smoke-zhizengzeng-deepseek-v41-flash.yaml)
  MC_RUN_DIR          Run directory reused across 24h slices (default: /ssd_data1/users/$USER/mc-harness-runs/${MC_PROJECT})
  MC_LOCAL_ENV        Personal 0600 API secrets env (default: /ssd_data1/users/$USER/local-configs/mc-harness.env.local)
  MC_STACK_ENV        Optional per-project stack .env file (auto-discovered if omitted)
  MC_COMPOSE_FILE     Optional compose YAML path (auto-discovered if omitted)
  MC_WORKTREE_ENV     Optional podman-wt-env file path (default: ${REPO_DIR}/.env.worktree)
  MC_ACTION           prepare | start | resume (default: start; --dry-run aliases prepare)
EOF
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: ${arg} (expected --prepare | --dry-run | --start | --resume)" >&2
      exit 2
      ;;
  esac
done

case "$MC_ACTION" in
  prepare|start|resume) ;;
  *)
    echo "[ERROR] Invalid MC_ACTION='${MC_ACTION}' (expected: prepare, start, or resume)" >&2
    exit 2
    ;;
esac

REPO_DIR="${MC_HARNESS_REPO:-/ssd_data1/users/${USER}/repos/minecraft-harness}"
PYTHON_VENV="${MC_HARNESS_VENV:-/ssd_data1/users/${USER}/envs/minecraft-harness}"
MC_SLOT="${MC_SLOT:-1}"
MC_PROJECT="${MC_PROJECT:-mc-paper-s${MC_SLOT}}"
# Default config (override via MC_CONFIG, e.g. configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml).
MC_CONFIG="${MC_CONFIG:-${REPO_DIR}/configs/paper/minecraft-paper-runner-20261022.yaml}"
MC_RUN_DIR="${MC_RUN_DIR:-/ssd_data1/users/${USER}/mc-harness-runs/${MC_PROJECT}}"
MC_LOCAL_ENV="${MC_LOCAL_ENV:-/ssd_data1/users/${USER}/local-configs/mc-harness.env.local}"

case "$MC_CONFIG" in
  /*) ;;
  *) MC_CONFIG="${REPO_DIR}/${MC_CONFIG}" ;;
esac

if [ ! -d "$REPO_DIR" ]; then
  echo "[ERROR] Repository directory not found: ${REPO_DIR}" >&2
  exit 2
fi
if [ ! -x "${REPO_DIR}/run-paper.sh" ]; then
  echo "[ERROR] Executable run-paper.sh not found under: ${REPO_DIR}" >&2
  exit 2
fi

RUN_BASE="${MC_HARNESS_DEST:-/ssd_data1/users/${USER}/mc-harness-runs}"
MC_LOG="${MC_LOG:-${RUN_BASE}/mc-logs/${MC_PROJECT}-${SLURM_JOB_ID:-local}.log}"
MC_BACKUP_DIR="${MC_BACKUP_DIR:-${RUN_BASE}/server-data-backups}"
MC_STACK_START_TIMEOUT_S="${MC_STACK_START_TIMEOUT_S:-300}"

mkdir -p "/ssd_data1/users/${USER}/logs" "$(dirname "$MC_LOG")" "$MC_BACKUP_DIR"

# Raise soft open-file limit for long-running Supervisor + multi-runner RPC/HTTP servers.
if [ "$(ulimit -Sn 2>/dev/null || echo 0)" -lt 65536 ] 2>/dev/null; then
  ulimit -n 65536 2>/dev/null || true
fi

# Ensure Rootless Podman runtime directory is available in non-interactive Slurm shells.
if [ -z "${XDG_RUNTIME_DIR:-}" ]; then
  UID_NUM="$(id -u)"
  if [ -d "/run/user/${UID_NUM}" ] && [ -w "/run/user/${UID_NUM}" ]; then
    export XDG_RUNTIME_DIR="/run/user/${UID_NUM}"
  else
    export XDG_RUNTIME_DIR="${TMPDIR:-/tmp}/mc-xdg-runtime-${UID_NUM}"
    mkdir -p -m 0700 "$XDG_RUNTIME_DIR"
  fi
fi

# Ensure Node >= 22 (required for Pi runtime) is discoverable when Slurm does not source ~/.bashrc.
ensure_node22_path() {
  if command -v node >/dev/null 2>&1; then
    if node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)' >/dev/null 2>&1; then
      return 0
    fi
  fi
  local candidate best=""
  for candidate in "${HOME}"/.nvm/versions/node/v*/bin; do
    [ -x "${candidate}/node" ] || continue
    if "${candidate}/node" -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)' >/dev/null 2>&1; then
      best="$candidate"
    fi
  done
  if [ -n "$best" ]; then
    export PATH="${best}:${PATH}"
  fi
}
ensure_node22_path

# Safely load KEY=VALUE (or export KEY=VALUE) files without ever printing secret values.
load_env_file_safe() {
  local file="$1"
  local require_private="${2:-1}"
  local overwrite="${3:-1}"
  [ -f "$file" ] || return 0

  if [ "$require_private" = "1" ]; then
    local perm
    perm="$(stat -Lc '%a' "$file" 2>/dev/null || echo 'unknown')"
    if [ "$perm" != "600" ]; then
      echo "[WARN] ${file} has mode ${perm} (expected 0600); tighten with: chmod 0600 '${file}'" >&2
    fi
  fi

  local xtrace_was_on=0
  case "$-" in *x*) xtrace_was_on=1; set +x ;; esac

  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [ -z "$line" ] && continue
    case "$line" in \#*) continue ;; esac
    case "$line" in
      export[[:space:]]*)
        line="${line#export}"
        line="${line#"${line%%[![:space:]]*}"}"
        ;;
    esac
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    if [[ "$value" == \'*\' && ${#value} -ge 2 ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "$value" == \"*\" && ${#value} -ge 2 ]]; then
      value="${value:1:${#value}-2}"
    fi
    # Never clobber an already-exported non-empty variable with an empty placeholder.
    if [ -z "$value" ] && [ -n "${!key:-}" ]; then
      continue
    fi
    if [ "$overwrite" = "0" ] && [ -n "${!key:-}" ]; then
      continue
    fi
    export "$key=$value"
  done < "$file"

  if [ "$xtrace_was_on" -eq 1 ]; then
    set -x
  fi
}

# 1. Source personal secrets env (outside repo, expected chmod 0600).
if [ -f "$MC_LOCAL_ENV" ]; then
  load_env_file_safe "$MC_LOCAL_ENV" 1 1
  echo "[INFO] Loaded personal secrets env: ${MC_LOCAL_ENV} (values redacted)"
else
  echo "[INFO] Personal secrets env not found (${MC_LOCAL_ENV}); using inherited environment"
fi

# 2. Generate/load deterministic Rootless Podman slot port env via podman-wt-env.
ensure_worktree_env() {
  local wt_file="${MC_WORKTREE_ENV:-}"
  if [ -z "$wt_file" ]; then
    local repo_wt="${REPO_DIR}/.env.worktree"
    if [ -f "$repo_wt" ]; then
      if grep -q "slot=${MC_SLOT}," "$repo_wt" 2>/dev/null || ! grep -q "slot=" "$repo_wt" 2>/dev/null; then
        wt_file="$repo_wt"
      else
        wt_file="${RUN_BASE}/.env.worktree.${MC_PROJECT}"
      fi
    else
      wt_file="$repo_wt"
    fi
  fi
  MC_WORKTREE_ENV="$wt_file"

  if [ ! -f "$MC_WORKTREE_ENV" ]; then
    if command -v podman-wt-env >/dev/null 2>&1; then
      mkdir -p "$(dirname "$MC_WORKTREE_ENV")"
      echo "[INFO] Generating slot env via podman-wt-env --slot ${MC_SLOT} --project ${MC_PROJECT}"
      podman-wt-env --slot "$MC_SLOT" --project "$MC_PROJECT" --write "$MC_WORKTREE_ENV"
    else
      echo "[WARN] podman-wt-env not found on PATH and ${MC_WORKTREE_ENV} is absent; continuing without slot file" >&2
    fi
  else
    echo "[INFO] Loaded existing slot env: ${MC_WORKTREE_ENV}"
  fi

  if [ -f "$MC_WORKTREE_ENV" ]; then
    load_env_file_safe "$MC_WORKTREE_ENV" 0 0
  fi
}
ensure_worktree_env

# 3. Activate Python virtual environment (prefer data-disk venv, fallback to repo .venv/python3).
PYTHON_BIN=""
if [ -x "${PYTHON_VENV}/bin/python" ]; then
  if [ -f "${PYTHON_VENV}/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "${PYTHON_VENV}/bin/activate"
  fi
  PYTHON_BIN="${PYTHON_VENV}/bin/python"
elif [ -x "${REPO_DIR}/.venv/bin/python" ]; then
  echo "[WARN] Preferred venv not found at ${PYTHON_VENV}; falling back to ${REPO_DIR}/.venv" >&2
  PYTHON_BIN="${REPO_DIR}/.venv/bin/python"
else
  PYTHON_BIN="$(command -v python3 || true)"
  echo "[WARN] Preferred venv not found at ${PYTHON_VENV}; falling back to ${PYTHON_BIN:-missing}" >&2
fi
if [ -z "$PYTHON_BIN" ] || [ ! -x "$PYTHON_BIN" ]; then
  echo "[ERROR] No usable Python interpreter found" >&2
  exit 2
fi

SITE_PACKAGES=""
VENV_ROOT="$(dirname -- "$(dirname -- "$PYTHON_BIN")")"
for candidate in "${VENV_ROOT}"/lib/python3.*/site-packages "${REPO_DIR}"/.venv/lib/python3.*/site-packages; do
  if [ -d "$candidate" ]; then
    SITE_PACKAGES="$candidate"
    break
  fi
done

# 4. Enforce Rootless Podman and export harness paths.
export CONTAINER_ENGINE=podman
export HARNESS_ROOT="$REPO_DIR"
export HARNESS_DEST="$RUN_BASE"
export HARNESS_PYTHON="$PYTHON_BIN"
export PAPER_CONFIG="$MC_CONFIG"
export PAPER_RUN_DIR="$MC_RUN_DIR"
export PAPER_LOG="$MC_LOG"
export PAPER_BACKUP_DIR="$MC_BACKUP_DIR"
export PAPER_SUPERVISOR_CONTAINER=0
export PYTHONUNBUFFERED=1

if [ -n "${MC_COMPOSE_FILE:-}" ]; then
  export PAPER_COMPOSE_FILE="$MC_COMPOSE_FILE"
elif [ -z "${PAPER_COMPOSE_FILE:-}" ]; then
  if [ -f "$(dirname -- "$MC_RUN_DIR")/deploy/compose.yaml" ]; then
    export PAPER_COMPOSE_FILE="$(dirname -- "$MC_RUN_DIR")/deploy/compose.yaml"
  elif [ -f "${REPO_DIR}/infra/compose.${MC_PROJECT}.yaml" ]; then
    export PAPER_COMPOSE_FILE="${REPO_DIR}/infra/compose.${MC_PROJECT}.yaml"
  fi
fi

if [ -n "${MC_STACK_ENV:-}" ]; then
  export PAPER_ENV_FILE="$MC_STACK_ENV"
elif [ -z "${PAPER_ENV_FILE:-}" ]; then
  if [ -f "$(dirname -- "$MC_RUN_DIR")/deploy/.env" ]; then
    export PAPER_ENV_FILE="$(dirname -- "$MC_RUN_DIR")/deploy/.env"
  elif [ -f "/ssd_data1/users/${USER}/local-configs/mc-harness.${MC_PROJECT}.env" ]; then
    export PAPER_ENV_FILE="/ssd_data1/users/${USER}/local-configs/mc-harness.${MC_PROJECT}.env"
  fi
fi

if [ -n "${PAPER_ENV_FILE:-}" ] && [ -f "${PAPER_ENV_FILE}" ]; then
  perm="$(stat -Lc '%a' "$PAPER_ENV_FILE" 2>/dev/null || echo 'unknown')"
  if [ "$perm" != "600" ]; then
    echo "[WARN] ${PAPER_ENV_FILE} has mode ${perm} (expected 0600); tighten with: chmod 0600 '${PAPER_ENV_FILE}'" >&2
  fi
fi

echo "[INFO] $(date -u +%FT%TZ) SlurmJob=${SLURM_JOB_ID:-local} Host=$(hostname) User=${USER}"
echo "[INFO] Action=${MC_ACTION} Engine=${CONTAINER_ENGINE} Slot=${MC_SLOT} Project=${MC_PROJECT} BasePort=${SLOT_BASE_PORT:-unset}"
echo "[INFO] Repo=${REPO_DIR} Config=${MC_CONFIG} RunDir=${MC_RUN_DIR} Log=${MC_LOG}"

# 5. Signal forwarding for graceful world save + checkpoint + Podman teardown.
CHILD_PID=""
CHILD_IS_SUPERVISOR=0
SHUTDOWN_REQUESTED=0

forward_signal() {
  local sig="$1"
  if [ "$SHUTDOWN_REQUESTED" -eq 1 ]; then
    echo "[WARN] $(date -u +%FT%TZ) ${sig} received again; graceful shutdown already in progress (PID=${CHILD_PID:-none})" >&2
    return 0
  fi
  SHUTDOWN_REQUESTED=1
  echo "[WARN] $(date -u +%FT%TZ) Received ${sig}; forwarding SIGTERM to child ${CHILD_PID:-none} for graceful save & teardown..." >&2
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    # When CHILD_PID is Python Supervisor (resume mode), send SIGTERM only to
    # Supervisor itself so we never kill its active podman exec save/stop/tar
    # child subprocesses mid-teardown. Only fan out to direct children when
    # CHILD_PID is the bash run-paper.sh wrapper.
    if [ "$CHILD_IS_SUPERVISOR" -eq 0 ] && command -v pkill >/dev/null 2>&1; then
      pkill -TERM -P "$CHILD_PID" 2>/dev/null || true
    fi
    kill -TERM "$CHILD_PID" 2>/dev/null || true
  fi
}

wait_for_child() {
  local rc=0
  while true; do
    if wait "$CHILD_PID"; then
      rc=0
      break
    else
      rc=$?
      # Keep waiting if wait(1) was interrupted by a trapped signal (>128)
      # while the child is still executing graceful cleanup.
      if [ "$rc" -gt 128 ] && kill -0 "$CHILD_PID" 2>/dev/null; then
        continue
      fi
      break
    fi
  done
  return "$rc"
}

trap 'forward_signal SIGTERM' TERM
trap 'forward_signal SIGINT' INT

cd "$REPO_DIR"

# Helper: extract runtime metadata from an existing manifest.json for seamless resume slices.
read_manifest_meta() {
  PYTHONPATH="${REPO_DIR}/src${SITE_PACKAGES:+:$SITE_PACKAGES}" "$PYTHON_BIN" - "${MC_RUN_DIR}/manifest.json" <<'PYMETA'
import json, sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
cfg = manifest.get("config") or {}
server = cfg.get("server") or {}
runtime = cfg.get("runtime") or {}
model = cfg.get("model") or {}

print("MANIFEST_SERVER_CONTAINER=" + str(server.get("managed_container") or "minecraft-paper-server"))
print("MANIFEST_WORLD_DIR=" + str(server.get("world_dir") or ""))
print("MANIFEST_API_KEY_ENV=" + str(model.get("api_key_env") or ""))
urls = []
if runtime.get("url"):
    urls.append(str(runtime["url"]).rstrip("/"))
for v in (runtime.get("urls") or {}).values():
    if v:
        urls.append(str(v).rstrip("/"))
print("MANIFEST_BOT_URLS=" + " ".join(urls))
tokens = [str(v) for v in (runtime.get("token_envs") or {}).values() if v]
print("MANIFEST_TOKEN_ENVS=" + " ".join(tokens))
PYMETA
}

# Helper: run a seamless resume slice when MC_RUN_DIR/manifest.json already exists.
run_resume_mode() {
  local is_prepare="${1:-0}"
  local manifest_file="${MC_RUN_DIR}/manifest.json"
  if [ ! -f "$manifest_file" ]; then
    echo "[ERROR] Cannot resume: manifest not found at ${manifest_file}" >&2
    exit 2
  fi

  local MANIFEST_SERVER_CONTAINER="" MANIFEST_WORLD_DIR="" MANIFEST_API_KEY_ENV=""
  local MANIFEST_BOT_URLS="" MANIFEST_TOKEN_ENVS=""
  local line key val
  while IFS= read -r line; do
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      MANIFEST_SERVER_CONTAINER) MANIFEST_SERVER_CONTAINER="$val" ;;
      MANIFEST_WORLD_DIR) MANIFEST_WORLD_DIR="$val" ;;
      MANIFEST_API_KEY_ENV) MANIFEST_API_KEY_ENV="$val" ;;
      MANIFEST_BOT_URLS) MANIFEST_BOT_URLS="$val" ;;
      MANIFEST_TOKEN_ENVS) MANIFEST_TOKEN_ENVS="$val" ;;
    esac
  done < <(read_manifest_meta)

  local server_container="${PAPER_SERVER_CONTAINER:-$MANIFEST_SERVER_CONTAINER}"
  local stack_project="${PAPER_STACK_PROJECT:-}"
  if [ -z "$stack_project" ]; then
    if [[ "$server_container" == *-server ]]; then
      stack_project="${server_container%-server}"
    else
      stack_project="$MC_PROJECT"
    fi
  fi

  local run_base_dir
  run_base_dir="$(dirname -- "$MC_RUN_DIR")"
  local compose_file="${PAPER_COMPOSE_FILE:-}"
  if [ -z "$compose_file" ]; then
    if [ -f "${run_base_dir}/deploy/compose.yaml" ]; then
      compose_file="${run_base_dir}/deploy/compose.yaml"
    elif [ -f "${REPO_DIR}/infra/compose.${stack_project}.yaml" ]; then
      compose_file="${REPO_DIR}/infra/compose.${stack_project}.yaml"
    else
      compose_file="${REPO_DIR}/infra/compose.paper.yaml"
    fi
  fi
  case "$compose_file" in
    /*) ;;
    *) compose_file="${REPO_DIR}/${compose_file}" ;;
  esac

  local stack_env="${PAPER_ENV_FILE:-}"
  if [ -z "$stack_env" ]; then
    for candidate in \
      "${run_base_dir}/deploy/.env" \
      "/ssd_data1/users/${USER}/local-configs/mc-harness.${stack_project}.env" \
      "${REPO_DIR}/infra/.env.${stack_project}"; do
      if [ -f "$candidate" ]; then
        stack_env="$candidate"
        break
      fi
    done
  fi
  if [ -n "$stack_env" ] && [ -f "$stack_env" ]; then
    # Fill in per-project bot/worker tokens without clobbering personal keys from MC_LOCAL_ENV.
    load_env_file_safe "$stack_env" 1 0
  fi

  podman info >/dev/null 2>&1 || { echo "[ERROR] Rootless Podman runtime unavailable" >&2; exit 2; }
  [ -f "$compose_file" ] || { echo "[ERROR] Compose file not found: ${compose_file}" >&2; exit 2; }

  if [ -n "$MANIFEST_API_KEY_ENV" ] && [ -z "${!MANIFEST_API_KEY_ENV:-}" ]; then
    echo "[ERROR] Required API key env var is unset: ${MANIFEST_API_KEY_ENV}" >&2
    exit 2
  fi
  local tok
  for tok in $MANIFEST_TOKEN_ENVS; do
    if [ -z "${!tok:-}" ]; then
      echo "[ERROR] Required bot token env var is unset: ${tok}" >&2
      exit 2
    fi
  done

  if [ "$is_prepare" = "1" ]; then
    local web_warn=""
    web_warn="$(PYTHONPATH="${REPO_DIR}/src${SITE_PACKAGES:+:$SITE_PACKAGES}" "$PYTHON_BIN" - "${manifest_file}" <<'PYWEB' 2>/dev/null || true
import json, os, sys
from pathlib import Path
manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
web = ((manifest.get("config") or {}).get("web") or {})
if web.get("enabled"):
    env_name = web.get("api_key_env") or web.get("search_key_env") or ""
    if env_name and not os.environ.get(str(env_name)):
        print(env_name)
PYWEB
)"
    if [ -n "$web_warn" ]; then
      echo "[WARN] web.enabled=true in manifest but web API key env var is unset: ${web_warn}" >&2
    fi
    echo "PREPARED_RESUME $(date -u +%FT%TZ)"
    echo "  engine=${CONTAINER_ENGINE}"
    echo "  run_dir=${MC_RUN_DIR}"
    echo "  stack_project=${stack_project}"
    echo "  server_container=${server_container}"
    echo "  compose=${compose_file}"
    echo "  stack_env=${stack_env:-none}"
    echo "NEXT: sbatch --export=ALL,MC_RUN_DIR=${MC_RUN_DIR} scripts/slurm_paper_run.sbatch"
    return 0
  fi

  local stack_args=(--engine podman --project "$stack_project" --compose "$compose_file")
  if [ -n "$stack_env" ] && [ -f "$stack_env" ]; then
    stack_args+=(--env-file "$stack_env")
  fi

  local resume_cleaned=0
  resume_teardown() {
    if [ "$resume_cleaned" -eq 1 ]; then
      return 0
    fi
    resume_cleaned=1
    echo "[INFO] $(date -u +%FT%TZ) Resume slice teardown: saving world & stopping stack (${stack_project})"
    if podman inspect -f '{{.State.Running}}' "$server_container" 2>/dev/null | grep -q true; then
      if command -v timeout >/dev/null 2>&1; then
        timeout 20 podman exec "$server_container" harness-control save >/dev/null 2>&1 || true
        timeout 55 podman exec "$server_container" harness-control stop >/dev/null 2>&1 || true
      else
        podman exec "$server_container" harness-control save >/dev/null 2>&1 || true
        podman exec "$server_container" harness-control stop >/dev/null 2>&1 || true
      fi
      podman stop --time 60 "$server_container" >/dev/null 2>&1 || true
    fi
    if [ "$SHUTDOWN_REQUESTED" -eq 1 ] && [ "${MC_BACKUP_ON_TERM:-0}" != "1" ]; then
      echo "[INFO] Skipping synchronous world tar backup during SIGTERM shutdown to stay within B:TERM@300 grace window"
    elif [ -n "$MANIFEST_WORLD_DIR" ]; then
      local world_root stamp archive
      world_root="$(dirname -- "$MANIFEST_WORLD_DIR")"
      if [ -d "${world_root}/world" ]; then
        stamp="$(date -u +%Y%m%dT%H%M%SZ)"
        archive="${MC_BACKUP_DIR}/world-${stamp}-after-resume.tar.gz"
        if command -v timeout >/dev/null 2>&1; then
          timeout 90 tar -czf "$archive" -C "$world_root" world logs 2>/dev/null || true
        else
          tar -czf "$archive" -C "$world_root" world logs 2>/dev/null || true
        fi
        echo "[INFO] World backup archive: ${archive}"
      fi
    fi
    # stack down handles remaining containers, worker sandboxes, launchers, and
    # networks (and skips save/stop when the server container is already stopped).
    PYTHONPATH="${REPO_DIR}/src${SITE_PACKAGES:+:$SITE_PACKAGES}" \
      "$PYTHON_BIN" -m minecraft_harness.cli stack down "${stack_args[@]}" >/dev/null 2>&1 || true
    echo "[INFO] $(date -u +%FT%TZ) Resume slice teardown complete"
  }

  echo "[INFO] $(date -u +%FT%TZ) Bringing up Podman stack for resume slice (project=${stack_project})"
  if ! PYTHONPATH="${REPO_DIR}/src${SITE_PACKAGES:+:$SITE_PACKAGES}" \
       "$PYTHON_BIN" -m minecraft_harness.cli stack up "${stack_args[@]}"; then
    echo "[ERROR] mc-harness stack up failed on podman" >&2
    if podman inspect -f '{{.State.Running}}' "$server_container" 2>/dev/null | grep -q true; then
      echo "[ERROR] ${server_container} is already running; refusing to tear down active stack" >&2
      return 2
    fi
    resume_teardown
    return 2
  fi

  local deadline=$((SECONDS + MC_STACK_START_TIMEOUT_S))
  local server_ready=0
  while [ "$SECONDS" -lt "$deadline" ] && [ "$SHUTDOWN_REQUESTED" -eq 0 ]; do
    if podman exec "$server_container" timeout 3 harness-control ready >/dev/null 2>&1; then
      server_ready=1
      break
    fi
    if ! podman inspect -f '{{.State.Running}}' "$server_container" 2>/dev/null | grep -q true; then
      echo "[ERROR] Server container ${server_container} stopped before readiness" >&2
      resume_teardown
      return 2
    fi
    sleep 2
  done
  if [ "$SHUTDOWN_REQUESTED" -eq 1 ]; then
    resume_teardown
    return 143
  fi
  if [ "$server_ready" -ne 1 ]; then
    echo "[ERROR] Timed out after ${MC_STACK_START_TIMEOUT_S}s waiting for Minecraft server readiness (${server_container})" >&2
    resume_teardown
    return 2
  fi

  if [ "$SHUTDOWN_REQUESTED" -eq 0 ] && [ -n "$MANIFEST_BOT_URLS" ]; then
    deadline=$((SECONDS + MC_STACK_START_TIMEOUT_S))
    local bots_ready=0
    while [ "$SECONDS" -lt "$deadline" ] && [ "$SHUTDOWN_REQUESTED" -eq 0 ]; do
      local ready=1 url
      for url in $MANIFEST_BOT_URLS; do
        if ! curl -fsS --max-time 2 "${url}/health" >/dev/null 2>&1; then
          ready=0
          break
        fi
      done
      if [ "$ready" -eq 1 ]; then
        bots_ready=1
        break
      fi
      sleep 2
    done
    if [ "$SHUTDOWN_REQUESTED" -eq 1 ]; then
      resume_teardown
      return 143
    fi
    if [ "$bots_ready" -ne 1 ]; then
      echo "[ERROR] Timed out after ${MC_STACK_START_TIMEOUT_S}s waiting for bot /health endpoints" >&2
      resume_teardown
      return 2
    fi
  fi

  if [ "$SHUTDOWN_REQUESTED" -eq 1 ]; then
    resume_teardown
    return 143
  fi

  local resume_src="${REPO_DIR}/src"
  if [ "${MC_USE_SNAPSHOT_SRC:-1}" != "0" ] && [ -d "${MC_RUN_DIR}/source-snapshot/src" ]; then
    resume_src="${MC_RUN_DIR}/source-snapshot/src"
    echo "[INFO] $(date -u +%FT%TZ) Using frozen source snapshot for resume Supervisor: ${resume_src}"
  fi
  echo "[INFO] $(date -u +%FT%TZ) Resuming Supervisor for ${MC_RUN_DIR} (log=${MC_LOG})"
  CHILD_IS_SUPERVISOR=1
  PYTHONPATH="${resume_src}${SITE_PACKAGES:+:$SITE_PACKAGES}" \
    "$PYTHON_BIN" -m minecraft_harness.cli resume "$MC_RUN_DIR" >> "$MC_LOG" 2>&1 &
  CHILD_PID=$!

  local rc=0
  wait_for_child || rc=$?
  CHILD_PID=""
  CHILD_IS_SUPERVISOR=0
  resume_teardown
  return "$rc"
}

# 6. Execute requested action.
RC=0
if [ "$MC_PREPARE_ONLY" = "1" ]; then
  if [ "$MC_ACTION" = "resume" ] || [ -f "${MC_RUN_DIR}/manifest.json" ]; then
    run_resume_mode 1 || RC=$?
  else
    "${REPO_DIR}/run-paper.sh" --prepare || RC=$?
  fi
  exit "$RC"
fi

if [ "$MC_ACTION" = "resume" ] || [ -f "${MC_RUN_DIR}/manifest.json" ]; then
  echo "[INFO] Existing manifest detected or resume requested; launching seamless resume slice"
  run_resume_mode 0 || RC=$?
else
  echo "[INFO] Launching fresh paper run via run-paper.sh --start (foreground in Slurm allocation)"
  CHILD_IS_SUPERVISOR=0
  "${REPO_DIR}/run-paper.sh" --start &
  CHILD_PID=$!
  wait_for_child || RC=$?
  CHILD_PID=""
fi

echo "[INFO] $(date -u +%FT%TZ) Slurm job step finished (rc=${RC}, shutdown_requested=${SHUTDOWN_REQUESTED})"
if [ "$SHUTDOWN_REQUESTED" -eq 1 ]; then
  echo "[INFO] To continue on the next 24h Slurm cpu slice, re-submit with the same MC_RUN_DIR:"
  resume_exports="ALL,MC_RUN_DIR=${MC_RUN_DIR}"
  if [ -n "${PAPER_COMPOSE_FILE:-}" ]; then
    resume_exports="${resume_exports},MC_COMPOSE_FILE=${PAPER_COMPOSE_FILE}"
  fi
  if [ -n "${PAPER_ENV_FILE:-}" ]; then
    resume_exports="${resume_exports},MC_STACK_ENV=${PAPER_ENV_FILE}"
  fi
  echo "[INFO]   sbatch --export=${resume_exports} ${REPO_DIR}/scripts/slurm_paper_run.sbatch"
fi
exit "$RC"
