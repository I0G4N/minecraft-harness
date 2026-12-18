"""Bounded operator-only deployment provenance; never inspect credentials/Env."""
from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime, timezone
import json
import re
import shutil

from .container_runtime import (
    ContainerEngine,
    ContainerRuntimeError,
    caps_dropped_all,
    normalize_image_id,
    normalize_podman_container_inspect,
    normalize_podman_image_inspect,
    normalize_podman_network_inspect,
    resolve_container_engine,
)
from .subprocesses import bounded_reap

_ACTIVE_ENGINE: contextvars.ContextVar[ContainerEngine | None] = contextvars.ContextVar(
    "_ACTIVE_ENGINE", default=None
)


_CONTAINER = ('{{$chat := ""}}{{$host := ""}}{{$port := ""}}{{$username := ""}}'
              '{{range .Config.Env}}{{$key := index (split . "=") 0}}'
              '{{if eq $key "GAME_CHAT"}}{{$chat = .}}{{else if eq $key "MC_HOST"}}{{$host = .}}'
              '{{else if eq $key "MC_PORT"}}{{$port = .}}{{else if eq $key "ALLOWED_USERNAME"}}{{$username = .}}{{end}}{{end}}'
              '{"Id":{{json .Id}},"Name":{{json .Name}},"Image":{{json .Image}},'
              '"ConfigImage":{{json .Config.Image}},"User":{{json .Config.User}},'
              '"RunLabel":{{json (index .Config.Labels "minecraft-harness.run")}},'
              '"ComposeProject":{{json (index .Config.Labels "com.docker.compose.project")}},'
              '"ComposeService":{{json (index .Config.Labels "com.docker.compose.service")}},'
              '"GameChat":{{json $chat}},"MinecraftHost":{{json $host}},"MinecraftPort":{{json $port}},"AllowedUsername":{{json $username}},'
              '"ReadonlyRootfs":{{json .HostConfig.ReadonlyRootfs}},"Privileged":{{json .HostConfig.Privileged}},'
              '"CapDrop":{{json .HostConfig.CapDrop}},"SecurityOpt":{{json .HostConfig.SecurityOpt}},'
              '"Memory":{{json .HostConfig.Memory}},"PidsLimit":{{json .HostConfig.PidsLimit}},"NanoCpus":{{json .HostConfig.NanoCpus}},'
              '"NetworkMode":{{json .HostConfig.NetworkMode}},"Networks":{{json .NetworkSettings.Networks}},"PublishedPorts":{{json .NetworkSettings.Ports}},"PidMode":{{json .HostConfig.PidMode}},'
              '"IpcMode":{{json .HostConfig.IpcMode}},"Mounts":{{json .Mounts}}}')
_IMAGE = ('{"Id":{{json .Id}},"RepoDigests":{{json .RepoDigests}},'
          '"Os":{{json .Os}},"Architecture":{{json .Architecture}}}')
_NETWORK = ('{"Id":{{json .Id}},"Name":{{json .Name}},"Internal":{{json .Internal}},"EnableIPv6":{{json .EnableIPv6}},"Options":{{json .Options}},"IPAM":{{json .IPAM.Config}},"Containers":{{json .Containers}}}')
_IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')


class DeploymentInspectionError(RuntimeError):
    pass


async def _run_engine_command(engine: ContainerEngine, arguments: list[str], *, timeout_s: float = 10, max_stdout: int = 256 * 1024) -> bytes:
    binary = shutil.which(engine.kind) or engine.binary
    process = await asyncio.create_subprocess_exec(
        binary, *arguments,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=engine.env(), start_new_session=True,
    )
    async def capture(stream, maximum):
        output = bytearray()
        while chunk := await stream.read(8192):
            if len(output) + len(chunk) > maximum:
                raise DeploymentInspectionError('Container provenance response exceeds its byte bound')
            output.extend(chunk)
        return bytes(output)
    readers = [asyncio.create_task(capture(process.stdout, max_stdout)), asyncio.create_task(capture(process.stderr, 8192))]
    try:
        async with asyncio.timeout(timeout_s):
            raw, _ = await asyncio.gather(*readers)
            await process.wait()
        if process.returncode:
            # CLI stderr can echo arguments; do not persist arbitrary output.
            raise DeploymentInspectionError('Cannot inspect declared container provenance')
        return raw
    finally:
        await bounded_reap(process, readers, kill_group=True)


