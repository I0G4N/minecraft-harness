"""Unit tests for opt-in ServerReplay (.mcpr) server support and validator."""
from __future__ import annotations

import importlib.util
import io
import json
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import yaml

from minecraft_harness.config import validate_config
from minecraft_harness.deployment_generation import (
    DeploymentGenerationError,
    REPLAY_JAVA_XMX,
    REPLAY_SERVER_IMAGE,
    render_compose,
    render_config,
)

ROOT = Path(__file__).resolve().parents[1]
INSPECT_PATH = ROOT / "scripts" / "tools" / "inspect_mcpr.py"
PATCH_PATH = ROOT / "infra" / "patch_server_replay.py"
LOCK_PATH = ROOT / "infra" / "replay-server-lock.json"
UPSTREAM_SR_JAR = ROOT / "infra" / ".cache" / "replay" / "upstream" / "ServerReplay-1.1.3+mc1.20.4.jar"
PATCHED_SR_JAR = ROOT / "infra" / ".cache" / "replay" / "mods" / "ServerReplay-1.1.3+mc1.20.4.jar"
SMOKE_SAMPLE = Path(
    "/home/logan/.gemini/antigravity/brain/0acb0406-6868-4f20-b964-f1b18e33aa0b/scratch/replay_smoke_sample/recordings"
)


