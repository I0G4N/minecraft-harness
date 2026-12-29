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
        template = Path(__file__).resolve().parents[1] / "configs" / "paper" / "minecraft-paper-codex-gpt62-sol.yaml"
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

    def test_zero_usage_and_usage_cache_write_tokens(self) -> None:
        from minecraft_harness.pi_model_proxy import ZERO_USAGE
        from minecraft_harness.usage import estimate_cost, normalize_usage

        rates = {"input": 2.0, "cached_input": 0.1, "output": 10.0, "reasoning": 10.0}
        est = estimate_cost(ZERO_USAGE, rates)
        self.assertTrue(est["complete"])
        self.assertEqual(est["cost_usd"], 0.0)

        live_zero_cw = {
            "input_tokens": 1000,
            "input_tokens_details": {
                "cached_tokens": 900,
                "cache_write_tokens": 0,
                "cache_write_tokens_details": {"ttl_30m_tokens": 0, "ttl_12h_tokens": 0},
            },
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 40},
            "total_tokens": 1100,
        }
        norm_zero = normalize_usage(live_zero_cw)
        self.assertEqual(norm_zero["input_tokens"], 1000)
        self.assertEqual(norm_zero["noncached_input_tokens"], 100)
        self.assertEqual(norm_zero["cache_creation_input_tokens"], 0)
        self.assertFalse(norm_zero["unsupported_cache_creation"])
        self.assertEqual(norm_zero["warnings"], [])
        self.assertEqual(norm_zero["cache_write_tokens_details"], {"ttl_30m_tokens": 0, "ttl_12h_tokens": 0})
        self.assertEqual(norm_zero, normalize_usage(norm_zero))
        self.assertTrue(estimate_cost(norm_zero, rates)["complete"])

        nonzero_cw = {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 50},
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 20},
        }
        norm_nz = normalize_usage(nonzero_cw)
        self.assertIsNone(norm_nz["input_tokens"])
        self.assertIsNone(norm_nz["noncached_input_tokens"])
        self.assertEqual(norm_nz["cache_creation_input_tokens"], 50)
        self.assertTrue(norm_nz["unsupported_cache_creation"])
        self.assertIn("cache_creation_semantics_unknown", norm_nz["warnings"])
        self.assertEqual(norm_nz, normalize_usage(norm_nz))

        nonzero_detail = {
            "input_tokens": 1000,
            "input_tokens_details": {
                "cached_tokens": 800,
                "cache_write_tokens": 0,
                "cache_write_tokens_details": {"ttl_30m_tokens": 10, "ttl_12h_tokens": 0},
            },
            "output_tokens": 100,
        }
        norm_nd = normalize_usage(nonzero_detail)
        self.assertIsNone(norm_nd["input_tokens"])
        self.assertTrue(norm_nd["unsupported_cache_creation"])

    def test_responses_sse_capture_dedupe_backfill_and_incomplete(self) -> None:
        cap = _ResponsesSSECapture()
        # Simulate 35 distinct tool calls emitted in both output_item.done and response.completed.output.
        outputs: list[dict[str, Any]] = []
        for idx in range(35):
            item = {
                "type": "function_call",
                "call_id": f"call_{idx}",
                "name": "shell",
                "arguments": json.dumps({"idx": idx}),
            }
            outputs.append(item)
            cap.feed(
                f"event: response.output_item.done\ndata: {json.dumps({'type': 'response.output_item.done', 'item': item})}\n\n".encode()
            )
        # Also include 2 message items and 2 reasoning items with NO deltas.
        outputs.extend([
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "r1 "}]},
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "r2"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "m1 "}]},
            {"type": "message", "content": [{"type": "output_text", "text": "m2"}]},
        ])
        cap.feed(
            f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'response': {'id': 'r_dedup', 'model': 'gpt-6.2-sol', 'status': 'completed', 'output': outputs, 'usage': {'input_tokens': 10, 'output_tokens': 5}}})}\n\n".encode()
        )
        cap.finish()
        doc = cap.document()
        self.assertEqual(len(doc["tool_calls"]), 35)
        self.assertEqual(doc["content"], "m1 m2")
        self.assertEqual(doc["reasoning_content"], "r1 r2")

        # response.incomplete should be terminal and preserve usage + incomplete_details.
        inc = _ResponsesSSECapture()
        inc.feed(
            b'event: response.incomplete\n'
            b'data: {"type":"response.incomplete","response":{"id":"r_inc","model":"gpt-6.2-sol","status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":500,"input_tokens_details":{"cached_tokens":100},"output_tokens":200,"output_tokens_details":{"reasoning_tokens":50}}}}\n\n'
        )
        inc.finish()
        self.assertTrue(inc.done)
        self.assertFalse(inc.failed)
        self.assertEqual(inc.finish_reason, "incomplete")
        self.assertEqual(inc.incomplete_details, {"reason": "max_output_tokens"})
        self.assertEqual(inc.usage["output_tokens"], 200)

        # response.failed captures error_code cleanly.
        fail = _ResponsesSSECapture()
        fail.feed(
            b'event: response.failed\n'
            b'data: {"type":"response.failed","response":{"status":"failed","error":{"code":"model_not_found","message":"no such model"}}}\n\n'
        )
        fail.finish()
        self.assertTrue(fail.failed)
        self.assertEqual(fail.error_code, "model_not_found")

    def test_proxy_capture_failed_ends_stream_and_classifies_fatal_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok = _fake_jwt(time.time() + 3600, "acct-fail")
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, tok, "rt-fail", "acct-fail")
            auth_mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(lambda _r: httpx.Response(500)))

            for code, expect_fatal in (("model_not_found", True), ("context_length_exceeded", False)):
                sse = (
                    f'event: response.failed\n'
                    f'data: {json.dumps({"type": "response.failed", "response": {"status": "failed", "error": {"code": code, "message": code}}})}\n\n'
                ).encode("utf-8")
                proxy_rpc, _recorded = _fake_rpc_client()
                proxy = PiModelProxy(
                    {"kind": "codex_responses", "base_url": "https://chatgpt.com/backend-api/codex", "model": "gpt-6.2-sol"},
                    proxy_rpc,
                    agent_id="player1",
                    client_api_key="k",
                    runtime_label="codex",
                    codex_auth=auth_mgr,
                    transport=httpx.MockTransport(
                        lambda _r, body=sse: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
                    ),
                )
                try:
                    url = proxy.start().rsplit("/v1", 1)[0] + MODEL_FORWARDER_CODEX_PATH
                    with httpx.Client(timeout=10.0) as client:
                        resp = client.post(url, json={"model": "gpt-6.2-sol", "input": []}, headers={"authorization": "Bearer k"})
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn("response.failed", resp.text)
                    self.assertEqual(proxy.fatal_upstream_error, expect_fatal)
                finally:
                    proxy.stop()

    def test_codex_auth_exp_none_stat_cache_cooldown_and_trust_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            # Opaque token with no JWT exp claim must NOT rotate on every call.
            _write_auth(auth_path, "opaque-access-token", "rt-1", "acct-op")
            calls = 0

            def refresh_handler(_req: httpx.Request) -> httpx.Response:
                nonlocal calls
                calls += 1
                return httpx.Response(503, json={"error": "temporarily_unavailable"})

            mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(refresh_handler))
            self.assertFalse(mgr.trust_env)
            tok1, acct1 = mgr.get_credentials()
            tok2, acct2 = mgr.get_credentials()
            self.assertEqual((tok1, acct1), ("opaque-access-token", "acct-op"))
            self.assertEqual((tok2, acct2), ("opaque-access-token", "acct-op"))
            self.assertEqual(calls, 0)

            # Force refresh hitting 503 raises transient error and triggers cooldown.
            with self.assertRaises(CodexAuthError) as ctx1:
                mgr.get_credentials(force_refresh=True, failed_token="opaque-access-token")
            self.assertTrue(ctx1.exception.transient)
            with self.assertRaises(CodexAuthError) as ctx2:
                mgr.get_credentials(force_refresh=True, failed_token="opaque-access-token")
            self.assertTrue(ctx2.exception.transient)
            self.assertEqual(calls, 1)

            # Updating auth.json on disk clears cooldown and refreshes in-memory cache immediately.
            tok_fresh = _fake_jwt(time.time() + 3600, "acct-op")
            _write_auth(auth_path, tok_fresh, "rt-2", "acct-op")
            os.utime(auth_path, (time.time() + 2, time.time() + 2))
            tok3, _acct3 = mgr.get_credentials()
            self.assertEqual(tok3, tok_fresh)
            self.assertEqual(calls, 1)

            # Permanent invalid_grant error is non-transient.
            tok_exp = _fake_jwt(time.time() - 60, "acct-ig")
            ig_path = Path(tmp) / "auth_ig.json"
            _write_auth(ig_path, tok_exp, "rt-bad", "acct-ig")
            mgr_ig = CodexOAuthManager(
                ig_path,
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(400, json={"error": "invalid_grant"})
                ),
            )
            with self.assertRaises(CodexAuthError) as ig_ctx:
                mgr_ig.get_credentials()
            self.assertFalse(ig_ctx.exception.transient)
            self.assertEqual(ig_ctx.exception.code, "invalid_grant")

    def test_forwarder_transient_refresh_returns_503_not_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_old = _fake_jwt(time.time() + 3600, "acct-503")
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, tok_old, "rt-503", "acct-503")
            auth_mgr = CodexOAuthManager(
                auth_path,
                transport=httpx.MockTransport(lambda _r: httpx.Response(503, json={"error": "down"})),
            )
            fwd_sock = Path("/tmp") / f"mc-fwd-503-{os.getpid()}-{int(time.time() * 1000)}.sock"
            fwd_token = "tok-" + "z" * 24
            model_cfg = {
                "kind": "codex_responses",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "model": "gpt-6.2-sol",
                "timeout_s": 15,
            }
            forwarder = PiModelForwarder(
                model_cfg,
                socket_path=fwd_sock,
                token=fwd_token,
                transport=httpx.MockTransport(lambda _r: httpx.Response(401, json={"error": "expired"})),
                codex_auth=auth_mgr,
            )
            proxy_rpc, _rec = _fake_rpc_client()
            proxy = PiModelProxy(
                {**model_cfg, "model_forwarder_socket": str(fwd_sock)},
                proxy_rpc,
                agent_id="player1",
                client_api_key="pk-503",
                forwarder_token=fwd_token,
                runtime_label="codex",
            )
            try:
                forwarder.start()
                url = proxy.start().rsplit("/v1", 1)[0] + MODEL_FORWARDER_CODEX_PATH
                with httpx.Client(timeout=10.0) as client:
                    resp = client.post(url, json={"model": "gpt-6.2-sol", "input": []}, headers={"authorization": "Bearer pk-503"})
                self.assertEqual(resp.status_code, 503)
                self.assertFalse(proxy.fatal_upstream_error)
            finally:
                proxy.stop()
                forwarder.stop()
                if fwd_sock.exists():
                    fwd_sock.unlink()

    def test_codex_large_non_sse_json_and_chunked_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok = _fake_jwt(time.time() + 3600, "acct-big")
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, tok, "rt-big", "acct-big")
            auth_mgr = CodexOAuthManager(auth_path, transport=httpx.MockTransport(lambda _r: httpx.Response(500)))
            big_payload = json.dumps({
                "id": "r_big",
                "model": "gpt-6.2-sol",
                "blob": "x" * (3 * 1024 * 1024),
                "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10},
            }).encode("utf-8")
            self.assertGreater(len(big_payload), 3 * 1024 * 1024)
            fwd_sock = Path("/tmp") / f"mc-fwd-big-{os.getpid()}-{int(time.time() * 1000)}.sock"
            fwd_token = "tok-" + "b" * 24
            model_cfg = {
                "kind": "codex_responses",
                "base_url": "https://chatgpt.com/backend-api/codex",
                "model": "gpt-6.2-sol",
                "timeout_s": 30,
            }
            forwarder = PiModelForwarder(
                model_cfg,
                socket_path=fwd_sock,
                token=fwd_token,
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(200, content=big_payload, headers={"content-type": "application/json"})
                ),
                codex_auth=auth_mgr,
            )
            proxy_rpc, _rec = _fake_rpc_client()
            proxy = PiModelProxy(
                {**model_cfg, "model_forwarder_socket": str(fwd_sock)},
                proxy_rpc,
                agent_id="player1",
                client_api_key="pk-big",
                forwarder_token=fwd_token,
                runtime_label="codex",
            )
            try:
                forwarder.start()
                url = proxy.start().rsplit("/v1", 1)[0] + MODEL_FORWARDER_CODEX_PATH
                body_bytes = json.dumps({"model": "gpt-6.2-sol", "input": []}).encode("utf-8")

                def _gen():
                    yield body_bytes[:10]
                    yield body_bytes[10:]

                with httpx.Client(timeout=20.0) as client:
                    resp = client.post(
                        url,
                        content=_gen(),
                        headers={"authorization": "Bearer pk-big", "content-type": "application/json"},
                    )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(len(resp.content), len(big_payload))
                self.assertEqual(json.loads(resp.content)["id"], "r_big")
            finally:
                proxy.stop()
                forwarder.stop()
                if fwd_sock.exists():
                    fwd_sock.unlink()

    def test_mcp_server_schema_and_exception_survival(self) -> None:
        from minecraft_harness.codex_mcp_server import _TOOL_SCHEMAS, serve_stdio
        import io
        from unittest.mock import patch

        ref_schema = _TOOL_SCHEMAS["observer_report"]["inputSchema"]["properties"]["findings"]["items"]["properties"]["evidence_refs"]["items"]
        self.assertEqual(len(ref_schema["oneOf"]), 3)
        self.assertEqual(ref_schema["oneOf"][1]["pattern"], "^[a-f0-9]{64}$")
        self.assertIn("hash", ref_schema["oneOf"][2]["properties"])
        self.assertIn("sha256", ref_schema["oneOf"][2]["properties"])

        stdin_data = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "records_read", "arguments": {}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}),
        ]) + "\n"
        out_buf = io.StringIO()
        with (
            patch("minecraft_harness.codex_mcp_server._call_bridge", side_effect=RuntimeError("boom")),
            patch.object(sys, "stdin", io.StringIO(stdin_data)),
            patch.object(sys, "stdout", out_buf),
        ):
            rc = serve_stdio({"socket_path": "/tmp/unused.sock", "token": "t", "tools": ["records_read"]})
        self.assertEqual(rc, 0)
        lines = [json.loads(x) for x in out_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0]["result"]["isError"])
        self.assertIn("RuntimeError", lines[0]["result"]["content"][0]["text"])
        self.assertEqual(lines[1]["result"], {})

    def test_tool_bridge_author_and_observer_bridge_timeout(self) -> None:
        from minecraft_harness.pi_tool_bridge import PiToolBridge
        import inspect
        from minecraft_harness import pi_observer_bridge, pi_tool_bridge

        rpc, _ = _fake_rpc_client()
        bridge = PiToolBridge(rpc, agent_id="player1")
        params = bridge._validate("memory_write", {
            "scope": "team",
            "path": "notes.md",
            "content": "hello",
            "expected_revision": 0,
            "author": "player1",
        })
        self.assertEqual(params["author"], "player1")
        self.assertIn("settimeout(50.0)", inspect.getsource(pi_observer_bridge))
        self.assertIn("settimeout(50.0)", inspect.getsource(pi_tool_bridge))

    def test_pi_security_non_utf8_stat_and_start_ticks_reuse(self) -> None:
        from unittest.mock import patch
        from minecraft_harness.pi_security import _read_proc_ppid

        bad_stat = b"123 (\xff\xfe) S 42 1 1 0 -1 0 0 0 0 0 0 0 0 0 0 0 0 0 9999 0 0\n"
        with patch.object(Path, "read_bytes", return_value=bad_stat):
            self.assertEqual(_read_proc_ppid(123), 42)

        uid = os.getuid()
        with (
            patch("minecraft_harness.pi_security._read_proc_start_ticks", return_value=100),
            patch("minecraft_harness.pi_security.unix_peer_credentials", return_value=(5555, uid, os.getgid())),
        ):
            gate = PeerCredGate(allowed_pid=5555, allowed_uid=uid)
            with patch("minecraft_harness.pi_security._read_proc_start_ticks", return_value=200):
                self.assertFalse(gate.peer_allowed(object()))
            with patch("minecraft_harness.pi_security._read_proc_start_ticks", return_value=100):
                self.assertTrue(gate.peer_allowed(object()))

    def test_codex_state_retention_and_compaction_dedupe(self) -> None:
        from minecraft_harness.codex_runner import _CompactionTracker, _is_tool_item_error, apply_codex_state_retention

        self.assertTrue(_is_tool_item_error({"type": "mcpToolCall", "result": {"isError": True, "content": []}}))
        self.assertFalse(_is_tool_item_error({"type": "mcpToolCall", "result": {"isError": False, "content": []}}))

        tracker = _CompactionTracker()
        tracker.begin_turn()
        self.assertTrue(tracker.record_item_compaction({"id": "c1", "status": "completed"}))
        self.assertFalse(tracker.record_item_compaction({"id": "c1", "status": "completed"}))
        self.assertFalse(tracker.record_thread_compacted())
        self.assertTrue(tracker.record_item_compaction({"id": "c2", "status": "failed"}))
        self.assertEqual(tracker.consecutive_failed_compactions, 1)
        tracker.end_turn("failed")
        self.assertEqual(tracker.consecutive_failed_compactions, 1)
        tracker.begin_turn()
        self.assertTrue(tracker.record_thread_compacted())
        tracker.end_turn("completed")
        self.assertEqual(tracker.consecutive_failed_compactions, 0)
        self.assertEqual(tracker.consecutive_compaction_turns, 1)

        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / "codex"
            sess = codex_home / "sessions" / "2026"
            sess.mkdir(parents=True)
            old_ts = time.time() - 3600
            for idx in range(5):
                p = sess / f"rollout-old-{idx}.jsonl"
                p.write_text("x" * 200, encoding="utf-8")
                os.utime(p, (old_ts + idx, old_ts + idx))
            active = sess / "rollout-active-thread.jsonl"
            active.write_text("y" * 200, encoding="utf-8")
            os.utime(active, (old_ts, old_ts))
            db = codex_home / "state_5.sqlite"
            db.write_bytes(b"sqlite")

            events: list[tuple[str, dict[str, Any]]] = []
            res = apply_codex_state_retention(
                codex_home,
                max_bytes=500,
                active_thread_id="active-thread",
                keep_rollouts=2,
                is_observer=True,
                event_fn=lambda k, p: events.append((k, p)),
                alerted_thresholds=set(),
            )
            self.assertEqual(res["removed_files"], 3)
            self.assertTrue(active.exists())
            self.assertTrue(db.exists())
            self.assertTrue(any(k == "codex_state_retention" for k, _ in events))
            self.assertTrue(any(k == "pi_retention_pressure" for k, _ in events))

    def test_codex_app_server_crash_resume_and_observer_parity(self) -> None:
        import asyncio
        from unittest.mock import patch
        from minecraft_harness import codex_observer_runner, codex_runner
        from minecraft_harness.pi_runner import PiEnvironment

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pkg = tmp_path / "pkg"
            (pkg / "bin").mkdir(parents=True)
            fake_codex = pkg / "bin" / "codex"
            # Fake codex app-server that supports:
            # - crash mid-turn on turn 1 (exit 137)
            # - oversized stdout line mode when env FAKE_MODE=oversize
            # - resume timeout on first attempt when FAKE_MODE=resume_once
            # - normal completion on restart
            fake_codex.write_text(
                f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
marker = Path(os.environ["HOME"]) / "boot_count"
boot = int(marker.read_text()) + 1 if marker.exists() else 1
marker.write_text(str(boot))
for raw in sys.stdin:
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "thread/resume":
        if boot == 1 and os.environ.get("FAKE_RESUME_FAIL_ONCE") == "1":
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "error": {{"message": "temp err"}}}}) + "\\n")
            sys.stdout.flush()
        else:
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": msg["params"]["threadId"]}}}}}}) + "\\n")
            sys.stdout.flush()
    elif method == "thread/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": f"thr-{{boot}}"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "turn/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": f"turn-{{boot}}"}}}}}}) + "\\n")
        sys.stdout.flush()
        if boot == 1:
            sys.exit(1)
        # Emit duplicate compaction, failed MCP tool, and completed turn.
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": f"thr-{{boot}}", "item": {{"id": "cmp-1", "type": "contextCompaction", "status": "completed"}}}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "thread/compacted", "params": {{"threadId": f"thr-{{boot}}"}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"threadId": f"thr-{{boot}}", "item": {{"id": "m1", "type": "mcpToolCall", "tool": "web_search", "result": {{"isError": True, "content": [{{"type": "text", "text": "err"}}]}}}}}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": f"turn-{{boot}}", "status": "completed"}}}}}}) + "\\n")
        sys.stdout.flush()