async def _docker_projection(kind, identity, *, timeout_s=10, engine: ContainerEngine | None = None):
    if kind == 'container':
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', identity):
            raise ValueError('Managed container identity is invalid')
    elif kind == 'network':
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', identity):
            raise ValueError('Declared worker network identity is invalid')
    elif kind == 'project':
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', identity):
            raise ValueError('Owned Compose project identity is invalid')
    elif kind == 'image':
        if not isinstance(identity, str) or not _IMAGE_ID.fullmatch(identity):
            raise ValueError('Only actual immutable image IDs may be inspected')
    else:
        raise ValueError('Unsupported deployment evidence kind')

    active = engine or _ACTIVE_ENGINE.get()
    if active is None:
        try:
            active = resolve_container_engine()
        except ContainerRuntimeError:
            active = ContainerEngine(kind='docker', binary='docker')

    try:
        if active.kind == 'podman':
            # Podman 3.4.4 has a Go-template bug on `{{json ...}}`; inspect full JSON
            # and immediately project strictly allowlisted fields in Python (never
            # retaining arbitrary Config.Env secrets).
            if kind == 'project':
                raw = await _run_engine_command(
                    active,
                    ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + identity],
                    timeout_s=timeout_s,
                )
                identities = raw.decode('ascii').split()
                if len(identities) > 64 or len(identities) != len(set(identities)) or any(not re.fullmatch(r'[0-9a-f]{64}', value) for value in identities):
                    raise DeploymentInspectionError('Owned Compose project inventory exceeds 64 safe identities')
                return {'container_ids': identities}
            if kind == 'container':
                raw = await _run_engine_command(active, ['container', 'inspect', identity], timeout_s=timeout_s, max_stdout=1024 * 1024)
                entries = json.loads(raw)
                if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
                    raise DeploymentInspectionError('Podman container provenance must be a single JSON object')
                return normalize_podman_container_inspect(entries[0])
            if kind == 'image':
                raw = await _run_engine_command(active, ['image', 'inspect', identity], timeout_s=timeout_s, max_stdout=512 * 1024)
                entries = json.loads(raw)
                if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
                    raise DeploymentInspectionError('Podman image provenance must be a single JSON object')
                return normalize_podman_image_inspect(entries[0])
            # kind == 'network'
            raw_net = await _run_engine_command(active, ['network', 'inspect', identity], timeout_s=timeout_s, max_stdout=256 * 1024)
            entries = json.loads(raw_net)
            if isinstance(entries, list):
                if len(entries) != 1 or not isinstance(entries[0], dict):
                    raise DeploymentInspectionError('Podman network provenance must be a single JSON object')
                raw_obj = entries[0]
            elif isinstance(entries, dict):
                raw_obj = entries
            else:
                raise DeploymentInspectionError('Malformed Podman network provenance')
            raw_peers = await _run_engine_command(
                active,
                ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'network=' + identity],
                timeout_s=timeout_s,
            )
            peer_ids = raw_peers.decode('ascii').split()
            if len(peer_ids) > 16 or len(peer_ids) != len(set(peer_ids)) or any(not re.fullmatch(r'[0-9a-f]{64}', value) for value in peer_ids):
                raise DeploymentInspectionError('Malformed Podman worker network peer list')
            return normalize_podman_network_inspect(raw_obj, peer_containers={cid: {} for cid in peer_ids})

        # Docker path: keep Go-template projection so secrets never leave the daemon.
        if kind == 'container':
            arguments = ['container', 'inspect', '--format', _CONTAINER, identity]
        elif kind == 'network':
            arguments = ['network', 'inspect', '--format', _NETWORK, identity]
        elif kind == 'project':
            arguments = ['container', 'ls', '--all', '--quiet', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + identity]
        else:
            arguments = ['image', 'inspect', '--format', _IMAGE, identity]
        raw = await _run_engine_command(active, arguments, timeout_s=timeout_s, max_stdout=256 * 1024)
        if kind == 'project':
            identities = raw.decode('ascii').split()
            if len(identities) > 64 or len(identities) != len(set(identities)) or any(not re.fullmatch(r'[0-9a-f]{64}', value) for value in identities):
                raise DeploymentInspectionError('Owned Compose project inventory exceeds 64 safe identities')
            return {'container_ids': identities}
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise DeploymentInspectionError('Docker provenance must be a JSON object')
        return document
    except (ValueError, UnicodeError) as exc:
        raise DeploymentInspectionError('Malformed Docker provenance') from exc



