# Scripts & Tooling (`scripts/`)

Primary operator entrypoints stay at the top level of `scripts/`; specialized
helpers are grouped into `ops/`, `tools/`, and `validation/`.

## Top-Level Entrypoints

| Script | Purpose |
| --- | --- |
| `prepare_deployment.py` | Render exact-N-agent Compose, config, and owner-only `.env` (supports `--engine podman\|docker`, `--enable-viewer`, `--enable-replay`) |
| `slurm_paper_run.sbatch` | Slurm `cpu` batch orchestrator (auto-slot, prepare/start/resume, graceful `SIGTERM` teardown) |

## Operational Helpers (`scripts/ops/`)

- `container_supervisor.sh` — Detached Supervisor entrypoint (Docker container or Podman `setsid` host process)
- `monitor_containers.sh` — Sample Docker/Podman cgroup/CPU metrics until Supervisor exits
- `start_8agent_round.sh` — Launch a fresh multi-agent paper-aligned round from a generated deployment
- `wait_round_analysis.sh` — Wait for Supervisor exit, archive `latest.log`, and run post-run analyses

## Post-Run Analysis & Export (`scripts/tools/`)

- `export_offline_dashboard.py` — Export a single-file, 100% offline HTML archive of an experiment dashboard
- `inspect_mcpr.py` — Validate ServerReplay / Replay Mod `.mcpr` archives without launching Minecraft
- `render_world.py` — Render a read-only block-map PNG from a saved Minecraft Java world
- `analyze_stability.py` — Read-only stability analysis for one run directory
- `analyze_container_metrics.py` — Summarize container metrics CSV for one run
- `summarize_rounds.py` — Aggregate per-round `stability-analysis.json` files

## Validation, Soaks & Probes (`scripts/validation/`)

- `build_p1_validation_images.sh` — Build P1 validation overlay images from cached bases
- `dashboard_acceptance.py`, `dashboard_browser_check.mjs`, `browser_cdp.mjs` — Read-only HTTP/Chrome dashboard acceptance checks
- `deepseek_smoke.py`, `docker_fake_smoke.py`, `workspace_smoke.py`, `workspace_limits_smoke.py` — Bounded smoke runners
- `frozen_soak.py`, `longrun_soak.py`, `paper_lifecycle_soak.py` — Offline endurance soaks
- `evidence_scale.py`, `gateway_fd_check.py`, `image_manifest.py` — Ledger scale, FD leak, and image manifest checks
- `deployment_projection_probe.py`, `network_boundary_probe.py`, `perf_chain_probe.py`, `proxy_network_probe.py` — Targeted infrastructure probes
