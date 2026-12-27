"""Focused unit tests for the Green-Zone optimization suite (CLI, Codex, Observer, Proxy, Web, Eval)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from minecraft_harness import codex_observer_runner, codex_runner, dashboard_data, pi_model_proxy, program_cli
from minecraft_harness.agents.web import WebTools
from minecraft_harness.config import validate_config
from minecraft_harness.evaluation.logs import DEATH, death_cause
from minecraft_harness.pi_observer_bridge import PiObserverBridge
from minecraft_harness.recorder import Recorder


class TestProgramCliGreenZone(unittest.TestCase):
    def test_prog_mc_and_single_program_gating(self) -> None:
        with mock.patch.dict(os.environ, {"MC_PAPER_SINGLE_PROGRAM": "1"}, clear=False):
            proc = subprocess.run(
                [sys.executable, "-m", "minecraft_harness.program_cli", "--help"],
                capture_output=True,
                text=True,
                env={**os.environ, "MC_PAPER_SINGLE_PROGRAM": "1", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("usage: mc", proc.stdout)
            self.assertIn("{exec}", proc.stdout)
            for forbidden in ("submit", "status", "jobs", "job-cancel"):
                self.assertNotIn(forbidden, proc.stdout)
            # exec --help omits --wait-ms
            proc_exec = subprocess.run(
                [sys.executable, "-m", "minecraft_harness.program_cli", "exec", "--help"],
                capture_output=True,
                text=True,
                env={**os.environ, "MC_PAPER_SINGLE_PROGRAM": "1", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
            )
            self.assertEqual(proc_exec.returncode, 0, proc_exec.stderr)
            self.assertNotIn("--wait-ms", proc_exec.stdout)

    def test_default_timeout_is_60s(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MC_PROGRAM_TIMEOUT_MS", None)
            self.assertEqual(program_cli._default_timeout_ms(), 60000)

    def test_scan_js_code_and_spread_require(self) -> None:
        code = "\n".join([
            "const a = {...require('./bot/biome_survey')(bot)};",
            "const x = counter++ / 2; const b = require('./lib_after_inc'); const y = b / 2;",
            "if (cond) /'/.test(str); const c = require('./lib_after_if');",
            "const z = obj.return / 2; const d = require('./lib_after_prop'); const w = d / 2;",
            "obj . require('./must_ignore');",
            "const e = require(`./lib_template`);",
        ])
        specs = program_cli._iter_local_require_specs(code)
        self.assertEqual(
            specs,
            ["./bot/biome_survey", "./lib_after_inc", "./lib_after_if", "./lib_after_prop", "./lib_template"],
        )

    def test_dotted_module_and_file_map_rewriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nav.v2.js").write_text("module.exports = { ok: true };\n", encoding="utf-8-sig")
            (root / "v1.2").mkdir()
            (root / "v1.2" / "index.js").write_text("module.exports = { v: 12 };\n", encoding="utf-8")
            (root / "cfg.json").write_text("\ufeff{\"k\": 1}\n", encoding="utf-8")
            entry = root / "entry.js"
            src = (
                "const n = require('./nav.v2');\n"
                "const v = require('./v1.2');\n"
                "const c = require('./cfg.json');\n"
                "return { n, v, c };\n"
            )
            entry.write_text(src, encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                bundled = program_cli.bundle_local_requires(src, entry)
            finally:
                os.chdir(old_cwd)
            fmap = program_cli._extract_file_map(bundled)
            self.assertIsNotNone(fmap)
            self.assertIn("delete __mcCache[id];", bundled)
            text = program_cli.render_program_text(
                {
                    "status": "failed",
                    "error": {
                        "name": "TypeError",
                        "message": "boom",
                        "stack": "TypeError: boom\n    at foo (execution-abc123.js:4:7)\n",
                    },
                },
                file_map=fmap,
            )
            self.assertIn("entry.js:2:7", text)
            self.assertNotIn("execution-abc123.js", text)

    def test_render_program_text_bounds_regular_logs_but_keeps_priority(self) -> None:
        huge = [{"level": "log", "message": "x" * 2000} for _ in range(30)]
        huge.append({"level": "log", "message": "[chat] player2: critical message"})
        rendered = program_cli.render_program_text(
            {
                "status": "timed_out",
                "reset_reason": "timeout",
                "output_truncated": True,
                "logs": huge,
                "result": "r" * 30000,
                "cleanup": {"leftover_retained": True},
            }
        )
        self.assertIn("[chat] player2: critical message", rendered)
        self.assertIn("regular log line(s) omitted", rendered)
        self.assertIn("returned value exceeded 16 KiB", rendered)
        self.assertIn("truncated or contained omitted accessors/cycles", rendered)
        self.assertNotIn("Reset reason: timeout", rendered)

    def test_wait_expired_exits_124_and_hides_status_in_single_program(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.js"
            p.write_text("return 1;\n", encoding="utf-8")
            fake_result = {
                "status": "running",
                "execution_id": "11111111-1111-1111-1111-111111111111",
                "wait_expired": True,
                "_explicit_wait": False,
            }
            async def fake_invoke(args, *, _file_map_out=None):
                return dict(fake_result)
            with mock.patch.dict(os.environ, {"MC_PAPER_SINGLE_PROGRAM": "1"}, clear=False):
                with mock.patch.object(program_cli, "_invoke", side_effect=fake_invoke):
                    from io import StringIO
                    buf = StringIO()
                    with mock.patch.object(sys, "stdout", buf):
                        rc = program_cli.main(["exec", "--file", str(p)])
            self.assertEqual(rc, 124)
            self.assertNotIn("mc status", buf.getvalue())
            self.assertNotIn("omit `--wait-ms`", buf.getvalue())


class TestCodexAndObserverGreenZone(unittest.TestCase):
    def test_codex_config_toml_disables_noise_and_sets_yield_and_direct_mcp(self) -> None:
        toml_text = codex_runner.codex_config_toml(
            model="gpt-6.2-sol",
            effort="medium",
            proxy_base_url="http://127.0.0.1:9999/backend-api/codex",
            auto_compact_token_limit=280000,
        )
        self.assertIn("include_apps_instructions = false", toml_text)
        self.assertIn("include_permissions_instructions = false", toml_text)
        self.assertIn("include_instructions = false", toml_text)
        self.assertIn("sleep_tool = false", toml_text)
        self.assertIn("goals = false", toml_text)
        self.assertIn("view_image = false", toml_text)
        self.assertIn("default_exec_yield_time_ms = 200000", toml_text)
        self.assertIn('excluded_tool_namespaces = ["goals", "message_user", "clock"]', toml_text)
        self.assertIn('direct_only_tool_namespaces = ["mcp__harness"]', toml_text)
        self.assertNotIn("[goals]", toml_text)

    def test_build_memory_snapshot_filters_md_txt_and_truncates_head_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv = Path(tmp) / "priv"
            team = Path(tmp) / "team"
            priv.mkdir()
            team.mkdir()
            (team / "helper.js").write_text("module.exports = 1;\n", encoding="utf-8")
            note = team / "world.md"
            content = ("HEAD_MARK " + ("A" * 4000) + " MIDDLE " + ("B" * 4000) + " TAIL_MARK")
            note.write_text(content, encoding="utf-8")
            os.utime(team / "helper.js", (9999999999, 9999999999))
            snap = codex_runner.build_memory_snapshot(priv, team, include_team=True)
            self.assertIn("world.md", snap)
            self.assertIn("HEAD_MARK", snap)
            self.assertIn("TAIL_MARK", snap)
            self.assertIn("...[truncated]...", snap)
            self.assertNotIn("module.exports = 1", snap)

    def test_codex_appendix_single_program_and_timeout_parity(self) -> None:
        spec = codex_runner.CodexSpec(
            run_id="r",
            agent_id="player1",
            role="player",
            state_root=Path("/tmp/s"),
            workspace_root=Path("/tmp/w"),
            reference_root=Path("/reference"),
            codex_package_dir=Path("/tmp/c"),
            codex_models_cache=Path("/tmp/m.json"),
            codex_auto_compact_token_limit=280000,
            pi_artifact_max_bytes=1000,
            heartbeat_s=10.0,
            agent_config={"profile": "paper_aligned", "paper_single_program": True, "program_timeout_default_s": 60},
            pi_model={"model": "gpt-6.2-sol"},
            team_memory_root=Path("/memory/team"),
            shared_memory=True,
        )
        appendix = codex_runner._codex_environment_appendix(spec)
        self.assertIn("60s by default", appendix)
        self.assertIn("~/memory/private/", appendix)
        self.assertNotIn("mc submit", appendix)
        self.assertNotIn("mc status", appendix)
        self.assertNotIn("Closed-loop programs", appendix)

    def test_observer_bridge_accepts_actor_id_and_kind_filters(self) -> None:
        rpc = mock.MagicMock()
        rpc.agent_id = "observer"
        rpc.role = "observer"
        bridge = PiObserverBridge(rpc)
        method, params = bridge._validate(
            "records_read",
            {"after": 10, "limit": 25, "view": "all", "actor_id": "player4", "kind": "execution_finished"},
        )
        self.assertEqual(method, "observer.records_read")
        self.assertEqual(params["actor_id"], "player4")
        self.assertEqual(params["kind"], "execution_finished")

    def test_recorder_read_events_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rec = Recorder(Path(tmp))
            try:
                rec.append("bot_chat", {"m": 1}, actor_id="player1")
                rec.append("bot_death", {"m": 2}, actor_id="player2")
                rec.append("bot_chat", {"m": 3}, actor_id="player2")
                filtered = rec.read_events(after=0, limit=50, actor_id="player2", kind="bot_chat")
                self.assertEqual(len(filtered), 1)
                self.assertEqual(filtered[0]["payload"]["m"], 3)
            finally:
                rec.close()


class TestProxyWebEvalConfigGreenZone(unittest.TestCase):
    def test_fatal_upstream_error_clears_on_success(self) -> None:
        proxy = pi_model_proxy.PiModelProxy(
            {"model": "gpt-6.2-sol", "base_url": "https://chatgpt.com/backend-api/codex", "kind": "codex_responses"},
            mock.MagicMock(),
            agent_id="player1",
            role="player",
            purpose="agent_decision",
            socket_path=None,
            artifact_budget=pi_model_proxy.ArtifactBudget(max_bytes=1024),
        )
        proxy._note_upstream_error(400)
        self.assertTrue(proxy.fatal_upstream_error)
        proxy._note_upstream_success()
        self.assertFalse(proxy.fatal_upstream_error)

    def test_config_codex_default_max_response_bytes_is_16mb(self) -> None:
        cfg = validate_config({
            "model": {"kind": "codex_responses", "model": "gpt-6.2-sol"},
            "runtime": {"mode": "fake"},
        })
        self.assertEqual(cfg["model"]["max_response_bytes"], 16 * 1024 * 1024)

    def test_death_regex_and_cause_for_burned_to_a_crisp_and_blew_up(self) -> None:
        m1 = DEATH.match("player3 was burned to a crisp while fighting Blaze")
        self.assertIsNotNone(m1)
        self.assertEqual(death_cause("player3 was burned to a crisp while fighting Blaze"), "fire")
        m2 = DEATH.match("player2 blew up")
        self.assertIsNotNone(m2)
        self.assertEqual(death_cause("player2 blew up"), "explosion")

    def test_dashboard_llm_health_uses_received_at_and_skips_compaction_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "manifest.json").write_text(json.dumps({
                "config": {
                    "runtime": {"runner_runtime": "codex", "codex_auto_compact_token_limit": 280000},
                    "model": {"model": "gpt-6.2-sol", "prices_per_million": {"input": 2.0, "cached_input": 0.1, "output": 10.0}},
                }
            }), encoding="utf-8")
            db = run_dir / "events.sqlite3"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE events (event_seq INTEGER PRIMARY KEY, kind TEXT, actor_id TEXT, source TEXT, received_at TEXT, world_epoch INT, runtime_epoch INT, execution_id TEXT, model_call_id TEXT, payload_json TEXT, monotonic_elapsed_ms INT)")
            conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value_json TEXT)")
            rows = [
                (1, "model_usage", "player1", "proxy", "2026-12-27T10:00:00Z", 0, 1, None, None, json.dumps({"purpose": "agent_decision", "usage": {"input_tokens": 279000, "cached_tokens": 270000, "output_tokens": 100}}), 1000),
                (2, "context_compacted", "player1", "codex", "2026-12-27T10:05:00Z", 1, 1, None, None, json.dumps({"runtime": "codex"}), 500),
                (3, "model_usage", "player1", "proxy", "2026-12-27T10:05:01Z", 1, 1, None, None, json.dumps({"purpose": "context_compaction", "usage": {"input_tokens": 281000, "cached_tokens": 280000, "output_tokens": 50}}), 1500),
                (4, "model_usage", "player1", "proxy", "2026-12-27T10:05:10Z", 1, 1, None, None, json.dumps({"purpose": "agent_decision", "usage": {"input_tokens": 9800, "cached_tokens": 0, "output_tokens": 100}}), 10500),
            ]
            conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
            conn.close()
            health = dashboard_data.llm_health(run_dir)
            comp = health["compactions"][0]
            self.assertEqual(comp["elapsed_s"], 300.0)
            self.assertEqual(comp["before_prompt_tokens"], 279000)
            self.assertEqual(comp["after_prompt_tokens"], 9800)

    def test_web_fetch_falls_back_on_deepseek_404(self) -> None:
        tools = WebTools({
            "enabled": True,
            "provider": "deepseek",
            "fetch_url": "https://api.deepseek.com/v1/tools/fetch",
            "api_key_env": "TEST_DS_KEY",
            "allowed_hosts": ["raw.githubusercontent.com"],
            "timeout_s": 5,
        })
        async def run():
            with mock.patch.dict(os.environ, {"TEST_DS_KEY": "dummy"}, clear=False):
                with mock.patch.object(tools, "_official", return_value={"status": "unavailable", "http_status": 404, "backend": "deepseek-fetch"}):
                    with mock.patch.object(tools, "_read", return_value={"status": "ok", "content": "direct-ok"}):
                        loop = asyncio.get_running_loop()
                        with mock.patch.object(loop, "getaddrinfo", return_value=[(None, None, None, None, ("185.199.108.133", 443))]):
                            return await tools.fetch("https://raw.githubusercontent.com/PrismarineJS/mineflayer/master/README.md")
        res = asyncio.run(run())
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["content"], "direct-ok")


if __name__ == "__main__":
    unittest.main()
