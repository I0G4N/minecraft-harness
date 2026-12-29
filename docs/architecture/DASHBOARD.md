# Local Operator Dashboard

The local operator dashboard presents live or completed experiment runs,
events, programs, team chat, Observer reviews, deterministic evaluation
evidence, budgets/cost, reconstructed `arXiv:2610.22319v1` figures,
multi-dimension 3D world renders, and (opt-in) live first-person viewer cards
in a single loopback-only web UI.

Browsing the dashboard is strictly read-only: it never starts Minecraft, calls
a model, or replays agent code.

---

## Starting the Dashboard

```bash
# Multi-run mode: discovers direct subdirectories of <runs-dir>
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs --port 8899

# Single-run mode
PYTHONPATH=src python3 -m minecraft_harness.cli serve runs/<run-id> --port 8899
```

Open `http://127.0.0.1:8899/` (or `?run=<run-name>` to select a run directly).
The server binds strictly to `127.0.0.1`, validates `Host` / `Origin` headers,
and requires the per-page operator token + double confirmation before queuing
any control action (`pause`, `freeze`, `resume`, `checkpoint`, `stop`).

---

## Nine Views

`src/minecraft_harness/static/dashboard.js` exposes **9 views** grouped in the
collapsible Minecraft-themed sidebar (`overview`, `events`, `programs`, `chat`,
`evidence`, `observer`, `resources`, `figures`, `live`):

| View | Anchor | Purpose |
| --- | --- | --- |
| **Overview** (`实验总览`) | `#overview` | Run status, diagnostic flags, model calls/cost, participants, quick links, and evidence scope |
| **Events Timeline** (`事件时间线`) | `#events` | Server-side filtered & paginated ledger events (by actor, kind, level, keyword) with bounded JSON/artifact inspection |
| **Programs & Jobs** (`程序与后台任务`) | `#programs` | Foreground JS programs and legacy background jobs with execution IDs, source code, return/output, errors, and epochs |
| **Team Chat** (`协作聊天`) | `#chat` | Server-authoritative chat vs. client observations, deduplication scope, and behavior tags |
| **Evidence & Evaluation** (`证据与评估`) | `#evidence` | Deterministic server-log / world-snapshot scoring (`[Free the End]` mandatory for `kill_dragon`), milestone stages, pre-win vs. whole-session windows, and collection gaps |
| **Observer Reviews** (`Observer 审阅`) | `#observer` | Live and historical `observer_report` reviews (`/api/observer`, `/api/live-report`), verified events, infrastructure findings, and evidence links (advisory only) |
| **Resources & Cost** (`资源与费用`) | `#resources` | Persisted RSS/disk resource samples (10 s default), budget consumption, and token/cost breakdowns (pre-win 4-player vs. whole-session incl. Observer) |
| **Paper Figures** (`论文图表`) | `#figures` | Interactive playback of `arXiv:2610.22319v1` Figs. 1, 3, 4, 5, 6, 8, 12, 13, 14 + **Multi-Dimension 3D World Map** |
| **Live First-Person Viewer** (`实时第一视角`) | `#live` | Optional `prismarine-viewer` cards (**OFF by default**; populated only when `runtime.viewer_ports` is opted in) |

---

## Paper Figures & Multi-Dimension 3D World Map (`#figures`)

Backed by `GET /api/figures?run=<run>` (`30.0 s` server cache TTL) and
`GET /api/world-image?run=<run>&dimension=<overworld|nether|end>&style=<mesh|lod|top|iso>`:

- **Fig. 3 Full-Run Timeline:** Per-player lanes (programs, server chat,
  advancements, deaths), dimension bands, `world_stopped` / server-restart and
  runtime-reset markers, all key milestones including `"Last crystal"` and
  `"Dragon defeated"`, and true **30-minute histogram bins** even on runs
  exceeding 24 hours.
- **Figs. 1 & 4 Thirteen Milestones:** Pre-win cutoff applied before timeline
  array truncation (`MAX_SERIES=4000`), with accurate Vanilla 1.20.4 detection:
  `stone_tools` (`[Getting an Upgrade]`), `iron_tools` (`[Isn't It Iron Pick]`
  + crafted/used stats), `ender_pearls` before `blaze_rods`, and `ten_crystals`
  requiring main-island chunk coverage (`-64..64`) + observed crystal drop (no
  false zero on End obsidian-platform arrival).
