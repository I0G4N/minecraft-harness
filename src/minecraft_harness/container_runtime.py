"""Container runtime abstraction supporting Docker and Rootless Podman 3.4.4+."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Mapping


class ContainerRuntimeError(RuntimeError):
    """Raised when no usable container runtime can be resolved or verified."""


_DOCKER_ENV_KEYS = ("PATH", "DOCKER_HOST")
_PODMAN_ENV_KEYS = (
    "PATH",
    "HOME",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "CONTAINER_HOST",
    "CONTAINERS_CONF",
    "CONTAINERS_STORAGE_CONF",
    "TMPDIR",
)

_RAW_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_NOT_FOUND_RE = re.compile(r"\bno such (?:container|object)\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b")
_NETWORK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWLISTED_PUBLIC_ENV = (
    ("GAME_CHAT", "GameChat"),
    ("MC_HOST", "MinecraftHost"),
    ("MC_PORT", "MinecraftPort"),
    ("ALLOWED_USERNAME", "AllowedUsername"),
)

# Default rootless capabilities expanded by Podman 3.4.4 when --cap-drop=ALL is used.
_PODMAN_DEFAULT_CAP_DROP = frozenset({
    "CAP_AUDIT_WRITE",
    "CAP_CHOWN",
    "CAP_DAC_OVERRIDE",
    "CAP_FOWNER",
    "CAP_FSETID",
    "CAP_KILL",
    "CAP_MKNOD",
    "CAP_NET_BIND_SERVICE",
    "CAP_NET_RAW",
    "CAP_SETFCAP",
    "CAP_SETGID",
    "CAP_SETPCAP",
    "CAP_SETUID",
    "CAP_SYS_CHROOT",
})


@dataclass(frozen=True)
class ContainerEngine:
    """Resolved container CLI engine (Docker or Rootless Podman)."""

    kind: str
    binary: str

    def __post_init__(self) -> None:
        if self.kind not in {"docker", "podman"}:
            raise ValueError(f"Unsupported container engine kind: {self.kind!r}")
        if not isinstance(self.binary, str) or not self.binary.strip():
            raise ValueError("Container engine binary must be a non-empty string")

    @property
    def is_podman(self) -> bool:
        return self.kind == "podman"

    def env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Return a scrubbed subprocess environment for this engine (never secrets)."""
        source = os.environ if base_env is None else base_env
        keys = _PODMAN_ENV_KEYS if self.kind == "podman" else _DOCKER_ENV_KEYS
        result = {key: str(source[key]) for key in keys if key in source and source[key] is not None}
        if "PATH" not in result:
            result["PATH"] = os.defpath
        return result

    def user_args(self, uid: int, gid: int) -> list[str]:
        """Return container user/userns arguments preserving host bind-mount access.

        On Rootless Podman, ``--userns=keep-id`` maps the host UID/GID into the
        user namespace, while ``--user uid:gid`` overrides any image ``USER``
        directive (e.g., ``USER node`` / ``1000:1000``) so the container process
        actually executes as the mapped host UID/GID and can access ``0700``
        host bind mounts.
        """
        if self.kind == "podman":
            return ["--userns=keep-id", "--user", f"{int(uid)}:{int(gid)}"]
        return ["--user", f"{int(uid)}:{int(gid)}"]

    def resolved_binary(self) -> str:
        """Prefer an explicit absolute binary path; otherwise resolve via PATH."""
        if os.path.isabs(self.binary):
            return self.binary
        return shutil.which(self.binary) or shutil.which(self.kind) or self.binary

    def readonly_args(self) -> list[str]:
        """Return read-only rootfs arguments without Podman's extra auto-tmpfs mounts."""
        if self.kind == "podman":
            return ["--read-only", "--read-only-tmpfs=false"]
        return ["--read-only"]

    def default_egress_network(self) -> str:
        """Return the engine's default bridge network name for egress-enabled containers."""
        return "podman" if self.kind == "podman" else "bridge"


