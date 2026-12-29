# Persistent Detached Supervisor Operation

Long multi-hour runs must survive SSH disconnects or parent shell session
teardown without triggering `SIGTERM` on the Supervisor (which would otherwise
leave running Minecraft/bot containers orphaned).

`run-paper.sh` supports detached Supervisor execution via
`PAPER_SUPERVISOR_CONTAINER=1 ./run-paper.sh --start` on **both** Rootless
Podman and Docker, using the safest mechanism for each runtime.

---

## 1. Rootless Podman & Slurm `cpu` Partition (Recommended on Shared Servers)

On Rootless Podman 3.4.4 (including inside Slurm `cpu` allocations):

- `PAPER_SUPERVISOR_CONTAINER=1 ./run-paper.sh --start` launches
  `scripts/ops/container_supervisor.sh` as a **detached `setsid` session-leader
  process** directly under your own UID — **zero** root container and **zero**
  `podman.sock` mount.
- Inside a Slurm job (`sbatch` / `srun --partition=cpu`), run `run-paper.sh`
  in the foreground (default `PAPER_SUPERVISOR_CONTAINER=0`) so Slurm tracks
  the allocation lifecycle cleanly, or use `PAPER_SUPERVISOR_CONTAINER=1` when
  detaching on a persistent interactive node.
- Teardown automatically executes `harness-control save`, stops the server,
  archives `world` + `logs` to `PAPER_BACKUP_DIR`, and calls
  `mc-harness stack down --engine podman` (cleaning up containers, host
  `worker-host.js` launchers, leftover `mc-worker-<project>-*` sandboxes, and
  CNI networks).

```bash
# Example on a shared Rootless Podman host (with .env.worktree from podman-wt-env)
export PAPER_ENV_FILE="/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env"
export PAPER_CONFIG="$PWD/configs/mc-paper-4.yaml"
export PAPER_COMPOSE_FILE="$PWD/infra/compose.mc-paper-4.yaml"
export PAPER_RUN_DIR="/ssd_data1/users/$USER/mc-harness-runs/run-01"
export PAPER_LOG="/ssd_data1/users/$USER/mc-harness-runs/mc-logs/run-01.log"

./run-paper.sh --prepare
PAPER_SUPERVISOR_CONTAINER=1 ./run-paper.sh --start
tail -f "$PAPER_LOG"
```

---

## 2. Docker Hosts

On Docker hosts with `/var/run/docker.sock`:

- `PAPER_SUPERVISOR_CONTAINER=1 ./run-paper.sh --start` starts a detached
  Docker container `<project>-supervisor` (memory limit `8g`, override via
  `PAPER_SUPERVISOR_MEMORY`) managed by the Docker daemon, outside your SSH
  session's cgroup.
- It runs with host `--user "$(id -u):$(id -g)"` and `--group-add <docker_gid>`
  (`PAPER_DOCKER_GID` override), mounts the repo/run paths and
  `/var/run/docker.sock`, passes environment secrets via a temporary `0600`
  `--env-file` (unlinked immediately after `docker run`, never on CLI argv),
  and invokes `scripts/ops/container_supervisor.sh`.
- On exit, `scripts/ops/container_supervisor.sh` saves/stops the server, archives
  the world, cleans up any `mc-worker-<project>-*` containers, and runs
  `docker compose down --remove-orphans`.

```bash
PAPER_SUPERVISOR_CONTAINER=1 CONTAINER_ENGINE=docker ./run-paper.sh --start
docker logs -f <project>-supervisor
docker ps -a --filter name=<project>-supervisor
```

---

## 3. Graceful Teardown & Session-Fence Retries

Closing an active remote worker sandbox (`Session.close()` → `killWorker()` →
`confirmStopped()`) legitimately takes longer than normal 10 s control-plane
requests. To prevent false `cleanup_failed` / `infra_failed` outcomes on
clean budget/win shutdown:

- `runtime.close_request_timeout_s` defaults to **30 s** and
  `runtime.close_timeout_s` defaults to **60 s** (`config.py`).
- `ExecutionGateway.close()` retries idempotent `GET`/`DELETE` fences on
  `RuntimeUnavailable` (transport/timeout) within `close_timeout_s`, logging
  `runtime_shutdown_retry` without retrying protocol contradictions
  (`RuntimeReliabilityError`).
- Both `run-paper.sh` and `scripts/ops/container_supervisor.sh` explicitly clean up
  project-scoped `mc-worker-<project>-*` sandboxes after stack teardown.
