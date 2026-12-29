#!/usr/bin/env python3
"""Render an exact-N-agent deployment without starting containers or a Supervisor.

Writes three inspectable artifacts from the checked-in templates:

* a hardened Compose file containing exactly N player services (Viewer OFF by
  default; ``identity1..N`` never join ``control``; ``control`` is ``internal: true``),
* a frozen-vetted experiment config using container runner mode,
* an owner-only (0600) .env carrying unique per-agent worker/bot tokens and a
  fresh random world seed by default.

Supports both Rootless Podman (``--engine podman`` + ``podman-wt-env``
``--slot <0-9>`` / ``.env.worktree``) and Docker (``--engine docker``).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from minecraft_harness.container_runtime import ContainerRuntimeError, resolve_container_engine  # noqa: E402
from minecraft_harness.deployment_generation import (  # noqa: E402
    MAX_AGENTS, DeploymentGenerationError, load_worktree_env, render_compose,
    render_config, render_env, render_yaml, resolve_mode, slot_base_port,
    validate_agent_count, validate_project, validate_slot, write_private,
    write_text,
)


def _default_project(agents: int, worktree_env: dict[str, str]) -> str:
    wt_project = (worktree_env.get("COMPOSE_PROJECT_NAME") or "").strip().lower()
    if wt_project:
        return wt_project
    return f"minecraft-paper-{agents}"


def _default_env_output(project: str) -> Path:
    user = os.environ.get("USER") or ""
    if user:
        user_root = Path(f"/ssd_data1/users/{user}")
        if user_root.is_dir() and os.access(user_root, os.W_OK):
            return user_root / "local-configs" / f"mc-harness.{project}.env"
    return ROOT / "infra" / f".env.{project}"


def _paths(args, project: str) -> tuple[Path, Path, Path]:
    compose = Path(args.compose_output) if args.compose_output else (
        ROOT / "infra" / f"compose.{project}.yaml")
    config = Path(args.config_output) if args.config_output else (
        ROOT / "configs" / f"{project}.yaml")
    environment = Path(args.env_output) if args.env_output else _default_env_output(project)
    return compose, config, environment


def _resolve_engine(requested: str, worktree_env: dict[str, str], slot: int | None) -> str:
    if requested in {"docker", "podman"}:
        return requested
    probe_env = dict(os.environ)
    if slot is not None and "SLOT_BASE_PORT" not in probe_env:
        probe_env["SLOT_BASE_PORT"] = str(slot_base_port(slot))
    probe_env.update(worktree_env)
    try:
        return resolve_container_engine({"runtime": {"container_runtime": "auto"}}, env=probe_env, cwd=ROOT).kind
    except ContainerRuntimeError:
        return "docker"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agents", required=True, type=int,
                        help=f"exact number of player agents (1-{MAX_AGENTS})")
    parser.add_argument("--project", default=None,
                        help="stack project name (default: COMPOSE_PROJECT_NAME from .env.worktree or minecraft-paper-<agents>)")
    parser.add_argument("--mode", choices=("auto", "paper", "strict"), default="auto",
                        help="auto uses paper-aligned for exactly four players, strict otherwise")
    parser.add_argument("--allow-paper-scale", action="store_true",
                        help="allow --mode paper for non-four player counts (capacity/perf test only)")
    parser.add_argument("--engine", choices=("auto", "podman", "docker"), default="auto",
                        help="container runtime target (default: auto)")
    parser.add_argument("--slot", type=int, default=None,
                        help="podman-wt-env slot (0-9) for deterministic per-(UID,slot) ports and /24 subnets")
    parser.add_argument("--worktree-env", default=str(ROOT / ".env.worktree"),
                        help="optional podman-wt-env file (default: ./.env.worktree if present)")
    parser.add_argument("--enable-viewer", action="store_true",
                        help="OPT-IN ONLY: expose untrusted worker prismarine-viewer HTTP ports on loopback (default: OFF)")
    parser.add_argument("--enable-replay", action="store_true",
                        help="OPT-IN ONLY: use minecraft-harness-server:1.20.4-replay (Fabric + ServerReplay) to passively record per-player .mcpr files (default: OFF)")
    parser.add_argument("--replay-max-file-size", default=None,
                        help="optional MC_REPLAY_MAX_FILE_SIZE override when --enable-replay is set (e.g. 512MB, 1GB; image default: 512MB)")
    parser.add_argument("--replay-max-duration", default=None,
                        help="optional MC_REPLAY_MAX_DURATION override when --enable-replay is set (e.g. 30m, 1h; image default: 1h)")
    parser.add_argument("--runner-mode", choices=("container", "process", "inprocess"),
                        default="container",
                        help="runtime.runner_mode written into the config (default: container)")
    parser.add_argument("--template-compose", default=str(ROOT / "infra" / "compose.paper.yaml"),
                        help="static four-player Compose template")
    parser.add_argument("--template-config",
                        default=str(ROOT / "configs" / "paper" / "minecraft-paper-runner-20261022.yaml"),
                        help="paper/container config template")
    parser.add_argument("--compose-output", default=None,
                        help="default: infra/compose.<project>.yaml")
    parser.add_argument("--config-output", default=None,
                        help="default: configs/<project>.yaml")
    parser.add_argument("--env-output", default=None,
                        help="default: /ssd_data1/users/$USER/local-configs/mc-harness.<project>.env (0600) if available, else infra/.env.<project>")
    parser.add_argument("--server-data", default=str(ROOT / "infra" / "server-data"),
                        help="shared Minecraft server data directory")
    parser.add_argument("--seed", type=int, default=None,
                        help="MC_SEED written to the environment file (default: fresh random 64-bit integer)")
    parser.add_argument("--physics-guard", choices=("0", "1"), default=None,
                        help="override PHYSICS_GUARD airbag toggle (default: 1)")
    parser.add_argument("--pathfinder-rejection-guard", choices=("0", "1"), default=None,
                        help="override PATHFINDER_REJECTION_GUARD airbag toggle (default: 1)")
    parser.add_argument("--soft-reset-enabled", choices=("0", "1"), default=None,
                        help="override SOFT_RESET_ENABLED airbag toggle (default: 1)")
    parser.add_argument("--attack-guard-mode", choices=("anti_kick", "off"), default=None,
                        help="override ATTACK_GUARD_MODE airbag toggle (default: anti_kick)")
    parser.add_argument("--wall-minutes", type=float, default=None,
                        help="optional budgets.wall_time_minutes override")
    parser.add_argument("--max-calls", type=int, default=None,
                        help="optional budgets.total_model_calls override")
    parser.add_argument("--max-cost", type=float, default=None,
                        help="optional budgets.max_cost_usd override")
    parser.add_argument("--api-key", default=None,
                        help="optional model API key value (prefer exporting the configured model.api_key_env instead of passing on argv)")
    parser.add_argument("--accept-eula", action="store_true",
                        help="write ACCEPT_EULA=true; only set after accepting the EULA")
    parser.add_argument("--force", action="store_true",
                        help="replace existing generated artifacts")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        agents = validate_agent_count(args.agents)
        slot = validate_slot(args.slot)
        worktree_env = load_worktree_env(args.worktree_env) if args.worktree_env else {}
        project = validate_project(args.project or _default_project(agents, worktree_env))
        mode = resolve_mode(agents, args.mode,
                            allow_paper_scale=args.allow_paper_scale)
        engine = _resolve_engine(args.engine, worktree_env, slot)

        wt_slot_base: int | None = None
        if slot is not None:
            wt_slot_base = slot_base_port(slot)
        elif (worktree_env.get("SLOT_BASE_PORT") or "").isdigit():
            wt_slot_base = int(worktree_env["SLOT_BASE_PORT"])
            # Derive slot index 0..9 from podman-wt-env's 100-port stride when available.
            slot = (wt_slot_base % 1000) // 100
        elif (os.environ.get("SLOT_BASE_PORT") or "").strip().isdigit():
            wt_slot_base = int(os.environ["SLOT_BASE_PORT"].strip())
            slot = (wt_slot_base % 1000) // 100

        bind_host = (worktree_env.get("BIND_HOST") or os.environ.get("BIND_HOST") or "127.0.0.1").strip() or "127.0.0.1"

        config_template = Path(args.template_config)
        compose_template = Path(args.template_compose)
        for label, path in (("compose template", compose_template),
                            ("config template", config_template)):
            if not path.is_file():
                raise DeploymentGenerationError(f"{label} does not exist: {path}")
        compose_path, config_path, env_path = _paths(args, project)
        targets = [compose_path, config_path, env_path]
        if len({p.resolve() for p in targets}) != len(targets):
            raise DeploymentGenerationError("compose, config and env outputs must be distinct")
        existing = [path for path in targets if path.exists()]
        if existing and not args.force:
            raise DeploymentGenerationError(
                "refusing to overwrite existing artifacts without --force: " +
                ", ".join(str(path) for path in existing))

        if args.enable_viewer:
            print(
                "WARNING: --enable-viewer exposes untrusted worker-served prismarine-viewer HTTP "
                "ports on loopback. Keep disabled unless actively debugging; the Dashboard 3D World Map "
                "renders saved worlds safely server-side without viewer ports.",
                file=sys.stderr,
            )

        server_data = Path(args.server_data).resolve()
        config_data = render_config(
            config_template, agents, project, mode,
            runner_mode=args.runner_mode,
            allow_paper_scale=args.allow_paper_scale,
            server_data_dir=server_data,
            config_path=config_path,
            seed=args.seed,
            wall_time_minutes=args.wall_minutes,
            total_model_calls=args.max_calls,
            max_cost_usd=args.max_cost,
            enable_viewer=args.enable_viewer,
            enable_replay=args.enable_replay,
            engine=engine,
            slot=slot,
            slot_base=wt_slot_base,
            bind_host=bind_host,
        )
        physics_guard = None if args.physics_guard is None else (args.physics_guard == "1")
        pathfinder_rejection_guard = (
            None if args.pathfinder_rejection_guard is None else (args.pathfinder_rejection_guard == "1")
        )
        soft_reset_enabled = None if args.soft_reset_enabled is None else (args.soft_reset_enabled == "1")

        compose_data = render_compose(
            compose_template, agents, project, mode,
            allow_paper_scale=args.allow_paper_scale,
            enable_viewer=args.enable_viewer,
            enable_replay=args.enable_replay,
            replay_max_file_size=args.replay_max_file_size,
            replay_max_duration=args.replay_max_duration,
            engine=engine,
            slot=slot,
            slot_base=wt_slot_base,
            bind_host=bind_host,
            physics_guard=physics_guard,
            pathfinder_rejection_guard=pathfinder_rejection_guard,
            soft_reset_enabled=soft_reset_enabled,
            attack_guard_mode=args.attack_guard_mode,
        )
        model_api_key_env = str(
            (config_data.get("model") or {}).get("api_key_env") or "DEEPSEEK_API_KEY"
        )
        environment_text = render_env(
            agents, project, server_data_dir=server_data, seed=args.seed,
            api_key=args.api_key or os.environ.get(model_api_key_env),
            api_key_env=model_api_key_env,
            accept_eula=args.accept_eula,
            engine=engine,
            slot=slot,
            slot_base=wt_slot_base,
            bind_host=bind_host,
            physics_guard=physics_guard,
            pathfinder_rejection_guard=pathfinder_rejection_guard,
            soft_reset_enabled=soft_reset_enabled,
            attack_guard_mode=args.attack_guard_mode,
        )
        config_text = render_yaml(config_data)
        compose_text = render_yaml(compose_data)

        write_text(compose_path, compose_text)
        write_text(config_path, config_text)
        write_private(env_path, environment_text)
    except (DeploymentGenerationError, ValueError, OSError) as exc:
        print(f"prepare_deployment: {exc}", file=sys.stderr)
        return 2

    observer = (config_data.get("observer") or {}).get("mode") == "llm"
    runners = agents + (1 if observer else 0)
    print(f"agents={agents} mode={mode} project={project} engine={engine} "
          f"viewer={'on' if args.enable_viewer else 'off'} "
          f"replay={'on' if args.enable_replay else 'off'} "
          f"runner_mode={config_data['runtime']['runner_mode']}")
    print(f"runner containers per run: {runners}"
          f" ({agents} player + {'1 Observer' if observer else 'rules Observer'})")
    print(f"compose: {compose_path}")
    print(f"config:  {config_path}")
    print(f"env:     {env_path} (mode 0600)")
    print()
    print("start only when the previous stack is stopped and the EULA is accepted:")
    if engine == "podman":
        print(f"  mc-harness stack up --engine podman --project {project} --compose {compose_path} --env-file {env_path}")
    else:
        print(f"  docker compose -p {project} -f {compose_path} --env-file {env_path} up -d")
    print("then run the supervisor (with a fresh run directory):")
    print(f"  CONTAINER_ENGINE={engine} PAPER_ENV_FILE={env_path} PAPER_CONFIG={config_path} "
          f"PAPER_COMPOSE_FILE={compose_path} PAPER_RUN_DIR=<run-dir> ./run-paper.sh --prepare")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
