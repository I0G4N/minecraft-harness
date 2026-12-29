# Documentation & Source Architecture Map (`docs/`)

This directory consolidates all living design docs, operational guides, and
archived historical snapshots for `minecraft-harness`.

## Documentation Taxonomy

### Architecture & Alignment (`docs/architecture/`)

| Document | Scope |
| --- | --- |
| [`PAPER_ALIGNMENT.md`](architecture/PAPER_ALIGNMENT.md) | Section-by-section (§1–§9) and figure-by-figure mapping to `arXiv:2610.22319v1`, engineering divergences, and unspecified parameters |
| [`PI_METHOD_ALIGNMENT.md`](architecture/PI_METHOD_ALIGNMENT.md) | Pi coding-agent RPC runtime, `AF_UNIX` + `SO_PEERCRED` hygiene, `~/memory` layout, Observer §2.1 parity, and session retention |
| [`ARCHITECTURE_MULTIPROCESS.md`](architecture/ARCHITECTURE_MULTIPROCESS.md) | Control-plane Supervisor, authenticated `AF_UNIX` ServiceHub RPC, and per-agent container isolation |
| [`RUNNER_ARCH_CONTRACT.md`](architecture/RUNNER_ARCH_CONTRACT.md) | Wire-protocol, auth, and lifecycle contract for isolated runners |
| [`DASHBOARD.md`](architecture/DASHBOARD.md) | Local 9-view operator dashboard, paper figures, multi-dimension 3D world map, and opt-in live viewer |
| [`P1_SOFT_RESET_DESIGN.md`](architecture/P1_SOFT_RESET_DESIGN.md) | In-process Mineflayer `softReset` design preserving VM `global` across transient disconnects |

### Operations (`docs/operations/`)

| Document | Scope |
| --- | --- |
| [`PERSISTENT_SUPERVISOR.md`](operations/PERSISTENT_SUPERVISOR.md) | Detached long-run Supervisor execution on Rootless Podman / Slurm and Docker |
| [`RESOURCE_PATHS.md`](operations/RESOURCE_PATHS.md) | Portable data-disk paths, memory/PID/nproc limits, and `podman-wt-env` slot conventions |
| [`SEED_SCOUTING_NOTES.md`](operations/SEED_SCOUTING_NOTES.md) | Notes on random vs. fixed seeds and `.harness-world.json` provenance recording |

### Component READMEs & Assets

- [`README.md`](../README.md) & [`README.zh-CN.md`](../README.zh-CN.md) — Repository homepages (English & 简体中文), quickstart, runtimes, configs, and verification
- [`docs/assets/`](assets/) — Hero banner, dual-theme light/dark SVGs (architecture, trust boundaries, `s24` benchmark chart), and sanitized dashboard screenshots
- [`configs/README.md`](../configs/README.md) — Config tiers (`paper/`, `smoke/`, `strict/`, `legacy/`) and relative path convention
- [`scripts/README.md`](../scripts/README.md) — Entrypoints and `ops/`, `tools/`, `validation/` layout
- [`infra/README.md`](../infra/README.md) — Mojang Vanilla 1.20.4 server, ServerReplay (`.mcpr`), Podman 3.4.4 stack, and Docker Compose
- [`bot_runtime/README.md`](../bot_runtime/README.md) — Mineflayer Node 22+ runtime, stability guards, HTTP/IPC protocol, and tests
- [`pi_runtime/README.md`](../pi_runtime/README.md) — Pinned Pi coding-agent runtime and `prctl_guard.c`

### Historical Archive (`docs/archive/`)

- [`docs/archive/README.md`](archive/README.md) — Point-in-time October 2026 audit snapshots, smoke reports, `IMPLEMENTATION_STATUS.md`, and `LONG_RUN_VALIDATION.md`

---

## Source Architecture Map (`src/minecraft_harness/`)

`src/minecraft_harness/` keeps stable top-level module paths (preserving imports
and frozen `source-snapshot` compatibility). The 42 top-level modules and 6
subpackages organize logically as follows:

| Group | Modules / Subpackages |
| --- | --- |
| **Control Plane & CLI** | `__init__.py`, `__main__.py`, `cli.py`, `config.py`, `supervisor.py`, `server.py`, `recorder.py`, `budget.py`, `usage.py`, `ownership.py`, `subprocesses.py`, `environment.py`, `trials.py`, `workspaces.py`, `program_cli.py` |
| **Multi-Runtime Runners & Bridges** | Shared: `runner.py`, `runners.py`, `runner_rpc.py`<br>Pi (`runner_runtime: pi`): `pi_runner.py`, `pi_observer_runner.py`, `pi_model_proxy.py`, `pi_security.py`, `pi_tool_bridge.py`, `pi_observer_bridge.py`<br>Codex (`runner_runtime: codex`): `codex_runner.py`, `codex_observer_runner.py`, `codex_auth.py`, `codex_mcp_server.py`<br>DSH (`runner_runtime: dsh`): `dsh_runner.py`, `dsh_observer_runner.py` |
| **Dashboard, Figures & 3D World** | `dashboard.py`, `dashboard_catalog.py`, `dashboard_data.py`, `figures.py`, `world_render.py`, `world_mesh.py`, `world_checkpoints.py`, `entity_evidence.py`, `static/` |
| **Container Stack & Deployment** | `container_runtime.py`, `podman_stack.py`, `deployment.py`, `deployment_generation.py` |
| **Domain Subpackages** | `agents/` (loop, context, prompts, tools, web), `evaluation/` (collector, logs, scoring), `execution/` (broker, gateway), `memory/` (store), `models/` (client), `observer/` (agent, analysis, report) |
