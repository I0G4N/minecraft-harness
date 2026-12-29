#!/bin/bash
# Sample Docker/Podman cgroup/CPU metrics for one run until its Supervisor exits.
# Usage: monitor_containers.sh <compose-project> <output.csv> [interval-seconds]
set -euo pipefail
PROJECT=${1:?project}
OUT=${2:?output csv}
INTERVAL=${3:-30}
CTR_BIN="${CONTAINER_ENGINE:-docker}"
mkdir -p "$(dirname "$OUT")"
if [ ! -s "$OUT" ]; then printf 'timestamp,container,cpu_percent,mem_usage,mem_percent,pids\n' > "$OUT"; fi
SUP="${PROJECT}-supervisor"
for _ in $(seq 1 260); do
  state=$("$CTR_BIN" inspect -f '{{.State.Status}}' "$SUP" 2>/dev/null || echo missing)
  [ "$state" = running ] || break
  ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  project_ids=$("$CTR_BIN" ps -q --filter "label=com.docker.compose.project=$PROJECT" 2>/dev/null || true)
  worker_ids=$("$CTR_BIN" ps -q --filter "name=mc-worker-${PROJECT}-" 2>/dev/null || true)
  ids=$(printf '%s\n%s\n' "$project_ids" "$worker_ids" | sed '/^$/d' | sort -u)
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    "$CTR_BIN" stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.MemPerc}},{{.PIDs}}' $ids 2>/dev/null |
      while IFS=, read -r name cpu mem mempct pids; do
        printf '%s,%s,%s,%s,%s,%s\n' "$ts" "$name" "$cpu" "$mem" "$mempct" "$pids"
      done >> "$OUT" || true
  fi
  sleep "$INTERVAL"
done
