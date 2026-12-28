"""Generate an exact-N-agent real Minecraft deployment from checked-in templates.

The checked-in paper Compose file and paper configuration describe four player
agents plus the independent Observer runner.  This module clones the single
agent block for any configured count from 1 through 16 instead of maintaining a
growing static file.  It never starts containers or a Supervisor; it only
renders inspectable Compose, experiment-config and token-environment artifacts.

Hardened defaults (arXiv:2610.22319v1 & Rootless Podman 3.4.4 compatible):
- ``enable_viewer=False`` by default: ``identity1..N`` NEVER join ``control``
  and expose zero host ports; ``WORKER_VIEWER_PORT=0``; ``viewer_ports: {}``.
- ``control`` is ``internal: true`` (zero container internet egress). On Podman,
  ``rootlessport`` publishes loopback bot ports directly on ``bot1..N`` while
  ``worker-host.js`` runs daemonless on the host over per-agent ``0700`` Unix
  sockets; on Docker, ``rpc-relay`` (N<=4) or the ``rpc`` bridge (N>4) exposes
  only the loopback bot ports while keeping ``launcher1..N`` egress-free.
- Static IPs use ``.10`` (server / identity) and ``.11`` (worker) so both
  Docker and Podman 3.4.4 CNI accept them identically.
- Optional ``podman-wt-env`` slot support (``slot`` 0..9 / ``.env.worktree``)
  allocates per-(UID, slot) non-overlapping ``/24`` subnets and deterministic
  ports ``SLOT_BASE_PORT + 10 + i`` (bots) and ``SLOT_BASE_PORT + 40 + i``
  (opt-in viewer).
"""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any, Mapping

import yaml

from .config import validate_config

MAX_AGENTS = 16
BOT_PORT_BASE = 3100
WORKER_SANDBOX_RUNTIME = "runsc"
WORKER_SANDBOX_IMAGE = "minecraft-harness-worker:research"
REPLAY_SERVER_IMAGE = "minecraft-harness-server:1.20.4-replay"
REPLAY_JAVA_XMX = "4G"
_REPLAY_FILE_SIZE_RE = re.compile(r"[0-9]+(?:B|KB|MB|GB)")
_REPLAY_DURATION_RE = re.compile(r"[0-9]+(?:s|m|h)")
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_STATIC_IDENTITY_HOST = 10
_STATIC_WORKER_HOST = 11
_STATIC_SERVER_HOST = 10

# Configurable Mineflayer stability airbags (default ON / anti_kick for long-run
# resilience; overridable to 0 / off for strict published-Mineflayer ablations).
DEFAULT_AIRBAG_ENV = {
    "PHYSICS_GUARD": "1",
    "PATHFINDER_REJECTION_GUARD": "1",
    "SOFT_RESET_ENABLED": "1",
    "ATTACK_GUARD_MODE": "anti_kick",
}
VALID_ATTACK_GUARD_MODES = frozenset({"anti_kick", "off"})

# Legacy static subnets used when --slot is not specified.
_STATIC_WORKER_SUBNETS = {
    1: "172.24.0.0/16",
    2: "172.25.0.0/16",
    3: "172.26.0.0/16",
    4: "172.29.0.0/16",
}


class DeploymentGenerationError(ValueError):
    """A requested deployment cannot be rendered safely."""


def validate_agent_count(agents: int) -> int:
    if type(agents) is not int or not 1 <= agents <= MAX_AGENTS:
        raise DeploymentGenerationError(
            f"agents must be an integer from 1 to {MAX_AGENTS}")
    return agents


def validate_project(project: str) -> str:
    if not isinstance(project, str) or not PROJECT_RE.fullmatch(project):
        raise DeploymentGenerationError(
            "project must be lowercase letters, digits, underscores or hyphens, "
            "start with a letter or digit, and be at most 63 characters")
    return project


def validate_slot(slot: int | None) -> int | None:
    if slot is None:
        return None
    if type(slot) is not int or not 0 <= slot <= 9:
        raise DeploymentGenerationError("slot must be an integer from 0 to 9")
    return slot


def slot_base_port(slot: int, uid: int | None = None) -> int:
    """Compute the exact ``podman-wt-env`` 100-port block start for ``(uid, slot)``."""
    validate_slot(slot)
    resolved_uid = os.getuid() if uid is None else int(uid)
    uid_offset = (resolved_uid - 1000) if 1000 <= resolved_uid <= 1034 else (resolved_uid % 35)
    return 30000 + uid_offset * 1000 + slot * 100


