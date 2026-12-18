"""Regression tests for Phase 0 & Phase 1 evaluation and control-plane fixes."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import httpx

from minecraft_harness.budget import Budget, BudgetExhausted
from minecraft_harness.config import validate_config
from minecraft_harness.evaluation import IncrementalEvaluator, ServerEvidenceCollector, evaluate
from minecraft_harness.execution.broker import SubmissionBroker
from minecraft_harness.execution.gateway import ExecutionGateway, RuntimeUnavailable
from minecraft_harness.observer import build_report, write_report
from minecraft_harness.recorder import Recorder
from minecraft_harness.supervisor import Supervisor


class Phase0EvaluationIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        self.world = self.root / "world"
        self.world.mkdir()
        self.recorder = Recorder(self.run)
        self.addCleanup(self.recorder.close)
        self.collector = ServerEvidenceCollector(self.run, self.recorder)

    def _p_uuid(self, name: str) -> str:
        return str(uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + name).encode()).digest(), version=3))

    def test_chat_spoof_and_near_match_advancement_never_win_kill_dragon(self):
        p1 = self._p_uuid("player1")
        self.collector.collect_world(self.world, baseline=True, player_ids=[p1])
        stats_dir = self.world / "stats"
        stats_dir.mkdir(exist_ok=True)
        (stats_dir / f"{p1}.json").write_text(json.dumps({"stats": {"minecraft:picked_up": {"minecraft:oak_log": 1}}}))
        self.collector.collect_world(self.world, player_ids=[p1])

        log = self.root / "latest.log"
        log.write_text(
            "[12:00:00] [Server thread/INFO]: <player1> Let's go get Free the End!\n"
            "[12:00:01] [Server thread/INFO]: <player1> player1 has made the advancement [Free the End]\n"
            "[12:00:02] [Server thread/INFO]: player1 has made the advancement [Not Free the End]\n"
            "[12:00:03] [Server thread/INFO]: player1 has completed the challenge [Free the End]\n"
        )
        self.collector.collect_log(log)

        self.assertEqual(evaluate(self.run, "kill_dragon")["status"], "not_succeeded")
        self.assertEqual(evaluate(self.run, "kill_dragon", list(self.recorder.all_events()))["status"], "not_succeeded")
        self.assertEqual(IncrementalEvaluator(self.run, "kill_dragon").evaluate()["status"], "not_succeeded")
        self.assertFalse(build_report(self.run)["success_log"]["available"])

    def test_real_advancement_writes_report_without_missing_world_epoch(self):
        p1 = self._p_uuid("player1")
        self.collector.collect_world(self.world, baseline=True, player_ids=[p1])
        stats_dir = self.world / "stats"
        stats_dir.mkdir(exist_ok=True)
        (stats_dir / f"{p1}.json").write_text(json.dumps({"stats": {"minecraft:picked_up": {"minecraft:oak_log": 2}}}))
        self.collector.collect_world(self.world, player_ids=[p1])
        log = self.root / "latest.log"
        log.write_text("[12:10:00] [Server thread/INFO]: player1 has made the advancement [Free the End]\n")
        self.collector.collect_log(log)

        result = evaluate(self.run, "kill_dragon")
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["evidence_refs"][0]["world_epoch"], 0)
        paths = write_report(self.run, evaluation_result=result, task_config="kill_dragon")
        self.assertTrue(Path(paths["markdown"]).is_file())
        self.assertTrue(Path(paths["json"]).is_file())

    def test_agent_claim_cannot_advance_incremental_or_forensic_epoch(self):
        self.collector.collect_world(self.world, baseline=True)
        scorer = IncrementalEvaluator(self.run, "obtain_logs")
        scorer.evaluate()
        self.assertEqual(scorer.epoch, 0)
        self.recorder.append("claimed_reset", {"x": 1}, source="agent_claim", world_epoch=42)
        result = scorer.evaluate()
        self.assertEqual(scorer.epoch, 0)
        self.assertEqual(result["world_epoch"], 0)
        self.assertEqual(evaluate(self.run, "obtain_logs", list(self.recorder.all_events()))["world_epoch"], 0)


class Phase0ShutdownAndBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    async def test_deliberate_shutdown_preserves_succeeded_stopped_and_infra_failed(self):
        for initial_status in ("succeeded", "stopped", "infra_failed"):
            with self.subTest(initial_status=initial_status):
                run_dir = self.root / f"run-{initial_status}"
                config = validate_config({"agents": {"count": 1, "ids": ["player1"]}})
                supervisor = Supervisor(config, run_dir)
                supervisor.recorder = Recorder(run_dir)
                self.addCleanup(supervisor.recorder.close)
                supervisor.budget = Budget(config["budgets"], supervisor.recorder)
                supervisor.status = initial_status
                # Deliberate shutdown sets budget.stopped = True; budget is NOT exhausted.
                supervisor.budget.stopped = True
                self.assertFalse(supervisor.budget.is_exhausted())
                with self.assertRaises(BudgetExhausted):
                    await supervisor.budget.reserve("observer", purpose="observer_review", role="observer")
                # Even after reserve() raises BudgetExhausted due to deliberate stop,
                # budget.is_exhausted() must remain False.
                self.assertFalse(supervisor.budget.is_exhausted())
                changed = supervisor._consume_observer_outcome(
                    {"status": "budget_exhausted"}, expected_shutdown=True
                )
                self.assertFalse(changed)
                self.assertEqual(supervisor.status, initial_status)

    async def test_isolated_final_status_preserves_win_and_catches_raw_exceptions(self):
        run_dir = self.root / "run-iso"
        config = validate_config({"agents": {"count": 2, "ids": ["player1", "player2"]}})
        supervisor = Supervisor(config, run_dir)
        supervisor.recorder = Recorder(run_dir)
        self.addCleanup(supervisor.recorder.close)
        supervisor.budget = Budget(config["budgets"], supervisor.recorder)

        # 1. Verified win beats shutdown budget_exhausted in player outcomes.
        supervisor.budget.stopped = True
        self.assertEqual(
            supervisor._isolated_final_status(
                [{"agent_id": "player1", "status": "budget_exhausted"},
                 {"agent_id": "player2", "status": "turns_exhausted"}],
                {"status": "succeeded"},
            ),
            "succeeded",
        )
        # 2. Raw BaseException entries are NOT dropped (must NOT report "completed").
        supervisor.budget.stopped = False
        self.assertEqual(
            supervisor._isolated_final_status(
                [RuntimeError("agent crash"),
                 {"agent_id": "player2", "status": "turns_exhausted"}],
                {"status": "not_succeeded"},
            ),
            "infra_failed",
        )
        self.assertEqual(
            supervisor._isolated_final_status(
                [ValueError("crash 1"), KeyError("crash 2")],
                {"status": "not_succeeded"},
            ),
            "infra_failed",
        )

    @unittest.skipUnless(shutil.which("node"), "requires Node fake runtime")
    async def test_supervisor_run_deliberate_shutdown_after_win_preserves_succeeded(self):
        """End-to-end P0-2 check: Observer + player exiting budget_exhausted during shutdown grace."""
        run_dir = self.root / "run-e2e-win"
        world_dir = self.root / "world-e2e"
        world_dir.mkdir()
        log_path = self.root / "latest.log"
        log_path.write_text("")
        config = validate_config({
            "experiment": {
                "profile": "paper_aligned",
                "paper_scale_override": True,
                "task": "kill_dragon",
                "stop_on_success": True,
            },
            "runtime": {"mode": "fake", "lifecycle": "paper_aligned", "heartbeat_interval_s": 0.2},
            "agents": {"count": 1, "ids": ["player1"], "max_turns": 20, "max_no_progress_turns": 20},
            "observer": {"mode": "llm", "interval_s": 0.02},
            "server": {"world_dir": str(world_dir), "log_path": str(log_path), "log_interval_s": 0.05},
            "budgets": {"total_model_calls": 100, "wall_time_minutes": 10},
            "supervision": {"poll_interval_s": 0.02, "evaluation_interval_s": 0.02, "shutdown_timeout_s": 5},
        })
        supervisor = Supervisor(config, run_dir)

        win_written = {"done": False}
        collected_after_win = {"done": False}
        from minecraft_harness.models import ModelResponse

        class SlowModel:
            async def complete(self, messages, schemas):
                await asyncio.sleep(0.05)
                if not win_written["done"]:
                    win_written["done"] = True
                    p1_uuid = str(uuid.UUID(bytes=hashlib.md5(b"OfflinePlayer:player1").digest(), version=3))
                    (world_dir / "stats").mkdir(exist_ok=True)
                    (world_dir / "stats" / f"{p1_uuid}.json").write_text(
                        json.dumps({"stats": {"minecraft:picked_up": {"minecraft:oak_log": 1}}})
                    )
                    log_path.write_text(
                        "[12:00:00] [Server thread/INFO]: player1 has made the advancement [Free the End]\n"
                    )
                return ModelResponse(
                    text="still working",
                    usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                )

        # Simulate a real-mode (non-diagnostic) evaluation so _evaluation returns "succeeded"
        # rather than collapsing to "diagnostic_pass".
        def eval_with_world_refresh(final=False):
            if win_written["done"] and not collected_after_win["done"] and supervisor.recorder is not None:
                collected_after_win["done"] = True
                p1_uuid = str(uuid.UUID(bytes=hashlib.md5(b"OfflinePlayer:player1").digest(), version=3))
                collector = ServerEvidenceCollector(run_dir, supervisor.recorder)
                collector.collect_world(
                    world_dir, world_epoch=supervisor.gateway.world_epoch, player_ids=[p1_uuid]
                )
                collector.collect_log(log_path, world_epoch=supervisor.gateway.world_epoch)
            return evaluate(supervisor.run_dir, config["experiment"]["task"]) if final else supervisor.evaluator.evaluate()

        with (
            patch("minecraft_harness.supervisor.build_model", side_effect=lambda _cfg: SlowModel()),
            patch.object(supervisor, "_evaluation", side_effect=eval_with_world_refresh),
        ):
            outcome = await asyncio.wait_for(supervisor.run(), 30)

        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["evaluation"]["status"], "succeeded")
        self.assertTrue(outcome["evaluation"]["capability_success"])

    async def test_budget_pause_resume_atomic_thread_safe_and_crash_recovery_unknown_cost(self):
        run_dir = self.root / "run-budget"
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        cfg = {
            "wall_time_minutes": 10,
            "total_model_calls": 100,
            "max_cost_usd": 5.0,
            "max_input_tokens": 1000,
            "prices_per_million": {"input": 1.0, "output": 2.0},
            "max_web_calls": 1000,
        }
        budget = Budget(cfg, recorder)
        # Crash recovery increments unknown_cost_calls += 1.
        await budget.reserve("alice")
        recorder.close()
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        recovered = Budget(cfg, recorder)
        self.assertEqual(recovered.state["unknown_usage_calls"], 1)
        self.assertEqual(recovered.state["unknown_cost_calls"], 1)

        # Atomic pause/resume transaction: a failure inside _insert rolls back BOTH
        # budget_paused_at_unix AND budget_deadline_unix together.
        before_deadline = recorder.get_state("budget_deadline_unix")
        recovered.pause()
        self.assertIsNotNone(recorder.get_state("budget_paused_at_unix"))
        with patch.object(recorder, "_insert", side_effect=OSError("simulated crash")):
            recovered.resume()
        # Because the SQLite transaction rolled back atomically, paused_at was NOT cleared
        # without extending budget_deadline_unix.
        self.assertIsNotNone(recorder.get_state("budget_paused_at_unix"))
        self.assertEqual(recorder.get_state("budget_deadline_unix"), before_deadline)

        # Concurrent pause/resume and admit_web never lose web_calls updates.
        budget2 = Budget(cfg, recorder)
        def toggle(_):
            budget2.pause()
            budget2.resume()
        def web(_):
            budget2.admit_web("alice", "web_search")
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(toggle if i % 2 == 0 else web, i) for i in range(40)]
            for f in futs:
                f.result()
        self.assertEqual(budget2.state["web_calls"], 20)
        self.assertEqual(recorder.get_state("budget")["web_calls"], 20)


class Phase0RecorderHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_storage_status_survives_chmod_000_and_deep_nesting_and_entry_cap(self):
        run_dir = self.root / "run"
        recorder = Recorder(run_dir, limits={"max_scan_depth": 16, "max_scan_entries": 500})
        self.addCleanup(recorder.close)

        # Create an unreadable directory (chmod 000) inside workspace.
        locked = run_dir / "workspaces" / "player1" / "locked"
        locked.mkdir(parents=True)
        (locked / "secret.txt").write_text("data")
        os.chmod(locked, 0o000)
        self.addCleanup(lambda: os.chmod(locked, 0o700))

        # Create a 120-level nested directory tree (well above max_scan_depth=16;
        # iterative traversal never hits RecursionError even at >1000 depth).
        deep = run_dir / "workspaces" / "player1" / "deep"
        deep.mkdir(parents=True)
        cur = deep
        for i in range(120):
            cur = cur / f"d{i}"
            cur.mkdir()
        (cur / "leaf.txt").write_bytes(b"hello")

        status = recorder.storage_status(full=True)
        self.assertGreaterEqual(status["unreadable_entries"], 1)
        self.assertTrue(status["truncated"])
        self.assertGreaterEqual(status["measured_run_bytes"], 0)

        # Also verify >1100 deep nesting with no depth cap never hits RecursionError.
        deep_root = self.root / "deep_only"
        deep_root.mkdir()
        cur = deep_root
        for i in range(1100):
            cur = cur / "a"
            cur.mkdir()
        leaf = cur / "f"
        leaf.write_bytes(b"12345")

        def _cleanup_deep_tree() -> None:
            # Remove 1100-level nesting iteratively bottom-up so shutil.rmtree
            # never opens >RLIMIT_NOFILE (1024) directory descriptors at once.
            try:
                leaf.unlink(missing_ok=True)
            except OSError:
                pass
            node = cur
            while node != deep_root.parent:
                try:
                    node.rmdir()
                except OSError:
                    break
                node = node.parent

        self.addCleanup(_cleanup_deep_tree)
        stats = {"unreadable_entries": 0, "truncated": False}
        total = sum(Recorder._file_sizes(deep_root, max_depth=None, max_entries=None, stats=stats))
        self.assertEqual(total, 5)
        self.assertFalse(stats["truncated"])

        # Verify entry cap truncates cleanly.
        many = self.root / "many"
        many.mkdir()
        for i in range(25):
            (many / f"f{i}").write_bytes(b"x")
        cap_stats = {"unreadable_entries": 0, "truncated": False}
        total_capped = sum(Recorder._file_sizes(many, max_depth=8, max_entries=10, stats=cap_stats))
        self.assertTrue(cap_stats["truncated"])
        self.assertLessEqual(total_capped, 10)


class Phase1ControlPlaneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_model_forwarder_uds_hash_disambiguates_same_basename_and_bounds_length(self):
        shared = self.root / "shared"
        shared.mkdir()
        run_a = self.root / "trial1" / "run"
        run_b = self.root / "trial2" / "run"
        cfg = {"runtime": {"runner_container_shared_dir": str(shared)}}
        sup_a = Supervisor(cfg, run_a)
        sup_b = Supervisor(cfg, run_b)
        sup_a.recorder = SimpleNamespace(run_id="run-id-a")
        sup_b.recorder = SimpleNamespace(run_id="run-id-b")
        sock_a = sup_a._model_forwarder_socket_path("socket")
        sock_b = sup_b._model_forwarder_socket_path("socket")
        self.assertNotEqual(sock_a, sock_b)
        self.assertLessEqual(len(os.fsencode(str(sock_a))), 107)
        self.assertLessEqual(len(os.fsencode(str(sock_b))), 107)

        # Deep run_dir without shared_dir falls back to XDG_RUNTIME_DIR or /tmp <= 107 bytes.
        deep_run = self.root / ("longseg-" * 14) / "run"
        deep_run.mkdir(parents=True)
        sup_deep = Supervisor({}, deep_run)
        sup_deep.recorder = SimpleNamespace(run_id="deep-run-id")
        sock_deep = sup_deep._model_forwarder_socket_path("socket")
        self.addCleanup(lambda: sock_deep.parent.rmdir() if sock_deep.parent.exists() else None)
        self.assertLessEqual(len(os.fsencode(str(sock_deep))), 107)

    async def test_preempting_recovery_with_pause_does_not_wedge_pause_or_resume(self):
        run_dir = self.root / "run-preempt"
        config = validate_config({
            "agents": {"count": 1, "ids": ["player1"]},
            "server": {"managed_container": "mc-test"},
        })
        supervisor = Supervisor(config, run_dir)
        supervisor.recorder = Recorder(run_dir)
        self.addCleanup(supervisor.recorder.close)
        supervisor.budget = Budget(config["budgets"], supervisor.recorder)

        started_fencing = asyncio.Event()
        release_start = asyncio.Event()

        class FakeGateway:
            def __init__(self):
                self.admission = asyncio.Event()
                self.admission.set()
                self.sessions = {"player1": {"session_id": "s1"}}
                self.world_epoch = 0
                self.fault = RuntimeUnavailable("boom")
                self.reset_calls = 0
                self.resumed = False

            def sync_run_deadline(self, **kwargs):
                pass

            async def fence_with_cleanup(self):
                self.sessions.clear()
                started_fencing.set()

            async def pause_sessions(self):
                # Simulates real ExecutionGateway raising KeyError if called when fenced.
                _ = self.sessions["player1"]["session_id"]

            async def reset_world(self, already_fenced=False, paused=False):
                self.reset_calls += 1
                self.sessions["player1"] = {"session_id": f"s{self.reset_calls + 1}"}

            async def resume_sessions(self):
                _ = self.sessions["player1"]["session_id"]
                self.resumed = True

        class FakeServer:
            container = "mc-test"
            async def ready(self):
                return True
            async def save(self):
                pass
            async def stop(self, timeout_s=None):
                pass
            async def start(self):
                await release_start.wait()

        supervisor.gateway = FakeGateway()
        server = FakeServer()
        collector = SimpleNamespace(collect_log=lambda *a, **kw: None)

        rec_task = asyncio.create_task(supervisor._recover_runtime(server, collector))
        await asyncio.wait_for(started_fencing.wait(), 2)
        await asyncio.sleep(0.02)
        self.assertTrue(supervisor.sessions_fenced)
        # Operator preempts recovery with pause.
        rec_task.cancel()
        await asyncio.gather(rec_task, return_exceptions=True)

        await supervisor._control("pause", server, collector)
        self.assertTrue(supervisor.paused)
        self.assertTrue(supervisor.sessions_fenced)
        self.assertEqual(supervisor.status, "reasoning_paused_world_running")

        # Subsequent resume cleanly restarts server & sessions without KeyError.
        release_start.set()
        await supervisor._control("resume", server, collector)
        self.assertFalse(supervisor.paused)
        self.assertFalse(supervisor.sessions_fenced)
        self.assertTrue(supervisor.gateway.resumed)
        self.assertEqual(supervisor.status, "running")

    async def test_checkpoint_and_restore_preserve_paused_and_frozen_state(self):
        run_dir = self.root / "run-ckpt"
        data_dir = self.root / "server-data"
        world_dir = data_dir / "world"
        world_dir.mkdir(parents=True)
        (world_dir / "level.dat").write_bytes(b"v1")

        config = validate_config({
            "agents": {"count": 1, "ids": ["player1"]},
            "server": {"world_dir": str(world_dir), "managed_container": "mc-test"},
        })
        supervisor = Supervisor(config, run_dir)
        supervisor.recorder = Recorder(run_dir)
        self.addCleanup(supervisor.recorder.close)
        supervisor.budget = Budget(config["budgets"], supervisor.recorder)

        class FakeGateway:
            def __init__(self):
                self.admission = asyncio.Event()
                self.admission.set()
                self.sessions = {"player1": {"session_id": "s1"}}
                self.world_epoch = 0
                self.started_paused = []
                self.resumed_count = 0
                self.deadline_synced = []

            def sync_run_deadline(self, *, deadline=None, remaining_run_ms=None):
                self.deadline_synced.append(deadline)

            async def pause_sessions(self):
                pass

            async def resume_sessions(self):
                self.resumed_count += 1

            async def fence_with_cleanup(self):
                self.sessions.clear()

            async def reset_world(self, already_fenced=False, paused=False):
                self.world_epoch += 1
                self.sessions["player1"] = {"session_id": f"r-{self.world_epoch}"}
                self.started_paused.append(("reset", paused))

            async def start(self, paused=False):
                self.sessions["player1"] = {"session_id": f"st-{self.world_epoch}"}
                self.started_paused.append(("start", paused))

        class FakeServer:
            container = "mc-test"
            stopped = False
            async def save(self):
                pass
            async def stop(self):
                self.stopped = True
            async def start(self):
                self.stopped = False

        supervisor.gateway = FakeGateway()
        server = FakeServer()
        collector = ServerEvidenceCollector(run_dir, supervisor.recorder)

        # Pause first, then checkpoint -> must stay paused consistently.
        await supervisor._control("pause", server, collector)
        self.assertTrue(supervisor.paused)
        self.assertFalse(supervisor.budget.admission.is_set())
        await supervisor._control("checkpoint", server, collector)
        self.assertTrue(supervisor.paused)
        self.assertEqual(supervisor.status, "reasoning_paused_world_running")
        self.assertFalse(supervisor.budget.admission.is_set())
        self.assertFalse(supervisor.gateway.admission.is_set())
        self.assertEqual(supervisor.gateway.resumed_count, 0)
        ckpt_id = supervisor.recorder.get_state("latest_world_checkpoint")["checkpoint_id"]

        # Freeze, then restore -> must stay frozen and stopped until resume.
        await supervisor._control("freeze", server, collector)
        self.assertTrue(supervisor.frozen)
        self.assertTrue(server.stopped)
        (world_dir / "level.dat").write_bytes(b"v2")
        await supervisor._control("restore", server, collector, checkpoint_id=ckpt_id)
        self.assertEqual((world_dir / "level.dat").read_bytes(), b"v1")
        self.assertTrue(supervisor.paused)
        self.assertTrue(supervisor.frozen)
        self.assertTrue(server.stopped)
        self.assertEqual(supervisor.status, "world_frozen")
        self.assertFalse(supervisor.budget.admission.is_set())
        epoch_after_restore = supervisor.gateway.world_epoch

        # Explicit resume brings it back cleanly without double-incrementing world_epoch.
        await supervisor._control("resume", server, collector)
        self.assertFalse(supervisor.paused)
        self.assertFalse(supervisor.frozen)
        self.assertFalse(server.stopped)
        self.assertEqual(supervisor.status, "running")
        self.assertTrue(supervisor.budget.admission.is_set())
        self.assertEqual(supervisor.gateway.world_epoch, epoch_after_restore)
        self.assertEqual(supervisor.gateway.resumed_count, 1)

    async def test_recover_runtime_stops_wedged_server_before_start(self):
        run_dir = self.root / "run-wedged"
        config = validate_config({
            "agents": {"count": 1, "ids": ["player1"]},
            "server": {"managed_container": "mc-wedged"},
        })
        supervisor = Supervisor(config, run_dir)
        supervisor.recorder = Recorder(run_dir)
        self.addCleanup(supervisor.recorder.close)
        supervisor.budget = Budget(config["budgets"], supervisor.recorder)

        events_log = []

        class WedgedServer:
            container = "mc-wedged"
            timeout_s = 10.0
            running = True
            wedged = True

            async def ready(self):
                if self.wedged:
                    raise RuntimeError("server hung")
                return True

            async def stop(self, timeout_s=None):
                events_log.append("graceful_stop")
                # Simulate save-all failing on wedged JVM so docker stop fallback runs.
                raise RuntimeError("save-all timed out on wedged JVM")

            async def _docker(self, *args, timeout_s=None):
                events_log.append(("docker", args[0]))
                if args[0] == "inspect":
                    return "true\n" if self.running else "false\n"
                if args[0] == "stop":
                    self.running = False
                    self.wedged = False
                    return "mc-wedged\n"
                return ""

            async def start(self):
                events_log.append(("start", self.running))
                if self.running:
                    raise AssertionError("start() called without stopping wedged container first")
                self.running = True

            async def save(self):
                pass

        class FakeGateway:
            def __init__(self):
                self.admission = asyncio.Event()
                self.admission.set()
                self.sessions = {"player1": {"session_id": "s1"}}
                self.world_epoch = 0
                self.fault = RuntimeUnavailable("server readiness failed")

            def sync_run_deadline(self, **kwargs):
                pass

            async def fence_with_cleanup(self):
                self.sessions.clear()

            async def reset_world(self, already_fenced=False, paused=False):
                self.sessions["player1"] = {"session_id": "s2"}

            async def resume_sessions(self):
                pass

        supervisor.gateway = FakeGateway()
        collector = SimpleNamespace(collect_log=lambda *a, **kw: None)
        await supervisor._recover_runtime(WedgedServer(), collector)
        self.assertIn("graceful_stop", events_log)
        self.assertIn(("docker", "stop"), events_log)
        self.assertIn(("start", False), events_log)
        self.assertLess(events_log.index(("docker", "stop")), events_log.index(("start", False)))
        self.assertEqual(supervisor.status, "running")

    async def test_gateway_sync_run_deadline_updates_session_remaining_run_ms(self):
        run_dir = self.root / "run-deadline"
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        cfg = validate_config({
            "runtime": {"url": "http://runtime.fixture", "lifecycle": "paper_aligned"},
            "budgets": {"wall_time_minutes": 10},
        })
        gateway = ExecutionGateway(cfg["runtime"], recorder, ["alice"], run_dir)
        gateway.token = "tok"
        budget = Budget(cfg["budgets"], recorder)
        # Before sync, gateway defaulted to max_background_ttl_ms (24h).
        self.assertGreater(gateway.run_deadline - time.monotonic(), 3600)
        # Sync to 10-minute budget deadline.
        gateway.sync_run_deadline(deadline=budget.deadline)
        self.assertLessEqual(gateway.run_deadline - time.monotonic(), 605)

        posted = []
        session = {
            "session_id": "s1", "agent_id": "alice", "run_id": recorder.run_id,
            "world_epoch": 0, "lease_timeout_ms": 30000, "paused": False, "closed": False,
            "event_cursor": 0, "acked_cursor": 0,
        }

        async def transport(request):
            if request.url.path == "/health":
                return httpx.Response(200, json={
                    "protocol_version": 3, "mode": "fake",
                    "capabilities": {"background_jobs": True},
                })
            if request.method == "POST" and request.url.path == "/v1/sessions":
                posted.append(json.loads(request.content))
                return httpx.Response(201, json=session)
            if request.method == "DELETE":
                return httpx.Response(200, json={
                    **session, "closed": True, "deleted": "retain=true" not in str(request.url),
                    "confirmed_old_process_exit": True, "events": [], "next_cursor": 0, "has_more": False,
                })
            if request.method == "GET" and request.url.path.endswith("/events"):
                return httpx.Response(200, json={**session, "events": [], "next_cursor": 0, "has_more": False})
            return httpx.Response(200, json=session)

        await gateway.client.aclose()
        gateway.client = httpx.AsyncClient(transport=httpx.MockTransport(transport), trust_env=False)
        try:
            await gateway.start()
            self.assertEqual(len(posted), 1)
            self.assertLessEqual(posted[0]["remaining_run_ms"], 600_000)
            self.assertGreater(posted[0]["remaining_run_ms"], 500_000)
            # Pause/resume extends budget.deadline and sync_run_deadline propagates it.
            old_deadline = gateway.run_deadline
            budget.deadline += 120.0
            gateway.sync_run_deadline(deadline=budget.deadline)
            self.assertAlmostEqual(gateway.run_deadline - old_deadline, 120.0, places=1)
        finally:
            await gateway.close()

    async def test_broker_per_agent_cap_redacts_admin_metadata_and_bounds_reply_drain(self):
        sock_path = Path(tempfile.mkdtemp(dir="/tmp")) / "b.sock"
        self.addCleanup(lambda: sock_path.parent.rmdir() if sock_path.parent.exists() else None)
        gate = asyncio.Event()

        class FakeGateway:
            agent_ids = ["alice", "bob"]
            config = {
                "cli_broker_socket": str(sock_path),
                "cli_broker_max_per_agent": 2,
                "cli_broker_max_connections": 8,
                "cli_broker_reply_timeout_s": 0.25,
            }
            closing = False
            control_paused = set()
            admission = asyncio.Event()
            admission.set()
            sessions = {
                "alice": {
                    "agent_id": "alice", "username": "alice", "run_id": "r1",
                    "world_epoch": 0, "runtime_epoch": 1, "session_id": "sa",
                    "lifecycle": "paper_aligned", "paused": False, "closed": False,
                    "worker_pid": 99999,
                    "worker_rss_bytes": 12345678,
                    "execution_boundary": {"network": "internal-secret", "image_id": "sha256:deadbeef"},
                    "native_sandbox": {"native_filter": True},
                    "worker_transport": "remote",
                },
                "bob": {
                    "agent_id": "bob", "username": "bob", "run_id": "r1",
                    "world_epoch": 0, "runtime_epoch": 1, "session_id": "sb",
                    "lifecycle": "paper_aligned", "paused": False, "closed": False,
                    "worker_pid": 88888,
                    "worker_rss_bytes": 87654321,
                    "execution_boundary": {"network": "internal-secret"},
                },
            }

            async def jobs(self, agent):
                if agent == "alice":
                    await gate.wait()
                return {"jobs": []}

        broker = SubmissionBroker(FakeGateway())
        await broker.start()
        self.addAsyncCleanup(broker.close)

        alice_headers = {"Authorization": "Bearer " + broker.tokens["alice"]}
        bob_headers = {"Authorization": "Bearer " + broker.tokens["bob"]}
        transport = httpx.AsyncHTTPTransport(uds=str(sock_path))

        async with httpx.AsyncClient(transport=transport) as client:
            # 1. Admin metadata is redacted from GET /v1/sessions/{agent}.
            resp = await client.get("http://localhost/v1/sessions/alice", headers=alice_headers)
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["submission_authority"], "durable_gateway")
            self.assertEqual(body["session_id"], "sa")
            for forbidden in ("worker_pid", "worker_rss_bytes", "execution_boundary", "native_sandbox", "worker_transport"):
                self.assertNotIn(forbidden, body)

            # 2. Bare token without "Bearer " prefix is rejected.
            bare = await client.get("http://localhost/v1/sessions/alice", headers={"Authorization": broker.tokens["alice"]})
            self.assertEqual(bare.status_code, 403)

            # 3. Per-agent concurrency cap (2): 3rd concurrent alice request gets 429,
            #    while bob is completely unaffected and gets 200!
            slow1 = asyncio.create_task(client.get("http://localhost/v1/sessions/alice/jobs", headers=alice_headers))
            slow2 = asyncio.create_task(client.get("http://localhost/v1/sessions/alice/jobs", headers=alice_headers))
            for _ in range(50):
                if len(broker.agent_tasks.get("alice", ())) == 2:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(broker.agent_tasks.get("alice", ())), 2)

            third_alice = await client.get("http://localhost/v1/sessions/alice", headers=alice_headers)
            self.assertEqual(third_alice.status_code, 429)

            bob_ok = await client.get("http://localhost/v1/sessions/bob", headers=bob_headers)
            self.assertEqual(bob_ok.status_code, 200)
            self.assertEqual(bob_ok.json()["session_id"], "sb")

            gate.set()
            r1, r2 = await asyncio.gather(slow1, slow2)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)

        # 4. reply() bounds writer.drain() with timeout when peer stalls reading.
        class StalledWriter:
            def __init__(self):
                self.written = bytearray()
            def is_closing(self):
                return False
            def write(self, data):
                self.written.extend(data)
            async def drain(self):
                await asyncio.sleep(10)

        started = time.monotonic()
        await broker.reply(StalledWriter(), 503, {"error": "stalled"}, timeout_s=0.1)
        self.assertLess(time.monotonic() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
