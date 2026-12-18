"""Comprehensive Phase 1 security tests for Pi AF_UNIX SO_PEERCRED,
secret-free runner launch, ServiceHub ACLs, lifecycle reaping, and metering.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import httpx

from minecraft_harness import pi_observer_runner, pi_runner
from minecraft_harness.budget import Budget
from minecraft_harness.config import validate_config
from minecraft_harness.memory.store import MemoryStore
from minecraft_harness.pi_model_proxy import (
    ArtifactBudget,
    FORWARDER_TOKEN_HEADER,
    MODEL_FORWARDER_ENDPOINT,
    PiModelForwarder,
    PiModelProxy,
    _SSECapture,
)
from minecraft_harness.pi_observer_bridge import PiObserverBridge
from minecraft_harness.pi_security import (
    CredentialHygieneError,
    ENV_RUNNER_SECRETS_STDIN,
    PeerCredGate,
    abstract_unix_socket_name,
    ensure_prctl_guard_so,
    is_abstract_unix_socket,
    make_pi_ipc_socket_path,
    read_stdin_secrets_envelope,
    reap_orphaned_zombies,
    register_managed_child_pid,
    sign_runner_result,
    unregister_managed_child_pid,
    verify_runner_result,
)
from minecraft_harness.pi_tool_bridge import PiToolBridge, _safe_error_message as _tool_safe_error
from minecraft_harness.recorder import Recorder
from minecraft_harness.runners import ArtifactVault, RunnerControlError, RunnerManager, ServiceHub

REPO = Path(__file__).resolve().parents[1]
PRCTL_GUARD_C = REPO / "pi_runtime" / "prctl_guard.c"
NODE = shutil.which("node")


class _SimpleRpc:
    def __init__(self, *, role: str = "player", agent_id: str = "player1") -> None:
        self.role = role
        self.agent_id = agent_id
        self.calls: list[tuple[str, dict]] = []
        self.settlements: list[dict] = []
        self.events: list[dict] = []
        self.settle_event = threading.Event()

    def call_sync(self, method: str, params: dict | None = None, **_kwargs):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "budget.wait_admission":
            return {"admitted": True, "stop": False}
        if method == "budget.validate_request":
            return {"ok": True}
        if method == "budget.reserve":
            return "res-afunix-1"
        if method == "budget.settle":
            self.settlements.append(params)
            self.settle_event.set()
            return {"ok": True}
        if method == "recorder.put_artifact":
            return {"hash": "0" * 64, "bytes": len(str(params.get("text", "")))}
        if method == "recorder.append":
            self.events.append(params)
            return {"event_seq": len(self.events)}
        if method == "memory.list":
            return [{"scope": "private", "path": "notes.md", "revision": 1}]
        if method == "observer.records_read":
            return {"events": [{"event_seq": 1, "kind": "agent_turn"}],
                    "next_cursor": 1, "latest_event_seq": 2, "truncated": True}
        return {}


class _MiniUpstream:
    def __init__(self, handler_fn):
        self._fn = handler_fn
        self._server = None
        self._thread = None
        self.base_url = ""

    def start(self) -> str:
        fn = self._fn

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                fn(self, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._server.daemon_threads = True
        port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class PrctlGuardCompilationTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only prctl test")
    def test_prctl_guard_c_compiles_on_demand_and_enforces_non_dumpable(self):
        # Prebuilt ELF must not exist inside pi_runtime/.
        self.assertFalse((REPO / "pi_runtime" / "prctl_guard.so").exists())
        source_text = PRCTL_GUARD_C.read_text(encoding="utf-8")
        self.assertNotIn("dlsym", source_text)
        self.assertNotIn("REPORT_FD", source_text)
        self.assertNotIn("connect(", source_text)
        self.assertIn("PR_SET_DUMPABLE", source_text)

        with tempfile.TemporaryDirectory() as cache_dir:
            compiled = ensure_prctl_guard_so(PRCTL_GUARD_C, cache_dir=cache_dir)
            self.assertTrue(compiled.is_file())
            self.assertEqual(compiled.stat().st_mode & 0o777, 0o755)
            # Outside pi_runtime/.
            self.assertFalse(compiled.is_relative_to(REPO / "pi_runtime"))
            # Cached second call returns same path.
            self.assertEqual(ensure_prctl_guard_so(PRCTL_GUARD_C, cache_dir=cache_dir), compiled)

            probe = (
                "import ctypes, time\n"
                "libc = ctypes.CDLL(None)\n"
                "libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]\n"
                "print('DUMPABLE', libc.prctl(3, 0, 0, 0, 0), flush=True)\n"
                "time.sleep(5)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", probe],
                env={**os.environ, "LD_PRELOAD": str(compiled)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "DUMPABLE 0")
                with self.assertRaises(PermissionError):
                    Path(f"/proc/{proc.pid}/environ").read_bytes()
            finally:
                proc.kill()
                proc.wait(timeout=5)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux-only prctl test")
    def test_prctl_guard_compile_fails_closed_on_missing_or_broken_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(CredentialHygieneError):
                ensure_prctl_guard_so(root / "missing.c", cache_dir=root / "cache")
            broken = root / "broken.c"
            broken.write_text("this is not valid C @@@;\n", encoding="utf-8")
            with self.assertRaises(CredentialHygieneError):
                ensure_prctl_guard_so(broken, cache_dir=root / "cache")


class AbstractAfUnixPeerCredTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux abstract AF_UNIX + SO_PEERCRED")
    def test_abstract_uds_accepts_allowed_pid_and_rejects_child_subprocess(self):
        def ok_sse(handler, _body):
            payload = (
                b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}\n\n'
                b"data: [DONE]\n\n"
            )
            handler.send_response(200)
            handler.send_header("content-type", "text/event-stream")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        upstream = _MiniUpstream(ok_sse)
        upstream.start()
        self.addCleanup(upstream.stop)

        proxy_sock = abstract_unix_socket_name("testproxy")
        bridge_sock = abstract_unix_socket_name("testbridge")
        self.assertTrue(is_abstract_unix_socket(proxy_sock))
        self.assertTrue(is_abstract_unix_socket(bridge_sock))

        rpc = _SimpleRpc()
        proxy = PiModelProxy(
            {"base_url": upstream.base_url, "model": "test-model", "timeout_s": 10},
            rpc, agent_id="player1", socket_path=proxy_sock, client_api_key="tok-proxy",
        )
        bridge = PiToolBridge(rpc, agent_id="player1", socket_path=bridge_sock)
        proxy.start()
        bridge.start()
        self.addCleanup(proxy.stop)
        self.addCleanup(bridge.stop)

        def raw_abstract_probe(sock_name: str, request_bytes: bytes) -> bytes:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0)
            try:
                s.connect(sock_name)
                try:
                    s.sendall(request_bytes)
                except (BrokenPipeError, ConnectionResetError):
                    return b""
                chunks = []
                while True:
                    try:
                        data = s.recv(4096)
                    except ConnectionResetError:
                        return b"".join(chunks)
                    if not data:
                        break
                    chunks.append(data)
                return b"".join(chunks)
            finally:
                s.close()

        # 1. Fail-closed BEFORE allowed PID is set!
        bridge_body = b'{"tool":"memory_list","arguments":{}}'
        req_bridge = (
            f"POST /tool HTTP/1.1\r\nHost: mcbridge.invalid\r\n"
            f"Authorization: Bearer {bridge.token}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(bridge_body)}\r\nConnection: close\r\n\r\n"
        ).encode("utf-8") + bridge_body
        self.assertEqual(raw_abstract_probe(bridge_sock, req_bridge), b"")

        # 2. Set allowed PID to THIS process: current process succeeds!
        proxy.set_allowed_peer_pid(os.getpid())
        bridge.set_allowed_peer_pid(os.getpid())

        resp_bridge = raw_abstract_probe(bridge_sock, req_bridge)
        self.assertIn(b"HTTP/1.1 200", resp_bridge)
        self.assertIn(b'"ok": true', resp_bridge)

        chat_body = json.dumps({"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}).encode()
        req_proxy = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: mcproxy.invalid\r\n"
            f"Authorization: Bearer tok-proxy\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(chat_body)}\r\nConnection: close\r\n\r\n"
        ).encode("utf-8") + chat_body
        resp_proxy = raw_abstract_probe(proxy_sock, req_proxy)
        self.assertIn(b"HTTP/1.1 200", resp_proxy)
        self.assertIn(b"[DONE]", resp_proxy)

        # 3. Real child subprocess connecting to the SAME abstract sockets is REJECTED by kernel SO_PEERCRED!
        child_script = (
            "import socket, sys\n"
            "name = '\\x00' + sys.argv[1]\n"
            "req = sys.argv[2].encode('utf-8')\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "s.settimeout(2.0)\n"
            "s.connect(name)\n"
            "out = b''\n"
            "try:\n"
            "    s.sendall(req)\n"
            "    while True:\n"
            "        chunk = s.recv(4096)\n"
            "        if not chunk:\n"
            "            break\n"
            "        out += chunk\n"
            "except (BrokenPipeError, ConnectionResetError):\n"
            "    pass\n"
            "finally:\n"
            "    s.close()\n"
            "sys.stdout.buffer.write(out)\n"
        )
        for sock_name, req in ((proxy_sock, req_proxy), (bridge_sock, req_bridge)):
            completed = subprocess.run(
                [sys.executable, "-c", child_script, sock_name[1:], req.decode("utf-8")],
                capture_output=True, timeout=5, check=True,
            )
            self.assertEqual(completed.stdout, b"", f"foreign child must get empty EOF on {sock_name!r}")

    @unittest.skipUnless(sys.platform.startswith("linux") and bool(NODE), "Linux + Node 22 required")
    def test_node_mc_ipc_unix_fetch_and_bridge_over_abstract_uds(self):
        # Verify real Node 22 built-in http.request({ socketPath: "\0..." }) +
        # createUnixProxyFetch + callBridge from pi_runtime/extensions/mc-ipc.js.
        def ok_json(handler, _body):
            payload = json.dumps({
                "id": "chatcmpl-1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }).encode("utf-8")
            handler.send_response(200)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        upstream = _MiniUpstream(ok_json)
        upstream.start()
        self.addCleanup(upstream.stop)

        proxy_sock = make_pi_ipc_socket_path("nodeproxy")
        bridge_sock = make_pi_ipc_socket_path("nodebridge")
        rpc = _SimpleRpc()
        proxy = PiModelProxy(
            {"base_url": upstream.base_url, "model": "test-model", "timeout_s": 10},
            rpc, agent_id="player1", socket_path=proxy_sock, client_api_key="tok-node-proxy",
        )
        bridge = PiToolBridge(rpc, agent_id="player1", socket_path=bridge_sock)
        proxy.start()
        bridge.start()
        self.addCleanup(proxy.stop)
        self.addCleanup(bridge.stop)

        bootstrap = {
            "proxy_socket": proxy_sock,
            "proxy_token": "tok-node-proxy",
            "bridge_socket": bridge_sock,
            "bridge_token": bridge.token,
            "model": {"id": "test-model", "api": "openai-completions", "baseUrl": "http://mcproxy.invalid/v1"},
        }
        # Test the raw node:http abstract UDS transport + FD bootstrap consumption
        # in a real Node 22 child whose PID is allowlisted after spawn.
        node_script = r"""
