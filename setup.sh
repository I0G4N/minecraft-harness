#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

usage() {
  cat <<'EOF'
usage: ./setup.sh [options]

Bootstrap Python/Node dependencies, compile native security guards
(infra/sandbox.c and pi_runtime/prctl_guard.c), and generate an exact-N
deployment via scripts/prepare_deployment.py.

Options:
  --agents <1-16>       Number of player agents (default: 4)
  --project <slug>      Stack project name (default: minecraft-paper-<agents>)
  --engine <mode>       Container engine: auto | podman | docker (default: auto)
  --slot <0-9>          podman-wt-env slot for deterministic per-(UID,slot) ports/subnets
  --wall-minutes <min>  Optional budgets.wall_time_minutes override
  --max-calls <n>       Optional budgets.total_model_calls override
  --max-cost <usd>      Optional budgets.max_cost_usd override
  --accept-eula         Write ACCEPT_EULA=true after accepting the Minecraft EULA
  --enable-viewer       Opt-in: expose worker viewer ports (default: OFF)
  --no-install          Skip Python venv and npm dependency installation
  --force               Overwrite existing generated deployment files
  --prepare             Run ./run-paper.sh --prepare after rendering
  -h, --help            Show this help message

Notes:
  - Set DEEPSEEK_API_KEY in your environment (or /ssd_data1/users/$USER/local-configs/);
    never pass API keys on command-line arguments.
  - On shared servers with Rootless Podman, run `podman-wt-env --slot <0-9> --project mc-harness --write .env.worktree`
    or pass `--slot <0-9>`.
EOF
}

ACCEPT_EULA=false
ENABLE_VIEWER=false
INSTALL=true
PREPARE=false
FORCE=false
AGENTS=4
PROJECT=""
ENGINE="auto"
SLOT=""
WALL=""
CALLS=""
COST=""

while (($#)); do
  case "$1" in
    --accept-eula) ACCEPT_EULA=true ;;
    --enable-viewer) ENABLE_VIEWER=true ;;
    --no-install) INSTALL=false ;;
    --prepare) PREPARE=true ;;
    --force) FORCE=true ;;
    --agents) shift; AGENTS="${1:?--agents requires a value}" ;;
    --project|--name) shift; PROJECT="${1:?--project requires a value}" ;;
    --engine) shift; ENGINE="${1:?--engine requires a value}" ;;
    --slot) shift; SLOT="${1:?--slot requires a value}" ;;
    --wall-minutes) shift; WALL="${1:?--wall-minutes requires a value}" ;;
    --max-calls) shift; CALLS="${1:?--max-calls requires a value}" ;;
    --max-cost) shift; COST="${1:?--max-cost requires a value}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "setup.sh: unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

for tool in node npm cc; do
  command -v "$tool" >/dev/null 2>&1 || { echo "setup.sh: missing required tool: $tool" >&2; exit 2; }
done
if ! command -v podman >/dev/null 2>&1 && ! command -v docker >/dev/null 2>&1; then
  echo "setup.sh: missing container engine (install podman or docker)" >&2
  exit 2
fi

if [ -n "${HARNESS_VENV:-}" ]; then
  VENV_DIR="$HARNESS_VENV"
elif [ -n "${USER:-}" ] && [ -d "/ssd_data1/users/${USER}" ] && [ -w "/ssd_data1/users/${USER}" ]; then
  VENV_DIR="/ssd_data1/users/${USER}/envs/minecraft-harness"
else
  VENV_DIR="$ROOT/.venv"
fi

if $INSTALL; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    mkdir -p "$(dirname "$VENV_DIR")"
    if command -v uv >/dev/null 2>&1; then
      uv venv "$VENV_DIR"
      uv pip install --python "$VENV_DIR/bin/python" -e "$ROOT"
    else
      python3 -m venv "$VENV_DIR"
      "$VENV_DIR/bin/pip" install -e "$ROOT"
    fi
  fi

  # Safe supply-chain install: always disable arbitrary npm lifecycle scripts and
  # invoke only audited local scripts explicitly. Published mineflayer-pathfinder
  # stays unmodified by default (arXiv:2610.22319v1 §7); set PATCH_PATHFINDER=1
  # only to opt into the experimental pathfinder patch.
  if [ ! -d bot_runtime/node_modules ]; then
    npm --prefix bot_runtime ci --ignore-scripts --no-audit --no-fund
  fi
  node bot_runtime/scripts/canvas-shim.mjs
  if [ "${PATCH_PATHFINDER:-0}" = "1" ]; then
    PATCH_PATHFINDER=1 node bot_runtime/scripts/patch-pathfinder.mjs --root "$ROOT/bot_runtime" --apply
  fi

  if [ -f pi_runtime/package-lock.json ] && [ ! -d pi_runtime/node_modules ]; then
    npm --prefix pi_runtime ci --ignore-scripts --no-audit --no-fund
  fi
fi

PYTHON_BIN="$VENV_DIR/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi

mkdir -p infra/.cache
cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/sandbox.so infra/sandbox.c
cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/prctl_guard.so pi_runtime/prctl_guard.c
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$ROOT/src" "$PYTHON_BIN" -c \
  "from minecraft_harness.pi_security import ensure_prctl_guard_so; ensure_prctl_guard_so('$ROOT/pi_runtime/prctl_guard.c')"

if [ -n "$SLOT" ] && [ ! -f "$ROOT/.env.worktree" ] && command -v podman-wt-env >/dev/null 2>&1; then
  wt_slug="${PROJECT:-mc-harness}"
  podman-wt-env --slot "$SLOT" --project "$wt_slug" --write "$ROOT/.env.worktree"
fi

PREP_ARGS=(--agents "$AGENTS" --engine "$ENGINE")
[ -n "$PROJECT" ] && PREP_ARGS+=(--project "$PROJECT")
[ -n "$SLOT" ] && PREP_ARGS+=(--slot "$SLOT")
[ -n "$WALL" ] && PREP_ARGS+=(--wall-minutes "$WALL")
[ -n "$CALLS" ] && PREP_ARGS+=(--max-calls "$CALLS")
[ -n "$COST" ] && PREP_ARGS+=(--max-cost "$COST")
$ACCEPT_EULA && PREP_ARGS+=(--accept-eula)
$ENABLE_VIEWER && PREP_ARGS+=(--enable-viewer)
$FORCE && PREP_ARGS+=(--force)

"$PYTHON_BIN" "$ROOT/scripts/prepare_deployment.py" "${PREP_ARGS[@]}"

if $PREPARE; then
  HARNESS_PYTHON="$PYTHON_BIN" "$ROOT/run-paper.sh" --prepare
fi