def _load_inspect_mcpr():
    spec = importlib.util.spec_from_file_location("inspect_mcpr", INSPECT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_patch_server_replay():
    spec = importlib.util.spec_from_file_location("patch_server_replay", PATCH_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _inspect_class_cp_and_methods(class_bytes: bytes) -> tuple[set[bytes], dict[tuple[bytes, bytes], int]]:
    pos = 8
    cp_count = struct.unpack_from(">H", class_bytes, pos)[0]
    pos += 2
    utf8s: dict[int, bytes] = {}
    i = 1
    while i < cp_count:
        tag = class_bytes[pos]
        pos += 1
        if tag == 1:
            ln = struct.unpack_from(">H", class_bytes, pos)[0]
            pos += 2
            utf8s[i] = class_bytes[pos : pos + ln]
            pos += ln
        elif tag in (7, 8, 16, 19, 20):
            pos += 2
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag in (5, 6):
            pos += 8
            i += 1
        elif tag == 15:
            pos += 3
        i += 1
    pos += 6
    if_count = struct.unpack_from(">H", class_bytes, pos)[0]
    pos += 2 + 2 * if_count
    fields_count = struct.unpack_from(">H", class_bytes, pos)[0]
    pos += 2
    for _ in range(fields_count):
        pos += 6
        ac = struct.unpack_from(">H", class_bytes, pos)[0]
        pos += 2
        for _ in range(ac):
            pos += 2
            al = struct.unpack_from(">I", class_bytes, pos)[0]
            pos += 4 + al
    methods_count = struct.unpack_from(">H", class_bytes, pos)[0]
    pos += 2
    methods: dict[tuple[bytes, bytes], int] = {}
    for _ in range(methods_count):
        flags, nidx, didx, ac = struct.unpack_from(">HHHH", class_bytes, pos)
        pos += 8
        methods[(utf8s.get(nidx, b""), utf8s.get(didx, b""))] = flags
        for _ in range(ac):
            pos += 2
            al = struct.unpack_from(">I", class_bytes, pos)[0]
            pos += 4 + al
    return set(utf8s.values()), methods


def _write_synthetic_mcpr(
    dest: Path,
    *,
    mcversion: str = "1.20.4",
    protocol: int = 765,
    file_format: str = "MCPR",
    duration: int = 1234,
    players: list[str] | None = None,
    tmcpr_bytes: bytes | None = None,
) -> Path:
    meta = {
        "singleplayer": False,
        "serverName": "minecraft-harness",
        "duration": duration,
        "date": 1700000000000,
        "mcversion": mcversion,
        "fileFormat": file_format,
        "fileFormatVersion": 14,
        "protocol": protocol,
        "generator": "ServerReplay",
        "selfId": -1,
        "players": ["00000000-0000-0000-0000-000000000001"] if players is None else players,
    }
    if tmcpr_bytes is None:
        buf = io.BytesIO()
        for ts_ms, payload in ((0, b"\x01\x02\x03"), (50, b"\x04\x05"), (1234, b"\x06")):
            buf.write(struct.pack(">ii", ts_ms, len(payload)))
            buf.write(payload)
        tmcpr_bytes = buf.getvalue()
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("metaData.json", json.dumps(meta))
        zf.writestr("recording.tmcpr", tmcpr_bytes)
    return dest


class ReplayServerTests(unittest.TestCase):
    def test_config_replay_recording_default_and_validation(self):
        base = yaml.safe_load((ROOT / "configs" / "paper" / "minecraft-paper-runner-20261022.yaml").read_text())
        cfg = validate_config(base)
        self.assertIs(cfg["server"]["replay_recording"], False)

        base_on = dict(base)
        base_on["server"] = {**base["server"], "replay_recording": True}
        self.assertIs(validate_config(base_on)["server"]["replay_recording"], True)

        base_bad = dict(base)
        base_bad["server"] = {**base["server"], "replay_recording": "yes"}
        with self.assertRaisesRegex(ValueError, "server.replay_recording must be boolean"):
            validate_config(base_bad)

    def test_render_compose_and_config_replay_opt_in(self):
        compose_tpl = ROOT / "infra" / "compose.paper.yaml"
        cfg_tpl = ROOT / "configs" / "paper" / "minecraft-paper-runner-20261022.yaml"

        # Default OFF preserves original Vanilla server image and config.
        default_compose = render_compose(compose_tpl, 4, "mc-off", engine="podman", slot=3, uid=1004)
        self.assertEqual(default_compose["services"]["server"]["image"], "minecraft-harness-server:1.20.4-research")
        self.assertEqual(default_compose["services"]["server"]["environment"]["JAVA_XMX"], "3G")
        self.assertNotIn("MC_REPLAY_MAX_FILE_SIZE", default_compose["services"]["server"]["environment"])
        self.assertNotIn("MC_REPLAY_MAX_DURATION", default_compose["services"]["server"]["environment"])
        default_cfg = render_config(cfg_tpl, 4, "mc-off", engine="podman", slot=3, uid=1004)
        self.assertIs(default_cfg["server"]["replay_recording"], False)

        # Opt-in ON switches image + heap + optional overrides while preserving hardening.
        replay_compose = render_compose(
            compose_tpl, 4, "mc-on", engine="podman", slot=3, uid=1004,
            enable_replay=True,
            replay_max_file_size="256MB",
            replay_max_duration="30m",
        )
        srv = replay_compose["services"]["server"]
        self.assertEqual(srv["image"], REPLAY_SERVER_IMAGE)
        self.assertEqual(srv["environment"]["JAVA_XMX"], REPLAY_JAVA_XMX)
        self.assertEqual(srv["environment"]["MC_REPLAY_MAX_FILE_SIZE"], "256MB")
        self.assertEqual(srv["environment"]["MC_REPLAY_MAX_DURATION"], "30m")
        self.assertIs(srv["read_only"], True)
        self.assertEqual(srv["cap_drop"], ["ALL"])
        self.assertIn("no-new-privileges:true", srv["security_opt"])
        self.assertIs(replay_compose["networks"]["world"]["internal"], True)
        self.assertNotIn("ports", srv)

        replay_cfg = render_config(cfg_tpl, 4, "mc-on", engine="podman", slot=3, uid=1004, enable_replay=True)
        self.assertIs(replay_cfg["server"]["replay_recording"], True)

        for bad_size in ("512", "512mb", "1TB", "512MB;rm"):
            with self.assertRaises(DeploymentGenerationError):
                render_compose(compose_tpl, 4, "mc-bad", enable_replay=True, replay_max_file_size=bad_size)
        for bad_dur in ("10", "10d", "1H", "20s && true"):
            with self.assertRaises(DeploymentGenerationError):
                render_compose(compose_tpl, 4, "mc-bad", enable_replay=True, replay_max_duration=bad_dur)

    def test_prepare_deployment_cli_enable_replay(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            compose_out = root / "compose.yaml"
            cfg_out = root / "config.yaml"
            env_out = root / ".env"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "prepare_deployment.py"),
                    "--agents", "4",
                    "--project", "mc-replay-cli",
                    "--engine", "podman",
                    "--slot", "3",
                    "--enable-replay",
                    "--replay-max-file-size", "1GB",
                    "--replay-max-duration", "45m",
                    "--compose-output", str(compose_out),
                    "--config-output", str(cfg_out),
                    "--env-output", str(env_out),
                    "--server-data", str(root / "server-data"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("replay=on", proc.stdout)
            compose = yaml.safe_load(compose_out.read_text(encoding="utf-8"))
            self.assertEqual(compose["services"]["server"]["image"], REPLAY_SERVER_IMAGE)
            self.assertEqual(compose["services"]["server"]["environment"]["MC_REPLAY_MAX_FILE_SIZE"], "1GB")
            self.assertEqual(compose["services"]["server"]["environment"]["MC_REPLAY_MAX_DURATION"], "45m")
            cfg = yaml.safe_load(cfg_out.read_text(encoding="utf-8"))
            self.assertIs(cfg["server"]["replay_recording"], True)

    def test_replay_server_lock_schema(self):
        lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
        self.assertEqual(lock["minecraft_version"], "1.20.4")
        self.assertEqual(lock["protocol_version"], 765)
        for entry in [lock["vanilla_server"], lock["fabric_launcher"], *lock["mods"]]:
            self.assertGreater(entry["size"], 0)
            self.assertRegex(entry["sha1"], re.compile(r"^[0-9a-f]{40}$"))
            self.assertRegex(entry["sha256"], re.compile(r"^[0-9a-f]{64}$"))
            self.assertRegex(entry["sha512"], re.compile(r"^[0-9a-f]{128}$"))
        mod_names = {m["name"] for m in lock["mods"]}
        self.assertEqual(mod_names, {"server-replay", "fabric-api", "fabric-language-kotlin"})
        sr = next(m for m in lock["mods"] if m["name"] == "server-replay")
        self.assertEqual(sr["patch"], "patch_server_replay.py")
        self.assertRegex(sr["patched_sha256"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(
            set(sr["patched_classes"]),
            {
                "me/senseiwells/replay/player/PlayerRecorders.class",
                "me/senseiwells/replay/recorder/RecorderRecoverer.class",
                "com/replaymod/replaystudio/protocol/PacketTypeRegistry.class",
            },
        )

    def test_patch_server_replay_bytecode_flags_and_fail_closed(self):
        patch_mod = _load_patch_server_replay()
        if UPSTREAM_SR_JAR.is_file() and PATCHED_SR_JAR.is_file():
            with zipfile.ZipFile(PATCHED_SR_JAR, "r") as zf:
                pr_utf8, pr_methods = _inspect_class_cp_and_methods(
                    zf.read("me/senseiwells/replay/player/PlayerRecorders.class")
                )
                self.assertIn(b"java/util/concurrent/ConcurrentHashMap", pr_utf8)
                self.assertNotIn(b"java/util/LinkedHashMap", pr_utf8)
                self.assertNotIn(b"java/util/HashMap", pr_utf8)
                create_sig = (
                    b"create",
                    b"(Lnet/minecraft/server/MinecraftServer;Lcom/mojang/authlib/GameProfile;)Lme/senseiwells/replay/player/PlayerRecorder;",
                )
                self.assertTrue(pr_methods[create_sig] & 0x0020)

                rr_utf8, rr_methods = _inspect_class_cp_and_methods(
                    zf.read("me/senseiwells/replay/recorder/RecorderRecoverer.class")
                )
                self.assertIn(b"java/util/concurrent/CopyOnWriteArraySet", rr_utf8)
                self.assertNotIn(b"java/util/HashSet", rr_utf8)
                for sig in (
                    (b"add", b"(Lme/senseiwells/replay/recorder/ReplayRecorder;)V"),
                    (b"remove", b"(Lme/senseiwells/replay/recorder/ReplayRecorder;)V"),
                    (b"write", b"()V"),
                    (b"read", b"()Ljava/util/Set;"),
                ):
                    self.assertTrue(rr_methods[sig] & 0x0020, f"missing ACC_SYNCHRONIZED on {sig}")

                pt_utf8, pt_methods = _inspect_class_cp_and_methods(
                    zf.read("com/replaymod/replaystudio/protocol/PacketTypeRegistry.class")
                )
                self.assertTrue(pt_utf8)
                get_sig = (
                    b"get",
                    b"(Lcom/replaymod/replaystudio/lib/viaversion/api/protocol/version/ProtocolVersion;Lcom/replaymod/replaystudio/lib/viaversion/api/protocol/packet/State;)Lcom/replaymod/replaystudio/protocol/PacketTypeRegistry;",
                )
                self.assertTrue(pt_methods[get_sig] & 0x0020)

            # Fail closed when re-patching an already-patched jar (expected upstream entries absent).
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(ValueError):
                    patch_mod.patch_server_replay_jar(PATCHED_SR_JAR, Path(tmpdir) / "again.jar")

        # Synthetic missing-magic class fails closed.
        with self.assertRaisesRegex(ValueError, "invalid JVM class magic"):
            patch_mod.patch_classfile(b"not-a-class")

    def test_inspect_mcpr_validation_cases(self):
        mod = _load_inspect_mcpr()
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            good = _write_synthetic_mcpr(root / "good.mcpr")
            res = mod.inspect_mcpr_file(good)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["frame_count"], 3)
            self.assertEqual(res["max_timestamp_ms"], 1234)

            dir_res = mod.inspect_recordings_dir(root)
            self.assertTrue(dir_res["ok"], dir_res)

            # Wrong protocol
            bad_proto = _write_synthetic_mcpr(root / "bad_proto.mcpr", protocol=766)
            self.assertFalse(mod.inspect_mcpr_file(bad_proto)["ok"])

            # Truncated frame payload
            truncated = struct.pack(">ii", 10, 20) + b"short"
            bad_trunc = _write_synthetic_mcpr(root / "bad_trunc.mcpr", tmcpr_bytes=truncated)
            trunc_res = mod.inspect_mcpr_file(bad_trunc)
            self.assertFalse(trunc_res["ok"])
            self.assertTrue(any("truncated" in e for e in trunc_res["errors"]))

            # Corrupt zip
            corrupt = root / "corrupt.mcpr"
            corrupt.write_bytes(b"not a zip file")
            self.assertFalse(mod.inspect_mcpr_file(corrupt)["ok"])

            # Leftover unfinalized temp artifact fails dir check
            leftover_dir = root / "leftover_test"
            leftover_dir.mkdir()
            _write_synthetic_mcpr(leftover_dir / "ok.mcpr")
            (leftover_dir / "recording.tmcpr").write_bytes(b"partial")
            leftover_res = mod.inspect_recordings_dir(leftover_dir)
            self.assertFalse(leftover_res["ok"])
            self.assertTrue(leftover_res["leftovers"])

    def test_inspect_real_smoke_sample_if_present(self):
        if not SMOKE_SAMPLE.is_dir():
            self.skipTest("no real smoke sample directory present")
        mod = _load_inspect_mcpr()
        res = mod.inspect_recordings_dir(SMOKE_SAMPLE)
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["file_count"], 4)
        self.assertGreaterEqual(len(res["players_seen"]), 4)
        self.assertGreater(res["total_frames"], 100)


if __name__ == "__main__":
    unittest.main()
