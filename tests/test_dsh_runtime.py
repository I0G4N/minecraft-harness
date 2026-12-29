"""Unit tests for the hardened DeepSeek Harness (``dsh``) runner bridge."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

import yaml

from minecraft_harness import dashboard_data, dsh_observer_runner, dsh_runner
from minecraft_harness.config import load_config, validate_config
from minecraft_harness.dsh_runner import (
    DSH_DISABLED_PLUGINS,
    DshSdkClient,
    DshSpec,
    _DshCompactionTracker,
    apply_dsh_state_retention,
    dsh_child_env,
    dsh_patch_document,
    prepare_dsh_home,
)
from minecraft_harness.pi_model_proxy import ArtifactBudget
from minecraft_harness.pi_runner import PiEnvironment
from minecraft_harness.runners import RunnerControlError, RunnerManager, resolve_runner_egress


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "configs" / "paper" / "minecraft-paper-dsh-deepseek-v41-flash.yaml"


def _make_fake_dsh_tree(tmp_path: Path) -> tuple[Path, Path]:
    pkg_dir = tmp_path / "dsh-pkg"
    dsh_lib = pkg_dir / "node_modules" / "@deepseek-ai" / "dsh" / "lib"
    dsh_lib.mkdir(parents=True)
    (pkg_dir / "node_modules" / "@deepseek-ai" / "dsh" / "package.json").write_text(
        json.dumps({"name": "@deepseek-ai/dsh", "version": "0.4.0-rc.1"}),
        encoding="utf-8",
    )
    (dsh_lib / "bin.js").write_text("// fake dsh bin\n", encoding="utf-8")

    node_dir = tmp_path / "node24"
    node_bin_dir = node_dir / "bin"
    node_bin_dir.mkdir(parents=True)
    node_bin = node_bin_dir / "node"
    node_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(node_bin, 0o755)
    return pkg_dir, node_dir


class _FakeRpcClient:
    def __init__(self, *, stop_after_calls: int | None = None) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.artifacts: dict[str, str] = {}
        self.calls: list[tuple[str, Any]] = []
        self._stop_after = stop_after_calls
        self._budget_checks = 0
        self.lock = threading.Lock()

    def call_sync(self, method: str, params: Any = None, timeout_s: float = 30.0) -> Any:
        _ = timeout_s
        with self.lock:
            self.calls.append((method, params))
            if method == "recorder.append":
                self.events.append((params["kind"], dict(params["payload"])))
                return {"ok": True}
            if method == "recorder.put_artifact":
                text = params.get("text", "")
                digest = f"{len(self.artifacts):064x}"
                self.artifacts[digest] = text
                return {"sha256": digest, "bytes": len(text.encode("utf-8"))}
            if method == "budget.stop_requested":
                self._budget_checks += 1
                return self._stop_after is not None and self._budget_checks >= self._stop_after
            if method == "observer.peek_updates":
                return {"new_events_count": 3}
            return {"accepted": True}

    async def call(self, method: str, params: Any = None, timeout_s: float = 30.0) -> Any:
        return self.call_sync(method, params, timeout_s=timeout_s)


class _FakeProxy:
    def __init__(self) -> None:
        self.denials = 0
        self.fatal_upstream_error = False
        self.consecutive_upstream_errors = 0
        self.upstream_errors = 0
        self.last_upstream_status = None
        self.consecutive_proxy_errors = 0
        self.last_proxy_error = None


class _FakeBridge:
    def __init__(self) -> None:
        self.allowed_pid: int | None = None

    def set_allowed_peer_pid(self, pid: int | None) -> None:
        self.allowed_pid = pid


class DshRuntimeTests(unittest.TestCase):
    def test_dsh_config_validation_and_file_loads(self) -> None:
        cfg = load_config(CONFIG_PATH)
        self.assertEqual(cfg["runtime"]["runner_runtime"], "dsh")
        self.assertEqual(cfg["runtime"]["dsh_tool_mode"], "ptc")
        self.assertEqual(cfg["runtime"]["dsh_context_window"], 500000)
        self.assertEqual(cfg["runtime"]["dsh_auto_compact_token_limit"], 280000)
        self.assertEqual(cfg["model"]["kind"], "openai_responses")
        self.assertEqual(cfg["model"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(cfg["observer"]["model"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(resolve_runner_egress(cfg), "model_only")

        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
        bad_mode = json.loads(json.dumps(raw))
        bad_mode["runtime"]["dsh_tool_mode"] = "turbo"
        with self.assertRaisesRegex(ValueError, "dsh_tool_mode"):
            validate_config(bad_mode)

        bad_compact = json.loads(json.dumps(raw))
        bad_compact["runtime"]["dsh_auto_compact_token_limit"] = 500000
        with self.assertRaisesRegex(ValueError, "dsh_auto_compact_token_limit"):
            validate_config(bad_compact)

        obs_override = json.loads(json.dumps(raw))
        obs_override["observer"]["model"]["dsh_tool_mode"] = "standard"
        obs_override["observer"]["model"]["dsh_auto_compact_token_limit"] = 200000
        validated = validate_config(obs_override)
        self.assertEqual(validated["observer"]["model"]["dsh_tool_mode"], "standard")
        self.assertEqual(validated["observer"]["model"]["dsh_auto_compact_token_limit"], 200000)

    def test_dsh_patch_document_ptc_and_standard(self) -> None:
        self.assertEqual(len(DSH_DISABLED_PLUGINS), 54)
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ws = tmp_path / "ws"
            node_bin = tmp_path / "node24" / "bin" / "node"
            mcp_cfg = tmp_path / "dsh-mcp.json"

            ptc_patch = dsh_patch_document(
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="medium",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=ws,
                dsh_node_bin=node_bin,
                context_window=500000,
                auto_compact_token_limit=280000,
                tool_mode="ptc",
                mcp_config_path=mcp_cfg,
                python_executable="/usr/bin/python3.11",
            )
            by_id = {entry["id"]: entry for entry in ptc_patch}
            for plugin_id in DSH_DISABLED_PLUGINS:
                self.assertIs(by_id[plugin_id]["disabled"], True)
            self.assertIs(by_id["tool-registry-native"]["disabled"], True)
            self.assertIs(by_id["tool-registry-ptc"]["disabled"], False)
            self.assertEqual(by_id["ptc-runtime"]["config"]["launch"]["executable"], str(node_bin))
            self.assertEqual(by_id["bash-sandbox"]["config"]["timeoutMs"], 200000)
            self.assertEqual(by_id["ptc-runtime"]["config"]["timeoutMs"], 240000)
            self.assertLess(
                by_id["bash-sandbox"]["config"]["timeoutMs"],
                by_id["ptc-runtime"]["config"]["timeoutMs"],
            )
            self.assertEqual(by_id["compaction-basic"]["config"]["thresholdRatio"], 0.56)
            self.assertIs(by_id["system-prompt"]["config"]["includeHarnessIdentity"], True)
            self.assertEqual(by_id["sandbox-policy"]["config"]["mode"], "danger-full-access")
            self.assertEqual(by_id["approval"]["config"]["policy"], "never")
            self.assertEqual(by_id["tool-jobs"]["config"]["completionDelivery"], "wakeup")
            self.assertEqual(by_id["mcp-manager"]["config"]["servers"]["harness"]["transport"], "stdio")
            provider = by_id["llm-pi-ai"]["config"]["providers"]["harness"]
            self.assertEqual(provider["api"], "openai-responses")
            self.assertEqual(provider["apiKeyEnv"], "HARNESS_DSH_API_KEY")
            self.assertEqual(
                provider["retryPolicy"]["backoff"],
                {"initialDelayMs": 1000, "maxDelayMs": 10000},
            )
            self.assertNotIn("initialDelayMs", provider["retryPolicy"])
            self.assertNotIn("maxDelayMs", provider["retryPolicy"])
            self.assertNotIn("apiKey\"", json.dumps(ptc_patch))
            self.assertNotIn("api_key", json.dumps(ptc_patch))

            std_patch = dsh_patch_document(
                model_id="deepseek-v4.1-flash",
                model_kind="chat_completions",
                effort="low",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=ws,
                dsh_node_bin=node_bin,
                tool_mode="standard",
            )
            std_by_id = {entry["id"]: entry for entry in std_patch}
            self.assertIs(std_by_id["tool-registry-native"]["disabled"], False)
            self.assertIs(std_by_id["tool-registry-ptc"]["disabled"], True)
            self.assertEqual(
                std_by_id["llm-pi-ai"]["config"]["providers"]["harness"]["api"],
                "openai-completions",
            )

            dsh_home, patch_path = prepare_dsh_home(
                tmp_path / "state",
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="medium",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=ws,
                dsh_node_bin=node_bin,
                tool_mode="ptc",
                enable_compaction_memory_hook=True,
                private_memory_dir=tmp_path / "priv",
                team_memory_dir=tmp_path / "team",
                include_team_memory=True,
            )
            self.assertTrue(dsh_home.is_dir())
            self.assertTrue(patch_path.is_file())
            self.assertEqual(stat.S_IMODE(patch_path.stat().st_mode), 0o600)
            hook_path = dsh_home / "compaction-memory-hook.mjs"
            self.assertTrue(hook_path.is_file())
            self.assertEqual(stat.S_IMODE(hook_path.stat().st_mode), 0o600)
            written_patch = json.loads(patch_path.read_text(encoding="utf-8"))
            inserts = [entry for entry in written_patch if "insert" in entry]
            self.assertEqual(len(inserts), 1)
            hook_entry = inserts[0]["insert"][0]
            self.assertEqual(hook_entry["id"], "harness-compaction-memory")
            self.assertEqual(hook_entry["name"], hook_path.resolve().as_uri())
            self.assertEqual(hook_entry["config"]["includeTeam"], True)
            self.assertEqual(hook_entry["config"]["maxPinnedBytes"], 6 * 1024)

            std_home, std_patch_path = prepare_dsh_home(
                tmp_path / "std_state",
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="low",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=ws,
                dsh_node_bin=node_bin,
                tool_mode="standard",
            )
            self.assertFalse((std_home / "compaction-memory-hook.mjs").exists())
            std_written = json.loads(std_patch_path.read_text(encoding="utf-8"))
            self.assertFalse(any("insert" in entry for entry in std_written))

    def test_compaction_memory_hook_behavior_node24(self) -> None:
        node24 = Path.home() / ".nvm" / "versions" / "node" / "v24.24.0" / "bin" / "node"
        if not node24.is_file():
            self.skipTest("Node 24 not installed")
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            priv = tmp_path / "priv"
            team = tmp_path / "team"
            priv.mkdir()
            team.mkdir()
            (priv / "notes.md").write_text("private notes", encoding="utf-8")
            (priv / ".hidden").write_text("ignored", encoding="utf-8")
            (team / "PINNED.md").write_text("HEAD_SENTINEL\n" + ("X" * 8000) + "\nTAIL_SENTINEL", encoding="utf-8")
            (team / "other.md").write_text("other team doc", encoding="utf-8")

            dsh_home, _ = prepare_dsh_home(
                tmp_path / "state",
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="medium",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=tmp_path / "ws",
                dsh_node_bin=node24,
                enable_compaction_memory_hook=True,
                private_memory_dir=priv,
                team_memory_dir=team,
                include_team_memory=True,
            )
            hook_uri = (dsh_home / "compaction-memory-hook.mjs").resolve().as_uri()
            driver = f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
const mod = await import({json.dumps(hook_uri)});
const handlers = new Map();
const ctx = {{ on(ev, fn) {{ handlers.set(ev, fn); }} }};
mod.apply(ctx, {{ privateDir: {json.dumps(str(priv))}, teamDir: {json.dumps(str(team))}, includeTeam: true, maxPinnedBytes: 6144 }});
const onEvent = handlers.get("session/event");
const onPreStep = handlers.get("agent/pre-step");
const base = async () => ({{ kind: "enter", messages: [{{ role: "user", content: [] }}] }});
const agent = {{ session: {{ id: "s1" }} }};

// 1. Normal step: no injection.
let d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 1);

// 2. Errored compaction/end: no injection.
onEvent({{ id: "s1" }}, {{ type: "compaction/end", data: {{ compactionId: "c-err", error: "boom" }} }});
d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 1);

// 3. Successful compaction/end: injects snapshot with index, PINNED.md, truncation.
onEvent({{ id: "s1" }}, {{ type: "compaction/end", data: {{ compactionId: "c-ok" }} }});
d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 2);
const msg = d.messages[1];
assert.equal(msg.role, "user");
assert.equal(msg.source.kind, "harness-compaction-memory");
const text = msg.content[0].text;
assert.match(text, /^\\[Post-compaction memory snapshot\\]/);
assert.match(text, /Private memory index \\(~\\/memory\\/private\\): notes\\.md/);
assert.doesNotMatch(text, /\\.hidden/);
assert.match(text, /Team memory index \\(~\\/memory\\/team\\): PINNED\\.md, other\\.md/);
assert.match(text, /HEAD_SENTINEL/);
assert.match(text, /\\.\\.\\.\\[truncated\\]\\.\\.\\./);
assert.match(text, /TAIL_SENTINEL/);
assert.equal(Object.isFrozen(msg), true);

// 4. Subsequent step & duplicate compactionId: no duplicate injection.
d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 1);
onEvent({{ id: "s1" }}, {{ type: "compaction/end", data: {{ compactionId: "c-ok" }} }});
d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 1);

// 5. Fallback to newest top-level .md when PINNED.md removed.
fs.unlinkSync(path.join({json.dumps(str(team))}, "PINNED.md"));
const newer = path.join({json.dumps(str(team))}, "LATEST.md");
fs.writeFileSync(newer, "FALLBACK_LATEST_DOC", "utf8");
const now = new Date();
fs.utimesSync(newer, now, new Date(now.getTime() + 5000));
onEvent({{ id: "s1" }}, {{ type: "compaction/end", data: {{ compactionId: "c-fallback" }} }});
d = await onPreStep({{ agent }}, base);
assert.equal(d.messages.length, 2);
assert.match(d.messages[1].content[0].text, /Team memory \\(LATEST\\.md\\):\\nFALLBACK_LATEST_DOC/);
console.log("HOOK_NODE24_OK");
"""
            res = subprocess.run(
                [str(node24), "--input-type=module", "-e", driver],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertIn("HOOK_NODE24_OK", res.stdout)

    def test_dsh_child_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            env = dsh_child_env(
                dsh_home=tmp_path / "dsh",
                home_dir=tmp_path / "home",
                tmp_dir=tmp_path / "tmp",
                dsh_node_dir=tmp_path / "node24",
                proxy_key="proxy-secret-val",
                bin_dir=tmp_path / "bin",
                cli_environment={"MC_AGENT_ID": "player1", "IGNORED_FOO": "bar"},
                program_timeout_ms=60000,
            )
            self.assertEqual(env["DSH_HOME"], str(tmp_path / "dsh"))
            self.assertEqual(env["DSH_PERMISSION_MODE"], "danger-full-access")
            self.assertEqual(env["HARNESS_DSH_API_KEY"], "proxy-secret-val")
            self.assertEqual(env["MC_AGENT_ID"], "player1")
            self.assertEqual(env["MC_PROGRAM_TIMEOUT_MS"], "60000")
            self.assertNotIn("IGNORED_FOO", env)
            parts = env["PATH"].split(os.pathsep)
            self.assertEqual(parts[0], str(tmp_path / "bin"))
            self.assertEqual(parts[1], str(tmp_path / "node24" / "bin"))

    def test_dsh_compaction_tracker_and_state_retention(self) -> None:
        tracker = _DshCompactionTracker()
        tracker.begin_turn()
        self.assertIs(tracker.record_compaction_event("compaction/summary", {"compactionId": "c1"}), True)
        self.assertIs(tracker.record_compaction_event("compaction/end", {"compactionId": "c1"}), False)
        tracker.end_turn("completed")
        self.assertEqual(tracker.consecutive_compaction_turns, 1)
        self.assertEqual(tracker.consecutive_failed_compactions, 0)

        with tempfile.TemporaryDirectory() as td:
            dsh_home = Path(td) / "dsh"
            sessions = dsh_home / "sessions"
            sessions.mkdir(parents=True)
            active = sessions / "sess-active.jsonl"
            active.write_text("active" * 50, encoding="utf-8")
            for i in range(4):
                fp = sessions / f"sess-old-{i}.jsonl"
                fp.write_text("x" * 200, encoding="utf-8")
                old_ts = time.time() - 3600 - i * 10
                os.utime(fp, (old_ts, old_ts))

            events: list[tuple[str, dict[str, Any]]] = []
            res = apply_dsh_state_retention(
                dsh_home,
                max_bytes=1000,
                active_session_id="sess-active",
                keep_sessions=2,
                is_observer=True,
                min_age_s=600.0,
                event_fn=lambda k, p: events.append((k, p)),
            )
            self.assertTrue(active.exists())
            self.assertEqual(res["removed_entries"], 2)
            self.assertTrue(any(k == "dsh_state_retention" for k, _ in events))

    def test_dsh_sdk_client_protocol_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            script = tmp_path / "fake_dsh.py"
            script.write_text(
                """import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"serverInfo": {"name": "fake-dsh"}}}), flush=True)
    elif method == "session/prompt":
        print(json.dumps({"jsonrpc": "2.0", "id": 9001, "method": "approval/request", "params": {}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": 9002, "method": "user-question/ask", "params": {}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"messageId": "m1"}}), flush=True)
    elif method == "session/wait":
        print(json.dumps({"jsonrpc": "2.0", "method": "session.event", "params": {"sessionId": msg["params"]["sessionId"], "event": {"type": "turn/end", "data": {"reason": {"kind": "completed"}}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
    elif method == "shutdown":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
        sys.exit(0)
    elif "result" in msg:
        pass
""",
                encoding="utf-8",
            )
            seen: list[tuple[str, dict[str, Any]]] = []

            async def _run() -> None:
                client = DshSdkClient(
                    [sys.executable, str(script)],
                    cwd=tmp_path,
                    env=dict(os.environ),
                    log_path=tmp_path / "dsh.log",
                    on_notification=lambda m, p: seen.append((m, p)),
                )
                res = await client.start({"cwd": str(tmp_path), "provider": "harness", "model": "deepseek-v4.1-flash"})
                self.assertEqual(res["serverInfo"]["name"], "fake-dsh")
                await client.request("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "hi"}]})
                await client.request("session/wait", {"sessionId": "s1"}, timeout_s=5.0)
                await client.shutdown_and_stop(grace_s=2.0)
                self.assertTrue(client.is_closed)

            asyncio.run(_run())
            self.assertTrue(any(m == "session.event" for m, _ in seen))

    def test_dsh_player_runner_ptc_compaction_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pkg_dir, node_dir = _make_fake_dsh_tree(tmp_path)
            state_root = tmp_path / "state"
            ws_root = tmp_path / "ws"
            ref_root = tmp_path / "ref"
            team_root = tmp_path / "team"
            for d in (state_root, ws_root / "memory" / "private", ref_root, team_root):
                d.mkdir(parents=True)
            (team_root / "PINNED.md").write_text("BASE_COORDS: 10 64 20\n", encoding="utf-8")

            prompts_log = tmp_path / "prompts.jsonl"
            node_bin = node_dir / "bin" / "node"
            node_bin.write_text(
                f"""#!{sys.executable}
import json, sys
from pathlib import Path
prompts_path = Path({str(prompts_log)!r})
turn = 0
resumed_ids = []
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"serverInfo": {{"name": "fake-dsh"}}}}}}), flush=True)
    elif method == "session/resume":
        resumed_ids.append(msg["params"]["sessionId"])
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}), flush=True)
    elif method == "session/prompt":
        turn += 1
        with prompts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"turn": turn, "resumed": resumed_ids, "text": msg["params"]["contentBlocks"][0]["text"]}}) + "\\n")
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"messageId": f"m{{turn}}"}}}}), flush=True)
    elif method == "session/wait":
        sid = msg["params"]["sessionId"]
        if turn == 1:
            for ev in [
                {{"type": "tool/call", "data": {{"callId": "c1", "name": "run_code", "arguments": json.dumps({{"description": "test", "code": "await tools.bash({{command: 'echo hi'}})"}})}}}},
                {{"type": "tool/ptc-dispatch", "data": {{"rootCallId": "c1", "subCallId": "c1:ptc:1", "name": "bash", "arguments": {{"command": "echo hi"}}, "isError": False, "content": [{{"type": "text", "text": "hi\\n"}}]}}}},
                {{"type": "tool/result", "data": {{"message": {{"toolCallId": "c1", "isError": False, "content": [{{"type": "text", "text": "ok"}}]}}}}}},
                {{"type": "compaction/summary", "data": {{"compactionId": "cmp-1"}}}},
                {{"type": "compaction/end", "data": {{"compactionId": "cmp-1"}}}},
                {{"type": "turn/end", "data": {{"reason": {{"kind": "completed"}}}}}},
            ]:
                print(json.dumps({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": sid, "event": ev}}}}), flush=True)
        else:
            print(json.dumps({{"jsonrpc": "2.0", "method": "session.event", "params": {{"sessionId": sid, "event": {{"type": "turn/end", "data": {{"reason": {{"kind": "completed"}}}}}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}), flush=True)
    elif method == "shutdown":
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{}}}}), flush=True)
        break
""",
                encoding="utf-8",
            )
            os.chmod(node_bin, 0o755)
            (state_root / "dsh-session-id.txt").write_text("saved-player1-session\n", encoding="utf-8")
            dsh_home, patch_path = prepare_dsh_home(
                state_root,
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="medium",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="SYS",
                workspace_root=ws_root,
                dsh_node_bin=node_bin,
                tool_mode="ptc",
            )
            rpc = _FakeRpcClient()
            spec = DshSpec(
                run_id="r1",
                agent_id="player1",
                role="player",
                state_root=state_root,
                workspace_root=ws_root,
                reference_root=ref_root,
                dsh_package_dir=pkg_dir,
                dsh_node_dir=node_dir,
                dsh_context_window=500000,
                dsh_auto_compact_token_limit=280000,
                dsh_tool_mode="ptc",
                pi_artifact_max_bytes=10_000_000,
                heartbeat_s=5.0,
                agent_config={"max_turns": 2, "profile": "paper_aligned"},
                pi_model={"kind": "openai_responses", "model": "deepseek-v4.1-flash"},
                team_memory_root=team_root,
                shared_memory=True,
            )
            env = PiEnvironment(
                socket_path=tmp_path / "control.sock",
                token="tok" * 10,
                agent_id="player1",
                role="player",
                spec_path=tmp_path / "spec.json",
                run_id="r1",
                cli_secrets={},
                model_forwarder_token=None,
            )
            prepared = dsh_runner.PreparedDshRunner(
                environment=env,
                spec=spec,
                client=rpc,  # type: ignore[arg-type]
                proxy=_FakeProxy(),  # type: ignore[arg-type]
                bridge=_FakeBridge(),  # type: ignore[arg-type]
                artifact_budget=ArtifactBudget(max_bytes=10_000_000),
                dsh_home=dsh_home,
                patch_path=patch_path,
                home_dir=state_root / "home",
                tmp_dir=state_root / "tmp",
                bin_dir=state_root / "bin",
                session_id_path=state_root / "dsh-session-id.txt",
                log_path=state_root / "dsh-sdk.log",
                system_prompt="SYS",
                prompt_sha256="a" * 64,
                tools_sha256="b" * 64,
                proxy_key="k",
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="medium",
                max_output_tokens=1024,
                cli_env_merged={},
                ready_params={"agent_id": "player1", "role": "player", "prompt_sha256": "a" * 64, "tools_sha256": "b" * 64},
            )
            for d in (prepared.home_dir, prepared.tmp_dir, prepared.bin_dir):
                d.mkdir(parents=True, exist_ok=True)
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                rc = asyncio.run(dsh_runner._run_prepared(prepared, threading.Event(), devnull))
            self.assertEqual(rc, 0)

            prompts = [json.loads(line) for line in prompts_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(prompts), 2)
            self.assertEqual(prompts[0]["resumed"], ["saved-player1-session"])
            self.assertIn("BASE_COORDS: 10 64 20", prompts[0]["text"])
            # Mid-turn compaction snapshot re-injection is handled by compaction-memory-hook.mjs;
            # the outer turn loop must not duplicate it in the next turn prompt.
            self.assertNotIn("BASE_COORDS: 10 64 20", prompts[1]["text"])

            kinds = [k for k, _ in rpc.events]
            self.assertEqual(kinds.count("context_compacted"), 1)
            self.assertTrue(any(k == "tool_intent" and p.get("tool") == "bash" for k, p in rpc.events))
            self.assertTrue(any(k == "tool_result" and p.get("tool") == "bash" for k, p in rpc.events))
            self.assertTrue(any(k == "agent_stopped" for k, _ in rpc.events))

    def test_dsh_observer_cursor_cap_and_fresh_teardown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pkg_dir, node_dir = _make_fake_dsh_tree(tmp_path)
            state_root = tmp_path / "state"
            ws_root = tmp_path / "ws"
            ref_root = tmp_path / "ref"
            for d in (state_root, ws_root / "memory" / "private", ref_root):
                d.mkdir(parents=True)

            pid_log = tmp_path / "pids.txt"
            node_bin = node_dir / "bin" / "node"
            node_bin.write_text(
                (
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    f"with Path({str(pid_log)!r}).open('a', encoding='utf-8') as fh:\n"
                    "    fh.write(str(os.getpid()) + '\\n')\n"
                    "for line in sys.stdin:\n"
                    "    line = line.strip()\n"
                    "    if not line: continue\n"
                    "    msg = json.loads(line)\n"
                    "    mid = msg.get('id')\n"
                    "    method = msg.get('method')\n"
                    "    if method == 'initialize':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'serverInfo': {'name': 'fake-dsh'}}}), flush=True)\n"
                    "    elif method == 'session/prompt':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'messageId': 'm1'}}), flush=True)\n"
                    "    elif method == 'session/wait':\n"
                    "        sid = msg['params']['sessionId']\n"
                    "        evs = [\n"
                    "            {'type': 'tool/call', 'data': {'callId': 'c1', 'name': 'mcp__harness__records_read', 'arguments': '{}'}},\n"
                    "            {'type': 'tool/result', 'data': {'message': {'toolCallId': 'c1', 'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'next_cursor': 123, 'events': [{'event_seq': 123}]})}]}}},\n"
                    "            {'type': 'tool/call', 'data': {'callId': 'c2', 'name': 'mcp__harness__observer_report', 'arguments': '{}'}},\n"
                    "            {'type': 'tool/result', 'data': {'message': {'toolCallId': 'c2', 'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'ok': True})}]}}},\n"
                    "            {'type': 'turn/end', 'data': {'reason': {'kind': 'completed'}}},\n"
                    "        ]\n"
                    "        for ev in evs:\n"
                    "            print(json.dumps({'jsonrpc': '2.0', 'method': 'session.event', 'params': {'sessionId': sid, 'event': ev}}), flush=True)\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "    elif method == 'shutdown':\n"
                    "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
                    "        break\n"
                ),
                encoding="utf-8",
            )
            os.chmod(node_bin, 0o755)
            dsh_home, patch_path = prepare_dsh_home(
                state_root,
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="low",
                proxy_base_url="http://127.0.0.1:41234/v1",
                system_prompt="OBS",
                workspace_root=ws_root,
                dsh_node_bin=node_bin,
                tool_mode="standard",
            )
            rpc = _FakeRpcClient()
            spec = dsh_observer_runner.DshObserverSpec(
                run_id="r1",
                agent_id="observer",
                role="observer",
                state_root=state_root,
                workspace_root=ws_root,
                reference_root=ref_root,
                dsh_package_dir=pkg_dir,
                dsh_node_dir=node_dir,
                dsh_context_window=500000,
                dsh_auto_compact_token_limit=280000,
                dsh_tool_mode="standard",
                pi_artifact_max_bytes=10_000_000,
                heartbeat_s=5.0,
                interval_s=0.5,
                max_reviews=2,
                max_review_tool_calls=20,
                fresh_session_per_review=True,
                agent_config={"profile": "paper_aligned"},
                pi_model={"kind": "openai_responses", "model": "deepseek-v4.1-flash"},
            )
            env = PiEnvironment(
                socket_path=tmp_path / "control.sock",
                token="tok" * 10,
                agent_id="observer",
                role="observer",
                spec_path=tmp_path / "obs-spec.json",
                run_id="r1",
                cli_secrets={},
                model_forwarder_token=None,
            )
            prepared = dsh_observer_runner.PreparedDshObserver(
                environment=env,
                spec=spec,
                client=rpc,  # type: ignore[arg-type]
                proxy=_FakeProxy(),  # type: ignore[arg-type]
                bridge=_FakeBridge(),  # type: ignore[arg-type]
                artifact_budget=ArtifactBudget(max_bytes=10_000_000),
                dsh_home=dsh_home,
                patch_path=patch_path,
                home_dir=state_root / "home",
                tmp_dir=state_root / "tmp",
                cursor_path=state_root / "observer-cursor.json",
                log_path=state_root / "obs.log",
                system_prompt="OBS",
                prompt_sha256="a" * 64,
                tools_sha256="b" * 64,
                proxy_key="k",
                model_id="deepseek-v4.1-flash",
                model_kind="openai_responses",
                effort="low",
                max_output_tokens=1024,
                ready_params={"agent_id": "observer", "role": "observer", "prompt_sha256": "a" * 64, "tools_sha256": "b" * 64},
            )
            for d in (prepared.home_dir, prepared.tmp_dir):
                d.mkdir(parents=True, exist_ok=True)
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                rc = asyncio.run(dsh_observer_runner._run_prepared(prepared, threading.Event(), devnull))
            self.assertEqual(rc, 0)

            cursor = json.loads((state_root / "observer-cursor.json").read_text(encoding="utf-8"))
            self.assertEqual(cursor["read_cursor"], 123)
            self.assertEqual(cursor["event_cursor"], 123)
            pids = [int(x) for x in pid_log.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(pids), 2)
            self.assertNotEqual(pids[0], pids[1])
            self.assertTrue(any(k == "observer_review_session_reset" for k, _ in rpc.events))

    def test_runner_manager_dsh_container_args_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            pkg_dir, node_dir = _make_fake_dsh_tree(tmp_path)
            run_dir = tmp_path / "run"
            run_dir.mkdir()
            src_root = tmp_path / "src_root"
            pkg_src = src_root / "src" / "minecraft_harness"
            pkg_src.mkdir(parents=True)
            (pkg_src / "__init__.py").write_text("", encoding="utf-8")
            fwd_dir = tmp_path / "fwd"
            fwd_dir.mkdir()
            fwd_sock = fwd_dir / "socket"

            cfg = {
                "runtime": {
                    "runner_mode": "container",
                    "runner_runtime": "dsh",
                    "runner_egress": "model_only",
                    "container_runtime": "podman",
                    "dsh_package_dir": str(pkg_dir),
                    "dsh_node_dir": str(node_dir),
                    "dsh_context_window": 500000,
                    "dsh_auto_compact_token_limit": 280000,
                    "dsh_tool_mode": "ptc",
                    "runner_container_image": "minecraft-harness-workspace:local",
                    "runner_container_python": "/usr/bin/python3.11",
                    "runner_container_shared_dir": str(tmp_path),
                    "runner_container_memory_mb": 2048,
                    "runner_container_cpus": 1.0,
                    "runner_container_read_only": True,
                },
                "collaboration": {"shared_memory": True, "shared_memory_hints": True},
                "web": {"enabled": False},
                "model": {"kind": "openai_responses", "model": "deepseek-v4.1-flash", "base_url": "https://api.example/v1"},
                "storage": {},
                "supervision": {},
                "observer": {"mode": "llm", "interval_s": 600},
            }
            specs = {
                "player1": {"role": "player", "cli_environment": {"MC_AGENT_ID": "player1", "MC_RUNTIME_SOCKET": "/tmp/x"}},
                "observer": {"role": "observer", "cli_environment": {}, "observer": {"interval_s": 600}},
            }
            tokens = {"tok1": {"agent_id": "player1", "role": "player"}, "tok2": {"agent_id": "observer", "role": "observer"}}

            async def _noop(*args: Any) -> dict[str, Any]:
                return {}

            mgr = RunnerManager(
                run_dir=run_dir,
                config=cfg,
                specs=specs,
                token_map=tokens,
                service_handler=_noop,
                runner_env={},
                container_source_root=src_root,
                model_forwarder_socket=str(fwd_sock),
                model_forwarder_token="f" * 32,
            )
            info = mgr.freeze_source_snapshot()
            self.assertTrue(info["dsh_bin_sha256"])
            self.assertTrue(info["dsh_node_sha256"])

            spec_path = tmp_path / "player1.json"
            spec_path.write_text("{}", encoding="utf-8")
            args = mgr._container_args("player1", spec_path, run_dir / "agents" / "player1")
            joined = " ".join(args)
            self.assertIn(f"src={pkg_dir},dst=/opt/dsh,readonly", joined)
            self.assertIn(f"src={node_dir},dst=/opt/dsh-node,readonly", joined)
            self.assertIn("--network none", joined)
            self.assertIn("--pids-limit 512", joined)
            self.assertIn("minecraft_harness.dsh_runner", args)

            obs_args = mgr._container_args("observer", spec_path, run_dir / "agents" / "observer")
            self.assertIn("minecraft_harness.dsh_observer_runner", obs_args)
            self.assertNotIn("/run/mc-broker", " ".join(obs_args))

            (pkg_dir / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js").write_text("// tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(RunnerControlError, "Pinned DSH entry changed"):
                mgr._verify_source_snapshot()

    def test_dashboard_compaction_trigger_for_dsh(self) -> None:
        manifest = {
            "runner_runtime": "dsh",
            "config": {
                "runtime": {"runner_runtime": "dsh", "dsh_auto_compact_token_limit": 280000},
                "model": {"model": "deepseek-v4.1-flash"},
            },
        }
        rt, model_name, trigger = dashboard_data._compaction_trigger_from_manifest(manifest)
        self.assertEqual((rt, model_name, trigger), ("dsh", "deepseek-v4.1-flash", 280000))


if __name__ == "__main__":
    unittest.main()
