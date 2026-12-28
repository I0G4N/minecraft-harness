"""Validated, secret-free experiment configuration with bounded failure policies."""
from __future__ import annotations

import copy
import math
import re
from pathlib import Path
from urllib.parse import urlparse

import yaml

from .pi_model_proxy import normalize_server_tools


DEFAULTS = {
    "experiment": {"name": "minecraft", "task": "observe_only", "goal": "Observe the shared world and verify your observations.", "seed": None,
                   "profile": "strict", "stop_on_success": True},
    "agents": {"count": 4, "max_turns": 30, "context_chars": 48000, "max_no_progress_turns": 5, "paper_single_program": False, "paper_tight_interface": False, "paper_cli_output": False, "paper_shell_cli": False, "max_shell_output_bytes": 65536, "max_shell_timeout_s": 120, "default_shell_timeout_s": 120,
               "max_model_failures": 5, "max_event_failures": 5, "retry_base_s": 1, "retry_max_s": 30,
               "max_workspace_bytes": 64_000_000, "max_workspace_files": 4096, "max_tool_result_chars": 16000},
    "model": {"kind": "fake", "max_output_tokens": 4096, "timeout_s": 90, "max_retries": 0,
              # Paper-mode context is 224k characters. A UTF-8 worst case plus
              # tool schemas/protocol overhead exceeds the old 1 MB ceiling, so
              # keep a request bound that can actually carry the configured
              # context instead of failing on the first long compaction.
              "max_request_bytes": 4_000_000, "max_response_bytes": 2_000_000},
    "collaboration": {"game_chat": True, "shared_memory": True, "shared_memory_hints": True, "chat_delivery": "events"},
    "runtime": {"mode": "fake", "url": None, "urls": {}, "viewer_ports": {}, "token_env": "MC_RUNTIME_TOKEN",
                "program_timeout_default_s": 60, "program_timeout_max_s": 180,
                "minecraft_version": "1.20.4", "host": "127.0.0.1", "port": 25565,
                "request_timeout_s": 10, "startup_timeout_s": 60, "heartbeat_interval_s": 5, "lease_timeout_s": 30,
                # Session deletion is not a normal request: the runtime must
                # first stop the remote execution sandbox and confirm the old
                # process exited, which can legitimately take longer than the
                # ordinary control-plane timeout.  Retrying an idempotent
                # DELETE within this bounded budget prevents a completed run
                # from being marked infra_failed solely because teardown
                # outlived the ordinary request timeout.
                "close_request_timeout_s": 30, "close_timeout_s": 60,
                "response_max_bytes": 4 * 1024 ** 2, "lifecycle": "strict", "max_background_jobs": 8,
                "max_background_ttl_ms": 86400000, "leftover_policy": "reset", "recover_session_loss": False,
                "runner_mode": "inprocess", "runner_restart_limit": 5,
                "runner_startup_timeout_s": 90, "runner_heartbeat_timeout_s": 180,
                "runner_container_image": "minecraft-harness-workspace:local",
                "runner_container_python": "/usr/bin/python3.11",
                "container_runtime": "auto",
                "runner_egress": None,
                "runner_container_network": "bridge", "runner_container_memory_mb": 1024,
                "runner_container_cpus": 1.0, "runner_container_read_only": True,
                "runner_container_shared_dir": None,
                # uid:gid for runner containers; null derives the run directory
                # owner. Container mode must match host file ownership because
                # --cap-drop=ALL removes CAP_DAC_OVERRIDE.
                "runner_container_user": None,
                # Agent runner implementation. "python" keeps the custom
                # AgentCore runner; "pi" launches minecraft_harness.pi_runner
                # (Pi coding-agent RPC) while Supervisor/ledger/budget/observer
                # remain Python. The pinned Pi CLI bundle path is resolved
                # against the repository root and bind-mounted read-only at the
                # same absolute path for container runners.
                "runner_runtime": "python",
                "pi_cli": "pi_runtime/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",
                "pi_context_window": 64000,
                "pi_compaction_trigger_tokens": None,
                "codex_package_dir": None,
                "codex_models_cache": None,
                "codex_auto_compact_token_limit": None,
                "dsh_package_dir": None,
                "dsh_node_dir": None,
                "dsh_context_window": 500000,
                "dsh_auto_compact_token_limit": 280000,
                "dsh_tool_mode": "standard",
                # Durable RPC calls must not wait forever when a runner process
                # dies mid-request; the Supervisor retries/reconciles instead.
                "runner_rpc_timeout_s": 120},
    "budgets": {"wall_time_minutes": 60, "total_model_calls": 400, "max_cost_usd": None,
                # External reference access is outside the model token budget;
                # cap it separately so a long run cannot issue unbounded calls.
                "max_web_calls": None},
    "server": {"world_dir": None, "log_path": None, "save_interval_s": 300, "managed_container": None,
               "control_timeout_s": 90, "startup_timeout_s": 120, "log_interval_s": 1,
               "properties_path": None, "require_fresh_world": False, "replay_recording": False,
               "log_timezone": "UTC"},
    "storage": {"min_free_disk_bytes": 256 * 1024 ** 2, "max_artifact_bytes": 16 * 1024 ** 3,
                "max_run_bytes": 100 * 1024 ** 3, "max_event_bytes": 4 * 1024 ** 2,
                # Pi session JSONL and model/tool artifact retention. Sessions
                # older than the prune point are removed on runner start; new
                # artifacts above the cap become metadata-only summaries.
                "pi_session_max_bytes": 2_000_000_000,
                "pi_session_rotation_limit": 3,
                "pi_artifact_max_bytes": 4_000_000_000,
                "pi_artifact_global_max_bytes": None},
    "supervision": {"poll_interval_s": .2, "evaluation_interval_s": 2, "resource_check_interval_s": 5, "resource_sample_interval_s": 10,
                    "recovery_attempts": 3, "max_recoveries": 20, "recovery_base_s": 1, "recovery_max_s": 30, "shutdown_timeout_s": 30,
                    # A single agent's model/infrastructure fault is an
                    # experimental event, not a reason to discard the run. The
                    # Observer is likewise allowed to degrade in place.
                    "agent_failure_policy": "isolate", "observer_failure_policy": "degrade",
                    "quota_pause_cooldown_s": 120.0},
    "observer": {"mode": "rules", "interval_s": 60, "allow_infra_requests": True},
    "workspace": {"provision": False, "image": "minecraft-harness-workspace:local", "network": "none",
                  "docs_dir": None},
    "web": {"enabled": False, "provider": "custom", "search_url": None, "fetch_url": None,
            "search_key_env": None, "api_key_env": None, "fetch_key_env": None, "count": 10,
            "need_content": False, "allowed_hosts": [], "timeout_s": 15, "max_response_bytes": 262144},
}


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _number(value, label, *, minimum=0, maximum=None, inclusive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or (value < minimum if inclusive else value <= minimum) or (maximum is not None and value > maximum):
        raise ValueError(f"{label} must be finite and {'at least' if inclusive else 'greater than'} {minimum}" + (f" and at most {maximum}" if maximum is not None else ""))
    return value


def _integer(value, label, *, minimum=1, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{label} must be an integer >= {minimum}" + (f" and <= {maximum}" if maximum is not None else ""))
    return value


def _endpoint(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an HTTP(S) URL")
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"{label} has an invalid port") from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or (port is not None and not 0 < port < 65536):
        raise ValueError(f"{label} must be an HTTP(S) URL without embedded credentials/query")


def _environment_name(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError(f"{label} must name an environment variable")


def validate_config(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("configuration must be an object")
    result = _merge(DEFAULTS, raw)
    for group in DEFAULTS:
        if not isinstance(result[group], dict):
            raise ValueError(f"{group} must be an object")
    agents, model, rt = result["agents"], result["model"], result["runtime"]
    experiment = result["experiment"]
    if experiment["profile"] not in {"strict", "paper_aligned"}:
        raise ValueError("experiment.profile must be strict or paper_aligned")
    if experiment["profile"] == "paper_aligned":
        raw_collab = raw.get("collaboration") if isinstance(raw.get("collaboration"), dict) else {}
        raw_runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
        raw_agents = raw.get("agents") if isinstance(raw.get("agents"), dict) else {}
        if "chat_delivery" not in raw_collab:
            result["collaboration"]["chat_delivery"] = "program_output"
        if "leftover_policy" not in raw_runtime:
            rt["leftover_policy"] = "allow"
        if "paper_single_program" not in raw_agents:
            agents["paper_single_program"] = True
    for key in ("stop_on_success",):
        if type(experiment[key]) is not bool:
            raise ValueError("experiment." + key + " must be boolean")
    seed = experiment["seed"]
    if seed is not None and (type(seed) is not int or not -(2 ** 63) <= seed < 2 ** 63):
        raise ValueError("experiment.seed must be null (random) or a signed 64-bit integer")
    if rt["lifecycle"] not in {"strict", "paper_aligned"}:
        raise ValueError("runtime.lifecycle must be strict or paper_aligned")
    if rt["runner_mode"] not in {"inprocess", "process", "container"}:
        raise ValueError("runtime.runner_mode must be inprocess, process or container")
    if rt["runner_runtime"] not in {"python", "pi", "codex", "dsh"}:
        raise ValueError("runtime.runner_runtime must be python, pi, codex or dsh")
    for key in ("codex_package_dir", "codex_models_cache", "dsh_package_dir", "dsh_node_dir"):
        val = rt.get(key)
        if val is not None:
            if not isinstance(val, str) or not val.strip() or "\x00" in val:
                raise ValueError(f"runtime.{key} must be a non-empty path string")
            rt[key] = str(Path(val.strip()).expanduser().resolve())
    if rt.get("codex_auto_compact_token_limit") is not None:
        _integer(rt["codex_auto_compact_token_limit"],
                 "runtime.codex_auto_compact_token_limit",
                 minimum=16384, maximum=500000)
    _integer(rt["dsh_context_window"], "runtime.dsh_context_window",
             minimum=16384, maximum=4_000_000)
    if rt.get("dsh_auto_compact_token_limit") is not None:
        _integer(rt["dsh_auto_compact_token_limit"],
                 "runtime.dsh_auto_compact_token_limit",
                 minimum=16384, maximum=rt["dsh_context_window"] - 1024)
    if rt.get("dsh_tool_mode") not in {"standard", "ptc"}:
        raise ValueError("runtime.dsh_tool_mode must be 'standard' or 'ptc'")
    pi_cli = rt.get("pi_cli")
    if (not isinstance(pi_cli, str) or not pi_cli.strip() or "\x00" in pi_cli
            or not pi_cli.strip().endswith(".js")):
        raise ValueError("runtime.pi_cli must be a path to the Pi CLI bundle (.js)")
    pi_cli_path = Path(pi_cli.strip()).expanduser()
    if not pi_cli_path.is_absolute():
        pi_cli_path = _REPO_ROOT / pi_cli_path
    rt["pi_cli"] = str(pi_cli_path.resolve())
    _integer(rt["pi_context_window"], "runtime.pi_context_window",
             minimum=1024, maximum=4_000_000)
    if rt.get("pi_compaction_trigger_tokens") is not None:
        _integer(rt["pi_compaction_trigger_tokens"], "runtime.pi_compaction_trigger_tokens",
                 minimum=2048, maximum=rt["pi_context_window"] - 1024)
    _integer(rt["runner_restart_limit"], "runtime.runner_restart_limit", maximum=100)
    _number(rt["runner_startup_timeout_s"], "runtime.runner_startup_timeout_s", maximum=3600)
    _number(rt["runner_heartbeat_timeout_s"], "runtime.runner_heartbeat_timeout_s", minimum=5, maximum=86400)
    _number(rt["runner_rpc_timeout_s"], "runtime.runner_rpc_timeout_s", minimum=1, maximum=3600)
    if (not isinstance(rt["runner_container_image"], str) or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}", rt["runner_container_image"])):
        raise ValueError("runtime.runner_container_image must be a Docker image reference")
    if rt["container_runtime"] not in {"auto", "docker", "podman"}:
        raise ValueError("runtime.container_runtime must be 'auto', 'docker' or 'podman'")
    if rt.get("runner_egress") is not None and rt["runner_egress"] not in {"bridge", "model_only"}:
        raise ValueError("runtime.runner_egress must be null, 'bridge' or 'model_only'")
    if rt["runner_container_network"] not in {"bridge", "podman", "none"}:
        raise ValueError("runtime.runner_container_network must be 'bridge', 'podman' or 'none'")
    _integer(rt["runner_container_memory_mb"], "runtime.runner_container_memory_mb",
             minimum=128, maximum=1024 * 1024)
    _number(rt["runner_container_cpus"], "runtime.runner_container_cpus",
            maximum=1024)
    if type(rt["runner_container_read_only"]) is not bool:
        raise ValueError("runtime.runner_container_read_only must be boolean")
    container_user = rt.get("runner_container_user")
    if container_user is not None and (not isinstance(container_user, str) or
                                        not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", container_user)):
        raise ValueError("runtime.runner_container_user must be null or uid:gid")
    container_python = rt.get("runner_container_python")
    if (not isinstance(container_python, str) or not container_python.startswith("/") or
            not re.fullmatch(r"/[A-Za-z0-9_./-]{1,255}", container_python)):
        raise ValueError("runtime.runner_container_python must be an absolute container path")
    shared_dir = rt.get("runner_container_shared_dir")
    if shared_dir is not None and (not isinstance(shared_dir, str) or
                                   not shared_dir.strip() or not Path(shared_dir).is_absolute()):
        raise ValueError("runtime.runner_container_shared_dir must be an absolute path")
    _integer(rt["max_background_jobs"], "runtime.max_background_jobs", maximum=128)
    _integer(rt["max_background_ttl_ms"], "runtime.max_background_ttl_ms", minimum=10)
    count = agents["count"]
    if type(count) is not int or not 1 <= count <= 16:
        raise ValueError("agents.count must be an integer from 1 to 16; the paper profile requires exactly 4")
    ids = agents.get("ids", [f"player{i + 1}" for i in range(count)])
    if not isinstance(ids, list) or len(ids) != count or any(not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,16}", x) for x in ids) or len(set(ids)) != count:
        raise ValueError("unique Minecraft agent IDs (1–16 alphanumeric/underscore characters) required")
    agents["ids"] = ids
    for group, key in (("agents", "max_turns"), ("agents", "max_no_progress_turns"), ("model", "max_output_tokens"), ("budgets", "total_model_calls")):
        _integer(result[group][key], f"{group}.{key}")
    _integer(agents["context_chars"], "agents.context_chars", minimum=4000)
    if type(agents.get("paper_single_program")) is not bool:
        raise ValueError("agents.paper_single_program must be a boolean")
    if type(agents.get("paper_tight_interface")) is not bool:
        raise ValueError("agents.paper_tight_interface must be a boolean")
    if type(agents.get("paper_cli_output")) is not bool:
        raise ValueError("agents.paper_cli_output must be a boolean")
    if type(agents.get("paper_shell_cli")) is not bool:
        raise ValueError("agents.paper_shell_cli must be a boolean")
    _integer(agents["max_shell_output_bytes"], "agents.max_shell_output_bytes", minimum=1024, maximum=512 * 1024 ** 2)
    _integer(agents["max_shell_timeout_s"], "agents.max_shell_timeout_s", minimum=1, maximum=7 * 24 * 3600)
    _integer(agents["default_shell_timeout_s"], "agents.default_shell_timeout_s", minimum=1, maximum=agents["max_shell_timeout_s"])
    if result["runtime"].get("leftover_policy") not in {"reset", "allow"}:
        raise ValueError("runtime.leftover_policy must be 'reset' or 'allow'")
    if type(result["runtime"].get("recover_session_loss")) is not bool:
        raise ValueError("runtime.recover_session_loss must be a boolean")
    if result["collaboration"].get("chat_delivery") not in {"events", "program_output"}:
        raise ValueError("collaboration.chat_delivery must be 'events' or 'program_output'")
    for key in ("max_model_failures", "max_event_failures"):
        _integer(agents[key], "agents." + key, maximum=100)
    _integer(agents["max_workspace_bytes"], "agents.max_workspace_bytes", maximum=1024 ** 3)
    _integer(agents["max_workspace_files"], "agents.max_workspace_files", maximum=100000)
    _integer(agents["max_tool_result_chars"], "agents.max_tool_result_chars", minimum=1000, maximum=1024 ** 2)
    _number(agents["retry_base_s"], "agents.retry_base_s", inclusive=True, maximum=300)
    _number(agents["retry_max_s"], "agents.retry_max_s", minimum=agents["retry_base_s"], inclusive=True, maximum=300)
    _number(model["timeout_s"], "model.timeout_s", maximum=3600)
    agents.setdefault("model_request_timeout_s", model["timeout_s"] + 5)
    _number(agents["model_request_timeout_s"], "agents.model_request_timeout_s", maximum=3660)
    if type(model["max_retries"]) is not int or model["max_retries"] != 0:
        raise ValueError("model.max_retries must be 0; agent retries reserve and account for each request separately")
    for key in ("max_request_bytes", "max_response_bytes"):
        _integer(model[key], "model." + key, minimum=1024, maximum=16 * 1024 ** 2)
    _number(result["budgets"]["wall_time_minutes"], "budgets.wall_time_minutes")
    if result["budgets"].get("max_web_calls") is not None:
        _integer(result["budgets"]["max_web_calls"], "budgets.max_web_calls", minimum=0)
    if rt["mode"] not in ("fake", "minecraft"):
        raise ValueError("runtime.mode must be fake or minecraft")
    if model["kind"] not in ("fake", "chat_completions", "codex_responses", "openai_responses"):
        raise ValueError("model.kind must be fake, chat_completions, codex_responses or openai_responses")
    from .evaluation.scoring import _configuration, SUPPORTED_TASKS
    task_name, _, _ = _configuration(result["experiment"]["task"])
    if task_name not in SUPPORTED_TASKS:
        raise ValueError("unsupported experiment task")
    if model.get("api_key"):
        raise ValueError("use model.api_key_env, never put credentials in experiment files")
    if model.get("api_key_env") is not None:
        _environment_name(model["api_key_env"], "model.api_key_env")
    if model.get("server_tools") is not None:
        model["server_tools"] = normalize_server_tools(model["server_tools"])
    if model["kind"] == "chat_completions":
        if not isinstance(model.get("model"), str) or not model["model"].strip() or not model.get("base_url"):
            raise ValueError("model.model and model.base_url are required")
        _endpoint(model["base_url"], "model.base_url")
    elif model["kind"] == "codex_responses":
        if not isinstance(model.get("model"), str) or not model["model"].strip():
            raise ValueError("model.model is required for codex_responses")
        if not model.get("base_url"):
            model["base_url"] = "https://chatgpt.com/backend-api/codex"
        _endpoint(model["base_url"], "model.base_url")
        if "max_response_bytes" not in ((raw or {}).get("model") or {}) and model.get("max_response_bytes") == DEFAULTS["model"]["max_response_bytes"]:
            model["max_response_bytes"] = 16 * 1024 ** 2
        auth_path = model.get("codex_auth_path")
        if auth_path is not None:
            if not isinstance(auth_path, str) or not auth_path.strip() or "\x00" in auth_path:
                raise ValueError("model.codex_auth_path must be a non-empty path string")
        effort = model.get("reasoning_effort")
        if effort is not None:
            if (not isinstance(effort, str)
                    or effort.strip().lower() not in {"low", "medium", "high", "xhigh", "max", "ultra"}):
                raise ValueError("model.reasoning_effort must be one of low, medium, high, xhigh, max, ultra")
            model["reasoning_effort"] = effort.strip().lower()
    elif model["kind"] == "openai_responses":
        if not isinstance(model.get("model"), str) or not model["model"].strip() or not model.get("base_url"):
            raise ValueError("model.model and model.base_url are required for openai_responses")
        _endpoint(model["base_url"], "model.base_url")
        if not isinstance(model.get("api_key_env"), str) or not model["api_key_env"].strip():
            raise ValueError("model.api_key_env is required for openai_responses")
        if "max_response_bytes" not in ((raw or {}).get("model") or {}) and model.get("max_response_bytes") == DEFAULTS["model"]["max_response_bytes"]:
            model["max_response_bytes"] = 16 * 1024 ** 2
        effort = model.get("reasoning_effort")
        if effort is not None:
            if (not isinstance(effort, str)
                    or effort.strip().lower() not in {"low", "medium", "high", "xhigh", "max", "ultra"}):
                raise ValueError("model.reasoning_effort must be one of low, medium, high, xhigh, max, ultra")
            model["reasoning_effort"] = effort.strip().lower()
    for key in ("urls", "token_envs"):
        if key in rt and (not isinstance(rt[key], dict) or any(agent not in ids for agent in rt[key])):
            raise ValueError(f"runtime.{key} must be an object keyed by configured agent IDs")
    viewers = rt.get("viewer_ports", {})
    if not isinstance(viewers, dict) or any(agent not in ids for agent in viewers):
        raise ValueError("runtime.viewer_ports must be an object keyed by configured agent IDs")
    for agent, port in viewers.items():
        _integer(port, f"runtime.viewer_ports.{agent}", minimum=1, maximum=65535)
    for endpoint in [rt.get("url"), *rt["urls"].values()]:
        if endpoint is not None:
            _endpoint(endpoint, "runtime URL")
    _environment_name(rt["token_env"], "runtime.token_env")
    for agent, env in rt.get("token_envs", {}).items():
        _environment_name(env, f"runtime.token_envs.{agent}")
    for key in ("program_timeout_default_s", "program_timeout_max_s"):
        _number(rt[key], "runtime." + key, maximum=7 * 24 * 3600)
    for key in ("request_timeout_s", "startup_timeout_s", "heartbeat_interval_s", "lease_timeout_s",
                "close_request_timeout_s", "close_timeout_s"):
        _number(rt[key], "runtime." + key, maximum=3600)
    if rt["close_timeout_s"] < rt["close_request_timeout_s"]:
        raise ValueError("runtime.close_timeout_s must be at least runtime.close_request_timeout_s")
    if rt["program_timeout_default_s"] > rt["program_timeout_max_s"]:
        raise ValueError("invalid program timeout range")
    if rt["heartbeat_interval_s"] * 2 >= rt["lease_timeout_s"]:
        raise ValueError("runtime.lease_timeout_s must exceed twice runtime.heartbeat_interval_s")
    _integer(rt["response_max_bytes"], "runtime.response_max_bytes", minimum=1024, maximum=512 * 1024 ** 2)
    _integer(rt["port"], "runtime.port", maximum=65535)
    if rt["mode"] == "minecraft" and any(not rt.get("url") and not rt["urls"].get(agent) for agent in ids):
        raise ValueError("Minecraft mode requires an external bot runtime URL for every configured agent (see infra)")
    server = result["server"]
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(server['log_timezone'])
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise ValueError('server.log_timezone must be a valid IANA timezone') from None
    for key in ("save_interval_s", "control_timeout_s", "startup_timeout_s", "log_interval_s"):
        _number(server[key], "server." + key, maximum=86400)
    for key in ("world_dir", "log_path"):
        if server[key] is not None and (not isinstance(server[key], str) or not server[key].strip()):
            raise ValueError(f"server.{key} must be a nonempty path string")
    container = server["managed_container"]
    if container is not None and (not isinstance(container, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container)):
        raise ValueError("server.managed_container is invalid")
    for key, value in result["storage"].items():
        if key in DEFAULTS["storage"]:
            if key == "pi_artifact_global_max_bytes" and value is None:
                continue
            minimum = 0 if key in {"min_free_disk_bytes", "pi_session_rotation_limit"} else 1024
            _integer(value, "storage." + key, minimum=minimum)
    _integer(result["storage"]["pi_session_rotation_limit"],
             "storage.pi_session_rotation_limit", minimum=0, maximum=100)
    if result["storage"]["max_artifact_bytes"] > result["storage"]["max_run_bytes"]:
        raise ValueError("storage.max_artifact_bytes cannot exceed storage.max_run_bytes")
    if result["storage"]["pi_artifact_max_bytes"] > result["storage"]["max_run_bytes"]:
        raise ValueError("storage.pi_artifact_max_bytes cannot exceed storage.max_run_bytes")
    if (result["storage"]["pi_artifact_global_max_bytes"] is not None
            and result["storage"]["pi_artifact_global_max_bytes"] > result["storage"]["max_run_bytes"]):
        raise ValueError("storage.pi_artifact_global_max_bytes cannot exceed storage.max_run_bytes")
    supervision = result["supervision"]
    for key in ("poll_interval_s", "evaluation_interval_s", "resource_check_interval_s", "resource_sample_interval_s", "shutdown_timeout_s"):
        _number(supervision[key], "supervision." + key, maximum=86400)
    _integer(supervision["recovery_attempts"], "supervision.recovery_attempts", minimum=0, maximum=100)
    _integer(supervision["max_recoveries"], "supervision.max_recoveries", minimum=0, maximum=1000)
    _number(supervision["recovery_base_s"], "supervision.recovery_base_s", inclusive=True, maximum=3600)
    _number(supervision["recovery_max_s"], "supervision.recovery_max_s", minimum=supervision["recovery_base_s"], inclusive=True, maximum=3600)
    _number(supervision["quota_pause_cooldown_s"], "supervision.quota_pause_cooldown_s", minimum=0, inclusive=True, maximum=86400)
    if supervision.get("agent_failure_policy") not in {"isolate", "fail_run"}:
        raise ValueError("supervision.agent_failure_policy must be 'isolate' or 'fail_run'")
    if supervision.get("observer_failure_policy") not in {"degrade", "fail_run"}:
        raise ValueError("supervision.observer_failure_policy must be 'degrade' or 'fail_run'")
    if result["observer"]["mode"] not in {"rules", "llm"}:
        raise ValueError("observer.mode must be rules or llm")
    if result['observer']['mode'] == 'llm' and 'observer' in ids:
        raise ValueError('observer is reserved for the independent Observer agent')
    _number(result["observer"]["interval_s"], "observer.interval_s", maximum=86400)
    if type(result["observer"]["allow_infra_requests"]) is not bool:
        raise ValueError("observer.allow_infra_requests must be boolean")
    if "fresh_session_per_review" in result["observer"] and type(result["observer"]["fresh_session_per_review"]) is not bool:
        raise ValueError("observer.fresh_session_per_review must be boolean")
    if "max_review_tool_calls" in result["observer"]:
        _integer(result["observer"]["max_review_tool_calls"], "observer.max_review_tool_calls", minimum=1, maximum=500)
    obs_model = result["observer"].get("model")
    if obs_model is not None:
        if not isinstance(obs_model, dict):
            raise ValueError("observer.model must be an object")
        allowed_obs_model_keys = {
            "model", "reasoning_effort", "max_output_tokens", "timeout_s",
            "codex_auto_compact_token_limit", "base_url", "api_key_env",
            "codex_auth_path", "dsh_auto_compact_token_limit", "dsh_tool_mode",
        }
        unknown = sorted(set(obs_model) - allowed_obs_model_keys)
        if unknown:
            raise ValueError(f"observer.model has unsupported keys: {', '.join(unknown)}")
        if "model" in obs_model and (not isinstance(obs_model["model"], str) or not obs_model["model"].strip()):
            raise ValueError("observer.model.model must be a non-empty string")
        if "reasoning_effort" in obs_model and obs_model["reasoning_effort"] is not None:
            eff = obs_model["reasoning_effort"]
            if (not isinstance(eff, str)
                    or eff.strip().lower() not in {"low", "medium", "high", "xhigh", "max", "ultra"}):
                raise ValueError("observer.model.reasoning_effort must be one of low, medium, high, xhigh, max, ultra")
            obs_model["reasoning_effort"] = eff.strip().lower()
        if "max_output_tokens" in obs_model and obs_model["max_output_tokens"] is not None:
            _integer(obs_model["max_output_tokens"], "observer.model.max_output_tokens")
        if "timeout_s" in obs_model and obs_model["timeout_s"] is not None:
            _number(obs_model["timeout_s"], "observer.model.timeout_s", maximum=3600)
        if ("codex_auto_compact_token_limit" in obs_model
                and obs_model["codex_auto_compact_token_limit"] is not None):
            _integer(obs_model["codex_auto_compact_token_limit"],
                     "observer.model.codex_auto_compact_token_limit",
                     minimum=16384, maximum=500000)
        if ("dsh_auto_compact_token_limit" in obs_model
                and obs_model["dsh_auto_compact_token_limit"] is not None):
            _integer(obs_model["dsh_auto_compact_token_limit"],
                     "observer.model.dsh_auto_compact_token_limit",
                     minimum=16384, maximum=rt["dsh_context_window"] - 1024)
        if "dsh_tool_mode" in obs_model and obs_model["dsh_tool_mode"] is not None:
            if obs_model["dsh_tool_mode"] not in {"standard", "ptc"}:
                raise ValueError("observer.model.dsh_tool_mode must be 'standard' or 'ptc'")
        if "base_url" in obs_model and obs_model["base_url"] is not None:
            _endpoint(obs_model["base_url"], "observer.model.base_url")
        if "api_key_env" in obs_model and obs_model["api_key_env"] is not None:
            _environment_name(obs_model["api_key_env"], "observer.model.api_key_env")
        if "codex_auth_path" in obs_model and obs_model["codex_auth_path"] is not None:
            ap = obs_model["codex_auth_path"]
            if not isinstance(ap, str) or not ap.strip() or "\x00" in ap:
                raise ValueError("observer.model.codex_auth_path must be a non-empty path string")
    observer_context = result["observer"].get("context_chars")
    if observer_context is not None:
        _integer(observer_context, "observer.context_chars", minimum=4000)
    observer_context = result["observer"].get("context_chars", agents["context_chars"])
    if model["kind"] in ("chat_completions", "codex_responses", "openai_responses"):
        # A request necessarily carries more than the context budget; a byte
        # limit below the context budget can only fail at runtime, so reject it
        # during configuration instead of losing the Observer mid-run.
        for label, value in (("agents.context_chars", agents["context_chars"]),
                             ("observer.context_chars", observer_context)):
            # Worst-case UTF-8 is three bytes per character; the request also
            # carries tool schemas, role framing and JSON escaping. Reject a
            # byte ceiling that cannot hold the configured context plus margin,
            # rather than losing a long-running agent at its first compaction.
            required = value * 3 + 65_536
            if required > model["max_request_bytes"]:
                raise ValueError(
                    f"model.max_request_bytes must be at least {required} bytes for {label} "
                    f"({value} characters)")
    for key in ("provision",):
        if type(result["workspace"][key]) is not bool:
            raise ValueError("workspace." + key + " must be boolean")
    if type(result["web"]["enabled"]) is not bool:
        raise ValueError("web.enabled must be boolean")
    if result["web"].get("provider") not in {"custom", "deepseek"}:
        raise ValueError('web.provider must be custom or deepseek')
    web_mode = result["web"].get("mode")
    if web_mode is not None and web_mode not in {"bridge", "deepseek_native"}:
        raise ValueError("web.mode must be bridge or deepseek_native")
    if result["web"]["enabled"] and web_mode == "deepseek_native":
        if rt.get("runner_runtime", "python") != "pi":
            raise ValueError("web.mode='deepseek_native' requires runtime.runner_runtime='pi'")
        if model["kind"] != "chat_completions":
            raise ValueError("web.mode='deepseek_native' requires model.kind='chat_completions'")
        if result["budgets"].get("max_web_calls") is not None:
            raise ValueError(
                "web.mode='deepseek_native' cannot enforce budgets.max_web_calls before provider execution; set budgets.max_web_calls to null"
            )
    if result["web"].get("search_url"):
        _endpoint(result["web"]["search_url"], "web.search_url")
        parsed = urlparse(result['web']['search_url'])
        local = parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', 'localhost'} and parsed.port not in (None, 443)
        if parsed.scheme != 'https' and not local:
            raise ValueError('web.search_url must use HTTPS, or loopback HTTP for a local operator adapter')
    if result["web"].get("fetch_url"):
        _endpoint(result["web"]["fetch_url"], "web.fetch_url")
        if urlparse(result['web']['fetch_url']).scheme != 'https':
            raise ValueError('web.fetch_url must use HTTPS')
    for key in ("search_key_env", "api_key_env", "fetch_key_env"):
        if result["web"].get(key):
            _environment_name(result["web"][key], "web." + key)
    _integer(result["web"]["count"], "web.count", minimum=1, maximum=50)
    if type(result["web"]["need_content"]) is not bool:
        raise ValueError("web.need_content must be boolean")
    if not isinstance(result['web']['allowed_hosts'], list) or any(not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]+', host) for host in result['web']['allowed_hosts']):
        raise ValueError('web.allowed_hosts must be a list of explicit HTTPS host names')
    _number(result["web"]["timeout_s"], "web.timeout_s", minimum=1, inclusive=True, maximum=60)
    _integer(result["web"]["max_response_bytes"], "web.max_response_bytes", minimum=1024, maximum=1000000)
    if result['workspace']['network'] != 'none':
        raise ValueError('workspace.network must be none; use the Unix submission broker and web adapter')
    if result['workspace'].get('docs_dir') is not None:
        raise ValueError('workspace.docs_dir is not supported; locked reference documents are prepared automatically')
    if type(server['require_fresh_world']) is not bool:
        raise ValueError('server.require_fresh_world must be boolean')
    if type(server['replay_recording']) is not bool:
        raise ValueError('server.replay_recording must be boolean')
    if type(experiment.get("paper_scale_override", False)) is not bool:
        raise ValueError("experiment.paper_scale_override must be boolean")
    if experiment["profile"] == "paper_aligned":
        # The paper protocol is four players.  An explicit scale override keeps
        # the paper prompt/tool/lifecycle semantics for capacity and performance
        # tests; it is not a paper replication claim.
        if ((count != 4 and not experiment.get("paper_scale_override", False))
                or rt["lifecycle"] != "paper_aligned"):
            raise ValueError(
                "paper_aligned requires four players (or experiment.paper_scale_override=true) "
                "and runtime.lifecycle=paper_aligned")
        if server["save_interval_s"] != 300:
            raise ValueError("paper_aligned requires server.save_interval_s=300")
        if result["collaboration"].get("chat_delivery") != "program_output":
            raise ValueError("paper_aligned requires collaboration.chat_delivery='program_output'")
        if rt.get("leftover_policy") != "allow":
            raise ValueError("paper_aligned requires runtime.leftover_policy='allow'")
        if agents.get("paper_single_program") is not True:
            raise ValueError("paper_aligned requires agents.paper_single_program=true")
        if rt["mode"] == "minecraft":
            if not server["require_fresh_world"] or not server.get("world_dir"):
                raise ValueError("paper_aligned requires verified fresh world evidence")
            if result["observer"]["mode"] != "llm" or not result["workspace"]["provision"]:
                raise ValueError("paper_aligned requires LLM Observer and isolated coding workspaces")
    for key in ("game_chat", "shared_memory", "shared_memory_hints"):
        if type(result["collaboration"][key]) is not bool:
            raise ValueError(f"collaboration.{key} must be boolean")
    maximum_cost = result["budgets"].get("max_cost_usd")
    rates = result["budgets"].get("prices_per_million")
    if rates is not None:
        if not isinstance(rates, dict) or not all(key in rates for key in ("input", "output")):
            raise ValueError("prices_per_million requires input and output rates")
        for key in ("input", "output", "cached_input", "reasoning"):
            if key in rates:
                _number(rates[key], "budgets.prices_per_million." + key, inclusive=True)
    if maximum_cost is not None:
        _number(maximum_cost, "budgets.max_cost_usd")
        if rates is None:
            raise ValueError("a positive cost budget requires input/output prices_per_million")
        _integer(result["budgets"].get("max_input_tokens"), "budgets.max_input_tokens")
    return result


def load_config(path: str | Path) -> dict:
    path = Path(path).resolve()
    result = validate_config(yaml.safe_load(path.read_text(encoding="utf-8")))
    for key in ("world_dir", "log_path", "properties_path"):
        if result["server"].get(key):
            p = Path(result["server"][key])
            result["server"][key] = str((path.parent / p).resolve() if not p.is_absolute() else p.resolve())
    return result
