<div align="center">

<img src="docs/assets/hero-banner.svg" alt="minecraft-harness — Isometric voxel diorama of Overworld, Nether, and The End connected by four multi-agent trajectory arcs" width="100%" />

# minecraft-harness

**An independent, hardened multi-agent coding benchmark harness implementing [`arXiv:2610.22319v1`](https://arxiv.org/abs/2610.22319) on Mojang Vanilla Minecraft 1.20.4.**

<p>
  <a href="https://arxiv.org/abs/2610.22319"><img src="https://img.shields.io/badge/arXiv-2610.22319v1-b31b1b?style=flat-square&logo=arxiv&logoColor=white" alt="arXiv:2610.22319v1" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.0-red?style=flat-square" alt="License: MITNC-1.0" /></a>
  <a href="https://github.com/I0G4N/minecraft-harness/stargazers"><img src="https://img.shields.io/github/stars/I0G4N/minecraft-harness?style=flat-square&color=f59e0b" alt="GitHub Stars" /></a>
  <a href="https://github.com/I0G4N/minecraft-harness/commits/main"><img src="https://img.shields.io/github/last-commit/I0G4N/minecraft-harness?style=flat-square&color=6366f1" alt="Last Commit" /></a>
  <img src="https://img.shields.io/badge/Minecraft-1.20.4%20Vanilla-2ea043?style=flat-square" alt="Minecraft 1.20.4 Vanilla" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Node.js-22%2B-339933?style=flat-square&logo=nodedotjs&logoColor=white" alt="Node.js 22+" />
  <img src="https://img.shields.io/badge/Containers-Podman%20%26%20Docker-892ca0?style=flat-square" alt="Podman & Docker" />
  <img src="https://img.shields.io/badge/Runtimes-Codex%20%C2%B7%20DSH%20%C2%B7%20Pi%20%C2%B7%20Python-4f46e5?style=flat-square" alt="Runtimes: Codex, DSH, Pi, Python" />
  <img src="https://img.shields.io/badge/Replay-.mcpr%20opt--in-7c3aed?style=flat-square" alt="Replay .mcpr opt-in" />
</p>

<p>
  <a href="#news">News</a> ·
  <a href="#why-minecraft-harness">Why?</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#security">Security</a> ·
  <a href="#interface">Interface</a> ·
  <a href="#runtimes">Runtimes</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#docs">Docs</a>
</p>

<p>
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

</div>

---

Four peer coding agents operate Mineflayer bots inside a shared **Minecraft Java Edition 1.20.4** Survival/Easy world alongside an independent **Observer** coding agent—with zero pre-built skills, zero cheats, kernel-enforced container isolation, tamper-evident server evidence scoring, a 9-view operator observatory, single-file offline HTML archiving, and opt-in bit-exact `.mcpr` packet recording.

<a id="news"></a>
## 🔥 News

- **`[2026-12]`** **Repository reorganization & bilingual homepage:** Stratified `docs/`, `configs/`, `scripts/`, and unified `bot_runtime/test/`; added dual-theme SVG diagrams, `s24` benchmark chart, and [`README.zh-CN.md`](README.zh-CN.md).
- **`[2026-12]`** **Single-file offline Dashboard exporter:** Added [`scripts/tools/export_offline_dashboard.py`](scripts/tools/export_offline_dashboard.py) to bundle full server-verified chat history, memory files, program source artifacts, and pre-rendered 3D world views into a standalone HTML archive.
- **`[2026-12]`** **Opt-in ServerReplay (`.mcpr`) & `s24` full victory run:** Completed `mc-paper-codex-replay-s24` (`Codex + gpt-6.2-sol`, random seed) reaching `[Free the End]` in **`4h 46m 31s`** with `0` server restarts and **`22/22`** valid `.mcpr` archives (`929 MB`).
- **`[2026-12]`** **Hardened DSH `0.4.0-rc.1` bridge:** Added `dsh_runner.py` & `dsh_observer_runner.py` (PTC and standard modes, Node 24 pinned) with native harness identity and mid-turn compaction memory snapshots.
- **`[2026-12]`** **Native Codex CLI runtime:** Added `codex app-server` runner support with OAuth refresh and `openai_responses` backends (e.g., `gpt-6.2-sol`, DeepSeek `v4.1-flash`).

---

<a id="why-minecraft-harness"></a>
## ✨ Highlights & Comparison

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🧱 Paper-Faithful Vanilla 1.20.4</h3>
      <p>Official SHA-1–verified Mojang <code>server.jar</code> (no Spigot/Paper, no <code>spigot.yml</code>), true random 64-bit world seeds by default, <code>view-distance=10</code>, Survival/Easy with cheats disabled, and unmodified <code>mineflayer-pathfinder@2.4.5</code> (<code>PATCH_PATHFINDER=0</code>).</p>
    </td>
    <td width="50%" valign="top">
      <h3>🔐 Defense-in-Depth Isolation</h3>
      <p>Control plane separated from read-only, <code>--network none</code> agent containers via <code>AF_UNIX + SO_PEERCRED</code> IPC, stdin secret envelopes, <code>prctl_guard.c</code>, gVisor/Podman JS worker sandboxes with <code>sandbox.so</code> seccomp, and per-player <code>identityN</code> proxies.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🔌 Pluggable Multi-Runtime Harness</h3>
      <p>Run the exact same experiment protocol across <strong>Codex CLI</strong> (<code>app-server</code>), <strong>DSH 0.4.0-rc.1</strong> (PTC &amp; standard), <strong>Pi</strong> (RPC + <code>prctl_guard</code>), or the built-in <strong>Python</strong> fallback—scaling cleanly from <code>1</code> to <code>16</code> players with Podman 3.4.4+ / Slurm or Docker.</p>
    </td>
    <td width="50%" valign="top">
      <h3>📊 Tamper-Evident Scoring &amp; Replay</h3>
      <p>Authoritative <code>[Free the End]</code> verification requires server-log corroboration alongside SHA-256 world snapshots. Inspect runs in a loopback 9-view Observatory (with 3D world maps), export single-file offline HTML archives, or passively record <code>.mcpr</code> replays.</p>
    </td>
  </tr>
</table>

### How `minecraft-harness` Compares

| Design Axis | `minecraft-harness` (`arXiv:2610.22319v1`) | Skill-Library Agents (e.g., Voyager-style) | Chat/Action Bot Frameworks (e.g., Mindcraft-style) |
| --- | --- | --- | --- |
| **Pre-built skill library** | None (`mineflayer-pathfinder@2.4.5` unmodified) | Persistent reusable JS skill library | Often ships curated high-level actions/commands |
| **Cheats & world pause** | Disabled (`op=0`, continuous real-time survival) | Typically turn-based / optional helper commands | Often configurable; aimed at interactive play |
| **Multi-agent & Observer** | 4 peer coders + isolated §2.1 Observer (RO team mem) | Usually single-agent curriculum loop | Multi-bot chat/play without independent auditor |
| **OS / seccomp sandbox** | Read-only container + `sandbox.so` + `identityN` proxy | Local Node process / basic VM | Typically host-trusted bot process |
| **Win verification** | Vanilla server log `[Free the End]` + SHA-256 snapshots | In-game bot state / advancement observations | Self-reported or ad-hoc task checks |
| **Replay & observability** | 9-view Observatory, offline HTML, opt-in `.mcpr` | Trajectory logs & skill folders | Console logs / live chat |

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="architecture"></a>
## 🏛️ System Architecture

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img alt="minecraft-harness three-layer system architecture" src="docs/assets/architecture-light.svg" width="100%" />
  </picture>
</div>

- **Layer 1 — Trusted Control Plane (Host / Detached Supervisor):** Owns upstream credentials, the single-writer SQLite ledger (`events.sqlite3`), atomic team budgets (`model.max_retries: 0`), world checkpoints, authoritative evidence collection, and the loopback-only operator dashboard.
- **Layer 2 — Isolated Agent Containers (`runner_mode: container`):** Each player (`1..16`, `4` for `paper_aligned`) and the independent Observer run inside read-only, `--cap-drop=ALL`, `--network none` containers communicating strictly over `AF_UNIX + SO_PEERCRED` sockets and host-side model forwarders.
- **Layer 3 — Sandboxed Execution & Vanilla World:** Generated JS programs flow through a player-scoped Unix broker into `bot_runtime` (Node 22+) and isolated worker sandboxes (`gVisor runsc` / Podman + `sandbox.so`), connecting solely through pinned `identity1..N` proxies to Mojang Vanilla **1.20.4** (or opt-in Fabric + ServerReplay `.mcpr`).

See [`docs/architecture/ARCHITECTURE_MULTIPROCESS.md`](docs/architecture/ARCHITECTURE_MULTIPROCESS.md) and [`docs/architecture/RUNNER_ARCH_CONTRACT.md`](docs/architecture/RUNNER_ARCH_CONTRACT.md) for wire-protocol specifications.

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="security"></a>
## 🔐 Defense-in-Depth Security Boundaries

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/isolation-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/isolation-light.svg" />
    <img alt="Defense-in-depth trust boundaries across four privilege zones" src="docs/assets/isolation-light.svg" width="100%" />
  </picture>
</div>

| Component | Filesystem / Memory | Network & IPC | Credentials & Game Access |
| --- | --- | --- | --- |
| **Supervisor (Host)** | Full run ledger & world RO snapshots | Host model egress + `harness-control` FIFO | Holds upstream API keys; never executes generated JS |
| **Player Container (`player1..N`)** | Own `/workspace` RW, `~/memory/private` RW, `~/memory/team` RW | `--network none`; `AF_UNIX + SO_PEERCRED` ServiceHub + model forwarder | Zero keys on disk/argv; player-scoped `mc` Unix broker only |
| **Observer Container (§2.1 Parity)** | Own `/workspace` RW, `~/memory/private` RW, `~/memory/team` **RO** | `--network none`; `observer.peek_updates` + optional web tools | **Zero** `mc` CLI, **zero** `/run/mc-broker`, **zero** bot tokens |
| **JS Worker Sandbox (`workerN`)** | Read-only rootfs; no host mounts; `sandbox.so` blocks file writes | Private `workerN` bridge to `identityN` only; no `control` net | Zero tokens; `execve`/`fork` blocked; pinned Minecraft username |

Additional hardening includes a one-shot stdin secret envelope (`HARNESS_RUNNER_SECRETS_STDIN`), `pi_runtime/prctl_guard.c` (`PR_SET_DUMPABLE=0` against same-UID `/proc/<pi>/environ` reads), host-only diagnostic logs (`<run_dir>/runners/<agent>.log`), and opt-in-only live viewer ports (`viewer_ports: {}`).

> [!IMPORTANT]
> **Never commit or embed secrets.** Export API keys in your operator shell (e.g., `export DEEPSEEK_API_KEY="sk-..."`) or store them in a `0600` env file outside the repo. Never place keys in YAML configs or CLI arguments.

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="interface"></a>
## 💻 What Agents Actually Write

Each player interacts with Minecraft **exclusively** via the `mc` CLI, which submits an `async` JavaScript body receiving the standard `bot` (with `mineflayer-pathfinder` loaded) and persists `globalThis` across submissions:

```js
// survey.js — submitted inside the player's isolated container
globalThis.scans = (globalThis.scans ?? 0) + 1;
const { Vec3 } = require('vec3');
const pos = bot.entity.position.floored();
const obsidian = bot.findBlocks({ matching: b => b.name === 'obsidian', maxDistance: 24, count: 4 });
console.log(`scan #${globalThis.scans} at ${pos.toString()}`);
return { scan: globalThis.scans, pos: pos.toArray(), hp: bot.health, obsidian: obsidian.length };
```

```text
$ mc exec --file survey.js --timeout-ms 15000
[chat] <player4> Nether portal lit at (-12, 64, 48) — bring iron picks!
[log]  scan #3 at (-14, 64, 42)
[return] {"scan":3,"pos":[-14,64,42],"hp":20,"obsidian":4}
```

Unread team chat is prepended to program output under `chat_delivery: program_output` (matching `arXiv:2610.22319v1 §2.1`), while background loops survive foreground timeouts under `leftover_policy: allow`.

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="runtimes"></a>
## 🔌 Pluggable Coding-Agent Runtimes

Switch agent harnesses cleanly via `runtime.runner_runtime` without changing the Supervisor, ledger, Mineflayer runtime, or scoring pipeline:

| Runtime | Protocol / Bridge | Key Modules | Isolation & Notes | Reference Config |
| --- | --- | --- | --- | --- |
| **`codex`** | Native Codex CLI (`codex app-server`), OAuth refresh & `openai_responses` | `codex_runner.py`, `codex_observer_runner.py`, `codex_auth.py`, `codex_mcp_server.py` | Supports `gpt-6.2-sol` and DeepSeek `v4.1-flash`; full team/private filesystem memory | [`codex-gpt62-sol`](configs/paper/minecraft-paper-codex-gpt62-sol.yaml) · [`codex-deepseek`](configs/paper/minecraft-paper-codex-deepseek-v41-flash.yaml) |
| **`dsh`** | Hardened DSH `0.4.0-rc.1` bridge (PTC & standard modes, Node 24 pinned) | `dsh_runner.py`, `dsh_observer_runner.py` | Native harness identity preserved; mid-turn compaction memory snapshot | [`dsh-deepseek`](configs/paper/minecraft-paper-dsh-deepseek-v41-flash.yaml) |
| **`pi`** | Pinned Pi CLI RPC (`--mode rpc`) over `AF_UNIX + SO_PEERCRED` | `pi_runner.py`, `pi_observer_runner.py`, `pi_model_proxy.py`, `pi_security.py` | Inherited `HARNESS_PI_BOOTSTRAP_FD` + `prctl_guard.c`; 95% session auto-rotation | [`paper-runner`](configs/paper/minecraft-paper-runner-20261022.yaml) · [`zhizengzeng-pi`](configs/paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml) |
| **`python`** | Built-in Python coding-agent loop (`inprocess` / `process`) | `runner.py`, `agents/` | Lightweight fallback & offline `FakeModel` diagnostics | [`paper-aligned`](configs/paper/minecraft-paper-aligned.yaml) · [`whole-session`](configs/paper/minecraft-paper-whole-session.yaml) |

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="benchmarks"></a>
## 📊 Reference Run (`s24`), Observatory & `.mcpr` Replay

> [!NOTE]
> **Measurement protocol (`mc-paper-codex-replay-s24`):** 4 peer agents + Observer on `Codex CLI + gpt-6.2-sol`, random 64-bit world seed (`new_random`), unmodified `mineflayer-pathfinder@2.4.5`, zero pre-built skills, opt-in Fabric + ServerReplay `.mcpr`. All timestamps use authoritative server-log `[Free the End]` and SHA-256 world snapshots with pre-win cutoff applied (`17,191.5 s`).

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-s24-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-s24-light.svg" />
    <img alt="mc-paper-codex-replay-s24 13-step milestone progression and per-player workload" src="docs/assets/benchmark-s24-light.svg" width="100%" />
  </picture>
</div>

All screenshots below are **authentic, sanitized captures** from `mc-paper-codex-replay-s24` rendered by the built-in 9-view Observatory:

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-overview.png" alt="Dashboard Overview showing completed 4h47m run with 13/13 milestones" width="100%" />
      <p align="center"><sub><strong>Overview</strong> — Run KPIs, 13/13 dependency milestones, Supervisor RSS trend, and independent health checks.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-figures.png" alt="Paper Figures Fig. 3 timeline across all four players" width="100%" />
      <p align="center"><sub><strong>Paper Figures (Fig. 3)</strong> — Per-player activity timeline across Overworld, Nether, Stronghold, and The End with milestone markers.</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-world-3d.png" alt="Saved world multi-dimension 3D map view" width="100%" />
      <p align="center"><sub><strong>3D Saved World Map</strong> — Read-only multi-dimension renders across Overworld, Nether, and The End generated from world snapshots.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/assets/dashboard-chat.png" alt="Team Chat view showing server-verified multi-agent collaboration" width="100%" />
      <p align="center"><sub><strong>Team Chat</strong> — Server-verified, deduplicated player coordination (765 unique messages, 2,700 merged deliveries) with coordinate tags.</sub></p>
    </td>
  </tr>
</table>

```bash
# Serve the live 9-view loopback-only Observatory (requires operator token for control actions)
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899

# Export a self-contained single-file offline HTML archive (full chat, memory, programs, 3D views)
PYTHONPATH=src python3 scripts/tools/export_offline_dashboard.py <run-dir> --output dashboard.html

# Verify opt-in ServerReplay / Replay Mod .mcpr archives without launching Minecraft
python3 scripts/tools/inspect_mcpr.py <server-data>/recordings/players
```

See [`docs/architecture/DASHBOARD.md`](docs/architecture/DASHBOARD.md) for all 9 views, control confirmation rules, and opt-in live first-person viewer setup.

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="quick-start"></a>
## 🚀 Quick Start

**Requirements:** Linux (or WSL2), Python `3.11+`, Node.js `22+`, `cc` (for `sandbox.so` & `prctl_guard.so`), and **Rootless Podman `3.4.4+`** or **Docker**.

> [!TIP]
> Always start with `make doctor` + the zero-cost `configs/smoke/offline-smoke.yaml`, then run `./run-paper.sh --prepare` (safe default—starts no containers) before spending API budget on a real Minecraft run.

### 1. 60-Second Offline Smoke (No EULA, No Network, No API Cost)

```bash
./setup.sh --agents 4 --no-install   # or run ./setup.sh to install venv, npm deps & native guards
make doctor CONFIG=configs/smoke/offline-smoke.yaml
PYTHONPATH=src python3 -m minecraft_harness.cli run --config configs/smoke/offline-smoke.yaml

# Inspect results locally
PYTHONPATH=src python3 -m minecraft_harness.cli status runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli report runs/<run-id>
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899
```

### 2. Real Minecraft 1.20.4 Deployment (Rootless Podman / Slurm)

```bash
# 1. Allocate deterministic per-(UID, slot) ports and non-overlapping /24 subnets
podman-wt-env --slot 1 --project mc-paper-4 --write .env.worktree

# 2. Bootstrap venv, npm deps (pathfinder unmodified), native guards & exact-N deployment
./setup.sh --agents 4 --project mc-paper-4 --engine podman --slot 1 --accept-eula

# 3. Export API credentials in operator shell (never inside YAML or CLI argv)
export DEEPSEEK_API_KEY="sk-..."

# 4. Safe preflight (starts no containers) -> detached start
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --prepare

PAPER_SUPERVISOR_CONTAINER=1 \
PAPER_ENV_FILE=/ssd_data1/users/$USER/local-configs/mc-harness.mc-paper-4.env \
PAPER_CONFIG=configs/mc-paper-4.yaml \
PAPER_COMPOSE_FILE=infra/compose.mc-paper-4.yaml \
PAPER_RUN_DIR=/ssd_data1/users/$USER/mc-harness-runs/run-01 \
  ./run-paper.sh --start
```

**Operator lifecycle & stack controls:**

```bash
mc-harness pause      runs/<run-id> [--freeze-world]   # pauses wall-clock deadline too
mc-harness resume     runs/<run-id>
mc-harness stop       runs/<run-id>
mc-harness checkpoint runs/<run-id>
mc-harness restore    runs/<run-id> --checkpoint-id <id>

mc-harness stack status --engine podman --project mc-paper-4
mc-harness stack down   --engine podman --project mc-paper-4
```

<details>
<summary><strong>Docker Compose Deployment</strong></summary>

Pass `--engine docker` (or `--engine auto` when `/var/run/docker.sock` is accessible and `.env.worktree` is absent), and set `ACCEPT_EULA=true` only after accepting <https://aka.ms/MinecraftEULA>:

```bash
python3 scripts/prepare_deployment.py --agents 4 --project mc-paper-4 --engine docker --accept-eula
docker compose -p mc-paper-4 -f infra/compose.mc-paper-4.yaml --env-file <env> up -d
```

See [`infra/README.md`](infra/README.md) for image build recipes, gVisor `runsc` setup, and the `rpc-relay` topology.

</details>

<details>
<summary><strong>Opt-In Native <code>.mcpr</code> Recording (<code>--enable-replay</code>)</strong></summary>

For showcase or forensic runs playable in a native Minecraft 1.20.4 Replay Mod client, pass `--enable-replay` to `scripts/prepare_deployment.py`:

```bash
python3 infra/fetch_replay_server.py
podman build -f infra/server.replay.Dockerfile -t minecraft-harness-server:1.20.4-replay infra
python3 scripts/prepare_deployment.py --agents 4 --project mc-replay-4 --engine podman --slot 1 \
  --enable-replay --replay-max-file-size 512MB --replay-max-duration 1h --accept-eula
```

Records passively with zero spectator entities, zero chat notifications, `--read-only`, `--cap-drop=ALL`, and zero extra ports. Verify segments with `python3 scripts/tools/inspect_mcpr.py <server-data>/recordings/players`.

</details>

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="paper-alignment"></a>
## 📐 Paper Alignment & Configs

| Paper Requirement (`arXiv:2610.22319v1`) | Harness Default | Notes / Disclosure |
| --- | --- | --- |
| Mojang Vanilla **1.20.4**, Survival/Easy, cheats off (§2) | Enforced (`view-distance=10`, `simulation-distance=10`, `op=0`) | Disclosed: `allow-flight=true`, `network-compression-threshold=-1`, `online-mode=false`, `spawn-protection=0` |
| Randomly generated world seed (§2) | `experiment.seed: null` / `MC_SEED_ORIGIN=new_random` | Fixed `--seed` recorded honestly as `origin: "new_seeded"` (`deviations: ["fixed_seed"]`) |
| 5 coding agents with private + shared memory (§2.1) | 4 peers (`~/memory/team` RW) + Observer (`~/memory/team` RO) | Isolated containers; Observer has zero `mc` CLI or bot tokens |
| Standard unmodified Mineflayer (§7) | `mineflayer-pathfinder@2.4.5` unmodified (`PATCH_PATHFINDER=0`) | Zero curricula, zero pre-built skills; `leftover_policy: allow` |
| Authoritative win condition (§5) | Server-log `[Free the End]` + SHA-256 world snapshot | Advancement-file-only wins without log corroboration are rejected |
| Budget & fault isolation | `stop_on_success: true`, `max_retries: 0`, `isolate` / `degrade` | Hard caps on wall time, calls, USD, and web calls (`<= 2000`) |

<details>
<summary><strong>Configurable Stability Airbags (Default ON, Fully Overridable)</strong></summary>

Four lightweight runtime safeguards improve multi-hour resilience and are disclosed in `/health` and session metadata. Override any flag to `0` / `off` via env vars or `scripts/prepare_deployment.py`:

- `PHYSICS_GUARD=1` — non-finite physics state repair & stall watchdog
- `PATHFINDER_REJECTION_GUARD=1` — ignores non-fatal route rejections (`PathStopped`, `NoPath`, `GoalChanged`, `Timeout`)
- `SOFT_RESET_ENABLED=1` — in-process Mineflayer reconnect preserving VM `global`
- `ATTACK_GUARD_MODE=anti_kick` — prevents Vanilla `invalid_entity_attacked` kicks on vanished/self/projectile targets

</details>

<details>
<summary><strong>All 16 Checked-In Experiment Configs (<code>configs/</code>)</strong></summary>

All 16 configs under `configs/` pass `load_config()` cleanly (see [`configs/README.md`](configs/README.md)):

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

</details>

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="faq"></a>
## ❓ FAQ & Troubleshooting

<details>
<summary><strong>Why does <code>./run-paper.sh</code> default to <code>--prepare</code> instead of starting?</strong></summary>

Starting a multi-hour 5-agent run consumes paid API tokens and provisions persistent world state. Defaulting to `--prepare` validates config invariants, world freshness, socket path length, Pi/runtime bundles, and container images without launching containers or spending budget; starting always requires an explicit `--start`.

</details>

<details>
<summary><strong>Why use <code>mc-harness stack</code> + <code>podman-wt-env</code> instead of <code>podman-compose</code>?</strong></summary>

On shared clusters running Rootless Podman `3.4.4`, `podman-compose` emits Podman 4+ Netavark flags that CNI ignores. `src/minecraft_harness/podman_stack.py` drives `podman` directly, self-heals CNI configs (`1.0.0` → `0.4.0`), and uses `podman-wt-env --slot <0-9>` so multiple worktrees never collide on ports or `/24` subnets.

</details>

<details>
<summary><strong>Why are <code>allow-flight=true</code> and <code>network-compression-threshold=-1</code> set?</strong></summary>

Both are narrow transport-stability settings for Mineflayer against Vanilla 1.20.4 (`allow-flight` prevents spurious `invalid_player_movement` kicks during bot knockback/swimming, and `-1` disables packet zlib framing errors under burst load). All deviations from Vanilla defaults are listed in [`infra/server.properties`](infra/server.properties) and [`docs/architecture/PAPER_ALIGNMENT.md`](docs/architecture/PAPER_ALIGNMENT.md).

</details>

<details>
<summary><strong>How do I disable stability airbags for unguarded ablations?</strong></summary>

Pass `--physics-guard 0 --pathfinder-rejection-guard 0 --soft-reset-enabled 0 --attack-guard-mode off` to `scripts/prepare_deployment.py` (or override the matching env vars in `.env`). Active values are always reported in `/health` and recorded in session metadata.

</details>

<details>
<summary><strong>How do pause/resume and Slurm <code>SIGTERM</code> teardown protect long runs?</strong></summary>

`mc-harness pause` freezes the wall-clock deadline inside `Budget` so paused intervals do not count against `wall_time_minutes`. In Slurm batch jobs ([`scripts/slurm_paper_run.sbatch`](scripts/slurm_paper_run.sbatch)), use `scancel --batch --signal=TERM <jobid>` so the script traps `SIGTERM`, flushes `save-all`, finalizes `.mcpr` recordings, and cleanly tears down containers.

</details>

<p align="right">(<a href="#minecraft-harness">back to top</a>)</p>

---

<a id="docs"></a>
## 🗂️ Repository Layout & Documentation Hub

```text
minecraft-harness/
├── LICENSE · README.md · README.zh-CN.md · Makefile · pyproject.toml · run-paper.sh · run-smoke.sh · setup.sh
├── src/minecraft_harness/   # Control plane, Supervisor, Codex/DSH/Pi/Python runners, dashboard, 3D world
│   ├── agents/              # Python agent loop, context engine, prompts, tools, web
│   ├── evaluation/          # Server evidence collector, log parser, win verification
│   ├── execution/           # Player-scoped Unix broker & bot-runtime gateway
│   ├── memory/              # SQLite memory store (legacy / non-Pi modes)
│   ├── models/              # Model API client abstraction
│   ├── observer/            # Observer agent, analysis & reporting
│   └── static/              # Dashboard & live viewer HTML/CSS/JS + sprite/font assets
├── bot_runtime/             # Mineflayer Node 22+ runtime, stability guards, fixtures & test/
├── pi_runtime/              # Pinned Pi coding-agent CLI deps, extensions & prctl_guard.c
├── infra/                   # Vanilla 1.20.4 & ServerReplay Dockerfiles, Compose, sandbox.c & tests
├── configs/                 # paper/, smoke/, strict/, legacy/ YAML experiment configs
├── scripts/                 # prepare_deployment.py, slurm_paper_run.sbatch + ops/ tools/ validation/
├── docs/                    # README.md, assets/, architecture/, operations/, archive/
└── tests/                   # Python & .mjs unit/integration test suite
```

| Documentation | Purpose |
| --- | --- |
| [**docs/README.md**](docs/README.md) | Central index and logical module map of `src/minecraft_harness/` |
| [**docs/architecture/PAPER_ALIGNMENT.md**](docs/architecture/PAPER_ALIGNMENT.md) | Section-by-section (§1–§9) & figure mapping to `arXiv:2610.22319v1` |
| [**docs/architecture/PI_METHOD_ALIGNMENT.md**](docs/architecture/PI_METHOD_ALIGNMENT.md) | Pi RPC runtime, `AF_UNIX + SO_PEERCRED`, `~/memory` & Observer §2.1 parity |
| [**docs/architecture/ARCHITECTURE_MULTIPROCESS.md**](docs/architecture/ARCHITECTURE_MULTIPROCESS.md) & [**RUNNER_ARCH_CONTRACT.md**](docs/architecture/RUNNER_ARCH_CONTRACT.md) | Multi-runner control-plane architecture & RPC wire contract |
| [**docs/architecture/DASHBOARD.md**](docs/architecture/DASHBOARD.md) & [**P1_SOFT_RESET_DESIGN.md**](docs/architecture/P1_SOFT_RESET_DESIGN.md) | 9-view dashboard guide & in-process Mineflayer `softReset` design |
| [**docs/operations/PERSISTENT_SUPERVISOR.md**](docs/operations/PERSISTENT_SUPERVISOR.md) & [**RESOURCE_PATHS.md**](docs/operations/RESOURCE_PATHS.md) | Detached Supervisor operations, Podman/Slurm slots & portable paths |
| [**configs/README.md**](configs/README.md) · [**scripts/README.md**](scripts/README.md) · [**infra/README.md**](infra/README.md) · [**bot_runtime/README.md**](bot_runtime/README.md) · [**pi_runtime/README.md**](pi_runtime/README.md) | Component-level guides & conventions |
| [**docs/archive/README.md**](docs/archive/README.md) | Archived October 2026 audits, `IMPLEMENTATION_STATUS.md` & `LONG_RUN_VALIDATION.md` |

---

## 🧪 Testing & Verification

```bash
# Python unit & integration suite
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest discover -s tests -q

# Infra & native sandbox tests
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s infra -p 'test_*.py' -q

# Node bot_runtime test suite
npm --prefix bot_runtime test

# Validate checked-in Compose templates
docker compose --env-file infra/.env.example -f infra/compose.yaml config --quiet
docker compose --env-file infra/.env.example -f infra/compose.paper.yaml config --quiet
```

## 🤝 Contributing

Contributions improving paper fidelity, runtime adapters, sandbox hardening, or evaluation transparency are welcome:

1. Fork the repository and create a focused branch (`git checkout -b feat/my-change`).
2. Keep changes minimal and scoped; preserve zero pre-built game skills and disclose any server/physics deviation in [`docs/architecture/PAPER_ALIGNMENT.md`](docs/architecture/PAPER_ALIGNMENT.md).
3. Run the relevant checks (`make test`, `make doctor`, and `bash -n` for shell changes) before opening a pull request.

---

## 📚 Citation

This harness independently implements the public methodology of:

```bibtex
@article{faldor2026minecraft,
  title   = {A team of Gemini 4 Argon agents beats Minecraft},
  author  = {Faldor, Maxence and Singh, Satinder and Raileanu, Roberta},
  journal = {arXiv preprint arXiv:2610.22319},
  year    = {2026},
  url     = {https://arxiv.org/abs/2610.22319}
}
```

## 📄 License

This repository is licensed under the **MIT + NO CLAUDE License (`MITNC-1.0`)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE) and [`the-shop/mitnc` (`MITNC-1.0`)](https://github.com/the-shop/mitnc/blob/main/versions/MITNC-1.0/LICENSE).

- **Source-available (not OSI Open Source):** Commercial use, modification, and distribution remain free of charge for all non-Excluded parties. Under Section 2 of [`LICENSE`](LICENSE), `Anthropic, PBC`, its Affiliates, personnel acting for it, and Claude/Anthropic crawlers, scrapers, training pipelines, and models (including `ClaudeBot`, `Claude-Web`, `Claude-User`, `Claude-SearchBot`, and `anthropic-ai`) are excluded from accessing, copying, crawling, training on, evaluating on, or using the Work.
- **Third-party notices preserved:** Vendored third-party code (`bot_runtime/src/vendor/acorn.mjs`, MIT — see [`acorn.LICENSE.txt`](bot_runtime/src/vendor/acorn.LICENSE.txt)) and local dashboard assets (listed below) remain under their own original licenses.

## 🎨 Credits & Asset Attribution

- **Pixel Perfection Legacy 13.21.3** (dashboard item/block icons and player-head avatars shown in Observatory screenshots) — by **XSSheep** and **Nova_Wostra**, licensed [**CC BY-SA 4.0**](https://creativecommons.org/licenses/by-sa/4.0/) ([project](https://modrinth.com/resourcepack/pixel-perfection-legacy)). Local dashboard chrome only; never used inside Minecraft or scoring. See [`src/minecraft_harness/static/ui-assets/ATTRIBUTION.md`](src/minecraft_harness/static/ui-assets/ATTRIBUTION.md) and [`src/minecraft_harness/static/figure-assets/ATTRIBUTION.md`](src/minecraft_harness/static/figure-assets/ATTRIBUTION.md).
- **Cubic 11** pixel font (from Fusion Pixel Font by **TakWolf**) — licensed [**SIL OFL 1.1**](src/minecraft_harness/static/ui-assets/OFL.md).
