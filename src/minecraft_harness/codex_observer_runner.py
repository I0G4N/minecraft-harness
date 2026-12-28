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
    CODEX_STATE_GUARD_INTERVAL_S,
    CODEX_THREAD_RESUME_TIMEOUT_S,
    CODEX_THREAD_TIMEOUT_S,
    DEFAULT_AUTO_COMPACT_TOKEN_LIMIT,
    DEFAULT_CODEX_RESTART_LIMIT,
    DEFAULT_CODEX_STATE_MAX_BYTES,
    CodexAppServerClient,
    CodexRunnerError,
    _CompactionTracker,
    _codex_reasoning_effort,
    _extract_program_timeout_ms,
    _is_tool_item_error,
    _load_spec_dict,
    _project_tool_item,
    _sha256_text,
    apply_codex_state_retention,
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
    PI_OBSERVER_NUDGE_TOOL_LIMIT,
    PI_OBSERVER_POST_REPORT_TOOL_LIMIT,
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
    pi_session_max_bytes: int = DEFAULT_CODEX_STATE_MAX_BYTES
    pi_session_rotation_limit: int = 3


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
        pi_session_max_bytes=max(1024, int(data.get("pi_session_max_bytes", DEFAULT_CODEX_STATE_MAX_BYTES))),
        pi_session_rotation_limit=max(0, int(data.get("pi_session_rotation_limit", 3))),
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

    def _record_budget_event(payload: dict[str, Any]) -> None:
        event_kind = str(payload.get("event", "pi_artifact_retention"))
        body = {key: value for key, value in payload.items() if key != "event"}
        try:
            rpc_client.call_sync(
                "recorder.append",
                {
                    "kind": event_kind,
                    "payload": {"runtime": "codex-observer", **body},
                    "kwargs": {"actor_id": spec.agent_id},
                },
            )
        except Exception:
            pass

    artifact_budget = ArtifactBudget(
        max_bytes=spec.pi_artifact_max_bytes,
        event=_record_budget_event,
        state_path=spec.state_root / "pi-artifact-budget.json",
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
    proxy_base = (
        proxy_v1_url
        if str(spec.pi_model.get("kind") or "") == "openai_responses"
        else proxy_v1_url.rsplit("/v1", 1)[0] + "/backend-api/codex"
    )

    ipc_sock = make_pi_ipc_socket_path("obs", fallback_dir=spec.state_root)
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
        strip_persistent_instructions=True,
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
        cursor_path=spec.state_root / "observer-cursor.json",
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
    cursor_load_path = prepared.cursor_path
    legacy_cursor_path = prepared.spec.state_root / "observer_cursor.json"
    if not cursor_load_path.exists() and legacy_cursor_path.exists():
        cursor_load_path = legacy_cursor_path
    event_cursor, read_cursor = _load_cursors(cursor_load_path)
    state: dict[str, Any] = {
        "status": "running",
        "turns": 0,
        "rounds": 0,
        "reviews": 0,
        "reports": 0,
        "event_cursor": event_cursor,
        "read_cursor": read_cursor,
        "pending_new_events": 0,
        "review_tool_calls": 0,
        "post_report_tool_calls": 0,
        "review_report_landed": False,
        "review_records_read_count": 0,
        "review_cap_aborted": False,
        "nudged_this_review": False,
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
    compaction = _CompactionTracker()
    alerted_state_thresholds: set[float] = set()
    next_state_guard = time.monotonic() + CODEX_STATE_GUARD_INTERVAL_S
    app_ref: dict[str, CodexAppServerClient | None] = {"app": None}

    def _interrupt_active() -> None:
        app_obj = app_ref.get("app")
        if app_obj is not None and not app_obj.is_closed and current_thread_id and current_turn_id:
            app_obj._track_task(
                app_obj.request(
                    "turn/interrupt",
                    {"threadId": current_thread_id, "turnId": current_turn_id},
                    timeout_s=PI_ABORT_GRACE_SECONDS,
                ),
                name="codex-observer-interrupt",
            )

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
                if compaction.record_item_compaction(item):
                    prepared.append_event("context_compacted", {
                        "runtime": "codex-observer",
                        "item_id": item.get("id"),
                        "thread_id": params.get("threadId"),
                        "status": item.get("status"),
                    })
                return
            if itype not in {
                "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall",
            }:
                return
            already_reported = bool(state.get("review_report_landed"))
            state["review_tool_calls"] = int(state.get("review_tool_calls", 0)) + 1
            if already_reported:
                state["post_report_tool_calls"] = int(state.get("post_report_tool_calls", 0)) + 1
            tool_name, meta, out_text = _project_tool_item(item)
            out_ref = (
                prepared.put_artifact_text(out_text[:MAX_TOOL_RESULT_ARTIFACT_BYTES], kind="tool_result")
                if out_text
                else None
            )
            is_error = _is_tool_item_error(item)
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
                                        next_cursor = parsed.get("next_cursor")
                                        if type(next_cursor) is int:
                                            cur_read = int(state["read_cursor"])
                                            cur_event = int(state["event_cursor"])
                                            new_read = max(cur_read, next_cursor)
                                            new_event = max(cur_event, next_cursor)
                                            if new_read != cur_read or new_event != cur_event:
                                                state["read_cursor"] = new_read
                                                state["event_cursor"] = new_event
                                                _save_cursors(prepared.cursor_path, new_event, new_read)
                                        ev_list = parsed.get("events")
                                        if isinstance(ev_list, list):
                                            state["review_records_read_count"] += len(ev_list)
                    except Exception:
                        pass
            if not state.get("review_cap_aborted"):
                report_now = bool(state.get("review_report_landed"))
                tool_calls = int(state.get("review_tool_calls", 0))
                post_calls = int(state.get("post_report_tool_calls", 0))
                nudged = bool(state.get("nudged_this_review"))
                cap_reason = None
                if report_now and post_calls >= PI_OBSERVER_POST_REPORT_TOOL_LIMIT:
                    cap_reason = "post_report_tool_cap"
                elif not report_now:
                    limit = (
                        PI_OBSERVER_NUDGE_TOOL_LIMIT
                        if nudged
                        else prepared.spec.max_review_tool_calls
                    )
                    if tool_calls >= limit:
                        cap_reason = "nudge_tool_cap" if nudged else "max_review_tool_calls"
                if cap_reason is not None:
                    state["review_cap_aborted"] = True
                    prepared.append_event("observer_review_bounded", {
                        "runtime": "codex-observer",
                        "review": int(state.get("reviews", 0)) + 1,
                        "reason": cap_reason,
                        "tool_calls": tool_calls,
                        "post_report_tool_calls": post_calls,
                    })
                    _interrupt_active()
        elif method == "thread/compacted":
            if compaction.record_thread_compacted():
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

    def _on_app_spawn(pid: int) -> None:
        state["pi_pid"] = pid
        prepared.bridge.set_allowed_peer_pid(pid)

    def _make_app() -> CodexAppServerClient:
        return CodexAppServerClient(
            [str(codex_bin), "app-server"],
            cwd=prepared.spec.workspace_root,
            env=child_env,
            log_path=prepared.log_path,
            on_notification=on_notification,
            on_spawn=_on_app_spawn,
        )

    app = _make_app()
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

    max_failures = int(prepared.spec.agent_config.get("max_model_failures") or 20)
    retry_base = float(prepared.spec.agent_config.get("retry_base_s") or 2.0)
    retry_max = float(prepared.spec.agent_config.get("retry_max_s") or 60.0)
    max_app_restarts = max(
        0,
        int(prepared.spec.agent_config.get("max_codex_restarts") or DEFAULT_CODEX_RESTART_LIMIT),
    )
    app_restarts = 0

    async def _close_thread(tid: str | None) -> None:
        if not tid or app.is_closed:
            return
        try:
            await app.request("thread/unsubscribe", {"threadId": tid}, timeout_s=5.0)
        except Exception:
            pass

    async def _teardown_app_between_reviews() -> None:
        nonlocal current_thread_id
        tid = current_thread_id
        await _close_thread(tid)
        current_thread_id = None
        state["pi_pid"] = None
        app_ref["app"] = None
        await app.stop()
        apply_codex_state_retention(
            prepared.codex_home,
            max_bytes=prepared.spec.pi_session_max_bytes,
            active_thread_id=None,
            is_observer=True,
            event_fn=prepared.append_event,
            alerted_thresholds=alerted_state_thresholds,
        )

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

    async def _resume_or_start_thread(saved_tid: str | None) -> str:
        if saved_tid and not prepared.spec.fresh_session_per_review and not app.is_closed:
            try:
                res = await app.request(
                    "thread/resume",
                    {
                        "threadId": saved_tid,
                        "model": prepared.model_id,
                        "modelProvider": "harness",
                        "cwd": str(prepared.spec.workspace_root),
                        "approvalPolicy": "never",
                        "sandbox": "danger-full-access",
                        "developerInstructions": prepared.system_prompt,
                    },
                    timeout_s=CODEX_THREAD_RESUME_TIMEOUT_S,
                )
                tid = (res.get("thread") or {}).get("id") or saved_tid
                return str(tid)
            except Exception as exc:
                prepared.append_event("codex_thread_resume_failed", {
                    "runtime": "codex-observer",
                    "thread_id": saved_tid,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc)[:300],
                    "fallback": "thread/start",
                })
        return await _start_thread()

    async def _restart_app(saved_tid: str | None, cause: str) -> tuple[str | None, dict[str, Any] | None]:
        nonlocal app, app_restarts
        if prepared.proxy.fatal_upstream_error:
            return None, {
                "agent_id": prepared.spec.agent_id,
                "status": "model_failed",
                "reason": "codex_observer_fatal_upstream_error",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }
        prev_exit_code = app.exit_code
        prev_exit_reason = app.last_exit_reason or cause
        app_ref["app"] = None
        await app.stop()
        app_restarts += 1
        if app_restarts > max_app_restarts:
            prepared.append_event("codex_app_restarted", {
                "runtime": "codex-observer",
                "restart": app_restarts,
                "max_restarts": max_app_restarts,
                "exit_code": prev_exit_code,
                "exit_reason": prev_exit_reason,
                "status": "exhausted",
            })
            return None, {
                "agent_id": prepared.spec.agent_id,
                "status": "infra_failed",
                "reason": "codex_observer_restart_exhausted",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }
        delay = min(30.0, 1.0 * (2 ** min(app_restarts - 1, 4)))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return None, None
        except asyncio.TimeoutError:
            pass
        app = _make_app()
        app_ref["app"] = app
        try:
            await app.start()
            new_tid = await _resume_or_start_thread(saved_tid)
        except Exception as exc:
            prepared.append_event("codex_app_restarted", {
                "runtime": "codex-observer",
                "restart": app_restarts,
                "max_restarts": max_app_restarts,
                "exit_code": prev_exit_code,
                "exit_reason": prev_exit_reason,
                "status": "failed",
                "error": type(exc).__name__,
            })
            return None, {
                "agent_id": prepared.spec.agent_id,
                "status": "infra_failed",
                "reason": "codex_observer_restart_failed",
                "error": type(exc).__name__,
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }
        prepared.append_event("codex_app_restarted", {
            "runtime": "codex-observer",
            "restart": app_restarts,
            "max_restarts": max_app_restarts,
            "exit_code": prev_exit_code,
            "exit_reason": prev_exit_reason,
            "thread_id": new_tid,
            "status": "ok",
        })
        return new_tid, None

    async def _check_circuit_breakers() -> dict[str, Any] | None:
        if prepared.proxy.denials > 0:
            return {
                "agent_id": prepared.spec.agent_id,
                "status": "budget_exhausted",
                "reason": "budget_denied",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "budget_denials": prepared.proxy.denials,
                "runtime": "codex-observer",
            }
        if (
            prepared.proxy.fatal_upstream_error
            or prepared.proxy.consecutive_upstream_errors >= max_failures
        ):
            prepared.append_event("agent_error", {
                "runtime": "codex-observer",
                "error": "codex_observer_upstream_errors",
                "upstream_errors": prepared.proxy.upstream_errors,
                "last_upstream_status": prepared.proxy.last_upstream_status,
                "fatal": bool(prepared.proxy.fatal_upstream_error),
            })
            return {
                "agent_id": prepared.spec.agent_id,
                "status": "model_failed",
                "reason": "codex_observer_upstream_errors",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "upstream_errors": prepared.proxy.upstream_errors,
                "runtime": "codex-observer",
            }
        raw_cpe = getattr(prepared.proxy, "consecutive_proxy_errors", 0)
        consecutive_proxy_errors = raw_cpe if type(raw_cpe) is int else 0
        if consecutive_proxy_errors >= max_failures:
            prepared.append_event("agent_error", {
                "runtime": "codex-observer",
                "error": "codex_observer_proxy_errors",
                "proxy_errors": int(getattr(prepared.proxy, "proxy_errors", 0) or 0),
                "consecutive_proxy_errors": consecutive_proxy_errors,
                "last_proxy_error": getattr(prepared.proxy, "last_proxy_error", None),
            })
            return {
                "agent_id": prepared.spec.agent_id,
                "status": "infra_failed",
                "reason": "codex_observer_proxy_errors",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }
        if (
            compaction.consecutive_failed_compactions >= max_failures
            or compaction.consecutive_compaction_turns >= max_failures
        ):
            prepared.append_event("agent_error", {
                "runtime": "codex-observer",
                "error": "codex_observer_compaction_loop",
                "consecutive_failed_compactions": compaction.consecutive_failed_compactions,
                "consecutive_compaction_turns": compaction.consecutive_compaction_turns,
            })
            return {
                "agent_id": prepared.spec.agent_id,
                "status": "infra_failed",
                "reason": "codex_observer_compaction_loop",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }
        raw_cue = getattr(prepared.proxy, "consecutive_upstream_errors", 0)
        consecutive_upstream_errors = raw_cue if type(raw_cue) is int else 0
        fault_streak = max(
            consecutive_proxy_errors,
            consecutive_upstream_errors,
            compaction.consecutive_failed_compactions,
        )
        if fault_streak > 0:
            delay = min(15.0, 0.5 * (2 ** min(fault_streak - 1, 5)))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
        return None

    async def _run_turn(thread_id: str, prompt: str) -> str:
        nonlocal current_turn_id
        turn_done_event.clear()
        last_turn_result.clear()
        compaction.begin_turn()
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
        app_closed_wait = asyncio.create_task(app.closed_event.wait())
        _done, pending = await asyncio.wait(
            {stop_wait, turn_wait, app_closed_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if stop_event.is_set() and not turn_done_event.is_set():
            _interrupt_active()
            return "interrupted"
        if not turn_done_event.is_set() and app.closed_event.is_set():
            return "app_closed"
        state["turns"] = int(state.get("turns", 0)) + 1
        state["rounds"] = state["turns"]
        status = str(last_turn_result.get("status") or "completed")
        err = last_turn_result.get("error")
        compaction.end_turn(status)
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
        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(
                prepared.client,
                state,
                prepared.spec.heartbeat_s,
                artifact_budget=prepared.artifact_budget,
                runtime="codex-observer",
            ),
            name="codex-observer-heartbeat",
        )
        budget_task = asyncio.create_task(_budget_watch(), name="codex-observer-budget")

        current_thread_id = await _start_thread()
        apply_codex_state_retention(
            prepared.codex_home,
            max_bytes=prepared.spec.pi_session_max_bytes,
            active_thread_id=current_thread_id,
            is_observer=True,
            event_fn=prepared.append_event,
            alerted_thresholds=alerted_state_thresholds,
        )
        prepared.append_event("agent_started", {
            "runtime": "codex-observer",
            "model": prepared.model_id,
            "reasoning_effort": prepared.effort,
            "thread_id": current_thread_id,
        })

        failures = 0

        async def _ensure_thread_for_review() -> tuple[bool, dict[str, Any] | None]:
            nonlocal app, current_thread_id, failures
            if prepared.spec.fresh_session_per_review and not app.is_closed:
                await _teardown_app_between_reviews()
            for _attempt in range(max_failures + 1):
                if stop_event.is_set():
                    return False, None
                if prepared.spec.fresh_session_per_review:
                    if app.is_closed:
                        app = _make_app()
                        app_ref["app"] = app
                        try:
                            await app.start()
                        except Exception as exc:
                            state["pi_pid"] = None
                            app_ref["app"] = None
                            await app.stop()
                            failures += 1
                            prepared.append_event("observer_review_session_reset_failed", {
                                "runtime": "codex-observer",
                                "review": int(state["reviews"]) + 1,
                                "error": type(exc).__name__,
                            })
                            if prepared.proxy.fatal_upstream_error or failures > max_failures:
                                return False, {
                                    "agent_id": prepared.spec.agent_id,
                                    "status": "infra_failed",
                                    "reason": "codex_observer_thread_start_failed",
                                    "error": type(exc).__name__,
                                    "turns": state["turns"],
                                    "reviews": state["reviews"],
                                    "reports": state["reports"],
                                    "runtime": "codex-observer",
                                }
                            delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                            except asyncio.TimeoutError:
                                pass
                            continue
                    try:
                        current_thread_id = await _start_thread()
                        return True, None
                    except Exception as exc:
                        state["pi_pid"] = None
                        app_ref["app"] = None
                        await app.stop()
                        failures += 1
                        prepared.append_event("observer_review_session_reset_failed", {
                            "runtime": "codex-observer",
                            "review": int(state["reviews"]) + 1,
                            "error": type(exc).__name__,
                        })
                        if prepared.proxy.fatal_upstream_error or failures > max_failures:
                            return False, {
                                "agent_id": prepared.spec.agent_id,
                                "status": "infra_failed",
                                "reason": "codex_observer_thread_start_failed",
                                "error": type(exc).__name__,
                                "turns": state["turns"],
                                "reviews": state["reviews"],
                                "reports": state["reports"],
                                "runtime": "codex-observer",
                            }
                        delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                        continue
                if app.is_closed:
                    new_tid, restart_err = await _restart_app(current_thread_id, "closed_before_review")
                    if restart_err is not None:
                        return False, restart_err
                    if stop_event.is_set() or new_tid is None:
                        return False, None
                    current_thread_id = new_tid
                    return True, None
                try:
                    await _close_thread(current_thread_id)
                    current_thread_id = await _start_thread()
                    return True, None
                except Exception as exc:
                    if app.is_closed:
                        continue
                    failures += 1
                    prepared.append_event("observer_review_session_reset_failed", {
                        "runtime": "codex-observer",
                        "review": int(state["reviews"]) + 1,
                        "error": type(exc).__name__,
                    })
                    if prepared.proxy.fatal_upstream_error or failures > max_failures:
                        return False, {
                            "agent_id": prepared.spec.agent_id,
                            "status": "infra_failed",
                            "reason": "codex_observer_thread_start_failed",
                            "error": type(exc).__name__,
                            "turns": state["turns"],
                            "reviews": state["reviews"],
                            "reports": state["reports"],
                            "runtime": "codex-observer",
                        }
                    delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
            return False, None

        while state["reviews"] < prepared.spec.max_reviews and not stop_event.is_set():
            now_mono = time.monotonic()
            if now_mono >= next_state_guard:
                next_state_guard = now_mono + CODEX_STATE_GUARD_INTERVAL_S
                apply_codex_state_retention(
                    prepared.codex_home,
                    max_bytes=prepared.spec.pi_session_max_bytes,
                    active_thread_id=current_thread_id,
                    is_observer=True,
                    event_fn=prepared.append_event,
                    alerted_thresholds=alerted_state_thresholds,
                )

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
                        state["pending_new_events"] = int(state.get("pending_new_events", 0)) + peek["new_events_count"]
                except Exception:
                    pass

                if prepared.spec.fresh_session_per_review:
                    ok, start_err = await _ensure_thread_for_review()
                    if start_err is not None:
                        return_value = start_err
                        break
                    if not ok or stop_event.is_set():
                        break
                    prepared.append_event("observer_review_session_reset", {
                        "runtime": "codex-observer",
                        "review": int(state["reviews"]) + 1,
                        "read_cursor": int(state["read_cursor"]),
                    })

            if app.is_closed:
                new_tid, restart_err = await _restart_app(current_thread_id, "closed_before_turn")
                if restart_err is not None:
                    return_value = restart_err
                    break
                if stop_event.is_set() or new_tid is None:
                    break
                current_thread_id = new_tid

            state["review_tool_calls"] = 0
            state["post_report_tool_calls"] = 0
            state["review_report_landed"] = False
            state["review_records_read_count"] = 0
            state["review_cap_aborted"] = False
            state["nudged_this_review"] = False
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
                if app.is_closed:
                    new_tid, restart_err = await _restart_app(current_thread_id, "closed_on_turn_start")
                    if restart_err is not None:
                        return_value = restart_err
                        break
                    if stop_event.is_set() or new_tid is None:
                        break
                    current_thread_id = new_tid
                    continue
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
                delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                continue
            if stop_event.is_set() or (status == "interrupted" and not state.get("review_cap_aborted")):
                break
            if status == "app_closed":
                new_tid, restart_err = await _restart_app(current_thread_id, "app_exited_mid_turn")
                if restart_err is not None:
                    return_value = restart_err
                    break
                if stop_event.is_set() or new_tid is None:
                    break
                current_thread_id = new_tid
                continue

            breaker_err = await _check_circuit_breakers()
            if breaker_err is not None:
                return_value = breaker_err
                break
            if stop_event.is_set():
                break

            if status == "interrupted" and state.get("review_cap_aborted"):
                failures = 0
            elif status == "failed":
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
                delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            else:
                failures = 0

            if not state["review_report_landed"] and not stop_event.is_set():
                has_new_evidence = (
                    int(state.get("review_records_read_count", 0)) > 0
                    or int(state.get("pending_new_events", 0)) > 0
                )
                if not has_new_evidence:
                    try:
                        peek = await prepared.client.call(
                            "observer.peek_updates",
                            {"after": int(state["event_cursor"]), "limit": 1000},
                            timeout_s=30.0,
                        )
                        if isinstance(peek, dict) and type(peek.get("new_events_count")) is int:
                            has_new_evidence = peek["new_events_count"] > 0
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                if has_new_evidence:
                    prepared.append_event("observer_review_missing_report", {
                        "runtime": "codex-observer",
                        "review": int(state["reviews"]) + 1,
                        "through_cursor": int(state["event_cursor"]),
                    })
                    state["nudged_this_review"] = True
                    state["review_tool_calls"] = 0
                    state["post_report_tool_calls"] = 0
                    state["review_cap_aborted"] = False
                    try:
                        nudge_status = await _run_turn(current_thread_id, MISSING_REPORT_NUDGE_PROMPT)
                    except Exception as exc:
                        failures += 1
                        if prepared.proxy.fatal_upstream_error or failures > max_failures:
                            return_value = {
                                "agent_id": prepared.spec.agent_id,
                                "status": "infra_failed",
                                "reason": "codex_observer_nudge_error",
                                "error": type(exc).__name__,
                                "turns": state["turns"],
                                "reviews": state["reviews"],
                                "reports": state["reports"],
                                "runtime": "codex-observer",
                            }
                            break
                        delay = min(retry_max, retry_base * (2 ** min(failures - 1, 6)))
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                        nudge_status = "failed"
                    if stop_event.is_set() or (nudge_status == "interrupted" and not state.get("review_cap_aborted")):
                        break
                    if nudge_status == "app_closed":
                        new_tid, restart_err = await _restart_app(current_thread_id, "app_exited_mid_nudge")
                        if restart_err is not None:
                            return_value = restart_err
                            break
                        if stop_event.is_set() or new_tid is None:
                            break
                        current_thread_id = new_tid
                    else:
                        breaker_err = await _check_circuit_breakers()
                        if breaker_err is not None:
                            return_value = breaker_err
                            break
                        if nudge_status == "interrupted" and state.get("review_cap_aborted"):
                            failures = 0
                        elif nudge_status == "failed":
                            failures += 1
                            if prepared.proxy.fatal_upstream_error or failures > max_failures:
                                return_value = {
                                    "agent_id": prepared.spec.agent_id,
                                    "status": "model_failed",
                                    "reason": "codex_observer_nudge_failed",
                                    "turns": state["turns"],
                                    "reviews": state["reviews"],
                                    "reports": state["reports"],
                                    "runtime": "codex-observer",
                                }
                                break
                        else:
                            failures = 0

            state["pending_new_events"] = 0
            state["reviews"] = int(state.get("reviews", 0)) + 1
            try:
                _save_cursors(prepared.cursor_path, int(state["event_cursor"]), int(state["read_cursor"]))
            except Exception:
                pass
            if (prepared.spec.fresh_session_per_review
                    and not stop_event.is_set()
                    and state["reviews"] < prepared.spec.max_reviews):
                await _teardown_app_between_reviews()

        return_value["turns"] = state["turns"]
        return_value["reviews"] = state["reviews"]
        return_value["reports"] = state["reports"]
        if stop_event.is_set():
            return_value["reason"] = "budget_stop" if state.get("budget_stopped") else "signal"
        elif return_value.get("status") == "stopped" and state["reviews"] >= prepared.spec.max_reviews:
            return_value = {
                "agent_id": prepared.spec.agent_id,
                "status": "turns_exhausted",
                "reason": "max_reviews",
                "turns": state["turns"],
                "reviews": state["reviews"],
                "reports": state["reports"],
                "runtime": "codex-observer",
            }

        return_value.setdefault("event_cursor", int(state["event_cursor"]))
        return_value.setdefault("read_cursor", int(state["read_cursor"]))
        snapshot = prepared.artifact_budget.snapshot()
        return_value.setdefault("artifact_bytes", snapshot["used_bytes"])
        return_value.setdefault("artifact_limit_bytes", snapshot["limit_bytes"])
        return_value.setdefault("artifact_retained_count", snapshot["retained_count"])
        return_value.setdefault("artifact_metadata_bytes", snapshot["metadata_bytes"])
        return_value.setdefault("artifact_pressure", bool(snapshot["pressure_recorded"]))
        return_value.setdefault("artifact_budget_state", snapshot["state"])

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
        try:
            _save_cursors(prepared.cursor_path, int(state["event_cursor"]), int(state["read_cursor"]))
        except Exception:
            pass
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
    # Only the final JSON fallback may ever reach stdout.
    sys.stdout = sys.stderr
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
