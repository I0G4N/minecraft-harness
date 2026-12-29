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

# Safe default: prepare only. Starting a paid paper run is always an explicit
# operator action (`--start`).
MODE=prepare
for argument in "$@"; do
  case "$argument" in
    --start) MODE=start ;;
    --prepare) MODE=prepare ;;
    -h|--help)
      echo "usage: $0 [--prepare|--start]"
      echo "  --prepare  validate config/world/paths, Pi extensions and the runner image; do not start (default)"
      echo "  --start    explicitly start the configured paper run"
      exit 0
      ;;
    *)
      echo "$0: unknown argument: $argument" >&2
      exit 2
      ;;
  esac
done

RUN_DIR="${PAPER_RUN_DIR:-$DEST/mc-runs/four-agent-paper-container-next}"
LOG="${PAPER_LOG:-$DEST/mc-logs/four-agent-paper-container-next.log}"
BACKUP_DIR="${PAPER_BACKUP_DIR:-$DEST/server-data-backups}"
mkdir -p "$RUN_DIR" "$(dirname "$LOG")" "$BACKUP_DIR"
cd "$H"
CONFIG="${PAPER_CONFIG:-configs/paper/minecraft-paper-runner-20261022.yaml}"
case "$CONFIG" in
  /*) ;;
  *) CONFIG="$H/$CONFIG" ;;
esac

# Host wrapper Python: prefer explicit override, then user data-disk venv, then repo venv, then python3.
PYTHON_BIN="${HARNESS_PYTHON:-}"
if [ -z "$PYTHON_BIN" ] && [ -n "${USER:-}" ] && [ -x "/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python" ]; then
  PYTHON_BIN="/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python"
fi
if [ -z "$PYTHON_BIN" ] && [ -x "$H/.venv/bin/python" ]; then
  PYTHON_BIN="$H/.venv/bin/python"
fi
if [ -z "$PYTHON_BIN" ] && [ -x "$H/.test-venv/bin/python" ]; then
  PYTHON_BIN="$H/.test-venv/bin/python"
fi
if [ -z "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi
[ -n "$PYTHON_BIN" ] || { echo "$0: no usable Python interpreter" >&2; exit 2; }

find_site_packages() {
  local venv_dir candidate
  venv_dir="$(dirname -- "$(dirname -- "$PYTHON_BIN")")"
  for candidate in "$venv_dir"/lib/python3.*/site-packages "$H"/.venv/lib/python3.*/site-packages; do
    if [ -d "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 0
}

load_dotenv_file() {
  local file="$1"
  local overwrite="${2:-1}"
  [ -f "$file" ] || return 0
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [ -z "$line" ] && continue
    case "$line" in \#*) continue ;; esac
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    # Strip matching surrounding quotes when present.
    if [[ "$value" == \'*\' && ${#value} -ge 2 ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "$value" == \"*\" && ${#value} -ge 2 ]]; then
      value="${value:1:${#value}-2}"
    fi
    # Never clobber an already-exported shell variable with an empty value.
    if [ -z "$value" ] && [ -n "${!key:-}" ]; then
      continue
    fi
    if [ "$overwrite" = "0" ] && [ -n "${!key:-}" ]; then
      continue
    fi
    export "$key=$value"
  done < "$file"
}

# Preserve any explicit caller CONTAINER_ENGINE so .env files cannot override it,
# while allowing ENV_FILE to configure CONTAINER_ENGINE when the caller did not.
CALLER_CONTAINER_ENGINE="${CONTAINER_ENGINE:-}"

# Load optional podman-wt-env worktree file first (without overwriting shell env).
if [ -f "$H/.env.worktree" ]; then
  load_dotenv_file "$H/.env.worktree" 0
fi
WORKTREE_CONTAINER_ENGINE="${CONTAINER_ENGINE:-}"

resolve_engine() {
  local explicit="${CONTAINER_ENGINE:-}"
  if [ "$explicit" = "podman" ] || [ "$explicit" = "docker" ]; then
    printf '%s\n' "$explicit"
    return 0
  fi
  local has_podman=0 has_docker=0 docker_ok=0
  command -v podman >/dev/null 2>&1 && has_podman=1
  command -v docker >/dev/null 2>&1 && has_docker=1
  if [ "$has_docker" = 1 ] && [ -r /var/run/docker.sock ] && [ -w /var/run/docker.sock ]; then
    docker_ok=1
  fi
  if [ "$has_podman" = 1 ] && { [ "$docker_ok" = 0 ] || [ -f "$H/.env.worktree" ] || [ -n "${SLOT_BASE_PORT:-}" ]; }; then
    printf '%s\n' podman
    return 0
  fi
  if [ "$docker_ok" = 1 ]; then
    printf '%s\n' docker
    return 0
  fi
  if [ "$has_podman" = 1 ]; then
    printf '%s\n' podman
    return 0
  fi
  echo "run-paper.sh: no usable container engine (install podman or grant docker access)" >&2
  exit 2
}

ENGINE="$(resolve_engine)"
export CONTAINER_ENGINE="$ENGINE"
CTR_BIN="$(command -v "$ENGINE")"

# Container runner settings (overwritten from frozen config during preflight).
RUNNER_MODE=""
RUNNER_IMAGE="minecraft-harness-workspace:local"
RUNNER_PYTHON="/usr/bin/python3.11"
PI_RUNTIME_ROOT="${HARNESS_PI_RUNTIME_ROOT:-$H/pi_runtime}"

RUNTIME_KIND="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYRT' || echo python
import sys, yaml
data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
rt = str((data.get("runtime") or {}).get("runner_runtime") or "python").strip()
print(rt if rt in {"python", "pi", "codex", "dsh"} else "python")
PYRT
)"
PI_CLI="${HARNESS_PI_CLI:-$PI_RUNTIME_ROOT/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js}"
CODEX_PACKAGE_DIR=""
CODEX_MODELS_CACHE=""
CODEX_AUTH_PATH=""
CODEX_MODEL_KIND=""
DSH_PACKAGE_DIR=""
DSH_NODE_DIR=""
if [ "$RUNTIME_KIND" = "codex" ]; then
  codex_paths="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYCODEX' || true
import sys, yaml
from pathlib import Path
data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
rt = data.get("runtime") or {}
model = data.get("model") or {}
pkg = rt.get("codex_package_dir") or str(Path.home() / ".codex/packages/standalone/current")
cache = rt.get("codex_models_cache") or str(Path.home() / ".codex/models_cache.json")
auth = model.get("codex_auth_path") or str(Path.home() / ".codex/auth.json")
print("CODEX_PACKAGE_DIR=" + str(Path(pkg).expanduser().resolve()))
print("CODEX_MODELS_CACHE=" + str(Path(cache).expanduser().resolve()))
print("CODEX_AUTH_PATH=" + str(Path(auth).expanduser()))
print("CODEX_MODEL_KIND=" + str(model.get("kind") or ""))
PYCODEX
)"
  while IFS='=' read -r k v; do
    case "$k" in
      CODEX_PACKAGE_DIR) CODEX_PACKAGE_DIR="$v" ;;
      CODEX_MODELS_CACHE) CODEX_MODELS_CACHE="$v" ;;
      CODEX_AUTH_PATH) CODEX_AUTH_PATH="$v" ;;
      CODEX_MODEL_KIND) CODEX_MODEL_KIND="$v" ;;
    esac
  done <<< "$codex_paths"
  if [ -z "$CODEX_PACKAGE_DIR" ] || [ ! -x "$CODEX_PACKAGE_DIR/bin/codex" ]; then
    echo "run-paper.sh: Codex runtime selected but binary is missing/non-executable: ${CODEX_PACKAGE_DIR:-<unset>}/bin/codex" >&2
    exit 2
  fi
  if [ -z "$CODEX_MODELS_CACHE" ] || [ ! -r "$CODEX_MODELS_CACHE" ]; then
    echo "run-paper.sh: Codex runtime selected but models_cache.json is missing/unreadable: ${CODEX_MODELS_CACHE:-<unset>}" >&2
    exit 2
  fi
  if ! "$PYTHON_BIN" -c 'import json, sys; data = json.load(open(sys.argv[1], encoding="utf-8")); assert isinstance(data, dict)' "$CODEX_MODELS_CACHE" >/dev/null 2>&1; then
    echo "run-paper.sh: Codex models_cache.json is not valid JSON object: ${CODEX_MODELS_CACHE}" >&2
    exit 2
  fi
  if [ "$CODEX_MODEL_KIND" = "codex_responses" ] && { [ -z "$CODEX_AUTH_PATH" ] || [ ! -r "$CODEX_AUTH_PATH" ]; }; then
    echo "run-paper.sh: Codex OAuth runtime selected but auth.json is missing/unreadable: ${CODEX_AUTH_PATH:-<unset>}" >&2
    exit 2
  fi