def load_worktree_env(path: str | Path) -> dict[str, str]:
    """Read a ``podman-wt-env`` ``.env.worktree`` file without shell execution."""
    target = Path(path)
    if not target.is_file():
        return {}
    result: dict[str, str] = {}
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            result[key] = value.strip()
    return result


def resolve_mode(agents: int, mode: str = "auto", *,
                 allow_paper_scale: bool = False) -> str:
    validate_agent_count(agents)
    if mode not in {"auto", "paper", "strict"}:
        raise DeploymentGenerationError("mode must be auto, paper or strict")
    if mode == "auto":
        return "paper" if agents == 4 else "strict"
    if mode == "paper" and agents != 4 and not allow_paper_scale:
        raise DeploymentGenerationError(
            "paper-aligned mode is a four-player protocol; pass "
            "--allow-paper-scale for a capacity/performance test, or use "
            "--mode strict/auto")
    return mode


def agent_ids(agents: int) -> list[str]:
    validate_agent_count(agents)
    return [f"player{i}" for i in range(1, agents + 1)]


def bot_port(index: int, *, slot_base: int | None = None) -> int:
    if slot_base is not None:
        return int(slot_base) + 10 + index
    return BOT_PORT_BASE + index


def viewer_port(index: int, agents: int, *, slot_base: int | None = None) -> int:
    if slot_base is not None:
        return int(slot_base) + 40 + index
    return BOT_PORT_BASE + agents + index


def _slot_subnet(offset: int, *, slot: int, uid: int | None = None) -> str:
    validate_slot(slot)
    resolved_uid = os.getuid() if uid is None else int(uid)
    second_octet = 100 + ((resolved_uid - 1000) % 150)
    third_octet = slot * 20 + offset
    if not 0 <= third_octet <= 254:
        raise DeploymentGenerationError("slot subnet octet out of IPv4 range")
    return f"10.{second_octet}.{third_octet}.0/24"


def world_subnet(*, slot: int | None = None, uid: int | None = None) -> str:
    if slot is not None:
        return _slot_subnet(0, slot=slot, uid=uid)
    return "172.27.0.0/16"


def control_subnet(*, slot: int | None = None, uid: int | None = None) -> str:
    if slot is not None:
        return _slot_subnet(1, slot=slot, uid=uid)
    return "172.28.0.0/16"


def worker_subnet(index: int, *, slot: int | None = None, uid: int | None = None) -> str:
    validate_agent_count(index)
    if slot is not None:
        return _slot_subnet(1 + index, slot=slot, uid=uid)
    if index in _STATIC_WORKER_SUBNETS:
        return _STATIC_WORKER_SUBNETS[index]
    return f"172.31.{index - 5}.0/24"


def _ip(subnet: str, host: int) -> str:
    prefix = subnet.split("/", 1)[0]
    parts = prefix.split(".")
    parts[-1] = str(host)
    return ".".join(parts)


def random_world_seed() -> int:
    """Return a fresh random signed 64-bit world seed (arXiv:2610.22319v1 §2)."""
    return secrets.randbits(64) - 2 ** 63


def _airbag_compose_env(
    *,
    physics_guard: bool | None = None,
    pathfinder_rejection_guard: bool | None = None,
    soft_reset_enabled: bool | None = None,
    attack_guard_mode: str | None = None,
) -> dict[str, str]:
    if attack_guard_mode is not None and attack_guard_mode not in VALID_ATTACK_GUARD_MODES:
        raise DeploymentGenerationError(
            "attack_guard_mode must be 'anti_kick' or 'off'")
    for label, value in (
        ("physics_guard", physics_guard),
        ("pathfinder_rejection_guard", pathfinder_rejection_guard),
        ("soft_reset_enabled", soft_reset_enabled),
    ):
        if value is not None and type(value) is not bool:
            raise DeploymentGenerationError(f"{label} must be a boolean or None")
    return {
        "PHYSICS_GUARD": ("1" if physics_guard else "0") if physics_guard is not None else "${PHYSICS_GUARD:-1}",
        "PATHFINDER_REJECTION_GUARD": ("1" if pathfinder_rejection_guard else "0") if pathfinder_rejection_guard is not None else "${PATHFINDER_REJECTION_GUARD:-1}",
        "SOFT_RESET_ENABLED": ("1" if soft_reset_enabled else "0") if soft_reset_enabled is not None else "${SOFT_RESET_ENABLED:-1}",
        "ATTACK_GUARD_MODE": attack_guard_mode if attack_guard_mode is not None else "${ATTACK_GUARD_MODE:-anti_kick}",
    }


