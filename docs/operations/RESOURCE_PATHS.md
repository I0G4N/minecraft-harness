# Runtime Resource Paths & Limits

All scripts (`setup.sh`, `run-paper.sh`, `scripts/prepare_deployment.py`,
`scripts/ops/start_8agent_round.sh`, `scripts/ops/wait_round_analysis.sh`) resolve
paths relative to the repository root (`SCRIPT_DIR`) and the operator's user
data directory—never hardcoded personal paths.

## Default Path Layout

| Resource | Default Location (Shared Data Disk) | Standalone / Local Fallback | Override Env Var |
| --- | --- | --- | --- |
| Python venv | `/ssd_data1/users/$USER/envs/minecraft-harness` | `<repo>/.venv` | `HARNESS_VENV` / `HARNESS_PYTHON` |
| Generated `.env` secrets (`0600`) | `/ssd_data1/users/$USER/local-configs/mc-harness.<project>.env` | `<repo>/infra/.env.<project>` | `PAPER_ENV_FILE` / `--env-output` |
| Run ledgers, artifacts, workspaces | `/ssd_data1/users/$USER/mc-harness-runs/mc-runs/<run>` | `<repo>/runs/<run>` | `HARNESS_DEST` / `PAPER_RUN_DIR` |
| Detached Supervisor logs | `/ssd_data1/users/$USER/mc-harness-runs/mc-logs/<run>.log` | `<repo>/runs/mc-logs/<run>.log` | `PAPER_LOG` |
| World backups | `/ssd_data1/users/$USER/mc-harness-runs/server-data-backups` | `<repo>/runs/server-data-backups` | `PAPER_BACKUP_DIR` |
| Minecraft server data/world | `<repo>/infra/server-data` (or per-trial directory) | `<repo>/infra/server-data` | `SERVER_DATA_DIR` / `--server-data` |
| Podman worktree slot config | `<repo>/.env.worktree` (via `podman-wt-env --slot <0-9>`) | n/a | `--slot <0-9>` / `--worktree-env` |
| Pinned Pi CLI & extensions | `<repo>/pi_runtime` | `<repo>/pi_runtime` | `HARNESS_PI_RUNTIME_ROOT` |
| Server JAR & native `.so` cache | `<repo>/infra/.cache` | `<repo>/infra/.cache` | — |
| Short-path Podman stack sockets | `${XDG_RUNTIME_DIR:-/tmp}/mc-stack-<uid>-<hash>` (`0700`) | `/tmp/mc-stack-<uid>-<hash>` | `XDG_RUNTIME_DIR` |
| Scratch / test temp files | `/tmp` (`TMPDIR=/tmp`) | `/tmp` | `TMPDIR` |

> **Broker Unix socket length limit:** Linux limits `AF_UNIX` paths to 108 bytes
> (107 + NUL). `run-paper.sh --prepare` verifies `<PAPER_RUN_DIR>/broker/socket`
> is ≤ 107 bytes before startup. Keep run directory paths concise.

## Memory, PID, and Storage Limits (Paper Research Profile)

- **Detached Supervisor container (Docker):** `8g` (`PAPER_SUPERVISOR_MEMORY`)
- **Minecraft 1.20.4 Vanilla server container:** `8g`, Java `-Xms1G -Xmx3G`,
  `2` CPUs, `256` PIDs
- **Per-execution JS worker sandbox:** `4g` (`WORKER_MAX_MEMORY`), `1` CPU;
  under `runsc` (where `--pids-limit` is unsupported), `--ulimit nproc=256:256`
  (`WORKER_NPROC_LIMIT`) bounds thread creation; under `runc`/`crun`,
  `--pids-limit 64`
- **Bot runtime worker RSS guardian:** `2 GiB` (`MAX_WORKER_RSS_BYTES`)
- **Bot / identity / launcher containers:** `512m` memory, `1` CPU, `256` PIDs
  each
- **Per-agent runner container (`runner_mode: container`):** `1024 MiB` memory,
  `1.0` CPU, read-only rootfs, `--cap-drop=ALL`, `no-new-privileges`
- **Storage & Pi retention (`configs/paper/minecraft-paper-runner-20261022.yaml`):**
  - `storage.pi_session_max_bytes`: `2 GB` (95% auto-rotation, limit `3`)
  - `storage.pi_artifact_max_bytes`: `6 GB` per agent (enforced centrally in
    host-only `<run_dir>/pi-budget.sqlite3`)
  - `storage.max_artifact_bytes`: `32 GiB`
  - `storage.max_run_bytes`: `100 GiB`
  - `storage.min_free_disk_bytes`: `2 GiB`
