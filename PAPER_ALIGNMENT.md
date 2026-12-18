# Alignment with `arXiv:2610.22319v1`

Reference paper: **Maxence Faldor, Satinder Singh, Roberta Raileanu** (Google
DeepMind, 15 Oct 2026), *"A team of Gemini 4 Argon agents beats Minecraft"*,
[`arXiv:2610.22319v1`](https://arxiv.org/abs/2610.22319).

This document is an accurate, evidence-backed mapping between the published
paper and the current `minecraft-harness` codebase. It distinguishes clearly
between:

1. **Directly aligned mechanisms** (matching explicit paper specifications);
2. **Transparently disclosed engineering divergences** (intentional adaptations
   for single-host security, long-run resilience, or budget control); and
3. **Explicitly paper-unspecified parameters** (10 areas where the paper gives
   no specification — never fabricated or attributed to the authors).

Historical point-in-time audit reports from October 2026 are preserved under
[`docs/archive/`](docs/archive/README.md).

---

## 1. Section-by-Section Alignment (§1–§9)

| Paper Section | Paper Specification (`arXiv:2610.22319v1`) | Current Implementation (`minecraft-harness`) |
| --- | --- | --- |
| **§1 (p. 2)** | Four peer agents collaborating by writing JS programs; no central game planner or pre-assigned roles. | Four peer players (`agents.count: 4` required by `paper_aligned`, unless explicit `paper_scale_override: true` for non-paper capacity tests). Zero central game planner or human strategy scaffolding. |
| **§2 (pp. 2–3)** | Minecraft Java Edition **1.20.4**, Survival mode, Easy difficulty, randomly generated world (no pre-scouted seed), cheats disabled, no human input during the run. Single-paragraph objective. | Official Mojang Vanilla 1.20.4 `server.jar` (`infra/server-lock.json`), `gamemode=survival`, `difficulty=easy`, `hardcore=false`, `enable-command-block=false`, `enable-rcon=false`, `op-permission-level=0`, empty `ops.json`. Random 64-bit world seed by default (`experiment.seed: null`, empty `MC_SEED` in Compose, random seed in `prepare_deployment.py` / `provision_world`). Exact §2 objective paragraph in paper configs. |
| **§2.1 (pp. 3–4)** | All **5** agents (4 players + Observer) are instances of the same general-purpose coding agent with a VCS code workspace, shell, file editing, web search, and persistent private + shared team memory (`~/memory/team/world.md` in Fig. 5). Context compacts when long. | `runner_runtime: pi` runs all 5 agents on pinned Pi CLI 1.4.0 (`--mode rpc`) in isolated containers with `read`/`write`/`edit`/`bash` (`git` in own `/workspace`), `~/memory/private`, and shared `~/memory/team` (RW for players, RO for Observer; gated by `collaboration.shared_memory`). Optional `web_search`/`web_fetch` enabled when `web.enabled: true` (bounded by `budgets.max_web_calls`). Native Pi compaction + 95% session auto-rotation (limit 3). |
| **§2.1 (pp. 3–4) CLI & JS VM** | Players interact with Minecraft only via a CLI sending a JS program (`async` function body receiving `bot` with pathfinding plugin loaded, no helpers added; Node built-ins + installed Mineflayer packages; cannot start processes or write files; `global` persists across programs; default 60 s agent-chosen timeout; prints logged + returned output; game chat reaches every bot and appears in the next program's output). | `mc exec --file <path> --timeout-ms <ms>` (`--wait-ms` auto-scales to `timeout_ms + 5000`). Worker runs in isolated container + gVisor `runsc` + `infra/sandbox.c` seccomp (blocks exec/fork/file-write) + read-only rootfs. `global` & `globalThis` persist across programs; standard safe Node 22 globals & Prismarine packages exposed; wrapper omits `isCancelled`/`jobs` formal params in `paper_single_program: true` so agent-defined `const isCancelled = ...` (Paper p. 9) works cleanly; `leftover_policy: allow` preserves leftover async loops across timeouts; `chat_delivery: program_output` prepends unread chat to the next program's output. |
| **§2.1 (p. 4) Saves & Restarts** | Server logs chat, deaths, advancements; keeps every program + output; saves world every 5 minutes; restarts from latest save after failure. | `server.save_interval_s: 300` enforced for `paper_aligned`; `harness-control save` runs `save-all flush` via owner-only console FIFO. Every program source + output is stored in content-addressed artifacts + SQLite ledger. Managed server uses `restart: "no"` so Supervisor drains `latest.log` and recovers from `/data/world` without races. |
| **§2.2 (p. 4)** | General coding-agent rules (observe/verify, test new tools on short tasks, build/refine tools, record lessons in memory, keep working while background jobs run, be honest, pursue objective rather than exploit flaws, keep compaction-critical state in memory) + 4-part environment description (how to run bot code, chat, where server records game, Mineflayer docs) + teammate list; **zero game strategy**. | `agents/prompts.py` (`paper-framework-v4`) faithfully separates the §2 objective, §2.2 general rules, environment description (dynamically conditioned on `web_enabled` and `/reference` vs process docs path), and teammate list, with zero Minecraft strategy or harness-internal jargon. |
| **§2.3 (p. 4) Observer** | Fifth agent follows the session as an independent witness and never plays; checks claims against the record; reports specification gaming / fabricated results; leaves the game unchanged; intervenes only on environment failures (e.g., broken tool, quota ceiling), never on strategy; publishes live report (progress summary, verified events, infrastructure findings). | Isolated Pi Observer container with coding tools + RO `~/memory/team` + `records_read`, `evidence_read`, `observer_report`, `infra_issue` (zero `mc` CLI, zero `/run/mc-broker`, zero `MC_AGENT_TOKEN`). Polls via read-only `observer.peek_updates` (preserving viewed-evidence ref verification); `supervisor.py` validates both integer `event_seq` and SHA-256 artifact `evidence_refs` and wires real confirmation hooks for `broken_tool` and `quota_ceiling` alongside server/runtime recovery. Live reports served at `/api/observer` & `/api/live-report`. |
| **§3–§4 (pp. 4–13)** | 27 h 14 m run, 2,783 pre-win / 2,839 total programs, 63,313 distinct JS lines, 229 chat messages, 605 deaths, 33.5 s median program duration, ~40% active fraction, 22% error rate, 6 restarts (~20 min paused), ~81 in-game days; emergent roles, chests, rescues, stop-counter (`isCancelled()`), entity `metadata[9]`/`[16]`. | Live read-only entity `Proxy` exposes real-time `dragon.metadata[9]` (HP) and `dragon.metadata[16]` (phase) and preserves `e === bot.entity` + `GoalFollow`. `observer/analysis.py` & `report.py` compute distinct JS lines, team-wide median program duration, pre-win vs whole-session metrics, JS network/web-reference audit, and `in_game_days` from `level.dat`. |
| **§5 (p. 14) Verification** | Full program/output/chat/server log recorded; win verified by `<player> has made the advancement [Free the End]` in server log; zero server commands used. | `scoring.py` makes the Vanilla server log `[Free the End]` advancement line mandatory for `kill_dragon` (rejecting advancement-file-only wins without log proof). `report.py` audits Vanilla server-command / operator / gamerule log signatures and reports `server_flavor` honestly. |
| **§6 (p. 14) Cost & Tokens** | Reports two buckets: (1) 4 players up to win (~1.35B input / 91% cached, ~16M output incl. 4M thinking, ~24k calls); (2) whole session incl. Observer + day after win. | `observer/analysis.py` and `report.py` report both **pre-win 4-player** and **whole-session (incl. Observer + post-win)** token/cost/cache-hit buckets without collapsing totals to `None` when `reasoning_tokens` is absent (`thinking: disabled`). |
| **§7 (p. 14) Standard Mineflayer** | Agents receive the standard Mineflayer library, as published, with `mineflayer-pathfinder`, and nothing added on top (no curriculum, no skill library, no human-written game tools). | `mineflayer-pathfinder@2.4.5` is installed **unmodified by default** (`PATCH_PATHFINDER=0` in `package.json`, `bot.Dockerfile`, `bot.offline.Dockerfile`, `setup.sh`). Zero human-written Minecraft skills or route libraries. Stability airbags are explicitly toggleable and disclosed below. |
| **§8–§9 (pp. 15–16) Safety & Oversight** | Live dashboard; researchers could pause or stop at any time; bots cannot start processes or write files and only control their own character. | Local 9-view dashboard (`127.0.0.1`) with token + same-origin + double-confirmed pause/freeze/resume/stop controls; per-player identity proxy enforces username binding; worker containers run under `runsc` + seccomp + read-only rootfs. |

---

## 2. Paper Figure & Metric Reconstruction (Figs. 1–14)

| Paper Figure | Reconstruction in `figures.py` / `dashboard.js` / `report.py` | Data Source & Honest Boundaries |
| --- | --- | --- |
| **Figs. 1 & 4 (13 Milestones)** | Tracks all 13 steps (`stone_tools` via `[Getting an Upgrade]`, `iron_tools` via `[Isn't It Iron Pick]` + crafted/used stats, `bucket`, `flint_and_steel`, `nether_portal`, `nether_fortress`, `ender_pearls`, `blaze_rods`, `eyes_of_ender`, `stronghold`, `the_end`, `ten_crystals`, `ender_dragon`). | Pre-win cutoff applied before `MAX_SERIES=4000` truncation. `ten_crystals` requires main-island chunk coverage (`-64..64`) + observed crystal reduction (preventing false zero on obsidian-platform arrival). `ender_pearls` ordered before `blaze_rods` per Fig. 1. |
| **Fig. 2 (System Architecture)** | Control plane, 4 players, independent Observer, Minecraft server, shared/private memory, and read-only record path. | Same-host isolated containers (Podman/Docker) rather than 5 separate cloud VMs (disclosed below). |
| **Fig. 3 (Full-Run Timeline)** | Per-player lanes (programs, chat, advancements, deaths), true 30-minute program histogram (even past 24 h), dimension shading, `world_stopped` / restart markers, and all key milestones including `"Last crystal"` and `"Dragon defeated"`. | `30.0 s` server cache TTL on `/api/figures`. |
| **Figs. 5, 6, 8, 10, 11, 14 (Chat & Coordination)** | Interactive chat replay with sender, timestamp from first program, and direct evidence drawer links. | Verbatim ledger/server chat; never fabricated. |
| **Fig. 7 (Triangulation)** | Preserves exact Mineflayer entity polling and math APIs (Paper p. 9 snippet runs unmodified); dedicated 2D triangulation map panel is not yet plotted in the dashboard. | Explicitly disclosed as not yet plotted as a standalone chart. |
| **Fig. 9 (World Renders)** | Server-side read-only Anvil 3D voxel mesh renderer (`world_render.py` + `world_mesh.py`) supporting **Overworld (`region/`)**, **Nether (`DIM-1/region/`)**, and **The End (`DIM1/region/`)** via Dashboard switcher, cached in a bounded external render cache outside `<run_dir>` (keeping `<run_dir>` strictly read-only). | Default 160×160×64 textured voxel mesh + full-world LOD/top/iso fallbacks (not an external Blender/Chunky path-traced render). |
| **Fig. 12 (End Crystals & Dragon HP)** | Unwraps nested `program_log` payloads and parses both structured JSON and natural text (`metadata[9]=...`, `Dragon HP is .../200`, `crystals remaining: ...`), plus `DIM1/entities` server scans. | Player-logged HP reflects players' own observations (matching Paper Fig. 12 caption); per-crystal destroying-player attribution requires player/log correlation and is marked unavailable when absent. |
| **Fig. 13 (Chat Behaviors & Death Causes)** | 5 multi-label chat categories (`Warnings to teammates`, `Rescues of items`, `Shared chests`, `Lessons and tips`, `Exact coordinates` incl. 2D `(x, z)` / `x=..., z=...`) and 6 Vanilla 1.20.4 death groups (`Monsters`, `The dragon`, `Drowning`, `Falls and the void`, `Lava and fire`, `Other`). | `The dragon` maps strictly to `dragon` + `dragon_breath` (matching Vanilla `dragon's breath` and `Ender Dragon`, keeping Warden `sonic_boom` and Blaze/Ghast `fireballed` under `Monsters`). Classification regexes are our deterministic rules because the paper did not publish its classifier code. |

---

## 3. Transparently Disclosed Engineering Divergences

Every intentional deviation from the paper's setup is listed here so results
are never misrepresented as a literal replication of Google DeepMind's internal
infrastructure:

1. **Toggleable Mineflayer Stability Airbags (default ON, overridable to OFF):**
   - `PHYSICS_GUARD=1`: intercepts `NaN`/`Infinity` physics ticks in `bot.physics.simulatePlayer` and watches for 15 s `physicsTick` stalls.
   - `PATHFINDER_REJECTION_GUARD=1`: swallows unhandled `mineflayer-pathfinder` rejections (`PathStopped`, `NoPath`, `GoalChanged`, `Timeout`) so unawaited `goto()` calls do not crash Node 22 and wipe `global`.
   - `SOFT_RESET_ENABLED=1`: reconnects Mineflayer in-process on fatal async errors/disconnects (up to 6 per 600 s) preserving `global`/`globalThis` (note: cleans up `leftoverScopes` timers/listeners on reconnect).
   - `ATTACK_GUARD_MODE=anti_kick`: blocks Vanilla `invalid_entity_attacked` kick targets (self, items, XP orbs, projectiles) without throwing on out-of-range or vanished mobs (`off` disables completely).
   - `identity-proxy.js` silently drops malformed/oversized chat and non-finite/out-of-world movement packets to prevent protocol kicks; `installDeathMovementSuppression` suppresses movement packets while dead.
   - All four airbag toggles are passed via Compose / `podman_stack.py` / `prepare_deployment.py` and reported in `/health` and session metadata. Set `PHYSICS_GUARD=0 PATHFINDER_REJECTION_GUARD=0 SOFT_RESET_ENABLED=0 ATTACK_GUARD_MODE=off` for strict zero-airbag ablations.
2. **Optional `patch-pathfinder.mjs` (default OFF):**
   - Disabled by default (`PATCH_PATHFINDER=0`) to honor §7 ("standard Mineflayer library, as published"). Enabling `PATCH_PATHFINDER=1` at build/setup time is an explicit deviation.
3. **Vanilla `server.properties` Adjustments:**
   - Restored Vanilla 1.20.4 defaults `view-distance=10` and `simulation-distance=10`; removed dead `infra/spigot.yml`.
   - Deliberate stability/local-network deviations retained and documented in `infra/server.properties`: `allow-flight=true` (avoids Mineflayer `invalid_player_movement` kicks), `network-compression-threshold=-1` (avoids Mineflayer codec errors under load), `online-mode=false`, `enforce-secure-profile=false`, `spawn-protection=0`.
4. **Hard Budget Caps & `stop_on_success: true` Default:**
   - The paper imposed no hard time/call/cost caps and continued ~1 day post-win (56 extra programs).
   - Our harness enforces explicit `wall_time_minutes`, `total_model_calls`, `max_cost_usd`, `max_web_calls` (`2000` when web is enabled), and `max_no_progress_turns` (`120`), and defaults `stop_on_success: true` across paper configs (set `stop_on_success: false` to collect post-win sessions).
   - Operator `pause` freezes the wall-clock deadline (`budget.py`); server crash restarts remain counted in elapsed time.
5. **Single-Host Containers vs. 5 Cloud Machines:**
   - All 5 agents and the Minecraft server run on one host inside isolated Rootless Podman or Docker containers (with gVisor `runsc` + seccomp for untrusted JS workers) rather than 5 independent cloud VMs.
6. **Model & Coding-Agent Harness:**
   - Paper configs target DeepSeek (`deepseek-flash`, `thinking: disabled`) or any OpenAI-compatible tool-calling model, driven by `@earendil-works/pi-coding-agent@1.4.0` (`pi_context_window: 64000`) rather than Gemini 4 Argon and Google's internal coding agent.
7. **Bot Output & IPC Ceilings:**
   - `infra/compose.paper.yaml` configures `MAX_PROGRAM_LOGS=65536`, `MAX_PROGRAM_LOG_BYTES=64 MiB`, `MAX_RESULT_BYTES=64 MiB`, `MAX_RESPONSE_BYTES=256 MiB`, and `MAX_WORKER_RSS_BYTES=2 GiB`. Serialized return payloads are clamped safely below the worker IPC frame limit so huge returns truncate cleanly (`output_truncated: true`) instead of crashing the worker and losing `global`.
8. **Fault Isolation Defaults:**
   - `supervision.agent_failure_policy: isolate` and `supervision.observer_failure_policy: degrade` preserve multi-hour runs rather than aborting immediately on a single-agent or Observer failure.
9. **Web Search & Fetch Allowlist:**
   - When `web.enabled: true`, `web_fetch` restricts destinations to an explicit `allowed_hosts` allowlist and disables HTTP 3xx redirects; `budgets.max_web_calls` caps total calls.
10. **Operator-Only World Checkpoints & Opt-In Viewer:**
    - `world_checkpoints.py` (stopped-server SHA-256 snapshot/restore) is strictly operator-triggered and beyond the paper's 5-minute save. `prismarine-viewer` is OFF by default (`viewer_ports: {}`, `--enable-viewer` opt-in).

---

## 4. Explicitly Paper-Unspecified Parameters (Do Not Fabricate)

The following **10 areas** are **not specified** in `arXiv:2610.22319v1` (confirmed by full-text and figure audit). Any choice here in `minecraft-harness` is our own engineering design and must never be claimed as a paper requirement:

1. **Server flavor & `server.properties` details:** Beyond Java 1.20.4, Survival, Easy, random seed, and cheats disabled, the paper does not specify Vanilla vs. Spigot/Paper, seed value, `spawn-protection`, `view-distance`, `simulation-distance`, `allow-flight`, `max-tick-time`, `network-compression-threshold`, `pvp`, or `online-mode`.
2. **Exact Mineflayer package versions & full package list:** Exact versions of `mineflayer`, `mineflayer-pathfinder`, and the complete list of "installed Mineflayer packages" (§2.1).
3. **Exact CLI syntax & truncation limits:** Exact CLI command flags, maximum timeout ceiling, stdout/return truncation limits, whether overlapping CLI calls per player serialize or reject, and whether status fields (pos/health/inv) were auto-printed or logged by player programs.
4. **Exact JS sandbox implementation:** Sandbox technology (`vm`, patched `require`, container/gVisor/seccomp) and exact list of blocked Node APIs beyond "cannot start processes or write files".
5. **Verbatim prompts & paths:** Full system prompt (including the `[…]` elision inside the objective quote), verbatim environment description, Mineflayer docs path, and exact path where the server records the game.
6. **Memory / VCS / compaction / sampling internals:** Private memory path, team-memory sync mechanism beyond `~/memory/team/world.md`, VCS tool name, context window size, compaction trigger/algorithm, temperature/thinking budget, and whether web search was ever called outside JS programs.
7. **Run budget caps & post-win continuation rule:** Any time/cost/call/program caps, or why the paper's session ran 56 programs across ~1 day after `[Free the End]`.
8. **Causes of the 6 server restarts & Observer interventions:** Root causes of the 6 restarts, or whether the Observer ever executed an infrastructure intervention beyond reporting findings.
9. **Observer cadence, endpoints, report schema & dashboard UI:** Polling cadence, exact record/API endpoints read by the Observer, live report format, and live dashboard layout.
10. **Exact programmatic milestone/classifier/audit code:** Detection rules for milestones 1–12 (only `[Free the End]` is quoted verbatim), regex patterns for Fig. 13's 5 chat categories, exact death-message-to-category mapping, per-player breakdown of Fig. 13 / deaths / tokens / error rates, the exact Mineflayer crafting quirk at +19 min, and separate Observer vs. post-win cost breakdowns.