import fs from "node:fs";
import http from "node:http";
import { Readable } from "node:stream";

const fd = Number(process.env.HARNESS_PI_BOOTSTRAP_FD);
const bootstrap = JSON.parse(fs.readFileSync(fd, "utf8"));
fs.closeSync(fd);
delete process.env.HARNESS_PI_BOOTSTRAP_FD;

// Signal parent that we are running and wait briefly for parent to allowlist our PID.
process.stdout.write("READY\n");
await new Promise((resolve) => {
  process.stdin.once("data", () => resolve());
});

async function postUnix(socketPath, path, token, obj) {
  const buf = Buffer.from(JSON.stringify(obj), "utf8");
  return await new Promise((resolve, reject) => {
    const req = http.request({
      socketPath, path, method: "POST", agent: false,
      headers: {
        host: "mcproxy.invalid",
        "content-type": "application/json",
        "content-length": String(buf.byteLength),
        authorization: `Bearer ${token}`,
      },
    }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => resolve({ status: res.statusCode, body: Buffer.concat(chunks).toString("utf8") }));
      res.on("error", reject);
    });
    req.on("error", reject);
    req.end(buf);
  });
}

const bRes = await postUnix(bootstrap.bridge_socket, "/tool", bootstrap.bridge_token, { tool: "memory_list", arguments: {} });
const pRes = await postUnix(bootstrap.proxy_socket, "/v1/chat/completions", bootstrap.proxy_token, {
  model: "test-model", messages: [{ role: "user", content: "hello" }], stream: false,
});
process.stdout.write(JSON.stringify({ bridge: bRes, proxy: pRes, env_fd_cleared: !("HARNESS_PI_BOOTSTRAP_FD" in process.env) }) + "\n");
"""
        bootstrap_fd = pi_runner._create_bootstrap_fd(bootstrap)
        env = {**os.environ, "HARNESS_PI_BOOTSTRAP_FD": str(bootstrap_fd)}
        proc = subprocess.Popen(
            [NODE, "--input-type=module", "-e", node_script],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(bootstrap_fd,),
        )
        os.close(bootstrap_fd)
        try:
            ready = proc.stdout.readline().decode("utf-8").strip()
            self.assertEqual(ready, "READY")
            proxy.set_allowed_peer_pid(proc.pid)
            bridge.set_allowed_peer_pid(proc.pid)
            proc.stdin.write(b"GO\n")
            proc.stdin.flush()
            proc.stdin.close()
            out_line = proc.stdout.readline().decode("utf-8")
            stderr = proc.stderr.read()
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0, stderr.decode("utf-8", errors="replace"))
            result = json.loads(out_line)
            self.assertTrue(result["env_fd_cleared"])
            self.assertEqual(result["bridge"]["status"], 200)
            self.assertTrue(json.loads(result["bridge"]["body"])["ok"])
            self.assertEqual(result["proxy"]["status"], 200)
            self.assertIn("chatcmpl-1", result["proxy"]["body"])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


class StdinSecretEnvelopeAndHmacTests(unittest.TestCase):
    def test_read_stdin_secrets_envelope_reads_once_and_redirects_fd_to_devnull(self):
        r_fd, w_fd = os.pipe()
        secret_doc = {
            "runner_token": "tok-secret-123",
            "model_forwarder_token": "fwd-secret-456",
            "upstream_api_key": "sk-secret-789",
            "cli_secrets": {"MC_AGENT_TOKEN": "mc-secret-000"},
        }
        os.write(w_fd, (json.dumps(secret_doc) + "\n").encode("utf-8"))
        os.close(w_fd)
        env = {ENV_RUNNER_SECRETS_STDIN: "1"}
        try:
            parsed = read_stdin_secrets_envelope(env, fd=r_fd)
            self.assertEqual(parsed, secret_doc)
            self.assertNotIn(ENV_RUNNER_SECRETS_STDIN, env)
            # fd is now redirected to /dev/null -> immediate EOF.
            self.assertEqual(os.read(r_fd, 64), b"")
        finally:
            os.close(r_fd)

    def test_read_stdin_secrets_envelope_rejects_oversize_and_returns_none_when_unset(self):
        self.assertIsNone(read_stdin_secrets_envelope({}))
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"x" * 2048 + b"\n")
        os.close(w_fd)
        try:
            with self.assertRaises(CredentialHygieneError):
                read_stdin_secrets_envelope({ENV_RUNNER_SECRETS_STDIN: "1"}, fd=r_fd, max_bytes=128)
        finally:
            os.close(r_fd)

    def test_runner_result_hmac_rejects_spoofed_or_unsigned_results(self):
        result = {"agent_id": "alice", "status": "completed", "turns": 5}
        sig = sign_runner_result(result, "tok-alice")
        self.assertTrue(verify_runner_result(result, sig, "tok-alice"))
        self.assertFalse(verify_runner_result(result, sig, "tok-bob"))
        self.assertFalse(verify_runner_result(result, "", "tok-alice"))
        self.assertFalse(verify_runner_result(result, None, "tok-alice"))
        tampered = {**result, "status": "succeeded"}
        self.assertFalse(verify_runner_result(tampered, sig, "tok-alice"))

    def test_stdout_fallback_rejects_unsigned_spoof_and_accepts_hmac_signed_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = validate_config({"agents": {"count": 1, "ids": ["alice"]}, "runtime": {"mode": "fake"}})
            specs = {"alice": {
                "schema_version": 1, "run_id": "run-hmac", "agent_id": "alice", "role": "player",
                "state_root": str(root / "agents" / "alice"), "shell_enabled": False,
                "heartbeat_s": 10, "agent_config": {"agent_id": "alice"}, "model": {"kind": "fake"},
            }}
            manager = RunnerManager(
                run_dir=root, config=config, specs=specs,
                token_map={"tok-alice-secret": {"agent_id": "alice", "role": "player"}},
                service_handler=None, runner_env={"PATH": os.environ.get("PATH", "")},
            )
            manager.runners_dir.mkdir(parents=True, exist_ok=True)
            log_path = manager._runner_log_path("alice")
            # Unsigned / wrong-HMAC spoof lines are ignored.
            spoof = {"agent_id": "alice", "status": "succeeded", "turns": 99}
            log_path.write_text(
                json.dumps({"__runner_result__": spoof}) + "\n"
                + json.dumps({"__runner_result__": spoof, "__runner_result_hmac__": "0" * 64}) + "\n",
                encoding="utf-8",
            )
            self.assertIsNone(manager._stdout_fallback("alice"))
            # Legitimate HMAC-signed result is recovered.
            real = {"agent_id": "alice", "status": "completed", "turns": 3}
            sig = sign_runner_result(real, "tok-alice-secret")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"__runner_result__": real, "__runner_result_hmac__": sig}) + "\n")
            self.assertEqual(manager._stdout_fallback("alice"), real)

    def test_pi_container_args_and_spec_contain_zero_secrets_and_support_podman_engine(self):
        class FakePodmanEngine:
            kind = "podman"
            binary = "podman"

            def env(self, base_env=None):
                return {"PATH": "/usr/bin", "XDG_RUNTIME_DIR": "/run/user/1000"}

            def user_args(self, uid, gid):
                return ["--userns=keep-id", "--user", f"{uid}:{gid}"]

            def readonly_args(self):
                return ["--read-only", "--read-only-tmpfs=false"]

            def default_egress_network(self):
                return "podman"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "repo"
            (source / "src").mkdir(parents=True)
            pi_dir = source / "pi_runtime"
            (pi_dir / "extensions").mkdir(parents=True)
            (pi_dir / "extensions" / "minecraft-tools.js").write_text("export default () => {};\n")
            (pi_dir / "prctl_guard.c").write_text(PRCTL_GUARD_C.read_text(encoding="utf-8"))
            cli_js = pi_dir / "cli.js"
            cli_js.write_text("// stub\n")
            fwd_sock = root / "forwarder" / "socket"
            fwd_sock.parent.mkdir()
            config = validate_config({
                "agents": {"count": 1, "ids": ["player1"]},
                "runtime": {
                    "mode": "fake", "runner_mode": "container", "runner_runtime": "pi",
                    "runner_egress": "model_only",
                    "runner_container_shared_dir": str(root),
                    "pi_cli": str(cli_js),
                },
                "model": {"kind": "chat_completions", "model": "deepseek-chat",
                          "base_url": "https://api.deepseek.com/v1",
                          "api_key_env": "DEEPSEEK_API_KEY"},
            })
            specs = {"player1": {
                "schema_version": 1, "run_id": "run-podman", "agent_id": "player1", "role": "player",
                "state_root": str(root / "agents" / "player1"), "shell_enabled": False,
                "heartbeat_s": 10, "agent_config": {"agent_id": "player1"}, "model": {"kind": "fake"},
                "cli_environment": {
                    "MC_RUNTIME_URL": "http://127.0.0.1:3001",
                    "MC_AGENT_ID": "player1",
                    "MC_AGENT_TOKEN": "secret-mc-agent-token",
                    "MC_SUBMISSION_AUTHORITY": "secret-authority-token",
                },
            }}
            with mock.patch("minecraft_harness.runners.resolve_container_engine",
                            return_value=FakePodmanEngine()):
                manager = RunnerManager(
                    run_dir=root, config=config, specs=specs,
                    token_map={"secret-runner-tok": {"agent_id": "player1", "role": "player"}},
                    service_handler=None,
                    runner_env={"PATH": os.environ.get("PATH", ""), "DEEPSEEK_API_KEY": "sk-secret-key"},
                    model_forwarder_socket=fwd_sock,
                    model_forwarder_token="secret-forwarder-token-12345678",
                    docker_bin="podman", container_source_root=source,
                )
            manager.freeze_source_snapshot()
            spec = manager._runner_spec("player1")
            spec_text = json.dumps(spec)
            for secret in ("secret-mc-agent-token", "secret-authority-token",
                           "secret-runner-tok", "secret-forwarder-token-12345678", "sk-secret-key"):
                self.assertNotIn(secret, spec_text)
            spec_path = root / "runners" / "player1.json"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(spec_text)
            args = manager._container_args("player1", spec_path, root / "agents" / "player1")
            joined = " ".join(args)
            self.assertIn("-i", args)
            self.assertIn("--userns=keep-id", args)
            self.assertIn("--read-only-tmpfs=false", args)
            self.assertIn("HARNESS_RUNNER_SECRETS_STDIN=1", joined)
            for secret in ("secret-mc-agent-token", "secret-authority-token",
                           "secret-runner-tok", "secret-forwarder-token-12345678", "sk-secret-key",
                           "HARNESS_RUNNER_TOKEN", "HARNESS_MODEL_FORWARDER_TOKEN",
                           "MC_AGENT_TOKEN", "MC_SUBMISSION_AUTHORITY"):
                self.assertNotIn(secret, joined)
            envelope = manager._runner_secret_envelope("player1")
            self.assertEqual(envelope["runner_token"], "secret-runner-tok")
            self.assertEqual(envelope["model_forwarder_token"], "secret-forwarder-token-12345678")
            self.assertEqual(envelope["cli_secrets"]["MC_AGENT_TOKEN"], "secret-mc-agent-token")
            self.assertEqual(envelope["cli_secrets"]["MC_SUBMISSION_AUTHORITY"], "secret-authority-token")


class ServiceHubAclHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.recorder = Recorder(self.root)
        self.addCleanup(self.recorder.close)
        self.config = validate_config({"agents": {"count": 2, "ids": ["player1", "player2"]}})
        self.budget = Budget(self.config["budgets"], self.recorder)
        self.memory = MemoryStore(self.root / "memory.sqlite3", self.recorder)
        self.memory.world_epoch = 7
        self.artifacts = ArtifactVault(self.recorder, self.root)

        class FakeGateway:
            world_epoch = 7

            async def jobs(self, agent_id):
                return {"jobs": []}

        self.hub = ServiceHub(
            recorder=self.recorder, budget=self.budget, memory=self.memory,
            gateway=FakeGateway(), workspaces={}, artifacts=self.artifacts,
            config=self.config,
        )

    async def test_artifact_grant_is_rejected_and_put_artifact_grants_server_side(self):
        other_ref = self.recorder.put_artifact(b"secret operator artifact")
        with self.assertRaises(PermissionError):
            await self.hub.handle("player1", "player", "artifact.grant", {"hash": other_ref["hash"]})
        self.assertFalse(self.artifacts.owned("player1", other_ref["hash"]))

        own_ref = await self.hub.handle("player1", "player", "recorder.put_artifact", {"text": "mine"})
        self.assertTrue(self.artifacts.owned("player1", own_ref["hash"]))
        self.assertFalse(self.artifacts.owned("player2", own_ref["hash"]))

    async def test_planted_unowned_digest_is_never_auto_granted_to_observer(self):
        unowned_ref = self.recorder.put_artifact(b"operator-only-secret-blob")
        self.assertFalse(self.artifacts.owned("player1", unowned_ref["hash"]))
        # Player plants unowned digest inside a valid player ledger event.
        await self.hub.handle("player1", "player", "recorder.append", {
            "kind": "agent_turn",
            "payload": {"planted": {"hash": unowned_ref["hash"]}},
        })
        await self.hub.handle("observer", "observer", "observer.records_read", {"after": 0, "limit": 50})
        self.assertFalse(self.artifacts.owned("observer", unowned_ref["hash"]))

    async def test_recorder_append_enforces_role_kind_allowlist_and_forces_source_and_epoch(self):
        # Player cannot spoof evaluation/control-plane events or observer events.
        for bad_kind in ("task_success", "first_success_verified", "execution_finished", "observer_report"):
            with self.assertRaises(PermissionError):
                await self.hub.handle("player1", "player", "recorder.append", {
                    "kind": bad_kind, "payload": {"status": "succeeded"},
                    "kwargs": {"source": "server", "world_epoch": 999},
                })
        # Observer cannot append player-only events or spoof server events.
        with self.assertRaises(PermissionError):
            await self.hub.handle("observer", "observer", "recorder.append", {
                "kind": "agent_budget_exhausted", "payload": {},
            })
        # Allowed kind succeeds, but caller source/world_epoch are overridden server-side.
        event = await self.hub.handle("player1", "player", "recorder.append", {
            "kind": "agent_turn", "payload": {"round": 1},
            "kwargs": {"source": "server", "world_epoch": 999},
        })
        self.assertEqual(event["source"], "runner")
        self.assertEqual(event["world_epoch"], 7)

    async def test_observer_blocked_from_memory_web_and_gateway_and_memory_strips_world_epoch(self):
        for method, params in (
            ("memory.list", {}),
            ("memory.write", {"scope": "private", "path": "x", "content": "y", "expected_revision": 0}),
            ("web.search", {"query": "minecraft"}),
            ("web.fetch", {"url": "https://example.com"}),
            ("budget.admit_web", {"tool": "web_search"}),
            ("gateway.jobs", {}),
        ):
            with self.assertRaises(PermissionError, msg=f"observer should be blocked from {method}"):
                await self.hub.handle("observer", "observer", method, params)

        # Player memory.write strips forged world_epoch and uses MemoryStore's epoch (7).
        res = await self.hub.handle("player1", "player", "memory.write", {
            "scope": "private", "path": "plan.md", "content": "hi",
            "expected_revision": 0, "world_epoch": 999,
        })
        self.assertEqual(res["world_epoch"], 7)


class LifecycleMeteringAndEdgeCaseTests(unittest.IsolatedAsyncioTestCase):
    def test_zombie_reaper_reaps_orphan_without_stealing_managed_child(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux zombie reaper test")
        orphan = subprocess.Popen([sys.executable, "-c", "pass"])
        managed = subprocess.Popen([sys.executable, "-c", "pass"])
        register_managed_child_pid(managed.pid)
        try:
            # Wait briefly so both children become zombies.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                s1 = Path(f"/proc/{orphan.pid}/stat").read_text() if Path(f"/proc/{orphan.pid}/stat").exists() else ""
                s2 = Path(f"/proc/{managed.pid}/stat").read_text() if Path(f"/proc/{managed.pid}/stat").exists() else ""
                if ") Z " in s1 and ") Z " in s2:
                    break
                time.sleep(0.02)
            reaped = reap_orphaned_zombies()
            self.assertIn(orphan.pid, reaped)
            self.assertNotIn(managed.pid, reaped)
        finally:
            unregister_managed_child_pid(managed.pid)
            managed.wait(timeout=5)
            try:
                orphan.wait(timeout=1)
            except Exception:
                pass

    def test_sse_capture_finish_handles_non_newline_terminated_done(self):
        capture = _SSECapture()
        capture.feed(b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]')
        self.assertFalse(capture.done)
        capture.finish()
        self.assertTrue(capture.done)
        self.assertEqual(capture.document()["content"], "ok")

    def test_artifact_budget_load_preserves_limit_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "budget.json"
            first = ArtifactBudget(1000, state_path=state_path, save_interval_s=0)
            self.assertTrue(first.take(100))
            first.flush()
            second = ArtifactBudget(2000, state_path=state_path, save_interval_s=0)
            self.assertEqual(second.state_status, "limit_changed")
            self.assertEqual(second.used_bytes, 100)

    def test_model_forwarder_non_sse_oversize_returns_502_and_umask_0600(self):
        def big_json(handler, _body):
            payload = b'{"data":"' + (b"x" * 4096) + b'"}'
            handler.send_response(200)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        upstream = _MiniUpstream(big_json)
        upstream.start()
        self.addCleanup(upstream.stop)

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "fwd" / "socket"
            fwd = PiModelForwarder(
                {"base_url": upstream.base_url, "max_response_bytes": 1024, "timeout_s": 10},
                socket_path=sock_path, token="forwarder-secret-token-1234",
            )
            fwd.start()
            self.addCleanup(fwd.stop)
            self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o600)
            client = httpx.Client(transport=httpx.HTTPTransport(uds=str(sock_path)), trust_env=False, timeout=5)
            try:
                resp = client.post(
                    MODEL_FORWARDER_ENDPOINT,
                    json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                    headers={FORWARDER_TOKEN_HEADER: "forwarder-secret-token-1234"},
                )
            finally:
                client.close()
            self.assertEqual(resp.status_code, 502)
            self.assertIn("size limit", resp.json()["error"]["message"])

    def test_context_window_env_string_parses_as_int_and_observer_session_limit_is_infra_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "cli.js"
            cli.write_text("// stub\n")
            env_player = pi_runner.PiEnvironment(
                socket_path=root / "c.sock", token="tok", agent_id="player1",
                role="player", spec_path=root / "s.json", run_id="r1",
            )
            env_obs = pi_runner.PiEnvironment(
                socket_path=root / "c.sock", token="tok", agent_id="observer",
                role="observer", spec_path=root / "s.json", run_id="r1",
            )
            with mock.patch.dict(os.environ, {"HARNESS_PI_CONTEXT_WINDOW": "131072"}):
                spec_p = pi_runner._validate_spec({
                    "schema_version": 1, "run_id": "r1", "agent_id": "player1", "role": "player",
                    "state_root": str(root / "st"), "pi_cli": str(cli),
                    "agent_config": {"agent_id": "player1"},
                    "pi_model": {"base_url": "https://example.test/v1", "model": "m"},
                }, env_player)
                spec_o = pi_observer_runner._validate_spec({
                    "schema_version": 1, "run_id": "r1", "agent_id": "observer", "role": "observer",
                    "state_root": str(root / "sto"), "pi_cli": str(cli),
                    "agent_config": {"agent_id": "observer"},
                    "pi_model": {"base_url": "https://example.test/v1", "model": "m"},
                }, env_obs)
            self.assertEqual(spec_p.pi_context_window, 131072)
            self.assertEqual(spec_o.pi_context_window, 131072)

            # Observer session limit classifies as infra_failed (not clean stopped).
            fake_prepared = types.SimpleNamespace(spec=spec_o)
            res = pi_observer_runner._stop_result(
                fake_prepared, {"rounds": 2, "reviews": 2, "reports": 1,
                                "session_limit": True, "session_bytes": 999999}, "signal")
            self.assertEqual(res["status"], "infra_failed")
            self.assertEqual(res["reason"], "pi_session_size_limit")

    def test_observer_bridge_preserves_truncated_and_tool_bridge_redacts_paths(self):
        rpc = _SimpleRpc(role="observer", agent_id="observer")
        bridge = PiObserverBridge(rpc)
        status, payload = bridge.handle_tool("records_read", {"after": 0, "limit": 10})
        self.assertEqual(status, 200)
        self.assertTrue(payload["details"]["truncated"])

        # Tool bridge redacts filesystem paths and secrets from FileNotFoundError.
        class _Err(Exception):
            error_type = "FileNotFoundError"

        self.assertEqual(
            _tool_safe_error(_Err("No such file: '/var/lib/harness/secret.db'")),
            "memory/web tool call failed",
        )
        self.assertEqual(
            _tool_safe_error(_Err("No such note")),
            "No such note",
        )

    async def test_fence_stale_runs_before_start_one_and_handles_dumpable_zero_permission_error(self):
        order: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = validate_config({"agents": {"count": 1, "ids": ["alice"]}, "runtime": {"mode": "fake"}})
            specs = {"alice": {
                "schema_version": 1, "run_id": "run-order", "agent_id": "alice", "role": "player",
                "state_root": str(root / "agents" / "alice"), "shell_enabled": False,
                "heartbeat_s": 10, "agent_config": {"agent_id": "alice"}, "model": {"kind": "fake"},
            }}
            manager = RunnerManager(
                run_dir=root, config=config, specs=specs,
                token_map={"tok-alice": {"agent_id": "alice", "role": "player"}},
                service_handler=None, runner_env={"PATH": os.environ.get("PATH", "")},
            )

            async def fake_fence():
                order.append("fence_start")
                await asyncio.sleep(0.05)
                order.append("fence_done")

            async def fake_start_one(agent):
                order.append(f"start_{agent}")
                manager.states[agent]["ready_info"] = {"agent_id": agent}

            with mock.patch.object(manager, "_fence_stale", fake_fence), \
                 mock.patch.object(manager, "_start_one", fake_start_one):
                await manager.start()
            await manager.stop(grace=1)
            self.assertEqual(order, ["fence_start", "fence_done", "start_alice"])

            # Verify _pid_is_runner falls back cleanly when /proc/<pid>/environ raises PermissionError.
            pid = os.getpid()
            ticks = RunnerManager._pid_start_ticks(pid)
            self.assertIsInstance(ticks, int)
            real_read_bytes = Path.read_bytes

            def fake_read_bytes(p: Path):
                if p.name == "cmdline":
                    return b"python\x00-m\x00minecraft_harness.pi_runner\x00"
                if p.name == "environ":
                    raise PermissionError(13, "Permission denied")
                return real_read_bytes(p)

            with mock.patch.object(Path, "read_bytes", fake_read_bytes):
                self.assertTrue(RunnerManager._pid_is_runner(pid, "alice", saved_info={"start_ticks": ticks}))
                self.assertFalse(RunnerManager._pid_is_runner(pid, "alice", saved_info={"start_ticks": ticks + 1}))

    def test_model_forwarder_non_sse_mid_body_error_returns_502(self):
        def truncated_json(handler, _body):
            # Promise 4096 bytes in Content-Length, send 16 bytes, then drop TCP.
            handler.send_response(200)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", "4096")
            handler.end_headers()
            handler.wfile.write(b'{"partial":true,')
            handler.wfile.flush()
            handler.close_connection = True

        upstream = _MiniUpstream(truncated_json)
        upstream.start()
        self.addCleanup(upstream.stop)

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "fwd" / "socket"
            fwd = PiModelForwarder(
                {"base_url": upstream.base_url, "max_response_bytes": 65536, "timeout_s": 5},
                socket_path=sock_path, token="forwarder-secret-token-mid",
            )
            fwd.start()
            self.addCleanup(fwd.stop)
            client = httpx.Client(transport=httpx.HTTPTransport(uds=str(sock_path)), trust_env=False, timeout=5)
            try:
                resp = client.post(
                    MODEL_FORWARDER_ENDPOINT,
                    json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                    headers={FORWARDER_TOKEN_HEADER: "forwarder-secret-token-mid"},
                )
            finally:
                client.close()
            self.assertEqual(resp.status_code, 502)

    async def test_runner_restart_respawns_heartbeat_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = validate_config({"agents": {"count": 1, "ids": ["alice"]}, "runtime": {"mode": "fake"}})
            specs = {"alice": {
                "schema_version": 1, "run_id": "run-hb", "agent_id": "alice", "role": "player",
                "state_root": str(root / "agents" / "alice"), "shell_enabled": False,
                "heartbeat_s": 10, "agent_config": {"agent_id": "alice"}, "model": {"kind": "fake"},
            }}
            manager = RunnerManager(
                run_dir=root, config=config, specs=specs,
                token_map={"tok-alice": {"agent_id": "alice", "role": "player"}},
                service_handler=None, runner_env={"PATH": os.environ.get("PATH", "")},
            )
            state = manager.states["alice"]
            # Simulate a finished/dead old heartbeat task.
            old_task = asyncio.create_task(asyncio.sleep(0))
            await old_task
            state["heartbeat_task"] = old_task

            class FakeProcess:
                returncode = None

                async def wait(self):
                    await asyncio.sleep(60)
                    return 0

            async def fake_spawn(agent):
                manager.states[agent]["ready_info"] = {"agent_id": agent}
                manager.states[agent]["ready_event"].set()
                return FakeProcess()

            async def fake_hb_watch(agent):
                await asyncio.sleep(60)

            with mock.patch.object(manager, "_spawn", fake_spawn), \
                 mock.patch.object(manager, "_heartbeat_watch", fake_hb_watch):
                await manager._restart("alice")
                new_task = state["heartbeat_task"]
                self.assertIsNotNone(new_task)
                self.assertIsNot(new_task, old_task)
                self.assertFalse(new_task.done())
                new_task.cancel()
                try:
                    await new_task
                except asyncio.CancelledError:
                    pass


if __name__ == "__main__":
    unittest.main()