def _safe_text(value, maximum=1024):
    if value is None:
        return None
    if not isinstance(value, str) or len(value.encode()) > maximum:
        raise DeploymentInspectionError('Malformed deployment text metadata')
    return value


def _image_record(info, actual_id):
    normalized_info_id = normalize_image_id(info.get('Id'))
    normalized_actual = normalize_image_id(actual_id)
    if normalized_info_id != normalized_actual or not isinstance(normalized_actual, str) or not _IMAGE_ID.fullmatch(normalized_actual):
        raise DeploymentInspectionError('Image provenance identity mismatch')
    digests = info.get('RepoDigests') or []
    if not isinstance(digests, list) or len(digests) > 64 or any(not isinstance(item, str) or len(item) > 1024 or '@sha256:' not in item for item in digests):
        raise DeploymentInspectionError('Malformed immutable repository digests')
    return {'image_id': normalized_actual, 'repo_digests': digests, 'os': _safe_text(info.get('Os'), 32), 'architecture': _safe_text(info.get('Architecture'), 32)}


def _public_session(session):
    if not isinstance(session, dict):
        raise DeploymentInspectionError('Missing public runtime session metadata')
    result = {key: session[key] for key in ('agent_id', 'username', 'session_id', 'run_id', 'world_epoch', 'runtime_epoch', 'mode', 'lifecycle', 'protocol_version', 'worker_transport', 'execution_security') if key in session}
    boundary = session.get('execution_boundary') or {}
    native = session.get('native_sandbox') or {}
    modules = session.get('module_policy') or {}
    result['execution_boundary'] = {key: boundary[key] for key in ('separate_container', 'read_only', 'no_host_mounts', 'no_control_credentials', 'native_filter_expected', 'identity_bound', 'network', 'image_id') if key in boundary}
    result['native_sandbox'] = {key: native[key] for key in ('native_filter', 'version') if key in native}
    result['module_policy'] = {key: modules[key] for key in ('schema_version', 'policy_kind', 'allowed', 'network', 'filesystem_write', 'process_creation', 'vm_is_security_boundary') if key in modules}
    for key in ('dependencies', 'versions'):
        value = session.get(key)
        if isinstance(value, dict):
            result[key] = {str(name): _safe_text(version, 128) for name, version in value.items() if isinstance(name, str) and len(name) <= 128 and isinstance(version, str)}
    if len(json.dumps(result, allow_nan=False).encode()) > 64000:
        raise DeploymentInspectionError('Public runtime deployment metadata exceeds its bound')
    return result


async def capture_deployment(config, sessions, coding_containers, *, run_id):
    """Capture only declared server/owned workspaces and public worker images.

    The caller must persist this operator-only result before constructing any
    model. Fake diagnostics perform no Docker calls. Missing formal server
    provenance fails admission instead of inventing a server image.
    """
    if config['runtime']['mode'] == 'fake':
        return {'schema_version': 1, 'diagnostic_only': True, 'verified': False, 'reason': 'synthetic_game_no_deployment_inspection', 'operator_only': True}
    resolved_engine = None
    try:
        resolved_engine = resolve_container_engine(config)
    except ContainerRuntimeError:
        resolved_engine = None
    engine_token = _ACTIVE_ENGINE.set(resolved_engine)
    try:
        return await _capture_deployment_inner(config, sessions, coding_containers, run_id=run_id, engine=resolved_engine)
    finally:
        _ACTIVE_ENGINE.reset(engine_token)


