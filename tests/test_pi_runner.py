"""End-to-end tests for the real Pi coding-agent runner (``pi_runner.py``).

These tests launch ``python -m minecraft_harness.pi_runner`` as a subprocess and
drive it with:

* a scripted loopback OpenAI-compatible upstream (fake model);
* a loopback runner RPC server (fake control plane / ServiceHub);
* the real installed Pi CLI (``pi_runtime/node_modules/.../cli.js``) and Node 22.

They prove that Pi's built-in tools actually run (bash writes a proof file),
model attempts are reserved/settled and ledgered, sessions resume across a
restart, and SIGTERM stops the run cleanly.  No Docker, no experiment and no
external network are involved; the module skips if Node or the Pi CLI is absent.

Run in the disposable test env::

    PYTHONPATH=$PWD/src:$PWD/.venv/lib/python3.11/site-packages \
        .test-venv/bin/python -m pytest -q tests/test_pi_runner.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPO / "src"
PI_CLI = Path(os.environ.get(
    "HARNESS_PI_CLI",
    str(REPO / "pi_runtime" / "node_modules" / "@earendil-works" /
        "pi-coding-agent" / "dist" / "bundle" / "cli.js"),
))
HAVE_PI_RUNTIME = shutil.which("node") is not None and PI_CLI.is_file()

TOKEN = "pi-test-token"
MAX_TURNS = 2


def openai_usage(prompt: int = 10, completion: int = 3) -> dict[str, int]:
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def sse_response(delta: dict[str, Any], finish_reason: str = "stop",
                 usage: dict[str, Any] | None = None) -> bytes:
    chunks = [
        {"id": "chunk", "object": "chat.completion.chunk", "model": "fake-upstream",
         "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {"id": "chunk", "object": "chat.completion.chunk", "model": "fake-upstream",
         "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
         **({"usage": usage} if usage is not None else {})},
    ]
    return b"".join(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n"
                    for chunk in chunks) + b"data: [DONE]\n\n"


def tool_call_delta(name: str, arguments: str, call_id: str = "call_1") -> dict[str, Any]:
    return {"role": "assistant", "content": None, "tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": arguments}}]}


class FakeUpstream:
    """Scripted loopback OpenAI-compatible endpoint used by the proxy."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.responses: list[bytes] = []
        self.default = sse_response({"role": "assistant", "content": "finished work"},
                                    usage=openai_usage())
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> str:
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                with upstream.lock:
                    upstream.requests.append({"body": body, "headers": dict(self.headers)})
                    payload = upstream.responses.pop(0) if upstream.responses else upstream.default
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = True

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        self._server = server
        self.base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)

    def set_script(self, *payloads: bytes) -> None:
        with self.lock:
            self.responses = list(payloads)

    def request_bodies(self) -> list[dict[str, Any]]:
        with self.lock:
            return [item["body"] for item in self.requests]

    def reset_requests(self) -> None:
        with self.lock:
            self.requests.clear()


