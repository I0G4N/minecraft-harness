"""Unit tests for the native Codex CLI runtime integration."""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from minecraft_harness.codex_auth import CodexAuthError, CodexOAuthManager
from minecraft_harness.codex_runner import codex_config_toml
from minecraft_harness.config import load_config, validate_config
from minecraft_harness.pi_model_proxy import (
    MODEL_FORWARDER_CODEX_PATH,
    PiModelForwarder,
    PiModelProxy,
    _ResponsesSSECapture,
    _extract_codex_headers,
    _is_codex_compaction_headers,
    _upstream_codex_responses_url,
)
from minecraft_harness.pi_runner import _turns
from minecraft_harness.pi_security import PeerCredGate
from minecraft_harness.runners import RunnerManager, resolve_runner_egress


def _fake_jwt(exp: float, account_id: str = "acct-test-123") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').rstrip(b"=").decode()
    payload_obj = {
        "exp": int(exp),
        "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
    }
    payload = base64.urlsafe_b64encode(
        json.dumps(payload_obj, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _write_auth(
    path: Path,
    access_token: str,
    refresh_token: str = "rt-initial",
    account_id: str = "acct-test-123",
) -> None:
    doc = {
        "auth_mode": "chatgpt",
        "tokens": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "account_id": account_id,
        },
        "last_refresh": "2026-12-27T00:00:00Z",
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    os.chmod(path, 0o600)


def _fake_rpc_client() -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []

    def call_sync(method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
        params = params or {}
        if method in {"budget.admit", "budget.wait_admission"}:
            return {"admitted": True, "stop": False}
        if method == "budget.validate_request":
            return {"ok": True}
        if method == "budget.reserve":
            return "res-1"
        if method == "budget.settle":
            return {"ok": True}
        if method == "recorder.put_artifact":
            return {"sha256": "a" * 64, "bytes": len(str(params.get("text", "")))}
        if method == "recorder.append":
            events.append((str(params.get("kind")), dict(params.get("payload") or {})))
            return {"seq": len(events)}
        return {}

    return SimpleNamespace(call_sync=call_sync), events


class CodexRuntimeTests(unittest.TestCase):
    def test_codex_auth_fresh_read_and_disk_skip_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            tok_fresh = _fake_jwt(time.time() + 3600, "acct-1")
            _write_auth(auth_path, tok_fresh, "rt-1", "acct-1")
            refresh_calls = 0

            def handler(_req: httpx.Request) -> httpx.Response:
                nonlocal refresh_calls
                refresh_calls += 1
                return httpx.Response(500, json={"error": "should_not_refresh"})

            mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(handler))
            tok, acct = mgr.get_credentials()
            self.assertEqual(tok, tok_fresh)
            self.assertEqual(acct, "acct-1")
            self.assertEqual(refresh_calls, 0)

            tok_rotated = _fake_jwt(time.time() + 7200, "acct-1")
            _write_auth(auth_path, tok_rotated, "rt-2", "acct-1")
            tok2, acct2 = mgr.get_credentials(force_refresh=True, failed_token=tok_fresh)
            self.assertEqual(tok2, tok_rotated)
            self.assertEqual(acct2, "acct-1")
            self.assertEqual(refresh_calls, 0)

    def test_codex_auth_refreshes_atomically_and_hides_secret_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            tok_expired = _fake_jwt(time.time() - 60, "acct-2")
            secret_rt = "rt-super-secret-value-xyz"
            _write_auth(auth_path, tok_expired, secret_rt, "acct-2")
            tok_new = _fake_jwt(time.time() + 7200, "acct-2")
            calls = 0

            def handler(req: httpx.Request) -> httpx.Response:
                nonlocal calls
                calls += 1
                self.assertIn("refresh_token", req.content.decode())
                return httpx.Response(200, json={
                    "access_token": tok_new,
                    "refresh_token": "rt-new-secret",
                    "expires_in": 7200,
                })

            mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(handler))
            tok, acct = mgr.get_credentials()
            self.assertEqual(tok, tok_new)
            self.assertEqual(acct, "acct-2")
            self.assertEqual(calls, 1)
            self.assertEqual(auth_path.stat().st_mode & 0o777, 0o600)
            saved = json.loads(auth_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["tokens"]["access_token"], tok_new)
            self.assertEqual(saved["tokens"]["refresh_token"], "rt-new-secret")

            def fail_handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(401, json={"error": f"bad token {secret_rt}"})

            auth_path2 = Path(tmp) / "auth2.json"
            _write_auth(auth_path2, tok_expired, secret_rt, "acct-2")
            mgr2 = CodexOAuthManager(auth_path2, transport=httpx.MockTransport(fail_handler))
            with self.assertRaises(CodexAuthError) as ctx:
                mgr2.get_credentials()
            self.assertNotIn(secret_rt, str(ctx.exception))

    def test_codex_auth_concurrent_refresh_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            tok_expired = _fake_jwt(time.time() - 10, "acct-c")
            _write_auth(auth_path, tok_expired, "rt-c", "acct-c")
            tok_new = _fake_jwt(time.time() + 3600, "acct-c")
            calls = 0
            lock = threading.Lock()

            def handler(_req: httpx.Request) -> httpx.Response:
                nonlocal calls
                time.sleep(0.05)
                with lock:
                    calls += 1
                return httpx.Response(200, json={
                    "access_token": tok_new,
                    "refresh_token": "rt-c2",
                    "expires_in": 3600,
                })

            m1 = CodexOAuthManager(auth_path, transport=httpx.MockTransport(handler))
            m2 = CodexOAuthManager(auth_path, transport=httpx.MockTransport(handler))
            results: list[tuple[str, str]] = []

            def worker(m: CodexOAuthManager) -> None:
                results.append(m.get_credentials())

            t1 = threading.Thread(target=worker, args=(m1,))
            t2 = threading.Thread(target=worker, args=(m2,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(calls, 1)
            self.assertEqual(results, [(tok_new, "acct-c"), (tok_new, "acct-c")])

    def test_responses_sse_capture_completed_and_tool_calls(self) -> None:
        cap = _ResponsesSSECapture()
        events = [
            ("response.created", {"type": "response.created", "response": {"id": "resp_1", "model": "gpt-6.2-sol"}}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hello "}),
            ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "world"}),
            ("response.reasoning_summary_text.delta", {"type": "response.reasoning_summary_text.delta", "delta": "think"}),
            ("response.output_item.done", {
                "type": "response.output_item.done",
                "item": {"type": "function_call", "call_id": "call_1", "name": "shell", "arguments": '{"cmd":"ls"}'},
            }),
            ("response.completed", {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "model": "gpt-6.2-sol",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1200,
                        "input_tokens_details": {"cached_tokens": 800},
                        "output_tokens": 150,
                        "output_tokens_details": {"reasoning_tokens": 40},
                        "total_tokens": 1350,
                    },
                },
            }),
        ]
        for ev_name, payload in events:
            cap.feed(f"event: {ev_name}\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
        cap.finish()
        doc = cap.document()
        self.assertTrue(cap.done)
        self.assertFalse(cap.failed)
        self.assertEqual(doc["content"], "hello world")
        self.assertEqual(doc["reasoning_content"], "think")
        self.assertEqual(len(doc["tool_calls"]), 1)
        self.assertEqual(doc["tool_calls"][0]["function"]["name"], "shell")
        self.assertEqual(cap.usage, {
            "input_tokens": 1200,
            "input_tokens_details": {"cached_tokens": 800},
            "output_tokens": 150,
            "output_tokens_details": {"reasoning_tokens": 40},
            "total_tokens": 1350,
        })

    def test_responses_sse_capture_failed(self) -> None:
        cap = _ResponsesSSECapture()
        payload = {
            "type": "response.failed",
            "response": {"status": "failed", "error": {"message": "context exceeded"}},
        }
        cap.feed(f"event: response.failed\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
        cap.finish()
        self.assertTrue(cap.failed)
        self.assertEqual(cap.error_message, "context exceeded")
        self.assertEqual(cap.finish_reason, "failed")

    def test_codex_header_helpers(self) -> None:
        self.assertEqual(
            _upstream_codex_responses_url("https://chatgpt.com/backend-api/codex"),
            "https://chatgpt.com/backend-api/codex/responses",
        )
        meta = json.dumps({"request_kind": "compaction", "turn_id": "t1"})
        hdrs = {
            "x-codex-turn-metadata": meta,
            "session_id": "sess-1",
            "authorization": "Bearer should-be-dropped",
            "chatgpt-account-id": "drop-me",
        }
        extracted = _extract_codex_headers(hdrs)
        self.assertEqual(extracted.get("x-codex-turn-metadata"), meta)
        self.assertNotIn("authorization", {k.lower() for k in extracted})
        self.assertNotIn("chatgpt-account-id", {k.lower() for k in extracted})
        self.assertTrue(_is_codex_compaction_headers(hdrs))
        self.assertFalse(_is_codex_compaction_headers({"x-codex-turn-metadata": '{"request_kind":"turn"}'}))

    def test_forwarder_and_proxy_codex_routing_and_401_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_old = _fake_jwt(time.time() + 3600, "acct-p")
            tok_new = _fake_jwt(time.time() + 7200, "acct-p")
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, tok_old, "rt-p", "acct-p")
            seen_auth: list[str] = []
            seen_purposes: list[str] = []

            def upstream_handler(req: httpx.Request) -> httpx.Response:
                self.assertEqual(str(req.url), "https://chatgpt.com/backend-api/codex/responses")
                self.assertEqual(req.headers.get("originator"), "codex_cli_rs")
                self.assertEqual(req.headers.get("chatgpt-account-id"), "acct-p")
                seen_auth.append(req.headers.get("authorization", ""))
                if len(seen_auth) == 1:
                    return httpx.Response(401, json={"error": "expired"})
                sse = (
                    'event: response.created\n'
                    'data: {"type":"response.created","response":{"id":"r1","model":"gpt-6.2-sol"}}\n\n'
                    'event: response.output_text.delta\n'
                    'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                    'event: response.completed\n'
                    'data: {"type":"response.completed","response":{"id":"r1","model":"gpt-6.2-sol","status":"completed","usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":50},"output_tokens":10,"total_tokens":110}}}\n\n'
                ).encode("utf-8")
                return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})

            def token_handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json={
                    "access_token": tok_new,
                    "refresh_token": "rt-p2",
                    "expires_in": 7200,
                })

            auth_mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(token_handler))
            fwd_sock = Path("/tmp") / f"mc-fwd-{os.getpid()}-{int(time.time() * 1000)}.sock"
            fwd_token = "tok-" + "x" * 24
            model_cfg = {
                "kind": "codex_responses",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "model": "gpt-6.2-sol",
                "timeout_s": 30,
                "max_request_bytes": 4_000_000,
            }
            forwarder = PiModelForwarder(
                model_cfg,
                socket_path=fwd_sock,
                token=fwd_token,
                transport=httpx.MockTransport(upstream_handler),
                codex_auth=auth_mgr,
            )
            proxy_rpc, recorded = _fake_rpc_client()
            proxy = PiModelProxy(
                {**model_cfg, "model_forwarder_socket": str(fwd_sock)},
                proxy_rpc,
                agent_id="player1",
                role="player",
                purpose="agent_decision",
                client_api_key="proxy-key-123",
                forwarder_token=fwd_token,
                runtime_label="codex",
            )
            try:
                forwarder.start()
                proxy_v1 = proxy.start()
                url = proxy_v1.rsplit("/v1", 1)[0] + MODEL_FORWARDER_CODEX_PATH
                with httpx.Client(timeout=15.0) as client:
                    resp = client.post(
                        url,
                        json={"model": "gpt-6.2-sol", "input": [], "stream": True},
                        headers={
                            "authorization": "Bearer proxy-key-123",
                            "x-codex-turn-metadata": json.dumps({"request_kind": "compaction"}),
                        },
                    )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("response.completed", resp.text)
                self.assertEqual(seen_auth, [f"Bearer {tok_old}", f"Bearer {tok_new}"])
                for kind, payload in recorded:
                    if kind in {"model_request", "model_response"}:
                        self.assertEqual(payload.get("runtime"), "codex")
                        seen_purposes.append(str(payload.get("purpose")))
                self.assertIn("compaction", seen_purposes)
            finally:
                proxy.stop()
                forwarder.stop()
                if fwd_sock.exists():
                    fwd_sock.unlink()

    def test_codex_mcp_server_stdio_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path("/tmp") / f"mc-mcp-{os.getpid()}-{int(time.time() * 1000)}.sock"
            received: list[dict[str, Any]] = []

            class _Handler(BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    assert self.path == "/tool"
                    assert self.headers.get("authorization") == "Bearer bridge-tok"
                    length = int(self.headers.get("content-length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    received.append(body)
                    out = json.dumps({"ok": True, "content": {"events": [{"seq": 1}]}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

                def log_message(self, *_args: Any) -> None:
                    return

            class _UnixHTTPServer(ThreadingHTTPServer):
                address_family = socket.AF_UNIX

            server = _UnixHTTPServer(str(sock_path), _Handler)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            cfg_path = Path(tmp) / "mcp.json"
            cfg_path.write_text(json.dumps({
                "role": "observer",
                "socket_path": str(sock_path),
                "token": "bridge-tok",
                "tools": ["records_read"],
            }), encoding="utf-8")
            try:
                msgs = "\n".join([
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "records_read",
                        "arguments": {"after": 0, "limit": 10, "view": "digest"},
                    }}),
                ]) + "\n"
                env = dict(os.environ)
                env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
                proc = subprocess.run(
                    [sys.executable, "-m", "minecraft_harness.codex_mcp_server", "--config", str(cfg_path)],
                    input=msgs,
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=True,
                )
                lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
                self.assertEqual(len(lines), 3)
                self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "minecraft-harness-mcp")
                self.assertEqual([t["name"] for t in lines[1]["result"]["tools"]], ["records_read"])
                self.assertFalse(lines[2]["result"]["isError"])
                self.assertIn("events", lines[2]["result"]["content"][0]["text"])
                self.assertEqual(received, [{"tool": "records_read", "arguments": {"after": 0, "limit": 10, "view": "digest"}}])
            finally:
                server.shutdown()
                server.server_close()
                if sock_path.exists():
                    sock_path.unlink()

    def test_codex_config_toml_security_and_provider(self) -> None:
        toml = codex_config_toml(
            model="gpt-6.2-sol",
            effort="medium",
            proxy_base_url="http://127.0.0.1:41234/backend-api/codex",
            auto_compact_token_limit=280000,
            mcp_config_path=Path("/state/codex-mcp.json"),
            python_executable="/usr/bin/python3.11",
            mcp_env={"PYTHONPATH": "/repo/src:/venv/site-packages"},
        )
        self.assertIn('model_provider = "harness"', toml)
        self.assertIn("supports_websockets = false", toml)
        self.assertIn('inherit = "all"', toml)
        self.assertIn('exclude = ["HARNESS_*"]', toml)
        self.assertIn('web_search = "disabled"', toml)
        self.assertIn("[agents]\nenabled = false", toml)
        self.assertIn("apps = false", toml)
        self.assertIn("browser_use = false", toml)
        self.assertIn("computer_use = false", toml)
        self.assertIn("model_auto_compact_token_limit = 280000", toml)
        self.assertIn("[mcp_servers.harness]", toml)
        self.assertIn('"/state/codex-mcp.json"', toml)
        self.assertIn("[mcp_servers.harness.env]", toml)
        self.assertIn('PYTHONPATH = "/repo/src:/venv/site-packages"', toml)

    def test_heartbeat_turns_reads_rounds_synced(self) -> None:
        self.assertEqual(_turns({"turns": 7, "rounds": 7}), 7)
        root = Path(__file__).resolve().parents[1]
        for rel in ("src/minecraft_harness/codex_runner.py", "src/minecraft_harness/codex_observer_runner.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertIn('"rounds": 0', src)
            self.assertIn('state["rounds"] = state["turns"]', src)

    def test_config_validation_codex_and_paper_template(self) -> None:
        template = Path(__file__).resolve().parents[1] / "configs" / "minecraft-paper-codex-gpt62-sol.yaml"
        cfg = load_config(template)
        self.assertEqual(cfg["runtime"]["runner_runtime"], "codex")
        self.assertEqual(cfg["runtime"]["runner_egress"], "model_only")
        self.assertEqual(cfg["model"]["kind"], "codex_responses")
        self.assertEqual(cfg["model"]["model"], "gpt-6.2-sol")
        self.assertEqual(cfg["model"]["reasoning_effort"], "medium")
        self.assertEqual(cfg["observer"]["model"], {"model": "gpt-6.1-terra", "reasoning_effort": "low"})
        self.assertEqual(resolve_runner_egress(cfg), "model_only")

        with self.assertRaisesRegex(ValueError, "reasoning_effort"):
            validate_config({
                "model": {"kind": "codex_responses", "model": "gpt-6.2-sol", "reasoning_effort": "bogus"},
            })
        with self.assertRaisesRegex(ValueError, "observer.model"):
            validate_config({
                "observer": {"mode": "llm", "model": {"unsupported_key": 123}},
            })

    def test_peer_cred_gate_allow_descendants(self) -> None:
        from unittest.mock import patch

        parent_pid = os.getpid()
        uid = os.getuid()
        strict = PeerCredGate(allowed_pid=parent_pid, allowed_uid=uid, allow_descendants=False)
        desc = PeerCredGate(allowed_pid=parent_pid, allowed_uid=uid, allow_descendants=True)
        child_pid = parent_pid + 1000
        grandchild_pid = parent_pid + 2000
        foreign_pid = parent_pid + 3000
        parent_map = {grandchild_pid: child_pid, child_pid: parent_pid, foreign_pid: 1}

        with (
            patch("minecraft_harness.pi_security.unix_peer_credentials", return_value=(grandchild_pid, uid, os.getgid())),
            patch("minecraft_harness.pi_security._read_proc_ppid", side_effect=lambda p: parent_map.get(p)),
        ):
            self.assertFalse(strict.peer_allowed(object()))
            self.assertTrue(desc.peer_allowed(object()))

        with (
            patch("minecraft_harness.pi_security.unix_peer_credentials", return_value=(foreign_pid, uid, os.getgid())),
            patch("minecraft_harness.pi_security._read_proc_ppid", side_effect=lambda p: parent_map.get(p)),
        ):
            self.assertFalse(desc.peer_allowed(object()))

    def test_forwarder_and_proxy_codex_sse_without_event_stream_content_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok = _fake_jwt(time.time() + 3600, "acct-ct")
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, tok, "rt-ct", "acct-ct")
            sse = (
                'event: response.created\n'
                'data: {"type":"response.created","response":{"id":"r2","model":"gpt-6.2-sol"}}\n\n'
                'event: response.output_text.delta\n'
                'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
                'event: response.completed\n'
                'data: {"type":"response.completed","response":{"id":"r2","model":"gpt-6.2-sol","status":"completed","usage":{"input_tokens":500,"input_tokens_details":{"cached_tokens":300},"output_tokens":50,"output_tokens_details":{"reasoning_tokens":15},"total_tokens":550}}}\n\n'
            ).encode("utf-8")

            def upstream_handler(_req: httpx.Request) -> httpx.Response:
                return httpx.Response(200, content=sse, headers={"content-type": "application/octet-stream"})

            auth_mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(lambda _r: httpx.Response(500)))
            fwd_sock = Path("/tmp") / f"mc-fwd-ct-{os.getpid()}-{int(time.time() * 1000)}.sock"
            fwd_token = "tok-" + "y" * 24
            model_cfg = {
                "kind": "codex_responses",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "model": "gpt-6.2-sol",
                "timeout_s": 30,
                "max_request_bytes": 4_000_000,
            }
            forwarder = PiModelForwarder(
                model_cfg,
                socket_path=fwd_sock,
                token=fwd_token,
                transport=httpx.MockTransport(upstream_handler),
                codex_auth=auth_mgr,
            )
            proxy_rpc, recorded = _fake_rpc_client()
            proxy = PiModelProxy(
                {**model_cfg, "model_forwarder_socket": str(fwd_sock)},
                proxy_rpc,
                agent_id="player1",
                role="player",
                purpose="agent_decision",
                client_api_key="proxy-key-ct",
                forwarder_token=fwd_token,
                runtime_label="codex",
            )
            try:
                forwarder.start()
                proxy_v1 = proxy.start()
                url = proxy_v1.rsplit("/v1", 1)[0] + MODEL_FORWARDER_CODEX_PATH
                with httpx.Client(timeout=15.0) as client:
                    resp = client.post(
                        url,
                        json={"model": "gpt-6.2-sol", "input": [], "stream": True},
                        headers={"authorization": "Bearer proxy-key-ct"},
                    )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("response.completed", resp.text)
                resps = [p for k, p in recorded if k == "model_response"]
                self.assertEqual(len(resps), 1)
                self.assertEqual(resps[0]["usage"]["input_tokens"], 500)
                self.assertEqual(resps[0]["usage"]["input_tokens_details"]["cached_tokens"], 300)
                self.assertEqual(resps[0]["usage"]["output_tokens"], 50)
                self.assertEqual(resps[0]["usage"]["output_tokens_details"]["reasoning_tokens"], 15)
            finally:
                proxy.stop()
                forwarder.stop()
                if fwd_sock.exists():
                    fwd_sock.unlink()

    def test_runner_manager_codex_container_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pkg = tmp_path / "codex-pkg"
            (pkg / "bin").mkdir(parents=True)
            codex_bin = pkg / "bin" / "codex"
            codex_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(codex_bin, 0o755)
            cache = tmp_path / "models_cache.json"
            cache.write_text('{"models":[]}', encoding="utf-8")
            fwd_dir = tmp_path / "fwd"
            fwd_dir.mkdir(mode=0o700)
            fwd_sock = fwd_dir / "socket"
            fwd_sock.touch()

            run_dir = tmp_path / "run"
            cfg = validate_config({
                "agents": {"count": 1, "ids": ["player1"]},
                "model": {"kind": "codex_responses", "model": "gpt-6.2-sol", "reasoning_effort": "medium"},
                "runtime": {
                    "mode": "fake",
                    "runner_mode": "container",
                    "runner_runtime": "codex",
                    "codex_package_dir": str(pkg),
                    "codex_models_cache": str(cache),
                    "codex_auto_compact_token_limit": 280000,
                },
                "observer": {"mode": "llm", "model": {"model": "gpt-6.1-terra", "reasoning_effort": "low"}},
            })
            self.assertEqual(resolve_runner_egress(cfg), "model_only")
            specs = {
                "player1": {
                    "run_id": "r1", "agent_id": "player1", "role": "player",
                    "state_root": str(run_dir / "agents" / "player1"),
                    "agent_config": {}, "pi_model": cfg["model"],
                    "cli_environment": {"MC_RUNTIME_URL": "http://127.0.0.1:3101", "MC_AGENT_ID": "player1"},
                },
                "observer": {
                    "run_id": "r1", "agent_id": "observer", "role": "observer",
                    "state_root": str(run_dir / "agents" / "observer"),
                    "agent_config": {},
                    "pi_model": {**cfg["model"], "model": "gpt-6.1-terra", "reasoning_effort": "low"},
                    "cli_environment": {}, "observer": cfg["observer"],
                },
            }
            tokens = {
                "tok-p1-" + "a" * 20: {"agent_id": "player1", "role": "player"},
                "tok-ob-" + "b" * 20: {"agent_id": "observer", "role": "observer"},
            }
            mgr = RunnerManager(
                run_dir=run_dir,
                config=cfg,
                specs=specs,
                token_map=tokens,
                service_handler=lambda *_a, **_kw: {},
                runner_env={},
                model_forwarder_socket=str(fwd_sock),
                model_forwarder_token="f" * 32,
            )
            self.assertEqual(mgr._agent_runtime("player1"), "codex")
            self.assertEqual(mgr._agent_module("player1"), "minecraft_harness.codex_runner")
            self.assertEqual(mgr._agent_module("observer"), "minecraft_harness.codex_observer_runner")

            spec_p1 = tmp_path / "spec_p1.json"
            spec_p1.write_text("{}", encoding="utf-8")
            args = mgr._container_args("player1", spec_p1, run_dir / "agents" / "player1")
            joined = " ".join(args)
            self.assertIn("--pids-limit 512", joined)
            self.assertIn("dst=/opt/codex,readonly", joined)
            self.assertIn("dst=/run/mc-codex/models_cache.json,readonly", joined)
            self.assertNotIn("auth.json", joined)
            self.assertNotIn("prctl_guard.so", joined)
            self.assertNotIn("pi_runtime", joined)
            self.assertIn("minecraft_harness.codex_runner", args)

            obs_spec = mgr._runner_spec("observer")
            self.assertEqual(obs_spec["pi_model"]["model"], "gpt-6.1-terra")
            self.assertEqual(obs_spec["pi_model"]["reasoning_effort"], "low")
            self.assertEqual(obs_spec["codex_package_dir"], "/opt/codex")
            self.assertEqual(obs_spec["codex_models_cache"], "/run/mc-codex/models_cache.json")
            obs_args = mgr._container_args("observer", spec_p1, run_dir / "agents" / "observer")
            obs_joined = " ".join(obs_args)
            self.assertIn("dst=/memory/team,readonly", obs_joined)
            self.assertNotIn("/run/mc-broker", obs_joined)
            self.assertIn("minecraft_harness.codex_observer_runner", obs_args)


if __name__ == "__main__":
    unittest.main()
