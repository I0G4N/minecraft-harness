"""Tests for paper-aligned unified filesystem memory, Pi Observer §2.1 parity,
Observer bug fixes (peek_updates, broken_tool/quota_ceiling + SHA-256 refs,
95% auto-rotation, missing-report nudge, persisted cursor), and prompt consistency.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from minecraft_harness import pi_observer_runner, pi_runner
from minecraft_harness.agents.prompts import (
    PROMPT_VERSION,
    paper_observer_prompt,
    paper_player_prompt,
)
from minecraft_harness.budget import Budget
from minecraft_harness.config import validate_config
from minecraft_harness.execution.gateway import RuntimeUnavailable
from minecraft_harness.models import FakeModel
from minecraft_harness.observer.agent import ObserverAgent
from minecraft_harness.pi_observer_bridge import PiObserverBridge
from minecraft_harness.pi_tool_bridge import PiToolBridge
from minecraft_harness.recorder import Recorder
from minecraft_harness.runners import ArtifactVault, RunnerManager, ServiceHub
from minecraft_harness.supervisor import Supervisor

from test_pi_observer import (
    HAVE_PI_RUNTIME,
    PI_CLI,
    SOURCE_ROOT,
    TOKEN as OBSERVER_TOKEN,
    FakeObserverHub,
    FakeUpstream,
    sse_response,
    tool_call_delta,
)


def _make_manager(root: Path, *, shared_memory: bool = True, web_enabled: bool = False,
                  mode: str = "container", agents: tuple[str, ...] = ("alice", "observer")) -> RunnerManager:
    run_dir = root / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    source_root = root / "repo"
    (source_root / "src" / "minecraft_harness").mkdir(parents=True, exist_ok=True)
    (source_root / "src" / "minecraft_harness" / "__init__.py").write_text("# fixture\n")
    pi_cli = (
        source_root / "pi_runtime" / "node_modules" / "@earendil-works" /
        "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    )
    pi_cli.parent.mkdir(parents=True, exist_ok=True)
    pi_cli.write_text("// fake pi cli\n")
    ext_dir = source_root / "pi_runtime" / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "minecraft-tools.js").write_text("// player ext\n")
    (ext_dir / "observer-tools.js").write_text("// observer ext\n")
    guard_so = source_root / "pi_runtime" / "prctl_guard.so"
    guard_so.write_bytes(b"\x7fELF")

    config = validate_config({
        "agents": {"count": 1, "ids": ["alice"]},
        "collaboration": {"shared_memory": shared_memory},
        "web": {"enabled": web_enabled},
        "observer": {"mode": "llm", "interval_s": 30, "max_reviews": 5},
        "runtime": {
            "mode": "fake",
            "runner_mode": mode,
            "runner_runtime": "pi",
            "runner_egress": "bridge",
            "pi_cli": str(pi_cli),
            "pi_context_window": 32000,
        },
        "model": {"kind": "chat_completions", "base_url": "http://127.0.0.1:9/v1", "model": "test-model"},
    })
    specs: dict[str, Any] = {}
    token_map: dict[str, dict[str, str]] = {}
    for agent in agents:
        role = "observer" if agent == "observer" else "player"
        token_map[f"tok-{agent}"] = {"agent_id": agent, "role": role}
        specs[agent] = {
            "schema_version": 1,
            "run_id": "align-test",
            "agent_id": agent,
            "role": role,
            "state_root": str(run_dir / "agents" / agent),
            "shell_enabled": True,
            "heartbeat_s": 10,
            "agent_config": {"agent_id": agent, "profile": "paper_aligned", "web": {"enabled": web_enabled}},
            "model": {"kind": "fake"},
            "pi_model": {"base_url": "http://127.0.0.1:9/v1", "model": "test-model"},
            "cli_environment": (
                {} if role == "observer"
                else {"MC_AGENT_ID": agent, "MC_AGENT_TOKEN": f"secret-{agent}"}
            ),
        }
    return RunnerManager(
        run_dir=run_dir,
        config=config,
        specs=specs,
        token_map=token_map,
        service_handler=lambda *_args: None,
        runner_env={},
        container_source_root=source_root,
    )


class UnifiedMemoryAndIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_shared_memory_true_mounts_rw_player_and_ro_observer(self):
        manager = _make_manager(self.root / "sm-true", shared_memory=True, mode="container")
        manager.freeze_source_snapshot()
        player_spec = manager._runner_spec("alice")
        obs_spec = manager._runner_spec("observer")
        self.assertTrue(player_spec["shared_memory"])
        self.assertEqual(player_spec["team_memory_root"], "/memory/team")
        self.assertFalse(player_spec["memory_tools_enabled"])
        self.assertTrue(obs_spec["shared_memory"])
        self.assertEqual(obs_spec["team_memory_root"], "/memory/team")
        self.assertTrue(obs_spec["team_memory_readonly"])
        self.assertTrue(obs_spec["shell_enabled"])
        self.assertEqual(obs_spec["cli_environment"], {})
        self.assertIsNone(obs_spec["broker_socket"])

        for agent in ("alice", "observer"):
            spec_path = manager.run_dir / "runners" / f"{agent}.json"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text("{}")
            state_dir = manager.run_dir / "agents" / agent
            state_dir.mkdir(parents=True, exist_ok=True)
            cmd = " ".join(manager._container_args(agent, spec_path, state_dir))
            team = manager._pi_host_team_memory()
            if agent == "alice":
                self.assertIn(f"src={team},dst=/memory/team ", cmd + " ")
                self.assertNotIn(f"src={team},dst=/memory/team,readonly", cmd)
            else:
                self.assertIn(f"src={team},dst=/memory/team,readonly", cmd)
                self.assertNotIn("/run/mc-broker", cmd)
                self.assertNotIn("MC_AGENT_TOKEN", cmd)

    def test_shared_memory_false_prevents_ablation_leak_in_mounts_and_symlinks(self):
        manager = _make_manager(self.root / "sm-false", shared_memory=False, mode="container")
        manager.freeze_source_snapshot()
        player_spec = manager._runner_spec("alice")
        obs_spec = manager._runner_spec("observer")
        self.assertFalse(player_spec["shared_memory"])
        self.assertIsNone(player_spec.get("team_memory_root"))
        self.assertFalse(obs_spec["shared_memory"])
        self.assertIsNone(obs_spec.get("team_memory_root"))

        for agent in ("alice", "observer"):
            spec_path = manager.run_dir / "runners" / f"{agent}.json"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text("{}")
            state_dir = manager.run_dir / "agents" / agent
            state_dir.mkdir(parents=True, exist_ok=True)
            cmd = " ".join(manager._container_args(agent, spec_path, state_dir))
            self.assertNotIn("dst=/memory/team", cmd)
        self.assertFalse((manager.run_dir / "memory" / "team").exists())

        # Symlink helper creates ~/memory/private + ~/memory/team when enabled,
        # and removes stale ~/memory/team symlink when shared_memory=False.
        home = self.root / "home"
        priv = self.root / "ws" / "memory" / "private"
        team = self.root / "shared-team"
        pi_runner._prepare_memory_home_links(home, priv, team, team_readonly=False)
        self.assertTrue((home / "memory" / "private").is_symlink())
        self.assertTrue((home / "memory" / "team").is_symlink())
        (home / "memory" / "team" / "world.md").write_text("base at 0,64,0\n", encoding="utf-8")
        self.assertEqual((team / "world.md").read_text(encoding="utf-8"), "base at 0,64,0\n")

        pi_runner._prepare_memory_home_links(home, priv, None, team_readonly=False)
        self.assertTrue((home / "memory" / "private").is_symlink())
        self.assertFalse((home / "memory" / "team").exists())
        self.assertFalse((home / "memory" / "team").is_symlink())

    async def test_servicehub_observer_web_gating_and_strict_boundaries(self):
        run_dir = self.root / "hub-web"
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        cfg_off = validate_config({"agents": {"count": 1, "ids": ["a"]}, "web": {"enabled": False}})
        budget = Budget(cfg_off["budgets"], recorder)
        vault = ArtifactVault(recorder, run_dir)
        hub_off = ServiceHub(recorder=recorder, budget=budget, memory=None,
                             gateway=None, workspaces={}, artifacts=vault, config=cfg_off)

        with self.assertRaises(PermissionError):
            await hub_off.handle("observer", "observer", "web.search", {"query": "test"})
        with self.assertRaises(PermissionError):
            await hub_off.handle("observer", "observer", "web.fetch", {"url": "https://example.com"})
        with self.assertRaises(PermissionError):
            await hub_off.handle("observer", "observer", "budget.admit_web", {})

        cfg_on = validate_config({"agents": {"count": 1, "ids": ["a"]}, "web": {"enabled": True}})
        hub_on = ServiceHub(recorder=recorder, budget=budget, memory=None,
                            gateway=None, workspaces={}, artifacts=vault, config=cfg_on)
        admitted = await hub_on.handle("observer", "observer", "budget.admit_web", {})
        self.assertTrue(admitted["admitted"])
        res = await hub_on.handle("observer", "observer", "web.search", {"query": "mineflayer"})
        self.assertIsInstance(res, dict)
        # Observer is STILL strictly blocked from memory.*, gateway.*, privileged
        # ledger kinds, and spoofing another actor_id on recorder.append.
        for method in ("memory.read", "memory.write", "gateway.execute", "gateway.submit"):
            with self.assertRaises(PermissionError):
                await hub_on.handle("observer", "observer", method, {})
        with self.assertRaises(PermissionError):
            await hub_on.handle("observer", "observer", "recorder.append", {
                "kind": "first_success_verified", "payload": {}, "kwargs": {"actor_id": "a"}})
        appended = await hub_on.handle("observer", "observer", "recorder.append", {
            "kind": "agent_turn", "payload": {}, "kwargs": {"actor_id": "a"}})
        self.assertEqual(appended["actor_id"], "observer")

    def test_bridges_gate_optional_tools_fail_closed(self):
        class FakeRpc:
            role = "observer"
            agent_id = "observer"
            def __init__(self):
                self.calls = []
            def call_sync(self, method, params):
                self.calls.append((method, params))
                return {"results": []}

        rpc = FakeRpc()
        obs_off = PiObserverBridge(rpc, web_enabled=False)
        status, body = obs_off.handle_tool("web_search", {"query": "dragon"})
        self.assertEqual(status, 404)
        self.assertFalse(body["ok"])

        obs_on = PiObserverBridge(rpc, web_enabled=True)
        status, body = obs_on.handle_tool("web_search", {"query": "dragon"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(rpc.calls[-1], ("web.search", {"query": "dragon"}))

        player_bridge = PiToolBridge(rpc, agent_id="p1", enabled_tools=())
        status, body = player_bridge.handle_tool("memory_read", {"scope": "private", "path": "a.md"})
        self.assertEqual(status, 404)
        status, body = player_bridge.handle_tool("web_search", {"query": "x"})
        self.assertEqual(status, 404)

    async def test_supervisor_skips_duplicate_workspace_containers_in_pi_mode(self):
        for runner_mode, expected_advertise in (
            ("container", "/run/mc-broker/socket"),
            ("process", None),
        ):
            with self.subTest(runner_mode=runner_mode):
                run_dir = self.root / f"sup-{runner_mode}"
                cfg = validate_config({
                    "agents": {"count": 1, "ids": ["alice"]},
                    "observer": {"mode": "llm"},
                    "runtime": {"mode": "fake", "runner_mode": runner_mode, "runner_runtime": "pi"},
                    "workspace": {"provision": True},
                })
                sup = Supervisor(cfg, run_dir)
                sup.gateway = types.SimpleNamespace(config={})

                class FakeProvisioner:
                    docs_called = False
                    provision_called = False
                    def _documentation(self):
                        self.docs_called = True
                        d = run_dir / "reference-docs"
                        d.mkdir(parents=True, exist_ok=True)
                        return d
                    async def provision(self, _agents):
                        self.provision_called = True
                        raise AssertionError("must not spawn duplicate mc-workspace containers in Pi mode")

                ws = FakeProvisioner()
                containers = await sup._provision_pi_workspaces(
                    ws, ["alice", "observer"], runner_mode=runner_mode)
                self.assertEqual(containers, {})
                self.assertFalse(ws.provision_called)
                self.assertTrue(ws.docs_called)
                self.assertTrue((run_dir / "workspaces" / "alice" / ".git" / "HEAD").is_file())
                self.assertTrue((run_dir / "workspaces" / "observer" / ".git" / "HEAD").is_file())
                self.assertTrue((run_dir / "broker").is_dir())
                self.assertEqual(sup.gateway.config["cli_broker_socket"],
                                 str(run_dir.resolve() / "broker" / "socket"))
                expected = expected_advertise or str(run_dir.resolve() / "broker" / "socket")
                self.assertEqual(sup.gateway.config["cli_broker_socket_advertise"], expected)


class ObserverBugFixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    async def test_observer_peek_updates_never_marks_seen_or_grants_artifacts(self):
        run_dir = self.root / "peek-run"
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        cfg = validate_config({"agents": {"count": 1, "ids": ["alice"]}})
        budget = Budget(cfg["budgets"], recorder)
        vault = ArtifactVault(recorder, run_dir)
        hub = ServiceHub(recorder=recorder, budget=budget, memory=None,
                         gateway=None, workspaces={}, artifacts=vault, config=cfg)

        art = await hub.handle("alice", "player", "recorder.put_artifact", {"text": "secret-execution-log"})
        ev1 = recorder.append("tool_result", {"tool": "bash", "result_ref": art}, actor_id="alice")
        ev2 = recorder.append("runtime_reset", {"reason": "bot disconnected"}, actor_id="supervisor")
        recorder.append("agent_turn", {"round": 1}, actor_id="observer")

        # Players cannot call observer.peek_updates.
        with self.assertRaises(PermissionError):
            await hub.handle("alice", "player", "observer.peek_updates", {"after": 0})

        peek = await hub.handle("observer", "observer", "observer.peek_updates", {"after": 0, "limit": 100})
        self.assertTrue(peek["important_pending"])
        self.assertIn("runtime_reset", peek["important_kinds"])
        self.assertEqual(peek["new_events_count"], 2)  # excludes observer's own event
        self.assertEqual(peek["scanned_seq"], 3)
        self.assertEqual(peek["latest_seq"], 3)

        # CRITICAL: peek_updates MUST NOT pre-mark events as seen or grant artifact ACLs!
        with self.assertRaises(PermissionError):
            await hub.handle("observer", "observer", "observer.report", {
                "findings": [{"status": "verified", "claim": "saw reset", "evidence_refs": [ev2["event_seq"]]}],
            })
        with self.assertRaises(PermissionError):
            await hub.handle("observer", "observer", "observer.evidence_read", {"hash": art["hash"]})

        # Once the Observer explicitly reads records via observer.records_read, BOTH succeed!
        page = await hub.handle("observer", "observer", "observer.records_read", {"after": 0, "limit": 50})
        self.assertEqual(len(page["events"]), 2)
        ev_body = await hub.handle("observer", "observer", "observer.evidence_read", {"hash": art["hash"]})
        self.assertIn("secret-execution-log", ev_body["content"])
        rep = await hub.handle("observer", "observer", "observer.report", {
            "findings": [{"status": "verified", "claim": "saw reset",
                          "evidence_refs": [ev1["event_seq"], art["hash"]]}],
        })
        self.assertEqual(rep["status"], "recorded")

    async def test_supervisor_infra_issue_sha256_refs_broken_tool_and_quota_ceiling(self):
        run_dir = self.root / "infra-run"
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
                self.healthy = True
                self.admission = asyncio.Event()
                self.admission.set()
                self.paused = False
            async def _request(self, method, path, *, agent_id):
                if not self.healthy:
                    raise RuntimeError("bot runtime dead")
                return {"ok": True}
            async def pause_sessions(self):
                self.paused = True

        sup.gateway = FakeGateway()
        art = sup.recorder.put_artifact("tool crash traceback")

        # 1. Unconfirmed broken_tool (healthy runtime, no ledger tool errors) -> reported only.
        res_unconfirmed = await sup._observer_infra_issue({
            "issue_id": "bt-unconfirmed", "kind": "broken_tool",
            "reason": "suspected tool issue", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_unconfirmed["status"], "reported")

        # 2. broken_tool confirmed by ledger tool error via SHA-256 artifact ref -> confirmed_alert.
        sup.recorder.append("tool_result", {"tool": "bash", "is_error": True}, actor_id="alice")
        res_ledger = await sup._observer_infra_issue({
            "issue_id": "bt-ledger", "kind": "broken_tool",
            "reason": "bash errors in ledger", "evidence_refs": [{"hash": art["hash"]}],
        })
        self.assertEqual(res_ledger["status"], "confirmed_alert")
        self.assertTrue(res_ledger["confirmed"])
        self.assertEqual(res_ledger["evidence_refs"], [art["hash"]])

        # 3. broken_tool confirmed by failing /health probe -> triggers RuntimeUnavailable recovery.
        sup.gateway.healthy = False
        res_probe = await sup._observer_infra_issue({
            "issue_id": "bt-probe", "kind": "broken_tool",
            "reason": "runtime unresponsive", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_probe["status"], "recovery_requested")
        self.assertIsInstance(sup.gateway.fault, RuntimeUnavailable)
        sup.gateway.healthy = True
        sup.gateway.fault = None

        # 4. quota_ceiling confirmed by >=90% budget pressure -> confirmed_alert.
        sup.budget.state["calls"] = 95
        res_pressure = await sup._observer_infra_issue({
            "issue_id": "qc-pressure", "kind": "quota_ceiling",
            "reason": "approaching budget ceiling", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_pressure["status"], "confirmed_alert")
        self.assertTrue(res_pressure["budget_pressure"])

        # 5. quota_ceiling confirmed by HTTP 429 model_error -> pauses model admission cleanly.
        sup.budget.state["calls"] = 10
        sup.recorder.append("model_error", {"status": 429, "error": "rate limit exceeded"}, actor_id="alice")
        res_429 = await sup._observer_infra_issue({
            "issue_id": "qc-429", "kind": "quota_ceiling",
            "reason": "upstream 429 quota ceiling", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_429["status"], "paused_for_quota")
        self.assertTrue(sup.paused)
        self.assertFalse(sup.budget.admission.is_set())
        self.assertTrue(sup.gateway.paused)

        # 6. quota_ceiling when budget is exhausted -> confirmed_budget_exhausted.
        sup.status = "running"
        sup.paused = False
        sup.budget.state["calls"] = 100
        res_exhausted = await sup._observer_infra_issue({
            "issue_id": "qc-exhausted", "kind": "quota_ceiling",
            "reason": "budget exhausted", "evidence_refs": [art["hash"]],
        })
        self.assertEqual(res_exhausted["status"], "confirmed_budget_exhausted")

        # Verify observer_infra_confirmed and operator_alert events were recorded.
        kinds = [e["kind"] for e in sup.recorder.all_events()]
        self.assertGreaterEqual(kinds.count("observer_infra_confirmed"), 5)
        self.assertGreaterEqual(kinds.count("operator_alert"), 5)

        # 7. Bogus SHA-256 digest is never accepted as valid_refs.
        bogus = "0" * 64
        res_bogus = await sup._observer_infra_issue({
            "issue_id": "qc-bogus", "kind": "quota_ceiling",
            "reason": "forged ref", "evidence_refs": [bogus],
        })
        self.assertEqual(res_bogus["status"], "reported")

    def test_observer_agent_accepts_raw_sha256_evidence_ref(self):
        run_dir = self.root / "obs-agent"
        recorder = Recorder(run_dir)
        self.addCleanup(recorder.close)
        cfg = validate_config({"agents": {"count": 1, "ids": ["a"]}})
        budget = Budget(cfg["budgets"], recorder)
        agent = ObserverAgent({}, run_dir, recorder, FakeModel(), budget)
        self.addCleanup(agent.close)
        ref = agent._artifact({"proof": "ok"})
        self.assertEqual(agent._validate_references([ref["hash"]]), [ref["hash"]])
        with self.assertRaises(PermissionError):
            agent._validate_references(["f" * 64])


class PromptConsistencyTests(unittest.TestCase):
    def test_player_prompt_conditions_web_shared_memory_reference_and_background_jobs(self):
        base_off = paper_player_prompt({
            "profile": "paper_aligned",
            "agent_id": "alice",
            "goal": "Defeat the dragon.",
            "peers": ["bob"],
            "web": {"enabled": False},
            "shared_memory": False,
            "reference_root": "/tmp/run/reference-docs",
        })
        self.assertNotIn("web search", base_off.lower())
        self.assertNotIn("shared by the team", base_off.lower())
        self.assertIn("/tmp/run/reference-docs", base_off)
        self.assertNotIn("in /reference.", base_off)

        base_on = paper_player_prompt({
            "profile": "paper_aligned",
            "agent_id": "alice",
            "goal": "Defeat the dragon.",
            "peers": ["bob"],
            "web": {"enabled": True},
            "shared_memory": True,
            "reference_root": "/reference",
        })
        self.assertIn("web search", base_on.lower())
        self.assertIn("shared by the team", base_on.lower())
        self.assertIn("in /reference.", base_on)

        # Pi player system prompt must not self-contradict "Keep working while background jobs run".
        spec = pi_runner.PiSpec(
            run_id="r", agent_id="alice", role="player",
            state_root=Path("/tmp/s"), workspace_root=Path("/tmp/w"),
            reference_root=Path("/tmp/run/reference-docs"),
            team_memory_root=Path("/tmp/run/memory/team"),
            broker_socket="/run/mc-broker/socket",
            pi_cli=Path("/tmp/cli.js"), pi_context_window=32000,
            pi_session_max_bytes=1_000_000, pi_session_rotation_limit=3,
            pi_artifact_max_bytes=1_000_000, heartbeat_s=10.0,
            shared_memory=True, web_enabled=False,
            memory_tools_enabled=False,
            agent_config={"agent_id": "alice", "profile": "paper_aligned", "goal": "Goal", "peers": ["bob"]},
            pi_model={"model": "m", "base_url": "http://127.0.0.1:9/v1"},
            cli_environment={"MC_AGENT_ID": "alice"},
        )
        full_prompt = pi_runner._system_prompt(spec)
        self.assertNotIn("long-lived background processes are not available", full_prompt.lower())
        self.assertNotIn("web search", full_prompt.lower())
        self.assertNotIn("memory_read", full_prompt)
        self.assertIn("~/memory/private", full_prompt)
        self.assertIn("~/memory/team", full_prompt)
        self.assertIn("/tmp/run/reference-docs", full_prompt)
        self.assertNotIn("leftover", full_prompt.lower())

    def test_observer_prompt_is_paper_faithful_and_contradiction_free(self):
        base = paper_observer_prompt({
            "profile": "paper_aligned",
            "agent_id": "observer",
            "web": {"enabled": False},
            "shared_memory": True,
        })
        self.assertNotIn("mc exec", base.lower())
        self.assertNotIn("keep working while background jobs run", base.lower())
        self.assertNotIn("web search", base.lower())
        self.assertIn("read-only access to the team's shared memory", base.lower())
        for harness_term in ("artifact", "evidence", "ledger", "supervisor", "observer_report", PROMPT_VERSION):
            self.assertNotIn(harness_term.lower(), base.lower())

        obs_spec = pi_observer_runner.PiObserverSpec(
            run_id="r", agent_id="observer", role="observer",
            state_root=Path("/tmp/s"), workspace_root=Path("/tmp/w"),
            reference_root=Path("/reference"), pi_cli=Path("/tmp/cli.js"),
            pi_context_window=32000, pi_session_max_bytes=1_000_000,
            pi_artifact_max_bytes=1_000_000, heartbeat_s=10.0,
            interval_s=30.0, max_reviews=10,
            agent_config={"agent_id": "observer", "profile": "paper_aligned"},
            pi_model={"model": "m", "base_url": "http://127.0.0.1:9/v1"},
            team_memory_root=Path("/memory/team"), shared_memory=True, web_enabled=True,
        )
        full_obs = pi_observer_runner._system_prompt(obs_spec)
        self.assertIn("read, write, edit, bash", full_obs)
        self.assertIn("~/memory/private", full_obs)
        self.assertIn("~/memory/team", full_obs)
        self.assertIn("web_search and web_fetch", full_obs)
        self.assertIn("no `mc` game client", full_obs)
        self.assertNotIn("no game client, shell, memory or web tools", full_obs)


@unittest.skipUnless(HAVE_PI_RUNTIME, "Node 22 and the Pi CLI runtime are required")
class RealPiAlignmentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from minecraft_harness.runner_rpc import RpcServer

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.upstream = FakeUpstream()
        self.upstream.start()
        self.addCleanup(self.upstream.stop)
        self.hub = FakeObserverHub()
        self.server = RpcServer(
            self.root / "control.sock",
            {
                OBSERVER_TOKEN: {"agent_id": "observer", "role": "observer"},
                "player-token": {"agent_id": "player1", "role": "player"},
            },
            self._dispatch_hub,
        )
        await self.server.start()
        self._processes: list[asyncio.subprocess.Process] = []
        self.web_search_calls: list[dict[str, Any]] = []
        self.records_return_cursor = 7

    async def asyncTearDown(self):
        for proc in self._processes:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        await self.server.close()

    async def _dispatch_hub(self, agent_id: str, role: str, method: str, params: dict[str, Any]) -> Any:
        if method == "runner.ready" and role == "player":
            self.hub.ready = dict(params)
            self.hub.ready_event.set()
            return {"accepted": True}
        if method == "web.search":
            self.web_search_calls.append({"agent_id": agent_id, "role": role, **params})
            return {"results": [{"title": "Mineflayer", "url": "https://example.test", "snippet": "ok"}]}
        if method == "budget.admit_web":
            return {"admitted": True}
        if method == "observer.records_read":
            with self.hub.lock:
                self.hub.records_calls.append(dict(params))
            return {
                "events": [{"event_seq": self.records_return_cursor, "kind": "runtime_reset",
                            "actor_id": "supervisor", "payload": {}}],
                "next_cursor": self.records_return_cursor,
                "latest_event_seq": self.records_return_cursor,
                "truncated": False,
            }
        return await self.hub.handle(agent_id, role, method, params)

    def _observer_spec(self, *, state_root: Path, team_memory: Path | None,
                       shared_memory: bool = True, web_enabled: bool = False,
                       interval_s: float = 0.2, max_reviews: int = 1,
                       pi_session_max_bytes: int = 5_000_000,
                       pi_session_rotation_limit: int = 3) -> Path:
        ws = self.root / "obs-workspace"
        ws.mkdir(parents=True, exist_ok=True)
        ref = self.root / "reference"
        ref.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": 1,
            "run_id": "pi-align-obs-run",
            "agent_id": "observer",
            "role": "observer",
            "runner_runtime": "pi",
            "state_root": str(state_root),
            "workspace_root": str(ws),
            "reference_root": str(ref),
            "shared_memory": shared_memory,
            "team_memory_root": str(team_memory) if (shared_memory and team_memory is not None) else None,
            "web_enabled": web_enabled,
            "pi_cli": str(PI_CLI),
            "pi_context_window": 64000,
            "heartbeat_s": 1,
            "pi_session_max_bytes": pi_session_max_bytes,
            "pi_session_rotation_limit": pi_session_rotation_limit,
            "pi_artifact_max_bytes": 5_000_000,
            "interval_s": interval_s,
            "max_reviews": max_reviews,
            "pi_model": {"base_url": self.upstream.base_url, "model": "fake-upstream", "timeout_s": 30},
            "agent_config": {
                "agent_id": "observer",
                "profile": "paper_aligned",
                "web": {"enabled": web_enabled},
                "max_turns": max_reviews,
                "max_model_failures": 5,
            },
            "model": {"kind": "fake"},
        }
        path = self.root / f"obs-spec-{len(list(self.root.glob('obs-spec-*.json')))}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    async def _spawn_observer(self, spec_path: Path, extra_env: dict[str, str] | None = None):
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(SOURCE_ROOT),
            "HARNESS_RUNNER_SOCKET": str(self.root / "control.sock"),
            "HARNESS_RUNNER_TOKEN": OBSERVER_TOKEN,
            "HARNESS_RUNNER_AGENT": "observer",
            "HARNESS_RUNNER_ROLE": "observer",
            "HARNESS_RUNNER_RUN_ID": "pi-align-obs-run",
            "HARNESS_RUNNER_SPEC": str(spec_path),
        }
        if extra_env:
            env.update(extra_env)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "minecraft_harness.pi_observer_runner",
            cwd=str(self.root), env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._processes.append(proc)
        return proc

    async def test_real_pi_observer_bash_memory_symlinks_web_and_missing_report_nudge_plus_cursor_resume(self):
        team_mem = self.root / "team-mem"
        team_mem.mkdir()
        (team_mem / "world.md").write_text("portal at 120,64,-80\n", encoding="utf-8")
        state_root = self.root / "obs-state"
        spec = self._observer_spec(
            state_root=state_root, team_memory=team_mem,
            shared_memory=True, web_enabled=True, max_reviews=1,
        )
        report_args = {
            "progress_summary": "Verified runtime reset after nudge.",
            "verified_events": [{"claim": "runtime reset occurred", "evidence_refs": [7]}],
            "infrastructure_findings": [],
            "findings": [{"status": "verified", "claim": "runtime reset occurred", "evidence_refs": [7]}],
        }
        # Turn 1: bash reads ~/memory/team/world.md and writes ~/memory/private/note.md,
        # calls web_search, calls records_read (returns next_cursor=7), then settles WITHOUT
        # calling observer_report -> runner MUST emit observer_review_missing_report and nudge once!
        self.upstream.set_script(
            sse_response(tool_call_delta("bash", json.dumps({
                "command": "cat ~/memory/team/world.md > ~/memory/private/seen.txt && echo ok",
            }), "c1"), finish_reason="tool_calls"),
            sse_response(tool_call_delta("web_search", json.dumps({"query": "dragon"}), "c2"),
                         finish_reason="tool_calls"),
            sse_response(tool_call_delta("records_read", json.dumps({"after": 0, "limit": 10}), "c3"),
                         finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "finished inspecting without reporting"}),
            # Nudge response calls observer_report:
            sse_response(tool_call_delta("observer_report", json.dumps(report_args), "c4"),
                         finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "report published after nudge"}),
        )
        proc = await self._spawn_observer(spec)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout, b"")

        # 1. Paper §2.1 Observer tool set includes read/write/edit/bash + 4 observer tools + web_search/web_fetch.
        bodies = self.upstream.request_bodies()
        tool_names = {t.get("function", {}).get("name") for t in (bodies[0].get("tools") or [])}
        self.assertEqual(tool_names, {
            "read", "write", "edit", "bash",
            "records_read", "evidence_read", "observer_report", "infra_issue",
            "web_search", "web_fetch",
        })
        # 2. ~/memory/team and ~/memory/private symlinks worked via bash!
        seen_file = self.root / "obs-workspace" / "memory" / "private" / "seen.txt"
        self.assertEqual(seen_file.read_text(encoding="utf-8"), "portal at 120,64,-80\n")
        # 3. Web search was routed for Observer when web_enabled=True.
        self.assertEqual(len(self.web_search_calls), 1)
        self.assertEqual(self.web_search_calls[0]["role"], "observer")
        # 4. Missing-report nudge fired once and report landed without incrementing reviews.
        self.assertIn("observer_review_missing_report", self.hub.kinds())
        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("reviews"), 1)
        self.assertEqual(result.get("reports"), 1)
        self.assertEqual(result.get("event_cursor"), 7)
        # 5. Cursor was persisted on disk; restart resumes peek_updates from cursor=7!
        cursor_doc = json.loads((state_root / "observer-cursor.json").read_text(encoding="utf-8"))
        self.assertEqual(cursor_doc["event_cursor"], 7)

        self.hub.ready_event = asyncio.Event()
        self.hub.finished_event = asyncio.Event()
        self.hub.peek_calls.clear()
        spec2 = self._observer_spec(
            state_root=state_root, team_memory=team_mem,
            shared_memory=True, web_enabled=True, interval_s=0.1, max_reviews=2,
        )
        self.upstream.set_script(
            sse_response(tool_call_delta("observer_report", json.dumps(report_args), "r1"),
                         finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "r1"}),
            sse_response(tool_call_delta("observer_report", json.dumps(report_args), "r2"),
                         finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "r2"}),
        )
        proc2 = await self._spawn_observer(spec2)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        await asyncio.wait_for(proc2.communicate(), 30)
        self.assertEqual(proc2.returncode, 0)
        self.assertTrue(self.hub.peek_calls)
        self.assertGreaterEqual(self.hub.peek_calls[0]["after"], 7)

    async def test_real_pi_observer_95_percent_auto_rotation(self):
        state_root = self.root / "obs-rot-state"
        spec = self._observer_spec(
            state_root=state_root, team_memory=None, shared_memory=False,
            web_enabled=False, interval_s=1.0, max_reviews=2,
            pi_session_max_bytes=4096, pi_session_rotation_limit=2,
        )
        report_args = {
            "progress_summary": "p" * 2000,
            "verified_events": [],
            "infrastructure_findings": [],
            "findings": [],
        }
        # Large first review inflates the Pi session JSONL beyond 95% of 4096 bytes.
        # During the 1.0s wait between review 1 and review 2, the 0.1s session guard
        # detects >= 95% while idle and performs an in-place new_session rotation!
        self.upstream.set_script(
            sse_response(tool_call_delta("observer_report", json.dumps(report_args), "rot1"),
                         finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "done " + ("x" * 1500)}),
            sse_response(tool_call_delta("observer_report", json.dumps({
                "progress_summary": "post-rotation review",
                "verified_events": [], "infrastructure_findings": [], "findings": [],
            }), "rot2"), finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "rotated review complete"}),
        )
        proc = await self._spawn_observer(spec, extra_env={"HARNESS_PI_SESSION_GUARD_S": "0.1"})
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout, b"")

        result = (self.hub.finished or {}).get("result") or {}
        self.assertEqual(result.get("status"), "turns_exhausted")
        self.assertGreaterEqual(result.get("session_rotations", 0), 1)
        rotated_events = self.hub.events_of("pi_session_rotated")
        self.assertTrue(any(
            ev["payload"].get("automatic") is True and ev["payload"].get("runtime") == "pi-observer"
            for ev in rotated_events
        ), rotated_events)
        archive_files = list((state_root / "pi-sessions-archive").rglob("*.jsonl"))
        self.assertTrue(archive_files)

    async def test_real_pi_player_default_hides_sqlite_memory_and_web_and_uses_home_memory_symlinks(self):
        state_root = self.root / "player-state"
        ws = self.root / "player-ws"
        ws.mkdir(parents=True, exist_ok=True)
        ref = self.root / "player-ref"
        ref.mkdir(parents=True, exist_ok=True)
        team_mem = self.root / "player-team-mem"
        team_mem.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": 1,
            "run_id": "pi-align-player-run",
            "agent_id": "player1",
            "role": "player",
            "runner_runtime": "pi",
            "state_root": str(state_root),
            "workspace_root": str(ws),
            "reference_root": str(ref),
            "shared_memory": True,
            "team_memory_root": str(team_mem),
            "web_enabled": False,
            "shell_enabled": True,
            "broker_socket": None,
            "cli_environment": {},
            "pi_cli": str(PI_CLI),
            "pi_context_window": 64000,
            "heartbeat_s": 1,
            "pi_model": {"base_url": self.upstream.base_url, "model": "fake-upstream", "timeout_s": 30},
            "agent_config": {
                "agent_id": "player1",
                "goal": "Write memory files via unified filesystem memory.",
                "peers": ["player2"],
                "profile": "paper_aligned",
                "web": {"enabled": False},
                "max_turns": 1,
            },
            "model": {"kind": "fake"},
        }
        spec_path = self.root / "player-spec.json"
        spec_path.write_text(json.dumps(doc), encoding="utf-8")
        os.chmod(spec_path, 0o600)

        self.hub.ready_event = asyncio.Event()
        self.hub.finished_event = asyncio.Event()
        # Allow player1 in FakeObserverHub ready check by bypassing role check for player in _dispatch_hub.
        self.upstream.set_script(
            sse_response(tool_call_delta("bash", json.dumps({
                "command": "printf 'stronghold 100,-200\\n' > ~/memory/team/world.md && "
                           "printf 'my plan\\n' > ~/memory/private/plan.md && echo ok",
            }), "p1"), finish_reason="tool_calls"),
            sse_response({"role": "assistant", "content": "wrote memory files"}),
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(SOURCE_ROOT),
            "HARNESS_RUNNER_SOCKET": str(self.root / "control.sock"),
            "HARNESS_RUNNER_TOKEN": "player-token",
            "HARNESS_RUNNER_AGENT": "player1",
            "HARNESS_RUNNER_ROLE": "player",
            "HARNESS_RUNNER_RUN_ID": "pi-align-player-run",
            "HARNESS_RUNNER_SPEC": str(spec_path),
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "minecraft_harness.pi_runner",
            cwd=str(self.root), env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._processes.append(proc)
        await asyncio.wait_for(self.hub.finished_event.wait(), 120)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
        self.assertEqual(stdout, b"")

        first = self.upstream.request_bodies()[0]
        tool_names = {t.get("function", {}).get("name") for t in (first.get("tools") or [])}
        self.assertEqual(tool_names, {"read", "write", "edit", "bash"})
        prompt = json.dumps(first.get("messages") or [], ensure_ascii=False)
        self.assertNotIn("web search", prompt.lower())
        self.assertNotIn("long-lived background processes are not available", prompt.lower())
        self.assertEqual((team_mem / "world.md").read_text(encoding="utf-8"), "stronghold 100,-200\n")
        self.assertEqual((ws / "memory" / "private" / "plan.md").read_text(encoding="utf-8"), "my plan\n")


if __name__ == "__main__":
    unittest.main()