def _airbag_literal_env(
    *,
    physics_guard: bool | None = None,
    pathfinder_rejection_guard: bool | None = None,
    soft_reset_enabled: bool | None = None,
    attack_guard_mode: str | None = None,
) -> dict[str, str]:
    if attack_guard_mode is not None and attack_guard_mode not in VALID_ATTACK_GUARD_MODES:
        raise DeploymentGenerationError(
            "attack_guard_mode must be 'anti_kick' or 'off'")
    for label, value in (
        ("physics_guard", physics_guard),
        ("pathfinder_rejection_guard", pathfinder_rejection_guard),
        ("soft_reset_enabled", soft_reset_enabled),
    ):
        if value is not None and type(value) is not bool:
            raise DeploymentGenerationError(f"{label} must be a boolean or None")
    return {
        "PHYSICS_GUARD": DEFAULT_AIRBAG_ENV["PHYSICS_GUARD"] if physics_guard is None else ("1" if physics_guard else "0"),
        "PATHFINDER_REJECTION_GUARD": DEFAULT_AIRBAG_ENV["PATHFINDER_REJECTION_GUARD"] if pathfinder_rejection_guard is None else ("1" if pathfinder_rejection_guard else "0"),
        "SOFT_RESET_ENABLED": DEFAULT_AIRBAG_ENV["SOFT_RESET_ENABLED"] if soft_reset_enabled is None else ("1" if soft_reset_enabled else "0"),
        "ATTACK_GUARD_MODE": DEFAULT_AIRBAG_ENV["ATTACK_GUARD_MODE"] if attack_guard_mode is None else attack_guard_mode,
    }