""",
                encoding="utf-8",
            )
            os.chmod(fake_codex, 0o755)
            cache = tmp_path / "models_cache.json"
            cache.write_text('{"models":[]}', encoding="utf-8")
            state_root = tmp_path / "state"
            ws_root = tmp_path / "ws"
            ref_root = tmp_path / "ref"
            ref_root.mkdir(parents=True)
            spec_path = tmp_path / "spec.json"
            spec_path.write_text(json.dumps({
                "run_id": "r1",
                "agent_id": "player1",
                "role": "player",
                "state_root": str(state_root),
                "workspace_root": str(ws_root),
                "reference_root": str(ref_root),
                "codex_package_dir": str(pkg),
                "codex_models_cache": str(cache),
                "pi_model": {"kind": "codex_responses", "model": "gpt-6.2-sol", "base_url": "https://chatgpt.com/backend-api/codex"},
                "agent_config": {"agent_id": "player1", "profile": "paper_aligned", "max_turns": 1, "program_timeout_ms": 95000, "max_codex_restarts": 2},
                "web_enabled": False,
            }), encoding="utf-8")
            events: list[tuple[str, dict[str, Any]]] = []
            finished: list[dict[str, Any]] = []

            class _FakeRpc:
                def call_sync(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    params = params or {}
                    if method == "recorder.append":
                        events.append((str(params.get("kind")), dict(params.get("payload") or {})))
                        return {"seq": len(events)}
                    if method == "recorder.put_artifact":
                        return {"sha256": "a" * 64, "bytes": len(str(params.get("text", "")))}
                    if method == "pi.budget.snapshot":
                        return {"self": {"used_bytes": 0, "limit_bytes": 1000000}, "limits": {"per_agent_bytes": 1000000}}
                    if method == "pi.budget.take":
                        return {"allowed": True, "used_bytes": int(params.get("bytes", 0)), "limit_bytes": 1000000}
                    return {}

                async def call(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    if method == "runner.finished":
                        finished.append(dict(params or {}))
                        return {"ok": True}
                    if method == "budget.stop_requested":
                        return False
                    return self.call_sync(method, params)

            env = PiEnvironment(
                socket_path=tmp_path / "rpc.sock",
                token="t" * 24,
                agent_id="player1",
                role="player",
                spec_path=spec_path,
                run_id="r1",
            )
            prepared = codex_runner._prepare(env, _FakeRpc())
            try:
                child_env = codex_runner.codex_child_env(
                    codex_home=prepared.codex_home,
                    home_dir=prepared.home_dir,
                    tmp_dir=prepared.tmp_dir,
                    codex_package_dir=pkg,
                    proxy_key="pk",
                    program_timeout_ms=95000,
                )
                self.assertEqual(child_env["MC_PROGRAM_TIMEOUT_MS"], "95000")
                prepared.thread_id_path.write_text("thr-saved\n", encoding="utf-8")
                with patch.object(codex_runner, "CODEX_THREAD_RESUME_TIMEOUT_S", 5.0):
                    rc = asyncio.run(codex_runner._run_prepared(prepared, threading.Event(), sys.stderr))
                self.assertEqual(rc, 0)
                self.assertTrue(any(k == "codex_app_restarted" and p.get("status") == "ok" for k, p in events))
                self.assertEqual(sum(1 for k, _ in events if k == "context_compacted"), 1)
                tool_results = [p for k, p in events if k == "tool_result"]
                self.assertEqual(len(tool_results), 1)
                self.assertTrue(tool_results[0]["is_error"])
                self.assertEqual(len(finished), 1)
                self.assertEqual(finished[0]["result"]["turns"], 1)
            finally:
                prepared.proxy.stop()

            # Observer parity: failed observer_report ignored, partial records_read advances only to next_cursor,
            # peek_updates triggers nudge, review_cap_aborted prevents interrupt spam, max_reviews -> turns_exhausted.
            obs_bin = pkg / "bin" / "codex_obs"
            obs_bin.write_text(
                f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
turn_num = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "thread/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": "obs-thr-1"}}}}}}) + "\\n")
        sys.stdout.flush()
    elif method == "turn/start":
        turn_num += 1
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": f"ot-{{turn_num}}"}}}}}}) + "\\n")
        sys.stdout.flush()
        if turn_num == 1:
            # Partial records_read (next_cursor=250, latest_event_seq=800) + rejected observer_report (isError=true).
            rr = json.dumps({{"next_cursor": 250, "latest_event_seq": 800, "events": [{{"event_seq": 250}}]}})
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "rr1", "type": "mcpToolCall", "tool": "records_read", "result": {{"isError": False, "content": [{{"type": "text", "text": rr}}]}}}}}}}}) + "\\n")
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "rep-bad", "type": "mcpToolCall", "tool": "observer_report", "result": {{"isError": True, "content": [{{"type": "text", "text": "invalid"}}]}}}}}}}}) + "\\n")
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": f"ot-{{turn_num}}", "status": "completed"}}}}}}) + "\\n")
        else:
            # Nudge turn lands valid report.
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "rep-ok", "type": "mcpToolCall", "tool": "observer_report", "result": {{"isError": False, "content": [{{"type": "text", "text": "ok"}}]}}}}}}}}) + "\\n")
            sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": f"ot-{{turn_num}}", "status": "completed"}}}}}}) + "\\n")
        sys.stdout.flush()
""",
                encoding="utf-8",
            )
            os.chmod(obs_bin, 0o755)
            # Symlink pkg2/bin/codex -> obs_bin
            pkg2 = tmp_path / "pkg2"
            (pkg2 / "bin").mkdir(parents=True)
            os.symlink(obs_bin, pkg2 / "bin" / "codex")
            obs_state = tmp_path / "obs_state"
            obs_ws = tmp_path / "obs_ws"
            obs_spec = tmp_path / "obs_spec.json"
            obs_spec.write_text(json.dumps({
                "run_id": "r1",
                "agent_id": "observer",
                "role": "observer",
                "state_root": str(obs_state),
                "workspace_root": str(obs_ws),
                "reference_root": str(ref_root),
                "codex_package_dir": str(pkg2),
                "codex_models_cache": str(cache),
                "pi_model": {"kind": "codex_responses", "model": "gpt-6.1-terra", "base_url": "https://chatgpt.com/backend-api/codex"},
                "observer": {"max_reviews": 1, "max_review_tool_calls": 5, "interval_s": 1.0},
                "agent_config": {"agent_id": "observer", "profile": "paper_aligned"},
            }), encoding="utf-8")
            obs_events: list[tuple[str, dict[str, Any]]] = []
            obs_finished: list[dict[str, Any]] = []

            class _FakeObsRpc:
                def call_sync(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    params = params or {}
                    if method == "recorder.append":
                        obs_events.append((str(params.get("kind")), dict(params.get("payload") or {})))
                        return {"seq": len(obs_events)}
                    if method == "recorder.put_artifact":
                        return {"sha256": "b" * 64, "bytes": len(str(params.get("text", "")))}
                    if method == "pi.budget.snapshot":
                        return {"self": {"used_bytes": 0, "limit_bytes": 1000000}, "limits": {"per_agent_bytes": 1000000}}
                    if method == "pi.budget.take":
                        return {"allowed": True, "used_bytes": int(params.get("bytes", 0)), "limit_bytes": 1000000}
                    return {}

                async def call(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    if method == "runner.finished":
                        obs_finished.append(dict(params or {}))
                        return {"ok": True}
                    if method == "budget.stop_requested":
                        return False
                    if method == "observer.peek_updates":
                        return {"new_events_count": 5}
                    return self.call_sync(method, params)

            obs_env = PiEnvironment(
                socket_path=tmp_path / "obs_rpc.sock",
                token="o" * 24,
                agent_id="observer",
                role="observer",
                spec_path=obs_spec,
                run_id="r1",
            )
            obs_prepared = codex_observer_runner._prepare(obs_env, _FakeObsRpc())
            try:
                rc = asyncio.run(codex_observer_runner._run_prepared(obs_prepared, threading.Event(), sys.stderr))
                self.assertEqual(rc, 0)
                self.assertEqual(len(obs_finished), 1)
                fin = obs_finished[0]["result"]
                self.assertEqual(fin["status"], "turns_exhausted")
                self.assertEqual(fin["reason"], "max_reviews")
                self.assertEqual(fin["event_cursor"], 250)
                self.assertEqual(fin["read_cursor"], 250)
                self.assertEqual(fin["reports"], 1)
                self.assertIn("artifact_bytes", fin)
                self.assertTrue(any(k == "observer_review_missing_report" for k, _ in obs_events))
                self.assertTrue((obs_state / "observer-cursor.json").is_file())
            finally:
                obs_prepared.proxy.stop()
                obs_prepared.bridge.stop()

    def test_codex_client_oversized_line_log_rotation_and_on_spawn(self) -> None:
        import asyncio
        from minecraft_harness.codex_runner import CodexAppServerClient

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            script = tmp_path / "bigline.py"
            script.write_text(
                f"""#!{sys.executable}
import json, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("method") == "initialize":
        sys.stderr.write("e" * 400 + "\\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": {{}}}}) + "\\n")
        sys.stdout.flush()
    elif msg.get("method") == "trigger":
        sys.stderr.write("f" * 400 + "\\n")
        sys.stderr.flush()
        sys.stdout.write("x" * 4096 + "\\n")
        sys.stdout.flush()
""",
                encoding="utf-8",
            )
            os.chmod(script, 0o755)
            spawn_pids: list[int] = []
            exit_info: list[tuple[int | None, str | None]] = []
            log_path = tmp_path / "app.log"

            async def _run() -> None:
                client = CodexAppServerClient(
                    [str(script)],
                    cwd=tmp_path,
                    env=dict(os.environ),
                    log_path=log_path,
                    on_spawn=lambda pid: spawn_pids.append(pid),
                    on_exit=lambda rc, reason: exit_info.append((rc, reason)),
                    log_max_bytes=128,
                    log_backups=2,
                )
                client_limit_orig = None
                try:
                    await client.start()
                    self.assertEqual(len(spawn_pids), 1)
                    self.assertEqual(spawn_pids[0], client.pid)
                    # Force LimitOverrunError with a tiny stream buffer limit.
                    assert client.process is not None and client.process.stdout is not None
                    client.process.stdout._limit = 128
                    with self.assertRaises(RuntimeError):
                        await client.request("trigger", {}, timeout_s=5.0)
                    await asyncio.wait_for(client.closed_event.wait(), timeout=5.0)
                    self.assertTrue(client.is_closed)
                    self.assertTrue(exit_info)
                    self.assertTrue(
                        "stdout_limit_overrun" in str(client.last_exit_reason)
                        or "stdout_value_error" in str(client.last_exit_reason)
                    )
                    # Let stderr reader flush and rotate before asserting.
                    await asyncio.sleep(0.1)
                    self.assertTrue((tmp_path / "app.log.1").exists())
                finally:
                    _ = client_limit_orig
                    await client.stop()

            asyncio.run(_run())

    def test_codex_auth_lock_timeout_and_codex_runners_stdout_hygiene(self) -> None:
        import fcntl
        from minecraft_harness import codex_observer_runner, codex_runner

        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / "auth.json"
            _write_auth(auth_path, _fake_jwt(time.time() - 60, "acct-lt"), "rt-lt", "acct-lt")
            lock_path = Path(tmp) / "auth.lock"
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                mgr = CodexOAuthManager(auth_path, lock_timeout_s=0.15)
                with self.assertRaises(CodexAuthError) as ctx:
                    mgr.get_credentials()
                self.assertTrue(ctx.exception.transient)
                self.assertEqual(ctx.exception.code, "lock_timeout")
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

        root = Path(__file__).resolve().parents[1]
        for rel in ("src/minecraft_harness/codex_runner.py", "src/minecraft_harness/codex_observer_runner.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertIn("sys.stdout = sys.stderr", src)
            self.assertNotIn("make_pi_ipc_socket_path(spec.state_root,", src)
            self.assertIn("fallback_dir=spec.state_root", src)
        self.assertIsNotNone(codex_runner._write_private_atomic)
        self.assertIsNotNone(codex_observer_runner.apply_codex_state_retention)

    def test_openai_responses_config_validation(self) -> None:
        from minecraft_harness.config import load_config

        root = Path(__file__).resolve().parents[1]
        cfg_path = root / "configs" / "paper" / "minecraft-paper-codex-deepseek-v41-flash.yaml"
        cfg = load_config(cfg_path)
        self.assertEqual(cfg["model"]["kind"], "openai_responses")
        self.assertEqual(cfg["model"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(cfg["model"]["api_key_env"], "ZHIZENGZENG_API_KEY")
        self.assertEqual(cfg["model"]["base_url"], "https://api.zhizengzeng.com/v1")
        self.assertEqual(cfg["model"]["reasoning_effort"], "medium")
        self.assertEqual(cfg["runtime"]["codex_auto_compact_token_limit"], 280000)
        self.assertEqual(cfg["observer"]["model"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(cfg["observer"]["model"]["reasoning_effort"], "low")
        self.assertTrue(cfg["observer"]["fresh_session_per_review"])

        import copy
        import yaml
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            bad_no_key = copy.deepcopy(raw)
            bad_no_key["model"].pop("api_key_env", None)
            p1 = Path(tmp) / "no_key.yaml"
            p1.write_text(yaml.safe_dump(bad_no_key), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "api_key_env"):
                load_config(p1)

            bad_no_url = copy.deepcopy(raw)
            bad_no_url["model"].pop("base_url", None)
            p2 = Path(tmp) / "no_url.yaml"
            p2.write_text(yaml.safe_dump(bad_no_url), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "base_url"):
                load_config(p2)

    def test_openai_responses_proxy_and_forwarder_relay(self) -> None:
        import httpx
        from unittest.mock import patch
        from minecraft_harness.pi_model_proxy import PiModelForwarder, PiModelProxy

        captured_reqs: list[httpx.Request] = []
        sse_body = (
            b"id:1\n"
            b"event:response.created\n"
            b":HTTP_STATUS/200\n"
            b'data:{"type":"response.created","response":{"id":"r1","model":"deepseek-v4.1-flash","status":"in_progress","output":[]}}\n\n'
            b"event:response.output_item.done\n"
            b'data:{"type":"response.output_item.done","item":{"type":"custom_tool_call","call_id":"call_1","name":"exec","input":"text(1+1)"}}\n\n'
            b"event:response.completed\n"
            b'data:{"type":"response.completed","response":{"id":"r1","model":"deepseek-v4.1-flash","status":"completed","output":[{"type":"custom_tool_call","call_id":"call_1","name":"exec","input":"text(1+1)"}],"usage":{"input_tokens":120,"output_tokens":15,"total_tokens":135,"input_tokens_details":{"cached_tokens":64},"output_tokens_details":{"reasoning_tokens":5}}}}\n\n'
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            captured_reqs.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/octet-stream"},
                content=sse_body,
            )

        events: list[tuple[str, dict[str, Any]]] = []
        purposes: list[str] = []

        class _FakeRpc:
            def call_sync(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                params = params or {}
                if method == "budget.wait_admission":
                    return {"admitted": True}
                if method == "budget.validate_request":
                    return {"ok": True}
                if method == "budget.reserve":
                    purposes.append(str(params.get("purpose")))
                    return f"res-{len(purposes)}"
                if method == "budget.settle":
                    return {"ok": True}
                if method == "recorder.append":
                    events.append((str(params.get("kind")), dict(params.get("payload") or {})))
                    return {"seq": len(events)}
                if method == "recorder.put_artifact":
                    return {"sha256": "c" * 64, "bytes": len(str(params.get("text", "")))}
                return {}

        model_cfg = {
            "kind": "openai_responses",
            "base_url": "https://api.zhizengzeng.com/v1",
            "model": "deepseek-v4.1-flash",
            "api_key_env": "TEST_OPENAI_RESP_KEY",
            "max_response_bytes": 16 * 1024 * 1024,
        }
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "fwd.sock"
            fwd_token = "f" * 24
            client_key = "c" * 24
            with patch.dict(os.environ, {"TEST_OPENAI_RESP_KEY": "sk-test-secret-123"}, clear=False):
                forwarder = PiModelForwarder(
                    model_cfg,
                    socket_path=sock_path,
                    token=fwd_token,
                    transport=httpx.MockTransport(_handler),
                )
                forwarder.start()
                proxy_cfg = {**model_cfg, "model_forwarder_socket": str(sock_path)}
                proxy = PiModelProxy(
                    proxy_cfg,
                    _FakeRpc(),
                    agent_id="player1",
                    role="player",
                    purpose="agent_decision",
                    socket_path=None,
                    client_api_key=client_key,
                    forwarder_token=fwd_token,
                    runtime_label="codex",
                )
                self.assertIsNone(proxy._codex_auth)
                self.assertIsNone(forwarder._codex_auth)
                self.assertEqual(forwarder.upstream_url, "https://api.zhizengzeng.com/v1/responses")
                proxy_v1_url = proxy.start()
                try:
                    with httpx.Client(trust_env=False, timeout=10.0) as client:
                        resp = client.post(
                            proxy_v1_url + "/responses",
                            json={"model": "deepseek-v4.1-flash", "input": [], "stream": True},
                            headers={
                                "Authorization": f"Bearer {client_key}",
                                "x-codex-turn-metadata": json.dumps({"request_kind": "compaction"}),
                            },
                        )
                    self.assertEqual(resp.status_code, 200)
                    self.assertIn(b"response.completed", resp.content)
                    self.assertEqual(len(captured_reqs), 1)
                    up_req = captured_reqs[0]
                    self.assertEqual(str(up_req.url), "https://api.zhizengzeng.com/v1/responses")
                    self.assertEqual(up_req.headers.get("authorization"), "Bearer sk-test-secret-123")
                    self.assertIsNone(up_req.headers.get("chatgpt-account-id"))
                    self.assertIsNone(up_req.headers.get("originator"))
                    self.assertEqual(purposes, ["context_compaction"])
                    resp_events = [p for k, p in events if k == "model_response"]
                    self.assertEqual(len(resp_events), 1)
                    self.assertEqual(resp_events[0]["usage"]["input_tokens"], 120)
                    self.assertEqual(resp_events[0]["usage"]["input_tokens_details"]["cached_tokens"], 64)
                    self.assertEqual(resp_events[0]["usage"]["output_tokens_details"]["reasoning_tokens"], 5)
                    self.assertEqual(resp_events[0]["purpose"], "compaction")
                finally:
                    proxy.stop()
                    forwarder.stop()

    def test_prepare_codex_home_clones_sol_metadata_for_custom_model(self) -> None:
        from minecraft_harness.codex_runner import prepare_codex_home

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "models_cache.json"
            src.write_text(json.dumps({
                "models": [{
                    "slug": "gpt-6.2-sol",
                    "display_name": "GPT-6.2-Sol",
                    "context_window": 500000,
                    "max_context_window": 872000,
                    "effective_context_window_percent": 95,
                    "tool_mode": "code_mode_only",
                    "shell_type": "unified_exec",
                    "apply_patch_tool_type": "freeform",
                    "truncation_policy": {"mode": "tokens", "limit": 10000},
                    "model_messages": {
                        "instructions_template": "keep me",
                        "persistent_instructions": "strip me",
                    },
                }]
            }), encoding="utf-8")
            codex_home = prepare_codex_home(
                tmp_path / "state",
                models_cache_src=src,
                model_id="deepseek-v4.1-flash",
                effort="medium",
                proxy_base_url="http://127.0.0.1:9999/v1",
                auto_compact_token_limit=280000,
                strip_persistent_instructions=True,
            )
            staged = json.loads((codex_home / "models_cache.json").read_text(encoding="utf-8"))
            cloned = next((m for m in staged["models"] if m["slug"] == "deepseek-v4.1-flash"), None)
            self.assertIsNotNone(cloned)
            self.assertEqual(cloned["display_name"], "deepseek-v4.1-flash")
            self.assertEqual(cloned["context_window"], 500000)
            self.assertEqual(cloned["max_context_window"], 872000)
            self.assertEqual(cloned["effective_context_window_percent"], 95)
            self.assertEqual(cloned["tool_mode"], "code_mode_only")
            self.assertEqual(cloned["shell_type"], "unified_exec")
            self.assertEqual(cloned["apply_patch_tool_type"], "freeform")
            self.assertEqual(cloned["truncation_policy"], {"mode": "tokens", "limit": 10000})
            self.assertNotIn("persistent_instructions", cloned["model_messages"])
            self.assertEqual(cloned["model_messages"]["instructions_template"], "keep me")

    def test_codex_observer_fresh_session_tears_down_between_reviews(self) -> None:
        import asyncio
        import threading
        from minecraft_harness import codex_observer_runner
        from minecraft_harness.pi_runner import PiEnvironment

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            trace_log = tmp_path / "trace.jsonl"
            obs_bin = tmp_path / "fake_obs_fresh.py"
            obs_bin.write_text(
                f"""#!{sys.executable}
import json, os, sys
TRACE = {str(trace_log)!r}
def log(entry):
    with open(TRACE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"pid": os.getpid(), **entry}}) + "\\n")
log({{"event": "spawn"}})
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"userAgent": "fake"}}}}) + "\\n")
    elif method == "thread/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"thread": {{"id": f"th-{{os.getpid()}}"}}}}}}) + "\\n")
    elif method == "thread/unsubscribe":
        log({{"event": "unsubscribe", "thread_id": (msg.get("params") or {{}}).get("threadId")}})
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    elif method == "turn/start":
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"turn": {{"id": f"t-{{os.getpid()}}"}}}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"id": "rep", "type": "mcpToolCall", "tool": "observer_report", "result": {{"isError": False, "content": [{{"type": "text", "text": "ok"}}]}}}}}}}}) + "\\n")
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": f"t-{{os.getpid()}}", "status": "completed"}}}}}}) + "\\n")
    elif mid is not None:
        sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}) + "\\n")
    sys.stdout.flush()
""",
                encoding="utf-8",
            )
            os.chmod(obs_bin, 0o755)
            pkg = tmp_path / "pkg"
            (pkg / "bin").mkdir(parents=True)
            os.symlink(obs_bin, pkg / "bin" / "codex")
            cache = tmp_path / "models_cache.json"
            cache.write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol", "tool_mode": "code_mode_only"}]}), encoding="utf-8")
            ref_root = tmp_path / "ref"
            ref_root.mkdir()
            obs_state = tmp_path / "obs_state"
            obs_ws = tmp_path / "obs_ws"
            obs_spec = tmp_path / "obs_spec.json"
            obs_spec.write_text(json.dumps({
                "run_id": "r-fresh",
                "agent_id": "observer",
                "role": "observer",
                "state_root": str(obs_state),
                "workspace_root": str(obs_ws),
                "reference_root": str(ref_root),
                "codex_package_dir": str(pkg),
                "codex_models_cache": str(cache),
                "pi_model": {
                    "kind": "openai_responses",
                    "model": "deepseek-v4.1-flash",
                    "base_url": "https://api.zhizengzeng.com/v1",
                    "api_key_env": "ZHIZENGZENG_API_KEY",
                },
                "observer": {
                    "max_reviews": 2,
                    "max_review_tool_calls": 5,
                    "interval_s": 0.5,
                    "fresh_session_per_review": True,
                },
                "agent_config": {"agent_id": "observer", "profile": "paper_aligned"},
            }), encoding="utf-8")
            obs_events: list[tuple[str, dict[str, Any]]] = []
            obs_finished: list[dict[str, Any]] = []

            class _FakeObsRpc:
                def call_sync(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    params = params or {}
                    if method == "recorder.append":
                        obs_events.append((str(params.get("kind")), dict(params.get("payload") or {})))
                        return {"seq": len(obs_events)}
                    if method == "recorder.put_artifact":
                        return {"sha256": "d" * 64, "bytes": len(str(params.get("text", "")))}
                    if method == "pi.budget.snapshot":
                        return {"self": {"used_bytes": 0, "limit_bytes": 1000000}, "limits": {"per_agent_bytes": 1000000}}
                    if method == "pi.budget.take":
                        return {"allowed": True, "used_bytes": int(params.get("bytes", 0)), "limit_bytes": 1000000}
                    return {}

                async def call(self, method: str, params: dict[str, Any] | None = None, **_kw: Any) -> Any:
                    if method == "runner.finished":
                        obs_finished.append(dict(params or {}))
                        return {"ok": True}
                    if method == "budget.stop_requested":
                        return False
                    if method == "observer.peek_updates":
                        return {"new_events_count": 3}
                    return self.call_sync(method, params)

            obs_env = PiEnvironment(
                socket_path=tmp_path / "obs_rpc.sock",
                token="o" * 24,
                agent_id="observer",
                role="observer",
                spec_path=obs_spec,
                run_id="r-fresh",
            )
            obs_prepared = codex_observer_runner._prepare(obs_env, _FakeObsRpc())
            try:
                rc = asyncio.run(codex_observer_runner._run_prepared(obs_prepared, threading.Event(), sys.stderr))
                self.assertEqual(rc, 0)
                trace = [json.loads(line) for line in trace_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                spawn_pids = [row["pid"] for row in trace if row["event"] == "spawn"]
                unsubs = [row for row in trace if row["event"] == "unsubscribe"]
                self.assertEqual(len(spawn_pids), 2)
                self.assertNotEqual(spawn_pids[0], spawn_pids[1])
                self.assertGreaterEqual(len(unsubs), 1)
                self.assertTrue(any(k == "observer_review_session_reset" for k, _ in obs_events))
                self.assertFalse(any(k == "codex_app_restarted" for k, _ in obs_events))
                self.assertEqual(len(obs_finished), 1)
                fin = obs_finished[0]["result"]
                self.assertEqual(fin["reviews"], 2)
                self.assertEqual(fin["reports"], 2)
                self.assertEqual(fin["status"], "turns_exhausted")
            finally:
                obs_prepared.proxy.stop()
                obs_prepared.bridge.stop()


if __name__ == "__main__":
    unittest.main()
