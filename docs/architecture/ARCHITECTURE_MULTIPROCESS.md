# Same-Host Multi-Runner Architecture

`minecraft-harness` separates the trusted **Control Plane (Supervisor)** from
isolated per-agent **Runners** (`1..16` players plus the independent Observer
when `observer.mode: llm`).

## Runner Modes (`runtime.runner_mode`)

| Mode | Isolation | Intended Use |
| --- | --- | --- |
| `container` | One isolated Rootless Podman or Docker container per agent (`--read-only`, `--cap-drop=ALL`, `no-new-privileges`, host UID:GID / Podman `--userns=keep-id`, `--network none` with `runner_egress: model_only`) | **Recommended for all real & Pi runs** |
| `process` | One separate Python OS process per agent (same host UID) | Local offline/integration tests and Python-runtime fallback |
| `inprocess` | Agents run as asyncio tasks inside Supervisor | Legacy manifest compatibility and unit fixtures |

## Control Plane vs. Runner Separation

```text
Control Plane (Host Python Supervisor)
  ├── ServerControl (Minecraft 1.20.4 Vanilla save/stop/start/log drain)
  ├── Recorder (single-writer SQLite events.sqlite3 + content-addressed artifacts)
  ├── Budget (atomic reserve/settle, pause freezes wall clock, max_web_calls)
  ├── ExecutionGateway + player Unix submission broker (/run/mc-broker)
  ├── Host-only pi-budget.sqlite3 (central per-agent + global artifact caps)
  ├── Host-only PiModelForwarder UDS (holds upstream model API key when runner_egress=model_only)
  ├── Host-only <run_dir>/runners/<agent>.log (diagnostic stderr/stdout, never mounted in containers)
  ├── Evaluator / Report / Local Dashboard (127.0.0.1)
  └── ServiceHub RpcServer (AF_UNIX socket, per-run random token per agent, strict role ACLs)
        ↑
Isolated Per-Agent Runner Containers (Podman 3.4.4 or Docker)
  ├── player1 .. playerN  (pi_runner.py or runner.py)
  └── observer            (pi_observer_runner.py or runner.py)
```

### What Each Container Runner Receives

- **Read-only mounts:** frozen `<run_dir>/source-snapshot/src`, venv
  `site-packages`, own spec JSON (`/state-spec.json`), pinned `pi_runtime`
  tree (for `runner_runtime: pi`), locked Mineflayer docs (`/reference`, players
  only), and own Unix submission broker directory (`/run/mc-broker`, players
  only).
- **Read-write mounts:** own agent state directory (`run_dir/agents/<id>` →
  `/state`), own coding workspace (`run_dir/workspaces/<id>` → `/workspace`),
  and the single Control Plane RPC socket (`/run/mc-runner-rpc/control.sock`)
  plus model forwarder socket (when `runner_egress: model_only`).
- **Shared team memory (`collaboration.shared_memory: true`):**
  - Pi players: `run_dir/memory/team` mounted **RW** at `/memory/team` (and
    symlinked to `~/memory/team`).
  - Pi Observer: `run_dir/memory/team` mounted **RO** at `/memory/team` (and
    symlinked to `~/memory/team`).
  - When `collaboration.shared_memory: false`: **no** `/memory/team` mount.
- **Secrets delivery:** Delivered strictly via one-shot stdin envelope
  (`HARNESS_RUNNER_SECRETS_STDIN`), never on container argv, never in
  `models.json`, and never in `manifest.json`. With `runner_egress: model_only`,
  runner containers run with `--network none` and never receive the upstream
  provider API key.
- **Never mounted into any runner:** Docker/Podman socket, `events.sqlite3`,
  `pi-budget.sqlite3`, `runners/<agent>.log`, bot admin tokens, Minecraft world
  data (`/data/world`), or other agents' workspaces/state.
- **Never mounted into Observer:** `/run/mc-broker`, `MC_AGENT_TOKEN`, or RW
  `/memory/team`.

## Container Engine Compatibility (Rootless Podman 3.4.4 & Docker)

`src/minecraft_harness/container_runtime.py` abstracts both engines via
`runtime.container_runtime: auto | podman | docker` (or `CONTAINER_ENGINE`):

- **Rootless Podman 3.4.4:**
  - Uses `--userns=keep-id --user <uid>:<gid>` and
    `--read-only --read-only-tmpfs=false`.
  - Normalizes `runner_container_network: bridge` → `podman` automatically (or
    uses `none` when `runner_egress: model_only`).
  - For the Minecraft/bot stack, `podman_stack.py` creates `--internal` CNI
    networks (self-healing `cniVersion: 1.0.0` → `0.4.0` and stripping stale
    gateways/default routes), runs host-side daemonless `worker-host.js`
    launchers over `0700` `unix://` sockets (zero root containers, zero socket
    mounts), and publishes loopback bot ports via `rootlessport`.
- **Docker:**
  - Uses `--user <uid>:<gid>`, `--read-only`, and `bridge` / `none` networks.
  - Uses Compose + isolated worker networks
    (`com.docker.network.bridge.gateway_mode_ipv4: isolated`) + `rpc-relay`
    (for N ≤ 4) or `rpc` bridge (for N > 4) while keeping `control`
    `internal: true`.

## Lifecycle, Recovery & Pause Semantics

1. Before spawning runners, `RunnerManager.start()` freezes `src/minecraft_harness`
   into `<run_dir>/source-snapshot/src` and hashes `pi_runtime` recursively;
   restarts fail closed if any hash changed.
2. Each runner starts, drops dumpability (`PR_SET_DUMPABLE=0`), registers
   `runner.ready`, and emits periodic `runner.heartbeat`.
3. A runner crash or heartbeat timeout triggers `RpcServer.cancel_agent`,
   abandoned budget recovery (`Budget.recover_abandoned`), and bounded restart
   (up to `runtime.runner_restart_limit`) without disturbing other agents.
4. `pause` freezes the team wall clock (`Budget.pause()`) and blocks
   `budget.wait_admission`; `resume` unblocks; `stop` sends `SIGTERM` for clean
   checkpointing before container removal.
5. `supervision.agent_failure_policy: isolate` isolates a failed player while
   remaining teammates continue; `supervision.observer_failure_policy: degrade`
   marks `observer_degraded=true` instead of aborting the run.

## Known Boundaries

- Same-host containers provide namespace, mount, capability, cgroup, and
  `AF_UNIX` `SO_PEERCRED` isolation, but all containers still share one host
  kernel (unlike `arXiv:2610.22319v1`'s 5 separate cloud machines).
- The Supervisor remains a single host control plane; if killed hard,
  `mc-harness resume <run-dir>` fences stale containers and recovers from
  durable SQLite state and checkpoints.

For wire-protocol details, see [RUNNER_ARCH_CONTRACT.md](RUNNER_ARCH_CONTRACT.md).