def _docker_socket_accessible(env: Mapping[str, str]) -> bool:
    docker_host = (env.get("DOCKER_HOST") or "").strip()
    if docker_host:
        if docker_host.startswith("unix://"):
            sock = Path(docker_host[len("unix://"):])
            return sock.exists() and os.access(sock, os.R_OK | os.W_OK)
        # Non-unix DOCKER_HOST (e.g. tcp/ssh) is explicitly configured by the operator.
        return True
    sock = Path("/var/run/docker.sock")
    try:
        return sock.exists() and os.access(sock, os.R_OK | os.W_OK)
    except OSError:
        return False


def _worktree_podman_hint(env: Mapping[str, str], cwd: Path | None = None) -> bool:
    if (env.get("SLOT_BASE_PORT") or "").strip():
        return True
    base = Path.cwd() if cwd is None else Path(cwd)
    try:
        return (base / ".env.worktree").is_file()
    except OSError:
        return False


def _configured_runtime(config: Mapping[str, Any] | None) -> str:
    if not isinstance(config, Mapping):
        return "auto"
    runtime = config.get("runtime")
    if isinstance(runtime, Mapping) and runtime.get("container_runtime") is not None:
        return str(runtime.get("container_runtime")).strip().lower()
    if config.get("container_runtime") is not None:
        return str(config.get("container_runtime")).strip().lower()
    return "auto"


