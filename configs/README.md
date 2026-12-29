# Experiment Configurations (`configs/`)

Checked-in YAML configs are grouped by purpose:

| Directory | Count | Purpose |
| --- | --- | --- |
| [`paper/`](paper/) | 7 | Primary 4-player `paper_aligned` experiment templates (Codex, DSH, DeepSeek/Pi, inprocess/process) |
| [`smoke/`](smoke/) | 4 | Offline zero-cost, synthetic-game paid-API, and short real-Minecraft smoke checks |
| [`strict/`](strict/) | 2 | Non-paper `strict` lifecycle examples and 24 h long-run templates |
| [`legacy/`](legacy/) | 3 | Archived October 2026 in-process paper-alignment experiment snapshots |

## Relative Path Convention

`src/minecraft_harness/config.py:load_config()` resolves `server.world_dir` and
`server.log_path` relative to the config file's parent directory (`path.parent`).

- Configs inside `configs/<subdir>/*.yaml` use `../../infra/server-data/world`
  and `../../infra/server-data/logs/latest.log`.
- Generated deployments written directly under `configs/<project>.yaml` by
  `scripts/prepare_deployment.py` continue to compute exact relative paths via
  `os.path.relpath()`.

See the full table of all 16 checked-in configs in [`README.md`](../README.md#checked-in-experiment-configs).
