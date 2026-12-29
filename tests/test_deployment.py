import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml

from minecraft_harness.deployment import capture_deployment, DeploymentInspectionError, _docker_projection, _CONTAINER
from minecraft_harness.deployment_generation import (DeploymentGenerationError, render_compose, render_config, resolve_mode)

ROOT = Path(__file__).resolve().parents[1]

SERVER_IMAGE = 'sha256:' + '1' * 64
WORKSPACE_IMAGE = 'sha256:' + '2' * 64
WORKER_IMAGE = 'sha256:' + '3' * 64
CONTROL_IMAGE = 'sha256:' + '4' * 64
LAUNCHER_IMAGE = 'sha256:' + '5' * 64


def container_id(name):
    return hashlib.sha256(name.encode()).hexdigest()


def container(name, image, run='run1', service=None):
    return {'Id': container_id(name), 'Name': '/' + name, 'Image': image, 'ConfigImage': name + ':mutable-tag',
            'User': '1000:1000', 'RunLabel': run, 'ReadonlyRootfs': True, 'Privileged': False,
            'ComposeProject': 'own-project' if service else None, 'ComposeService': service,
            'NetworkMode': 'none', 'Networks': {}, 'PublishedPorts': {}, 'PidMode': '', 'IpcMode': 'private', 'CapDrop': ['ALL'],
            'SecurityOpt': ['no-new-privileges:true'], 'Memory': 536870912, 'PidsLimit': 64, 'NanoCpus': 1000000000,
            'Mounts': [{'Type': 'bind', 'Source': '/private/world', 'Destination': '/data', 'RW': True}],
            'GameChat': 'GAME_CHAT=false', 'MinecraftHost': 'MC_HOST=server', 'MinecraftPort': 'MC_PORT=25565', 'AllowedUsername': 'ALLOWED_USERNAME=alice',
            'Config': {'Env': ['MODEL_API_KEY=must-never-be-recorded']}, 'Password': 'must-never-be-recorded'}


class DeploymentTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        config = {'runtime': {'mode': 'minecraft'}, 'experiment': {'profile': 'paper_aligned'},
                  'server': {'managed_container': 'own-server'}, 'collaboration': {'game_chat': False}}
        session = {'agent_id': 'alice', 'username': 'alice', 'run_id': 'run1', 'session_id': 's1',
                   'world_epoch': 1, 'runtime_epoch': 1, 'worker_transport': 'remote',
                   'native_sandbox': {'native_filter': True, 'version': 1, 'token': 'native-secret'},
                   'execution_boundary': {'image_id': WORKER_IMAGE, 'network': 'own-worker-front', 'identity_bound': True, 'separate_container': True, 'token': 'launcher-secret'},
                   'module_policy': {'allowed': ['vec3'], 'token': 'policy-secret'},
                   'dependencies': {'mineflayer': '4.35.0'}, 'versions': {'node': '22.19.0'}, 'token': 'runtime-secret'}
        members = {'own-server': (SERVER_IMAGE, 'server'), 'own-workspace': (WORKSPACE_IMAGE, None),
                   'own-worker': (WORKER_IMAGE, None), 'own-control': (CONTROL_IMAGE, 'bot1'),
                   'own-launcher': (LAUNCHER_IMAGE, 'launcher1'), 'own-identity': (CONTROL_IMAGE, 'identity1')}
        aliases = {container_id(name): name for name in members}
        async def inspect(kind, identity):
            if kind == 'container':
                name = aliases.get(identity, identity)
                image, service = members[name]
                result = container(name, image, service=service)
                if name == 'own-worker':
                    result.update(NetworkMode='own-worker-front', Networks={'own-worker-front': {'IPAddress': '172.31.0.2'}}, Mounts=[])
                return result
            if kind == 'project':
                self.assertEqual(identity, 'own-project')
                return {'container_ids': [container_id(name) for name, (_, service) in members.items() if service]}
            if kind == 'network':
                return {'Id': 'b' * 64, 'Name': 'own-worker-front', 'Internal': True, 'EnableIPv6': False,
                        'Options': {'com.docker.network.bridge.gateway_mode_ipv4': 'isolated'}, 'IPAM': [{'Subnet': '172.31.0.0/16'}],
                        'Containers': {container_id(name): {'IPv4Address': address, 'IPv6Address': ''} for name, address in [('own-worker', '172.31.0.2/16'), ('own-identity', '172.31.0.3/16')]}}
            return {'Id': identity, 'RepoDigests': [] if identity == WORKER_IMAGE else ['registry/research@' + identity], 'Os': 'linux', 'Architecture': 'amd64'}
        return config, session, AsyncMock(side_effect=inspect)

    async def test_only_declared_project_containers_images_networks_and_public_boundary_are_persisted(self):
        config, session, inspect = self.fixture()
        with patch('minecraft_harness.deployment._docker_projection', inspect):
            result = await capture_deployment(config, {'alice': session}, {'alice': 'own-workspace'}, run_id='run1')
        self.assertTrue(result['verified']); self.assertTrue(result['operator_only'])
        self.assertEqual(result['server']['image']['image_id'], SERVER_IMAGE)
        self.assertEqual(result['server']['configured_image'], 'own-server:mutable-tag')
        self.assertEqual(result['server']['mounts'][0]['RW'], True)
        self.assertEqual(result['workspaces']['alice']['image']['image_id'], WORKSPACE_IMAGE)
        self.assertEqual(result['runtime_sessions']['alice']['execution_boundary']['image_id'], WORKER_IMAGE)
        self.assertEqual(result['runtime_sessions']['alice']['dependencies'], {'mineflayer': '4.35.0'})
        self.assertEqual(set(result['images']), {SERVER_IMAGE, WORKSPACE_IMAGE, WORKER_IMAGE, CONTROL_IMAGE, LAUNCHER_IMAGE})
        self.assertEqual(set(result['project_containers']), {'own-server', 'own-control', 'own-launcher', 'own-identity'})
        self.assertEqual(result['project_containers']['own-identity']['selected_public_environment'], {'GAME_CHAT': 'false', 'MC_HOST': 'server', 'MC_PORT': '25565', 'ALLOWED_USERNAME': 'alice'})
        self.assertNotIn('secret', json.dumps(result)); self.assertNotIn('must-never-be-recorded', json.dumps(result))
        self.assertEqual([call.args for call in inspect.await_args_list if call.args[0] == 'project'], [('project', 'own-project')])
        self.assertNotIn('{{json .Config.Env}}', _CONTAINER); self.assertNotIn('.Cmd', _CONTAINER)
        self.assertEqual(result['worker_networks']['own-worker-front']['gateway_mode_ipv4'], 'isolated')

    async def test_fake_inspection_skips_docker_entirely(self):
        config, session, inspect = self.fixture(); config['runtime']['mode'] = 'fake'
        with patch('minecraft_harness.deployment._docker_projection', inspect):
            result = await capture_deployment(config, {'alice': session}, {'alice': 'own-workspace'}, run_id='run1')
        self.assertFalse(result['verified']); self.assertTrue(result['diagnostic_only']); inspect.assert_not_awaited()

    async def test_formal_missing_server_or_worker_image_fails_before_any_model(self):
        config, session, inspect = self.fixture(); config['server']['managed_container'] = None
        with self.assertRaisesRegex(DeploymentInspectionError, 'managed server'):
            await capture_deployment(config, {'alice': session}, {}, run_id='run1')
        config['server']['managed_container'] = 'own-server'; del session['execution_boundary']['image_id']
        with patch('minecraft_harness.deployment._docker_projection', inspect), self.assertRaisesRegex(DeploymentInspectionError, 'worker image'):
            await capture_deployment(config, {'alice': session}, {}, run_id='run1')

    async def test_workspace_owner_must_match_this_run(self):
        config, session, original = self.fixture()
        async def foreign(kind, identity):
            info = await original(kind, identity)
            if kind == 'container' and identity == 'own-workspace': info['RunLabel'] = 'another-run'
            return info
        with patch('minecraft_harness.deployment._docker_projection', AsyncMock(side_effect=foreign)), self.assertRaisesRegex(DeploymentInspectionError, 'ownership'):
            await capture_deployment(config, {'alice': session}, {'alice': 'own-workspace'}, run_id='run1')

    async def test_formal_ordinary_gateway_ipv6_or_extra_peers_are_rejected(self):
        for alteration in ['ordinary', 'gateway', 'ipv6', 'extra_peer', 'extra_network', 'host_network', 'chat_bypass', 'wrong_username', 'wrong_backend']:
            with self.subTest(alteration=alteration):
                config, session, original = self.fixture()
                async def changed(kind, identity):
                    info = await original(kind, identity)
                    if kind == 'network':
                        if alteration == 'ordinary': info['Options'] = {}
                        if alteration == 'gateway': info['IPAM'][0]['Gateway'] = '172.31.0.1'
                        if alteration == 'ipv6': info['EnableIPv6'] = True
                        if alteration == 'extra_peer': info['Containers'][container_id('own-control')] = {'IPv4Address': '172.31.0.4/16', 'IPv6Address': ''}
                    if kind == 'container' and identity == container_id('own-worker'):
                        if alteration == 'extra_network': info['Networks']['routed-network'] = {'IPAddress': '192.0.2.1'}
                        if alteration == 'host_network': info['NetworkMode'] = 'host'
                    if kind == 'container' and identity == container_id('own-identity'):
                        if alteration == 'chat_bypass': info['GameChat'] = 'GAME_CHAT=true'
                        if alteration == 'wrong_username': info['AllowedUsername'] = 'ALLOWED_USERNAME=another'
                        if alteration == 'wrong_backend': info['MinecraftHost'] = 'MC_HOST=unrelated-service'
                    return info
                with patch('minecraft_harness.deployment._docker_projection', AsyncMock(side_effect=changed)), self.assertRaises(DeploymentInspectionError):
                    await capture_deployment(config, {'alice': session}, {}, run_id='run1')

    async def test_inspection_identity_validation_precedes_subprocess(self):
        with patch('asyncio.create_subprocess_exec', AsyncMock()) as spawn:
            for kind, identity in [('container', '--all'), ('container', 'server;other'), ('image', 'mutable:tag'), ('project', '--all'), ('network', 'peer;other')]:
                with self.assertRaises(ValueError): await _docker_projection(kind, identity)
            spawn.assert_not_awaited()

    async def test_provenance_failure_prevents_model_construction(self):
        import tempfile
        from pathlib import Path
        from minecraft_harness.config import validate_config
        from minecraft_harness.supervisor import Supervisor
        config = validate_config({'agents': {'count': 1, 'max_turns': 1}})
        with tempfile.TemporaryDirectory() as directory:
            with patch('minecraft_harness.supervisor.capture_deployment', AsyncMock(side_effect=DeploymentInspectionError('fixture metadata unavailable'))), patch('minecraft_harness.supervisor.build_model') as model:
                result = await Supervisor(config, Path(directory) / 'run').run()
            self.assertEqual(result['status'], 'infra_failed')
            model.assert_not_called()

    async def test_deployment_is_in_durable_manifest_before_constructing_a_model(self):
        import tempfile
        from pathlib import Path
        from minecraft_harness.config import validate_config
        from minecraft_harness.supervisor import Supervisor
        from minecraft_harness.models import build_model as real_build
        config = validate_config({'agents': {'count': 1, 'max_turns': 1}})
        declaration = {'schema_version': 1, 'operator_only': True, 'verified': True, 'server': {'image_id': SERVER_IMAGE}}
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory) / 'run'
            seen = []
            def construct(model_config):
                manifest = json.loads((run_dir / 'manifest.json').read_text())
                self.assertEqual(manifest['effective_environment']['deployment'], declaration)
                seen.append(True)
                return real_build(model_config)
            with patch('minecraft_harness.supervisor.capture_deployment', AsyncMock(return_value=declaration)), patch('minecraft_harness.supervisor.build_model', side_effect=construct):
                await Supervisor(config, run_dir).run()
            self.assertTrue(seen)

    async def test_shared_worker_network_is_rejected_for_the_second_actor(self):
        config, session, inspect = self.fixture()
        other = dict(session, agent_id='bob', username='bob', session_id='s2')
        with patch('minecraft_harness.deployment._docker_projection', inspect), self.assertRaisesRegex(DeploymentInspectionError, 'separate worker networks'):
            await capture_deployment(config, {'alice': session, 'bob': other}, {}, run_id='run1')

    async def test_projection_overflow_timeout_and_cancellation_reap_real_cli_pipes(self):
        import asyncio
        import sys
        import time
        original = asyncio.create_subprocess_exec
        for outcome in ['overflow', 'timeout', 'cancel']:
            with self.subTest(outcome=outcome):
                children = []
                source = ('import os,time;os.write(1,b"x"*4_000_000);time.sleep(30)' if outcome == 'overflow'
                          else 'import time;time.sleep(30)')
                async def launch(*args, **kwargs):
                    child = await original(sys.executable, '-c', source, **kwargs)
                    children.append(child)
                    return child
                start = time.monotonic()
                with patch('minecraft_harness.deployment.asyncio.create_subprocess_exec', side_effect=launch):
                    task = asyncio.create_task(_docker_projection('container', 'own-fixture', timeout_s=.1 if outcome == 'timeout' else 10))
                    if outcome == 'cancel':
                        await asyncio.sleep(.05); task.cancel()
                    expected = DeploymentInspectionError if outcome == 'overflow' else TimeoutError if outcome == 'timeout' else asyncio.CancelledError
                    with self.assertRaises(expected):
                        await asyncio.wait_for(task, 2)
                self.assertLess(time.monotonic() - start, 2)
                self.assertTrue(children)
                self.assertIsNotNone(children[0].returncode)


