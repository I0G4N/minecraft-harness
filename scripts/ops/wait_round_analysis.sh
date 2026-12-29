#!/bin/bash
# Wait for a round's Supervisor to exit, archive server log, run analyses.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
D="${HARNESS_ROOT:-$(cd -- "$SCRIPT_DIR/../.." && pwd)}"
if [ -n "${HARNESS_DEST:-}" ]; then
  DEFAULT_RUNS="$HARNESS_DEST"
elif [ -n "${USER:-}" ] && [ -d "/ssd_data1/users/${USER}" ] && [ -w "/ssd_data1/users/${USER}" ]; then
  DEFAULT_RUNS="/ssd_data1/users/${USER}/mc-harness-runs"
else
  DEFAULT_RUNS="$D/runs"
fi

PYTHON_BIN="${HARNESS_PYTHON:-}"
if [ -z "$PYTHON_BIN" ] && [ -n "${USER:-}" ] && [ -x "/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python" ]; then
  PYTHON_BIN="/ssd_data1/users/${USER}/envs/minecraft-harness/bin/python"
elif [ -z "$PYTHON_BIN" ] && [ -x "$D/.venv/bin/python" ]; then
  PYTHON_BIN="$D/.venv/bin/python"
elif [ -z "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi

CTR_BIN="${CONTAINER_ENGINE:-docker}"
PROJECT=${1:?project}
RUN=${2:-"$DEFAULT_RUNS/$PROJECT"}
SERVER_LOG=${3:-"$D/infra/server-data/logs/latest.log"}

for _ in $(seq 1 260); do
  state=$("$CTR_BIN" inspect -f '{{.State.Status}}' "${PROJECT}-supervisor" 2>/dev/null || echo missing)
  [ "$state" != running ] && { echo "SUPERVISOR_STATE=$state at $(date -Is)"; break; }
  sleep 20
done
mkdir -p "$RUN/diagnostics"
[ -f "$SERVER_LOG" ] && cp "$SERVER_LOG" "$RUN/diagnostics/server-latest.log"
"$PYTHON_BIN" "$D/scripts/tools/analyze_stability.py" "$RUN" --server-log "$RUN/diagnostics/server-latest.log" || true
[ -f "$RUN/metrics/containers.csv" ] && "$PYTHON_BIN" "$D/scripts/tools/analyze_container_metrics.py" "$RUN/metrics/containers.csv" || true
"$PYTHON_BIN" - "$RUN/events.sqlite3" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
row = con.execute("select value_json from state where key='status'").fetchone()
print("FINAL_STATUS", row[0] if row else None)
for kind in ("run_finished", "cleanup_failed", "finalization_failed", "runtime_shutdown_retry"):
    print(kind, con.execute("select count(*) from events where kind=?", (kind,)).fetchone()[0])
PY
