import argparse
import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from minecraft_harness.program_cli import _format_cli_error, _resolve_wait_ms, invoke, main, render_program_text


class ProgramCliTests(unittest.IsolatedAsyncioTestCase):
    async def _invoke(self, handler, wait_ms=1000, timeout_ms=60000, captured_timeouts=None):
        original = httpx.AsyncClient
        def client(**kwargs):
            if captured_timeouts is not None:
                captured_timeouts.append(kwargs.get("timeout"))
            return original(**kwargs, transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "action.js"
            source.write_text("return bot.health")
            args = argparse.Namespace(url="http://runtime.test", agent="alice", token_env="TEST_PLAYER_TOKEN", command="exec", file=source, request_id="stable-request", timeout_ms=timeout_ms, wait_ms=wait_ms)
            with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "test-player-token"}), patch("minecraft_harness.program_cli.httpx.AsyncClient", client):
                return await invoke(args)

    async def test_lost_status_connection_preserves_execution_identity(self):
        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run-current", "world_epoch": 7})
            if request.method == "POST":
                body = json.loads(request.content)
                self.assertEqual((body["run_id"], body["world_epoch"]), ("run-current", 7))
                return httpx.Response(202, json={"status": "running", "execution_id": "known-execution", "request_id": "stable-request"})
            raise httpx.ReadError("connection lost", request=request)
        result = await self._invoke(handle)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["execution_id"], "known-execution")
        self.assertEqual(result["request_id"], "stable-request")

    async def test_wait_deadline_bounds_status_request(self):
        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 0})
            if request.method == "POST":
                return httpx.Response(202, json={"status": "running", "execution_id": "known"})
            await asyncio.sleep(1)
            return httpx.Response(200, json={"status": "succeeded", "execution_id": "known"})
        started = time.monotonic()
        result = await self._invoke(handle, 150)
        self.assertTrue(result["wait_expired"])
        self.assertEqual(result["execution_id"], "known")
        self.assertLess(time.monotonic() - started, 0.6)

    async def test_default_wait_ms_scales_with_timeout_ms_and_httpx_read_timeout(self):
        self.assertEqual(_resolve_wait_ms(argparse.Namespace(command="exec", timeout_ms=60000, wait_ms=None)), 90000)
        self.assertEqual(_resolve_wait_ms(argparse.Namespace(command="exec", timeout_ms=180000, wait_ms=None)), 210000)
        self.assertEqual(_resolve_wait_ms(argparse.Namespace(command="exec", timeout_ms=180000, wait_ms=12000)), 12000)
        self.assertEqual(_resolve_wait_ms(argparse.Namespace(command="submit", timeout_ms=180000, wait_ms=None)), 0)

        captured_timeouts = []
        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 0})
            if request.method == "POST":
                return httpx.Response(202, json={"status": "succeeded", "execution_id": "fast", "result": 20})
            return httpx.Response(200, json={"status": "succeeded", "execution_id": "fast", "result": 20})

        result = await self._invoke(handle, wait_ms=None, timeout_ms=180000, captured_timeouts=captured_timeouts)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(captured_timeouts), 1)
        self.assertIsInstance(captured_timeouts[0], httpx.Timeout)
        self.assertGreaterEqual(captured_timeouts[0].read, 185.0)

    async def test_queued_status_is_polled_until_terminal(self):
        polls = []
        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 1})
            if request.method == "POST":
                return httpx.Response(202, json={"status": "queued", "execution_id": "queued-exec"})
            polls.append(request.url.path)
            if len(polls) == 1:
                return httpx.Response(200, json={"status": "accepted", "execution_id": "queued-exec"})
            if len(polls) == 2:
                return httpx.Response(200, json={"status": "running", "execution_id": "queued-exec"})
            return httpx.Response(200, json={"status": "succeeded", "execution_id": "queued-exec", "result": "done"})

        result = await self._invoke(handle, wait_ms=2000)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["result"], "done")
        self.assertEqual(len(polls), 3)

    async def test_wait_ms_zero_marks_wait_expired_for_pending_status(self):
        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 1})
            return httpx.Response(202, json={"status": "queued", "execution_id": "still-queued"})

        result = await self._invoke(handle, wait_ms=0)
        self.assertTrue(result["wait_expired"])
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["execution_id"], "still-queued")

    async def test_cancelled_exec_sends_best_effort_cancel(self):
        cancelled_paths = []
        polling_started = asyncio.Event()

        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 1})
            if request.method == "POST" and request.url.path.endswith("/programs"):
                return httpx.Response(202, json={"status": "running", "execution_id": "exec-cancel-1"})
            if request.method == "POST" and request.url.path.endswith("/programs/exec-cancel-1/cancel"):
                cancelled_paths.append(request.url.path)
                return httpx.Response(200, json={"status": "cancelled"})
            polling_started.set()
            await asyncio.sleep(5)
            return httpx.Response(200, json={"status": "running", "execution_id": "exec-cancel-1"})

        original = httpx.AsyncClient
        def client(**kwargs):
            return original(**kwargs, transport=httpx.MockTransport(handle))

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "action.js"
            source.write_text("return 1")
            args = argparse.Namespace(
                url="http://runtime.test", agent="alice", token_env="TEST_PLAYER_TOKEN",
                command="exec", file=source, request_id="req-cancel", timeout_ms=60000, wait_ms=5000,
            )
            with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "tok"}), \
                 patch("minecraft_harness.program_cli.httpx.AsyncClient", client):
                task = asyncio.create_task(invoke(args))
                await asyncio.wait_for(polling_started.wait(), timeout=2.0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(cancelled_paths, ["/v1/sessions/alice/programs/exec-cancel-1/cancel"])


class RenderProgramTextTests(unittest.TestCase):
    """The paper text output keeps a bounded source location for errors.

    Agents edit generated programs by hand; printing only ``Error: <message>``
    for a SyntaxError loses the line/caret and makes them repeat the same bad
    edit. Keep the added context compact.
    """

    def test_success_output_prints_logs_then_returned(self):
        text = render_program_text({"status": "succeeded", "logs": [{"message": "hello"}], "result": "ok"})
        self.assertEqual(text, "hello\nReturned: ok")

    def test_syntax_error_renders_line_code_and_caret(self):
        result = {
            "status": "failed",
            "error": {
                "name": "SyntaxError",
                "message": "Unexpected token ';'",
                "stack": (
                    "execution-abc.js:11\n"
                    "for (let dz = -10;__mcWindowCheck(); dz <= 10; dz++) {\n"
                    "                                                         ^\n"
                    "\nSyntaxError: Unexpected token ';'"
                ),
            },
        }
        lines = render_program_text(result).splitlines()
        self.assertEqual(lines[0], "SyntaxError: Unexpected token ';'")
        self.assertEqual(lines[1], "  at execution-abc.js:11")
        self.assertIn("__mcWindowCheck", lines[2])
        self.assertEqual(lines[3].strip(), "^")

    def test_runtime_error_renders_first_execution_frame(self):
        result = {
            "status": "failed",
            "error": {
                "name": "TypeError",
                "message": "x is not a function",
                "stack": "TypeError: x is not a function\n    at execution-def.js:3:7\n    at foo",
            },
        }
        self.assertEqual(
            render_program_text(result).splitlines(),
            ["TypeError: x is not a function", "  at execution-def.js:3:7", "  at foo", "Status: failed"],
        )

    def test_error_without_stack_stays_compact(self):
        result = {"status": "failed", "error": {"name": "Error", "message": "boom"}}
        self.assertEqual(render_program_text(result), "Error: boom\nStatus: failed")

    def test_non_dict_error_and_status_line(self):
        result = {"status": "timed_out", "error": "timeout", "result": None}
        self.assertEqual(render_program_text(result), "Error: timeout\nStatus: timed_out")

    def test_location_is_bounded(self):
        long_code = "x" * 1000
        result = {
            "status": "failed",
            "error": {
                "name": "SyntaxError", "message": "bad",
                "stack": f"execution-abc.js:1\n{long_code}\n{' ' * 10}^\n",
            },
        }
        lines = render_program_text(result).splitlines()
        self.assertTrue(all(len(line) <= 250 for line in lines))

    def test_truncation_notices_emitted_for_output_and_logs(self):
        text = render_program_text({
            "status": "succeeded",
            "logs": [{"message": "partial"}],
            "result": "cut...",
            "output_truncated": True,
            "cleanup": {"logs_truncated": 3, "logs_suppressed": 12},
        })
        self.assertIn("[truncated: program return value truncated or contained omitted accessors/cycles]", text)
        self.assertIn("[truncated: program logs exceeded limit (3 message(s))]", text)
        self.assertIn("[truncated: program logs suppressed (12 message(s))]", text)

    def test_wait_expired_prints_execution_id(self):
        text = render_program_text({
            "status": "running",
            "execution_id": "exec-12345",
            "wait_expired": True,
            "_explicit_wait": True,
        })
        self.assertIn("Status: running", text)
        self.assertIn("exec-12345", text)
        self.assertIn("Wait expired", text)
        self.assertIn("mc status --execution-id exec-12345", text)
        self.assertIn("mc cancel --execution-id exec-12345", text)
        self.assertIn("omit `--wait-ms` on `mc exec`", text)

    def test_status_renders_compact_text_by_default_and_json_with_flag(self):
        exec_id = "12345678-1234-5678-1234-567812345678"
        payload = {
            "status": "succeeded",
            "execution_id": exec_id,
            "logs": [{"level": "log", "message": "hello from status"}],
            "result": "ok",
            "before": {"huge": "x" * 2000},
            "after": {"huge": "y" * 2000},
        }

        async def handle(request):
            return httpx.Response(200, json=payload)

        original_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return original_client(**kwargs, transport=httpx.MockTransport(handle))

        stdout_text = io.StringIO()
        stdout_json = io.StringIO()
        base_args = [
            "--url", "http://runtime.test",
            "--agent", "alice",
            "--token-env", "TEST_PLAYER_TOKEN",
            "status", "--execution-id", exec_id,
        ]
        with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "tok"}, clear=False), \
             patch("minecraft_harness.program_cli.httpx.AsyncClient", client_factory):
            with patch("sys.stdout", stdout_text):
                rc_text = main(base_args)
            with patch("sys.stdout", stdout_json):
                rc_json = main([*base_args, "--json"])

        self.assertEqual(rc_text, 0)
        self.assertEqual(stdout_text.getvalue().strip(), "hello from status\nReturned: ok")
        self.assertNotIn("huge", stdout_text.getvalue())

        self.assertEqual(rc_json, 0)
        self.assertEqual(json.loads(stdout_json.getvalue()), payload)

    def test_cli_error_formatting_surfaces_readable_messages_and_redacts_secret(self):
        req = httpx.Request("POST", "http://runtime.test/v1/sessions/alice/programs")
        resp = httpx.Response(400, json={"error": "timeout_ms must be between 10 and 180000"}, request=req)
        http_err = httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        formatted_http = _format_cli_error(http_err)
        self.assertIn("HTTP 400", formatted_http)
        self.assertIn("timeout_ms must be between 10 and 180000", formatted_http)

        val_err = ValueError("bad token secret-xyz-999 in input")
        formatted_val = _format_cli_error(val_err, secret="secret-xyz-999")
        self.assertIn("ValueError", formatted_val)
        self.assertIn("[REDACTED]", formatted_val)
        self.assertNotIn("secret-xyz-999", formatted_val)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "action.js"
            source.write_text("return 1")
            stderr = io.StringIO()
            with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": ""}, clear=False), patch("sys.stderr", stderr):
                rc = main(["--url", "http://runtime.test", "--agent", "alice", "--token-env", "TEST_PLAYER_TOKEN", "exec", "--file", str(source)])
            self.assertEqual(rc, 2)
            self.assertIn("ValueError: runtime URL, player ID and player-token environment variable are required", stderr.getvalue())

    def test_default_timeout_ms_is_180000_and_honors_env(self):
        from minecraft_harness.program_cli import _default_timeout_ms

        captured_timeouts = []

        async def handle(request):
            if request.url.path.endswith("/sessions/alice"):
                return httpx.Response(200, json={"run_id": "run", "world_epoch": 0})
            if request.method == "POST":
                body = json.loads(request.content)
                captured_timeouts.append(body.get("timeout_ms"))
                return httpx.Response(202, json={"status": "succeeded", "execution_id": "ok", "result": 1})
            return httpx.Response(200, json={"status": "succeeded", "execution_id": "ok", "result": 1})

        original_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return original_client(**kwargs, transport=httpx.MockTransport(handle))

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MC_PROGRAM_TIMEOUT_MS", None)
            self.assertEqual(_default_timeout_ms(), 60000)
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "action.js"
                source.write_text("return 1")
                stdout = io.StringIO()
                with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "tok"}, clear=False), \
                     patch("minecraft_harness.program_cli.httpx.AsyncClient", client_factory), \
                     patch("sys.stdout", stdout):
                    rc = main(["--url", "http://runtime.test", "--agent", "alice", "--token-env", "TEST_PLAYER_TOKEN", "exec", "--file", str(source)])
                self.assertEqual(rc, 0)
                self.assertEqual(captured_timeouts[-1], 60000)

        with patch.dict(os.environ, {"MC_PROGRAM_TIMEOUT_MS": "90000"}, clear=False):
            self.assertEqual(_default_timeout_ms(), 90000)
        with patch.dict(os.environ, {"MC_PROGRAM_TIMEOUT_MS": "abc"}, clear=False):
            self.assertEqual(_default_timeout_ms(), 60000)
        with patch.dict(os.environ, {"MC_PROGRAM_TIMEOUT_MS": "0"}, clear=False):
            self.assertEqual(_default_timeout_ms(), 60000)

    def test_bundle_local_requires_handles_relative_json_cycles_and_blocks_escape(self):
        from minecraft_harness.program_cli import bundle_local_requires

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "helper.js"
            helper.write_text("const cfg = require('./cfg.json'); module.exports = { v: cfg.v + 1 };\n", encoding="utf-8")
            (root / "cfg.json").write_text('{"v": 41}\n', encoding="utf-8")
            # Cycle check
            (root / "a.js").write_text("require('./b.js'); module.exports = 1;\n", encoding="utf-8")
            (root / "b.js").write_text("require('./a.js'); module.exports = 2;\n", encoding="utf-8")

            # No local requires -> byte-for-byte unchanged
            plain = "const fs = require('fs'); return 1;"
            entry = root / "main.js"
            self.assertEqual(bundle_local_requires(plain, entry), plain)

            # Bundles helper + json + cycles cleanly
            src = "const h = require('./helper'); require('./a'); return h.v;"
            bundled = bundle_local_requires(src, entry)
            self.assertIn("__mcOrigRequire", bundled)
            self.assertIn('"v": 41', bundled)
            self.assertIn("return await (async (require) => {", bundled)

            # Reject path escape outside workspace/team roots
            escape_src = "return require('../../../../etc/passwd');"
            with self.assertRaises(ValueError):
                bundle_local_requires(escape_src, entry)

    def test_bundle_local_requires_ignores_commented_out_requires(self):
        from minecraft_harness.program_cli import bundle_local_requires

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sub.js").write_text("module.exports = 'from-sub';\n", encoding="utf-8")
            (root / "helper.js").write_text(
                "// const old = require('./deleted.js');\n"
                "/* require('./also-missing.js') */\n"
                "const url = \"http://example.com\"; const sub = require('./sub.js');\n"
                "module.exports = { ok: true, url, sub };\n",
                encoding="utf-8",
            )
            entry = root / "main.js"
            only_comments = (
                "// require('./missing1.js');\n"
                "/* require('./missing2.js'); */\n"
                "return 1;\n"
            )
            self.assertEqual(bundle_local_requires(only_comments, entry), only_comments)

            active_src = (
                "// require('./missing-in-entry.js');\n"
                "/* const x = require('./block-missing.js'); */\n"
                "const h = require('./helper');\n"
                "return h.ok;\n"
            )
            bundled = bundle_local_requires(active_src, entry)
            self.assertIn("__mcOrigRequire", bundled)
            self.assertIn("module.exports = { ok: true, url, sub }", bundled)
            self.assertIn("from-sub", bundled)

    def test_bundle_local_requires_ignores_strings_regexes_supports_private_and_preserves_lines(self):
        from minecraft_harness.program_cli import bundle_local_requires

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_home = root / "home"
            priv_dir = fake_home / "memory" / "private"
            priv_dir.mkdir(parents=True)
            (priv_dir / "util.js").write_text(
                "\n".join(["// pad"] * 40 + ["module.exports = { answer: 42 };"]) + "\n",
                encoding="utf-8",
            )
            entry = root / "main.js"
            # String literal and regex literal containing quote + require must be ignored.
            only_fake = (
                "const r = /'/;\n"
                "console.log(\"use require('./does-not-exist.js')\");\n"
                "return 1;\n"
            )
            self.assertEqual(bundle_local_requires(only_fake, entry), only_fake)

            # ~/memory/private/ helper bundles and keeps entry line 1 at line 2 (+1 constant offset).
            with patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                src = (
                    "const u = require('~/memory/private/util.js');\n"
                    "const msg = \"require('./missing.js')\";\n"
                    "return u.answer;\n"
                )
                bundled = bundle_local_requires(src, entry)
            self.assertIn("answer: 42", bundled)
            lines = bundled.splitlines()
            self.assertEqual(lines[1], "const u = require('~/memory/private/util.js');")

    def test_workspaces_documentation_recovers_case_insensitive_readme_and_doc_api(self):
        from minecraft_harness.workspaces import WorkspaceProvisioner

        with tempfile.TemporaryDirectory() as directory:
            mgr = WorkspaceProvisioner({"network": "none"}, directory, run_id="test-run")
            doc_dir = mgr._documentation()
            manifest = json.loads((doc_dir / "manifest.json").read_text(encoding="utf-8"))
            paths = {item["path"].lower() for item in manifest}
            self.assertIn("mineflayer-pathfinder/readme.md", paths)
            self.assertIn("minecraft-data/doc/api.md", paths)
            self.assertTrue(any(p.startswith("prismarine-chunk/") for p in paths))

    def test_render_program_text_caps_stack_frames_at_5_and_shows_reset_reason_and_detail(self):
        stack = "SoftResetError: Bot client reset\n" + "\n".join(
            f"    at fn{i} (execution-xyz.js:{i + 1}:2)" for i in range(8)
        )
        text = render_program_text({
            "status": "interrupted",
            "reset_reason": "bot_disconnected",
            "detail": {"reason": "kicked", "message": "fly is not enabled"},
            "error": {"name": "SoftResetError", "message": "Bot client reset", "stack": stack},
        })
        lines = text.splitlines()
        self.assertEqual(lines[0], "SoftResetError: Bot client reset")
        frame_lines = [line for line in lines if line.startswith("  at ")]
        self.assertEqual(len(frame_lines), 5)
        self.assertIn("Reset reason: bot_disconnected", lines)
        self.assertTrue(any(line.startswith("Detail: ") and "fly is not enabled" in line for line in lines))
        self.assertEqual(lines[-1], "Status: interrupted")

    def test_bundle_local_requires_template_expressions_nested_backticks_block_regex_and_file_map(self):
        from minecraft_harness.program_cli import bundle_local_requires

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.js").write_text("module.exports = 'A';\n", encoding="utf-8")
            (root / "b.js").write_text("module.exports = 'B';\n", encoding="utf-8")
            (root / "c.js").write_text("module.exports = 4;\n", encoding="utf-8")
            entry = root / "main.js"
            src = (
                "const x = `prefix ${require('./a.js')} ${`inner ${require('./b.js')}`}`;\n"
                r"if (true) { void 0; } /require('\.\/fake-after-block\.js')/.test(x);" "\n"
                "const f = () => { return 1; }\n"
                r"/require('\.\/fake-after-arrow\.js')/.test(x);" "\n"
                "const y = ({ v: 8 } / 2) + require('./c.js');\n"
                "return x + y;\n"
            )
            bundled = bundle_local_requires(src, entry)
            self.assertIn("module.exports = 'A';", bundled)
            self.assertIn("module.exports = 'B';", bundled)
            self.assertIn("module.exports = 4;", bundled)
            self.assertNotIn("fake-after-block.js", bundled)
            self.assertNotIn("fake-after-arrow.js", bundled)
            map_line = bundled.splitlines()[-1]
            self.assertTrue(map_line.startswith("// __mcFileMap: "), map_line)
            file_map = json.loads(map_line[len("// __mcFileMap: "):])
            by_name = {item[0]: (item[1], item[2]) for item in file_map}
            exec_lines = ["(async function(bot, require, console, globalThis) {", *bundled.splitlines()]
            for name, (start, end) in by_name.items():
                self.assertGreaterEqual(start, 3)
                self.assertLessEqual(start, end)
                if name == "a.js":
                    self.assertEqual(exec_lines[start - 1], "module.exports = 'A';")
                elif name == "b.js":
                    self.assertEqual(exec_lines[start - 1], "module.exports = 'B';")
                elif name == "c.js":
                    self.assertEqual(exec_lines[start - 1], "module.exports = 4;")

    def test_exit_code_nonzero_for_cancelled_exec_and_zero_for_cancel_command(self):
        exec_id = "12345678-1234-5678-1234-567812345678"

        async def handle(request):
            return httpx.Response(200, json={"status": "cancelled", "execution_id": exec_id})

        original_client = httpx.AsyncClient

        def client_factory(**kwargs):
            return original_client(**kwargs, transport=httpx.MockTransport(handle))

        base = ["--url", "http://runtime.test", "--agent", "alice", "--token-env", "TEST_PLAYER_TOKEN"]
        with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "tok"}, clear=False), \
             patch("minecraft_harness.program_cli.httpx.AsyncClient", client_factory):
            with patch("sys.stdout", io.StringIO()):
                rc_status = main([*base, "status", "--execution-id", exec_id])
            with patch("sys.stdout", io.StringIO()):
                rc_cancel = main([*base, "cancel", "--execution-id", exec_id])
        self.assertEqual(rc_status, 1)
        self.assertEqual(rc_cancel, 0)

    def test_exec_cancel_during_in_flight_post_warns_with_request_id(self):
        async def run():
            post_started = asyncio.Event()

            async def handle(request):
                if request.url.path.endswith("/sessions/alice"):
                    return httpx.Response(200, json={"run_id": "run", "world_epoch": 1})
                post_started.set()
                await asyncio.sleep(5)
                return httpx.Response(202, json={"status": "running", "execution_id": "late"})

            original_client = httpx.AsyncClient

            def client_factory(**kwargs):
                return original_client(**kwargs, transport=httpx.MockTransport(handle))

            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "action.js"
                source.write_text("return 1")
                args = argparse.Namespace(
                    url="http://runtime.test", agent="alice", token_env="TEST_PLAYER_TOKEN",
                    command="exec", file=source, request_id="req-inflight-1", timeout_ms=60000, wait_ms=5000,
                )
                stderr = io.StringIO()
                with patch.dict(os.environ, {"TEST_PLAYER_TOKEN": "tok"}), \
                     patch("minecraft_harness.program_cli.httpx.AsyncClient", client_factory), \
                     patch("sys.stderr", stderr):
                    task = asyncio.create_task(invoke(args))
                    await asyncio.wait_for(post_started.wait(), timeout=2.0)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertIn("req-inflight-1", stderr.getvalue())

        asyncio.run(run())