def resolve_container_engine(
    config: Mapping[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
) -> ContainerEngine:
    """Resolve the active container engine following the deterministic auto policy.

    Order for ``auto``:
      1. Explicit ``CONTAINER_ENGINE`` env var or ``runtime.container_runtime``.
      2. If ``podman`` exists AND (``/var/run/docker.sock`` is missing/inaccessible
         by current UID, OR ``.env.worktree`` / ``SLOT_BASE_PORT`` is present) -> ``podman``.
      3. Else if ``docker`` exists and is accessible -> ``docker``.
      4. Else if ``podman`` exists -> ``podman``.
      5. Fail closed with a clear remediation message.
    """
    source_env = os.environ if env is None else env
    path_arg = source_env.get("PATH")
    docker_bin = shutil.which("docker", path=path_arg)
    podman_bin = shutil.which("podman", path=path_arg)

    explicit_env = (source_env.get("CONTAINER_ENGINE") or "").strip().lower()
    configured = _configured_runtime(config)
    for label, value in (("CONTAINER_ENGINE", explicit_env), ("runtime.container_runtime", configured)):
        if not value or value == "auto":
            continue
        if value not in {"docker", "podman"}:
            raise ContainerRuntimeError(
                f"{label} must be 'auto', 'docker', or 'podman' (got {value!r})"
            )
        binary = podman_bin if value == "podman" else docker_bin
        if not binary:
            raise ContainerRuntimeError(
                f"{label}={value!r} was requested, but '{value}' was not found on PATH"
            )
        return ContainerEngine(kind=value, binary=binary)

    if configured not in {"", "auto"}:
        raise ContainerRuntimeError(
            f"runtime.container_runtime must be 'auto', 'docker', or 'podman' (got {configured!r})"
        )

    docker_ok = bool(docker_bin and _docker_socket_accessible(source_env))
    if podman_bin and (not docker_ok or _worktree_podman_hint(source_env, Path(cwd) if cwd else None)):
        return ContainerEngine(kind="podman", binary=podman_bin)
    if docker_ok and docker_bin:
        return ContainerEngine(kind="docker", binary=docker_bin)
    if podman_bin:
        return ContainerEngine(kind="podman", binary=podman_bin)
    raise ContainerRuntimeError(
        "No usable container runtime found: install Rootless Podman (recommended on shared hosts) "
        "or ensure Docker is installed and /var/run/docker.sock is readable/writable by your user."
    )


def normalize_image_id(value: str | None) -> str | None:
    """Normalize Podman's raw 64-hex image IDs to Docker's ``sha256:<64-hex>`` form."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if _SHA256_ID_RE.fullmatch(stripped):
        return stripped
    if _RAW_SHA256_RE.fullmatch(stripped):
        return "sha256:" + stripped
    return stripped


def caps_dropped_all(
    cap_drop: Any,
    *,
    cap_add: Any = None,
    effective_caps: Any = None,
    engine_kind: str = "docker",
) -> bool:
    """Return True when all Linux capabilities are dropped (Docker & Podman 3.4.4)."""
    if cap_add:
        return False
    dropped = {str(item).upper() for item in (cap_drop or []) if isinstance(item, str)}
    if "ALL" in dropped:
        return True
    if engine_kind == "podman" or _PODMAN_DEFAULT_CAP_DROP.issubset(dropped):
        if _PODMAN_DEFAULT_CAP_DROP.issubset(dropped):
            return effective_caps in (None, [])
        if effective_caps == [] and dropped:
            return True
    return False


def is_fsize_ulimit(item: Any) -> bool:
    """Match both Docker (``fsize``) and Podman 3.4.4 (``RLIMIT_FSIZE``) ulimit names."""
    return isinstance(item, Mapping) and item.get("Name") in {"fsize", "RLIMIT_FSIZE"}


def is_not_found_error(message: str | None) -> bool:
    """Match missing container/object errors across Docker and Podman 3.4.4."""
    return bool(_NOT_FOUND_RE.search(message or ""))


def parse_podman_version(text: str | None) -> tuple[int, ...]:
    """Extract numeric version tuple (e.g. ``(3, 4, 4)``) from ``podman --version``."""
    match = _VERSION_RE.search(text or "")
    if not match:
        return ()
    return tuple(int(part) for part in match.groups() if part is not None)


def default_podman_cni_dir(env: Mapping[str, str] | None = None) -> Path:
    """Locate the rootless Podman CNI network config directory."""
    source = os.environ if env is None else env
    xdg = (source.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "cni" / "net.d"
    home = (source.get("HOME") or "").strip()
    base = Path(home) if home else Path.home()
    return base / ".config" / "cni" / "net.d"


def heal_podman_cni_conflist(
    network_name: str,
    *,
    cni_dir: Path | None = None,
    podman_version: tuple[int, ...] | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Self-heal Podman 3.x CNI conflists for rootless internal networking.

    1. Ubuntu 22.04 ships Podman 3.4.4 with containernetworking-plugins 0.9.1
       whose ``firewall`` plugin rejects CNI spec 1.0.0; rewrites ``cniVersion``
       from ``1.0.0`` -> ``0.4.0``.
    2. Podman 3.4.4 ``network create --internal`` sets ``isGateway: false`` and
       omits ``ipMasq``, but still writes ``ipam.ranges[*].gateway`` and a
       default ``0.0.0.0/0`` (or ``::/0``) route. Strips those gateway and
       default-route entries on internal bridge plugins so containers get pure
       L2 subnet isolation and pass ``deployment.py`` verification.
    """
    if not isinstance(network_name, str) or not _NETWORK_NAME_RE.fullmatch(network_name):
        raise ValueError(f"Invalid Podman network name: {network_name!r}")
    if podman_version and podman_version >= (4, 0):
        return False
    directory = cni_dir if cni_dir is not None else default_podman_cni_dir(env)
    target = directory / f"{network_name}.conflist"
    if not target.exists() or target.is_symlink():
        return False
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(document, dict):
        return False
    changed = False
    if document.get("cniVersion") == "1.0.0":
        document["cniVersion"] = "0.4.0"
        changed = True
    plugins = document.get("plugins")
    if isinstance(plugins, list):
        for plugin in plugins:
            if not isinstance(plugin, dict) or plugin.get("type") != "bridge":
                continue
            if plugin.get("isGateway") is False and not plugin.get("ipMasq", False):
                ipam = plugin.get("ipam")
                if not isinstance(ipam, dict):
                    continue
                routes = ipam.get("routes")
                if isinstance(routes, list):
                    filtered_routes = [
                        route for route in routes
                        if not (
                            isinstance(route, Mapping)
                            and str(route.get("dst", "")).strip() in {"0.0.0.0/0", "::/0"}
                        )
                    ]
                    if len(filtered_routes) != len(routes):
                        if filtered_routes:
                            ipam["routes"] = filtered_routes
                        else:
                            ipam.pop("routes", None)
                        changed = True
                ranges_outer = ipam.get("ranges")
                if isinstance(ranges_outer, list):
                    for group in ranges_outer:
                        entries = group if isinstance(group, list) else [group]
                        for entry in entries:
                            if isinstance(entry, dict) and "gateway" in entry:
                                entry.pop("gateway", None)
                                changed = True
    if not changed:
        return False
    rendered = json.dumps(document, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{network_name}.conflist.", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(rendered)
        os.chmod(temporary, 0o640)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return True


def normalize_podman_container_inspect(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Project raw Podman JSON container inspect into deployment.py's secret-free schema.

    ``Config.Env`` is scanned strictly for the 4 allowlisted public keys and then
    discarded immediately so secrets are never returned or persisted.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("Podman container inspect entry must be a JSON object")
    config = raw.get("Config") if isinstance(raw.get("Config"), Mapping) else {}
    host = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), Mapping) else {}
    net_settings = (
        raw.get("NetworkSettings") if isinstance(raw.get("NetworkSettings"), Mapping) else {}
    )
    labels = config.get("Labels") if isinstance(config.get("Labels"), Mapping) else {}
    env_entries = config.get("Env") if isinstance(config.get("Env"), list) else []
    selected: dict[str, str] = {field: "" for _, field in _ALLOWLISTED_PUBLIC_ENV}
    key_to_field = dict(_ALLOWLISTED_PUBLIC_ENV)
    for item in env_entries:
        if isinstance(item, str) and "=" in item:
            key = item.split("=", 1)[0]
            field = key_to_field.get(key)
            if field is not None:
                selected[field] = item

    # Preserve normalized CapDrop: if Podman expanded --cap-drop=ALL to all default caps,
    # normalize to ['ALL'] when CapAdd is empty and EffectiveCaps is empty/null.
    cap_drop = host.get("CapDrop")
    cap_add = host.get("CapAdd")
    effective_caps = raw.get("EffectiveCaps")
    if caps_dropped_all(cap_drop, cap_add=cap_add, effective_caps=effective_caps, engine_kind="podman"):
        normalized_cap_drop: Any = ["ALL"]
    else:
        normalized_cap_drop = cap_drop

    return {
        "Id": raw.get("Id"),
        "Name": raw.get("Name"),
        "Image": normalize_image_id(raw.get("Image")),
        "ConfigImage": config.get("Image"),
        "User": config.get("User") or "",
        "RunLabel": labels.get("minecraft-harness.run"),
        "ComposeProject": labels.get("com.docker.compose.project"),
        "ComposeService": labels.get("com.docker.compose.service"),
        "GameChat": selected["GameChat"],
        "MinecraftHost": selected["MinecraftHost"],
        "MinecraftPort": selected["MinecraftPort"],
        "AllowedUsername": selected["AllowedUsername"],
        "ReadonlyRootfs": host.get("ReadonlyRootfs"),
        "Privileged": host.get("Privileged"),
        "CapDrop": normalized_cap_drop,
        "CapAdd": cap_add or [],
        "EffectiveCaps": effective_caps,
        "SecurityOpt": host.get("SecurityOpt"),
        "Memory": host.get("Memory"),
        "PidsLimit": host.get("PidsLimit"),
        "NanoCpus": host.get("NanoCpus"),
        "NetworkMode": host.get("NetworkMode") or "",
        "Networks": net_settings.get("Networks") or {},
        "PublishedPorts": net_settings.get("Ports") or {},
        "PidMode": host.get("PidMode") or "",
        "IpcMode": host.get("IpcMode") or "",
        "Mounts": raw.get("Mounts") or [],
    }


def normalize_podman_image_inspect(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Project raw Podman JSON image inspect into deployment.py's image schema."""
    if not isinstance(raw, Mapping):
        raise ValueError("Podman image inspect entry must be a JSON object")
    return {
        "Id": normalize_image_id(raw.get("Id")),
        "RepoDigests": raw.get("RepoDigests") or [],
        "Os": raw.get("Os"),
        "Architecture": raw.get("Architecture"),
    }


def normalize_podman_network_inspect(
    raw: Mapping[str, Any],
    *,
    peer_containers: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project Podman 3.4.4 CNI (or 4+ Netavark) network inspect into deployment.py's schema."""
    if not isinstance(raw, Mapping):
        raise ValueError("Podman network inspect entry must be a JSON object")
    peers = {
        str(cid): {
            "IPv4Address": str(meta.get("IPv4Address") or ""),
            "IPv6Address": str(meta.get("IPv6Address") or ""),
        }
        for cid, meta in (peer_containers or {}).items()
        if isinstance(meta, Mapping)
    }

    plugins = raw.get("plugins")
    if isinstance(plugins, list):
        bridge = next(
            (item for item in plugins if isinstance(item, Mapping) and item.get("type") == "bridge"),
            None,
        )
        is_gateway = bool(bridge.get("isGateway", False)) if bridge else True
        ip_masq = bool(bridge.get("ipMasq", False)) if bridge else True
        ipam_obj = bridge.get("ipam") if (bridge and isinstance(bridge.get("ipam"), Mapping)) else {}
        routes = ipam_obj.get("routes") if isinstance(ipam_obj.get("routes"), list) else []
        default_routes = [
            route for route in routes
            if isinstance(route, Mapping) and str(route.get("dst", "")) in {"0.0.0.0/0", "::/0"}
        ]
        ranges_outer = ipam_obj.get("ranges") if isinstance(ipam_obj.get("ranges"), list) else []
        ipam_configs: list[dict[str, Any]] = []
        has_ipv6 = False
        for group in ranges_outer:
            entries = group if isinstance(group, list) else [group]
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                subnet = entry.get("subnet")
                gateway = entry.get("gateway")
                if isinstance(subnet, str) and ":" in subnet:
                    has_ipv6 = True
                if isinstance(gateway, str) and ":" in gateway:
                    has_ipv6 = True
                if isinstance(subnet, str) and subnet:
                    record: dict[str, Any] = {"Subnet": subnet}
                    if gateway:
                        record["Gateway"] = gateway
                    ipam_configs.append(record)
        internal = (
            bridge is not None
            and not is_gateway
            and not ip_masq
            and not default_routes
        )
        net_name = raw.get("name") or raw.get("Name")
        return {
            "Id": raw.get("id") or raw.get("Id") or f"cni:{net_name}",
            "Name": net_name,
            "Internal": internal,
            "EnableIPv6": has_ipv6,
            "Options": {},
            "IPAM": ipam_configs,
            "Containers": peers,
            "PodmanCNI": {
                "cni_version": raw.get("cniVersion"),
                "bridge": bridge.get("bridge") if bridge else None,
                "is_gateway": is_gateway,
                "ip_masq": ip_masq,
                "default_routes": bool(default_routes),
            },
        }

    # Podman 4+ Netavark format fallback.
    subnets = raw.get("subnets") if isinstance(raw.get("subnets"), list) else []
    ipam_configs = []
    has_ipv6 = bool(raw.get("ipv6_enabled", False))
    for entry in subnets:
        if not isinstance(entry, Mapping):
            continue
        subnet = entry.get("subnet")
        gateway = entry.get("gateway")
        if isinstance(subnet, str) and ":" in subnet:
            has_ipv6 = True
        if isinstance(subnet, str) and subnet:
            record = {"Subnet": subnet}
            if gateway:
                record["Gateway"] = gateway
            ipam_configs.append(record)
    internal = bool(raw.get("internal", False))
    return {
        "Id": raw.get("id") or raw.get("Id"),
        "Name": raw.get("name") or raw.get("Name"),
        "Internal": internal,
        "EnableIPv6": has_ipv6,
        "Options": raw.get("options") if isinstance(raw.get("options"), Mapping) else {},
        "IPAM": ipam_configs,
        "Containers": peers,
        "PodmanCNI": {
            "cni_version": "netavark",
            "is_gateway": not internal,
            "ip_masq": not internal,
            "default_routes": not internal,
        },
    }
