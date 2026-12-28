"""Deterministic Rootless Podman 3.4.4 stack orchestrator.

``podman-compose 1.6.0`` emits Podman 4+ Netavark flags that Podman 3.4.4 CNI
silently ignores (dropping multi-network isolation and falling back to the
default bridge). This module reads the same Compose YAML + optional ``.env``
file and drives ``podman`` directly:

1. Creates ``--internal`` ``world``, ``control``, and ``worker1..N`` CNI
   networks and self-heals ``cniVersion: 1.0.0`` -> ``0.4.0`` on Podman < 4.0.
2. Starts ``server`` on ``world`` static ``.10`` with ``--userns=keep-id`` and
   ``--read-only --read-only-tmpfs=false``.
3. Starts ``identity1..N`` on ``workerN`` static ``.10`` with
   ``--add-host server:<world>.10`` and connects it to ``world`` — NEVER on
   ``control``, zero published ports unless explicitly opted into viewer.
4. Spawns daemonless host-side ``worker-host.js`` launchers (``CONTAINER_ENGINE=podman``)
   listening on per-agent ``0700`` ``unix://`` sockets (zero ``user: 0:0``,
   zero container socket mounts).
5. Starts ``bot1..N`` on ``--internal`` ``control`` as non-root
   ``--user 1000:1000`` (without ``--userns=keep-id`` so Podman 3.4.4's
   ``rootlessport`` publishes ``${BIND_HOST}:${BOT_PORT}:3001`` cleanly) and
   mounts only its own per-agent launcher socket directory (``0:1000``
   ``0750``/``0660`` inside ``0700`` ``state_root``).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any, Mapping

import yaml

from .container_runtime import (
    ContainerEngine,
    ContainerRuntimeError,
    heal_podman_cni_conflist,
    parse_podman_version,
    resolve_container_engine,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|:\?|-|\?)([^}]*))?\}")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_AIRBAG_ENV_DEFAULTS = {
    "PHYSICS_GUARD": "1",
    "PATHFINDER_REJECTION_GUARD": "1",
    "SOFT_RESET_ENABLED": "1",
    "ATTACK_GUARD_MODE": "anti_kick",
}


def _resolve_airbag_env(
    service_env: Mapping[str, str],
    merged_env: Mapping[str, str],
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for key, default in _AIRBAG_ENV_DEFAULTS.items():
        val = service_env.get(key)
        if val is None or val == "":
            val = merged_env.get(key)
        resolved[key] = default if (val is None or val == "") else str(val)
    return resolved


class PodmanStackError(RuntimeError):
    """Raised when Podman stack orchestration fails."""


def parse_env_file(path: str | Path) -> dict[str, str]:
    """Parse a dotenv file safely without shell execution."""
    result: dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8")
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _SAFE_KEY_RE.fullmatch(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            # Preserve valid JSON objects/arrays wrapped in single quotes.
            inner = value[1:-1]
            value = inner
        result[key] = value
    return result


def expand_compose_string(text: str, env: Mapping[str, str]) -> str:
    """Expand Docker Compose ``${VAR:-default}`` / ``${VAR:?msg}`` expressions."""
    def replace(match: re.Match[str]) -> str:
        name, operator, operand = match.group(1), match.group(2), match.group(3)
        value = env.get(name)
        if operator == ":-":
            return value if (value is not None and value != "") else (operand or "")
        if operator == "-":
            return value if value is not None else (operand or "")
        if operator == ":?":
            if value is None or value == "":
                raise PodmanStackError(f"Missing required variable {name}: {operand or 'unset'}")
            return value
        if operator == "?":
            if value is None:
                raise PodmanStackError(f"Missing required variable {name}: {operand or 'unset'}")
            return value
        return value if value is not None else ""

    return _VAR_RE.sub(replace, text)


def expand_compose_value(value: Any, env: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return expand_compose_string(value, env)
    if isinstance(value, list):
        return [expand_compose_value(item, env) for item in value]
    if isinstance(value, dict):
        return {k: expand_compose_value(v, env) for k, v in value.items()}
    return value


def _ip_in_subnet(subnet: str, host: int) -> str:
    prefix = subnet.split("/", 1)[0]
    parts = prefix.split(".")
    if len(parts) != 4:
        raise PodmanStackError(f"Unsupported IPv4 subnet: {subnet!r}")
    parts[-1] = str(host)
    return ".".join(parts)


def stack_state_dir(project: str, *, env: Mapping[str, str] | None = None) -> Path:
    """Return a short (<60-byte), UID-private 0700 directory for stack launcher sockets."""
    source = os.environ if env is None else env
    runtime_dir = (source.get("XDG_RUNTIME_DIR") or "").strip()
    base = Path(runtime_dir) if runtime_dir and Path(runtime_dir).is_dir() else Path("/tmp")
    digest = hashlib.sha256(project.encode("utf-8")).hexdigest()[:12]
    return base / f"mc-stack-{os.getuid()}-{digest}"


def _run_cmd(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    timeout_s: float = 60.0,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-800:]
        raise PodmanStackError(f"Command failed ({' '.join(cmd[:4])}): {detail}")
    return result


def _podman_version(engine: ContainerEngine, env: Mapping[str, str]) -> tuple[int, ...]:
    result = _run_cmd([engine.binary, "--version"], env=env, timeout_s=10.0, check=False)
    return parse_podman_version(result.stdout or result.stderr)


def _write_temp_env_file(directory: Path, name: str, values: Mapping[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_path = tempfile.mkstemp(prefix=f".{name}.", suffix=".env", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for key, val in values.items():
                if any(ch in str(val) for ch in ("\n", "\r", "\x00")):
                    raise PodmanStackError(f"Refusing control character in env var {key}")
                handle.write(f"{key}={val}\n")
        os.chmod(temp_path, 0o600)
        return Path(temp_path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _parse_port_mapping(port_spec: str) -> tuple[str, int, int]:
    """Parse ``[bind_host:]host_port:container_port`` into ``(bind_host, host_port, container_port)``."""
    parts = str(port_spec).split(":")
    if len(parts) == 3:
        return parts[0], int(parts[1]), int(parts[2])
    if len(parts) == 2:
        return "127.0.0.1", int(parts[0]), int(parts[1])
    raise PodmanStackError(f"Unsupported port mapping: {port_spec!r}")


def _extract_env_dict(raw_env: Any) -> dict[str, str]:
    if isinstance(raw_env, Mapping):
        return {str(k): str(v) for k, v in raw_env.items() if v is not None}
    if isinstance(raw_env, list):
        result: dict[str, str] = {}
        for item in raw_env:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                result[k] = v
        return result
    return {}


def _agent_indices(services: Mapping[str, Any]) -> list[int]:
    indices = set()
    for name in services:
        match = re.fullmatch(r"(?:bot|identity)(\d+)", str(name))
        if match:
            indices.add(int(match.group(1)))
    return sorted(indices)


def _resolve_bot_publish_port(
    index: int,
    bot_service: Mapping[str, Any],
    relay_service: Mapping[str, Any] | None,
    env: Mapping[str, str],
) -> tuple[str, int]:
    bind_host = env.get("BIND_HOST") or "127.0.0.1"
    for spec in bot_service.get("ports") or []:
        host, host_port, _container_port = _parse_port_mapping(str(spec))
        return host or bind_host, host_port
    if isinstance(relay_service, Mapping):
        target_container_port = 3000 + index
        for spec in relay_service.get("ports") or []:
            host, host_port, container_port = _parse_port_mapping(str(spec))
            if container_port == target_container_port:
                return host or bind_host, host_port
    explicit = env.get(f"BOT{index}_PORT")
    if explicit and explicit.isdigit():
        return bind_host, int(explicit)
    slot_base = env.get("SLOT_BASE_PORT")
    if slot_base and slot_base.isdigit():
        return bind_host, int(slot_base) + 10 + index
    return bind_host, 3100 + index


def _network_subnet(net_cfg: Mapping[str, Any]) -> str | None:
    ipam = net_cfg.get("ipam")
    if not isinstance(ipam, Mapping):
        return None
    configs = ipam.get("config")
    if isinstance(configs, list):
        for entry in configs:
            if isinstance(entry, Mapping) and entry.get("subnet"):
                return str(entry["subnet"])
    return None


def _service_static_ip(service: Mapping[str, Any], network_key: str) -> str | None:
    nets = service.get("networks")
    if isinstance(nets, Mapping):
        cfg = nets.get(network_key)
        if isinstance(cfg, Mapping) and cfg.get("ipv4_address"):
            return str(cfg["ipv4_address"])
    return None


def _load_compose_and_env(
    compose_file: str | Path,
    *,
    project: str | None = None,
    env_file: str | Path | None = None,
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str, dict[str, str]]:
    compose_path = Path(compose_file).resolve()
    raw_doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    if not isinstance(raw_doc, dict):
        raise PodmanStackError(f"Compose file is not a YAML object: {compose_path}")
    merged_env = dict(os.environ if base_env is None else base_env)
    # Load optional worktree env first (lower precedence than explicit env_file).
    worktree_env = compose_path.parent.parent / ".env.worktree"
    if worktree_env.is_file():
        for key, value in parse_env_file(worktree_env).items():
            merged_env.setdefault(key, value)
    if env_file is not None and Path(env_file).is_file():
        for key, value in parse_env_file(env_file).items():
            merged_env[key] = value
    if project:
        merged_env["HARNESS_PROJECT"] = project
    expanded = expand_compose_value(raw_doc, merged_env)
    resolved_project = project or str(expanded.get("name") or merged_env.get("HARNESS_PROJECT") or "minecraft-paper")
    if not _SAFE_NAME_RE.fullmatch(resolved_project):
        raise PodmanStackError(f"Invalid stack project name: {resolved_project!r}")
    merged_env["HARNESS_PROJECT"] = resolved_project
    return expanded, resolved_project, merged_env


def _pid_is_worker_host(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    return "worker-host.js" in cmdline


def _stop_launcher_pid(pid: int) -> None:
    if not _pid_is_worker_host(pid):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _pid_is_worker_host(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _spawn_host_worker_launcher(
    *,
    index: int,
    project: str,
    player: str,
    worker_token: str,
    worker_network: str,
    identity_ip: str,
    worker_ip: str,
    worker_image: str,
    sandbox_runtime: str,
    worker_memory: str,
    viewer_port: int,
    nproc_limit: int = 256,
    airbag_env: Mapping[str, str] | None = None,
    state_root: Path,
    engine: ContainerEngine,
    base_env: Mapping[str, str],
    repo_root: Path = _REPO_ROOT,
) -> dict[str, Any]:
    node_bin = shutil.which("node", path=base_env.get("PATH"))
    if not node_bin:
        raise PodmanStackError("node binary is required to run host-side worker-host.js launchers")
    worker_host_js = repo_root / "bot_runtime" / "src" / "worker-host.js"
    if not worker_host_js.is_file():
        raise PodmanStackError(f"Missing worker-host.js at {worker_host_js}")

    sock_dir = state_root / f"p{index}"
    sock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "worker.sock"
    if len(str(sock_path).encode("utf-8")) > 107:
        raise PodmanStackError(f"Launcher Unix socket path exceeds 107 bytes: {sock_path}")
    if sock_path.exists():
        sock_path.unlink()

    log_path = state_root / f"launcher{index}.log"
    launcher_env = engine.env(base_env)
    launcher_env.update({
        "CONTAINER_ENGINE": "podman",
        "WORKER_AGENT_ID": player,
        "WORKER_HOST_TOKEN": worker_token,
        "WORKER_HOST_ID": f"{project}-{player}",
        "WORKER_SANDBOX_IMAGE": worker_image,
        "WORKER_SANDBOX_RUNTIME": sandbox_runtime,
        "WORKER_NETWORK": worker_network,
        "WORKER_MC_HOST": identity_ip,
        "WORKER_MC_PORT": "25565",
        "WORKER_IP": worker_ip,
        "WORKER_IDENTITY_PROXY": "true",
        "WORKER_VIEWER_PORT": str(viewer_port),
        "WORKER_MAX_MEMORY": worker_memory,
        "WORKER_NPROC_LIMIT": str(nproc_limit),
        "WORKER_HOST_SOCKET": str(sock_path),
        **_resolve_airbag_env(airbag_env or {}, base_env),
    })

    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        proc = subprocess.Popen(
            [node_bin, str(worker_host_js)],
            env=launcher_env,
            stdin=subprocess.DEVNULL,
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,
        )
    finally:
        os.close(log_fd)

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if sock_path.exists():
            return {
                "agent": player,
                "index": index,
                "pid": proc.pid,
                "socket_dir": str(sock_dir),
                "socket_path": str(sock_path),
                "log_path": str(log_path),
            }
        if proc.poll() is not None:
            detail = log_path.read_text(encoding="utf-8", errors="replace")[-600:] if log_path.exists() else ""
            raise PodmanStackError(
                f"Host worker-host launcher for {player} exited early (rc={proc.returncode}): {detail}"
            )
        time.sleep(0.05)

    _stop_launcher_pid(proc.pid)
    raise PodmanStackError(f"Timed out waiting for host launcher socket {sock_path}")


def _prepare_launcher_socket_for_bot(
    engine: ContainerEngine,
    sock_dir: str | Path,
    sock_path: str | Path,
    *,
    bot_gid: int = 1000,
    env: Mapping[str, str],
) -> None:
    """Grant non-root container GID (default 1000) group-only access to the launcher socket.

    Podman 3.4.4 silently skips rootlessport ``-p`` port publishing when
    ``--userns=keep-id`` is combined with CNI networking. Running ``bot1..N``
    as ``--user 1000:1000`` without ``--userns=keep-id`` preserves loopback
    port publishing while keeping ``state_root`` ``0700`` on the host and
    sharing only the per-agent socket via group ``1000`` (``0750`` dir /
    ``0660`` socket).
    """
    os.chmod(sock_dir, 0o750)
    os.chmod(sock_path, 0o660)
    _run_cmd(
        [
            engine.binary,
            "unshare",
            "chown",
            f"0:{int(bot_gid)}",
            str(sock_dir),
            str(sock_path),
        ],
        env=env,
        timeout_s=15.0,
    )


def _cleanup_state_root(
    engine: ContainerEngine,
    state_root: Path,
    *,
    env: Mapping[str, str],
) -> None:
    """Restore host ownership on any unshare-chowned socket files and remove state_root."""
    if not state_root.exists():
        return
    _run_cmd(
        [engine.binary, "unshare", "chown", "-R", "0:0", str(state_root)],
        env=env,
        timeout_s=15.0,
        check=False,
    )
    shutil.rmtree(state_root, ignore_errors=True)
    if state_root.exists():
        _run_cmd(
            [engine.binary, "unshare", "rm", "-rf", str(state_root)],
            env=env,
            timeout_s=15.0,
            check=False,
        )


def stack_up(
    compose_file: str | Path,
    *,
    project: str | None = None,
    env_file: str | Path | None = None,
    engine: ContainerEngine | None = None,
    base_env: Mapping[str, str] | None = None,
    repo_root: Path = _REPO_ROOT,
) -> dict[str, Any]:
    """Start the Minecraft/identity/bot stack deterministically on Rootless Podman."""
    resolved_engine = engine or resolve_container_engine({"runtime": {"container_runtime": "podman"}}, env=base_env)
    if resolved_engine.kind != "podman":
        raise PodmanStackError("podman_stack.stack_up requires a Podman ContainerEngine")

    compose, project_name, merged_env = _load_compose_and_env(
        compose_file, project=project, env_file=env_file, base_env=base_env
    )
    podman_env = resolved_engine.env(merged_env)
    version = _podman_version(resolved_engine, podman_env)
    services = compose.get("services") or {}
    networks = compose.get("networks") or {}
    if not isinstance(services, dict) or not isinstance(networks, dict):
        raise PodmanStackError("Compose document missing services or networks")

    indices = _agent_indices(services)
    if not indices:
        raise PodmanStackError("Compose document defines no bot/identity services")

    state_root = stack_state_dir(project_name, env=merged_env)
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_root, 0o700)

    created_networks: list[str] = []
    started_containers: list[str] = []
    started_launchers: list[dict[str, Any]] = []

    def net_name(key: str) -> str:
        cfg = networks.get(key)
        if isinstance(cfg, Mapping) and cfg.get("name"):
            return str(cfg["name"])
        return f"{project_name}_{key}"

    try:
        # 1. Create --internal CNI networks (world, control, worker1..N) + CNI 0.4.0 self-heal.
        required_net_keys = ["world", "control", *(f"worker{i}" for i in indices)]
        for key in required_net_keys:
            if key not in networks:
                raise PodmanStackError(f"Compose document missing required network {key!r}")
            name = net_name(key)
            subnet = _network_subnet(networks[key])
            exists = _run_cmd([resolved_engine.binary, "network", "exists", name], env=podman_env, check=False)
            if exists.returncode != 0:
                create_cmd = [resolved_engine.binary, "network", "create", "--internal"]
                if subnet:
                    create_cmd.extend(["--subnet", subnet])
                create_cmd.append(name)
                _run_cmd(create_cmd, env=podman_env)
                created_networks.append(name)
            heal_podman_cni_conflist(name, podman_version=version, env=podman_env)

        world_net = net_name("world")
        control_net = net_name("control")
        world_subnet = _network_subnet(networks["world"])
        server_svc = services.get("server")
        if not isinstance(server_svc, Mapping):
            raise PodmanStackError("Compose document missing 'server' service")
        server_ip = _service_static_ip(server_svc, "world") or (
            _ip_in_subnet(world_subnet, 10) if world_subnet else None
        )
        if not server_ip:
            raise PodmanStackError("Cannot determine static server IP on world network")

        # 2. Start Minecraft server on internal world network with static .10 IP.
        server_name = str(server_svc.get("container_name") or f"{project_name}-server")
        server_image = str(server_svc["image"])
        server_env = _extract_env_dict(server_svc.get("environment"))
        compose_dir = Path(compose_file).resolve().parent
        server_volumes: list[str] = []
        for vol in server_svc.get("volumes") or []:
            src, dst = str(vol).split(":", 1)
            src_path = Path(src)
            if not src_path.is_absolute():
                src_path = (compose_dir / src_path).resolve()
            src_path.mkdir(parents=True, exist_ok=True)
            server_volumes.extend(["-v", f"{src_path}:{dst}"])

        server_cmd = [
            resolved_engine.binary, "run", "-d",
            "--name", server_name,
            "--restart", "no",
            "--ulimit", "nofile=65536:65536",
            "--label", f"com.docker.compose.project={project_name}",
            "--label", "com.docker.compose.service=server",
            *resolved_engine.user_args(os.getuid(), os.getgid()),
            *resolved_engine.readonly_args(),
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--init",
            "--pids-limit", str(server_svc.get("pids_limit", 256)),
            "--memory", str(server_svc.get("mem_limit", "8g")),
            "--cpus", str(server_svc.get("cpus", 2)),
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
            "--network", world_net,
            "--ip", server_ip,
            "--stop-timeout", "60",
            "-i",
            *server_volumes,
        ]
        for key, val in sorted(server_env.items()):
            server_cmd.extend(["-e", f"{key}={val}"])
        server_cmd.append(server_image)
        _run_cmd(server_cmd, env=podman_env)
        started_containers.append(server_name)

        relay_svc = services.get("rpc-relay") if isinstance(services.get("rpc-relay"), Mapping) else None
        podman_launchers_meta = compose.get("x-mc-launchers") if isinstance(compose.get("x-mc-launchers"), Mapping) else {}

        # 3-5. Start identityN (workerN + world ONLY), host worker-host.js, and botN (control).
        for index in indices:
            player = f"player{index}"
            worker_key = f"worker{index}"
            worker_net = net_name(worker_key)
            worker_subnet = _network_subnet(networks[worker_key])
            identity_svc = services.get(f"identity{index}")
            bot_svc = services.get(f"bot{index}")
            launcher_svc = services.get(f"launcher{index}") or podman_launchers_meta.get(f"launcher{index}") or {}
            if not isinstance(identity_svc, Mapping) or not isinstance(bot_svc, Mapping):
                raise PodmanStackError(f"Missing identity{index} or bot{index} service")

            identity_ip = _service_static_ip(identity_svc, worker_key) or (
                _ip_in_subnet(worker_subnet, 10) if worker_subnet else None
            )
            launcher_env_cfg = _extract_env_dict(launcher_svc.get("environment"))
            worker_ip = launcher_env_cfg.get("WORKER_IP") or (
                _ip_in_subnet(worker_subnet, 11) if worker_subnet else None
            )
            if not identity_ip or not worker_ip:
                raise PodmanStackError(f"Cannot determine static worker IPs for {player}")

            # 3. identityN on workerN (.10) + --add-host server:<world>.10, then connect world.
            # NEVER connected to control; zero published ports unless explicitly opted into viewer.
            identity_name = f"{project_name}-identity{index}"
            identity_env = _extract_env_dict(identity_svc.get("environment"))
            identity_cmd = [
                resolved_engine.binary, "run", "-d",
                "--name", identity_name,
                "--restart", "on-failure:5",
                "--ulimit", "nofile=65536:65536",
                "--label", f"com.docker.compose.project={project_name}",
                "--label", f"com.docker.compose.service=identity{index}",
                *resolved_engine.readonly_args(),
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--init",
                "--pids-limit", str(identity_svc.get("pids_limit", 256)),
                "--memory", str(identity_svc.get("mem_limit", "512m")),
                "--cpus", str(identity_svc.get("cpus", 1)),
                "--network", worker_net,
                "--ip", identity_ip,
                "--add-host", f"server:{server_ip}",
            ]
            # Only publish viewer port if the operator explicitly opted into viewer ports.
            for port_spec in identity_svc.get("ports") or []:
                identity_cmd.extend(["-p", str(port_spec)])
            for key, val in sorted(identity_env.items()):
                identity_cmd.extend(["-e", f"{key}={val}"])
            identity_cmd.append(str(identity_svc["image"]))
            cmd_override = identity_svc.get("command")
            if isinstance(cmd_override, list):
                identity_cmd.extend(str(part) for part in cmd_override)
            elif isinstance(cmd_override, str):
                identity_cmd.extend(["/bin/sh", "-c", cmd_override])
            _run_cmd(identity_cmd, env=podman_env)
            started_containers.append(identity_name)
            _run_cmd([resolved_engine.binary, "network", "connect", world_net, identity_name], env=podman_env)

            # 4. Host-side daemonless worker-host.js over per-agent 0700 unix:// socket.
            worker_token = (
                launcher_env_cfg.get("WORKER_HOST_TOKEN")
                or merged_env.get(f"WORKER{index}_TOKEN")
                or ""
            )
            if len(worker_token) < 16:
                raise PodmanStackError(f"WORKER{index}_TOKEN must be set (>= 16 chars)")
            worker_image = launcher_env_cfg.get("WORKER_SANDBOX_IMAGE") or "minecraft-harness-worker:research"
            sandbox_runtime = launcher_env_cfg.get(
                "WORKER_SANDBOX_RUNTIME", merged_env.get("WORKER_SANDBOX_RUNTIME", "")
            )
            worker_memory = launcher_env_cfg.get("WORKER_MAX_MEMORY") or "4g"
            viewer_port_val = int(launcher_env_cfg.get("WORKER_VIEWER_PORT") or 0)
            nproc_limit_raw = (
                launcher_env_cfg.get("WORKER_NPROC_LIMIT")
                or merged_env.get("WORKER_NPROC_LIMIT")
                or "256"
            )
            nproc_limit_val = int(nproc_limit_raw)
            launcher_airbag_env = _resolve_airbag_env(launcher_env_cfg, merged_env)

            launcher_info = _spawn_host_worker_launcher(
                index=index,
                project=project_name,
                player=player,
                worker_token=worker_token,
                worker_network=worker_net,
                identity_ip=identity_ip,
                worker_ip=worker_ip,
                worker_image=worker_image,
                sandbox_runtime=sandbox_runtime,
                worker_memory=worker_memory,
                viewer_port=viewer_port_val,
                nproc_limit=nproc_limit_val,
                airbag_env=launcher_airbag_env,
                state_root=state_root,
                engine=resolved_engine,
                base_env=merged_env,
                repo_root=repo_root,
            )
            started_launchers.append(launcher_info)
            _prepare_launcher_socket_for_bot(
                resolved_engine,
                launcher_info["socket_dir"],
                launcher_info["socket_path"],
                env=podman_env,
            )

            # 5. botN on --internal control publishing loopback port via rootlessport,
            #    running as non-root 1000:1000 (without --userns=keep-id, which breaks
            #    CNI -p publishing on Podman 3.4.4) and connecting to host launcher via
            #    bind-mounted unix:///run/mc-launcher/worker.sock (0:1000 0750/0660).
            bot_name = f"{project_name}-bot{index}"
            bot_env = _extract_env_dict(bot_svc.get("environment"))
            bot_env.update(_resolve_airbag_env(bot_env, merged_env))
            bot_env["WORKER_ENDPOINTS_JSON"] = json.dumps(
                {player: {"endpoint": "unix:///run/mc-launcher/worker.sock", "token": worker_token}},
                separators=(",", ":"),
            )
            bind_host, host_port = _resolve_bot_publish_port(index, bot_svc, relay_svc, merged_env)
            temp_env = _write_temp_env_file(state_root, f"bot{index}", bot_env)
            try:
                bot_cmd = [
                    resolved_engine.binary, "run", "-d",
                    "--name", bot_name,
                    "--restart", "on-failure:5",
                    "--ulimit", "nofile=65536:65536",
                    "--label", f"com.docker.compose.project={project_name}",
                    "--label", f"com.docker.compose.service=bot{index}",
                    "--user", "1000:1000",
                    *resolved_engine.readonly_args(),
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--init",
                    "--pids-limit", str(bot_svc.get("pids_limit", 256)),
                    "--memory", str(bot_svc.get("mem_limit", "512m")),
                    "--cpus", str(bot_svc.get("cpus", 1)),
                    "--network", control_net,
                    "-p", f"{bind_host}:{host_port}:3001",
                    "--mount", f"type=bind,source={launcher_info['socket_dir']},target=/run/mc-launcher",
                    "--env-file", str(temp_env),
                    str(bot_svc["image"]),
                ]
                _run_cmd(bot_cmd, env=podman_env)
                started_containers.append(bot_name)
            finally:
                try:
                    temp_env.unlink()
                except OSError:
                    pass

        manifest = {
            "engine": "podman",
            "project": project_name,
            "server_container": server_name,
            "containers": started_containers,
            "networks": [net_name(k) for k in required_net_keys],
            "launchers": started_launchers,
            "state_dir": str(state_root),
        }
        manifest_path = state_root / "stack.json"
        fd, tmp = tempfile.mkstemp(prefix=".stack.", dir=str(state_root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, manifest_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return manifest
    except BaseException:
        # Roll back partial startup so no orphaned launchers/containers/networks remain.
        for launcher in started_launchers:
            _stop_launcher_pid(int(launcher["pid"]))
        for cname in reversed(started_containers):
            _run_cmd([resolved_engine.binary, "rm", "-f", cname], env=podman_env, check=False)
        for nname in reversed(created_networks):
            _run_cmd([resolved_engine.binary, "network", "rm", nname], env=podman_env, check=False)
        if state_root.exists():
            _run_cmd(
                [resolved_engine.binary, "unshare", "chown", "-R", "0:0", str(state_root)],
                env=podman_env,
                timeout_s=15.0,
                check=False,
            )
        raise


def stack_down(
    *,
    project: str,
    compose_file: str | Path | None = None,
    env_file: str | Path | None = None,
    engine: ContainerEngine | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Stop and remove a Podman stack cleanly (server save -> containers -> launchers -> workers -> networks)."""
    if not _SAFE_NAME_RE.fullmatch(project):
        raise PodmanStackError(f"Invalid stack project name: {project!r}")
    resolved_engine = engine or resolve_container_engine({"runtime": {"container_runtime": "podman"}}, env=base_env)
    merged_env = dict(os.environ if base_env is None else base_env)
    if env_file is not None and Path(env_file).is_file():
        merged_env.update(parse_env_file(env_file))
    podman_env = resolved_engine.env(merged_env)

    state_root = stack_state_dir(project, env=merged_env)
    stack_meta: dict[str, Any] = {}
    meta_path = state_root / "stack.json"
    if meta_path.is_file():
        try:
            stack_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stack_meta = {}

    server_name = str(stack_meta.get("server_container") or f"{project}-server")
    running = _run_cmd(
        [resolved_engine.binary, "inspect", "-f", "{{.State.Running}}", server_name],
        env=podman_env,
        timeout_s=15.0,
        check=False,
    )
    if running.returncode == 0 and running.stdout.strip() == "true":
        _run_cmd(
            [resolved_engine.binary, "exec", server_name, "harness-control", "save"],
            env=podman_env,
            timeout_s=60.0,
            check=False,
        )
        _run_cmd(
            [resolved_engine.binary, "exec", server_name, "harness-control", "stop"],
            env=podman_env,
            timeout_s=60.0,
            check=False,
        )
        _run_cmd(
            [resolved_engine.binary, "stop", "--time", "60", server_name],
            env=podman_env,
            timeout_s=75.0,
            check=False,
        )

    # Stop host launchers.
    stopped_launchers = []
    for launcher in stack_meta.get("launchers") or []:
        pid = launcher.get("pid")
        if isinstance(pid, int):
            _stop_launcher_pid(pid)
            stopped_launchers.append(pid)

    # Remove project containers + any leftover mc-worker-<project>-* sandboxes.
    removed_containers: list[str] = []
    for filter_expr in (f"label=com.docker.compose.project={project}", f"name=mc-worker-{project}-"):
        listed = _run_cmd(
            [resolved_engine.binary, "ps", "-aq", "--filter", filter_expr],
            env=podman_env,
            timeout_s=15.0,
            check=False,
        )
        ids = [item.strip() for item in (listed.stdout or "").splitlines() if item.strip()]
        if ids:
            _run_cmd([resolved_engine.binary, "rm", "-f", *ids], env=podman_env, timeout_s=30.0, check=False)
            removed_containers.extend(ids)

    # Remove project networks.
    networks_to_remove = list(stack_meta.get("networks") or [])
    if not networks_to_remove:
        listed_nets = _run_cmd(
            [resolved_engine.binary, "network", "ls", "--format", "{{.Name}}"],
            env=podman_env,
            timeout_s=15.0,
            check=False,
        )
        pattern = re.compile(rf"^{re.escape(project)}_(?:world|control|worker\d+)$")
        networks_to_remove = [
            line.strip()
            for line in (listed_nets.stdout or "").splitlines()
            if pattern.fullmatch(line.strip())
        ]
    removed_networks: list[str] = []
    for name in networks_to_remove:
        res = _run_cmd([resolved_engine.binary, "network", "rm", name], env=podman_env, timeout_s=15.0, check=False)
        if res.returncode == 0:
            removed_networks.append(name)

    _cleanup_state_root(resolved_engine, state_root, env=podman_env)

    return {
        "engine": "podman",
        "project": project,
        "removed_containers": removed_containers,
        "stopped_launchers": stopped_launchers,
        "removed_networks": removed_networks,
    }