elif [ "$RUNTIME_KIND" = "dsh" ]; then
  dsh_paths="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYDSH' || true
import sys, yaml
from pathlib import Path
data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
rt = data.get("runtime") or {}
pkg = rt.get("dsh_package_dir") or ""
node_dir = rt.get("dsh_node_dir") or ""
if pkg:
    pkg = str(Path(pkg).expanduser().resolve())
if node_dir:
    node_dir = str(Path(node_dir).expanduser().resolve())
print("DSH_PACKAGE_DIR=" + pkg)
print("DSH_NODE_DIR=" + node_dir)
PYDSH
)"
  while IFS='=' read -r k v; do
    case "$k" in
      DSH_PACKAGE_DIR) DSH_PACKAGE_DIR="$v" ;;
      DSH_NODE_DIR) DSH_NODE_DIR="$v" ;;
    esac
  done <<< "$dsh_paths"
  if [ -z "$DSH_NODE_DIR" ] || [ ! -x "$DSH_NODE_DIR/bin/node" ]; then
    echo "run-paper.sh: DSH runtime selected but Node 24 binary is missing/non-executable: ${DSH_NODE_DIR:-<unset>}/bin/node" >&2
    exit 2
  fi
  if ! "$DSH_NODE_DIR/bin/node" -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 24 ? 0 : 1)' >/dev/null 2>&1; then
    echo "run-paper.sh: DSH runtime requires Node >= 24 at $DSH_NODE_DIR/bin/node" >&2
    exit 2
  fi
  if [ -z "$DSH_PACKAGE_DIR" ] || [ ! -f "$DSH_PACKAGE_DIR/node_modules/@deepseek-ai/dsh/lib/bin.js" ]; then
    echo "run-paper.sh: DSH runtime selected but bin.js is missing under: ${DSH_PACKAGE_DIR:-<unset>}" >&2
    exit 2
  fi
elif [ "$RUNTIME_KIND" = "pi" ]; then
  if [ ! -f "$PI_CLI" ]; then
    echo "run-paper.sh: Pi runtime selected but CLI is missing: $PI_CLI" >&2
    echo "install it with: npm ci --prefix $H/pi_runtime --ignore-scripts --no-audit --no-fund" >&2
    exit 2
  fi
  if ! command -v node >/dev/null 2>&1; then
    echo "run-paper.sh: Pi runtime selected but node is not on PATH" >&2
    exit 2
  fi
  if ! node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)' >/dev/null 2>&1; then
    echo "run-paper.sh: Pi runtime requires Node >= 22 (found $(node --version 2>/dev/null))" >&2
    exit 2
  fi
fi

SERVER_CONTAINER="${PAPER_SERVER_CONTAINER:-}"
if [ -z "$SERVER_CONTAINER" ] && [ -f "$CONFIG" ]; then
  parsed="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYCONFIG' || true
import sys, yaml
data = yaml.safe_load(open(sys.argv[1], encoding='utf-8')) or {}
print((data.get('server') or {}).get('managed_container') or '')
PYCONFIG
)"
  if [ -n "$parsed" ]; then
    SERVER_CONTAINER="$parsed"
  fi
fi
if [ -z "$SERVER_CONTAINER" ] && [ -n "${PAPER_CONFIG:-}" ]; then
  echo "run-paper.sh: cannot read server.managed_container from PAPER_CONFIG=$CONFIG" >&2
  exit 2
