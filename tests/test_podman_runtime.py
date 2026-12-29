"""Tests for Rootless Podman 3.4.4 runtime, stack orchestrator, config, proxy, and onboarding."""
from __future__ import annotations

import asyncio
import http.client
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import yaml

from minecraft_harness.agents.tools import WorkspaceTools
from minecraft_harness.config import load_config, validate_config
from minecraft_harness.container_runtime import (
    ContainerEngine,
    ContainerRuntimeError,
    caps_dropped_all,
    heal_podman_cni_conflist,
    is_fsize_ulimit,
    is_not_found_error,
    normalize_image_id,
    normalize_podman_container_inspect,
    normalize_podman_image_inspect,
    normalize_podman_network_inspect,
    parse_podman_version,
    resolve_container_engine,
)
from minecraft_harness.deployment_generation import (
    bot_port,
    control_subnet,
    render_compose,
    render_config,
    render_env,
    slot_base_port,
    viewer_port,
    worker_subnet,
    world_subnet,
)
from minecraft_harness.podman_stack import (
    expand_compose_string,
    parse_env_file,
    stack_down,
    stack_status,
    stack_up,
)

ROOT = Path(__file__).resolve().parents[1]


class ContainerEngineContractTests(unittest.TestCase):
    def test_docker_and_podman_engine_methods(self):
        docker = ContainerEngine("docker", "/usr/bin/docker")
        podman = ContainerEngine("podman", "/usr/bin/podman")

        self.assertEqual(docker.kind, "docker")
        self.assertEqual(podman.kind, "podman")
        self.assertEqual(docker.user_args(1004, 1004), ["--user", "1004:1004"])
        self.assertEqual(podman.user_args(1004, 1004), ["--userns=keep-id", "--user", "1004:1004"])
        self.assertEqual(docker.readonly_args(), ["--read-only"])
        self.assertEqual(podman.readonly_args(), ["--read-only", "--read-only-tmpfs=false"])
        self.assertEqual(docker.default_egress_network(), "bridge")
        self.assertEqual(podman.default_egress_network(), "podman")
        # Explicit absolute engine.binary takes precedence over shutil.which(engine.kind).
        with patch("minecraft_harness.container_runtime.shutil.which", return_value="/usr/bin/podman"):
            self.assertEqual(
                ContainerEngine("podman", "/custom/bin/podman").resolved_binary(),
                "/custom/bin/podman",
            )
            self.assertEqual(
                ContainerEngine("podman", "podman").resolved_binary(),
                "/usr/bin/podman",
            )

        dirty_env = {
            "PATH": "/usr/bin",
            "DOCKER_HOST": "unix:///tmp/d.sock",
            "HOME": "/home/logan",
            "XDG_RUNTIME_DIR": "/run/user/1004",
            "XDG_CONFIG_HOME": "/home/logan/.config",
            "XDG_DATA_HOME": "/home/logan/.local/share",
            "CONTAINER_HOST": "unix:///run/user/1004/podman/podman.sock",
            "CONTAINERS_CONF": "/etc/containers/containers.conf",
            "CONTAINERS_STORAGE_CONF": "/etc/containers/storage.conf",
            "TMPDIR": "/tmp",
            "DEEPSEEK_API_KEY": "sk-secret",
            "BOT1_ADMIN_TOKEN": "bot-secret",
        }
        d_env = docker.env(dirty_env)
        self.assertEqual(set(d_env), {"PATH", "DOCKER_HOST"})
        p_env = podman.env(dirty_env)
        self.assertNotIn("DEEPSEEK_API_KEY", p_env)
        self.assertNotIn("BOT1_ADMIN_TOKEN", p_env)
        self.assertNotIn("DOCKER_HOST", p_env)
        for key in (
            "PATH", "HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "CONTAINER_HOST", "CONTAINERS_CONF", "CONTAINERS_STORAGE_CONF", "TMPDIR",
        ):
            self.assertEqual(p_env[key], dirty_env[key])

    def test_resolution_order_for_auto_explicit_and_fail_closed(self):
        def fake_which(name, path=None):
            return {"docker": "/usr/bin/docker", "podman": "/usr/bin/podman"}.get(name)

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Explicit env wins over config and auto heuristics.
            with patch("minecraft_harness.container_runtime.shutil.which", side_effect=fake_which), \
                 patch("minecraft_harness.container_runtime._docker_socket_accessible", return_value=True):
                eng = resolve_container_engine(
                    {"runtime": {"container_runtime": "docker"}},
                    env={"PATH": "/usr/bin", "CONTAINER_ENGINE": "podman"},
                    cwd=tmp,
                )
                self.assertEqual(eng.kind, "podman")

                # Explicit config wins when CONTAINER_ENGINE unset.
                eng_cfg = resolve_container_engine(
                    {"runtime": {"container_runtime": "podman"}},
                    env={"PATH": "/usr/bin"},
                    cwd=tmp,
                )
                self.assertEqual(eng_cfg.kind, "podman")

                # Auto selects docker when docker socket accessible and no worktree hint.
                eng_auto_docker = resolve_container_engine({}, env={"PATH": "/usr/bin"}, cwd=tmp)
                self.assertEqual(eng_auto_docker.kind, "docker")

                # Auto selects podman when SLOT_BASE_PORT is present.
                eng_slot = resolve_container_engine({}, env={"PATH": "/usr/bin", "SLOT_BASE_PORT": "34100"}, cwd=tmp)
                self.assertEqual(eng_slot.kind, "podman")

                # Auto selects podman when .env.worktree exists.
                (Path(tmp) / ".env.worktree").write_text("SLOT_BASE_PORT=34100\n", encoding="utf-8")
                eng_wt = resolve_container_engine({}, env={"PATH": "/usr/bin"}, cwd=tmp)
                self.assertEqual(eng_wt.kind, "podman")

            # Auto selects podman when docker.sock is inaccessible.
            with patch("minecraft_harness.container_runtime.shutil.which", side_effect=fake_which), \
                 patch("minecraft_harness.container_runtime._docker_socket_accessible", return_value=False):
                eng_no_sock = resolve_container_engine({}, env={"PATH": "/usr/bin"}, cwd="/tmp")
                self.assertEqual(eng_no_sock.kind, "podman")

            # Fail closed when neither binary exists.
            with patch("minecraft_harness.container_runtime.shutil.which", return_value=None):
                with self.assertRaisesRegex(ContainerRuntimeError, "No usable container runtime"):
                    resolve_container_engine({}, env={"PATH": "/nonexistent"}, cwd="/tmp")