async def _capture_deployment_inner(config, sessions, coding_containers, *, run_id, engine=None):
    paper = config['experiment']['profile'] == 'paper_aligned'
    server_name = config['server'].get('managed_container')
    if paper and not server_name:
        raise DeploymentInspectionError('Formal paper deployment requires an inspectable managed server')
    if (not isinstance(coding_containers, dict) or len(coding_containers) > 17
            or not isinstance(sessions, dict) or len(sessions) > 17):
        raise DeploymentInspectionError('Deployment identity list exceeds bounds')
    captured = {'schema_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(), 'operator_only': True,
                'verified': True, 'container_runtime': engine.kind if engine else 'docker',
                'server': None, 'workspaces': {}, 'runtime_sessions': {}, 'images': {}, 'worker_networks': {}, 'worker_containers': {}, 'owned_project': None, 'project_containers': {}, 'deviations': []}
    cache = captured['images']
    async def image(actual_id, *, required=True):
        normalized_id = normalize_image_id(actual_id)
        if not isinstance(normalized_id, str) or not _IMAGE_ID.fullmatch(normalized_id):
            raise DeploymentInspectionError('Actual immutable image ID missing')
        if normalized_id not in cache:
            try:
                cache[normalized_id] = _image_record(await _docker_projection('image', normalized_id), normalized_id)
            except DeploymentInspectionError:
                if required:
                    raise
                cache[normalized_id] = {'image_id': normalized_id, 'repo_digests': None, 'inspection': 'not_available_on_operator_docker_daemon'}
        return cache[normalized_id]
    container_cache = {}
    async def container(name, *, actor=None):
        info = await _docker_projection('container', name)
        if not isinstance(info.get('Id'), str) or not re.fullmatch(r'[0-9a-f]{64}', info['Id']):
            raise DeploymentInspectionError('Actual container ID missing')
        actual_name = _safe_text(info.get('Name'), 256)
        if not actual_name:
            raise DeploymentInspectionError('Actual container name missing')
        actual_name = actual_name.lstrip('/')
        if actual_name != name and info['Id'] != name:
            raise DeploymentInspectionError('Container provenance identity mismatch')
        if actor is not None and info.get('RunLabel') != run_id:
            raise DeploymentInspectionError('Coding workspace ownership changed before model admission')
        actual_image = await image(info.get('Image'))
        mounts = info.get('Mounts') or []
        if not isinstance(mounts, list) or len(mounts) > 64:
            raise DeploymentInspectionError('Container mount evidence exceeds bounds')
        mount_records = [{key: mount[key] for key in ('Type', 'Source', 'Destination', 'RW', 'Name') if key in mount} for mount in mounts if isinstance(mount, dict)]
        selected_environment = {}
        for key, field in [('GAME_CHAT', 'GameChat'), ('MC_HOST', 'MinecraftHost'), ('MC_PORT', 'MinecraftPort'), ('ALLOWED_USERNAME', 'AllowedUsername')]:
            value = _safe_text(info.get(field), 4096)
            if value:
                if not value.startswith(key + '='):
                    raise DeploymentInspectionError('Malformed selected public deployment environment')
                selected_environment[key] = value[len(key) + 1:]
        networks = info.get('Networks') or {}
        if not isinstance(networks, dict) or len(networks) > 16:
            raise DeploymentInspectionError('Container network declaration exceeds bounds')
        network_records = {str(net_name): {key: value[key] for key in ('NetworkID', 'IPAddress', 'IPPrefixLen', 'GlobalIPv6Address', 'GlobalIPv6PrefixLen', 'Gateway', 'IPv6Gateway', 'Aliases') if key in value}
                           for net_name, value in networks.items() if isinstance(value, dict)}
        record = {'container_id': info['Id'], 'container_name': actual_name, 'image': actual_image,
                'configured_image': _safe_text(info.get('ConfigImage')), 'user': _safe_text(info.get('User'), 128),
                'run_label': _safe_text(info.get('RunLabel'), 128), 'compose_project': _safe_text(info.get('ComposeProject'), 128), 'compose_service': _safe_text(info.get('ComposeService'), 128),
                'selected_public_environment': selected_environment, 'networks': network_records, 'published_ports': info.get('PublishedPorts') or {},
                'resource_limits': {key: info.get(key) for key in ('Memory', 'PidsLimit', 'NanoCpus')}, 'readonly_rootfs': info.get('ReadonlyRootfs'),
                'privileged': info.get('Privileged'), 'cap_drop': info.get('CapDrop'), 'cap_add': info.get('CapAdd') or [],
                'effective_caps': info.get('EffectiveCaps'), 'security_options': info.get('SecurityOpt'),
                'network_mode': _safe_text(info.get('NetworkMode'), 256), 'pid_mode': _safe_text(info.get('PidMode'), 64),
                'ipc_mode': _safe_text(info.get('IpcMode'), 64), 'mounts': mount_records}
        container_cache[info['Id']] = record
        return record
    if server_name:
        captured['server'] = await container(server_name)
        project = captured['server'].get('compose_project')
        if project:
            captured['owned_project'] = project
            inventory = await _docker_projection('project', project)
            identities = inventory.get('container_ids')
            if not isinstance(identities, list) or len(identities) > 64 or captured['server']['container_id'] not in identities:
                raise DeploymentInspectionError('Owned project inventory is missing the managed server')
            for identity in identities:
                member = container_cache.get(identity) or await container(identity)
                if member.get('compose_project') != project:
                    raise DeploymentInspectionError('Compose project ownership changed during capture')
                captured['project_containers'][member['container_name']] = member
        else:
            captured['verified'] = False
            captured['deviations'].append('compose_project_unknown_control_launcher_proxy_images_not_inspected')
    else:
        captured['verified'] = False
        captured['deviations'].append('unmanaged_server_image_unknown')
    for actor, name in sorted(coding_containers.items()):
        captured['workspaces'][actor] = await container(name, actor=actor)
    used_networks = set()
    engine_kind = engine.kind if engine else 'docker'
    for actor, session in sorted(sessions.items()):
        public = _public_session(session)
        if public.get('agent_id') != actor or public.get('run_id') != run_id:
            raise DeploymentInspectionError('Runtime deployment session identity mismatch')
        boundary = public['execution_boundary']
        if paper and (public.get('worker_transport') != 'remote' or public['native_sandbox'].get('native_filter') is not True or boundary.get('identity_bound') is not True):
            raise DeploymentInspectionError('Formal runtime deployment boundary not confirmed')
        if boundary.get('image_id'):
            normalized_worker_image = normalize_image_id(boundary['image_id'])
            boundary['image_id'] = normalized_worker_image
            await image(normalized_worker_image, required=False)
        elif paper:
            raise DeploymentInspectionError('Actual generated-worker image provenance missing')
        network_name = boundary.get('network')
        if paper and not network_name:
            raise DeploymentInspectionError('Actual worker network declaration missing')
        if paper and network_name in used_networks:
            raise DeploymentInspectionError('Formal players require separate worker networks')
        used_networks.add(network_name)
        if network_name and network_name not in captured['worker_networks']:
            network = await _docker_projection('network', network_name)
            ipam = network.get('IPAM') or []
            options = network.get('Options') or {}
            peers = network.get('Containers') or {}
            podman_cni = network.get('PodmanCNI')
            if (network.get('Name') != network_name or not isinstance(ipam, list) or not isinstance(options, dict)
                    or not isinstance(peers, dict) or len(peers) > 16):
                raise DeploymentInspectionError('Malformed actual worker network evidence')
            docker_isolated = options.get('com.docker.network.bridge.gateway_mode_ipv4') == 'isolated'
            podman_isolated = (
                isinstance(podman_cni, dict)
                and podman_cni.get('is_gateway') is False
                and podman_cni.get('ip_masq') is False
                and not podman_cni.get('default_routes')
            )
            if paper and (network.get('Internal') is not True or network.get('EnableIPv6') is not False
                          or not (docker_isolated or podman_isolated)
                          or not ipam or any(not isinstance(entry, dict) or entry.get('Gateway') for entry in ipam)):
                raise DeploymentInspectionError('Formal worker network must be internal/isolated, without gateway or IPv6')
            peer_records = {}
            for identity, declaration in peers.items():
                if not isinstance(declaration, dict):
                    raise DeploymentInspectionError('Malformed worker network peer declaration')
                member = container_cache.get(identity) or await container(identity)
                peer_records[identity] = {'name': member['container_name'], 'image_id': member['image']['image_id'],
                    'compose_project': member.get('compose_project'), 'compose_service': member.get('compose_service'),
                    'ipv4_address': _safe_text(declaration.get('IPv4Address'), 128), 'ipv6_address': _safe_text(declaration.get('IPv6Address'), 128)}
            if paper:
                workers = [value for value in peer_records.values() if value['image_id'] == boundary.get('image_id')]
                proxies = [value for value in peer_records.values() if value.get('compose_project') == captured['owned_project']
                           and isinstance(value.get('compose_service'), str) and value['compose_service'].startswith('identity')]
                if len(peer_records) != 2 or len(workers) != 1 or len(proxies) != 1:
                    raise DeploymentInspectionError('Formal worker network must contain only its worker and owned identity proxy')
                worker_id = next(identity for identity, value in peer_records.items() if value is workers[0])
                proxy_id = next(identity for identity, value in peer_records.items() if value is proxies[0])
                worker = container_cache[worker_id]
                proxy = container_cache[proxy_id]
                # Podman sets NetworkMode='bridge' or network_name for custom CNI networks; verify actual
                # attached networks set is strictly {network_name} and never host/container namespace sharing.
                allowed_net_modes = {network_name, network.get('Id')}
                if podman_isolated or engine_kind == 'podman':
                    allowed_net_modes.add('bridge')
                if (set(worker['networks']) != {network_name} or worker['network_mode'] not in allowed_net_modes
                        or worker.get('privileged') or not worker.get('readonly_rootfs') or worker.get('mounts')
                        or worker.get('pid_mode') not in {'', 'private'} or worker.get('ipc_mode') not in {'', 'private'}
                        or not caps_dropped_all(worker.get('cap_drop'), cap_add=worker.get('cap_add'),
                                                effective_caps=worker.get('effective_caps'), engine_kind=engine_kind)
                        or not any(option in {'no-new-privileges', 'no-new-privileges:true'} for option in worker.get('security_options') or [])):
                    raise DeploymentInspectionError('Actual worker has an extra network, mount or unsafe host namespace')
                allowed = proxy['selected_public_environment']
                expected_chat = 'true' if config.get('collaboration', {}).get('game_chat', True) else 'false'
                if (allowed.get('ALLOWED_USERNAME') != actor or allowed.get('GAME_CHAT') != expected_chat
                        or allowed.get('MC_HOST') != 'server' or allowed.get('MC_PORT') != '25565'):
                    raise DeploymentInspectionError('Actual identity proxy username/chat/backend does not match formal experiment')
                captured['worker_containers'][actor] = worker
            captured['worker_networks'][network_name] = {'network_id': network.get('Id'), 'name': network_name,
                'internal': network.get('Internal'), 'enable_ipv6': network.get('EnableIPv6'),
                'gateway_mode_ipv4': options.get('com.docker.network.bridge.gateway_mode_ipv4') or ('isolated_cni' if podman_isolated else None),
                'ipam': ipam, 'peers': peer_records}
            if isinstance(podman_cni, dict):
                captured['worker_networks'][network_name]['podman_cni'] = podman_cni
        captured['runtime_sessions'][actor] = public
    return captured