fi
SERVER_CONTAINER="${SERVER_CONTAINER:-minecraft-paper-server}"

ENV_FILE="${PAPER_ENV_FILE:-}"
if [ -z "$ENV_FILE" ] && [[ "$SERVER_CONTAINER" == *-server ]]; then
  proj_guess="${SERVER_CONTAINER%-server}"
  for candidate in \
    "${USER:+/ssd_data1/users/${USER}/local-configs/mc-harness.${proj_guess}.env}" \
    "$H/infra/.env.${proj_guess}"; do
    if [ -n "$candidate" ] && [ -f "$candidate" ]; then
      ENV_FILE="$candidate"
      break
    fi
  done
fi
if [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ]; then
  if [ -z "$CALLER_CONTAINER_ENGINE" ]; then
    CONTAINER_ENGINE="$WORKTREE_CONTAINER_ENGINE"
  fi
  load_dotenv_file "$ENV_FILE" 1
  if [ -n "$CALLER_CONTAINER_ENGINE" ]; then
    export CONTAINER_ENGINE="$CALLER_CONTAINER_ENGINE"
  else
    ENGINE="$(resolve_engine)"
    export CONTAINER_ENGINE="$ENGINE"
    CTR_BIN="$(command -v "$ENGINE")"
  fi
fi

STACK_PROJECT="${PAPER_STACK_PROJECT:-}"
if [ -n "${PAPER_STACK_FILTER:-}" ]; then
  STACK_SELECTOR=(--filter "name=$PAPER_STACK_FILTER")
elif [[ "$SERVER_CONTAINER" == *-server ]]; then
  STACK_PROJECT="${STACK_PROJECT:-${SERVER_CONTAINER%-server}}"
  STACK_SELECTOR=(--filter "label=com.docker.compose.project=$STACK_PROJECT")
else
  STACK_SELECTOR=(--filter "name=$SERVER_CONTAINER")
fi
STACK_PROJECT="${STACK_PROJECT:-minecraft-paper}"