class Podman344NormalizationTests(unittest.TestCase):
    def test_helpers_and_cni_conflist_self_heal(self):
        raw_hex = "a" * 64
        self.assertEqual(normalize_image_id(raw_hex), "sha256:" + raw_hex)
        self.assertEqual(normalize_image_id("sha256:" + raw_hex), "sha256:" + raw_hex)
        self.assertTrue(is_fsize_ulimit({"Name": "fsize"}))
        self.assertTrue(is_fsize_ulimit({"Name": "RLIMIT_FSIZE"}))
        self.assertFalse(is_fsize_ulimit({"Name": "RLIMIT_NOFILE"}))
        self.assertTrue(is_not_found_error('Error: error inspecting object: no such object: "foo"'))
        self.assertTrue(is_not_found_error("Error: No such container: foo"))
        self.assertFalse(is_not_found_error("permission denied"))
        self.assertEqual(parse_podman_version("podman version 3.4.4"), (3, 4, 4))

        self.assertTrue(caps_dropped_all(["ALL"]))
        self.assertFalse(caps_dropped_all(["ALL"], cap_add=["NET_ADMIN"]))
        self.assertTrue(caps_dropped_all(
            ["CAP_AUDIT_WRITE", "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_FSETID",
             "CAP_KILL", "CAP_MKNOD", "CAP_NET_BIND_SERVICE", "CAP_NET_RAW", "CAP_SETFCAP",
             "CAP_SETGID", "CAP_SETPCAP", "CAP_SETUID", "CAP_SYS_CHROOT"],
            cap_add=[],
            effective_caps=None,
            engine_kind="podman",
        ))

        with tempfile.TemporaryDirectory() as tmp:
            cni_dir = Path(tmp)
            conflist = cni_dir / "mc_worker1.conflist"
            # Realistic Podman 3.4.4 `network create --internal` conflist retains
            # cniVersion 1.0.0 plus range gateway and 0.0.0.0/0 default route.
            internal_doc = {
                "cniVersion": "1.0.0",
                "name": "mc_worker1",
                "plugins": [{
                    "type": "bridge",
                    "bridge": "cni-podman1",
                    "isGateway": False,
                    "ipMasq": False,
                    "ipam": {
                        "type": "host-local",
                        "routes": [{"dst": "0.0.0.0/0"}, {"dst": "::/0"}],
                        "ranges": [[{"subnet": "10.219.98.0/24", "gateway": "10.219.98.1"}]],
                    },
                }],
            }
            conflist.write_text(json.dumps(internal_doc), encoding="utf-8")
            self.assertFalse(heal_podman_cni_conflist("mc_worker1", cni_dir=cni_dir, podman_version=(4, 5, 0)))
            self.assertEqual(json.loads(conflist.read_text())["cniVersion"], "1.0.0")
            self.assertTrue(heal_podman_cni_conflist("mc_worker1", cni_dir=cni_dir, podman_version=(3, 4, 4)))
            healed = json.loads(conflist.read_text())
            self.assertEqual(healed["cniVersion"], "0.4.0")
            healed_ipam = healed["plugins"][0]["ipam"]
            self.assertNotIn("routes", healed_ipam)
            self.assertNotIn("gateway", healed_ipam["ranges"][0][0])
            # Healed internal conflist must pass normalize_podman_network_inspect -> Internal=True, no Gateway.
            normalized = normalize_podman_network_inspect(healed)
            self.assertTrue(normalized["Internal"])
            self.assertFalse(normalized["EnableIPv6"])
            self.assertFalse(normalized["PodmanCNI"]["default_routes"])
            self.assertEqual(normalized["IPAM"], [{"Subnet": "10.219.98.0/24"}])
            # Second call is idempotent.
            self.assertFalse(heal_podman_cni_conflist("mc_worker1", cni_dir=cni_dir, podman_version=(3, 4, 4)))

            # Already-0.4.0 internal conflist with stale gateway/default-route is still healed.
            stale_040 = cni_dir / "mc_worker2.conflist"
            stale_040.write_text(json.dumps({**internal_doc, "cniVersion": "0.4.0", "name": "mc_worker2"}), encoding="utf-8")
            self.assertTrue(heal_podman_cni_conflist("mc_worker2", cni_dir=cni_dir, podman_version=(3, 4, 4)))
            self.assertTrue(normalize_podman_network_inspect(json.loads(stale_040.read_text()))["Internal"])

            # Non-internal bridge keeps gateway and default route when upgrading cniVersion.
            ext_net = cni_dir / "mc_ext.conflist"
            ext_net.write_text(json.dumps({
                "cniVersion": "1.0.0",
                "name": "mc_ext",
                "plugins": [{
                    "type": "bridge", "bridge": "cni-podman9", "isGateway": True, "ipMasq": True,
                    "ipam": {
                        "type": "host-local",
                        "routes": [{"dst": "0.0.0.0/0"}],
                        "ranges": [[{"subnet": "10.219.99.0/24", "gateway": "10.219.99.1"}]],
                    },
                }],
            }), encoding="utf-8")
            self.assertTrue(heal_podman_cni_conflist("mc_ext", cni_dir=cni_dir, podman_version=(3, 4, 4)))
            ext_healed = json.loads(ext_net.read_text())
            self.assertEqual(ext_healed["cniVersion"], "0.4.0")
            self.assertEqual(ext_healed["plugins"][0]["ipam"]["routes"], [{"dst": "0.0.0.0/0"}])
            self.assertEqual(ext_healed["plugins"][0]["ipam"]["ranges"][0][0]["gateway"], "10.219.99.1")

            # Symlinks are never overwritten.
            target = cni_dir / "real.json"
            target.write_text('{"cniVersion":"1.0.0"}', encoding="utf-8")
            link = cni_dir / "bad_link.conflist"
            link.symlink_to(target)
            self.assertFalse(heal_podman_cni_conflist("bad_link", cni_dir=cni_dir, podman_version=(3, 4, 4)))
            self.assertEqual(json.loads(target.read_text())["cniVersion"], "1.0.0")

    def test_podman_container_inspect_strips_all_secrets_and_network_validates_cni(self):
        projected = normalize_podman_container_inspect({
            "Id": "b" * 64,
            "Name": "mc-identity1",
            "Image": "c" * 64,
            "EffectiveCaps": None,
            "Config": {
                "Image": "control:research",
                "User": "1004:1004",
                "Labels": {"com.docker.compose.project": "mc", "com.docker.compose.service": "identity1"},
                "Env": ["DEEPSEEK_API_KEY=sk-top-secret", "TOKEN=bot-secret", "ALLOWED_USERNAME=player1", "MC_HOST=server"],
            },
            "HostConfig": {"ReadonlyRootfs": True, "Privileged": False, "CapDrop": ["ALL"], "CapAdd": []},
            "NetworkSettings": {"Networks": {}, "Ports": {}},
            "Mounts": [],
        })
        blob = json.dumps(projected)
        self.assertNotIn("sk-top-secret", blob)
        self.assertNotIn("bot-secret", blob)
        self.assertEqual(projected["Image"], "sha256:" + "c" * 64)
        self.assertEqual(projected["AllowedUsername"], "ALLOWED_USERNAME=player1")

        good_net = normalize_podman_network_inspect({
            "cniVersion": "0.4.0",
            "name": "mc_worker1",
            "plugins": [{
                "type": "bridge", "bridge": "cni-podman1", "isGateway": False, "ipMasq": False,
                "ipam": {"type": "host-local", "ranges": [[{"subnet": "10.104.22.0/24"}]]},
            }],
        })
        self.assertTrue(good_net["Internal"])
        self.assertFalse(good_net["EnableIPv6"])
        self.assertFalse(good_net["PodmanCNI"]["is_gateway"])
        self.assertFalse(good_net["PodmanCNI"]["ip_masq"])

        bad_gw_net = normalize_podman_network_inspect({
            "cniVersion": "0.4.0",
            "name": "mc_worker1",
            "plugins": [{
                "type": "bridge", "bridge": "cni-podman1", "isGateway": True, "ipMasq": True,
                "ipam": {"type": "host-local", "routes": [{"dst": "0.0.0.0/0"}], "ranges": [[{"subnet": "10.104.22.0/24", "gateway": "10.104.22.1"}]]},
            }],
        })
        self.assertFalse(bad_gw_net["Internal"])
        self.assertTrue(bad_gw_net["PodmanCNI"]["is_gateway"])


