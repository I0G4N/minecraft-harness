# Minecraft Research Infrastructure (`infra/`)

This directory provides an isolated **Mojang Vanilla Java Edition 1.20.4**
server (Survival / Easy / cheats disabled) and per-player hardened bot
runtimes supporting **both Rootless Podman 3.4.4+ and Docker**.

---

## 1. Vanilla 1.20.4 Server Configuration

- **Official Mojang binary:** `python3 infra/fetch_server.py` downloads Vanilla
  **1.20.4** `server.jar`, verifies Mojang's SHA-1, and writes SHA-256 metadata
  to `infra/.cache/server-lock.json` (does not accept the EULA or start Java).
- **No `spigot.yml`:** Because the server runs official Mojang Vanilla 1.20.4,
  `spigot.yml` does not exist and is never copied.
- **`infra/server.properties`:**
  - Vanilla 1.20.4 defaults restored: `view-distance=10`,
    `simulation-distance=10`, `gamemode=survival`, `difficulty=easy`,
    `hardcore=false`, `force-gamemode=true`, `enable-command-block=false`,
    `enable-rcon=false`, `op-permission-level=0`, `function-permission-level=0`.
  - Disclosed research/stability deviations: `allow-flight=true` (avoids
    Mineflayer `invalid_player_movement` kicks),
    `network-compression-threshold=-1` (avoids Mineflayer codec errors under
    load), `online-mode=false`, `enforce-secure-profile=false`,
    `spawn-protection=0`.
- **Random world seed by default:** `infra/server-entrypoint.sh` accepts an
  empty `MC_SEED` and writes blank `level-seed=` so Vanilla 1.20.4 generates a
  true 64-bit random seed. Both `compose.paper.yaml` and `compose.yaml` default
  `MC_SEED: ${MC_SEED:-}`. Supplying an integer `MC_SEED` (e.g. for
  deterministic debugging) is validated as a signed integer and truthfully
  stamped `origin: "new_seeded"` (`deviations: ["fixed_seed"]`).
- **Owner-only console FIFO:** `harness-control ready` and
  `harness-control save` (`save-all flush`) communicate over an owner-only FIFO
  inside the server container; RCON and command blocks stay disabled.

---

## 2. Building Images & Native Security Guards

Published `mineflayer-pathfinder@2.4.5` stays **unmodified by default**
(`PATCH_PATHFINDER=0`, matching `arXiv:2610.22319v1 §7`). Pass
`--build-arg PATCH_PATHFINDER=1` only when explicitly opting into the
experimental pathfinder patch.

```bash
# 1. Fetch Vanilla 1.20.4 server.jar and compile native guards
python3 infra/fetch_server.py
mkdir -p infra/.cache
cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/sandbox.so infra/sandbox.c
cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/prctl_guard.so pi_runtime/prctl_guard.c

# 2. Prepare offline npm cache (optional for air-gapped image builds)
(cd bot_runtime && npm ci --ignore-scripts --no-audit --no-fund --cache .build-npm-cache)

# 3. Build images (replace `podman` with `docker` on Docker hosts)
CTR=podman  # or docker
$CTR build -f infra/bot.offline.Dockerfile -t minecraft-harness-bot:research .
$CTR build -f infra/control.Dockerfile -t minecraft-harness-control:research .
$CTR build -f infra/worker-sandbox.Dockerfile -t minecraft-harness-worker:research .
$CTR build -f infra/workspace.Dockerfile -t minecraft-harness-workspace:local .
$CTR build -f infra/server.Dockerfile -t minecraft-harness-server:1.20.4-research infra

# Optional: Fabric 1.20.4 + ServerReplay (.mcpr packet recorder, strictly opt-in)
python3 infra/fetch_replay_server.py
$CTR build -f infra/server.replay.Dockerfile -t minecraft-harness-server:1.20.4-replay infra

# Docker-only launcher & rpc-relay images (not needed on daemonless Podman)
docker build -f infra/launcher-base.Dockerfile -t minecraft-harness-launcher-base:docker-cli-20261021 .
docker build -f infra/launcher.Dockerfile -t minecraft-harness-launcher:research .
docker build -f infra/rpc-relay.Dockerfile -t minecraft-harness-rpc-relay:local .
```

---

## 3. Hardened Network Topology (Podman 3.4.4 & Docker)

Both runtimes enforce the same isolation invariants:

- **`viewer` OFF by default:** `WORKER_VIEWER_PORT=0`, `viewer_ports: {}`, zero
  published ports on `identity1..N` (opt in explicitly via `--enable-viewer`).
- **`identity1..N` NEVER join `control`:** Each identity proxy connects ONLY to
  its private `workerN` (static `.10`) and internal `world` networks, enforcing
  its single `ALLOWED_USERNAME` and `GAME_CHAT` filter.
