# Same-Host Independent Runner Architecture — Contract

Status: **Implemented & hardened** (`runner_mode: container | process | inprocess`,
`runner_runtime: pi | python`, supporting both Rootless Podman 3.4.4 and Docker).

## 1. Control-Plane RPC Wire Protocol (`src/minecraft_harness/runner_rpc.py`)

Unix stream socket (`AF_UNIX`), parent directory `0700`, socket `0600`.
Every frame is:

```text
4-byte unsigned big-endian length | UTF-8 JSON object
```

- Maximum payload: 512 MiB (excluding 4-byte length header).
- Connection handshake (`id: 0`):
  `{"id": 0, "method": "hello", "params": {"token": "<per-run token>", "agent_id": "...", "role": "player"|"observer"}}`
- Requests (`id >= 1`, one in-flight per connection, no pipelining):
  `{"id": 17, "method": "<ns>.<op>", "params": {...}}`
- Responses:
  `{"id": 17, "ok": true, "result": {...}}` or
  `{"id": 17, "ok": false, "error": {"type": "...", "message": "...", "retryable": false}}`
- Server authenticates the token against the run's per-agent token map, binds
  the connection identity server-side (ignoring client overrides), and cancels
  in-flight handler tasks on client disconnect or `RpcServer.cancel_agent(agent_id)`.
- Default RPC timeout comes from `runtime.runner_rpc_timeout_s` (120 s);
  long-running operations (`gateway.execute/submit/wait`, `workspace.shell`,
  `budget.wait_admission`) are exempt and governed by their own deadlines.

### ServiceHub RPC Methods (`src/minecraft_harness/runners.py`)

- **Lifecycle:** `runner.ready`, `runner.heartbeat`, `runner.finished`
- **Ledger & Artifacts:** `recorder.append`, `recorder.put_artifact`,
  `recorder.read_events` (observer only), `recorder.latest_event_seq`,
  `artifact.grant`, `artifact.owned`, `artifact.read`
- **Budget:** `budget.validate_request`, `budget.reserve`, `budget.settle`,
  `budget.stop_requested`, `budget.wait_admission`, `budget.admit_web`
- **Pi Retention Budget (central host-only `pi-budget.sqlite3`):**
  `pi.budget.take`, `pi.budget.charge_metadata`, `pi.budget.snapshot`
- **Memory & Web:** `memory.read/write/list/search` (players; actor bound by
  RPC identity), `web.search/fetch` (players + Observer when `web.enabled=true`,
  subject to `budgets.max_web_calls` and `web.allowed_hosts`)
- **Workspace & Execution (players only):** `workspace.read/write/remove/list/shell`,
  `gateway.execute/submit/status/cancel/wait/jobs/cancel_job/read_events`
- **Observer (observer role only):**
  - `observer.peek_updates` — read-only wakeup check returning
    `{latest_seq, important_pending, important_kinds, new_events_count}`
    **without** marking events as seen or granting artifacts;
  - `observer.records_read`, `observer.evidence_read`, `observer.report`;
  - `supervisor.observer_infra_issue` — accepts verified integer `event_seq`
    and verified 64-hex SHA-256 artifact digests in `evidence_refs`, wiring
    Supervisor confirmation/recovery hooks for `broken_tool`, `quota_ceiling`,
    `server_unavailable`, and `runtime_unavailable`.

---

## 2. Runner Launch & Credential Hygiene Contract

### Secret Delivery (`HARNESS_RUNNER_SECRETS_STDIN`)

Runner secrets (`HARNESS_RUNNER_TOKEN`, `HARNESS_MODEL_FORWARDER_TOKEN`, and
upstream API key when `runner_egress=bridge`) are **never** passed via CLI
`-e` flags or written to `models.json`. `RunnerManager` sets
`HARNESS_RUNNER_SECRETS_STDIN=1` and streams a bounded (≤ 64 KiB) JSON secret
envelope on stdin, which the runner parses and discards before launching child
processes.

### Host-Only Diagnostic Logs

Runner stdout/stderr are redirected on the host to
`<run_dir>/runners/<agent>.log` (0600) and never bind-mounted into runner
containers.

### Frozen Source Snapshot & Pi Runtime Integrity

At `RunnerManager.start()`:
1. `src/minecraft_harness` is frozen into `<run_dir>/source-snapshot/src` with
   normalized `0644`/`0755` permissions and recorded in `source-snapshot.json`.
2. For `runner_runtime: pi`, the entire pinned `pi_runtime` tree (CLI bundle,
   chunks, extensions, `package-lock.json`) is recursively hashed into the
   manifest.