class PodmanStackOrchestratorTests(unittest.TestCase):
    def test_stack_up_and_down_orchestrate_hardened_podman_topology(self):
        with tempfile.TemporaryDirectory(prefix="mcstack-", dir="/tmp") as tmp:
            root = Path(tmp)
            compose_path = root / "compose.yaml"
            env_path = root / "stack.env"
            cni_dir = root / "cni"
            cni_dir.mkdir()
            runtime_dir = root / "run"
            runtime_dir.mkdir(mode=0o700)

            compose_doc = render_compose(
                ROOT / "infra" / "compose.paper.yaml", 2, "mc-pstack", mode="strict",
                engine="podman", slot=1, uid=1004,
            )
            compose_path.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
            env_path.write_text(
                render_env(2, "mc-pstack", server_data_dir=root / "server-data", engine="podman", slot=1, uid=1004, accept_eula=True),
                encoding="utf-8",
            )

            commands: list[list[str]] = []

            def fake_run(cmd, *, env, timeout_s=60.0, check=True):
                commands.append(cmd)
                if cmd[1] == "--version":
                    return subprocess.CompletedProcess(cmd, 0, "podman version 3.4.4\n", "")
                if cmd[1:3] == ["network", "exists"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                if cmd[1:3] == ["network", "create"]:
                    net_name = cmd[-1]
                    (cni_dir / f"{net_name}.conflist").write_text(
                        json.dumps({"cniVersion": "1.0.0", "name": net_name, "plugins": []}),
                        encoding="utf-8",
                    )
                    return subprocess.CompletedProcess(cmd, 0, net_name + "\n", "")
                if cmd[1] == "inspect":
                    return subprocess.CompletedProcess(cmd, 0, "false\n", "")
                if cmd[1] == "ps" and "--format" in cmd:
                    fmt = cmd[cmd.index("--format") + 1]
                    if fmt == "{{.Names}}|{{.Status}}":
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            "mc-pstack-server|Up 12 seconds\nmc-pstack-bot1|Up 10 seconds\n",
                            "",
                        )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            spawned_launchers: list[dict] = []

            def fake_spawn(**kwargs):
                sock_dir = kwargs["state_root"] / f"p{kwargs['index']}"
                sock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                sock_path = sock_dir / "worker.sock"
                sock_path.touch()
                info = {
                    "agent": kwargs["player"],
                    "index": kwargs["index"],
                    "pid": 999990 + kwargs["index"],
                    "socket_dir": str(sock_dir),
                    "socket_path": str(sock_path),
                    "log_path": str(kwargs["state_root"] / f"launcher{kwargs['index']}.log"),
                }
                spawned_launchers.append({**kwargs, **info})
                return info

            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin"),
                "HOME": str(root),
                "XDG_RUNTIME_DIR": str(runtime_dir),
                "XDG_CONFIG_HOME": str(root),
            }
            engine = ContainerEngine("podman", "/usr/bin/podman")
            with patch("minecraft_harness.podman_stack._run_cmd", side_effect=fake_run), \
                 patch("minecraft_harness.podman_stack._spawn_host_worker_launcher", side_effect=fake_spawn), \
                 patch("minecraft_harness.container_runtime.default_podman_cni_dir", return_value=cni_dir):
                manifest = stack_up(compose_path, project="mc-pstack", env_file=env_path, engine=engine, base_env=base_env)

            # Verify CNI 0.4.0 self-heal ran for all networks.
            for net_name in ("mc-pstack_world", "mc-pstack_control", "mc-pstack_worker1", "mc-pstack_worker2"):
                data = json.loads((cni_dir / f"{net_name}.conflist").read_text())
                self.assertEqual(data["cniVersion"], "0.4.0")

            # Verify identity1/2 are NEVER connected to control, have --add-host server:<world>.10, and zero -p ports.
            identity_runs = [c for c in commands if c[1] == "run" and any("identity" in arg for arg in c)]
            self.assertEqual(len(identity_runs), 2)
            for cmd in identity_runs:
                self.assertNotIn("mc-pstack_control", cmd)
                self.assertNotIn("-p", cmd)
                self.assertIn("--add-host", cmd)
                self.assertIn("--read-only-tmpfs=false", cmd)
            connects = [c for c in commands if c[1:3] == ["network", "connect"]]
            self.assertEqual(len(connects), 2)
            self.assertTrue(all(c[3] == "mc-pstack_world" for c in connects))

            # Verify server keeps --userns=keep-id for bind-mounted world data.
            server_runs = [c for c in commands if c[1] == "run" and "mc-pstack-server" in c]
            self.assertEqual(len(server_runs), 1)
            self.assertIn("--userns=keep-id", server_runs[0])

            # Verify bot1/2 run on internal control as non-root 1000:1000 (without
            # --userns=keep-id, which breaks CNI -p on Podman 3.4.4), prepare the
            # per-agent launcher socket via podman unshare chown 0:1000 + 0750/0660,
            # and keep tokens out of argv via --env-file.
            bot_runs = [c for c in commands if c[1] == "run" and any("mc-pstack-bot" in arg for arg in c)]
            self.assertEqual(len(bot_runs), 2)
            for cmd in bot_runs:
                self.assertIn("mc-pstack_control", cmd)
                self.assertNotIn("--userns=keep-id", cmd)
                self.assertEqual(cmd[cmd.index("--user") + 1], "1000:1000")
                self.assertIn("--env-file", cmd)
                self.assertNotIn("BOT1_ADMIN_TOKEN", " ".join(cmd))
                self.assertIn("-p", cmd)

            unshare_chowns = [c for c in commands if c[1:4] == ["unshare", "chown", "0:1000"]]
            self.assertEqual(len(unshare_chowns), 2)
            for item in spawned_launchers:
                self.assertEqual(stat.S_IMODE(Path(item["socket_dir"]).stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(Path(item["socket_path"]).stat().st_mode), 0o660)

            # Verify host-side daemonless launchers received Podman topology, nproc limit, airbags, and .10/.11 IPs.
            self.assertEqual(len(spawned_launchers), 2)
            self.assertTrue(all(item["identity_ip"].endswith(".10") for item in spawned_launchers))
            self.assertTrue(all(item["worker_ip"].endswith(".11") for item in spawned_launchers))
            self.assertTrue(all(item["viewer_port"] == 0 for item in spawned_launchers))
            self.assertTrue(all(item["nproc_limit"] == 256 for item in spawned_launchers))
            for item in spawned_launchers:
                self.assertEqual(item["airbag_env"], {
                    "PHYSICS_GUARD": "1",
                    "PATHFINDER_REJECTION_GUARD": "1",
                    "SOFT_RESET_ENABLED": "1",
                    "ATTACK_GUARD_MODE": "anti_kick",
                })

            with patch("minecraft_harness.podman_stack._run_cmd", side_effect=fake_run):
                status = stack_status(project="mc-pstack", engine=engine, base_env=base_env)
                self.assertEqual(status["project"], "mc-pstack")
                self.assertEqual(status["containers"], [
                    {"name": "mc-pstack-server", "status": "Up 12 seconds"},
                    {"name": "mc-pstack-bot1", "status": "Up 10 seconds"},
                ])
                down = stack_down(project="mc-pstack", engine=engine, base_env=base_env)
                self.assertEqual(down["project"], "mc-pstack")
                self.assertFalse(Path(manifest["state_dir"]).exists())
            reset_chowns = [c for c in commands if c[1:5] == ["unshare", "chown", "-R", "0:0"]]
            self.assertEqual(len(reset_chowns), 1)
            self.assertEqual(reset_chowns[0][5], manifest["state_dir"])


class ConfigAndSlotGenerationTests(unittest.TestCase):
    def test_config_validates_new_runtime_and_storage_keys_and_checked_in_configs(self):
        cfg = validate_config({
            "runtime": {
                "container_runtime": "podman",
                "runner_container_network": "podman",
                "runner_egress": "model_only",
            },
            "storage": {"pi_artifact_global_max_bytes": 1024 * 1024},
        })
        self.assertEqual(cfg["runtime"]["container_runtime"], "podman")
        self.assertEqual(cfg["runtime"]["runner_container_network"], "podman")
        self.assertEqual(cfg["runtime"]["runner_egress"], "model_only")
        self.assertEqual(cfg["storage"]["pi_artifact_global_max_bytes"], 1024 * 1024)

        for bad in (
            {"runtime": {"container_runtime": "lxc"}},
            {"runtime": {"runner_egress": "tor"}},
            {"runtime": {"runner_container_network": "host"}},
            {"storage": {"pi_artifact_global_max_bytes": 100}},
            {"storage": {"pi_artifact_global_max_bytes": 200 * 1024 ** 3}},
        ):
            with self.assertRaises(ValueError):
                validate_config(bad)

        # P0-11: deepseek-api-smoke.yaml must now pass load_config()!
        smoke = load_config(ROOT / "configs" / "smoke" / "deepseek-api-smoke.yaml")
        self.assertGreaterEqual(smoke["model"]["max_request_bytes"], 32000 * 3 + 65536)

        # Paper runner config has viewer_ports OFF by default and 54h background TTL.
        paper = load_config(ROOT / "configs" / "paper" / "minecraft-paper-runner-20261022.yaml")
        self.assertEqual(paper["runtime"]["viewer_ports"], {})
        self.assertEqual(paper["runtime"]["max_background_ttl_ms"], 194400000)

    def test_slot_subnets_and_ports_never_overlap_across_slots_and_uids(self):
        all_nets = []
        for slot in range(10):
            base = slot_base_port(slot, uid=1004)
            self.assertEqual(base, 34000 + slot * 100)
            self.assertEqual(bot_port(1, slot_base=base), base + 11)
            self.assertEqual(viewer_port(1, 4, slot_base=base), base + 41)
            slot_nets = [
                ipaddress.ip_network(world_subnet(slot=slot, uid=1004)),
                ipaddress.ip_network(control_subnet(slot=slot, uid=1004)),
                *(ipaddress.ip_network(worker_subnet(i, slot=slot, uid=1004)) for i in range(1, 17)),
            ]
            all_nets.extend(slot_nets)
        self.assertEqual(len(all_nets), len(set(all_nets)))
        for idx, net in enumerate(all_nets):
            for other in all_nets[idx + 1:]:
                self.assertFalse(net.overlaps(other), (net, other))

    def test_prepare_deployment_random_seed_viewer_off_and_opt_in_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "env1"
            cmd = [
                sys.executable, str(ROOT / "scripts" / "prepare_deployment.py"),
                "--agents", "4", "--project", "mc-rand-test", "--engine", "podman", "--slot", "2",
                "--compose-output", str(root / "compose.yaml"),
                "--config-output", str(root / "config.yaml"),
                "--env-output", str(env_file),
                "--server-data", str(root / "data"),
            ]
            res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("viewer=off", res.stdout)
            self.assertIn("mc-harness stack up", res.stdout)
            cfg = yaml.safe_load((root / "config.yaml").read_text())
            self.assertEqual(cfg["runtime"]["viewer_ports"], {})
            self.assertEqual(cfg["runtime"]["container_runtime"], "podman")
            self.assertEqual(cfg["runtime"]["runner_container_network"], "podman")
            env_vars = parse_env_file(env_file)
            self.assertNotEqual(env_vars["MC_SEED"], "42")
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

            # Opt-in --enable-viewer emits warning and populates viewer_ports.
            res_v = subprocess.run(cmd + ["--enable-viewer", "--force"], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res_v.returncode, 0, res_v.stderr)
            self.assertIn("WARNING: --enable-viewer", res_v.stderr)
            cfg_v = yaml.safe_load((root / "config.yaml").read_text())
            self.assertEqual(len(cfg_v["runtime"]["viewer_ports"]), 4)


class WebSearchProxySecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("web_search_proxy", ROOT / "infra" / "web-search-proxy.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.mod = module

    def test_import_does_not_bind_and_hardened_http_and_parsing(self):
        self.assertEqual(self.mod.DEFAULT_PORT, 8898)
        # Verify HTML unescape + scheme filtering (rejects javascript: and file:).
        sample = (
            '<li class="b_algo"><h2><a href="https://example.com/a?x=1&amp;y=2">Good &amp; Safe</a></h2><p>desc</p></li>'
            '<li class="b_algo"><h2><a href="javascript:alert(1)">XSS</a></h2><p>bad</p></li>'
            '<li class="b_algo"><h2><a href="file:///etc/passwd">Local</a></h2><p>bad</p></li>'
        )
        parsed = self.mod.parse_results(sample)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["url"], "https://example.com/a?x=1&y=2")
        self.assertEqual(parsed[0]["title"], "Good & Safe")

        # Verify httpx 0.28+ `proxy=` works with MockTransport and redirects are disabled.
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=sample))
        results = self.mod.search("minecraft", proxy="", transport=transport)
        self.assertEqual(len(results), 1)
        redir_transport = httpx.MockTransport(lambda req: httpx.Response(302, headers={"Location": "http://127.0.0.1:8899/"}))
        with self.assertRaises(RuntimeError):
            self.mod.search("minecraft", proxy="", transport=redir_transport)

        # Verify HTTP server security controls (auth, Host, Origin, Content-Type, sanitized errors).
        token = "test-search-token-0123456789"
        def fail_search(_q):
            raise RuntimeError("proxy http://user:secretpass@127.0.0.1:24448 failed")

        server = self.mod.create_server(port=0, token=token, search_fn=fail_search)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def req(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, resp.read().decode()
                finally:
                    conn.close()

            self.assertEqual(req("GET", "/health")[0], 200)
            self.assertEqual(req("GET", "/health", headers={"Host": "evil.example"})[0], 403)
            self.assertEqual(req("POST", "/search", '{"query":"mc"}', {"Content-Type": "application/json"})[0], 401)
            self.assertEqual(
                req("POST", "/search", '{"query":"mc"}', {
                    "Authorization": f"Bearer {token}", "Content-Type": "text/plain",
                })[0],
                415,
            )
            self.assertEqual(
                req("POST", "/search", '{"query":"mc"}', {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Origin": "https://evil.example",
                })[0],
                403,
            )
            code, body = req("POST", "/search", '{"query":"mc"}', {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            })
            self.assertEqual(code, 503)
            self.assertNotIn("secretpass", body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


@unittest.skipUnless(shutil.which("setsid") and shutil.which("timeout"), "requires setsid and timeout")
class WorkspaceShellTamperProtectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_pidfile_tampering_or_deletion_fences_container_and_never_kills_pid1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            shim = bin_dir / "docker"
            shim.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "assert args.pop(0) == 'exec'\n"
                "if args[0] == '--workdir': del args[:2]\n"
                "args.pop(0)\n"
                f"args = [str(Path({str(jobs_dir)!r}) / Path(x).name) if x.startswith('/tmp/harness-shell-') else x for x in args]\n"
                "os.setpgid(0, 0)\n"
                "os.execvp(args[0], args)\n",
                encoding="utf-8",
            )
            shim.chmod(0o700)
            ws = WorkspaceTools(
                root / "ws", shell_enabled=True, shell_container="fixture-ctr",
                engine=ContainerEngine("docker", str(shim)),
            )
            for malicious_cmd in (
                f"for f in {jobs_dir}/*.pid; do printf '1\\n' > \"$f\"; done",
                f"rm -f {jobs_dir}/*.pid",
            ):
                with self.subTest(cmd=malicious_cmd):
                    fence = AsyncMock()
                    with patch.dict(os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}), \
                         patch.object(ws, "_fence_workspace_container", fence):
                        with self.assertRaisesRegex(RuntimeError, "tampered|missing"):
                            await ws.shell(malicious_cmd, timeout_s=5)
                    fence.assert_awaited_once()