COMPOSE_FILE="${PAPER_COMPOSE_FILE:-$H/infra/compose.paper.yaml}"
case "$COMPOSE_FILE" in
  /*) ;;
  *) COMPOSE_FILE="$H/$COMPOSE_FILE" ;;
esac
STACK_START_TIMEOUT_S="${PAPER_STACK_START_TIMEOUT_S:-300}"

fail() {
  echo "run-paper.sh: PREFLIGHT FAILED: $*" >&2
  echo "run-paper.sh: nothing was started; resolve the condition and re-run --prepare." >&2
  exit 2
}

resolve_world_path() {
  local resolved=""
  resolved="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYWORLD' || true
import sys
from pathlib import Path
from minecraft_harness.config import load_config
print(Path(load_config(sys.argv[1])['server']['world_dir']).resolve())
PYWORLD
)"
  printf '%s\n' "${resolved:-$H/infra/server-data/world}"
}

read_runner_settings() {
  local resolved=""
  resolved="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYRUNNER' || true
import sys, yaml
data = yaml.safe_load(open(sys.argv[1], encoding='utf-8')) or {}
runtime = data.get('runtime') or {}
defaults = {
    'runner_mode': 'inprocess',
    'runner_container_image': 'minecraft-harness-workspace:local',
    'runner_container_python': '/usr/bin/python3.11',
}
for key, default in defaults.items():
    value = runtime.get(key)
    print(key + '=' + (value if isinstance(value, str) and value else default))
PYRUNNER
)"
  while IFS='=' read -r key value; do
    [ -n "$key" ] || continue
    case "$key" in
      runner_mode) RUNNER_MODE="$value" ;;
      runner_container_image) RUNNER_IMAGE="$value" ;;
      runner_container_python) RUNNER_PYTHON="$value" ;;
    esac
  done <<< "$resolved"
}

config_model_api_key_env() {
  PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYAPIKEY' || true
import sys, yaml

data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
model = data.get("model") or {}
if model.get("kind") in ("chat_completions", "openai_responses"):
    env_name = model.get("api_key_env")
    if isinstance(env_name, str) and env_name.strip():
        print(env_name.strip())
PYAPIKEY
}

config_ports() {
  PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" <<'PYPORTS'
import sys
from urllib.parse import urlparse
import yaml

data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
runtime = data.get("runtime") or {}
ports = set()
urls = []
if runtime.get("url"):
    urls.append(str(runtime["url"]))
for value in (runtime.get("urls") or {}).values():
    if value:
        urls.append(str(value))
for url in urls:
    port = urlparse(url).port
    if port:
        ports.add(int(port))
for port in (runtime.get("viewer_ports") or {}).values():
    if isinstance(port, int) and 0 < port < 65536:
        ports.add(port)
for port in sorted(ports):
    print(port)
PYPORTS
}

# >>> run-paper container image probe (unit-testable block) >>>
probe_runner_image() {
  local image="${RUNNER_IMAGE:-minecraft-harness-workspace:local}"
  local python_bin="${RUNNER_PYTHON:-/usr/bin/python3.11}"
  local site_packages
  site_packages="$(find_site_packages)"
  if ! command -v "$CTR_BIN" >/dev/null 2>&1; then
    echo "run-paper.sh: WARNING: $ENGINE CLI unavailable; skipped container image probe (nothing was started)" >&2
    return 1
  fi
  if ! "$CTR_BIN" info >/dev/null 2>&1; then
    echo "run-paper.sh: WARNING: $ENGINE runtime unavailable; cannot probe runner image $image (nothing was started)" >&2
    return 1
  fi
  if ! "$CTR_BIN" image inspect "$image" >/dev/null 2>&1; then
    echo "run-paper.sh: runner image is not available locally: $image" >&2
    return 1
  fi
  if ! command -v timeout >/dev/null 2>&1; then
    echo "run-paper.sh: WARNING: timeout(1) unavailable; cannot bound the container image probe (nothing was started)" >&2
    return 1
  fi
  local user_flags=() ro_flags=(--read-only)
  if [ "$ENGINE" = podman ]; then
    user_flags=(--userns=keep-id --user "$(id -u):$(id -g)")
    ro_flags=(--read-only --read-only-tmpfs=false)
  else
    user_flags=(--user "$(id -u):$(id -g)")
  fi
  local mounts=(
    "--mount" "type=bind,src=$H/src,dst=$H/src,readonly"
  )
  if [ "$RUNTIME_KIND" = pi ]; then
    mounts+=("--mount" "type=bind,src=$PI_RUNTIME_ROOT,dst=$PI_RUNTIME_ROOT,readonly")
  elif [ "$RUNTIME_KIND" = codex ]; then
    mounts+=("--mount" "type=bind,src=$CODEX_PACKAGE_DIR,dst=/opt/codex,readonly")
  elif [ "$RUNTIME_KIND" = dsh ]; then
    mounts+=("--mount" "type=bind,src=$DSH_PACKAGE_DIR,dst=/opt/dsh,readonly")
    mounts+=("--mount" "type=bind,src=$DSH_NODE_DIR,dst=/opt/dsh-node,readonly")
  fi
  if [ -n "$site_packages" ]; then
    mounts+=("--mount" "type=bind,src=$site_packages,dst=$site_packages,readonly")
  fi
  local probe_script='set -eu
codex_version="n/a"
if [ "${PROBE_RUNTIME_KIND:-python}" = "pi" ]; then
  command -v node >/dev/null 2>&1 || { echo "node is missing from the runner image"; exit 1; }
  node_version="$(node --version 2>/dev/null)" || { echo "node --version failed"; exit 1; }
  node_major="${node_version#v}"
  node_major="${node_major%%.*}"
  case "$node_major" in ""|*[!0-9]*) echo "cannot parse node version: $node_version"; exit 1 ;; esac
  if [ "$node_major" -lt 22 ]; then echo "node $node_version is older than 22"; exit 1; fi
  if [ ! -f "$PROBE_PI_CLI" ]; then echo "Pi CLI is missing in the mounted pi_runtime: $PROBE_PI_CLI"; exit 1; fi
  for extension in mc-ipc.js compaction-hygiene.js minecraft-tools.js observer-tools.js; do
    if [ ! -f "$PROBE_PI_RUNTIME/extensions/$extension" ]; then
      echo "Pi extension is missing in the mounted pi_runtime: $PROBE_PI_RUNTIME/extensions/$extension"
      exit 1
    fi
  done
elif [ "${PROBE_RUNTIME_KIND:-python}" = "codex" ]; then
  [ -x /opt/codex/bin/codex ] || { echo "codex binary missing or not executable under /opt/codex/bin/codex"; exit 1; }
  codex_version="$(/opt/codex/bin/codex --version 2>/dev/null)" || { echo "codex --version failed"; exit 1; }
elif [ "${PROBE_RUNTIME_KIND:-python}" = "dsh" ]; then
  [ -x /opt/dsh-node/bin/node ] || { echo "dsh node binary missing or not executable under /opt/dsh-node/bin/node"; exit 1; }
  node_version="$(/opt/dsh-node/bin/node --version 2>/dev/null)" || { echo "dsh node --version failed"; exit 1; }
  node_major="${node_version#v}"
  node_major="${node_major%%.*}"
  case "$node_major" in ""|*[!0-9]*) echo "cannot parse dsh node version: $node_version"; exit 1 ;; esac
  if [ "$node_major" -lt 24 ]; then echo "dsh node $node_version is older than 24"; exit 1; fi
  [ -f /opt/dsh/node_modules/@deepseek-ai/dsh/lib/bin.js ] || { echo "dsh bin.js missing under /opt/dsh/node_modules/@deepseek-ai/dsh/lib/bin.js"; exit 1; }
  dsh_version="$(/opt/dsh-node/bin/node /opt/dsh/node_modules/@deepseek-ai/dsh/lib/bin.js --version 2>/dev/null)" || { echo "dsh --version failed"; exit 1; }
fi
if [ ! -x "$PROBE_PYTHON" ]; then echo "container python is missing or not executable: $PROBE_PYTHON"; exit 1; fi
PYTHONPATH="$PROBE_PYTHONPATH" "$PROBE_PYTHON" -c "import sys, httpx, yaml" || { echo "container python cannot import sys/httpx/yaml"; exit 1; }
echo "ok engine=${PROBE_ENGINE:-unknown} runtime=${PROBE_RUNTIME_KIND:-python} python=$PROBE_PYTHON node=${node_version:-n/a} codex=${codex_version} dsh=${dsh_version:-n/a}"
'
  local output
  if ! output="$(timeout "${PAPER_IMAGE_PROBE_TIMEOUT_S:-120}" "$CTR_BIN" run --rm --network none \
        "${user_flags[@]}" "${ro_flags[@]}" \
        --cap-drop=ALL --security-opt=no-new-privileges \
        "${mounts[@]}" \
        -e "PROBE_ENGINE=$ENGINE" \
        -e "PROBE_RUNTIME_KIND=$RUNTIME_KIND" \
        -e "PROBE_PYTHON=$python_bin" \
        -e "PROBE_PYTHONPATH=$H/src${site_packages:+:$site_packages}" \
        -e "PROBE_PI_RUNTIME=$PI_RUNTIME_ROOT" \
        -e "PROBE_PI_CLI=$PI_CLI" \
        --entrypoint /bin/sh "$image" -c "$probe_script" 2>&1)"; then
    echo "run-paper.sh: container image probe failed for $image: ${output:-probe exited nonzero}" >&2
    return 1
  fi
  echo "run-paper.sh: container image probe OK: $output" >&2
  return 0
}
# <<< run-paper container image probe (unit-testable block) <<<

preflight() {
  [ -f "$CONFIG" ] || fail "config not found: $CONFIG"
  "$CTR_BIN" info >/dev/null 2>&1 || fail "$ENGINE runtime is unavailable; preflight needs read-only container access (nothing was started)"

  if [ -z "${PAPER_ALLOW_SOURCE_DRIFT:-}" ] && [ "$DEST" != "$H" ] && [ -d "$DEST/src/minecraft_harness" ] && [ -d "$H/src/minecraft_harness" ]; then
    local drift
    drift="$(diff -qr --exclude='__pycache__' "$DEST/src/minecraft_harness" "$H/src/minecraft_harness" 2>/dev/null | head -5 || true)"
    if [ -n "$drift" ]; then
      fail "runtime harness source drift between $DEST/src and $H/src: $drift (sync $DEST/src -> $H/src or set PAPER_ALLOW_SOURCE_DRIFT=1)"
    fi
  fi

  if [ -d "$RUN_DIR" ] && [ -n "$(find "$RUN_DIR" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]; then
    fail "run_dir is not empty: $RUN_DIR (choose a new PAPER_RUN_DIR)"
  fi

  local broker_socket broker_bytes
  broker_socket="$(realpath -m "$RUN_DIR" 2>/dev/null || printf '%s' "$RUN_DIR")/broker/socket"
  broker_bytes="$(printf '%s' "$broker_socket" | wc -c)"
  if [ "$broker_bytes" -gt 107 ]; then
    fail "run_dir path is too long for the broker Unix socket (${broker_bytes} bytes > 107): choose a shorter PAPER_RUN_DIR ($broker_socket)"
  fi

  local active project_active
  active="$("$CTR_BIN" ps --format '{{.Names}}' 2>/dev/null | grep -E "^(mc-paper-run|${STACK_PROJECT}-server|${STACK_PROJECT}-(bot|identity|launcher)[0-9]+|${STACK_PROJECT}-rpc-relay)" || true)"
  project_active="$("$CTR_BIN" ps --filter "label=com.docker.compose.project=$STACK_PROJECT" --format '{{.Names}}' 2>/dev/null || true)"
  if [ -n "$project_active" ]; then
    active="${active}"$'\n'"${project_active}"
  fi
  active="$(printf '%s\n' "$active" | tr ' ' '\n' | sed '/^$/d' | sort -u | tr '\n' ' ')"
  if [ -n "$active" ]; then
    fail "an experiment stack is still running: $active Stop the existing run first."
  fi

  if [ "${PAPER_SUPERVISOR_CONTAINER:-0}" = "1" ] && [ "$ENGINE" = "docker" ]; then
    local supervisor_name="${PAPER_SUPERVISOR_CONTAINER_NAME:-${STACK_PROJECT}-supervisor}"
    if "$CTR_BIN" inspect "$supervisor_name" >/dev/null 2>&1; then
      fail "supervisor container already exists: $supervisor_name; remove it first: $CTR_BIN rm -f $supervisor_name"
    fi
  fi

  local leftover_workers
  leftover_workers="$("$CTR_BIN" ps -aq --filter "name=mc-worker-${STACK_PROJECT}-" 2>/dev/null || true)"
  if [ -n "$leftover_workers" ]; then
    fail "leftover worker sandboxes for $STACK_PROJECT: $(printf '%s' "$leftover_workers" | tr '\n' ' '); remove them first: $CTR_BIN rm -f $(printf '%s' "$leftover_workers" | tr '\n' ' ')"
  fi

  local networks
  networks="$("$CTR_BIN" network ls --format '{{.Name}}' 2>/dev/null | grep -E "^${STACK_PROJECT}_(world|control|worker[0-9]+)$" || true)"
  if [ -n "$networks" ]; then
    fail "stack networks for $STACK_PROJECT still exist: $(printf '%s' "$networks" | tr '\n' ' '). Tear down the previous stack first."
  fi

  # Dynamic port collision check parsed from $CONFIG (never hardcoded 3101..3108).
  if command -v ss >/dev/null 2>&1; then
    local ports_regex busy
    ports_regex="$(config_ports 2>/dev/null | paste -sd '|' - || true)"
    if [ -n "$ports_regex" ]; then
      busy="$(ss -ltn 2>/dev/null | awk '{print $4}' | grep -E ":(${ports_regex})$" || true)"
      if [ -n "$busy" ]; then
        fail "configured bot/viewer ports are already in use: $(printf '%s' "$busy" | tr '\n' ' ')"
      fi
    fi
  fi

  local world marker category
  world="$(resolve_world_path)"
  if [ -f "$world/level.dat" ]; then
    marker="$(dirname "$world")/.harness-world.json"
    if [ -f "$marker" ] && grep -q '"run_id"' "$marker"; then
      fail "world is already bound to another run (marker $marker); provision a fresh server-data/world for this run"
    fi
    for category in playerdata stats advancements; do
      if [ -d "$world/$category" ] && [ -n "$(find "$world/$category" -mindepth 1 -print -quit 2>/dev/null)" ]; then
        fail "world contains existing player progress: $world/$category"
      fi
    done
  fi

  if [ -f "$(dirname "$world")/eula.txt" ]; then
    grep -q '^eula=true' "$(dirname "$world")/eula.txt" || fail "EULA is not accepted in $(dirname "$world")/eula.txt"
  elif [ "${ACCEPT_EULA:-}" != "true" ]; then
    fail "EULA is not accepted: set ACCEPT_EULA=true before starting the server"
  fi

  local model_api_key_env
  model_api_key_env="$(config_model_api_key_env)"
  if [ -n "$model_api_key_env" ] && [[ "$model_api_key_env" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${!model_api_key_env:-}" ]; then
    fail "${model_api_key_env} is unset; export the model key before --start"
  fi

  local web_api_key_env
  web_api_key_env="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYWEB' || true
import sys, yaml
data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
web = data.get("web") or {}
if web.get("enabled"):
    env_name = web.get("api_key_env") or web.get("search_key_env")
    if isinstance(env_name, str) and env_name.strip():
        print(env_name.strip())
PYWEB
)"
  if [ -n "$web_api_key_env" ] && [[ "$web_api_key_env" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -z "${!web_api_key_env:-}" ]; then
    echo "run-paper.sh: WARNING: web.enabled=true but ${web_api_key_env} is unset; web search/fetch will return unavailable" >&2
  fi

  if [ "$RUNTIME_KIND" = pi ]; then
    local extension
    for extension in mc-ipc.js compaction-hygiene.js minecraft-tools.js observer-tools.js; do
      if [ ! -f "$PI_RUNTIME_ROOT/extensions/$extension" ]; then
        fail "Pi extension is missing: $PI_RUNTIME_ROOT/extensions/$extension"
      fi
    done
    if [ ! -f "$PI_RUNTIME_ROOT/prctl_guard.c" ] && [ ! -f "$PI_RUNTIME_ROOT/prctl_guard.so" ]; then
      fail "Pi prctl guard source/binary is missing under $PI_RUNTIME_ROOT"
    fi
  fi

  # Per-player bot/admin tokens must be present (use $PYTHON_BIN and fail closed on parse errors).
  local token_names token_name
  if ! token_names="$(PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" <<'PYTOKENS'
import sys, yaml
data = yaml.safe_load(open(sys.argv[1], encoding="utf-8")) or {}
for value in ((data.get("runtime") or {}).get("token_envs") or {}).values():
    if isinstance(value, str) and value:
        print(value)
PYTOKENS
)"; then
    fail "cannot parse runtime.token_envs from $CONFIG with $PYTHON_BIN (install PyYAML in harness Python)"
  fi
  while IFS= read -r token_name; do
    [ -n "$token_name" ] || continue
    [ -n "${!token_name:-}" ] || fail "required bot token environment variable is unset: $token_name"
  done <<< "$token_names"

  read_runner_settings
  if [ -z "$RUNNER_MODE" ]; then
    fail "cannot read runtime.runner_mode from $CONFIG for the container image preflight"
  fi
  if [ "$RUNNER_MODE" = container ]; then
    probe_runner_image || fail "container image preflight failed for ${RUNNER_IMAGE:-unknown}; fix the runner image/runtime before --start (nothing was started)"
  else
    echo "run-paper.sh: runner_mode=$RUNNER_MODE; container image probe not required" >&2
  fi
}

preflight_world() {
  local world marker category
  world="$(resolve_world_path)"
  [ -f "$world/level.dat" ] || fail "world level.dat is missing at $world; the server must generate the fresh world before admission"
  marker="$(dirname "$world")/.harness-world.json"
  if [ -f "$marker" ] && grep -q '"run_id"' "$marker"; then
    fail "world is already bound to another run (marker $marker); provision a fresh server-data/world for this run"
  fi
  for category in playerdata stats advancements; do
    if [ -d "$world/$category" ] && [ -n "$(find "$world/$category" -mindepth 1 -print -quit 2>/dev/null)" ]; then
      fail "world contains existing player progress: $world/$category"
    fi
  done
  if [ -f "$(dirname "$world")/eula.txt" ]; then
    grep -q '^eula=true' "$(dirname "$world")/eula.txt" || fail "EULA is not accepted in $(dirname "$world")/eula.txt"
  elif [ "${ACCEPT_EULA:-}" != "true" ]; then
    fail "EULA is not accepted: set ACCEPT_EULA=true before --start"
  fi
}

stack_up() {
  [ -f "$COMPOSE_FILE" ] || fail "compose file not found: $COMPOSE_FILE (set PAPER_COMPOSE_FILE)"
  echo "STACK_UP engine=$ENGINE project=$STACK_PROJECT file=$COMPOSE_FILE"
  if [ "$ENGINE" = podman ]; then
    local args=(stack up --engine podman --project "$STACK_PROJECT" --compose "$COMPOSE_FILE")
    if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
      args+=(--env-file "$ENV_FILE")
    fi
    if ! PYTHONPATH="$H/src" "$PYTHON_BIN" -m minecraft_harness.cli "${args[@]}"; then
      fail "mc-harness stack up failed on podman"
    fi
  else
    local args=(-p "$STACK_PROJECT" -f "$COMPOSE_FILE")
    if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
      args+=(--env-file "$ENV_FILE")
    fi
    if ! "$CTR_BIN" compose "${args[@]}" up -d; then
      fail "docker compose up failed; inspect the compose output and server logs"
    fi
  fi
}

stack_down() {
  if [ "$ENGINE" = podman ]; then
    local args=(stack down --engine podman --project "$STACK_PROJECT" --compose "$COMPOSE_FILE")
    if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
      args+=(--env-file "$ENV_FILE")
    fi
    PYTHONPATH="$H/src" "$PYTHON_BIN" -m minecraft_harness.cli "${args[@]}" >/dev/null 2>&1 || true
  else
    if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
      "$CTR_BIN" compose -p "$STACK_PROJECT" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" down --remove-orphans >/dev/null 2>&1 || true
    else
      "$CTR_BIN" compose -p "$STACK_PROJECT" -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || true
    fi
  fi
}

cleanup_worker_containers() {
  local ids
  ids="$("$CTR_BIN" ps -aq --filter "name=mc-worker-${STACK_PROJECT}-" 2>/dev/null || true)"
  if [ -n "$ids" ]; then
    echo "WORKER_CLEANUP $(printf '%s' "$ids" | tr '\n' ' ')"
    # shellcheck disable=SC2086
    "$CTR_BIN" rm -f $ids >/dev/null 2>&1 || true
  fi
}

wait_world() {
  local world deadline
  world="$(resolve_world_path)"
  deadline=$((SECONDS + STACK_START_TIMEOUT_S))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if [ -s "$world/level.dat" ]; then
      return 0
    fi
    if ! "$CTR_BIN" inspect -f '{{.State.Running}}' "$SERVER_CONTAINER" 2>/dev/null | grep -q true; then
      fail "server container $SERVER_CONTAINER is not running while waiting for $world/level.dat"
    fi
    sleep 2
  done
  fail "timed out after ${STACK_START_TIMEOUT_S}s waiting for $world/level.dat"
}

wait_server_ready() {
  local deadline
  deadline=$((SECONDS + STACK_START_TIMEOUT_S))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if "$CTR_BIN" exec "$SERVER_CONTAINER" timeout 3 harness-control ready >/dev/null 2>&1; then
      return 0
    fi
    if ! "$CTR_BIN" inspect -f '{{.State.Running}}' "$SERVER_CONTAINER" 2>/dev/null | grep -q true; then
      fail "server container $SERVER_CONTAINER stopped before readiness"
    fi
    sleep 2
  done
  fail "timed out after ${STACK_START_TIMEOUT_S}s waiting for Minecraft server readiness"
}

start_container_supervisor() {
  if [ "$ENGINE" = podman ]; then
    # On Rootless Podman, run a detached session-leader Supervisor directly as the
    # current UID (zero root container, zero podman.sock mount, Slurm-compatible).
    local site_packages
    site_packages="$(find_site_packages)"
    echo "SUPERVISOR_DETACHED engine=podman log=$LOG"
    setsid env CONTAINER_ENGINE=podman PYTHONUNBUFFERED=1 \
      PYTHONPATH="$H/src${site_packages:+:$site_packages}" \
      "$H/scripts/ops/container_supervisor.sh" \
      "$CONFIG" "$RUN_DIR" "$COMPOSE_FILE" "$STACK_PROJECT" \
      "${ENV_FILE:-}" "$LOG" "$DEST" "$H" "$PYTHON_BIN" </dev/null >/dev/null 2>&1 &
    local sup_pid=$!
    echo "SUPERVISOR_PID $sup_pid"
    echo "SUPERVISOR_LOGS tail -f $LOG"
    return 0
  fi

  local name="${PAPER_SUPERVISOR_CONTAINER_NAME:-${STACK_PROJECT}-supervisor}"
  [ -S /var/run/docker.sock ] || fail "docker socket unavailable for container supervisor"
  [ -f "$H/scripts/ops/container_supervisor.sh" ] || fail "missing $H/scripts/ops/container_supervisor.sh"
  if "$CTR_BIN" inspect "$name" >/dev/null 2>&1; then
    fail "supervisor container already exists: $name (stop/remove it first)"
  fi
  local image="$RUNNER_IMAGE"
  local docker_gid="${PAPER_DOCKER_GID:-$(stat -c %g /var/run/docker.sock 2>/dev/null || echo 999)}"
  local temp_env=""
  temp_env="$(mktemp "${TMPDIR:-/tmp}/.mc-sup-env.XXXXXX")"
  chmod 0600 "$temp_env"
  if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
    cat "$ENV_FILE" > "$temp_env"
    printf '\n' >> "$temp_env"
  fi
  # Forward host-exported model API key (e.g. DEEPSEEK_API_KEY, ZHIZENGZENG_API_KEY) cleanly without exposing it in argv.
  local model_api_key_env key_var
  model_api_key_env="$(config_model_api_key_env)"
  for key_var in "$model_api_key_env" DEEPSEEK_API_KEY; do
    if [ -n "$key_var" ] && [[ "$key_var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && [ -n "${!key_var:-}" ] && ! grep -q "^${key_var}=" "$temp_env" 2>/dev/null; then
      printf '%s=%s\n' "$key_var" "${!key_var}" >> "$temp_env"
    fi
  done
  printf 'CONTAINER_ENGINE=docker\nPYTHONUNBUFFERED=1\n' >> "$temp_env"

  local mounts=(-v "$H:$H" -v "$DEST:$DEST"
                -v /var/run/docker.sock:/var/run/docker.sock
                -v /usr/bin/docker:/usr/bin/docker:ro)
  if [ -d /usr/libexec/docker/cli-plugins ]; then
    mounts+=(-v /usr/libexec/docker/cli-plugins:/usr/libexec/docker/cli-plugins:ro)
  fi
  echo "SUPERVISOR_CONTAINER starting name=$name image=$image"
  local rc=0
  "$CTR_BIN" run -d --name "$name" --network host --init \
    --memory "${PAPER_SUPERVISOR_MEMORY:-8g}" \
    --user "$(id -u):$(id -g)" --group-add "$docker_gid" \
    "${mounts[@]}" --env-file "$temp_env" \
    --entrypoint /bin/bash "$image" \
    "$H/scripts/ops/container_supervisor.sh" \
    "$CONFIG" "$RUN_DIR" "$COMPOSE_FILE" "$STACK_PROJECT" \
    "${ENV_FILE:-}" "$LOG" "$DEST" "$H" /usr/bin/python3 || rc=$?
  rm -f "$temp_env"
  if [ "$rc" -ne 0 ]; then
    cleanup_worker_containers
    stack_down
    fail "could not start detached Supervisor container (stack was torn down)"
  fi
  echo "SUPERVISOR_CONTAINER $("$CTR_BIN" inspect -f '{{.Id}}' "$name")"
  echo "SUPERVISOR_LOGS $CTR_BIN logs -f $name"
}

bot_health_urls() {
  PYTHONPATH="$H/src" "$PYTHON_BIN" - "$CONFIG" 2>/dev/null <<'PYURLS' || true
import sys
from minecraft_harness.config import load_config
config = load_config(sys.argv[1])
runtime = config.get("runtime") or {}
values = []
if runtime.get("url"):
    values.append(str(runtime["url"]))
values.extend(str(value) for value in (runtime.get("urls") or {}).values())
for value in values:
    print(value.rstrip("/"))
PYURLS
}

wait_bot_health() {
  local urls url deadline
  urls="$(bot_health_urls)"
  if [ -z "$urls" ]; then
    echo "run-paper.sh: WARNING: no runtime URLs in config; relying on Supervisor health checks" >&2
    sleep 5
    return 0
  fi
  deadline=$((SECONDS + STACK_START_TIMEOUT_S))
  while [ "$SECONDS" -lt "$deadline" ]; do
    local ready=1
    while IFS= read -r url; do
      [ -n "$url" ] || continue
      if ! curl -fsS --max-time 2 "$url/health" >/dev/null 2>&1; then
        ready=0
        break
      fi
    done <<< "$urls"
    [ "$ready" = 1 ] && return 0
    sleep 2
  done
  fail "timed out after ${STACK_START_TIMEOUT_S}s waiting for bot /health endpoints"
}

prepare_world_marker() {
  local world_path
  world_path="$(resolve_world_path)"
  if [ ! -s "$(dirname "$world_path")/.harness-world.json" ]; then
    PYTHONPATH="$H/src" "$PYTHON_BIN" - "$world_path" "$CONFIG" <<'PYMARK'
import json, os, secrets, sys
from pathlib import Path
from minecraft_harness.config import load_config
from minecraft_harness.environment import read_level, read_properties

world = Path(sys.argv[1])
config_path = Path(sys.argv[2])
marker = world.parent / ".harness-world.json"
if marker.exists():
    raise SystemExit(0)
if not (world / "level.dat").is_file():
    raise SystemExit("level.dat is missing; preflight must run before marker creation")
data = read_level(world / "level.dat")
settings = data.get("WorldGenSettings") if isinstance(data.get("WorldGenSettings"), dict) else {}
seed = settings.get("seed", data.get("RandomSeed"))
if type(seed) is not int:
    raise SystemExit("generated level.dat has no integer seed; refusing to create a mismatching marker")

cfg_seed = None
if config_path.is_file():
    cfg_seed = load_config(config_path).get("experiment", {}).get("seed")
env_seed = (os.environ.get("MC_SEED") or "").strip()
env_origin = (os.environ.get("MC_SEED_ORIGIN") or "").strip()
props_path = world.parent / "server.properties"
props_seed = read_properties(props_path).get("level-seed", "").strip() if props_path.is_file() else ""

# Never certify a fixed seed (or hardcoded 42) as "new_random".
# Only record "new_random" when no fixed seed was configured and either
# Vanilla 1.20.4 freshly randomized an empty level-seed or prepare_deployment.py
# generated a fresh random 64-bit seed (MC_SEED_ORIGIN=new_random).
if cfg_seed is not None:
    origin = "new_seeded"
elif not env_seed and not props_seed:
    origin = "new_random"
elif env_origin == "new_random" and env_seed == str(seed) and seed != 42:
    origin = "new_random"
else:
    origin = "new_seeded"

marker.write_text(json.dumps({"schema_version": 1, "world_id": secrets.token_hex(16),
                              "origin": origin, "seed": seed}, indent=2) + "\n")
marker.chmod(0o600)
PYMARK
  fi
}

if [ "$MODE" = prepare ]; then
  preflight
  echo "PREPARED $(date -u +%FT%TZ)"
  echo "  engine=$ENGINE"
  echo "  config=$CONFIG"
  echo "  run_dir=$RUN_DIR"
  echo "  log=$LOG"
  echo "  server_container=$SERVER_CONTAINER"
  echo "  runtime=$RUNTIME_KIND"
  echo "NEXT: $0 --start"
  exit 0
fi

FG_CLEANED=0
fg_cleanup() {
  local rc="${1:-$?}"
  if [ "$FG_CLEANED" = 1 ]; then
    return 0
  fi
  FG_CLEANED=1
  trap - EXIT INT TERM
  echo "SUPERVISOR_EXIT $(date -u +%FT%TZ) rc=$rc"
  echo "SERVER_CONTAINER $SERVER_CONTAINER STACK_SELECTOR ${STACK_SELECTOR[*]}"
  if "$CTR_BIN" inspect -f '{{.State.Running}}' "$SERVER_CONTAINER" 2>/dev/null | grep -q true; then
    if command -v timeout >/dev/null 2>&1; then
      timeout 20 "$CTR_BIN" exec "$SERVER_CONTAINER" harness-control save >/dev/null 2>&1 || true
      timeout 55 "$CTR_BIN" exec "$SERVER_CONTAINER" harness-control stop >/dev/null 2>&1 || true
    else
      "$CTR_BIN" exec "$SERVER_CONTAINER" harness-control save >/dev/null 2>&1 || true
      "$CTR_BIN" exec "$SERVER_CONTAINER" harness-control stop >/dev/null 2>&1 || true
    fi
    "$CTR_BIN" stop --time 60 "$SERVER_CONTAINER" >/dev/null 2>&1 || true
  fi
  if { [ "$rc" = "130" ] || [ "$rc" = "143" ]; } && [ "${PAPER_BACKUP_ON_TERM:-${MC_BACKUP_ON_TERM:-0}}" != "1" ]; then
    echo "WORLD_ARCHIVE skipped_on_signal rc=$rc"
  else
    local stamp archive world_root
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    archive="$BACKUP_DIR/world-$stamp-after-paper.tar.gz"
    world_root="$(dirname "$(resolve_world_path)")"
    if command -v timeout >/dev/null 2>&1; then
      timeout 90 tar -czf "$archive" -C "$world_root" world logs 2>/dev/null || true
    else
      tar -czf "$archive" -C "$world_root" world logs 2>/dev/null || true
    fi
    echo "WORLD_ARCHIVE $archive"
  fi
  if [ "$ENGINE" = podman ]; then
    stack_down
  else
    "$CTR_BIN" ps "${STACK_SELECTOR[@]}" -q | xargs -r "$CTR_BIN" stop --time 20 >/dev/null 2>&1 || true
    cleanup_worker_containers
  fi
  echo "DONE $(date -u +%FT%TZ)"
  exit "$rc"
}

if [ "${PAPER_SUPERVISOR_CONTAINER:-0}" != "1" ]; then
  trap 'fg_cleanup 130' INT
  trap 'fg_cleanup 143' TERM
fi

preflight
stack_up
wait_world
wait_server_ready
prepare_world_marker
preflight_world
wait_bot_health

if [ "${PAPER_SUPERVISOR_CONTAINER:-0}" = "1" ]; then
  start_container_supervisor
  exit 0
fi

SITE_PACKAGES="$(find_site_packages)"

{
  trap 'fg_cleanup $?' EXIT
  trap 'fg_cleanup 130' INT
  trap 'fg_cleanup 143' TERM
  echo "START $(date -u +%FT%TZ) engine=$ENGINE run_dir=$RUN_DIR"
  if [ -n "$ENV_FILE" ] && [ -f "$ENV_FILE" ]; then
    echo "ENV_FILE $ENV_FILE"
  fi
  RC=0
  PYTHONPATH="$H/src${SITE_PACKAGES:+:$SITE_PACKAGES}" "$PYTHON_BIN" -m minecraft_harness.cli run \
    --config "$CONFIG" \
    --run-dir "$RUN_DIR" || RC=$?
  fg_cleanup "$RC"
} >> "$LOG" 2>&1
