"""Regression tests for P0/P1/P2 harness infrastructure fixes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml

from minecraft_harness.agents.web import WebTools
from minecraft_harness.budget import Budget, BudgetExhausted
from minecraft_harness.config import validate_config
from minecraft_harness.container_runtime import ContainerEngine
from minecraft_harness.dashboard import _LIVE_REPORT_TERMINAL_STATUSES
from minecraft_harness.dashboard_data import llm_health
from minecraft_harness.evaluation.collector import ServerEvidenceCollector
from minecraft_harness.observer.report import _Usage
from minecraft_harness.podman_stack import stack_up
from minecraft_harness.recorder import Recorder
from minecraft_harness.runners import RunnerControlError, RunnerManager
from minecraft_harness.supervisor import Supervisor

ROOT = Path(__file__).resolve().parents[1]


class InfraFixesAsyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def test_budget_lock_does_not_latch_stopped_and_retries_past_busy_timeout(self):
        rec = Recorder(self.root / "budget-lock")
        self.addCleanup(rec.close)
        cfg = {"wall_time_minutes": 10, "total_model_calls": 100}
        budget = Budget(cfg, rec)
        calls = 0
        orig = rec.state_event

        def flaky(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls < 4:
                raise sqlite3.OperationalError("database is locked")
            return orig(*args, **kwargs)

        with patch.object(rec, "state_event", side_effect=flaky), \
             patch("minecraft_harness.budget.asyncio.sleep", new_callable=AsyncMock):
            res_id = await budget.reserve("alice")
        self.assertTrue(res_id)
        self.assertGreaterEqual(calls, 4)
        self.assertFalse(budget.stopped)

        # Persistent lock error fails only the single call without latching stopped.
        orig_persist = budget._persist_state_event
        budget._persist_state_event = AsyncMock(side_effect=sqlite3.OperationalError("SQLITE_BUSY"))
        try:
            with self.assertRaises(sqlite3.OperationalError):
                await budget.reserve("alice")
        finally:
            budget._persist_state_event = orig_persist
        self.assertFalse(budget.stopped)

        # admit_web retries transient SQLite lock and succeeds cleanly.
        web_calls = 0

        def flaky_web(*args, **kwargs):
            nonlocal web_calls
            web_calls += 1
            if web_calls < 3:
                raise sqlite3.OperationalError("database is locked")
            return orig(*args, **kwargs)

        with patch.object(rec, "state_event", side_effect=flaky_web), \
             patch("minecraft_harness.budget.time.sleep"):
            self.assertTrue(budget.admit_web("alice", "web_search"))
        self.assertEqual(web_calls, 3)

    async def test_budget_validate_request_uses_max_request_bytes_and_input_overshoot_warns(self):
        rec = Recorder(self.root / "budget-bytes")
        self.addCleanup(rec.close)
        cfg = {
            "wall_time_minutes": 10,
            "total_model_calls": 100,
            "max_cost_usd": 10.0,
            "max_input_tokens": 1000,
            "prices_per_million": {"input": 1.0, "output": 2.0},
        }
        budget = Budget(cfg, rec, max_output_tokens=100, max_request_bytes=16_000_000)
        # Larger than bound*4 (4000 bytes) but below model.max_request_bytes (16 MB).
        budget.validate_request(50_000)
        with self.assertRaises(BudgetExhausted):
            budget.validate_request(16_000_001)
        rid = await budget.reserve("alice")
        await budget.settle(rid, {"prompt_tokens": 1500, "completion_tokens": 10})
        self.assertFalse(budget.stopped)
        self.assertFalse(budget.exhausted)
        self.assertIn("input_bound_exceeded", rec.get_state("budget"))
        await budget.reserve("bob")

    async def test_codex_binary_and_models_cache_pinning_and_drift(self):
        pkg = self.root / "codex-pkg"
        (pkg / "bin").mkdir(parents=True)
        codex_bin = pkg / "bin" / "codex"
        codex_bin.write_bytes(b"#!/bin/sh\nexit 0\n")
        os.chmod(codex_bin, 0o755)
        cache = self.root / "models_cache.json"
        cache.write_text('{"models":["gpt-6.2-sol"]}', encoding="utf-8")
        run_dir = self.root / "codex-run"
        cfg = validate_config({
            "agents": {"count": 1, "ids": ["player1"]},
            "model": {"kind": "codex_responses", "model": "gpt-6.2-sol"},
            "runtime": {
                "mode": "fake",
                "runner_mode": "container",
                "runner_runtime": "codex",
                "codex_package_dir": str(pkg),
                "codex_models_cache": str(cache),
            },
        })
        rec = Recorder(run_dir)
        self.addCleanup(rec.close)
        specs = {
            "player1": {
                "run_id": rec.run_id, "agent_id": "player1", "role": "player",
                "state_root": str(run_dir / "agents" / "player1"),
                "agent_config": {}, "pi_model": cfg["model"], "cli_environment": {},
            }
        }
        fwd_dir = self.root / "fwd"
        fwd_dir.mkdir(mode=0o700)
        fwd_sock = fwd_dir / "socket"
        fwd_sock.touch()
        tokens = {"tok-" + "a" * 20: {"agent_id": "player1", "role": "player"}}
        mgr = RunnerManager(
            run_dir=run_dir, config=cfg, specs=specs, token_map=tokens,
            service_handler=lambda *_a, **_kw: {}, runner_env={}, recorder=rec,
            model_forwarder_socket=str(fwd_sock), model_forwarder_token="f" * 32,
        )
        info = mgr.freeze_source_snapshot()
        self.assertEqual(info["codex_binary_sha256"], hashlib.sha256(codex_bin.read_bytes()).hexdigest())
        self.assertEqual(info["codex_models_cache_sha256"], hashlib.sha256(cache.read_bytes()).hexdigest())
        snap_cache = run_dir / "source-snapshot" / "codex_models_cache.json"
        self.assertTrue(snap_cache.is_file())
        self.assertEqual(mgr._codex_models_cache_for_mount(), snap_cache)

        # Updating live models_cache.json warns and keeps using frozen snapshot copy.
        cache.write_text('{"models":["gpt-6.2-sol","new"]}', encoding="utf-8")
        mgr2 = RunnerManager(
            run_dir=run_dir, config=cfg, specs=specs, token_map=tokens,
            service_handler=lambda *_a, **_kw: {}, runner_env={}, recorder=rec,
            model_forwarder_socket=str(fwd_sock), model_forwarder_token="f" * 32,
        )
        mgr2.freeze_source_snapshot()
        self.assertIn("codex_models_cache_drift", [e["kind"] for e in rec.all_events()])

        # Changing the Codex binary fails closed.
        codex_bin.write_bytes(b"#!/bin/sh\n# tampered\nexit 0\n")
        os.chmod(codex_bin, 0o755)
        mgr3 = RunnerManager(
            run_dir=run_dir, config=cfg, specs=specs, token_map=tokens,
            service_handler=lambda *_a, **_kw: {}, runner_env={}, recorder=rec,
            model_forwarder_socket=str(fwd_sock), model_forwarder_token="f" * 32,
        )
        with self.assertRaisesRegex(RunnerControlError, "Pinned Codex binary changed"):
            mgr3.freeze_source_snapshot()

        # Supervisor manifest pins codex_runtime too.
        sup = Supervisor(cfg, self.root / "codex-manifest")
        manifest = sup._manifest()
        self.assertEqual(manifest["codex_runtime"]["binary_sha256"], hashlib.sha256(codex_bin.read_bytes()).hexdigest())
        self.assertEqual(manifest["codex_runtime"]["models_cache_sha256"], hashlib.sha256(cache.read_bytes()).hexdigest())

    async def test_supervisor_broken_tool_and_quota_ceiling_and_isolate_handle(self):
        run_dir = self.root / "sup-run"
        cfg = validate_config({
            "agents": {"count": 1, "ids": ["alice"]},
            "observer": {"mode": "llm", "allow_infra_requests": True},
            "budgets": {"total_model_calls": 100},
        })
        sup = Supervisor(cfg, run_dir)
        sup.recorder = Recorder(run_dir)
        self.addCleanup(sup.recorder.close)
        sup.budget = Budget(cfg["budgets"], sup.recorder)
        sup.status = "running"

        class FakeGateway:
            def __init__(self):
                self.fault = None
                self.admission = asyncio.Event()
                self.admission.set()
                self.paused = False
                self.closed = []
            async def _request(self, method, path, *, agent_id):
                return {"ok": True}
            async def pause_sessions(self):
                self.paused = True
            async def close_agent_session(self, agent_id, reason=""):
                self.closed.append((agent_id, reason))

        sup.gateway = FakeGateway()
        art = sup.recorder.put_artifact("evidence")

        # Ordinary user JS/shell errors must NOT confirm broken_tool.
        sup.recorder.append("execution_failed", {"error": "SyntaxError: unexpected token"}, actor_id="alice")
        sup.recorder.append("tool_result", {"tool": "shell", "is_error": True, "exit_code": 1, "output": "rg: no matches"}, actor_id="alice")
        res_user = await sup._observer_infra_issue({
            "issue_id": "bt-user", "kind": "broken_tool",
            "reason": "user error", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_user["status"], "reported")

        # runtime_soft_reset (e.g. Digging aborted / EventLoopBlockedError) MUST confirm!
        sr = sup.recorder.append("runtime_soft_reset", {"reason": "UNHANDLED_REJECTION: Error: Digging aborted"}, actor_id="alice")
        res_sr = await sup._observer_infra_issue({
            "issue_id": "bt-soft-reset", "kind": "broken_tool",
            "reason": "soft reset after timeout cleanup", "evidence_refs": [sr["event_seq"]],
        })
        self.assertEqual(res_sr["status"], "confirmed_alert")
        self.assertIn(sr["event_seq"], res_sr["matched_event_seqs"])

        # Unstructured mention of "quota" in model_response or stale 429 before model_response must NOT pause!
        sup.recorder.append("model_error", {"status": 429, "error": "rate limit"}, actor_id="alice")
        sup.recorder.append("model_response", {"content": "my quota is fine", "latency_ms": 100}, actor_id="alice")
        res_stale = await sup._observer_infra_issue({
            "issue_id": "qc-stale", "kind": "quota_ceiling",
            "reason": "stale 429", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_stale["status"], "reported")
        self.assertFalse(sup.paused)

        # Fresh structured 429 newer than last model_response DOES pause.
        sup.recorder.append("model_error", {"error": {"code": "rate_limit_exceeded"}}, actor_id="alice")
        res_fresh = await sup._observer_infra_issue({
            "issue_id": "qc-fresh", "kind": "quota_ceiling",
            "reason": "fresh 429", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_fresh["status"], "paused_for_quota")
        self.assertTrue(sup.paused)

        # Isolate disconnect task handle is retained in _isolate_tasks.
        async def done_agent():
            return {"agent_id": "alice", "status": "turns_exhausted"}

        task = asyncio.create_task(done_agent(), name="alice")
        await task
        sup._reap_agent_tasks([task], None)
        self.assertEqual(len(sup._isolate_tasks), 1)
        await asyncio.gather(*list(sup._isolate_tasks))
        self.assertEqual(sup.gateway.closed, [("alice", "agent_turns_exhausted")])
        self.assertEqual(len(sup._isolate_tasks), 0)

    async def test_web_fetch_shares_single_total_timeout_across_redirects(self):
        tools = WebTools({
            "enabled": True,
            "provider": "custom",
            "allowed_hosts": ["example.test"],
            "timeout_s": 1.0,
        })
        tools.timeout_s = 0.15

        async def slow_read(method, url, **kwargs):
            await asyncio.sleep(0.09)
            return {"status": "redirect", "http_status": 302, "location": "https://example.test/next"}

        async def fast_dns(host, port, type=socket.SOCK_STREAM):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", side_effect=fast_dns), \
             patch.object(tools, "_read", side_effect=slow_read):
            started = loop.time()
            result = await tools.fetch("https://example.test/start")
            elapsed = loop.time() - started
        self.assertEqual(result["status"], "unavailable")
        self.assertLess(elapsed, 0.30)


class InfraFixesSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_dashboard_codex_trigger_baselines_explicit_null_and_terminal_statuses(self):
        self.assertIn("reliability_failed", _LIVE_REPORT_TERMINAL_STATUSES)
        self.assertIn("resource_exhausted", _LIVE_REPORT_TERMINAL_STATUSES)
        run_dir = self.root / "dash-codex"
        rec = Recorder(run_dir)
        manifest = {
            "run_id": rec.run_id,
            "runner_runtime": "codex",
            "config": {
                "runtime": {"runner_runtime": "codex", "codex_auto_compact_token_limit": 280000},
                "model": {"model": "gpt-6.2-sol"},
            },
        }
        (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        rec.append("model_response", {"reservation_id": "r1", "latency_ms": 1200}, actor_id="player1")
        # Explicit null normalized_usage.input_tokens must NOT fall back to raw usage.input_tokens!
        rec.append("model_usage", {
            "reservation_id": "r1",
            "role": "player",
            "normalized_usage": {"input_tokens": None, "output_tokens": None},
            "usage": {"input_tokens": 99999, "output_tokens": 500},
        }, actor_id="player1")
        rec.append("model_usage", {
            "reservation_id": "r2",
            "role": "player",
            "normalized_usage": {"input_tokens": 200000, "cached_input_tokens": 180000, "output_tokens": 300, "reasoning_tokens": 100},
        }, actor_id="player1")
        rec.close()

        lh = llm_health(run_dir)
        self.assertEqual(lh["baselines"]["compaction_trigger_tokens"], 280000)
        self.assertIsNone(lh["baselines"]["avg_prompt_tokens"])
        self.assertIsNone(lh["baselines"]["cache_hit_rate"])
        self.assertIsNone(lh["baselines"]["reasoning_mean"])
        self.assertEqual(lh["sentinels"]["unknown_usage_calls"], 1)
        self.assertEqual(lh["sentinels"]["unpriced_calls"], 2)
        self.assertEqual(lh["known_cost_usd"], 0.0)
        self.assertEqual(lh["cache_stats"]["total_input_tokens"], 200000)

        from minecraft_harness.dashboard_data import live_hud
        hud = live_hud(run_dir)
        self.assertEqual(hud["players"]["player1"]["compaction_trigger_tokens"], 280000)

    def test_config_defaults_and_codex_storage_caps(self):
        from minecraft_harness.config import load_config
        defaults = validate_config({})
        self.assertEqual(defaults["supervision"]["quota_pause_cooldown_s"], 120.0)
        with self.assertRaises(ValueError):
            validate_config({"supervision": {"quota_pause_cooldown_s": -1}})
        codex_cfg = load_config(ROOT / "configs" / "paper" / "minecraft-paper-codex-gpt62-sol.yaml")
        self.assertEqual(codex_cfg["storage"]["max_artifact_bytes"], 274877906944)
        self.assertEqual(codex_cfg["storage"]["max_run_bytes"], 549755813888)

    def test_report_usage_add_prefers_normalized_usage(self):
        u = _Usage()
        u.add({
            "payload": {
                "normalized_usage": {"input_tokens": 120, "output_tokens": 30},
                "usage": {"input_tokens": 999, "output_tokens": 999},
                "cost": {"cost_usd": 0.05},
                "latency_ms": 500,
            }
        })
        self.assertEqual(u.value("input_tokens"), 120)
        self.assertEqual(u.value("output_tokens"), 30)
        self.assertAlmostEqual(u.value("cost_usd"), 0.05)

        # Explicit null in normalized_usage stays unknown (None).
        u2 = _Usage()
        u2.add({
            "payload": {
                "normalized_usage": {"input_tokens": None, "output_tokens": 10},
                "usage": {"input_tokens": 500, "output_tokens": 10},
            }
        })
        self.assertIsNone(u2.value("input_tokens"))
        self.assertEqual(u2.value("output_tokens"), 10)

    def test_collector_reuses_wal_connection_and_sets_readonly_pragmas(self):
        run_dir = self.root / "collector-run"
        rec = Recorder(run_dir)
        self.addCleanup(rec.close)
        col = ServerEvidenceCollector(run_dir, rec)
        self.addCleanup(col.close)
        with col._connect() as c1:
            id1 = id(c1)
        with col._connect() as c2:
            id2 = id(c2)
        self.assertEqual(id1, id2)
        ro = col._open_readonly(run_dir / "events.sqlite3")
        try:
            self.assertEqual(ro.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(ro.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        finally:
            ro.close()

    def test_podman_stack_server_restart_no_and_ulimits(self):
        from minecraft_harness.deployment_generation import render_compose, render_env

        compose_path = self.root / "compose.yaml"
        env_path = self.root / "stack.env"
        cni_dir = self.root / "cni"
        cni_dir.mkdir()
        runtime_dir = self.root / "run"
        runtime_dir.mkdir(mode=0o700)
        compose_doc = render_compose(
            ROOT / "infra" / "compose.paper.yaml", 1, "mc-test", mode="strict",
            engine="podman", slot=1, uid=1004,
        )
        compose_path.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
        env_path.write_text(
            render_env(1, "mc-test", server_data_dir=self.root / "server-data", engine="podman", slot=1, uid=1004, accept_eula=True),
            encoding="utf-8",
        )
        commands = []

        def fake_run(cmd, *, env, timeout_s=60.0, check=True):
            commands.append(cmd)
            if cmd[1] == "--version":
                return subprocess.CompletedProcess(cmd, 0, "podman version 3.4.4\n", "")
            if cmd[1:3] == ["network", "exists"]:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            if cmd[1:3] == ["network", "create"]:
                net = cmd[-1]
                (cni_dir / f"{net}.conflist").write_text('{"cniVersion":"1.0.0","plugins":[]}')
                return subprocess.CompletedProcess(cmd, 0, net + "\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_spawn(**kwargs):
            sdir = kwargs["state_root"] / f"p{kwargs['index']}"
            sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
            spath = sdir / "worker.sock"
            spath.touch()
            return {"agent": kwargs["player"], "index": kwargs["index"], "pid": 999991,
                    "socket_dir": str(sdir), "socket_path": str(spath), "log_path": str(sdir / "l.log")}

        engine = ContainerEngine("podman", "/usr/bin/podman")
        base_env = {"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(self.root),
                    "XDG_RUNTIME_DIR": str(runtime_dir), "XDG_CONFIG_HOME": str(self.root)}
        with patch("minecraft_harness.podman_stack._run_cmd", side_effect=fake_run), \
             patch("minecraft_harness.podman_stack._spawn_host_worker_launcher", side_effect=fake_spawn), \
             patch("minecraft_harness.container_runtime.default_podman_cni_dir", return_value=cni_dir):
            stack_up(compose_path, project="mc-test", env_file=env_path, engine=engine, base_env=base_env)

        server_cmd = next(c for c in commands if c[1] == "run" and "mc-test-server" in c)
        self.assertEqual(server_cmd[server_cmd.index("--restart") + 1], "no")
        for c in (cmd for cmd in commands if cmd[1] == "run"):
            self.assertEqual(c[c.index("--ulimit") + 1], "nofile=65536:65536")

    def test_scripts_hardening_invariants(self):
        sbatch = (ROOT / "scripts" / "slurm_paper_run.sbatch").read_text(encoding="utf-8")
        self.assertIn("B:TERM@300", sbatch)
        self.assertNotIn("B:TERM@120", sbatch)
        self.assertIn('CHILD_IS_SUPERVISOR" -eq 0', sbatch)
        self.assertIn("server_ready=1", sbatch)
        self.assertIn("bots_ready=1", sbatch)
        self.assertNotIn("Done (", sbatch)

        run_paper = (ROOT / "run-paper.sh").read_text(encoding="utf-8")
        self.assertNotIn("Done (", run_paper)
        self.assertIn("json.load", run_paper)
        self.assertIn("web.enabled=true", run_paper)


if __name__ == "__main__":
    unittest.main()
