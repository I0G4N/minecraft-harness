"""Native Codex CLI (``codex app-server``) Observer runner.

Selected by the supervisor when ``runtime.runner_runtime=codex`` and
``observer.mode=llm``.  Runs the independent fifth Observer agent on
``codex app-server`` (e.g. ``gpt-6.1-terra`` / ``low``) with MCP access to
``records_read``, ``evidence_read``, ``observer_report``, and ``infra_issue``
(plus optional ``web_search``/``web_fetch``) via ``codex_mcp_server.py`` and
``PiObserverBridge`` — with zero game client, broker socket, or write access
to player workspaces or the ledger.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agents.prompts import observer_prompt, paper_observer_prompt
from .codex_runner import (
    CODEX_THREAD_TIMEOUT_S,
    DEFAULT_AUTO_COMPACT_TOKEN_LIMIT,
    CodexAppServerClient,
    CodexRunnerError,
    _codex_reasoning_effort,
    _load_spec_dict,
    _project_tool_item,
    _sha256_text,
    codex_child_env,
    prepare_codex_home,
)
from .pi_model_proxy import ArtifactBudget, PiModelProxy, budgeted_artifact_text
from .pi_observer_bridge import (
    OBSERVER_TOOL_NAMES,
    OBSERVER_WEB_TOOL_NAMES,
    PiObserverBridge,
)
from .pi_observer_runner import (
    MISSING_REPORT_NUDGE_PROMPT,
    _load_cursors,
    _save_cursors,
)
from .pi_runner import (
    BUDGET_POLL_SECONDS,
    ENV_RUNNER_RPC_TIMEOUT_S,
    MAX_TOOL_RESULT_ARTIFACT_BYTES,
    PI_ABORT_GRACE_SECONDS,
    READY_TIMEOUT_SECONDS,
    PiEnvironment,
    _absolute_path,
    _deliver_finished,
    _heartbeat_loop,
    _install_stop_signal_handlers,
    _prepare_memory_home_links,
    _write_private,
    _write_startup_error,
)
from .pi_security import (
    harden_process_credentials,
    install_zombie_reaper,
    make_pi_ipc_socket_path,
    read_stdin_secrets_envelope,
)
from .runner_rpc import RpcClient

CodexObserverError = CodexRunnerError

DEFAULT_INTERVAL_S = 600.0
DEFAULT_MAX_REVIEWS = 100_000
DEFAULT_MAX_REVIEW_TOOL_CALLS = 20


@dataclass(frozen=True)
class CodexObserverSpec:
    run_id: str
    agent_id: str
    role: str
    state_root: Path
    workspace_root: Path
    reference_root: Path
    codex_package_dir: Path
    codex_models_cache: Path
    codex_auto_compact_token_limit: int | None
    pi_artifact_max_bytes: int
    heartbeat_s: float
    interval_s: float
    max_reviews: int
    max_review_tool_calls: int
    fresh_session_per_review: bool
    agent_config: dict[str, Any]
    pi_model: dict[str, Any]
    team_memory_root: Path | None = None
    shared_memory: bool = False
    web_enabled: bool = False


def load_spec(environment: PiEnvironment) -> CodexObserverSpec:
    data = _load_spec_dict(environment)
    model = data.get("pi_model") or data.get("model")
    if not isinstance(model, dict) or not str(model.get("model") or "").strip():
        raise CodexObserverError("Codex observer spec missing model config")
    pkg_raw = data.get("codex_package_dir")
    cache_raw = data.get("codex_models_cache")
    if not isinstance(pkg_raw, str) or not pkg_raw.strip():
        raise CodexObserverError("Codex observer spec missing codex_package_dir")
    if not isinstance(cache_raw, str) or not cache_raw.strip():
        raise CodexObserverError("Codex observer spec missing codex_models_cache")
    obs_cfg = data.get("observer") if isinstance(data.get("observer"), dict) else {}
    raw_compact = model.get("codex_auto_compact_token_limit") or data.get("codex_auto_compact_token_limit")
    compact_limit = (
        int(raw_compact)
        if isinstance(raw_compact, int) and not isinstance(raw_compact, bool) and raw_compact >= 16384
        else DEFAULT_AUTO_COMPACT_TOKEN_LIMIT
    )
    team_raw = data.get("team_memory_root")
    interval_raw = data.get("interval_s", obs_cfg.get("interval_s", DEFAULT_INTERVAL_S))
    interval_s = max(0.5, float(interval_raw))
    max_reviews = int(data.get("max_reviews", obs_cfg.get("max_reviews", DEFAULT_MAX_REVIEWS)))
    max_tool_calls = int(data.get("max_review_tool_calls", obs_cfg.get("max_review_tool_calls", DEFAULT_MAX_REVIEW_TOOL_CALLS)))
    fresh = bool(data.get("fresh_session_per_review", obs_cfg.get("fresh_session_per_review", False)))
    return CodexObserverSpec(
        run_id=str(data.get("run_id") or environment.run_id or ""),
        agent_id=str(data.get("agent_id") or "observer"),
        role="observer",
        state_root=_absolute_path(str(data["state_root"]), "state_root"),
        workspace_root=_absolute_path(str(data["workspace_root"]), "workspace_root"),
        reference_root=_absolute_path(str(data["reference_root"]), "reference_root"),
        codex_package_dir=_absolute_path(pkg_raw, "codex_package_dir"),
        codex_models_cache=_absolute_path(cache_raw, "codex_models_cache"),
        codex_auto_compact_token_limit=compact_limit,
        pi_artifact_max_bytes=int(data.get("pi_artifact_max_bytes", 4_000_000_000)),
        heartbeat_s=max(0.5, float(data.get("heartbeat_s", 10.0))),
        interval_s=interval_s,
        max_reviews=max(1, max_reviews),
        max_review_tool_calls=max(1, max_tool_calls),
        fresh_session_per_review=fresh,
        agent_config=dict(data.get("agent_config") or {}),
        pi_model=dict(model),
        team_memory_root=_absolute_path(team_raw, "team_memory_root") if isinstance(team_raw, str) and team_raw.strip() else None,
        shared_memory=bool(data.get("shared_memory", False)),
        web_enabled=bool(data.get("web_enabled", False)),
    )


def _observer_tools_for_spec(spec: CodexObserverSpec) -> list[str]:
    tools = sorted(OBSERVER_TOOL_NAMES)
    if spec.web_enabled:
        tools.extend(sorted(OBSERVER_WEB_TOOL_NAMES))
    return tools


def _observer_system_prompt(spec: CodexObserverSpec) -> str:
    config = {
        **spec.agent_config,
        "web_enabled": spec.web_enabled,
        "shared_memory": spec.shared_memory,
    }
    base = (
        paper_observer_prompt(config)
        if config.get("profile") == "paper_aligned"
        else observer_prompt(config)
    )
    appendix = [
        "Runtime environment:",
        "- You are the independent Observer (`observer`). You have NO game client and NO write access to player workspaces.",
        f"- Your isolated workspace is {spec.workspace_root}; private notes live in ~/memory/private"
        + (" and read-only team memory is at ~/memory/team." if spec.shared_memory else "."),
        "- Ledger/reporting tools are exposed via MCP server `harness`: `records_read`, `evidence_read`, `observer_report`, and `infra_issue`"
        + (", plus `web_search` and `web_fetch`." if spec.web_enabled else "."),
        "- Always read `records_read(after=..., limit=100, view=\"digest\")` first (use `view=\"all\"` only for targeted drill-down around a specific `event_seq`).",
        "- Keep ~/memory/private/notes.md compact (overwrite in place with verified facts and latest cursor; never transcribe raw pages).",
        "- Publish ONE `observer_report` per review covering verified progress, verified events, and infrastructure findings, then stop immediately with no further tool calls.",
    ]
    return base.rstrip() + "\n\n" + "\n".join(appendix)


def _review_prompt(read_cursor: int, *, first: bool, fresh: bool, max_calls: int) -> str:
    prefix = (
        "Begin the review. " if first
        else ("Fresh review session. Check ~/memory/private/notes.md concisely if helpful. " if fresh else "A new review is due. ")
    )
    return (
        f"{prefix}Call `records_read(after={int(read_cursor)}, limit=100, view=\"digest\")` to inspect "
        "new high-signal experiment records since the last report (use `view=\"all\"` only for targeted drill-down). "
        f"Budget: at most {int(max_calls)} tool calls for this review. "
        "Verify player claims against evidence artifacts where needed, keep notes compact, publish ONE "
        "`observer_report`, and stop immediately with no further tool calls."
    )


@dataclass
class PreparedCodexObserver:
    environment: PiEnvironment
    spec: CodexObserverSpec
    client: RpcClient
    proxy: PiModelProxy
    bridge: PiObserverBridge
    artifact_budget: ArtifactBudget
    codex_home: Path
    home_dir: Path
    tmp_dir: Path
    cursor_path: Path
    log_path: Path
    system_prompt: str
    prompt_sha256: str
    tools_sha256: str
    proxy_key: str
    model_id: str
    effort: str
    ready_params: dict[str, Any]

    def append_event(self, kind: str, payload: dict[str, Any]) -> None:
        try:
            self.client.call_sync(
                "recorder.append",
                {"kind": kind, "payload": payload, "kwargs": {"actor_id": self.spec.agent_id}},
            )
        except Exception:
            pass

    def put_artifact_text(self, text: str, *, kind: str) -> dict[str, Any] | None:
        bounded = budgeted_artifact_text(self.artifact_budget, kind, text)
        try:
            result = self.client.call_sync("recorder.put_artifact", {"text": bounded})
            return result if isinstance(result, dict) else None
        except Exception:
            return None


def _prepare(
    environment: PiEnvironment,
    rpc_client: RpcClient,
) -> PreparedCodexObserver:
    spec = load_spec(environment)
    spec.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    spec.workspace_root.mkdir(parents=True, exist_ok=True)
    home_dir = spec.state_root / "home"
    tmp_dir = spec.state_root / "tmp"
    for d in (home_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    _prepare_memory_home_links(
        home_dir,
        spec.workspace_root / "memory" / "private",
        spec.team_memory_root if spec.shared_memory else None,
        team_readonly=True,
    )

    artifact_budget = ArtifactBudget(
        max_bytes=spec.pi_artifact_max_bytes,
        rpc_client=rpc_client,
        agent_id=spec.agent_id,
    )
    proxy_key = secrets.token_urlsafe(32)
    proxy = PiModelProxy(
        spec.pi_model,
        rpc_client,
        agent_id=spec.agent_id,
        role="observer",
        purpose="observer_review",
        socket_path=None,
        artifact_budget=artifact_budget,
        client_api_key=proxy_key,
        forwarder_token=environment.model_forwarder_token,
        runtime_label="codex-observer",
    )
    proxy_v1_url = proxy.start()
    proxy_base = proxy_v1_url.rsplit("/v1", 1)[0] + "/backend-api/codex"

    ipc_sock = make_pi_ipc_socket_path(spec.state_root, "obs")
    bridge = PiObserverBridge(
        rpc_client,
        agent_id=spec.agent_id,
        expected_agent_id=spec.agent_id,
        socket_path=ipc_sock,
        allowed_peer_pid=None,  # set to app.pid after spawn; MCP is a descendant
        allow_descendants=True,
        web_enabled=spec.web_enabled,
    )
    bridge.start()

    enabled_tools = _observer_tools_for_spec(spec)
    mcp_config_path = spec.state_root / "codex-mcp.json"
    _write_private(
        mcp_config_path,
        json.dumps({
            "role": "observer",
            "socket_path": str(ipc_sock),
            "token": bridge.token,
            "tools": enabled_tools,
        }),
        mode=0o600,
    )

    model_id = str(spec.pi_model["model"])
    effort = _codex_reasoning_effort(spec.pi_model, default="low")
    codex_home = prepare_codex_home(
        spec.state_root,
        models_cache_src=spec.codex_models_cache,
        model_id=model_id,
        effort=effort,
        proxy_base_url=proxy_base,
        auto_compact_token_limit=spec.codex_auto_compact_token_limit,
        mcp_config_path=mcp_config_path,
        python_executable=sys.executable,
    )

    system_prompt = _observer_system_prompt(spec)
    _write_private(spec.state_root / "system_prompt.txt", system_prompt, mode=0o600)
    prompt_sha256 = _sha256_text(system_prompt)
    tools_sha256 = _sha256_text(json.dumps({"tools": enabled_tools}, sort_keys=True))
    ready_params = {
        "agent_id": spec.agent_id,
        "role": "observer",
        "pid": os.getpid(),
        "prompt_sha256": prompt_sha256,
        "tools_sha256": tools_sha256,
        "runtime": "codex-observer",
        "interval_s": spec.interval_s,
        "max_reviews": spec.max_reviews,
    }
    return PreparedCodexObserver(
        environment=environment,
        spec=spec,
        client=rpc_client,
        proxy=proxy,
        bridge=bridge,
        artifact_budget=artifact_budget,
        codex_home=codex_home,
        home_dir=home_dir,
        tmp_dir=tmp_dir,
        cursor_path=spec.state_root / "observer_cursor.json",
        log_path=spec.state_root / "codex-observer-app-server.log",
        system_prompt=system_prompt,
        prompt_sha256=prompt_sha256,
        tools_sha256=tools_sha256,
        proxy_key=proxy_key,
        model_id=model_id,
        effort=effort,
        ready_params=ready_params,
    )


async def _run_prepared(
    prepared: PreparedCodexObserver,
    early_stop: threading.Event,
    real_stdout: Any,
) -> int:
    event_cursor, read_cursor = _load_cursors(prepared.cursor_path)
    state: dict[str, Any] = {
        "status": "running",
        "turns": 0,
        "rounds": 0,
        "reviews": 0,
        "reports": 0,
        "event_cursor": event_cursor,
        "read_cursor": read_cursor,
        "review_tool_calls": 0,
        "review_report_landed": False,
        "review_records_read_count": 0,
        "stop_requested": False,
        "budget_stopped": False,
        "signal_stopped": False,
    }
    stop_event = asyncio.Event()
    _install_stop_signal_handlers(stop_event, state)
    remove_zombie_reaper = install_zombie_reaper()
    if early_stop.is_set():
        remove_zombie_reaper()
        return 0
    try:
        await prepared.client.call(
            "runner.ready",
            prepared.ready_params,
            timeout_s=READY_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        remove_zombie_reaper()
        if stop_event.is_set() or early_stop.is_set():
            return 0
        raise CodexObserverError(f"runner.ready failed: {type(exc).__name__}") from None

    codex_bin = prepared.spec.codex_package_dir / "bin" / "codex"
    if not codex_bin.is_file():
        raise CodexObserverError(f"Codex binary missing: {codex_bin}")

    child_env = codex_child_env(
        codex_home=prepared.codex_home,
        home_dir=prepared.home_dir,
        tmp_dir=prepared.tmp_dir,
        codex_package_dir=prepared.spec.codex_package_dir,
        proxy_key=prepared.proxy_key,
    )

    turn_done_event = asyncio.Event()
    last_turn_result: dict[str, Any] = {}
    current_thread_id: str | None = None
    current_turn_id: str | None = None
    app_ref: dict[str, CodexAppServerClient | None] = {"app": None}

    def _interrupt_active() -> None:
        app = app_ref.get("app")
        if app is not None and current_thread_id and current_turn_id:
            asyncio.create_task(app.request(
                "turn/interrupt",
                {"threadId": current_thread_id, "turnId": current_turn_id},
                timeout_s=PI_ABORT_GRACE_SECONDS,
            ))

    def on_notification(method: str, params: dict[str, Any]) -> None:
        nonlocal current_turn_id
        if method == "item/started":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") in {
                "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall",
            }:
                tool_name, meta, _ = _project_tool_item(item)
                prepared.append_event("tool_intent", {
                    "runtime": "codex-observer",
                    "tool": tool_name,
                    "call_id": item.get("id"),
                    "meta": meta,
                })
        elif method == "item/completed":
            item = params.get("item")
            if not isinstance(item, dict):
                return
            itype = item.get("type")
            if itype == "contextCompaction":
                prepared.append_event("context_compacted", {
                    "runtime": "codex-observer",
                    "thread_id": params.get("threadId"),
                })
                return
            if itype not in {
                "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall",
            }:
                return
            state["review_tool_calls"] = int(state.get("review_tool_calls", 0)) + 1
            tool_name, meta, out_text = _project_tool_item(item)
            out_ref = (
                prepared.put_artifact_text(out_text[:MAX_TOOL_RESULT_ARTIFACT_BYTES], kind="tool_result")
                if out_text
                else None
            )
            is_error = bool(
                item.get("status") == "failed"
                or (itype == "commandExecution" and item.get("exitCode") not in (None, 0))
                or (itype == "mcpToolCall" and item.get("error") is not None)
            )
            prepared.append_event("tool_result", {
                "runtime": "codex-observer",
                "tool": tool_name,
                "call_id": item.get("id"),
                "is_error": is_error,
                "meta": meta,
                "result_ref": out_ref,
            })
            if itype == "mcpToolCall" and not is_error:
                if tool_name == "observer_report" or tool_name.endswith(".observer_report"):
                    state["review_report_landed"] = True
                    state["reports"] = int(state.get("reports", 0)) + 1
                elif tool_name == "records_read" or tool_name.endswith(".records_read"):
                    try:
                        res = item.get("result")
                        if isinstance(res, dict):
                            content = res.get("content") or []
                            if isinstance(content, list) and content and isinstance(content[0], dict):
                                txt = content[0].get("text")
                                if isinstance(txt, str):
                                    parsed = json.loads(txt)
                                    if isinstance(parsed, dict):
                                        if isinstance(parsed.get("next_cursor"), int):
                                            state["read_cursor"] = max(int(state["read_cursor"]), parsed["next_cursor"])
                                        if isinstance(parsed.get("latest_event_seq"), int):
                                            state["event_cursor"] = max(int(state["event_cursor"]), parsed["latest_event_seq"])
                                        ev_list = parsed.get("events")
                                        if isinstance(ev_list, list):
                                            state["review_records_read_count"] += len(ev_list)
                                        _save_cursors(prepared.cursor_path, int(state["event_cursor"]), int(state["read_cursor"]))
                    except Exception:
                        pass
            if state["review_tool_calls"] >= prepared.spec.max_review_tool_calls:
                _interrupt_active()
        elif method == "thread/compacted":
            prepared.append_event("context_compacted", {
                "runtime": "codex-observer",
                "thread_id": params.get("threadId"),
            })
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            last_turn_result.clear()
            last_turn_result.update(turn)
            tid_val = turn.get("id")
            if isinstance(tid_val, str) and tid_val:
                current_turn_id = tid_val
            turn_done_event.set()

    app = CodexAppServerClient(
        [str(codex_bin), "app-server"],
        cwd=prepared.spec.workspace_root,
        env=child_env,
        log_path=prepared.log_path,
        on_notification=on_notification,
    )
    app_ref["app"] = app

    heartbeat_task: asyncio.Task[None] | None = None
    budget_task: asyncio.Task[None] | None = None
    return_value: dict[str, Any] = {
        "agent_id": prepared.spec.agent_id,
        "status": "stopped",
        "turns": 0,
        "reviews": 0,
        "reports": 0,
        "runtime": "codex-observer",
    }

    async def _budget_watch() -> None:
        while True:
            await asyncio.sleep(BUDGET_POLL_SECONDS)
            try:
                stopped = await prepared.client.call("budget.stop_requested")
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
            if stopped:
                state["budget_stopped"] = True
                stop_event.set()
                return

    async def _start_thread() -> str:
        res = await app.request(
            "thread/start",
            {
                "model": prepared.model_id,
                "modelProvider": "harness",
                "cwd": str(prepared.spec.workspace_root),
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
                "developerInstructions": prepared.system_prompt,
            },
            timeout_s=CODEX_THREAD_TIMEOUT_S,
        )
        tid = (res.get("thread") or {}).get("id")
        if not isinstance(tid, str) or not tid:
            raise CodexObserverError("observer thread/start returned no thread id")
        return tid

    async def _run_turn(thread_id: str, prompt: str) -> str:
        nonlocal current_turn_id
        turn_done_event.clear()
        last_turn_result.clear()
        res = await app.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt}],
                "effort": prepared.effort,
            },
            timeout_s=CODEX_THREAD_TIMEOUT_S,
        )
        turn_obj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
        current_turn_id = turn_obj.get("id")
        stop_wait = asyncio.create_task(stop_event.wait())
        turn_wait = asyncio.create_task(turn_done_event.wait())
        _done, pending = await asyncio.wait(
            {stop_wait, turn_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if stop_event.is_set() and not turn_done_event.is_set():
            _interrupt_active()
            return "interrupted"
        state["turns"] = int(state.get("turns", 0)) + 1
        state["rounds"] = state["turns"]
        status = str(last_turn_result.get("status") or "completed")
        err = last_turn_result.get("error")
        prepared.append_event("agent_turn", {
            "runtime": "codex-observer",
            "turn": state["turns"],
            "thread_id": thread_id,
            "turn_id": current_turn_id,
            "status": status,
            "error": str(err)[:400] if err else None,
        })
        return status

    try:
        await app.start()
        state["pi_pid"] = app.pid
        prepared.bridge.set_allowed_peer_pid(app.pid)
        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(
                prepared.client,
                state,
                prepared.spec.heartbeat_s,
                artifact_budget=prepared.artifact_budget,
            ),
            name="codex-observer-heartbeat",
        )
        budget_task = asyncio.create_task(_budget_watch(), name="codex-observer-budget")

        current_thread_id = await _start_thread()
        prepared.append_event("agent_started", {
            "runtime": "codex-observer",
            "model": prepared.model_id,
            "reasoning_effort": prepared.effort,
            "thread_id": current_thread_id,
        })

        max_failures = int(prepared.spec.agent_config.get("max_model_failures") or 20)
        failures = 0

        while state["reviews"] < prepared.spec.max_reviews and not stop_event.is_set():
            if state["reviews"] > 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=prepared.spec.interval_s)
                    break
                except asyncio.TimeoutError:
                    pass
                # Skip idle review windows with no new events.
                try:
                    peek = await prepared.client.call(
                        "observer.peek_updates",
                        {"after": int(state["event_cursor"]), "limit": 1000},
                        timeout_s=30.0,
                    )
                    if isinstance(peek, dict) and type(peek.get("new_events_count")) is int:
                        if peek["new_events_count"] <= 0:
                            continue
                except Exception:
                    pass

                if prepared.spec.fresh_session_per_review:
                    current_thread_id = await _start_thread()
                    prepared.append_event("observer_review_session_reset", {
                        "runtime": "codex-observer",
                        "review": int(state["reviews"]) + 1,
                        "read_cursor": int(state["read_cursor"]),
                    })

            state["review_tool_calls"] = 0
            state["review_report_landed"] = False
            state["review_records_read_count"] = 0
            is_first = state["reviews"] == 0
            prompt = _review_prompt(
                int(state["read_cursor"]),
                first=is_first,
                fresh=prepared.spec.fresh_session_per_review and not is_first,
                max_calls=prepared.spec.max_review_tool_calls,
            )
            try:
                status = await _run_turn(current_thread_id, prompt)
            except Exception as exc:
                failures += 1
                if prepared.proxy.fatal_upstream_error or failures > max_failures:
                    return_value = {
                        "agent_id": prepared.spec.agent_id,
                        "status": "infra_failed",
                        "reason": "codex_observer_turn_error",
                        "error": type(exc).__name__,
                        "turns": state["turns"],
                        "reviews": state["reviews"],
                        "reports": state["reports"],
                        "runtime": "codex-observer",
                    }
                    break
                continue
            if stop_event.is_set() or status == "interrupted":
                break
            if status == "failed":
                failures += 1
                if prepared.proxy.fatal_upstream_error or failures > max_failures:
                    return_value = {
                        "agent_id": prepared.spec.agent_id,
                        "status": "model_failed",
                        "reason": "codex_observer_failed",
                        "turns": state["turns"],
                        "reviews": state["reviews"],
                        "reports": state["reports"],
                        "runtime": "codex-observer",
                    }
                    break
            else:
                failures = 0

            if (
                not state["review_report_landed"]
                and not stop_event.is_set()
                and state["review_records_read_count"] > 0
            ):
                prepared.append_event("observer_review_missing_report", {
                    "runtime": "codex-observer",
                    "review": int(state["reviews"]) + 1,
                    "through_cursor": int(state["event_cursor"]),
                })
                try:
                    await _run_turn(current_thread_id, MISSING_REPORT_NUDGE_PROMPT)
                except Exception:
                    pass
            state["reviews"] = int(state.get("reviews", 0)) + 1

        if stop_event.is_set():
            return_value["reason"] = "budget_stop" if state.get("budget_stopped") else "signal"
            return_value["turns"] = state["turns"]
            return_value["reviews"] = state["reviews"]
            return_value["reports"] = state["reports"]

        prepared.append_event("agent_stopped", {
            "runtime": "codex-observer",
            "status": return_value.get("status", "stopped"),
            "reason": return_value.get("reason", "completed"),
            "turns": state["turns"],
            "reviews": state["reviews"],
            "reports": state["reports"],
        })
        await _deliver_finished(
            prepared.client,
            return_value,
            real_stdout,
            runner_token=prepared.environment.token,
        )
        return 0
    finally:
        for task in (heartbeat_task, budget_task):
            if task is not None and not task.done():
                task.cancel()
        tasks = [t for t in (heartbeat_task, budget_task) if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await app.stop()
        remove_zombie_reaper()


def main(argv: list[str] | None = None) -> int:
    """Process entry point: ``python -m minecraft_harness.codex_observer_runner``."""
    _ = argv
    real_stdout = sys.__stdout__ if sys.__stdout__ is not None else sys.stdout
    rpc_client: RpcClient | None = None
    prepared: PreparedCodexObserver | None = None
    early_stop = threading.Event()

    def _early_signal(_signum: int, _frame: Any) -> None:
        early_stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _early_signal)
        except Exception:
            pass

    try:
        envelope = read_stdin_secrets_envelope(os.environ)
        environment = PiEnvironment.from_environment(os.environ, secrets_envelope=envelope)
        harden_process_credentials()
        timeout_s = float(os.environ.get(ENV_RUNNER_RPC_TIMEOUT_S, "120"))
        rpc_client = RpcClient(
            environment.socket_path,
            environment.token,
            environment.agent_id,
            environment.role,
            default_call_timeout_s=timeout_s,
        )
        prepared = _prepare(environment, rpc_client)
        return asyncio.run(_run_prepared(prepared, early_stop, real_stdout))
    except Exception as exc:
        _write_startup_error(exc)
        return 2
    finally:
        if prepared is not None:
            try:
                prepared.proxy.stop()
            except Exception:
                pass
            try:
                prepared.bridge.stop()
            except Exception:
                pass
        if rpc_client is not None:
            try:
                rpc_client.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