class FakePiHub:
    """Minimal ServiceHub/RunnerManager RPC surface for one Pi runner."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self.artifacts: list[str] = []
        self.reservations: list[str] = []
        self.settlements: list[dict[str, Any]] = []
        self.ready: dict[str, Any] | None = None
        self.finished: dict[str, Any] | None = None
        self.heartbeats: list[dict[str, Any]] = []
        self.ready_event = asyncio.Event()
        self.finished_event = asyncio.Event()
        self.event_signal = asyncio.Event()
        self.stop_requested = False
        self.reserve_error: Exception | None = None

    async def handle(self, agent_id: str, role: str, method: str,
                     params: dict[str, Any]) -> Any:
        params = params if isinstance(params, dict) else {}
        if method == "runner.ready":
            self.ready = dict(params)
            self.ready_event.set()
            return {"accepted": True}
        if method == "runner.heartbeat":
            self.heartbeats.append(dict(params))
            return {"accepted": True}
        if method == "runner.finished":
            self.finished = dict(params)
            self.finished_event.set()
            return {"accepted": True}
        if method == "recorder.append":
            event = {"kind": params.get("kind"), "payload": params.get("payload"),
                     "actor_id": agent_id}
            with self.lock:
                self.events.append(event)
            self.event_signal.set()
            return {"event_seq": len(self.events)}
        if method == "recorder.put_artifact":
            text = str(params.get("text", ""))
            with self.lock:
                self.artifacts.append(text)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            return {"hash": digest, "sha256": digest, "path": "artifacts/" + digest}
        if method == "budget.wait_admission":
            return {"admitted": True, "stop": False}
        if method == "budget.validate_request":
            return None
        if method == "budget.reserve":
            if self.reserve_error is not None:
                raise self.reserve_error
            reservation = f"res-{len(self.reservations) + 1}"
            with self.lock:
                self.reservations.append(reservation)
            return reservation
        if method == "budget.settle":
            with self.lock:
                self.settlements.append(dict(params))
            return None
        if method == "budget.stop_requested":
            return bool(self.stop_requested)
        raise AssertionError(f"unexpected RPC method: {method}")

    def kinds(self) -> list[str]:
        with self.lock:
            return [event["kind"] for event in self.events]

    def events_of(self, kind: str) -> list[dict[str, Any]]:
        with self.lock:
            return [event for event in self.events if event["kind"] == kind]

    def artifact_corpus(self) -> str:
        with self.lock:
            return "\n".join(self.artifacts)

    async def wait_for_event(self, kind: str, timeout: float = 60) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            matches = self.events_of(kind)
            if matches:
                return matches[-1]
            await asyncio.sleep(0.05)
        raise AssertionError(f"ledger event {kind} never arrived; kinds={self.kinds()}")


@unittest.skipUnless(HAVE_PI_RUNTIME, "Node 22 and the Pi CLI runtime are required")
class PiRunnerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.stop)
        self.hub = FakePiHub()
        from minecraft_harness.runner_rpc import RpcServer

        self.server = RpcServer(self.root / "control.sock",
                                {TOKEN: {"agent_id": "player1", "role": "player"}},
                                self.hub.handle)
        await self.server.start()
        self._processes: list[asyncio.subprocess.Process] = []

    async def asyncTearDown(self):
        for process in self._processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        await self.server.close()

    # -- helpers ---------------------------------------------------------
    def make_spec(self, *, agent_id: str = "player1", role: str = "player",
                  state_root: Path | None = None, workspace: Path | None = None,
                  cli_environment: dict[str, str] | None = None,
                  api_key_env: str | None = None,
                  extra: dict[str, Any] | None = None) -> Path:
        state_root = state_root or (self.root / "state")
        workspace = workspace or (self.root / "workspace")
        workspace.mkdir(parents=True, exist_ok=True)
        reference = self.root / "reference"
        reference.mkdir(parents=True, exist_ok=True)
        pi_model: dict[str, Any] = {"base_url": self.upstream.base_url,
                                    "model": "fake-upstream", "timeout_s": 30}
        if api_key_env:
            pi_model["api_key_env"] = api_key_env
        document = {
            "schema_version": 1,
            "run_id": "pi-test-run",
            "agent_id": agent_id,
            "role": role,
            "runner_runtime": "pi",
            "state_root": str(state_root),
            "shell_enabled": False,
            "heartbeat_s": 1,
            "pi_cli": str(PI_CLI),
            "pi_context_window": 64000,
            "workspace_root": str(workspace),
            "reference_root": str(reference),
            "team_memory_root": str(self.root / "memory" / "team"),
            "broker_socket": None,
            "cli_environment": cli_environment or {},
            "agent_config": {
                "agent_id": agent_id,
                "goal": "Do a small proof task in the workspace.",
                "peers": [],
                "profile": "paper_aligned",
                "context_chars": 48000,
                "max_turns": MAX_TURNS,
            },
            "model": {"kind": "fake"},
            "pi_model": pi_model,
        }
        if extra:
            document.update(extra)
        spec_path = self.root / f"{agent_id}-{len(list(self.root.glob('*.json')))}.json"
        spec_path.write_text(json.dumps(document))
        os.chmod(spec_path, 0o600)
        return spec_path

    def child_env(self, spec_path: Path) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(SOURCE_ROOT),
            "HARNESS_RUNNER_SOCKET": str(self.root / "control.sock"),
            "HARNESS_RUNNER_TOKEN": TOKEN,
            "HARNESS_RUNNER_AGENT": "player1",
            "HARNESS_RUNNER_ROLE": "player",
            "HARNESS_RUNNER_SPEC": str(spec_path),
        }

    async def spawn(self, spec_path: Path, env: dict[str, str] | None = None,
                    role: str = "player") -> asyncio.subprocess.Process:
        environment = env or self.child_env(spec_path)
        environment = {**environment, "HARNESS_RUNNER_ROLE": role}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "minecraft_harness.pi_runner",
            cwd=str(self.root), env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._processes.append(process)
        return process

    async def communicate(self, process: asyncio.subprocess.Process,
                          timeout: float = 30) -> tuple[bytes, bytes]:
        return await asyncio.wait_for(process.communicate(), timeout)

    # -- tests -----------------------------------------------------------
    async def test_real_pi_runs_bash_and_reports_metered_completion(self):
        with mock.patch.dict(os.environ, {"MC_PI_TEST_MODEL_KEY": "sk-test-secret"}):
            spec_path = self.make_spec(
                cli_environment={"MC_AGENT_ID": "player1",
                                 "MC_AGENT_TOKEN": "player-token",
                                 "MC_RUNTIME_URL": "http://127.0.0.1:9"},
                api_key_env="MC_PI_TEST_MODEL_KEY")
            self.upstream.set_script(
                sse_response(tool_call_delta(
                    "bash", json.dumps({"command":
                                        "printf proof > proof.txt; env > envdump.txt; "
                                        "cat /proc/$PPID/environ > procenv.txt 2>/dev/null; "
                                        "echo $? > proc_exit.txt; "
                                        "mc --help > mc_help.txt 2>&1; echo $? > mc_exit.txt; "
                                        "echo done"})),
                    finish_reason="tool_calls", usage=openai_usage()),
                sse_response({"role": "assistant", "content": "the proof file exists"},
                             usage=openai_usage()),
                sse_response({"role": "assistant", "content": "continued work"},
                             usage=openai_usage()),
            )
            process = await self.spawn(spec_path)
            await asyncio.wait_for(self.hub.ready_event.wait(), 60)
            # While the Pi process is still alive, a same-uid sibling cannot read
            # its environment (LD_PRELOAD prctl guard made it non-dumpable).
            pi_pid = None
            for _attempt in range(1200):
                starts = self.hub.events_of("agent_started")
                if starts and starts[0]["payload"].get("pi_pid"):
                    pi_pid = starts[0]["payload"]["pi_pid"]
                    break
                await asyncio.sleep(0.05)
            self.assertIsInstance(pi_pid, int)
            with self.assertRaises(PermissionError):
                Path(f"/proc/{pi_pid}/environ").read_bytes()
            await asyncio.wait_for(self.hub.finished_event.wait(), 120)
            stdout, stderr = await self.communicate(process)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout, b"")
        # runner.ready carried real Pi interface hashes and the runner pid.
        ready = self.hub.ready or {}
        self.assertEqual(ready.get("agent_id"), "player1")
        self.assertEqual(ready.get("role"), "player")
        self.assertEqual(len(ready.get("prompt_sha256", "")), 64)
        self.assertEqual(len(ready.get("tools_sha256", "")), 64)
        self.assertEqual(ready.get("pid"), process.pid)
        # runner.finished reports a bounded turn-limited end.
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("agent_id"), "player1")
        self.assertEqual(result.get("status"), "turns_exhausted")
        self.assertEqual(result.get("turns"), MAX_TURNS)
        # Pi's built-in bash really executed in the workspace.
        workspace = self.root / "workspace"
        self.assertEqual((workspace / "proof.txt").read_text(), "proof")
        kinds = self.hub.kinds()
        for expected in ("agent_started", "tool_intent", "tool_result", "agent_turn",
                         "model_request", "model_response", "agent_stopped"):
            self.assertIn(expected, kinds)
        self.assertEqual(kinds.count("agent_started"), MAX_TURNS)
        tool_intent = self.hub.events_of("tool_intent")[0]["payload"]
        self.assertEqual(tool_intent["tool"], "bash")
        self.assertEqual(tool_intent["idempotency"], "side_effect")
        self.assertEqual(len(tool_intent["args_sha256"]), 64)
        tool_result = self.hub.events_of("tool_result")[0]["payload"]
        self.assertFalse(tool_result["is_error"])
        self.assertIn("result_ref", tool_result)
        self.assertTrue(any("done" in artifact for artifact in [self.hub.artifact_corpus()]))
        # Every model attempt was reserved and settled exactly once with usage.
        self.assertGreaterEqual(len(self.hub.reservations), 3)
        self.assertEqual([item["reservation_id"] for item in self.hub.settlements],
                         self.hub.reservations)
        for settlement in self.hub.settlements:
            self.assertEqual(settlement["usage"]["total_tokens"], 13)
        model_request = self.hub.events_of("model_request")[0]["payload"]
        self.assertEqual(model_request["purpose"], "agent_decision")
        self.assertEqual(model_request["role"], "player")
        self.assertEqual(model_request["reservation_id"], self.hub.reservations[0])
        # The Pi child/bash environment carries no tokens or upstream secrets.
        envdump = (workspace / "envdump.txt").read_text()
        for secret_marker in ("MC_AGENT_TOKEN", "HARNESS_RUNNER_TOKEN",
                              "HARNESS_PI_BRIDGE_TOKEN", "sk-test-secret",
                              "player-token"):
            self.assertNotIn(secret_marker, envdump, secret_marker)
        self.assertIn("MC_RUNTIME_URL", envdump)  # non-secret CLI routing remains
        # The bootstrap payload arrived via a one-shot FD and was closed by the
        # extension, so neither the env nor /proc exposes it, and no TCP URL exists.
        self.assertNotIn("HARNESS_PI_BOOTSTRAP_FD", envdump)
        self.assertNotIn("HARNESS_PI_BRIDGE_TOKEN_FD", envdump)
        self.assertNotIn("HARNESS_PI_BRIDGE_URL", envdump)
        # The LD_PRELOAD guard made the Pi process (and bash) non-dumpable, so
        # a model-directed bash cannot read /proc/<Pi>/environ at all.
        self.assertIn("prctl_guard", envdump)
        self.assertEqual((workspace / "procenv.txt").read_bytes(), b"")
        self.assertNotEqual((workspace / "proc_exit.txt").read_text().strip(), "0")
        # The mc wrapper still works: it sourced the 0600 credential file only
        # for the program_cli child and printed its usage.
        self.assertEqual((workspace / "mc_exit.txt").read_text().strip(), "0")
        self.assertIn("usage", (workspace / "mc_help.txt").read_text().lower())
        self.assertEqual((self.root / "state" / "bin" / "mc-env").stat().st_mode & 0o777,
                         0o600)
        # models.json is never written to disk (mcproxy registered in memory via mc-ipc.js).
        agent_dir = self.root / "state" / "home" / ".pi" / "agent"
        self.assertFalse((agent_dir / "models.json").exists())
        state_text = "\n".join(
            path.read_text(errors="replace")
            for path in (self.root / "state").rglob("*")
            if path.is_file() and path.suffix in {".json", ".jsonl", ".txt", ".log"})
        self.assertNotIn("sk-test-secret", state_text)
        # Pi session state is durable for resume.
        self.assertTrue(list((self.root / "state" / "pi-sessions").rglob("*.jsonl")))

    async def test_runner_environment_is_not_readable_via_proc(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc credential test")
        spec_path = self.make_spec(api_key_env="MC_PI_TEST_MODEL_KEY")
        with mock.patch.dict(os.environ, {"MC_PI_TEST_MODEL_KEY": "sk-proc-secret"}):
            process = await self.spawn(spec_path)
            await asyncio.wait_for(self.hub.ready_event.wait(), 60)
            try:
                with self.assertRaises(PermissionError):
                    with open(f"/proc/{process.pid}/environ", "rb") as handle:
                        handle.read()
            finally:
                process.kill()
                await process.wait()

    async def test_no_progress_continuations_end_as_stalled(self):
        spec_path = self.make_spec()
        document = json.loads(spec_path.read_text(encoding="utf-8"))
        document["agent_config"]["max_turns"] = 10
        document["agent_config"]["max_no_progress_turns"] = 2
        spec_path.write_text(json.dumps(document), encoding="utf-8")
        self.upstream.set_script(
            sse_response({"role": "assistant", "content": "idle one"}),
            sse_response({"role": "assistant", "content": "idle two"}),
            sse_response({"role": "assistant", "content": "idle three"}),
        )
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        _stdout, stderr = await self.communicate(process)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("status"), "stalled")
        self.assertEqual(result.get("reason"), "no_progress_turns")
        self.assertLessEqual(len(self.hub.settlements), 2)

    async def test_pi_session_resumes_after_a_restart(self):
        spec_path = self.make_spec()
        self.upstream.set_script(
            sse_response(tool_call_delta(
                "bash", json.dumps({"command": "printf proof > proof.txt; echo done"})),
                finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "done"}),
            sse_response({"role": "assistant", "content": "continued"}),
        )
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        await self.communicate(process)
        self.assertEqual(process.returncode, 0)
        session_files = list((self.root / "state" / "pi-sessions").rglob("*.jsonl"))
        self.assertEqual(len(session_files), 1)
        first_run_requests = self.upstream.request_bodies()
        self.assertGreaterEqual(len(first_run_requests), 1)
        # Restart the runner against the same spec: Pi --continue must restore
        # the previous conversation instead of starting a fresh session.
        self.hub.ready_event = asyncio.Event()
        self.hub.finished_event = asyncio.Event()
        self.upstream.reset_requests()
        self.upstream.set_script()
        second = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        await self.communicate(second)
        self.assertEqual(second.returncode, 0)
        session_files_after = list((self.root / "state" / "pi-sessions").rglob("*.jsonl"))
        self.assertEqual(len(session_files_after), 1)  # same session file
        second_requests = self.upstream.request_bodies()
        self.assertGreaterEqual(len(second_requests), 1)
        messages = second_requests[0].get("messages") or []
        # Resumed context carries earlier turns (system + prior messages + the
        # resume prompt), far more than a fresh session's single user prompt.
        self.assertGreater(len(messages), 3)
        combined = json.dumps(messages, ensure_ascii=False)
        self.assertIn("proof", combined)  # earlier transcript is present
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("status"), "turns_exhausted")

    async def test_sigterm_aborts_pi_and_reports_stopped(self):
        spec_path = self.make_spec()
        self.upstream.set_script(
            sse_response(tool_call_delta(
                "bash", json.dumps({"command": "sleep 30"})),
                finish_reason="tool_calls"),
        )
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await self.hub.wait_for_event("tool_intent", timeout=60)
        process.send_signal(signal.SIGTERM)
        await asyncio.wait_for(self.hub.finished_event.wait(), 60)
        stdout, stderr = await self.communicate(process, timeout=30)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout, b"")
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("agent_id"), "player1")
        self.assertEqual(result.get("status"), "stopped")
        self.assertIn("agent_stopped", self.hub.kinds())

    async def test_budget_denial_ends_with_budget_exhausted_without_upstream_call(self):
        spec_path = self.make_spec()
        from minecraft_harness.budget import BudgetExhausted

        self.hub.reserve_error = BudgetExhausted("team model budget exhausted")
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        await self.communicate(process)
        self.assertEqual(process.returncode, 0)
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("status"), "budget_exhausted")
        self.assertEqual(self.upstream.request_bodies(), [])
        self.assertEqual(self.hub.reservations, [])
        self.assertIn("agent_stopped", self.hub.kinds())

    async def test_missing_node_is_a_clear_startup_error(self):
        spec_path = self.make_spec()
        env = {**self.child_env(spec_path), "HARNESS_NODE": "/nonexistent/node-binary"}
        process = await self.spawn(spec_path, env=env)
        stdout, stderr = await self.communicate(process, timeout=30)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(stdout, b"")
        document = json.loads(stderr.decode("utf-8").strip().splitlines()[-1])
        self.assertIn("__runner_error__", document)
        self.assertIn("Node.js", document["__runner_error__"]["message"])

    async def test_observer_role_is_rejected_with_a_clear_startup_error(self):
        spec_path = self.make_spec(agent_id="observer", role="observer")
        env = {**self.child_env(spec_path), "HARNESS_RUNNER_AGENT": "observer"}
        process = await self.spawn(spec_path, role="observer", env=env)
        stdout, stderr = await self.communicate(process, timeout=30)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(stdout, b"")
        document = json.loads(stderr.decode("utf-8").strip().splitlines()[-1])
        self.assertIn("__runner_error__", document)
        self.assertIn("role=player", document["__runner_error__"]["message"])

    async def test_python_runner_runtime_spec_is_rejected(self):
        spec_path = self.make_spec(extra={"runner_runtime": "python"})
        process = await self.spawn(spec_path)
        stdout, stderr = await self.communicate(process, timeout=30)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(stdout, b"")
        document = json.loads(stderr.decode("utf-8").strip().splitlines()[-1])
        self.assertIn("__runner_error__", document)

    async def test_real_pi_team_memory_snapshot_kv_cache_and_external_hint(self):
        team_dir = self.root / "memory" / "team"
        team_dir.mkdir(parents=True, exist_ok=True)
        (team_dir / "PINNED.md").write_text(
            "# Permanent Lesson\nAlways verify state before continuing.\n",
            encoding="utf-8",
        )
        workspace = self.root / "workspace"
        priv_dir = workspace / "memory" / "private"
        priv_dir.mkdir(parents=True, exist_ok=True)
        (priv_dir / "notes.md").write_text("# Private\nmy private note\n", encoding="utf-8")
        peer_target = team_dir / "helper.js"
        (workspace / "peer_sim.py").write_text(
            f"from pathlib import Path\nPath({str(peer_target)!r}).write_text('export const ok = true;\\n', encoding='utf-8')\nprint('peer_wrote')\n",
            encoding="utf-8",
        )
        spec_path = self.make_spec(extra={"shared_memory": True})
        self.upstream.set_script(
            sse_response(
                tool_call_delta("bash", json.dumps({"command": "python3 peer_sim.py"})),
                finish_reason="tool_calls",
                usage=openai_usage(),
            ),
            sse_response({"role": "assistant", "content": "synced"}, usage=openai_usage()),
            sse_response({"role": "assistant", "content": "done"}, usage=openai_usage()),
        )
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        _stdout, stderr = await self.communicate(process)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))

        requests = self.upstream.request_bodies()
        self.assertGreaterEqual(len(requests), 2)
        first_user_1 = next(m for m in requests[0]["messages"] if m.get("role") == "user")
        first_user_2 = next(m for m in requests[1]["messages"] if m.get("role") == "user")
        self.assertIn("<shared-memory-snapshot>", json.dumps(first_user_1))
        self.assertIn("Always verify state before continuing.", json.dumps(first_user_1))
        self.assertIn("<private-memory-index>", json.dumps(first_user_1))
        self.assertIn("notes.md", json.dumps(first_user_1))
        # KV-cache safety: first user message stays byte-for-byte identical after external write.
        self.assertEqual(first_user_1, first_user_2)
        # External change hints enabled by default for shared team memory.
        tool_msgs = [m for m in requests[1]["messages"] if m.get("role") == "tool"]
        self.assertTrue(tool_msgs, requests[1]["messages"])
        self.assertIn("shared memory updated by teammate", json.dumps(tool_msgs[-1]))
        self.assertIn("helper.js", json.dumps(tool_msgs[-1]))
        # Collaboration-neutral appendix check.
        sys_prompt = json.dumps(requests[0]["messages"][0])
        for removed in (
            "Split into independent",
            "Chat hygiene",
            "per-player files",
            "clean up active controls/goals in `finally`",
        ):
            self.assertNotIn(removed, sys_prompt)

    def test_team_memory_hints_false_disables_hints_in_spec_and_bootstrap(self):
        from types import SimpleNamespace
        from minecraft_harness.pi_runner import _validate_spec
        spec_path = self.make_spec(extra={"shared_memory": True, "team_memory_hints": False})
        document = json.loads(spec_path.read_text(encoding="utf-8"))
        env = SimpleNamespace(
            agent_id="player1", role="player", run_id="pi-test-run", spec_path=spec_path,
        )
        spec = _validate_spec(document, env)
        self.assertFalse(spec.team_memory_hints)
        self.assertFalse(
            bool(spec.shared_memory and spec.team_memory_root is not None and spec.team_memory_hints)
        )

    async def test_real_pi_shared_memory_false_disables_team_memory_hooks(self):
        team_dir = self.root / "memory" / "team"
        team_dir.mkdir(parents=True, exist_ok=True)
        (team_dir / "PINNED.md").write_text(
            "# Permanent Lesson\nSECRET_SHARED_MARKER\n",
            encoding="utf-8",
        )
        workspace = self.root / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        peer_target = team_dir / "helper.js"
        (workspace / "peer_sim.py").write_text(
            f"from pathlib import Path\nPath({str(peer_target)!r}).write_text('export const ok = true;\\n', encoding='utf-8')\nprint('peer_wrote')\n",
            encoding="utf-8",
        )
        spec_path = self.make_spec(extra={"shared_memory": False, "team_memory_root": None})
        self.upstream.set_script(
            sse_response(
                tool_call_delta("bash", json.dumps({"command": "python3 peer_sim.py"})),
                finish_reason="tool_calls",
                usage=openai_usage(),
            ),
            sse_response({"role": "assistant", "content": "ok"}, usage=openai_usage()),
            sse_response({"role": "assistant", "content": "done"}, usage=openai_usage()),
        )
        process = await self.spawn(spec_path)
        await asyncio.wait_for(self.hub.ready_event.wait(), 60)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        _stdout, stderr = await self.communicate(process)
        self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))

        corpus = json.dumps(self.upstream.request_bodies())
        self.assertNotIn("<shared-memory-snapshot>", corpus)
        self.assertNotIn("shared memory updated by teammate", corpus)
        self.assertNotIn("SECRET_SHARED_MARKER", corpus)




class McWrapperCredentialTests(unittest.TestCase):
    """The mc wrapper sources the player token only for the program_cli child."""

    def test_env_file_is_mode_0600_and_exported_only_to_the_cli_child(self):
        from minecraft_harness import pi_runner

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env_path = root / "mc-env"
            pi_runner._write_mc_env_file(env_path, {
                "MC_AGENT_TOKEN": "tok'en with space",
                "MC_RUNTIME_URL": "http://127.0.0.1:9",
            })
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)
            fake_python = root / "fake-python"
            fake_python.write_text(
                "#!/bin/sh\n"
                "printf 'TOKEN=%s\\nURL=%s\\n' \"$MC_AGENT_TOKEN\" \"$MC_RUNTIME_URL\"\n")
            fake_python.chmod(0o700)
            wrapper = root / "mc"
            wrapper.write_text(pi_runner._mc_wrapper_text(str(fake_python), env_path))
            wrapper.chmod(0o700)
            environment = {"PATH": "/usr/bin:/bin", "HOME": str(root)}
            completed = subprocess.run([str(wrapper)], env=environment,
                                       capture_output=True, text=True, timeout=10)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("TOKEN=tok'en with space", completed.stdout)
            self.assertIn("URL=http://127.0.0.1:9", completed.stdout)
            # The wrapper itself never leaks the credential into a bare shell:
            # only the exec'd program_cli child sees it.
            probe = subprocess.run(
                ["/bin/sh", "-c",
                 "set -a; . '{}'; set +a; env".format(env_path)],
                env=environment, capture_output=True, text=True)
            self.assertIn("MC_AGENT_TOKEN=tok'en with space", probe.stdout)

    def test_sensitive_cli_environment_is_classified_and_filtered(self):
        from minecraft_harness import pi_runner

        values = {"MC_AGENT_TOKEN": "t", "MC_SUBMISSION_AUTHORITY": "a",
                  "MC_RUNTIME_URL": "http://x", "MC_AGENT_ID": "player1",
                  "SOME_API_KEY": "k"}
        secrets_map = pi_runner._cli_environment_secrets(values)
        self.assertEqual(set(secrets_map), {"MC_AGENT_TOKEN",
                                            "MC_SUBMISSION_AUTHORITY",
                                            "SOME_API_KEY"})
        self.assertNotIn("MC_RUNTIME_URL", secrets_map)
        self.assertNotIn("MC_AGENT_ID", secrets_map)

    def test_bootstrap_fd_is_an_inheritable_pipe(self):
        from minecraft_harness import pi_runner

        payload = {"proxy_socket": "\x00mc-pi-proxy", "proxy_token": "tok-1",
                   "bridge_socket": "\x00mc-pi-bridge", "bridge_token": "tok-2"}
        fd = pi_runner._create_bootstrap_fd(payload)
        try:
            self.assertTrue(os.get_inheritable(fd))
            decoded = json.loads(os.read(fd, 4096).decode("utf-8"))
            self.assertEqual(decoded, payload)
        finally:
            os.close(fd)

    def test_scrub_removes_pi_cli_auth_files(self):
        from minecraft_harness import pi_runner

        with tempfile.TemporaryDirectory() as directory:
            agent_dir = Path(directory)
            for name in ("models.json", "models-store.json", "auth.json"):
                (agent_dir / name).write_text("{}")
            (agent_dir / "session.jsonl").write_text("{}")
            pi_runner._scrub_pi_cli_auth_files(agent_dir)
            self.assertFalse((agent_dir / "models.json").exists())
            self.assertFalse((agent_dir / "models-store.json").exists())
            self.assertFalse((agent_dir / "auth.json").exists())
            self.assertTrue((agent_dir / "session.jsonl").exists())



class PrctlGuardTests(unittest.TestCase):
    """LD_PRELOAD guard: on-demand compiled 5-line PR_SET_DUMPABLE=0 + PeerCredGate."""

    def test_guard_makes_exec_children_non_dumpable_and_hides_proc_environ(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux prctl guard test")
        from minecraft_harness.pi_security import ensure_prctl_guard_so

        source = (REPO / "pi_runtime" / "prctl_guard.c" if "REPO" in globals()
                  else Path(__file__).resolve().parents[1] / "pi_runtime" / "prctl_guard.c")
        with tempfile.TemporaryDirectory() as cache_dir:
            guard = ensure_prctl_guard_so(source, cache_dir=cache_dir)
            self.assertTrue(guard.is_file())
            self.assertEqual(guard.stat().st_mode & 0o777, 0o755)
            probe = (
                "import ctypes, time\n"
                "libc = ctypes.CDLL(None)\n"
                "libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]\n"
                "print('DUMPABLE', libc.prctl(3, 0, 0, 0, 0), flush=True)\n"
                "time.sleep(5)\n"
            )
            with subprocess.Popen(
                [sys.executable, "-c", probe],
                env={**os.environ, "LD_PRELOAD": str(guard)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                try:
                    line = process.stdout.readline().strip()
                    self.assertEqual(line, "DUMPABLE 0")
                    with self.assertRaises(PermissionError):
                        Path(f"/proc/{process.pid}/environ").read_bytes()
                finally:
                    process.kill()
                    process.wait(timeout=5)

    def test_peer_cred_gate_is_fail_closed_and_matches_pid_uid(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux SO_PEERCRED test")
        import socket
        from minecraft_harness.pi_security import PeerCredGate

        s1, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            gate = PeerCredGate(wait_s=0.01)
            # Fail closed before allowed_pid is set.
            self.assertFalse(gate.peer_allowed(s1))
            gate.set_allowed_pid(os.getpid() + 1)
            self.assertFalse(gate.peer_allowed(s1))
            gate.set_allowed_pid(os.getpid())
            self.assertTrue(gate.peer_allowed(s1))
        finally:
            s1.close()
            s2.close()

    def test_pi_compaction_settings_scale_with_context_window(self):
        import stat
        import tempfile
        from minecraft_harness.pi_runner import _pi_compaction_settings, _write_pi_settings_file

        s64 = _pi_compaction_settings(64000)["compaction"]
        self.assertTrue(s64["enabled"])
        self.assertEqual(s64["reserveTokens"], 12800)
        self.assertEqual(s64["keepRecentTokens"], 8000)

        s128 = _pi_compaction_settings(128000)["compaction"]
        self.assertTrue(s128["enabled"])
        self.assertEqual(s128["reserveTokens"], 24576)
        self.assertEqual(s128["keepRecentTokens"], 16000)
        self.assertLess(128000 - s128["reserveTokens"], 128000 - 4096 - 4096)

        s256_16k = _pi_compaction_settings(256000, max_output_tokens=16384)["compaction"]
        self.assertTrue(s256_16k["enabled"])
        self.assertEqual(s256_16k["reserveTokens"], 36864)
        self.assertEqual(s256_16k["keepRecentTokens"], 24000)
        self.assertLess(256000 - s256_16k["reserveTokens"], 256000 - 16384 - 4096)

        s256_64k = _pi_compaction_settings(256000, max_output_tokens=65536)["compaction"]
        self.assertTrue(s256_64k["enabled"])
        self.assertEqual(s256_64k["reserveTokens"], 85333)
        self.assertEqual(s256_64k["keepRecentTokens"], 24000)
        self.assertLess(256000 - s256_64k["reserveTokens"], 256000 - 65536 - 4096)

        s256_trig = _pi_compaction_settings(
            256000, max_output_tokens=65536, compaction_trigger_tokens=112000
        )["compaction"]
        self.assertTrue(s256_trig["enabled"])
        self.assertEqual(s256_trig["reserveTokens"], 144000)
        self.assertEqual(s256_trig["keepRecentTokens"], 24000)

        s256_high_trig = _pi_compaction_settings(
            256000, max_output_tokens=65536, compaction_trigger_tokens=200000
        )["compaction"]
        self.assertEqual(s256_high_trig["reserveTokens"], 85333)
        self.assertEqual(s256_high_trig["keepRecentTokens"], 24000)

        s_retry0 = _pi_compaction_settings(256000, max_retries=0)
        self.assertEqual(s_retry0["retry"], {"enabled": False, "maxRetries": 0, "provider": {"maxRetries": 0}})
        s_retry3 = _pi_compaction_settings(256000, max_retries=3)
        self.assertEqual(s_retry3["retry"], {"enabled": True, "maxRetries": 3, "provider": {"maxRetries": 3}})

        with tempfile.TemporaryDirectory() as tmp:
            path = _write_pi_settings_file(Path(tmp), 128000)
            self.assertEqual(path.name, "settings.json")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["compaction"], s128)
            path2 = _write_pi_settings_file(Path(tmp), 256000, max_output_tokens=16384)
            self.assertEqual(stat.S_IMODE(path2.stat().st_mode), 0o600)
            self.assertEqual(json.loads(path2.read_text(encoding="utf-8"))["compaction"], s256_16k)
            path3 = _write_pi_settings_file(
                Path(tmp), 256000, max_output_tokens=65536, compaction_trigger_tokens=112000
            )
            self.assertEqual(stat.S_IMODE(path3.stat().st_mode), 0o600)
            self.assertEqual(json.loads(path3.read_text(encoding="utf-8"))["compaction"], s256_trig)

    def test_prepare_memory_home_links_prevents_workspace_split_brain(self):
        import tempfile
        from minecraft_harness.pi_runner import _prepare_memory_home_links

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            workspace = root / "workspace"
            private_dir = workspace / "memory" / "private"
            team_dir = root / "shared_team"

            # Distinct team_dir: both ~/memory/team and <workspace>/memory/team point to it.
            _prepare_memory_home_links(home, private_dir, team_dir)
            home_team = home / "memory" / "team"
            ws_team = workspace / "memory" / "team"
            self.assertTrue(home_team.is_symlink())
            self.assertTrue(ws_team.is_symlink())
            self.assertEqual(os.readlink(home_team), str(team_dir))
            self.assertEqual(os.readlink(ws_team), str(team_dir))
            (ws_team / "world.md").write_text("shared", encoding="utf-8")
            self.assertEqual((home_team / "world.md").read_text(encoding="utf-8"), "shared")

            # Fallback team_dir == <workspace>/memory/team: must not create a self-symlink.
            fallback_home = root / "fallback_home"
            fallback_ws = root / "fallback_workspace"
            fallback_priv = fallback_ws / "memory" / "private"
            fallback_team = fallback_ws / "memory" / "team"
            _prepare_memory_home_links(fallback_home, fallback_priv, fallback_team)
            self.assertTrue((fallback_home / "memory" / "team").is_symlink())
            self.assertFalse(fallback_team.is_symlink())
            self.assertTrue(fallback_team.is_dir())

            # shared_memory=False (team_dir=None): both stale symlinks must be removed.
            _prepare_memory_home_links(home, private_dir, None)
            self.assertFalse(home_team.is_symlink())
            self.assertFalse(ws_team.is_symlink())

    def test_pi_model_descriptor_thinking_flags(self):
        from types import SimpleNamespace
        from minecraft_harness.pi_runner import _pi_model_descriptor

        disabled_spec = SimpleNamespace(
            pi_context_window=256000,
            pi_model={
                "model": "deepseek-v4.1-flash-1214",
                "max_output_tokens": 16384,
                "extra_body": {"thinking": {"type": "disabled"}},
            },
        )
        d_off = _pi_model_descriptor(disabled_spec)
        self.assertFalse(d_off["reasoning"])
        self.assertFalse(d_off["compat"]["supportsReasoningEffort"])
        self.assertNotIn("requiresReasoningContentOnAssistantMessages", d_off["compat"])
        self.assertEqual(d_off["samplingParams"], {"thinking": {"type": "disabled"}})

        enabled_spec = SimpleNamespace(
            pi_context_window=256000,
            pi_model={
                "model": "deepseek-v4.1-flash-1214",
                "max_output_tokens": 65536,
                "extra_body": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
            },
        )
        d_on = _pi_model_descriptor(enabled_spec)
        self.assertTrue(d_on["reasoning"])
        self.assertTrue(d_on["compat"]["supportsReasoningEffort"])
        self.assertEqual(d_on["compat"]["thinkingFormat"], "deepseek")
        self.assertFalse(d_on["compat"]["supportsStrictMode"])
        self.assertTrue(d_on["compat"]["requiresReasoningContentOnAssistantMessages"])
        self.assertEqual(d_on["maxTokens"], 65536)
        self.assertEqual(
            d_on["samplingParams"],
            {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
        )
        self.assertFalse(d_off["compat"]["supportsStrictMode"])

        from minecraft_harness.pi_runner import _pi_thinking_level_for_spec
        self.assertEqual(_pi_thinking_level_for_spec(enabled_spec), "xhigh")
        self.assertEqual(_pi_thinking_level_for_spec(disabled_spec), "off")
        high_spec = SimpleNamespace(pi_model={"extra_body": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}})
        self.assertEqual(_pi_thinking_level_for_spec(high_spec), "high")

    def test_system_prompt_includes_domain_neutral_hygiene_without_harness_terms(self):
        from types import SimpleNamespace
        from minecraft_harness.pi_runner import _system_prompt
        from tests.test_paper_interface import HARNESS_TERMS

        spec = SimpleNamespace(
            workspace_root=Path("/workspace"),
            reference_root=Path("/reference"),
            team_memory_root=Path("/memory/team"),
            shared_memory=True,
            memory_tools_enabled=False,
            web_enabled=True,
            agent_config={
                "profile": "paper_aligned",
                "leftover_policy": "allow",
                "goal": "Defeat the Ender Dragon.",
                "peers": ["player2", "player3", "player4"],
            },
        )
        prompt = _system_prompt(spec)
        lowered = prompt.lower()
        self.assertNotIn("your player identity is", lowered)
        self.assertIn("(private to your container)", lowered)
        self.assertIn("keep notes compact and prune outdated cautions", lowered)
        self.assertIn("pinned.md", lowered)
        self.assertIn("shared memory snapshot:", lowered)
        self.assertIn("closed-loop programs & helpers:", lowered)
        self.assertIn("persistent background monitors", lowered)
        self.assertIn("retire", lowered)
        self.assertIn("overwrite/reuse scratch script paths", lowered)
        self.assertIn("strategy adaptation", lowered)
        self.assertNotIn("teammates cannot read your /workspace", lowered)
        self.assertNotIn("clean up active controls/goals", lowered)
        self.assertNotIn("chat hygiene", lowered)
        self.assertNotIn("split into independent", lowered)
        self.assertNotIn("independent non-overlapping", lowered)
        self.assertNotIn("avoid polling teammates", lowered)
        self.assertIn("(async function(bot, require, console, globalThis)", prompt)
        self.assertIn("do not redeclare", lowered)
        self.assertIn("bundled automatically on submit", lowered)
        self.assertIn("`process` is unavailable", lowered)
        self.assertIn("`globalThis`/`global`", prompt)
        self.assertIn("default timeout is 180s", lowered)
        self.assertIn("never rolls back the world save", lowered)
        self.assertIn("mc submit --file <path> [--timeout-ms N]", prompt)
        self.assertIn("mc status --execution-id <id>", prompt)
        self.assertIn("mc cancel --execution-id <id>", prompt)
        self.assertNotIn("mc jobs", lowered)
        self.assertIn("web search tools (web_search, web_fetch):", lowered)

        spec_custom_to = SimpleNamespace(
            workspace_root=Path("/workspace"),
            reference_root=Path("/reference"),
            team_memory_root=Path("/memory/team"),
            shared_memory=True,
            memory_tools_enabled=False,
            web_enabled=False,
            agent_config={
                "profile": "paper_aligned",
                "leftover_policy": "allow",
                "program_timeout_ms": 90000,
                "goal": "Defeat the Ender Dragon.",
                "peers": ["player2"],
            },
        )
        self.assertIn("default timeout is 90s", _system_prompt(spec_custom_to).lower())
        self.assertNotIn("additional tools:", lowered)
        for term in HARNESS_TERMS:
            with self.subTest(term=term):
                self.assertNotIn(term, lowered)
        import re
        for strategy_word in (
            "blaze", "fortress", "nether", "stronghold", "diamond", "shield", "food", "apple",
            "bed", "gold", "piglin", "enderman", "village", "chest", "chests", "farm", "lava",
            "portal", "cave", "mob", "zombie", "skeleton", "iron", "wood", "stone", "armor",
            "torch", "pickaxe", "role", "roles", "rescue", "rescues", "warning", "warnings",
            "parallel",
        ):
            with self.subTest(strategy_word=strategy_word):
                self.assertIsNone(re.search(rf"\b{re.escape(strategy_word)}\b", lowered))

        spec_no_shared = SimpleNamespace(
            workspace_root=Path("/workspace"),
            reference_root=Path("/reference"),
            team_memory_root=None,
            shared_memory=False,
            memory_tools_enabled=False,
            web_enabled=False,
            agent_config={
                "profile": "paper_aligned",
                "leftover_policy": "allow",
                "goal": "Defeat the Ender Dragon.",
                "peers": [],
            },
        )
        prompt_no_shared = _system_prompt(spec_no_shared).lower()
        self.assertNotIn("~/memory/team", prompt_no_shared)
        self.assertNotIn("pinned.md", prompt_no_shared)
        self.assertNotIn("teammates cannot read your /workspace", prompt_no_shared)
        self.assertIn("closed-loop programs & helpers:", prompt_no_shared)
        self.assertIn("strategy adaptation:", prompt_no_shared)

        spec_with_id = SimpleNamespace(
            agent_id="player1",
            workspace_root=Path("/workspace"),
            reference_root=Path("/reference"),
            team_memory_root=Path("/memory/team"),
            shared_memory=True,
            memory_tools_enabled=False,
            web_enabled=False,
            agent_config={
                "agent_id": "player1",
                "profile": "paper_aligned",
                "leftover_policy": "allow",
                "goal": "Defeat the Ender Dragon.",
                "peers": ["player2", "player3", "player4"],
            },
        )
        prompt_with_id = _system_prompt(spec_with_id)
        self.assertIn("- Your player identity is player1.", prompt_with_id)
        self.assertNotIn("web_search", prompt_with_id)
        self.assertNotIn("web_fetch", prompt_with_id)

        spec_native_web = SimpleNamespace(
            workspace_root=Path("/workspace"),
            reference_root=Path("/reference"),
            team_memory_root=Path("/memory/team"),
            shared_memory=True,
            memory_tools_enabled=False,
            web_enabled=False,
            pi_model={"server_tools": [{"type": "deepseek_web_search", "name": "deepseek_web_search"}]},
            agent_config={
                "profile": "paper_aligned",
                "leftover_policy": "allow",
                "goal": "Defeat the Ender Dragon.",
                "peers": ["player2", "player3", "player4"],
            },
        )
        prompt_native = _system_prompt(spec_native_web)
        lowered_native = prompt_native.lower()
        self.assertIn("version control, a shell, file editing and web search", lowered_native)
        self.assertIn("built-in web search and url reading are enabled", lowered_native)
        self.assertIn("standard vanilla minecraft survival server with default gamerules and no gameplay plugins", lowered_native)
        self.assertNotIn("web_search", lowered_native)
        self.assertNotIn("web_fetch", lowered_native)
        for term in HARNESS_TERMS:
            with self.subTest(native_term=term):
                self.assertNotIn(term, lowered_native)
        for strategy_word in (
            "blaze", "fortress", "nether", "stronghold", "diamond", "shield", "food", "apple",
            "bed", "gold", "piglin", "enderman", "village", "chest", "chests", "farm", "lava",
            "portal", "cave", "mob", "zombie", "skeleton", "iron", "wood", "stone", "armor",
            "torch", "pickaxe", "role", "roles", "rescue", "rescues", "warning", "warnings",
            "parallel",
        ):
            with self.subTest(native_strategy_word=strategy_word):
                self.assertIsNone(re.search(rf"\b{re.escape(strategy_word)}\b", lowered_native))

    def test_scrub_pi_model_validates_server_tools(self):
        from minecraft_harness.pi_runner import PiRunnerError, _scrub_pi_model

        scrubbed = _scrub_pi_model({
            "base_url": "https://api.example.test/v1",
            "model": "deepseek-v4.1-flash-1214",
            "server_tools": ["deepseek_web_search", {"type": "deepseek_read_url", "name": "deepseek_read_url"}],
        })
        self.assertEqual(scrubbed["server_tools"], [
            {"type": "deepseek_web_search", "name": "deepseek_web_search"},
            {"type": "deepseek_read_url", "name": "deepseek_read_url"},
        ])
        with self.assertRaises(PiRunnerError):
            _scrub_pi_model({
                "base_url": "https://api.example.test/v1",
                "model": "deepseek-v4.1-flash-1214",
                "server_tools": ["unsupported_tool"],
            })


class PiSessionLoopCircuitBreakerTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_loop_circuit_breaks_on_proxy_errors_and_compaction_loop(self):
        from types import SimpleNamespace
        from minecraft_harness.pi_runner import _session_loop_inner

        class FakeStdin:
            def __init__(self) -> None:
                self.writes: list[bytes] = []

            def write(self, data: bytes) -> None:
                self.writes.append(data)

            async def drain(self) -> None:
                return None

            def is_closing(self) -> bool:
                return False

            def close(self) -> None:
                return None

        class FakeClient:
            async def call(self, method: str, params: Any = None, *, timeout_s: float | None = None) -> Any:
                return False

        def make_prepared(proxy: Any, agent_config: dict[str, Any]) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
            events: list[tuple[str, dict[str, Any]]] = []
            spec = SimpleNamespace(
                agent_id="player1",
                pi_model={"model": "fake"},
                agent_config=agent_config,
            )
            prepared = SimpleNamespace(
                spec=spec,
                proxy=proxy,
                client=FakeClient(),
                session_resume=False,
                session_rotated=False,
                append_event=lambda kind, payload: events.append((kind, payload)),
                enqueue_event=lambda fn: fn(),
                put_artifact=lambda value, limit, kind="": {"sha256": "deadbeef"},
            )
            return prepared, events

        # 1. Local proxy error streak trips pi_proxy_errors immediately.
        proxy_err = SimpleNamespace(
            denials=0,
            fatal_upstream_error=False,
            consecutive_upstream_errors=0,
            upstream_errors=0,
            last_upstream_status=None,
            proxy_errors=3,
            consecutive_proxy_errors=3,
            last_proxy_error="budget admission unavailable",
        )
        prepared, events = make_prepared(proxy_err, {
            "max_turns": 100,
            "max_no_progress_turns": 100,
            "max_model_failures": 3,
            "proxy_error_backoff_base_s": 0.001,
        })
        queue: asyncio.Queue = asyncio.Queue()
        await queue.put({"type": "agent_settled", "aborted": False})
        stop_event = asyncio.Event()
        stop_wait = asyncio.create_task(stop_event.wait())
        process = SimpleNamespace(returncode=None, pid=12345, stdin=FakeStdin())
        try:
            with mock.patch("minecraft_harness.pi_runner._terminate_process", new=mock.AsyncMock()) as term:
                result = await _session_loop_inner(
                    prepared, process, process.stdin, queue, stop_event, stop_wait, {"rounds": 0},
                    initial_prompt="go",
                )
        finally:
            stop_wait.cancel()
            await asyncio.gather(stop_wait, return_exceptions=True)
        term.assert_awaited_once()
        self.assertEqual(result["status"], "infra_failed")
        self.assertEqual(result["reason"], "pi_proxy_errors")
        self.assertEqual(result["proxy_errors"], 3)
        self.assertEqual(result["last_proxy_error"], "budget admission unavailable")
        self.assertTrue(any(k == "agent_error" and p.get("error") == "pi_proxy_errors" for k, p in events))

        # 2. Repeated compaction_end(result=None) trips pi_compaction_loop with backoff.
        healthy_proxy = SimpleNamespace(
            denials=0,
            fatal_upstream_error=False,
            consecutive_upstream_errors=0,
            upstream_errors=0,
            last_upstream_status=None,
            proxy_errors=0,
            consecutive_proxy_errors=0,
            last_proxy_error=None,
        )
        prepared2, events2 = make_prepared(healthy_proxy, {
            "max_turns": 100,
            "max_no_progress_turns": 100,
            "max_model_failures": 3,
            "proxy_error_backoff_base_s": 0.001,
        })
        queue2: asyncio.Queue = asyncio.Queue()
        for _ in range(3):
            await queue2.put({"type": "compaction_end", "reason": "threshold", "result": None})
            await queue2.put({"type": "agent_settled", "aborted": False})
        stop_event2 = asyncio.Event()
        stop_wait2 = asyncio.create_task(stop_event2.wait())
        process2 = SimpleNamespace(returncode=None, pid=12346, stdin=FakeStdin())
        try:
            with mock.patch("minecraft_harness.pi_runner._terminate_process", new=mock.AsyncMock()) as term2:
                result2 = await _session_loop_inner(
                    prepared2, process2, process2.stdin, queue2, stop_event2, stop_wait2, {"rounds": 0},
                    initial_prompt="go",
                )
        finally:
            stop_wait2.cancel()
            await asyncio.gather(stop_wait2, return_exceptions=True)
        term2.assert_awaited_once()
        self.assertEqual(result2["status"], "infra_failed")
        self.assertEqual(result2["reason"], "pi_compaction_loop")
        self.assertEqual(result2["consecutive_failed_compactions"], 3)
        self.assertTrue(any(k == "agent_error" and p.get("error") == "pi_compaction_loop" for k, p in events2))


if __name__ == "__main__":
    unittest.main()