class GeneratedComposeRestartPolicyTests(unittest.TestCase):
    def test_generated_compose_restarts_player_services_but_not_server(self):
        rendered = render_compose(ROOT / "infra" / "compose.paper.yaml", 4, "mc-deploy-test")
        services = rendered["services"]
        self.assertEqual(services["server"]["restart"], "no")
        for name, service in services.items():
            if name.startswith(("identity", "launcher", "bot")):
                self.assertEqual(service["restart"], "unless-stopped", name)

    def test_checked_in_paper_template_restart_policies(self):
        document = yaml.safe_load((ROOT / "infra" / "compose.paper.yaml").read_text(encoding="utf-8"))
        services = document["services"]
        self.assertEqual(services["server"]["restart"], "no")
        self.assertTrue(any(
            service["restart"] == "unless-stopped" for name, service in services.items()
            if name.startswith(("identity", "launcher", "bot"))))

    def test_hardened_compose_template_disables_viewer_and_isolates_identity_from_control(self):
        document = yaml.safe_load((ROOT / "infra" / "compose.paper.yaml").read_text(encoding="utf-8"))
        services = document["services"]
        networks = document["networks"]
        self.assertTrue(networks["world"]["internal"])
        self.assertTrue(networks["control"]["internal"])
        self.assertEqual(services["server"]["networks"]["world"]["ipv4_address"], "172.27.0.10")
        for idx, prefix in ((1, "172.24.0"), (2, "172.25.0"), (3, "172.26.0"), (4, "172.29.0")):
            identity = services[f"identity{idx}"]
            self.assertNotIn("control", identity["networks"])
            self.assertNotIn("ports", identity)
            self.assertNotIn("VIEWER_PROXY_PORT", identity["environment"])
            self.assertNotIn("VIEWER_TARGET", identity["environment"])
            self.assertEqual(identity["networks"][f"worker{idx}"]["ipv4_address"], f"{prefix}.10")
            launcher = services[f"launcher{idx}"]
            self.assertEqual(launcher["environment"]["WORKER_VIEWER_PORT"], "0")
            self.assertIn("minecraft-harness-worker:research", launcher["environment"]["WORKER_SANDBOX_IMAGE"])
            self.assertNotIn(":viewer", launcher["environment"]["WORKER_SANDBOX_IMAGE"])
            self.assertEqual(launcher["environment"]["WORKER_NETWORK"], f"${{HARNESS_PROJECT:-minecraft-paper}}_worker{idx}")
            self.assertEqual(launcher["environment"]["WORKER_MC_HOST"], f"{prefix}.10")
            self.assertEqual(launcher["environment"]["WORKER_IP"], f"{prefix}.11")
            bot = services[f"bot{idx}"]
            self.assertEqual(bot["networks"], ["control"])
            self.assertNotIn("ports", bot)
        relay = services["rpc-relay"]
        self.assertEqual(set(relay["networks"]), {"rpc", "control"})

    def test_render_compose_podman_and_hardened_defaults(self):
        rendered = render_compose(ROOT / "infra" / "compose.paper.yaml", 4, "mc-podman-test", engine="podman", slot=1, uid=1004)
        self.assertEqual(rendered["x-podman"], {"in_pod": False})
        self.assertTrue(rendered["networks"]["control"]["internal"])
        self.assertNotIn("rpc-relay", rendered["services"])
        self.assertNotIn("launcher1", rendered["services"])
        self.assertIn("x-mc-launchers", rendered)
        for idx in range(1, 5):
            identity = rendered["services"][f"identity{idx}"]
            self.assertNotIn("control", identity["networks"])
            self.assertNotIn("ports", identity)
            self.assertTrue(identity["networks"][f"worker{idx}"]["ipv4_address"].endswith(".10"))
            self.assertNotIn("driver_opts", rendered["networks"][f"worker{idx}"])
            bot = rendered["services"][f"bot{idx}"]
            self.assertEqual(bot["networks"], ["control"])
            self.assertEqual(bot["ports"], [f"127.0.0.1:{34100 + 10 + idx}:3001"])
            self.assertIn("unix:///run/mc-launcher/worker.sock", bot["environment"]["WORKER_ENDPOINTS_JSON"])


class PodmanDeploymentProvenanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_deployment_accepts_podman_cni_and_identity_off_control(self):
        from minecraft_harness.container_runtime import (
            ContainerEngine,
            normalize_podman_container_inspect,
            normalize_podman_image_inspect,
            normalize_podman_network_inspect,
        )
        raw_server_img = '1' * 64
        raw_worker_img = '3' * 64
        raw_control_img = '4' * 64
        cids = {name: container_id(name) for name in ('p-server', 'p-worker', 'p-identity', 'p-bot1')}
        podman_caps = [
            'CAP_AUDIT_WRITE', 'CAP_CHOWN', 'CAP_DAC_OVERRIDE', 'CAP_FOWNER', 'CAP_FSETID',
            'CAP_KILL', 'CAP_MKNOD', 'CAP_NET_BIND_SERVICE', 'CAP_NET_RAW', 'CAP_SETFCAP',
            'CAP_SETGID', 'CAP_SETPCAP', 'CAP_SETUID', 'CAP_SYS_CHROOT',
        ]
        def raw_ctr(name, img, *, service=None, nets=None, mounts=None):
            return {
                'Id': cids[name], 'Name': name, 'Image': img, 'EffectiveCaps': None,
                'Config': {
                    'Image': name + ':tag', 'User': '1004:1004',
                    'Labels': {'com.docker.compose.project': 'p-proj', 'com.docker.compose.service': service} if service else {},
                    'Env': [
                        'DEEPSEEK_API_KEY=must-never-leak',
                        'ALLOWED_USERNAME=alice',
                        'GAME_CHAT=true',
                        'MC_HOST=server',
                        'MC_PORT=25565',
                    ],
                },
                'HostConfig': {
                    'ReadonlyRootfs': True, 'Privileged': False, 'CapDrop': podman_caps, 'CapAdd': [],
                    'SecurityOpt': ['no-new-privileges'], 'Memory': 536870912, 'PidsLimit': 64, 'NanoCpus': 1000000000,
                    'NetworkMode': 'bridge', 'PidMode': 'private', 'IpcMode': 'private',
                },
                'NetworkSettings': {'Networks': nets or {}, 'Ports': {}},
                'Mounts': mounts if mounts is not None else [],
            }
        cni_net = {
            'cniVersion': '0.4.0', 'name': 'p-proj_worker1',
            'plugins': [{
                'type': 'bridge', 'bridge': 'cni-podman1', 'isGateway': False, 'ipMasq': False,
                'ipam': {'type': 'host-local', 'ranges': [[{'subnet': '10.104.22.0/24'}]]},
            }],
        }
        async def inspect(kind, identity):
            if kind == 'project':
                return {'container_ids': [cids['p-server'], cids['p-identity'], cids['p-bot1']]}
            if kind == 'image':
                return normalize_podman_image_inspect({'Id': identity.removeprefix('sha256:'), 'RepoDigests': [], 'Os': 'linux', 'Architecture': 'amd64'})
            if kind == 'network':
                return normalize_podman_network_inspect(
                    cni_net, peer_containers={cids['p-worker']: {}, cids['p-identity']: {}}
                )
            by_id = {v: k for k, v in cids.items()}
            name = by_id.get(identity, identity)
            if name == 'p-server':
                return normalize_podman_container_inspect(raw_ctr('p-server', raw_server_img, service='server', nets={'p-proj_world': {'IPAddress': '10.104.20.10'}}))
            if name == 'p-identity':
                # Hardened topology: identity is ONLY on worker1 + world, NEVER on control, zero published ports!
                return normalize_podman_container_inspect(raw_ctr('p-identity', raw_control_img, service='identity1', nets={'p-proj_worker1': {'IPAddress': '10.104.22.10'}, 'p-proj_world': {'IPAddress': '10.104.20.11'}}))
            if name == 'p-bot1':
                return normalize_podman_container_inspect(raw_ctr('p-bot1', raw_control_img, service='bot1', nets={'p-proj_control': {'IPAddress': '10.104.21.10'}}))
            return normalize_podman_container_inspect(raw_ctr('p-worker', raw_worker_img, nets={'p-proj_worker1': {'IPAddress': '10.104.22.11'}}, mounts=[]))

        config = {'runtime': {'mode': 'minecraft', 'container_runtime': 'podman'},
                  'experiment': {'profile': 'paper_aligned'},
                  'server': {'managed_container': 'p-server'}, 'collaboration': {'game_chat': True}}
        session = {'agent_id': 'alice', 'username': 'alice', 'run_id': 'run1', 'session_id': 's1',
                   'world_epoch': 1, 'runtime_epoch': 1, 'worker_transport': 'remote',
                   'native_sandbox': {'native_filter': True, 'version': 1},
                   'execution_boundary': {'image_id': raw_worker_img, 'network': 'p-proj_worker1', 'identity_bound': True, 'separate_container': True}}
        with patch('minecraft_harness.deployment.resolve_container_engine', return_value=ContainerEngine('podman', '/usr/bin/podman')), \
             patch('minecraft_harness.deployment._docker_projection', AsyncMock(side_effect=inspect)):
            result = await capture_deployment(config, {'alice': session}, {}, run_id='run1')
        self.assertTrue(result['verified'])
        self.assertEqual(result['container_runtime'], 'podman')
        self.assertEqual(result['worker_networks']['p-proj_worker1']['gateway_mode_ipv4'], 'isolated_cni')
        self.assertNotIn('p-proj_control', result['project_containers']['p-identity']['networks'])
        self.assertNotIn('must-never-leak', json.dumps(result))


class PaperScaleOverrideTests(unittest.TestCase):
    def test_paper_scale_override_allows_eight_agents_explicitly(self):
        with self.assertRaises(DeploymentGenerationError):
            resolve_mode(8, "paper")
        self.assertEqual(resolve_mode(8, "paper", allow_paper_scale=True), "paper")
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = render_config(
                ROOT / "configs" / "paper" / "minecraft-paper-runner-20261022.yaml",
                8, "paper8-test", mode="paper", allow_paper_scale=True,
                server_data_dir=root / "data",
                config_path=root / "config.yaml",
                wall_time_minutes=5, total_model_calls=200)
            self.assertEqual(config["experiment"]["profile"], "paper_aligned")
            self.assertTrue(config["experiment"]["paper_scale_override"])
            self.assertEqual(config["agents"]["count"], 8)
            self.assertEqual(config["runtime"]["lifecycle"], "paper_aligned")
            self.assertTrue(config["agents"]["paper_single_program"])