- **`control` is always `internal: true`:** Zero container internet egress.
- **Static IPs `.10` / `.11`:** Compatible with both Docker and Podman 3.4.4 CNI.
- **Configurable stability airbags:** `PHYSICS_GUARD` (default `1`),
  `PATHFINDER_REJECTION_GUARD` (default `1`), `SOFT_RESET_ENABLED` (default `1`),
  and `ATTACK_GUARD_MODE` (default `anti_kick`; `off` disables) are passed to
  both `bot1..N` and `launcher1..N` / host `worker-host.js` and overridable via
  `.env` or `scripts/prepare_deployment.py` flags.

### Rootless Podman 3.4.4 (`mc-harness stack`)

Because `podman-compose 1.6.0` emits Podman 4+ Netavark flags that Podman 3.4.4
CNI ignores, `src/minecraft_harness/podman_stack.py` drives `podman` directly:

1. Allocates per-`(UID, slot)` non-overlapping `/24` subnets and ports when
   paired with `podman-wt-env --slot <0-9> --project <slug> --write .env.worktree`.
2. Creates `--internal` CNI networks (`world`, `control`, `worker1..N`) and
   self-heals `cniVersion: 1.0.0` → `0.4.0` (stripping stale range gateways and
   default routes).
3. Runs `server` with `--userns=keep-id` and `--read-only --read-only-tmpfs=false`.
4. Spawns **host-side daemonless `worker-host.js` launchers** over per-agent
   `0700` `unix://` sockets (zero `user: 0:0`, zero container socket mounts).
5. Starts `bot1..N` on internal `control`, publishing loopback ports via
   `rootlessport` and bind-mounting only their own launcher socket directory.

```bash
python3 scripts/prepare_deployment.py --agents 4 --project mc-paper-4 --engine podman --slot 1 --accept-eula
mc-harness stack up     --engine podman --project mc-paper-4 --compose infra/compose.mc-paper-4.yaml --env-file /ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env
mc-harness stack status --engine podman --project mc-paper-4
mc-harness stack down   --engine podman --project mc-paper-4
```

### Docker Compose (`compose.paper.yaml` & Generated Exact-N)

- Uses `com.docker.network.bridge.gateway_mode_ipv4: isolated` on each
  `worker1..N` bridge so untrusted workers have zero host-gateway address.
- Uses `rpc-relay` (N ≤ 4) or the dedicated `rpc` bridge (N > 4) to publish
  loopback bot ports while keeping `control` and `launcher1..N` egress-free.
- `launcher1..N` hold `/var/run/docker.sock` to spawn fixed-image,
  fixed-network gVisor (`runsc`) worker sandboxes with seccomp (`sandbox.so`)
  and `--ulimit nproc=256:256`.

```bash
python3 scripts/prepare_deployment.py --agents 4 --project mc-paper-4 --engine docker --accept-eula
docker compose -p mc-paper-4 -f infra/compose.mc-paper-4.yaml --env-file <env> up -d
```

---

## 4. Legacy Strict Deployment (`infra/compose.yaml`)

`infra/compose.yaml` retains the older co-located strict runtime for controlled
local regression checks. Because the HTTP parent and JS worker share a
container and UID in strict mode, do not use it for adversarial code isolation;
use `compose.paper.yaml` or `scripts/prepare_deployment.py` for full
control-plane / worker / identity-proxy separation.

---

## 5. Evidence Collection & Checkpoints

- `ServerEvidenceCollector` reads `world/{stats,advancements}` and `latest.log`
  read-only; only the Supervisor issues `harness-control save`.
- `mc-harness checkpoint` / `restore` require a stopped, exclusively owned
  server, verify per-file SHA-256 manifests, fsync atomically, and maintain a
  crash-safe restore journal + receipt.
- `deployment.py` captures immutable image IDs, container security attributes,
  network isolation (`isolated` on Docker / `isolated_cni` on Podman), and
  non-secret `server.properties` before any model is constructed, stripping all
  credentials and API keys.

---

## 6. Optional Native `.mcpr` Recording (`--enable-replay`)

For showcase or forensic runs that need bit-exact Replay Mod (`.mcpr`)
recordings playable in a native Minecraft 1.20.4 client, pass `--enable-replay`
to `scripts/prepare_deployment.py` (optionally with `--replay-max-file-size`
and `--replay-max-duration`, defaulting to `512MB` and `1h`).

- Uses `minecraft-harness-server:1.20.4-replay` (`infra/server.replay.Dockerfile`,
  Temurin 21 + pre-baked Fabric Loader `0.20.1` + ServerReplay `1.1.3+mc1.20.4`,
  pinned in `infra/replay-server-lock.json`).
- Runs 100% offline with `--read-only`, `cap_drop: [ALL]`,
  `no-new-privileges`, and zero extra ports (`allow_downloading_replays: false`).
- Passively records each joining player (`player_predicate: {"type": "all"}`)
  with zero extra spectator entities and zero chat/status notifications
  (`pause_notify_players: false`, `notify_admins_of_status: false`).
- Outputs finalized `.mcpr` segments under `<server-data>/recordings/players/`.
  Verify recorded archives with `python3 scripts/tools/inspect_mcpr.py <recordings-dir>`.