class HygieneAndOnboardingStaticTests(unittest.TestCase):
    def test_dockerignore_workspace_dockerfile_and_scripts_hygiene(self):
        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        for pattern in ("**/.env.*", "!**/.env.example", "mc-runs", "mc-logs", ".test-venv",
                        "infra/server-data-backups", "validation", "!infra/.cache/sandbox.so"):
            self.assertIn(pattern, dockerignore)

        ws_df = (ROOT / "infra" / "workspace.Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER node", ws_df)
        self.assertIn("python3-yaml", ws_df)

        for rel in (
            "run-paper.sh", "run-smoke.sh", "setup.sh",
            "scripts/ops/container_supervisor.sh", "scripts/ops/start_8agent_round.sh",
            "scripts/ops/wait_round_analysis.sh", "scripts/ops/monitor_containers.sh", "Makefile",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("/ssd_data/caizihao", text, rel)
            for nonexistent in ("install_gvisor.sh", "scripts/configure.py", "scripts/render_compose.py", "scripts/run.sh"):
                self.assertNotIn(nonexistent, text, f"{rel} still references {nonexistent}")

        # monitor_containers.sh must guard empty container ID list so `stats` never queries all host containers.
        mon_text = (ROOT / "scripts" / "ops" / "monitor_containers.sh").read_text(encoding="utf-8")
        self.assertIn('if [ -n "$ids" ]; then', mon_text)

        # Published Mineflayer default: bot Dockerfiles & setup.sh only patch pathfinder when PATCH_PATHFINDER=1.
        for rel in ("infra/bot.Dockerfile", "infra/bot.offline.Dockerfile", "setup.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("PATCH_PATHFINDER", text, rel)
            self.assertIn("canvas-shim.mjs", text, rel)

        # Compose templates default MC_SEED to empty (true random Vanilla world), never hardcoded 42.
        for rel in ("infra/compose.paper.yaml", "infra/compose.yaml"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("MC_SEED: ${MC_SEED:-}", text, rel)
            self.assertNotIn("MC_SEED: ${MC_SEED:-42}", text, rel)

        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("discover -s infra", makefile)
        self.assertIn("prctl_guard.c", makefile)

    def test_runner_manager_podman_engine_normalizes_bridge_network_and_flags(self):
        from minecraft_harness.runners import RunnerManager

        with tempfile.TemporaryDirectory(prefix="mcrp-", dir="/tmp") as tmp:
            root = Path(tmp)
            run_dir = root / "run"
            run_dir.mkdir()
            source = root / "repo"
            (source / "src" / "minecraft_harness").mkdir(parents=True)
            (source / "src" / "minecraft_harness" / "__init__.py").write_text("X = 1\n")
            cfg = validate_config({
                "agents": {"count": 1, "ids": ["player1"]},
                "runtime": {
                    "mode": "fake",
                    "runner_mode": "container",
                    "runner_runtime": "python",
                    "runner_container_shared_dir": str(root),
                },
            })
            # DEFAULTS sets runner_container_network="bridge"; under Podman
            # RunnerManager must normalize that to "podman".
            self.assertEqual(cfg["runtime"]["runner_container_network"], "bridge")
            specs = {"player1": {
                "schema_version": 1, "run_id": "run-podman-net", "agent_id": "player1",
                "role": "player", "state_root": str(run_dir / "agents" / "player1"),
                "shell_enabled": False, "heartbeat_s": 10,
                "agent_config": {"agent_id": "player1"}, "model": {"kind": "fake"},
            }}
            podman = ContainerEngine("podman", "/usr/bin/podman")
            host_env = {
                "PATH": "/usr/bin",
                "HOME": "/host/home/logan",
                "XDG_RUNTIME_DIR": "/run/user/1004",
                "CONTAINERS_CONF": "/etc/containers/containers.conf",
                "DEEPSEEK_API_KEY": "sk-never-in-cli",
                "ZHIZENGZENG_API_KEY": "sk-never-in-cli-2",
            }
            with patch("minecraft_harness.runners.resolve_container_engine", return_value=podman), \
                 patch.dict(os.environ, host_env, clear=True):
                mgr = RunnerManager(
                    run_dir=run_dir, config=cfg, specs=specs,
                    token_map={"tok-1234567890123456": {"agent_id": "player1", "role": "player"}},
                    service_handler=None,
                    # Simulates Supervisor._runner_environment stripping XDG/CONTAINERS and rewriting HOME.
                    runner_env={"PATH": "/usr/bin", "HOME": str(run_dir / "runners" / "home"),
                                "DEEPSEEK_API_KEY": "sk-never-in-cli"},
                    docker_bin="/usr/bin/podman",
                    container_source_root=source,
                )
                self.addCleanup(shutil.rmtree, mgr.rpc_dir, True)
                self.assertEqual(mgr.container_network, "podman")
                self.assertEqual(mgr._container_network_for("player1"), "podman")
                cli_env = mgr._container_cli_env()
                self.assertEqual(cli_env["HOME"], "/host/home/logan")
                self.assertEqual(cli_env["XDG_RUNTIME_DIR"], "/run/user/1004")
                self.assertEqual(cli_env["CONTAINERS_CONF"], "/etc/containers/containers.conf")
                self.assertNotIn("DEEPSEEK_API_KEY", cli_env)
                self.assertNotIn("ZHIZENGZENG_API_KEY", cli_env)
                # Active venv site-packages is discovered even when container_source_root has no .venv.
                if sys.prefix != sys.base_prefix:
                    self.assertIsNotNone(mgr.container_site_packages)
                    self.assertTrue(mgr.container_site_packages.is_dir())
            mgr.freeze_source_snapshot()
            spec_path = run_dir / "runners" / "player1.json"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text("{}")
            state_dir = run_dir / "agents" / "player1"
            state_dir.mkdir(parents=True, exist_ok=True)
            args = mgr._container_args("player1", spec_path, state_dir)
            self.assertIn("--userns=keep-id", args)
            self.assertIn("--user", args)
            self.assertIn("--read-only-tmpfs=false", args)
            self.assertEqual(args[args.index("--network") + 1], "podman")

    def test_supervisor_propagates_yaml_container_runtime_without_split_brain(self):
        from minecraft_harness.agents.loop import AgentLoop
        from minecraft_harness.observer.agent import ObserverAgent
        from minecraft_harness.recorder import Recorder
        from minecraft_harness.server import ServerControl
        from minecraft_harness.supervisor import Supervisor
        from minecraft_harness.workspaces import WorkspaceProvisioner

        podman = ContainerEngine("podman", "/custom/podman")
        with tempfile.TemporaryDirectory(prefix="mcsup-eng-", dir="/tmp") as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            cfg = validate_config({
                "agents": {"count": 1, "ids": ["player1"]},
                "runtime": {"mode": "fake", "container_runtime": "podman"},
            })
            sup = Supervisor(cfg, run_dir)
            with patch("minecraft_harness.container_runtime.resolve_container_engine", return_value=podman) as mock_res:
                engine = sup._container_engine()
            self.assertEqual(engine, podman)
            mock_res.assert_called_once_with(sup.config)

            recorder = Recorder(run_dir)
            self.addCleanup(recorder.close)
            srv = ServerControl(sup.config["server"], recorder, engine=engine)
            ws_prov = WorkspaceProvisioner(sup.config["workspace"], run_dir, run_id="r1", engine=engine)
            self.assertEqual(srv._engine(), podman)
            self.assertEqual(ws_prov._engine(), podman)

            loop = AgentLoop(
                {"agent_id": "player1", "goal": "Observe"},
                run_dir, recorder, None, None, None, None,
                container_engine=engine,
            )
            obs = ObserverAgent(
                {"agent_id": "observer"},
                run_dir, recorder, None, None,
                container_engine=engine,
            )
            self.assertEqual(loop.workspace._engine(), podman)
            self.assertEqual(obs.workspace._engine(), podman)

    def test_run_paper_and_container_supervisor_scripts_canonicalize_paths_and_user_flags(self):
        run_paper = (ROOT / "run-paper.sh").read_text(encoding="utf-8")
        self.assertIn('--userns=keep-id --user "$(id -u):$(id -g)"', run_paper)
        self.assertIn('CONFIG="$H/$CONFIG"', run_paper)
        self.assertIn('COMPOSE_FILE="$H/$COMPOSE_FILE"', run_paper)
        self.assertIn("CALLER_CONTAINER_ENGINE", run_paper)

        ctr_sup = (ROOT / "scripts" / "ops" / "container_supervisor.sh").read_text(encoding="utf-8")
        self.assertIn('CONFIG="$H/$CONFIG"', ctr_sup)
        self.assertIn('COMPOSE_FILE="$H/$COMPOSE_FILE"', ctr_sup)


if __name__ == "__main__":
    unittest.main()