- **Fig. 12 End Crystals & Dragon HP:** Unwraps nested `program_log` payloads
  and parses both structured JSON and natural log lines (`metadata[9]=...`,
  `Dragon HP is .../200`, `crystals remaining: ...`) alongside `DIM1/entities`
  world scans. Clearly labels player-observed readings vs. server entity scans.
- **Fig. 13 Chat Behaviors & Death Causes:** Five multi-label chat categories
  (including 2D `(x, z)` and `x=..., z=...` coordinates) and six Vanilla 1.20.4
  death groups (`Monsters`, `The dragon`, `Drowning`, `Falls and the void`,
  `Lava and fire`, `Other`). `The dragon` maps strictly to `dragon` and
  `dragon_breath` (`dragon's breath` and `Ender Dragon`), keeping Warden
  `sonic_boom` and Blaze/Ghast `fireballed` under `Monsters`.
- **Multi-Dimension 3D World Map:** Server-side read-only Anvil voxel mesh
  renderer (`world_render.py` + `world_mesh.py`) with an interactive
  **Overworld (`region/`) / Nether (`DIM-1/region/`) / The End
  (`DIM1/region/`)** dimension switcher. Uses 16-bit block palettes
  (`array('H')` for >255 block types), per-pixel z-buffer, and atomic writes
  cached under `<run_dir>/renders/` (never writing to Supervisor-owned
  `<run_dir>/reports/`). Player markers resolve configured player IDs from
  `manifest.json` / ledger (supporting custom names such as `janesick`,
  `gyldenia`, etc.).
- **Honest boundaries:** Fig. 7's dedicated 2D stronghold triangulation map is
  not plotted as a standalone panel; behavior classification uses deterministic
  regexes because the paper did not publish its classifier code; `in_game_days`
  is read from `level.dat`.

---

## Live First-Person Viewer (Opt-In, OFF by Default)

For security hardening and alignment with `arXiv:2610.22319v1`'s text-only
protocol, `prismarine-viewer` is **disabled by default** across all checked-in
paper configs (`viewer_ports: {}`), `infra/compose.paper.yaml`
(`WORKER_VIEWER_PORT=0`), and `scripts/prepare_deployment.py` (`enable_viewer=False`).
Use the server-side **3D World Map** for safe visual monitoring.

To opt in for local debugging only:

1. Generate the deployment with `--enable-viewer` (`setup.sh --enable-viewer`
   or `prepare_deployment.py --enable-viewer`). This exposes untrusted
   worker-served HTTP viewer ports on loopback (`127.0.0.1`) via a dedicated
   `viewer` network (while keeping `identity1..N` off `control`).
2. Forward the dashboard and viewer ports over SSH when accessing remotely:
   ```bash
   ssh -N -L 8899:127.0.0.1:8899 -L 3105:127.0.0.1:3105 <user>@<host>
   ```
3. Open `#live` in the dashboard. Viewer frames are diagnostic only and never
   enter the evidence ledger or scoring.

---

## Operator Controls & UI Assets

- **Controls:** Sidebar control actions submit `POST /api/control` with
  `X-Control-Token` and same-origin verification into the durable SQLite
  control queue, returning a `control_id`. Pause freezes the experiment wall
  clock (`budget.py`). Exited runs are resumed via CLI (`mc-harness resume`).
- **UI Assets (Dashboard-only):** Decorative textures from *Pixel Perfection
  Legacy 13.21.3* (CC BY-SA 4.0) and pixel font *Cubic 11* (SIL OFL 1.1) are
  served locally under `/ui-assets/` and `/figure-assets/` and never enter the
  Minecraft runtime or evaluation evidence. See
  [`src/minecraft_harness/static/ui-assets/ATTRIBUTION.md`](../../src/minecraft_harness/static/ui-assets/ATTRIBUTION.md)
  and [`src/minecraft_harness/static/figure-assets/ATTRIBUTION.md`](../../src/minecraft_harness/static/figure-assets/ATTRIBUTION.md).
