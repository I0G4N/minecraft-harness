# Pi Coding-Agent Runtime, Security Hardening & Method Alignment

This document describes the current **`runtime.runner_runtime: pi`** architecture
(used by `configs/paper/minecraft-paper-runner-20261022.yaml` and generated deployments
from `scripts/prepare_deployment.py`), its alignment with `arXiv:2610.22319v1`
§2.1–§2.3, its kernel-enforced security boundaries, and its long-run retention
controls.

Historical October 2026 design notes and point-in-time audits are archived under
[`docs/archive/`](../archive/README.md).

---

## 1. Architecture Overview

When `runtime.runner_runtime: pi` is configured, **all five agents** (four
players + independent Observer) run on the pinned Pi coding-agent CLI
(`@earendil-works/pi-coding-agent@1.4.0`, `pi_runtime/.../cli.js`, Node ≥ 22)
in persistent `--mode rpc` mode, while the Python Supervisor retains the
control plane:

```text
Host Control Plane (Python Supervisor)
  ├── Minecraft server control, Recorder (single-writer SQLite events.sqlite3)
  ├── Team Budget (atomic reserve/settle, pause freezes wall clock, max_web_calls)
  ├── ExecutionGateway + player Unix submission broker (/run/mc-broker)
  ├── Host-only pi-budget.sqlite3 (0600 WAL; per-agent + global artifact caps)
  ├── Host-only PiModelForwarder UDS (holds upstream provider API key when runner_egress=model_only)
  ├── Host-only <run_dir>/runners/<agent>.log (stderr/diagnostic logs, never mounted in containers)
  └── Authenticated AF_UNIX ServiceHub RpcServer (per-run random token per agent)
        ↑
Per-Agent Isolated Runner Containers (runner_mode: container, --read-only, --cap-drop=ALL)
  ├── Players (1..N): pi_runner.py + Pi CLI 1.4.0
  │     • Tools: read, write, edit, bash (git, mc exec --file), optional web_search/web_fetch
  │     • Memory: canonical filesystem ~/memory/private (RW) + ~/memory/team (RW if shared_memory=true)
  │     • IPC to runner: AF_UNIX + SO_PEERCRED + HARNESS_PI_BOOTSTRAP_FD (zero models.json, zero TCP)
  └── Observer: pi_observer_runner.py + Pi CLI 1.4.0
        • Tools: read, write, edit, bash (git in own /workspace), optional web_search/web_fetch,
          plus records_read, evidence_read, observer_report, infra_issue
        • Memory: ~/memory/private (RW) + ~/memory/team (RO if shared_memory=true)
        • ZERO mc CLI, ZERO /run/mc-broker, ZERO MC_AGENT_TOKEN, ZERO player workspace / ledger mounts
```

The Python agent runtime (`runtime.runner_runtime: python`, using `AgentLoop` /
`AgentCore` + Pi-inspired context projection, compaction handoff, `tool_intent`
effect sandwich, and `ObserverAgent`) remains available as a fallback (e.g.,
`configs/paper/minecraft-paper-whole-session.yaml`).

---

## 2. Hardened Credential & IPC Security Boundary

