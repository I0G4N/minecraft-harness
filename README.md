# Minecraft Multi-Agent Experiment Harness (`minecraft-harness`)

An independent, hardened multi-agent research harness implementing the public
methodology of [**A team of Gemini 4 Argon agents beats Minecraft**](https://arxiv.org/abs/2610.22319)
(`arXiv:2610.22319v1`, Faldor, Singh, Raileanu, 2026): four peer coding agents
operating Mineflayer bots in a shared Minecraft Java Edition **1.20.4**
Survival/Easy world alongside an independent **Observer** coding agent,
tamper-evident server evidence scoring, and a local 9-view operator dashboard.

## Documentation Map

- [**docs/README.md**](docs/README.md) — Central documentation index and logical architecture map of `src/minecraft_harness/`
- [**docs/architecture/PAPER_ALIGNMENT.md**](docs/architecture/PAPER_ALIGNMENT.md) — Section-by-section (§1–§9) and figure-by-figure (Figs. 1–14) mapping to `arXiv:2610.22319v1`, transparent engineering divergences, and the 10 explicitly paper-unspecified parameters
- [**docs/architecture/PI_METHOD_ALIGNMENT.md**](docs/architecture/PI_METHOD_ALIGNMENT.md) — Pi coding-agent RPC runtime, `AF_UNIX` + `SO_PEERCRED` credential hygiene, unified `~/memory` filesystem memory, Observer §2.1 parity, and session/artifact retention
- [**docs/architecture/DASHBOARD.md**](docs/architecture/DASHBOARD.md) — Local operator dashboard (9 views, paper figures, multi-dimension 3D world map, opt-in live viewer)
- [**docs/architecture/ARCHITECTURE_MULTIPROCESS.md**](docs/architecture/ARCHITECTURE_MULTIPROCESS.md) & [**docs/architecture/RUNNER_ARCH_CONTRACT.md**](docs/architecture/RUNNER_ARCH_CONTRACT.md) — Control-plane Supervisor, authenticated `AF_UNIX` ServiceHub RPC, and per-agent isolated containers
- [**docs/architecture/P1_SOFT_RESET_DESIGN.md**](docs/architecture/P1_SOFT_RESET_DESIGN.md) — In-process Mineflayer `softReset` design preserving VM `global`
- [**docs/operations/PERSISTENT_SUPERVISOR.md**](docs/operations/PERSISTENT_SUPERVISOR.md) — Detached long-run Supervisor operation (Rootless Podman / Slurm and Docker)
- [**docs/operations/RESOURCE_PATHS.md**](docs/operations/RESOURCE_PATHS.md) — Portable data-disk paths, memory/PID/nproc limits, and `podman-wt-env` slot conventions
- [**configs/README.md**](configs/README.md) & [**scripts/README.md**](scripts/README.md) — Config tiers (`paper/`, `smoke/`, `strict/`, `legacy/`) and script layout (`ops/`, `tools/`, `validation/`)
- [**infra/README.md**](infra/README.md) — Mojang Vanilla 1.20.4 server, optional ServerReplay (`.mcpr`), Rootless Podman 3.4.4 stack orchestrator, Docker Compose topologies, and sandbox verification
- [**bot_runtime/README.md**](bot_runtime/README.md) & [**pi_runtime/README.md**](pi_runtime/README.md) — Mineflayer Node 22+ runtime and pinned Pi coding-agent runtime
- [**docs/archive/README.md**](docs/archive/README.md) — Index of archived historical audit, status, and validation snapshots (October 2026)

## Repository Structure

```text
minecraft-harness/
├── README.md, Makefile, pyproject.toml, uv.lock, run-paper.sh, run-smoke.sh, setup.sh
├── src/minecraft_harness/   # Control plane, Supervisor, Pi/Codex/DSH/Python runners, dashboard, 3D world
│   ├── agents/              # In-process Python agent loop, context, prompts, tools, web
│   ├── evaluation/          # Server evidence collector, log parser, win verification
│   ├── execution/           # Player-scoped Unix broker & bot-runtime gateway
│   ├── memory/              # SQLite memory store (legacy / non-Pi modes)
│   ├── models/              # Model API client abstraction
│   ├── observer/            # Observer agent, analysis, and reporting
│   └── static/              # Dashboard & live viewer HTML/CSS/JS + sprite/font assets
├── bot_runtime/             # Mineflayer Node 22+ service, stability guards, fixtures, and unified test/
├── pi_runtime/              # Pinned Pi coding-agent CLI deps, extensions, and prctl_guard.c
├── infra/                   # Vanilla 1.20.4 & ServerReplay Dockerfiles, Compose templates, sandbox.c, tests
├── configs/                 # paper/, smoke/, strict/, legacy/ YAML experiment configs
├── scripts/                 # Entrypoints (prepare_deployment.py, slurm_paper_run.sbatch) + ops/ tools/ validation/
├── docs/                    # README.md + architecture/ operations/ archive/
└── tests/                   # Python & .mjs unit/integration test suite
```

---

## Quick Start

Requires Linux (or WSL2), Python 3.11+, Node.js 22+, `cc` (for native seccomp /
`prctl_guard` shared libraries), and either **Rootless Podman (3.4.4+)** or
**Docker**.

### 1. Offline Mechanism Smoke (No Minecraft EULA, No Network, No Paid API)

```bash
./setup.sh --agents 4 --no-install   # or install venv + npm + native guards via ./setup.sh
make doctor CONFIG=configs/smoke/offline-smoke.yaml
PYTHONPATH=src python3 -m minecraft_harness.cli run --config configs/smoke/offline-smoke.yaml
```

The offline smoke uses `FakeModel` and a synthetic bot runtime (`status:
diagnostic_pass`, `capability_success: null`). Inspect any completed or live
run locally:

```bash
PYTHONPATH=src python3 -m minecraft_harness.cli status runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli report runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899
```

### 2. Real Minecraft 1.20.4 Deployment (Rootless Podman / Slurm or Docker)

On shared research clusters with **Rootless Podman 3.4.4**, allocate a worktree
slot (deterministic per-`(UID, slot)` ports and non-overlapping `/24` subnets)
and run inside a Slurm `cpu` allocation (or directly on a container-enabled
node):

```bash
# 1. Allocate deterministic ports/subnets (shared-host Podman workflow)
podman-wt-env --slot 1 --project mc-paper-4 --write .env.worktree

# 2. Bootstrap venv, npm deps (published mineflayer-pathfinder unmodified by default),
#    compile infra/sandbox.c + pi_runtime/prctl_guard.c, and render exact-N deployment
./setup.sh --agents 4 --project mc-paper-4 --engine podman --slot 1 --accept-eula

# 3. Export model key in operator shell (never place secrets in YAML or CLI argv)
export DEEPSEEK_API_KEY="sk-..."

# 4. Safe preflight (no containers started) -> explicit start
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --prepare

# Start (use PAPER_SUPERVISOR_CONTAINER=1 for detached long runs)
PAPER_SUPERVISOR_CONTAINER=1 \
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --start
```

To manage the Minecraft/identity/bot stack independently of `run-paper.sh`:

```bash
mc-harness stack up     --engine podman --project mc-paper-4 --compose infra/compose.mc-paper-4.yaml --env-file <env>
mc-harness stack status --engine podman --project mc-paper-4
mc-harness stack down   --engine podman --project mc-paper-4
```

On **Docker** hosts, pass `--engine docker` (or `--engine auto` when
`/var/run/docker.sock` is accessible and `.env.worktree` is absent). Set
`ACCEPT_EULA=true` (or pass `--accept-eula`) only after accepting
<https://aka.ms/MinecraftEULA>.

---

## Core Architecture & Hardened Defaults

### Mojang Vanilla 1.20.4 Server & Random World Seed

- **Server binary:** Official Mojang Vanilla **1.20.4** `server.jar` verified by
  SHA-1 (`infra/fetch_server.py` / `infra/server-lock.json`). There is **no**
  Spigot/Paper server and **no** `spigot.yml`.
- **Vanilla defaults restored:** `view-distance=10`, `simulation-distance=10`,
  `gamemode=survival`, `difficulty=easy`, `hardcore=false`,
  `force-gamemode=true`, `enable-command-block=false`, `enable-rcon=false`,
  `op-permission-level=0`, `function-permission-level=0`, empty `ops.json`.
- **Transparently disclosed deviations** (see `docs/architecture/PAPER_ALIGNMENT.md`):
  `allow-flight=true` (prevents Mineflayer `invalid_player_movement` kicks),
  `network-compression-threshold=-1` (avoids Mineflayer codec errors under load),
  `online-mode=false`, `enforce-secure-profile=false`, `spawn-protection=0`.
- **Random world seed by default:** `config.py` defaults `experiment.seed: null`,
  `infra/compose.paper.yaml` defaults `MC_SEED: ${MC_SEED:-}` (empty, delegating
  true random 64-bit generation to Vanilla 1.20.4), and `prepare_deployment.py`
  generates a fresh random signed 64-bit seed (`MC_SEED_ORIGIN=new_random`).
  Explicit fixed seeds (e.g. `--seed 42`) are supported for deterministic
  debugging and are honestly recorded in `.harness-world.json` as
  `origin: "new_seeded"` with `deviations: ["fixed_seed"]` (never certified as
  `new_random`).
- **5-minute periodic saves & crash recovery:** `server.save_interval_s: 300`
  enforced for `paper_aligned`. The Supervisor issues `save-all flush` via
  `harness-control save` over an owner-only console FIFO and recovers from
  `/data/world` on server failure.

### Published Mineflayer & Configurable Stability Airbags

- **Published `mineflayer-pathfinder` unmodified by default (`arXiv:2610.22319v1 §7`):**
  `bot_runtime` builds (`infra/bot.Dockerfile`, `infra/bot.offline.Dockerfile`,
  `setup.sh`) run `node scripts/canvas-shim.mjs` only. The optional
  `patch-pathfinder.mjs` script is **OFF by default** and only applied when
  `PATCH_PATHFINDER=1` is explicitly set.
- **JS VM execution fidelity:** Programs execute as an `async` function body
  receiving `bot` with `mineflayer-pathfinder` loaded, persistent `global` /
  `globalThis` across programs, standard safe Node 22 globals (`Buffer`, `URL`,
  `performance`, `structuredClone`, `TextEncoder`/`TextDecoder`,
  `AbortController`, `queueMicrotask`), installed Prismarine packages, and a
  `WeakMap`-cached live read-only entity `Proxy` (so `e === bot.entity` and
  `GoalFollow` work naturally while blocking accidental state mutation).
  Leftover background loops survive across foreground timeouts under
  `leftover_policy: allow`.
- **Configurable stability airbags:** For multi-hour resilience, four runtime
  airbags default to ON (`PHYSICS_GUARD=1`, `PATHFINDER_REJECTION_GUARD=1`,
  `SOFT_RESET_ENABLED=1`, `ATTACK_GUARD_MODE=anti_kick`) and are cleanly
  overridable via environment variables or `prepare_deployment.py` flags (`0` /
  `off`) and disclosed in `/health` and session metadata. Out-of-range or
  just-despawned `bot.attack()` calls never throw locally.
- **Game CLI (`mc`):** `mc exec --file <path> --timeout-ms <ms>` defaults
  `--wait-ms` to `timeout_ms + 5000`, prints program logs + return value
  (with chat prepended under `chat_delivery: program_output`), surfaces
  truncation notices, and shares a durable SQLite submission ledger over the
  player's Unix broker socket.

### Same-Host Multi-Runner Support (`pi`, `codex`, `dsh`, `python`)

- **Control-plane separation:** The Python Supervisor owns world/server control,
  the single-writer SQLite ledger (`events.sqlite3`), atomic team `Budget`,
  `ExecutionGateway`, evaluator, and host-only budget state.
- **Pluggable coding-agent runtimes (`runtime.runner_runtime`):**
  - **`pi`** (`pi_runner.py`, `pi_observer_runner.py`, `pi_model_proxy.py`, `pi_security.py`, `pi_tool_bridge.py`, `pi_observer_bridge.py`) — Pinned Pi coding-agent RPC runtime in isolated containers with `AF_UNIX` + `SO_PEERCRED` IPC and `prctl_guard.c`.
  - **`codex`** (`codex_runner.py`, `codex_observer_runner.py`, `codex_auth.py`, `codex_mcp_server.py`) — Native Codex CLI (`codex app-server`) runtime supporting OAuth refresh and `openai_responses` backends (e.g., `gpt-6.2-sol`, `deepseek-v4.1-flash`).
  - **`dsh`** (`dsh_runner.py`, `dsh_observer_runner.py`) — Hardened DSH `0.4.0-rc.1` runner bridge (PTC and standard modes, Node 24 pinned).
  - **`python`** (`runner.py`, `agents/`) — Built-in Python coding-agent loop fallback (`inprocess` or `process` mode).
- **Hardened per-agent containers (`runner_mode: container`):** Each player
  (`1..16`, `4` for `paper_aligned`) and the independent Observer run in
  isolated read-only containers (`--cap-drop=ALL`, `no-new-privileges`, host
  UID:GID / Podman `--userns=keep-id`, `--network none` with `runner_egress:
  model_only` via host UDS `PiModelForwarder`).
- **Zero-secret filesystem & `AF_UNIX` + `SO_PEERCRED` IPC:**
  - Upstream API keys and runner tokens are delivered over a one-shot stdin
    secret envelope (`HARNESS_RUNNER_SECRETS_STDIN`) and never written to
    `models.json` or command-line argv.
  - Runner-to-Pi proxy/bridge IPC uses `AF_UNIX` sockets gated by kernel
    `SO_PEERCRED` peer-PID checks and a one-shot inherited
    `HARNESS_PI_BOOTSTRAP_FD` (no loopback TCP bridge or `models.json`).
  - A 5-line C constructor (`pi_runtime/prctl_guard.c`, compiled on demand)
    clears `PR_SET_DUMPABLE=0` post-`execve` so same-UID shell children cannot
    inspect `/proc/<pi>/environ`.
  - Runner diagnostic logs live strictly host-side under
    `<run_dir>/runners/<agent>.log` (never mounted into runner containers).
- **Unified Paper-Faithful Filesystem Memory:** Pi players use canonical
  filesystem directories `~/memory/private` (per-agent RW) and `~/memory/team`
  (shared RW when `collaboration.shared_memory: true`, matching `arXiv:2610.22319v1`
  Fig. 5's `~/memory/team/world.md`). Conflicting SQLite `memory_*` tools are
  disabled by default in Pi mode to eliminate split-brain.
- **Observer §2.1 Full Coding-Agent Parity:** In Pi mode, the Observer runs in
  its own isolated container with `read`/`write`/`edit`/`bash` (`git` in its
  own `/workspace`), `~/memory/private`, **read-only** `~/memory/team`
  (`/memory/team:ro` when `shared_memory: true`), optional `web_search`/
  `web_fetch` when `web.enabled: true`, and the four Observer tools
  (`records_read`, `evidence_read`, `observer_report`, `infra_issue`). It has
  **zero** `mc` CLI, **zero** `/run/mc-broker`, **zero** `MC_AGENT_TOKEN`, and
  **zero** write access to player workspaces or the ledger. Polling uses
  read-only `observer.peek_updates` so unviewed events are never pre-marked as
  seen; `broken_tool` and `quota_ceiling` trigger Supervisor confirmation hooks;
  Pi Observer also supports 95% session auto-rotation and persists its
  `event_cursor` across restarts.

---

## Operator Controls, Budgets, & Failure Policies

```bash
mc-harness pause      runs/<run-id> [--freeze-world]
mc-harness resume     runs/<run-id>
mc-harness stop       runs/<run-id>
mc-harness checkpoint runs/<run-id>
mc-harness restore    runs/<run-id> --checkpoint-id <id>
```

- **Pause freezes the wall-clock deadline:** `Budget.pause()` / `resume()`
  exclude paused intervals from the experiment wall clock (unlike server crash
  restarts, which remain part of elapsed runtime).
- **Stop on success default:** All paper configs default to
  `experiment.stop_on_success: true` (terminating cleanly once `[Free the End]`
  is verified). Set `stop_on_success: false` when explicitly collecting
  post-win activity.
- **Fault isolation defaults:**
  - `supervision.agent_failure_policy: isolate` — a single player's
    non-retryable model/infra fault isolates that player (`agent_degraded`)
    while the team continues.
  - `supervision.observer_failure_policy: degrade` — an Observer failure marks
    `observer_degraded=true` and lets the run continue with degraded-evidence
    disclosure (set `fail_run` to abort instead).
- **Budgets:** Hard team caps on `wall_time_minutes`, `total_model_calls`,
  `max_cost_usd` (with explicit `prices_per_million` + `max_input_tokens`), and
  `max_web_calls` (capped at `2000` when `web.enabled: true`). `model.max_retries`
  must be `0` so every agent retry is separately reserved and settled.

---

## Evaluation & Local Operator Dashboard

- **Authoritative win verification (`scoring.py`):**
  - `kill_dragon` **requires** the Vanilla server log advancement line
    `<player> has made the advancement [Free the End]` (matching
    `arXiv:2610.22319v1 §5`), rejecting advancement-file-only wins without log
    corroboration. World snapshots (`stats`, `advancements`) and offline-UUID
    file hashes are verified alongside the log.
  - `obtain_logs`, `craft_table`, `obtain_iron_ingot`, and `observe_only`
    remain supported for diagnostic and short-horizon checks.
- **9-View Local Dashboard (`mc-harness serve runs --port 8899`):**
  Binds `127.0.0.1` only; requires operator token + same-origin check + double
  confirmation for control actions. Views: Overview, Events Timeline, Programs &
  Jobs, Team Chat, Evidence & Evaluation, Observer Reviews, Resources & Cost,
  **Paper Figures** (Figs. 1/3/4/5/6/8/12/13/14 + **Multi-Dimension 3D World
  Map** for Overworld, Nether, and The End), and **Live First-Person Viewer**
  (opt-in only; `viewer_ports: {}` by default). See [docs/architecture/DASHBOARD.md](docs/architecture/DASHBOARD.md).
- **Offline Dashboard HTML export:** Export any run into a standalone single-file
  HTML archive (full chat history with server-priority dedup, memory files,
  programs, and embedded assets) with:
  `PYTHONPATH=src python3 scripts/tools/export_offline_dashboard.py <run-dir> --output dashboard.html`
- **Opt-in ServerReplay (`.mcpr`) recording:** Pass `--enable-replay` to
  `scripts/prepare_deployment.py` to record passive per-player `.mcpr` packets
  via `minecraft-harness-server:1.20.4-replay` (`infra/server.replay.Dockerfile`),
  and verify archives with `python3 scripts/tools/inspect_mcpr.py <recordings-dir>`.

---

## Checked-In Experiment Configs

All 16 configs under `configs/` pass `load_config()` cleanly (see [configs/README.md](configs/README.md)):

| Config | Profile | Runtime / Runner | Purpose |
| --- | --- | --- | --- |
| `configs/paper/minecraft-paper-codex-gpt62-sol.yaml` | `paper_aligned` | `minecraft` / `container` + `codex` | 4-player + Observer on Codex CLI + `gpt-6.2-sol` |
| `configs/paper/minecraft-paper-codex-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `codex` | 4-player + Observer on Codex CLI + DeepSeek `v4.1-flash` (`openai_responses`) |
| `configs/paper/minecraft-paper-dsh-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `dsh` | 4-player + Observer on DSH `0.4.0-rc.1` + DeepSeek `v4.1-flash` |
| `configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | 4-player + Observer on Pi + DeepSeek `v4.1-flash` (Podman) |
| `configs/paper/minecraft-paper-runner-20261022.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | Primary 4-player + Pi Observer template (`run-paper.sh` & `prepare_deployment.py` default) |
| `configs/paper/minecraft-paper-aligned.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | Minimal 4-player paper-aligned template (36 h, 30k calls, $1500 cap) |
| `configs/paper/minecraft-paper-whole-session.yaml` | `paper_aligned` | `minecraft` / `process` + `python` | Process-mode Python fallback template |
| `configs/smoke/offline-smoke.yaml` | `strict` | `fake` / `inprocess` + `python` | Zero-cost offline mechanism check |
| `configs/smoke/deepseek-api-smoke.yaml` | `paper_aligned` | `fake` / `inprocess` + `python` | Paid DeepSeek API + synthetic game 3-turn smoke |
| `configs/smoke/minecraft-smoke-zhizengzeng-deepseek-v41-flash.yaml` | `paper_aligned` | `minecraft` / `container` + `pi` | Short Podman/Pi DeepSeek `v4.1-flash` real-Minecraft smoke |
| `configs/smoke/minecraft-paper-smoke-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | 8 min / 80-call short real-Minecraft smoke (`run-smoke.sh` default) |
| `configs/strict/minecraft-longrun.yaml` | `strict` | `minecraft` / `inprocess` + `python` | 24 h strict long-run template |
| `configs/strict/minecraft-example.yaml` | `strict` | `minecraft` / `inprocess` + `python` | Minimal `obtain_logs` strict example |
| `configs/legacy/minecraft-paper-final-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | Legacy October 2026 inprocess paper snapshot (`max_web_calls: 2000`) |
| `configs/legacy/minecraft-paper-replication-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | Legacy October 2026 36 h replication snapshot (web disabled) |
| `configs/legacy/minecraft-paper-stable-20261022.yaml` | `paper_aligned` | `minecraft` / `inprocess` + `python` | Legacy October 2026 36 h stable snapshot (web disabled) |

---

## Testing & Verification

```bash
# Python unit & integration suite
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest discover -s tests -q

# Infra & native sandbox tests
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s infra -p 'test_*.py' -q

# Node bot_runtime tests
npm --prefix bot_runtime test

# Validate all checked-in Compose templates
docker compose --env-file infra/.env.example -f infra/compose.yaml config --quiet
docker compose --env-file infra/.env.example -f infra/compose.paper.yaml config --quiet
```

See [docs/archive/LONG_RUN_VALIDATION.md](docs/archive/LONG_RUN_VALIDATION.md) and
[docs/archive/IMPLEMENTATION_STATUS.md](docs/archive/IMPLEMENTATION_STATUS.md) for historical
October 2026 validation logs.
