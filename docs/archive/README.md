# Historical Audit & Smoke Reports Archive

The documents in this directory are **point-in-time historical snapshots** from
earlier development, hardening, and smoke-validation milestones (October 2026).
They are preserved for audit traceability and should **not** be treated as
current operational documentation or architecture contracts.

For the current, maintained architecture, paper-alignment matrix, and operating
instructions, see the living documents indexed in [`docs/README.md`](../README.md):

- [`README.md`](../../README.md) — Quickstart, CLI, Rootless Podman & Docker deployment, testing, and layout
- [`docs/architecture/PAPER_ALIGNMENT.md`](../architecture/PAPER_ALIGNMENT.md) — Exact `arXiv:2610.22319v1` alignment, transparent engineering divergences, and explicitly paper-unspecified parameters
- [`docs/architecture/PI_METHOD_ALIGNMENT.md`](../architecture/PI_METHOD_ALIGNMENT.md) — Pi coding-agent RPC runtime, security boundaries, Observer §2.1 parity, retention, and memory architecture
- [`docs/architecture/DASHBOARD.md`](../architecture/DASHBOARD.md) — Local operator dashboard, 9 views, paper figures, and multi-dimension 3D world map
- [`docs/architecture/ARCHITECTURE_MULTIPROCESS.md`](../architecture/ARCHITECTURE_MULTIPROCESS.md) & [`docs/architecture/RUNNER_ARCH_CONTRACT.md`](../architecture/RUNNER_ARCH_CONTRACT.md) — Supervisor / AF_UNIX ServiceHub / isolated runner contract
- [`docs/operations/PERSISTENT_SUPERVISOR.md`](../operations/PERSISTENT_SUPERVISOR.md) — Detached Supervisor lifecycle (Docker & Rootless Podman / Slurm)
- [`docs/operations/RESOURCE_PATHS.md`](../operations/RESOURCE_PATHS.md) — Data disk, venv, and run artifact paths
- [`infra/README.md`](../../infra/README.md) — Minecraft 1.20.4 Vanilla server, Compose topologies, and Rootless Podman stack

## Archived Snapshots

| File | Scope |
| --- | --- |
| `PAPER_AUDIT_2026-10-21.md` | Initial paper-protocol audit (2026-10-21) |
| `PAPER_AUDIT_2026-10-22.md` | Follow-up paper-protocol audit (2026-10-22) |
| `AUDIT_2026-10-23_FINAL_VERIFY.md` | Final verification audit snapshot (2026-10-23) |
| `AUDIT_2026-10-23_OBSERVER_SECURITY.md` | Pre-AF_UNIX Observer security audit (2026-10-23) |
| `AUDIT_2026-10-23_POST_FIXES.md` | Post-fix audit snapshot (2026-10-23) |
| `CHAIN_AUDIT_2026-10-23.md` | End-to-end execution chain audit (2026-10-23) |
| `CHAIN_PERFORMANCE_AUDIT_2026-10-23.md` | Execution chain performance audit (2026-10-23) |
| `LONGRUN_ROBUSTNESS_AUDIT_2026-10-23.md` | Long-run robustness audit (2026-10-23) |
| `LONGRUN_STABILITY_CHECK_2026-10-23.md` | Long-run stability check (2026-10-23) |
| `REAL_SMOKE_2026-10-23.md` | 4-agent real Minecraft smoke report (2026-10-23) |
| `SIX_AGENT_SMOKE_2026-10-23.md` | 6-agent scale smoke report (2026-10-23) |
| `EIGHT_AGENT_PAPER_PERF_2026-10-23.md` | 8-agent scale performance check (2026-10-23) |
| `P1_SOFT_RESET_REPORT_2026-10-25.md` | P1 in-process `softReset` implementation report (2026-10-25) |
| `IMPLEMENTATION_STATUS.md` | Historical October 2026 implementation & validation status snapshot |
| `LONG_RUN_VALIDATION.md` | Historical October 2026 long-run stability validation log |
| `DSH_MC_AGENT_COMPARISON.md` | Historical design comparison with `dsh-mc-agent` |