| Boundary | Current Hardened Implementation |
| --- | --- |
| **Secret delivery to runners** | Supervisor passes `HARNESS_RUNNER_TOKEN`, model forwarder token, and (when `runner_egress=bridge`) upstream API key via a one-shot **stdin secret envelope** (`HARNESS_RUNNER_SECRETS_STDIN`) — never on container CLI argv, never in `models.json`, and never in `manifest.json`. With `runner_egress=model_only` (default for `pi` + `container`), runner containers use `--network none` and never receive the upstream provider key at all; `PiModelForwarder` holds it strictly on the host. |
| **Runner ↔ Pi CLI IPC** | Uses **`AF_UNIX` sockets** (abstract namespace on Linux) verified by the kernel via **`SO_PEERCRED`** (strict `allowed_peer_pid == Pi PID`) plus a one-shot inherited **`HARNESS_PI_BOOTSTRAP_FD`** pipe closed immediately on extension load. Loopback TCP bridges, `LoopbackPeerRegistry`, `HARNESS_PI_BRIDGE_TOKEN_FD`, and on-disk `models.json` are completely eliminated. |
| **`/proc/<pid>/environ` isolation** | Python runners clear `PR_SET_DUMPABLE=0` at startup (`pi_security.harden_process_credentials()`). Because Linux resets `dumpable` on `execve`, Pi CLI is preloaded with the 5-line C constructor **`pi_runtime/prctl_guard.c`** (compiled on demand via `ensure_prctl_guard_so()`), clearing `PR_SET_DUMPABLE=0` before Node/Pi `main()`. Same-UID `bash` children cannot inspect `/proc/<pi>/environ` or ptrace Pi. |
| **Host-only runner logs** | Runner stdout/stderr are written exclusively to host-side `<run_dir>/runners/<agent>.log` (0600) and never bind-mounted into runner containers. |
| **MC game credentials** | Secret CLI keys (`MC_AGENT_TOKEN`, `MC_SUBMISSION_AUTHORITY`) stay out of the Pi environment and live only in `<state>/bin/mc-env` (mode `0600`) sourced by the `mc` wrapper when invoking `program_cli`. |
| **Frozen source & Pi runtime hashes** | Before spawning runners, `RunnerManager` freezes `src/minecraft_harness` into `<run_dir>/source-snapshot/src` and recursively hashes the entire pinned `pi_runtime` tree (CLI bundle, chunks, extensions, `package-lock.json`). Any mismatch on restart fails closed. |

---

## 3. Unified Paper-Faithful Filesystem Memory

Paper §2.1 and Fig. 5 (`"Check ~/memory/team/world.md."`) specify filesystem
memory with a private part and a shared team part.

- **Single canonical surface in Pi mode:** Both `~/memory/private` (symlinked
  to `<workspace>/memory/private`) and `~/memory/team` (symlinked to
  `/memory/team` in container mode or `<run_dir>/memory/team` in process mode)
  exist directly under `$HOME/memory/`.
- **Zero split-brain:** Conflicting SQLite `memory_read`/`memory_write`/
  `memory_list`/`memory_search` extension tools are **disabled by default** for
  Pi players (`memory_tools_enabled=False` in Pi bootstrap) so agents read and
  edit `~/memory/private` and `~/memory/team` directly via `read`/`write`/
  `edit`/`bash`. (The `pi_tool_bridge.py` memory RPC endpoints remain available
  if explicitly enabled in legacy tests.)
- **Strict ablation gating (`collaboration.shared_memory`):** `/memory/team` is
  mounted (RW for players, RO for Observer) **only** when
  `collaboration.shared_memory: true`. When `false`, no shared memory mount or
  symlink is created.

---

## 4. Observer §2.1 Parity & Bug Fixes