def stack_status(
    *,
    project: str,
    engine: ContainerEngine | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Inspect current containers, networks, and host launchers for a Podman stack."""
    if not _SAFE_NAME_RE.fullmatch(project):
        raise PodmanStackError(f"Invalid stack project name: {project!r}")
    resolved_engine = engine or resolve_container_engine({"runtime": {"container_runtime": "podman"}}, env=base_env)
    merged_env = dict(os.environ if base_env is None else base_env)
    podman_env = resolved_engine.env(merged_env)

    listed = _run_cmd(
        [
            resolved_engine.binary,
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Names}}|{{.Status}}",
        ],
        env=podman_env,
        timeout_s=15.0,
        check=False,
    )
    containers = []
    for line in (listed.stdout or "").splitlines():
        if "|" in line:
            name, status = line.split("|", 1)
            containers.append({"name": name.strip(), "status": status.strip()})

    listed_nets = _run_cmd(
        [resolved_engine.binary, "network", "ls", "--format", "{{.Name}}"],
        env=podman_env,
        timeout_s=15.0,
        check=False,
    )
    pattern = re.compile(rf"^{re.escape(project)}_(?:world|control|worker\d+)$")
    networks = [
        line.strip()
        for line in (listed_nets.stdout or "").splitlines()
        if pattern.fullmatch(line.strip())
    ]

    state_root = stack_state_dir(project, env=merged_env)
    launchers = []
    meta_path = state_root / "stack.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            for item in meta.get("launchers") or []:
                pid = item.get("pid")
                alive = isinstance(pid, int) and _pid_is_worker_host(pid)
                launchers.append({
                    "agent": item.get("agent"),
                    "pid": pid,
                    "alive": alive,
                    "socket_path": item.get("socket_path"),
                })
        except (OSError, ValueError):
            pass

    return {
        "engine": "podman",
        "project": project,
        "containers": containers,
        "networks": networks,
        "launchers": launchers,
    }