3. Any modification on restart fails closed with `RunnerControlError`.

---

## 3. Pi RPC Runtime Contract (`runtime.runner_runtime: pi`)

- **Players:** `python -m minecraft_harness.pi_runner`
- **Observer:** `python -m minecraft_harness.pi_observer_runner`

### Kernel-Authenticated Runner ↔ Pi IPC

1. `pi_runner.py` / `pi_observer_runner.py` clear `PR_SET_DUMPABLE=0` at
   startup (`pi_security.harden_process_credentials()`).
2. Pi CLI (`@earendil-works/pi-coding-agent@1.4.0 --mode rpc`) is spawned with
   `LD_PRELOAD` pointing to the 5-line C constructor compiled from
   `pi_runtime/prctl_guard.c` (`ensure_prctl_guard_so()`), clearing
   `PR_SET_DUMPABLE=0` immediately after `execve` so same-UID `bash` children
   cannot read `/proc/<pi>/environ`.
3. Local model proxy (`pi_model_proxy.py`) and tool/observer bridges
   (`pi_tool_bridge.py`, `pi_observer_bridge.py`) listen on **`AF_UNIX`**
   sockets (abstract namespace on Linux) gated by **`SO_PEERCRED`**
   (`peer_pid == pi_proc.pid`). Bootstrap metadata is passed once over an
   inherited pipe FD (`HARNESS_PI_BOOTSTRAP_FD`), read and closed on extension
   load — zero `models.json` on disk, zero loopback TCP ports.
4. `MC_AGENT_TOKEN` and `MC_SUBMISSION_AUTHORITY` live only in
   `<state>/bin/mc-env` (0600), sourced by the `mc` wrapper for player
   `program_cli` invocations.

### Player & Observer Tool/Memory Surfaces

- **Players:**
  - Built-ins: `read`, `write`, `edit`, `bash` (with `git` and `mc exec --file`).
  - Unified filesystem memory: `~/memory/private` (`<workspace>/memory/private`,
    RW) and `~/memory/team` (`/memory/team`, RW when
    `collaboration.shared_memory: true`). Conflicting SQLite `memory_*` tools
    are disabled by default in Pi mode (`memory_tools_enabled=False`).
  - Extension (`pi_runtime/extensions/minecraft-tools.js`): registers
    `web_search` / `web_fetch` **only** when `bootstrap.web_enabled` is true.
- **Observer (Paper §2.1 parity inside isolated container):**
  - Built-ins: `read`, `write`, `edit`, `bash` (with `git` in its own
    `/workspace`).
  - Memory: `~/memory/private` (RW) and `~/memory/team` (**RO** when
    `collaboration.shared_memory: true`).
  - Extension (`pi_runtime/extensions/observer-tools.js`): `records_read`,
    `evidence_read`, `observer_report`, `infra_issue`, plus `web_search` /
    `web_fetch` when `web.enabled: true`.
  - Zero `mc` CLI, zero `/run/mc-broker`, zero `MC_AGENT_TOKEN`, zero write
    access to player workspaces or `/memory/team`.
  - 95% active-session auto-rotation (`pi_session_rotation_limit`, default 3),
    bounded missing-report nudge, and persisted `event_cursor`.

---

## 4. Preflight & Wrapper Contract (`run-paper.sh`)

- `run-paper.sh --prepare` is the safe default (no containers started).
- Preflight checks config, container engine (`podman` or `docker`), empty
  `run_dir`, broker socket length (≤ 107 bytes), no active stack / leftover
  `mc-worker-<project>-*` sandboxes / lingering networks, dynamic port
  availability parsed from config, fresh world + EULA, model key + bot tokens,
  all three Pi extensions (`mc-ipc.js`, `minecraft-tools.js`,
  `observer-tools.js`) + `prctl_guard.c`, and runs a bounded read-only
  container image probe (`--network none`, `--cap-drop=ALL`).
- `run-paper.sh --start` brings up the stack (`mc-harness stack up` on Podman
  or `docker compose up -d` on Docker), waits for `level.dat` and server
  readiness, creates `.harness-world.json` with truthful seed origin
  (`new_random` only when freshly randomized — never stamping fixed `42` as
  `new_random`), verifies bot `/health`, and starts the Supervisor.

---

## 5. Verification

```bash
TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 -m unittest \
  tests/test_runner_rpc.py \
  tests/test_runner_entry.py \
  tests/test_runner_integration.py \
  tests/test_pi_afunix_security.py \
  tests/test_pi_runner.py \
  tests/test_pi_observer.py \
  tests/test_pi_runner_manager.py \
  tests/test_podman_runtime.py
```