def _load_yaml(value: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(value, dict):
        return copy.deepcopy(value)
    path = Path(value)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise DeploymentGenerationError(f"template is not a YAML object: {path}")
    return data


def _required_service(services: dict[str, Any], name: str) -> dict[str, Any]:
    service = services.get(name)
    if not isinstance(service, dict):
        raise DeploymentGenerationError(f"compose template has no {name} service")
    return service


def _environment(service: dict[str, Any]) -> dict[str, str]:
    environment = service.get("environment")
    if not isinstance(environment, dict):
        raise DeploymentGenerationError("compose template service has no environment object")
    return environment


def _worker_network(
    project: str,
    index: int,
    template: dict[str, Any],
    *,
    engine: str = "docker",
    slot: int | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    source = template.get("networks", {}).get("worker1")
    if not isinstance(source, dict):
        raise DeploymentGenerationError("compose template has no worker1 network")
    network = copy.deepcopy(source)
    network["internal"] = True
    network["name"] = f"{project}_worker{index}"
    if engine == "podman":
        network.pop("driver_opts", None)
    ipam = network.setdefault("ipam", {})
    ipam["config"] = [{"subnet": worker_subnet(index, slot=slot, uid=uid)}]
    return network


def _required_network(template: dict[str, Any], name: str) -> dict[str, Any]:
    network = template.get("networks", {}).get(name)
    if not isinstance(network, dict):
        raise DeploymentGenerationError(f"compose template has no {name} network")
    return copy.deepcopy(network)


def _bot_mode_environment(environment: dict[str, str], mode: str) -> None:
    if mode == "paper":
        environment["LIFECYCLE"] = "paper_aligned"
        environment["LEFTOVER_POLICY"] = "allow"
        environment["CHAT_DELIVERY"] = "program_output"
        environment["PAPER_SINGLE_PROGRAM"] = "true"
        return
    environment["LIFECYCLE"] = "strict"
    environment["LEFTOVER_POLICY"] = "reset"
    environment["CHAT_DELIVERY"] = "events"
    environment["PAPER_SINGLE_PROGRAM"] = "false"
    environment["MAX_TIMEOUT_MS"] = "600000"


def _strip_podman_incompatible(service: dict[str, Any]) -> None:
    logging_cfg = service.get("logging")
    if isinstance(logging_cfg, dict) and logging_cfg.get("driver") == "local":
        service.pop("logging", None)


def render_compose(
    template: dict[str, Any] | str | Path,
    agents: int,
    project: str = "minecraft-paper",
    mode: str = "auto",
    *,
    allow_paper_scale: bool = False,
    enable_viewer: bool = False,
    enable_replay: bool = False,
    replay_max_file_size: str | None = None,
    replay_max_duration: str | None = None,
    engine: str = "docker",
    slot: int | None = None,
    slot_base: int | None = None,
    uid: int | None = None,
    bind_host: str = "127.0.0.1",
    physics_guard: bool | None = None,
    pathfinder_rejection_guard: bool | None = None,
    soft_reset_enabled: bool | None = None,
    attack_guard_mode: str | None = None,
) -> dict[str, Any]:
    """Return a hardened Compose document for ``agents`` players.

    Security invariants:
    - ``enable_viewer=False`` by default (zero viewer proxy env/ports on
      ``identityN``; ``WORKER_VIEWER_PORT=0``).
    - ``identity1..N`` NEVER join ``control``.
    - ``control`` is always ``internal: true`` (zero container internet egress).
    - Static IPs use ``.10``/``.11`` for Docker + Podman CNI compatibility.
    - ``engine='podman'`` emits daemonless Podman-native Compose (omits root
      Docker-socket ``launcher`` containers, Docker-only ``driver_opts``, and
      ``logging: driver: local``; adds ``x-podman: {in_pod: false}``).
    """
    validate_agent_count(agents)
    validate_project(project)
    validate_slot(slot)
    if type(enable_replay) is not bool:
        raise DeploymentGenerationError("enable_replay must be a boolean")
    if replay_max_file_size is not None and not (
        isinstance(replay_max_file_size, str) and _REPLAY_FILE_SIZE_RE.fullmatch(replay_max_file_size)
    ):
        raise DeploymentGenerationError(
            "replay_max_file_size must match ^[0-9]+(B|KB|MB|GB)$"
        )
    if replay_max_duration is not None and not (
        isinstance(replay_max_duration, str) and _REPLAY_DURATION_RE.fullmatch(replay_max_duration)
    ):
        raise DeploymentGenerationError(
            "replay_max_duration must match ^[0-9]+(s|m|h)$"
        )
    if engine not in {"docker", "podman"}:
        raise DeploymentGenerationError("engine must be 'docker' or 'podman'")
    mode = resolve_mode(agents, mode, allow_paper_scale=allow_paper_scale)
    airbag_env = _airbag_compose_env(
        physics_guard=physics_guard,
        pathfinder_rejection_guard=pathfinder_rejection_guard,
        soft_reset_enabled=soft_reset_enabled,
        attack_guard_mode=attack_guard_mode,
    )
    resolved_slot_base = slot_base
    if resolved_slot_base is None and slot is not None:
        resolved_slot_base = slot_base_port(slot, uid=uid)

    source = _load_yaml(template)
    services = source.get("services")
    if not isinstance(services, dict):
        raise DeploymentGenerationError("compose template has no services object")
    server = _required_service(services, "server")
    identity_source = _required_service(services, "identity1")
    launcher_source = _required_service(services, "launcher1")
    bot_source = _required_service(services, "bot1")
    relay_source = services.get("rpc-relay") if isinstance(services.get("rpc-relay"), dict) else None

    rendered: dict[str, Any] = {"name": project, "services": {}, "networks": {}}
    if engine == "podman":
        rendered["x-podman"] = {"in_pod": False}

    w_subnet = world_subnet(slot=slot, uid=uid)
    c_subnet = control_subnet(slot=slot, uid=uid)
    server_ip = _ip(w_subnet, _STATIC_SERVER_HOST)

    rendered_server = copy.deepcopy(server)
    _strip_podman_incompatible(rendered_server)
    rendered_server["container_name"] = f"{project}-server"
    server_env = _environment(rendered_server)
    server_env["MAX_PLAYERS"] = str(agents)
    if enable_replay:
        rendered_server["image"] = REPLAY_SERVER_IMAGE
        server_env["JAVA_XMX"] = REPLAY_JAVA_XMX
        if replay_max_file_size is not None:
            server_env["MC_REPLAY_MAX_FILE_SIZE"] = replay_max_file_size
        if replay_max_duration is not None:
            server_env["MC_REPLAY_MAX_DURATION"] = replay_max_duration
    rendered_server["networks"] = {"world": {"ipv4_address": server_ip}}
    rendered_server["restart"] = "no"
    rendered["services"]["server"] = rendered_server

    world_net = _required_network(source, "world")
    world_net["internal"] = True
    world_net.setdefault("ipam", {})["config"] = [{"subnet": w_subnet}]
    rendered["networks"]["world"] = world_net

    control_net = _required_network(source, "control")
    control_net["internal"] = True
    control_net.setdefault("ipam", {})["config"] = [{"subnet": c_subnet}]
    rendered["networks"]["control"] = control_net

    if engine == "docker":
        rendered["networks"]["rpc"] = {}
    if enable_viewer:
        rendered["networks"]["viewer"] = {}

    use_docker_relay = engine == "docker" and agents <= 4
    podman_launchers: dict[str, Any] = {}

    for index in range(1, agents + 1):
        player = f"player{index}"
        subnet = worker_subnet(index, slot=slot, uid=uid)
        identity_ip = _ip(subnet, _STATIC_IDENTITY_HOST)
        worker_ip = _ip(subnet, _STATIC_WORKER_HOST)
        b_port = bot_port(index, slot_base=resolved_slot_base)
        v_port = viewer_port(index, agents, slot_base=resolved_slot_base) if enable_viewer else 0
        token = f"${{WORKER{index}_TOKEN:?Set unique WORKER{index}_TOKEN}}"

        # identityN: ONLY workerN + world (NEVER control!).
        identity = copy.deepcopy(identity_source)
        _strip_podman_incompatible(identity)
        identity.pop("container_name", None)
        identity.pop("ports", None)
        identity_environment = _environment(identity)
        identity_environment["ALLOWED_USERNAME"] = player
        identity_environment.pop("VIEWER_PROXY_PORT", None)
        identity_environment.pop("VIEWER_TARGET", None)
        identity_networks: dict[str, Any] = {
            f"worker{index}": {"ipv4_address": identity_ip},
            "world": {},
        }
        if enable_viewer:
            identity_environment["VIEWER_PROXY_PORT"] = str(v_port)
            identity_environment["VIEWER_TARGET"] = worker_ip
            identity_networks["viewer"] = {}
            identity["ports"] = [f"{bind_host}:{v_port}:{v_port}"]
        identity["networks"] = identity_networks
        identity["depends_on"] = ["server"]
        identity["restart"] = "unless-stopped"
        rendered["services"][f"identity{index}"] = identity

        if engine == "docker":
            launcher = copy.deepcopy(launcher_source)
            _strip_podman_incompatible(launcher)
            launcher.pop("container_name", None)
            launcher_environment = _environment(launcher)
            launcher_environment["WORKER_AGENT_ID"] = player
            launcher_environment["WORKER_HOST_TOKEN"] = token
            launcher_environment["WORKER_HOST_ID"] = (
                f"${{HARNESS_PROJECT:-{project}}}-{player}")
            launcher_environment["WORKER_SANDBOX_IMAGE"] = (
                f"${{WORKER_SANDBOX_IMAGE:-{WORKER_SANDBOX_IMAGE}}}")
            launcher_environment["WORKER_NETWORK"] = f"{project}_worker{index}"
            launcher_environment["WORKER_MC_HOST"] = identity_ip
            launcher_environment["WORKER_VIEWER_PORT"] = str(v_port)
            launcher_environment["WORKER_IP"] = worker_ip
            launcher_environment.update(airbag_env)
            launcher["networks"] = ["control"]
            launcher["depends_on"] = [f"identity{index}"]
            launcher["restart"] = "unless-stopped"
            rendered["services"][f"launcher{index}"] = launcher
        else:
            # Daemonless Podman runs worker-host.js on the host via podman_stack.py
            # over a per-agent 0700 unix:// socket (zero root container / docker.sock).
            podman_launchers[f"launcher{index}"] = {
                "environment": {
                    "WORKER_AGENT_ID": player,
                    "WORKER_HOST_TOKEN": token,
                    "WORKER_HOST_ID": f"${{HARNESS_PROJECT:-{project}}}-{player}",
                    "WORKER_SANDBOX_IMAGE": f"${{WORKER_SANDBOX_IMAGE:-{WORKER_SANDBOX_IMAGE}}}",
                    "WORKER_SANDBOX_RUNTIME": f"${{WORKER_SANDBOX_RUNTIME:-{WORKER_SANDBOX_RUNTIME}}}",
                    "WORKER_NETWORK": f"{project}_worker{index}",
                    "WORKER_MC_HOST": identity_ip,
                    "WORKER_IDENTITY_PROXY": "true",
                    "WORKER_VIEWER_PORT": str(v_port),
                    "WORKER_MAX_MEMORY": "4g",
                    "WORKER_IP": worker_ip,
                    **airbag_env,
                }
            }

        bot = copy.deepcopy(bot_source)
        _strip_podman_incompatible(bot)
        bot.pop("container_name", None)
        bot.pop("ports", None)
        bot_environment = _environment(bot)
        bot_environment["ALLOWED_AGENT_ID"] = player
        bot_environment["ALLOWED_USERNAME"] = player
        bot_environment["TOKEN"] = (
            f"${{BOT{index}_ADMIN_TOKEN:?Set BOT{index}_ADMIN_TOKEN}}")
        bot_environment["AGENT_TOKENS_JSON"] = (
            f"${{BOT{index}_AGENT_TOKENS_JSON:-}}")
        if engine == "podman":
            endpoint = "unix:///run/mc-launcher/worker.sock"
            bot["ports"] = [f"{bind_host}:{b_port}:3001"]
            bot["networks"] = ["control"]
            bot["depends_on"] = [f"identity{index}"]
        elif use_docker_relay:
            endpoint = f"tcp://launcher{index}:3901"
            bot["networks"] = ["control"]
            bot["depends_on"] = [f"launcher{index}"]
        else:
            # N > 4 on Docker: rpc-relay.js has fixed routes for bot1..4, so bots
            # publish loopback ports via the dedicated rpc bridge while control
            # stays internal: true (keeping root launchers 100% egress-free).
            endpoint = f"tcp://launcher{index}:3901"
            bot["ports"] = [f"{bind_host}:{b_port}:3001"]
            bot["networks"] = ["control", "rpc"]
            bot["depends_on"] = [f"launcher{index}"]
        bot_environment["WORKER_ENDPOINTS_JSON"] = json.dumps(
            {player: {"endpoint": endpoint, "token": f"${{WORKER{index}_TOKEN}}"}},
            separators=(",", ":"))
        _bot_mode_environment(bot_environment, mode)
        bot_environment.update(airbag_env)
        bot["restart"] = "unless-stopped"
        rendered["services"][f"bot{index}"] = bot

        rendered["networks"][f"worker{index}"] = _worker_network(
            project, index, source, engine=engine, slot=slot, uid=uid
        )

    if use_docker_relay:
        relay = copy.deepcopy(relay_source) if relay_source is not None else {
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "pids_limit": 64,
            "mem_limit": "128m",
            "cpus": 0.5,
            "init": True,
            "image": "${RPC_RELAY_IMAGE:-minecraft-harness-rpc-relay:local}",
            "tmpfs": ["/tmp:rw,nosuid,nodev,size=32m"],
            "environment": {
                "RELAY_MAX_CONNECTIONS": "128",
                "RELAY_IDLE_TIMEOUT_MS": "90000",
                "RELAY_CONNECT_TIMEOUT_MS": "5000",
            },
        }
        _strip_podman_incompatible(relay)
        relay.pop("container_name", None)
        relay_env = _environment(relay)
        relay_env["RELAY_ENABLED_AGENTS"] = ",".join(f"bot{i}" for i in range(1, agents + 1))
        relay["ports"] = [
            f"{bind_host}:{bot_port(i, slot_base=resolved_slot_base)}:{3000 + i}"
            for i in range(1, agents + 1)
        ]
        relay["networks"] = ["rpc", "control"]
        relay["depends_on"] = [f"bot{i}" for i in range(1, agents + 1)]
        relay["restart"] = "unless-stopped"
        rendered["services"]["rpc-relay"] = relay

    if podman_launchers:
        rendered["x-mc-launchers"] = podman_launchers

    return rendered


def render_config(
    template: dict[str, Any] | str | Path,
    agents: int,
    project: str = "minecraft-paper",
    mode: str = "auto",
    *,
    runner_mode: str = "container",
    allow_paper_scale: bool = False,
    server_data_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    seed: int | None = None,
    wall_time_minutes: float | None = None,
    total_model_calls: int | None = None,
    max_cost_usd: float | None = None,
    enable_viewer: bool = False,
    enable_replay: bool = False,
    engine: str = "auto",
    slot: int | None = None,
    slot_base: int | None = None,
    uid: int | None = None,
    bind_host: str = "127.0.0.1",
    physics_guard: bool | None = None,
    pathfinder_rejection_guard: bool | None = None,
    soft_reset_enabled: bool | None = None,
    attack_guard_mode: str | None = None,
) -> dict[str, Any]:
    """Return a validated config for the same exact-N deployment."""
    validate_agent_count(agents)
    validate_project(project)
    validate_slot(slot)
    if engine not in {"auto", "docker", "podman"}:
        raise DeploymentGenerationError("engine must be auto, docker or podman")
    mode = resolve_mode(agents, mode, allow_paper_scale=allow_paper_scale)
    if runner_mode not in {"container", "process", "inprocess"}:
        raise DeploymentGenerationError(
            "runner_mode must be container, process or inprocess")
    resolved_slot_base = slot_base
    if resolved_slot_base is None and slot is not None:
        resolved_slot_base = slot_base_port(slot, uid=uid)

    data = _load_yaml(template)
    identifiers = agent_ids(agents)
    data.setdefault("experiment", {})["name"] = project
    data["experiment"]["profile"] = "paper_aligned" if mode == "paper" else "strict"
    data["experiment"]["paper_scale_override"] = bool(mode == "paper" and agents != 4)
    if seed is not None:
        data["experiment"]["seed"] = seed
    data.setdefault("agents", {}).update(count=agents, ids=identifiers)
    runtime = data.setdefault("runtime", {})
    runtime["lifecycle"] = "paper_aligned" if mode == "paper" else "strict"
    runtime["runner_mode"] = runner_mode
    runtime["container_runtime"] = engine
    if engine == "podman" and runtime.get("runner_container_network") == "bridge":
        runtime["runner_container_network"] = "podman"
    runtime["urls"] = {
        player: f"http://{bind_host}:{bot_port(index, slot_base=resolved_slot_base)}"
        for index, player in enumerate(identifiers, 1)
    }
    runtime["token_envs"] = {
        player: f"BOT{index}_ADMIN_TOKEN"
        for index, player in enumerate(identifiers, 1)
    }
    runtime["viewer_ports"] = (
        {player: viewer_port(index, agents, slot_base=resolved_slot_base)
         for index, player in enumerate(identifiers, 1)}
        if enable_viewer else {}
    )
    collaboration = data.setdefault("collaboration", {})
    if mode == "paper":
        runtime["leftover_policy"] = "allow"
        collaboration["chat_delivery"] = "program_output"
        data["agents"].update(paper_single_program=True,
                              paper_tight_interface=True,
                              paper_cli_output=True,
                              paper_shell_cli=True)
    else:
        runtime["leftover_policy"] = "reset"
        collaboration["chat_delivery"] = "events"
        data["agents"].update(paper_single_program=False,
                              paper_tight_interface=False,
                              paper_cli_output=False,
                              paper_shell_cli=False)
        runtime["program_timeout_max_s"] = min(
            runtime.get("program_timeout_max_s", 600), 600)
    server = data.setdefault("server", {})
    server["managed_container"] = f"{project}-server"
    if type(enable_replay) is not bool:
        raise DeploymentGenerationError("enable_replay must be a boolean")
    if enable_replay:
        server["replay_recording"] = True
    if server_data_dir is not None:
        root = Path(server_data_dir).resolve()
        base = Path(config_path).resolve().parent if config_path is not None else Path.cwd()
        try:
            relative = os.path.relpath(root, base)
        except ValueError:
            relative = str(root)
        server["world_dir"] = str(Path(relative) / "world")
        server["log_path"] = str(Path(relative) / "logs" / "latest.log")
    budgets = data.setdefault("budgets", {})
    if wall_time_minutes is not None:
        budgets["wall_time_minutes"] = wall_time_minutes
    if total_model_calls is not None:
        budgets["total_model_calls"] = total_model_calls
    if max_cost_usd is not None:
        budgets["max_cost_usd"] = max_cost_usd
    return validate_config(data)


def render_env(
    agents: int,
    project: str = "minecraft-paper",
    *,
    server_data_dir: str | Path = "./server-data",
    seed: int | None = None,
    server_container: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
    api_key: str | None = None,
    api_key_env: str = "DEEPSEEK_API_KEY",
    accept_eula: bool = False,
    worker_sandbox_runtime: str | None = WORKER_SANDBOX_RUNTIME,
    engine: str | None = None,
    slot: int | None = None,
    slot_base: int | None = None,
    bind_host: str = "127.0.0.1",
    physics_guard: bool | None = None,
    pathfinder_rejection_guard: bool | None = None,
    soft_reset_enabled: bool | None = None,
    attack_guard_mode: str | None = None,
) -> str:
    """Return a token-bearing .env document for exactly ``agents`` player bots.

    Tokens are generated locally and never printed by the CLI.  When ``seed``
    is None, a fresh random signed 64-bit world seed is generated to match
    arXiv:2610.22319v1 §2's randomly generated world protocol.
    """
    validate_agent_count(agents)
    validate_project(project)
    validate_slot(slot)
    airbag_env = _airbag_literal_env(
        physics_guard=physics_guard,
        pathfinder_rejection_guard=pathfinder_rejection_guard,
        soft_reset_enabled=soft_reset_enabled,
        attack_guard_mode=attack_guard_mode,
    )
    random_seed = seed is None
    resolved_seed = random_world_seed() if random_seed else seed
    if type(resolved_seed) is not int or not -(2 ** 63) <= resolved_seed < 2 ** 63:
        raise DeploymentGenerationError("seed must be null or a signed 64-bit integer")
    for label, value in (("server_data_dir", str(server_data_dir)),
                         ("worker_sandbox_runtime", worker_sandbox_runtime),
                         ("api_key", api_key),
                         ("bind_host", bind_host)):
        if isinstance(value, str) and any(character in value for character in "\r\n\0"):
            raise DeploymentGenerationError(f"{label} must not contain newlines or NUL")
    if not isinstance(api_key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        raise DeploymentGenerationError("api_key_env must be a valid environment variable name")
    if server_container is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", server_container):
        raise DeploymentGenerationError("server_container is not a container name")
    resolved_uid = os.getuid() if uid is None else uid
    resolved_gid = os.getgid() if gid is None else gid
    resolved_slot_base = slot_base
    if resolved_slot_base is None and slot is not None:
        resolved_slot_base = slot_base_port(slot, uid=resolved_uid)

    values: list[tuple[str, str]] = [
        ("ACCEPT_EULA", "true" if accept_eula else "false"),
        ("MC_SEED", str(resolved_seed)),
        ("MC_SEED_ORIGIN", "new_random" if random_seed else "new_seeded"),
        ("MC_SERVER_CONTAINER", server_container or f"{project}-server"),
        ("HARNESS_PROJECT", project),
        ("BIND_HOST", bind_host),
        ("GAME_CHAT", "true"),
        ("SERVER_DATA_DIR", str(Path(server_data_dir).resolve())),
        ("MC_UID", str(resolved_uid)),
        ("MC_GID", str(resolved_gid)),
        ("JAVA_IMAGE", "eclipse-temurin:17-jre-jammy"),
        ("NODE_IMAGE", "node:22-bookworm-slim"),
        ("WORKER_SANDBOX_IMAGE", WORKER_SANDBOX_IMAGE),
        *airbag_env.items(),
    ]
    if engine in {"docker", "podman"}:
        values.append(("CONTAINER_ENGINE", engine))
    if resolved_slot_base is not None:
        values.append(("SLOT_BASE_PORT", str(resolved_slot_base)))
        values.append(("SLOT_WEB_PORT", str(resolved_slot_base)))
    if worker_sandbox_runtime is not None:
        values.append(("WORKER_SANDBOX_RUNTIME", worker_sandbox_runtime))
    for index in range(1, agents + 1):
        values.append((f"BOT{index}_PORT", str(bot_port(index, slot_base=resolved_slot_base))))
        values.append((f"WORKER{index}_TOKEN", secrets.token_hex(32)))
        values.append((f"BOT{index}_ADMIN_TOKEN", secrets.token_hex(32)))
        values.append((f"BOT{index}_AGENT_TOKENS_JSON",
                       json.dumps({f"player{index}": secrets.token_hex(32)},
                                  separators=(",", ":"))))
    if api_key:
        values.append((api_key_env, api_key))
    lines = ["# Generated for an exact-agent-count deployment; do not commit."]
    lines.extend(f"{key}={value}" for key, value in values)
    return "\n".join(lines) + "\n"


def write_private(path: str | Path, text: str) -> None:
    """Atomically write a sensitive file with mode 0600."""
    _write(path, text, 0o600)


def write_text(path: str | Path, text: str) -> None:
    _write(path, text, 0o644)


def _write(path: str | Path, text: str, mode: int) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + target.name + ".",
                                     dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def render_yaml(document: dict[str, Any]) -> str:
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