Aligned with `arXiv:2610.22319v1` §2.1 ("Each of the five agents, the four
players and the Observer, is an instance of the same general-purpose coding
agent") and §2.3:

- **Coding tools enabled inside isolated Observer container:** Pi Observer
  receives `read`, `write`, `edit`, `bash` (with `git` in its own `/workspace`),
  `~/memory/private` (RW), `~/memory/team` (**RO** when `shared_memory: true`),
  optional `web_search`/`web_fetch` when `web.enabled: true`, and the four
  Observer tools (`records_read`, `evidence_read`, `observer_report`,
  `infra_issue`).
- **Strict non-playing isolation preserved:** Observer has **no** `mc` CLI,
  **no** `/run/mc-broker`, **no** `MC_AGENT_TOKEN`, **no** write access to
  player workspaces or `/memory/team`, and **no** ledger write access.
  `ServiceHub` enforces `role == "observer"` ACLs (blocking `gateway.*`,
  `memory.write`, and direct `recorder.append`; allowing `web.*` only when
  `web.enabled: true`).
- **No duplicate workspace containers in Pi mode:** In `runner_runtime: pi`,
  `runners.py` already mounts `/workspace` directly in each runner container
  (with `git init -q` initialized for players and Observer), avoiding unused
  duplicate `mc-workspace-*` containers.
- **Viewed-evidence integrity (`observer.peek_updates`):** `_wait_for_review_trigger`
  polls read-only `observer.peek_updates` (returning `{latest_seq,
  important_pending, important_kinds, new_events_count}`) without calling
  `_observer_mark_seen` or granting artifacts — ensuring only records actually
  read by the Observer via `records_read` can be cited in `observer_report` /
  `infra_issue`.
- **Wired `broken_tool` & `quota_ceiling` hooks + SHA-256 `evidence_refs`:**
  `supervisor.py:_observer_infra_issue` validates both integer `event_seq` and
  verified 64-hex SHA-256 artifact digests in `evidence_refs`, and runs real
  Supervisor confirmation checks and safe alerts/recovery for `broken_tool` and
  `quota_ceiling` in addition to `server_unavailable`/`runtime_unavailable`.
- **95% session auto-rotation & persistent `event_cursor`:** Pi Observer now
  shares the same 95% `new_session` auto-rotation (up to
  `storage.pi_session_rotation_limit`, default `3`), bounded missing-report
  follow-up nudge, and persisted `event_cursor` across restarts.

---

## 5. Prompt & Tool Consistency

- **Player prompt (`paper-framework-v4`):** Reproduces the §2 objective, §2.2
  general instructions, and environment description without game strategy or
  harness-internal jargon.
  - Background-work wording is reconciled cleanly with bounded shell commands
    and persistent async JS loops in the bot VM (`leftover_policy: allow`).
  - `web search` is advertised in the prompt **only** when `web.enabled: true`,
    and `minecraft-tools.js` registers `web_search`/`web_fetch` **only** when
    `bootstrap.web_enabled` is true.
  - Reference docs path matches actual runtime path (`/reference` in container
    mode vs `<run_dir>/reference-docs` in process mode).
- **Observer prompt:** Tailored accurately to §2.1 + §2.3 without injecting
  contradictory player-only instructions.

---

## 6. Session & Artifact Retention Limits

Current values in `configs/paper/minecraft-paper-runner-20261022.yaml` and `config.py`:

| Setting | Default (`config.py`) | Paper Runner Template | Behavior |
| --- | --- | --- | --- |
| `storage.pi_session_max_bytes` | `2_000_000_000` (2 GB) | `2_000_000_000` (2 GB) | Pruned oldest-first at runner start/shutdown; active session rotates cleanly at **95%** (`new_session` + handoff summary) |
| `storage.pi_session_rotation_limit` | `3` | `3` | Maximum in-run rotations per agent (both players and Observer) |
| `storage.pi_artifact_max_bytes` | `4_000_000_000` (4 GB) | `6_000_000_000` (6 GB) | Enforced centrally in host-only `<run_dir>/pi-budget.sqlite3` (`BEGIN IMMEDIATE` transactions); payloads above cap degrade to metadata-only refs |
| `storage.max_run_bytes` | `100 GiB` | `100 GiB` (`107374182400`) | Run-wide disk cap (5 agents × (6 GB artifacts + 2 GB session + 1 GB archive) = 45 GB, leaving wide headroom for ledger, world snapshots, and renders) |
| `runtime.pi_context_window` | `64000` | `64000` | Token window used by Pi native compaction |
| `budgets.max_web_calls` | `null` | `2000` | Hard cap on team-wide `web_search`/`web_fetch` calls when `web.enabled: true` |

---

## 7. Known Operational & Methodological Differences

- `model.extra_body` (e.g. `thinking: {type: disabled}`) is forwarded through
  the runner's Pi model proxy; reasoning tokens are `0`/omitted when thinking
  is disabled, and cost/token aggregators handle absent `reasoning_tokens`
  without collapsing totals to `None`.
- `agents.max_turns` bounds Pi continuation rounds (each `agent_settled`), not
  individual internal Pi tool turns.
- `runner_mode: process` is for local testing only; real multi-agent paper runs
  must use `runner_mode: container` so Pi `bash` executes inside a dedicated
  container namespace.
- Model (`deepseek-flash` / configurable OpenAI-compatible model), coding agent
  (Pi CLI 1.4.0), and single-host container deployment differ from the paper's
  Gemini 4 Argon and 5 cloud VMs and are always disclosed in reports.

---

## 8. Verification Commands

```bash
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest \
  tests/test_pi_model_proxy.py \
  tests/test_pi_runner_manager.py \
  tests/test_pi_runner.py \
  tests/test_pi_observer.py \
  tests/test_pi_tools.py \
  tests/test_pi_retention.py \
  tests/test_pi_afunix_security.py \
  tests/test_observer_rpc.py \
  tests/test_pi_e2e.py

node --check pi_runtime/extensions/*.js
```
