"""Experiment lifecycle; never allocates game strategies or player roles."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import importlib.metadata
import os
import platform
import re
import secrets
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .agents import AgentLoop
from .budget import Budget, BudgetExhausted
from .config import validate_config
from .evaluation import ServerEvidenceCollector, IncrementalEvaluator, evaluate
from .execution import ExecutionGateway
from .execution.gateway import RuntimeReliabilityError, RuntimeUnavailable
from .memory import MemoryStore
from .models import build_model
from .observer import write_report
from .ownership import RuntimeOwnership
from .environment import inspect_environment, capture_deployment
from .workspaces import WorkspaceProvisioner
from .recorder import Recorder, StorageLimitError, atomic_json, enqueue_control
from .server import ServerControl
from .world_checkpoints import create_checkpoint, restore_checkpoint, recover_pending_restore, has_interrupted_restore, read_pending_restore_receipt, acknowledge_restore_receipt


def _git_sha():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _effective_runner_egress(config):
    """Best-effort effective egress mode for manifest/evidence (never raises)."""
    from .runners import resolve_runner_egress
    try:
        return resolve_runner_egress(config)
    except Exception:
        return "bridge"


def is_active(run_dir):
    path = Path(run_dir) / ".supervisor.lock"
    if not path.exists():
        return False
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def request_control(run_dir, command, **arguments):
    if command not in {"pause", "freeze", "resume", "stop", "checkpoint", "restore"}:
        raise ValueError("unknown control command")
    path = Path(run_dir)
    if not is_active(path):
        raise RuntimeError("no live supervisor owns this run; use resume to restart from checkpoints")
    return enqueue_control(path, command, arguments)


# Per-agent end states that under ``supervision.agent_failure_policy=isolate``
# end only that agent; the rest of the team keeps running. ``turns_exhausted``
# and ``stalled`` are bounded normal endings but still mean the player left the
# experiment early, so they are surfaced as degraded rather than silently lost.
DEGRADED_AGENT_STATUSES = frozenset({
    "model_failed", "infra_failed", "reliability_failed", "resource_exhausted",
    "turns_exhausted", "stalled",
})
# Only these historically terminated the whole run immediately under the old
# policy; ``fail_run`` preserves exactly that behavior.
FATAL_AGENT_STATUSES = frozenset({"model_failed", "infra_failed"})


class _BudgetedWebConfig(dict):
    """Web configuration that also carries the team Budget into WebTools.

    A plain dict subclass keeps every serialisation path (manifest, runner spec,
    YAML) unchanged; in-process agents read the attributes directly.
    """

    def __init__(self, mapping, budget, agent_id):
        super().__init__(mapping or {})
        self._web_budget = budget
        self._web_agent_id = agent_id


class Supervisor:
    def __init__(self, config, run_dir, resume=False):
        self.config = validate_config(config)
        self.run_dir = Path(run_dir).resolve()
        self.resume = resume
        self.gateway = self.recorder = self.budget = None
        self.status = "starting"
        self.frozen = False
        self.runners = None
        self.sessions_fenced = False
        self._sessions_need_start = False
        self._observer_outcome_recorded = False
        # Host-side model forwarder for restricted-egress Pi runner containers.
        self._model_forwarder = None
        self._resolved_container_engine = None
        supervision = self.config.get("supervision", {})
        self.agent_failure_policy = supervision.get("agent_failure_policy", "isolate")
        self.observer_failure_policy = supervision.get("observer_failure_policy", "degrade")
        self._agent_outcomes = {}
        self._reaped_agent_tasks = set()
        self._isolate_tasks: set[asyncio.Task] = set()
        self._fail_run_triggered = False
        self._paused_started = None
        self._paused_total = 0.0
        # Operator pause must suppress automatic runtime recovery; otherwise a
        # faulted runtime can enter a recovery loop that rejects the pause
        # control with "maintenance operation already in progress" forever.
        self.paused = False
        self._quota_auto_resume_at = None
        self._next_recovery_at = 0.0
        self._runtime_recovery_exhausted = False

    def _container_engine(self):
        from .container_runtime import ContainerRuntimeError, resolve_container_engine
        try:
            return resolve_container_engine(self.config)
        except ContainerRuntimeError:
            return None

    def _manifest(self):
        encoded = json.dumps(self.config, sort_keys=True).encode()
        root = Path(__file__).resolve().parents[2]
        refs = {}
        files = list((root / "src").rglob("*.py")) + list((root / "bot_runtime" / "src").glob("*.js"))
        files += [root / "uv.lock", root / "bot_runtime" / "package-lock.json"]
        # Pin the Pi runtime version in the manifest even though the bundle is
        # mounted as a read-only dependency tree rather than source-snapshotted.
        files += [root / "pi_runtime" / "package.json", root / "pi_runtime" / "package-lock.json"]
        for path in sorted(files):
            if path.is_file():
                refs[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
        runner_runtime = self.config["runtime"].get("runner_runtime", "python")
        codex_runtime_pin = {}
        dsh_runtime_pin = {}
        if runner_runtime == "codex":
            rt = self.config["runtime"]
            pkg_raw = rt.get("codex_package_dir") or str(Path.home() / ".codex/packages/standalone/current")
            cache_raw = rt.get("codex_models_cache") or str(Path.home() / ".codex/models_cache.json")
            try:
                codex_bin = (Path(str(pkg_raw)).expanduser().resolve() / "bin" / "codex").resolve()
                cache_path = Path(str(cache_raw)).expanduser().resolve()
                if codex_bin.is_file():
                    h = hashlib.sha256()
                    with codex_bin.open("rb") as fh:
                        while chunk := fh.read(1024 * 1024):
                            h.update(chunk)
                    codex_runtime_pin["binary_path"] = str(codex_bin)
                    codex_runtime_pin["binary_sha256"] = h.hexdigest()
                if cache_path.is_file():
                    codex_runtime_pin["models_cache_path"] = str(cache_path)
                    codex_runtime_pin["models_cache_sha256"] = hashlib.sha256(cache_path.read_bytes()).hexdigest()
            except OSError:
                pass
        elif runner_runtime == "dsh":
            rt = self.config["runtime"]
            pkg_raw = rt.get("dsh_package_dir")
            node_raw = rt.get("dsh_node_dir")
            try:
                if pkg_raw:
                    pkg_dir = Path(str(pkg_raw)).expanduser().resolve()
                    dsh_pkg_json = (pkg_dir / "node_modules/@deepseek-ai/dsh/package.json").resolve()
                    dsh_bin = (pkg_dir / "node_modules/@deepseek-ai/dsh/lib/bin.js").resolve()
                    dsh_runtime_pin["package_dir"] = str(pkg_dir)
                    if dsh_pkg_json.is_file():
                        pkg_meta = json.loads(dsh_pkg_json.read_text(encoding="utf-8"))
                        if isinstance(pkg_meta, dict) and pkg_meta.get("version"):
                            dsh_runtime_pin["dsh_version"] = pkg_meta["version"]
                    if dsh_bin.is_file():
                        dsh_runtime_pin["bin_sha256"] = hashlib.sha256(dsh_bin.read_bytes()).hexdigest()
                if node_raw:
                    node_bin = (Path(str(node_raw)).expanduser().resolve() / "bin" / "node").resolve()
                    if node_bin.is_file():
                        h = hashlib.sha256()
                        with node_bin.open("rb") as fh:
                            while chunk := fh.read(1024 * 1024):
                                h.update(chunk)
                        dsh_runtime_pin["node_path"] = str(node_bin)
                        dsh_runtime_pin["node_sha256"] = h.hexdigest()
                dsh_runtime_pin["tool_mode"] = rt.get("dsh_tool_mode", "standard")
            except (OSError, ValueError):
                pass
        manifest_doc = {"schema_version": 1, "run_id": uuid.uuid4().hex, "harness_version": __version__, "git_sha": _git_sha(), "python": platform.python_version(), "created_at": datetime.now(timezone.utc).isoformat(), "config": self.config, "config_sha256": hashlib.sha256(encoded).hexdigest(), "source_hashes": refs, "python_dependencies": {name: importlib.metadata.version(name) for name in ("httpx", "PyYAML")}, "runtime_mode": self.config["runtime"]["mode"], "model_kind": self.config["model"]["kind"], "runner_mode": self.config["runtime"].get("runner_mode", "inprocess"), "runner_runtime": runner_runtime, "runner_egress": _effective_runner_egress(self.config), "diagnostic_only": self.config["runtime"]["mode"] == "fake" or self.config["model"]["kind"] == "fake", "background_jobs": self.config['runtime']['lifecycle'] == 'paper_aligned' and not self.config['agents'].get('paper_single_program', False), "world_seed_operator_only": self.config["experiment"].get("seed")}
        if codex_runtime_pin:
            manifest_doc["codex_runtime"] = codex_runtime_pin
        if dsh_runtime_pin:
            manifest_doc["dsh_runtime"] = dsh_runtime_pin
        return manifest_doc

    async def _log_guard(self, collector):
        path = self.config['server'].get('log_path')
        while True:
            if path and Path(path).exists():
                await self._copy_safely(collector.collect_log, path, world_epoch=self.gateway.world_epoch,
                                       source_timezone=self.config['server']['log_timezone'])
            await asyncio.sleep(self.config['server']['log_interval_s'])

    _HEX64_RE = re.compile(r"^[a-f0-9]{64}$")
    _BROKEN_TOOL_KINDS = frozenset({
        "tool_error", "runtime_error", "runtime_fault",
        "tool_effect_unknown", "execution_unknown", "reliability_failed",
        "agent_error", "runtime_reset", "runtime_soft_reset",
    })
    _INFRA_ERROR_RE = re.compile(
        r"SoftResetError|EventLoopBlockedError|Digging aborted|WORKER_FATAL|"
        r"UNHANDLED_REJECTION|ECONNREFUSED|EPIPE|ECONNRESET|socket hang up|"
        r"timeout cleanup|broken pipe|internal error|bridge|rpc error|"
        r"broker|harness error",
        re.IGNORECASE,
    )
    _USER_TOOL_ERROR_RE = re.compile(
        r"SyntaxError:|ReferenceError:|TypeError:|RangeError:|URIError:|"
        r"No such file or directory|ENOENT:|command not found|mc_exec_failed|"
        r"mc_exec_timed_out|missing ingredient|NoPath|Out of .*picks|"
        r"Server refused to place block|Pour unconfirmed",
        re.IGNORECASE,
    )
    _QUOTA_PRESSURE_KINDS = frozenset({
        "agent_budget_exhausted", "budget_exhausted", "storage_alert",
        "pi_retention_pressure", "pi_artifact_retention", "pi_session_alert",
        "pi_session_size_limit", "pi_session_rotation_exhausted",
    })
    _STRUCTURED_RATE_LIMIT_CODES = frozenset({
        "429", "rate_limit_exceeded", "rate_limit_error",
        "insufficient_quota", "resource_exhausted", "quota_exceeded",
    })

    def _verify_artifact_ref(self, digest):
        if not isinstance(digest, str) or not self._HEX64_RE.fullmatch(digest):
            return False
        artifact_dir = getattr(self.recorder, "artifact_dir", None)
        if artifact_dir is not None:
            candidate = Path(artifact_dir) / digest
            try:
                if candidate.is_file() and not candidate.is_symlink():
                    if hasattr(self.recorder, "_file_digest"):
                        return self.recorder._file_digest(candidate) == digest
                    return hashlib.sha256(candidate.read_bytes()).hexdigest() == digest
            except OSError:
                return False
        artifacts = getattr(self.recorder, "artifacts", None)
        if isinstance(artifacts, dict):
            return digest in artifacts
        return False

    def _recent_ledger_events(self, limit: int = 200) -> list[dict]:
        try:
            latest = int(self.recorder.latest_event_seq())
        except Exception:
            latest = 0
        after = max(0, latest - limit)
        try:
            rows = self.recorder.read_events(after, limit)
        except Exception:
            return []
        return [row for row in (rows or []) if isinstance(row, dict)]

    def _budget_status_snapshot(self) -> dict:
        if self.budget is None:
            return {}
        if hasattr(self.budget, "snapshot") and callable(self.budget.snapshot):
            try:
                snap = self.budget.snapshot()
                if isinstance(snap, dict):
                    return dict(snap)
            except Exception:
                pass
        state = getattr(self.budget, "state", None)
        cfg = getattr(self.budget, "config", None)
        exhausted = False
        if hasattr(self.budget, "is_exhausted") and callable(self.budget.is_exhausted):
            try:
                exhausted = bool(self.budget.is_exhausted())
            except Exception:
                exhausted = False
        pressure = []
        if isinstance(state, dict) and isinstance(cfg, dict):
            pairs = (
                ("calls", ("total_model_calls", "max_calls")),
                ("cost_usd", ("max_cost_usd", "max_estimated_cost_usd")),
                ("web_calls", ("max_web_calls",)),
            )
            for used_key, limit_keys in pairs:
                used = state.get(used_key)
                limit = next((cfg.get(k) for k in limit_keys if cfg.get(k) is not None), None)
                if (isinstance(used, (int, float)) and not isinstance(used, bool)
                        and isinstance(limit, (int, float)) and not isinstance(limit, bool)
                        and limit > 0 and used >= limit * 0.9):
                    pressure.append({
                        "metric": used_key,
                        "used": used,
                        "limit": limit,
                        "ratio": round(float(used) / float(limit), 4),
                    })
            in_tok = state.get("input_tokens")
            out_tok = state.get("output_tokens")
            tok_limit = cfg.get("max_total_tokens")
            if (isinstance(in_tok, int) and isinstance(out_tok, int)
                    and isinstance(tok_limit, (int, float)) and not isinstance(tok_limit, bool)
                    and tok_limit > 0 and (in_tok + out_tok) >= tok_limit * 0.9):
                pressure.append({
                    "metric": "total_tokens",
                    "used": in_tok + out_tok,
                    "limit": tok_limit,
                    "ratio": round(float(in_tok + out_tok) / float(tok_limit), 4),
                })
        return {
            "exhausted": exhausted,
            "stopped": bool(getattr(self.budget, "stopped", False)),
            "state": dict(state) if isinstance(state, dict) else {},
            "pressure": pressure,
        }

    def _event_matches_broken_tool(self, event: dict) -> bool:
        if event.get("source") in {"agent_claim", "orphaned_runtime"}:
            return False
        if event.get("actor_id") == "observer":
            return False
        kind = event.get("kind")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if kind in self._BROKEN_TOOL_KINDS:
            return True
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if kind == "execution_interrupted":
            return bool(
                payload.get("proven_old_worker_stopped")
                or payload.get("result_unknown")
                or self._INFRA_ERROR_RE.search(text)
            )
        if kind == "execution_failed":
            return bool(self._INFRA_ERROR_RE.search(text))
        if kind == "execution_finished":
            status = payload.get("status")
            if status in {"infra_failed", "crashed"}:
                return True
            if status in {"failed", "error", "rejected"}:
                return bool(self._INFRA_ERROR_RE.search(text))
            return False
        if kind == "tool_result":
            is_err = payload.get("is_error") is True or payload.get("status") in {"error", "tool_error", "failed"}
            if not is_err:
                return False
            # Genuine runtime/harness infra errors always confirm.
            if self._INFRA_ERROR_RE.search(text):
                return True
            # Exclude ordinary user JS/shell command errors (non-zero shell exit,
            # syntax/reference errors, missing user files, mc_exec_failed, etc.).
            for field in ("error_kind", "reason", "category"):
                if str(payload.get(field) or "").lower() in {
                    "mc_exec_failed", "mc_exec_timed_out", "command_error",
                    "exit_nonzero", "user_error",
                }:
                    return False
            exit_code = payload.get("exit_code")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                return False
            if self._USER_TOOL_ERROR_RE.search(text):
                return False
            return True
        return False

    def _event_has_structured_429(self, payload: dict) -> bool:
        for status_key in ("status", "http_status", "status_code", "last_upstream_status"):
            if payload.get(status_key) == 429:
                return True
        err = payload.get("error")
        if isinstance(err, dict):
            for status_key in ("status", "http_status", "status_code", "code"):
                val = err.get(status_key)
                if val == 429 or (isinstance(val, str) and val.lower() in self._STRUCTURED_RATE_LIMIT_CODES):
                    return True
            err_type = err.get("type")
            if isinstance(err_type, str) and err_type.lower() in self._STRUCTURED_RATE_LIMIT_CODES:
                return True
        for code_key in ("error_code", "code", "error_type"):
            val = payload.get(code_key)
            if val == 429 or (isinstance(val, str) and val.lower() in self._STRUCTURED_RATE_LIMIT_CODES):
                return True
        return False

    def _event_matches_rate_limit(self, event: dict) -> bool:
        if event.get("source") in {"agent_claim", "orphaned_runtime"}:
            return False
        kind = event.get("kind")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if kind not in {"model_error", "observer_model_error", "agent_error", "infrastructure_error"}:
            return False
        return self._event_has_structured_429(payload)

    async def _observer_infra_issue(self, issue):
        """A model report can request a probe/confirmation, never authorize a game mutation."""
        key = 'observer_issue:' + hashlib.sha256(str(issue.get('issue_id', '')).encode()).hexdigest()
        if self.recorder.get_state(key):
            return {'status': 'duplicate'}
        kind = issue.get('kind')
        refs = issue.get('evidence_refs', [])
        valid_refs = []
        valid_event_rows = []
        for reference in refs[:32]:
            if type(reference) is int or (isinstance(reference, dict) and 'event_seq' in reference):
                sequence = reference.get('event_seq') if isinstance(reference, dict) else reference
                if type(sequence) is not int or sequence < 1:
                    continue
                rows = self.recorder.read_events(sequence - 1, 1)
                if rows and rows[0]['event_seq'] == sequence and rows[0].get('source') not in {'agent_claim', 'orphaned_runtime'}:
                    valid_refs.append(sequence)
                    valid_event_rows.append(rows[0])
                continue
            digest = None
            if isinstance(reference, str):
                digest = reference
            elif isinstance(reference, dict):
                digest = reference.get('hash', reference.get('sha256'))
            if self._verify_artifact_ref(digest):
                valid_refs.append(digest)
        result = {'status': 'reported', 'reason': 'no independently confirmed infrastructure failure'}
        if self.config['observer']['allow_infra_requests'] and valid_refs and self.status == 'running':
            if kind in {'runtime_unavailable', 'server_unavailable', 'reconnect', 'runtime_recovery', 'server_recovery'}:
                try:
                    if kind in {'server_unavailable', 'server_recovery'}:
                        if not self._observer_server.container:
                            raise ValueError('no managed server to probe')
                        await self._observer_server.ready()
                    else:
                        for agent in self.config['agents']['ids']:
                            await self.gateway._request('GET', '/health', agent_id=agent)
                except ValueError:
                    pass
                except Exception as exc:
                    self.gateway.fault = RuntimeUnavailable('Observer request independently confirmed by Supervisor probe')
                    result = {'status': 'recovery_requested', 'confirmed': True, 'evidence_refs': valid_refs}
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'supervisor_probe',
                        'error': type(exc).__name__,
                        'action': 'recovery_requested',
                        'evidence_refs': valid_refs,
                    })
            elif kind == 'broken_tool':
                failed_agents = []
                if self.gateway is not None and hasattr(self.gateway, '_request'):
                    for agent in self.config['agents']['ids']:
                        try:
                            await self.gateway._request('GET', '/health', agent_id=agent)
                        except Exception:
                            failed_agents.append(agent)
                seen_seqs: set[int] = set()
                matched_tool_seqs: list[int] = []
                for row in list(valid_event_rows) + self._recent_ledger_events(200):
                    seq = row.get('event_seq')
                    if type(seq) is int and seq not in seen_seqs and self._event_matches_broken_tool(row):
                        seen_seqs.add(seq)
                        matched_tool_seqs.append(seq)
                matched_tool_seqs.sort()
                if failed_agents:
                    self.gateway.fault = RuntimeUnavailable(
                        'Observer broken_tool independently confirmed by Supervisor runtime health probe')
                    result = {
                        'status': 'recovery_requested',
                        'confirmed': True,
                        'confirmed_by': 'runtime_health_probe',
                        'failed_agents': failed_agents,
                        'matched_event_seqs': matched_tool_seqs[-20:],
                        'evidence_refs': valid_refs,
                    }
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'runtime_health_probe',
                        'failed_agents': failed_agents,
                        'matched_event_seqs': matched_tool_seqs[-20:],
                        'action': 'recovery_requested',
                        'evidence_refs': valid_refs,
                    })
                    self.recorder.append('operator_alert', {
                        'kind': kind,
                        'issue_id': issue.get('issue_id'),
                        'action': 'recovery_requested',
                        'failed_agents': failed_agents,
                        'evidence_refs': valid_refs,
                    })
                elif matched_tool_seqs:
                    result = {
                        'status': 'confirmed_alert',
                        'confirmed': True,
                        'confirmed_by': 'ledger_tool_errors',
                        'matched_event_seqs': matched_tool_seqs[-20:],
                        'evidence_refs': valid_refs,
                    }
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'ledger_tool_errors',
                        'matched_event_seqs': matched_tool_seqs[-20:],
                        'action': 'operator_alert',
                        'evidence_refs': valid_refs,
                    })
                    self.recorder.append('operator_alert', {
                        'kind': kind,
                        'issue_id': issue.get('issue_id'),
                        'action': 'operator_alert',
                        'matched_event_seqs': matched_tool_seqs[-20:],
                        'evidence_refs': valid_refs,
                    })
            elif kind == 'quota_ceiling':
                snap = self._budget_status_snapshot()
                seen_seqs = set()
                candidate_rows: list[dict] = []
                for row in list(valid_event_rows) + self._recent_ledger_events(200):
                    seq = row.get('event_seq')
                    if type(seq) is not int or seq in seen_seqs:
                        continue
                    seen_seqs.add(seq)
                    candidate_rows.append(row)
                last_cleared_seq = 0
                for row in candidate_rows:
                    if row.get('source') in {'agent_claim', 'orphaned_runtime'}:
                        continue
                    rkind = row.get('kind')
                    rpayload = row.get('payload') if isinstance(row.get('payload'), dict) else {}
                    if rkind == 'quota_pause_resumed' or (
                        rkind == 'model_response' and not self._event_has_structured_429(rpayload)
                    ):
                        last_cleared_seq = max(last_cleared_seq, int(row['event_seq']))
                rate_limit_seqs: list[int] = []
                quota_event_seqs: list[int] = []
                for row in candidate_rows:
                    seq = int(row['event_seq'])
                    if self._event_matches_rate_limit(row):
                        if seq > last_cleared_seq:
                            rate_limit_seqs.append(seq)
                    elif (row.get('source') not in {'agent_claim', 'orphaned_runtime'}
                          and row.get('kind') in self._QUOTA_PRESSURE_KINDS):
                        quota_event_seqs.append(seq)
                rate_limit_seqs.sort()
                quota_event_seqs.sort()
                budget_exhausted = bool(snap.get('exhausted'))
                budget_pressure = list(snap.get('pressure') or [])
                provider_quota = bool(rate_limit_seqs or snap.get('quota_exceeded') or snap.get('rate_limited'))
                if budget_exhausted:
                    result = {
                        'status': 'confirmed_budget_exhausted',
                        'confirmed': True,
                        'confirmed_by': 'budget_exhausted',
                        'evidence_refs': valid_refs,
                    }
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'budget_exhausted',
                        'action': 'budget_exhausted_confirmed',
                        'evidence_refs': valid_refs,
                    })
                    self.recorder.append('operator_alert', {
                        'kind': kind,
                        'issue_id': issue.get('issue_id'),
                        'action': 'budget_exhausted_confirmed',
                        'evidence_refs': valid_refs,
                    })
                elif provider_quota:
                    if not self.paused:
                        self.paused = True
                        cooldown = float(self.config.get("supervision", {}).get("quota_pause_cooldown_s", 120.0))
                        self._quota_auto_resume_at = (time.monotonic() + cooldown) if cooldown > 0 else None
                        if self.budget is not None and hasattr(self.budget, 'admission'):
                            self.budget.admission.clear()
                        if self.gateway is not None and hasattr(self.gateway, 'admission'):
                            self.gateway.admission.clear()
                        self._pause_clock()
                        if (self.gateway is not None and not self.sessions_fenced
                                and hasattr(self.gateway, 'pause_sessions')):
                            try:
                                await self.gateway.pause_sessions()
                            except Exception:
                                pass
                        self.status = 'reasoning_paused_world_running'
                        self.recorder.set_state('status', self.status)
                    result = {
                        'status': 'paused_for_quota',
                        'confirmed': True,
                        'confirmed_by': 'provider_rate_limit',
                        'matched_event_seqs': rate_limit_seqs[-20:],
                        'evidence_refs': valid_refs,
                    }
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'provider_rate_limit',
                        'matched_event_seqs': rate_limit_seqs[-20:],
                        'action': 'paused_for_quota',
                        'evidence_refs': valid_refs,
                    })
                    self.recorder.append('operator_alert', {
                        'kind': kind,
                        'issue_id': issue.get('issue_id'),
                        'action': 'paused_for_quota',
                        'matched_event_seqs': rate_limit_seqs[-20:],
                        'evidence_refs': valid_refs,
                    })
                elif budget_pressure or quota_event_seqs:
                    result = {
                        'status': 'confirmed_alert',
                        'confirmed': True,
                        'confirmed_by': 'quota_pressure',
                        'budget_pressure': budget_pressure,
                        'matched_event_seqs': quota_event_seqs[-20:],
                        'evidence_refs': valid_refs,
                    }
                    self.recorder.append('observer_infra_confirmed', {
                        'issue_id': issue.get('issue_id'),
                        'kind': kind,
                        'confirmed_by': 'quota_pressure',
                        'budget_pressure': budget_pressure,
                        'matched_event_seqs': quota_event_seqs[-20:],
                        'action': 'operator_alert',
                        'evidence_refs': valid_refs,
                    })
                    self.recorder.append('operator_alert', {
                        'kind': kind,
                        'issue_id': issue.get('issue_id'),
                        'action': 'operator_alert',
                        'budget_pressure': budget_pressure,
                        'matched_event_seqs': quota_event_seqs[-20:],
                        'evidence_refs': valid_refs,
                    })
        self.recorder.state_event(key, result, 'observer_infra_issue_checked', {'issue': issue, 'result': result})
        return result

    @staticmethod
    def _init_workspace_git(workspace: Path) -> None:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(workspace),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        completed = subprocess.run(
            ["git", "init", "-q"],
            cwd=str(workspace),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0 and not (workspace / ".git" / "HEAD").is_file():
            raise RuntimeError(
                f"git init failed in {workspace}: {completed.stderr.strip()[:400]}"
            )

    async def _provision_pi_workspaces(self, workspaces, agent_ids, *, runner_mode: str) -> dict:
        """Prepare Pi workspaces (git init, reference docs, broker socket) without duplicate containers."""
        for agent in agent_ids:
            workspace = self.run_dir / "workspaces" / agent
            workspace.mkdir(parents=True, exist_ok=True)
            if not (workspace / ".git" / "HEAD").is_file():
                await asyncio.to_thread(self._init_workspace_git, workspace)
        if self.config["workspace"].get("provision"):
            try:
                await asyncio.to_thread(workspaces._documentation)
            except RuntimeError:
                if self.config["runtime"].get("mode") != "fake":
                    raise
            broker = self.run_dir / "broker"
            broker.mkdir(exist_ok=True, mode=0o700)
            self.gateway.config["cli_broker_socket"] = str(broker / "socket")
            self.gateway.config["cli_broker_socket_advertise"] = (
                "/run/mc-broker/socket" if runner_mode == "container" else str(broker / "socket")
            )
        return {}

    def _consume_observer_outcome(self, outcome, *, expected_shutdown=False):
        """Persist reviewer health separately from game capability evaluation.

        ``supervision.observer_failure_policy`` decides whether a failed or
        unexpectedly ended Observer ends the run (fail_run, old behavior) or is
        only recorded as degraded evidence (degrade, the default). A reviewer
        failure is always recorded as ``observer_degraded=true``.
        """
        if self._observer_outcome_recorded:
            return False
        self._observer_outcome_recorded = True
        outcome = outcome if isinstance(outcome, dict) else {'status': 'infra_failed', 'reason': 'invalid Observer outcome'}
        status = outcome.get('status', 'infra_failed')
        required = self.config['experiment']['profile'] == 'paper_aligned'
        failure = status in {'model_failed', 'infra_failed', 'reliability_failed', 'resource_exhausted'}
        unexpected = not expected_shutdown and status not in {'budget_exhausted'} and not failure
        degraded = failure or unexpected
        payload = {**outcome, 'required': required, 'expected_shutdown': expected_shutdown}
        try:
            self.recorder.state_event('observer_outcome', payload, 'observer_outcome', payload, actor_id='observer')
            if degraded:
                degraded_payload = payload
                if failure and expected_shutdown:
                    degraded_payload = {**payload, 'reason': 'observer failed during expected shutdown'}
                self.recorder.state_event('observer_degraded', True, 'observer_degraded',
                                          degraded_payload, actor_id='observer')
        except Exception as exc:
            self.status = 'infra_failed'
            self._record_error('observer_outcome_record_failed', exc)
            return True
        if expected_shutdown:
            # A deliberate ending already ran the Observer down (setting
            # budget.stopped = True so in-flight loops unwind cleanly); keep
            # the run's terminal status and only record degradation evidence.
            return False
        if status == 'budget_exhausted':
            if (self.budget is not None
                    and getattr(self.budget, 'stopped', False)
                    and hasattr(self.budget, 'is_exhausted')
                    and not self.budget.is_exhausted()):
                self.status = 'stopped'
            else:
                self.status = 'budget_exhausted'
            return True
        if degraded:
            if self.observer_failure_policy == 'fail_run' and required:
                self.status = 'model_failed' if status == 'model_failed' else 'infra_failed'
                return True
            return False
        return False

    # ---- long-run stability helpers -------------------------------------

    def _web_config(self, agent):
        """Web config with the team Budget attached for in-process agents."""
        return _BudgetedWebConfig(self.config.get("web", {}), self.budget, agent)

    def _active_wall_seconds(self, already_elapsed, start, now):
        """Wall seconds excluding every operator pause window."""
        current_pause = 0.0
        if self._paused_started is not None:
            current_pause = max(0.0, now - self._paused_started)
        return already_elapsed + (now - start) - self._paused_total - current_pause

    def _pause_clock(self):
        if self._paused_started is not None:
            return
        self._paused_started = time.monotonic()
        if self.budget is not None:
            try:
                self.budget.pause()
            except Exception as exc:
                self._record_error('budget_pause_failed', exc)

    def _sync_gateway_deadline(self):
        if self.gateway is not None and self.budget is not None and hasattr(self.gateway, 'sync_run_deadline'):
            deadline = (
                self.budget.effective_deadline()
                if hasattr(self.budget, 'effective_deadline')
                else getattr(self.budget, 'deadline', None)
            )
            if deadline is not None:
                self.gateway.sync_run_deadline(deadline=deadline)

    def _resume_clock(self):
        if self._paused_started is None:
            return
        now = time.monotonic()
        self._paused_total += max(0.0, now - self._paused_started)
        self._paused_started = None
        if self.budget is not None:
            try:
                self.budget.resume()
            except Exception as exc:
                self._record_error('budget_resume_failed', exc)
        self._sync_gateway_deadline()

    @staticmethod
    def _task_agent(task):
        name = task.get_name()
        return name if isinstance(name, str) and name else "unknown"

    def _normalise_agent_outcome(self, task):
        """Return (agent, outcome, event_kind); never re-raise task failures."""
        agent = self._task_agent(task)
        if task.cancelled():
            return agent, {"agent_id": agent, "status": "infra_failed",
                           "error": "CancelledError", "cancelled": True}, "agent_task_cancelled"
        exception = task.exception()
        if exception is not None:
            return agent, {"agent_id": agent, "status": "infra_failed",
                           "error": type(exception).__name__, "crashed": True}, "agent_task_crashed"
        result = task.result()
        if not isinstance(result, dict):
            return agent, {"agent_id": agent, "status": "infra_failed",
                           "error": "invalid agent task result", "crashed": True}, "agent_task_crashed"
        result = dict(result)
        result.setdefault("agent_id", agent)
        return agent, result, None

    def _record_agent_degraded(self, agent, outcome):
        payload = {"agent_id": agent, "status": outcome.get("status"),
                   "error": outcome.get("error"), "turns": outcome.get("turns"),
                   "policy": self.agent_failure_policy}
        try:
            self.recorder.state_event("agent_degraded:" + agent, payload, "agent_degraded",
                                      payload, actor_id=agent)
        except Exception:
            pass

    def _reap_agent_tasks(self, tasks, observer=None):
        """Reap every completed player task exactly once.

        Under ``isolate`` a failed agent is recorded as degraded and the run
        continues; under ``fail_run`` the first model/infra failure (or crashed/
        cancelled task) asks the main loop to break, preserving old behavior.
        """
        for task in tasks:
            if not task.done():
                continue
            agent = self._task_agent(task)
            if agent in self._reaped_agent_tasks:
                continue
            self._reaped_agent_tasks.add(agent)
            try:
                agent, outcome, error_kind = self._normalise_agent_outcome(task)
            except Exception as exc:  # defensive: never raise out of the main loop
                agent = self._task_agent(task)
                outcome = {"agent_id": agent, "status": "infra_failed",
                           "error": type(exc).__name__, "crashed": True}
                error_kind = "agent_task_crashed"
            if error_kind:
                try:
                    self.recorder.append(error_kind, outcome, actor_id=agent)
                except Exception:
                    pass
            self._agent_outcomes[agent] = outcome
            status = str(outcome.get("status") or "unknown")
            if self.agent_failure_policy == "isolate":
                if error_kind or status in DEGRADED_AGENT_STATUSES:
                    self._record_agent_degraded(agent, outcome)
                    if self.gateway is not None and hasattr(self.gateway, "close_agent_session"):
                        try:
                            loop = asyncio.get_running_loop()
                            iso_task = loop.create_task(
                                self.gateway.close_agent_session(agent, reason=f"agent_{status}"),
                                name=f"isolate-disconnect-{agent}",
                            )
                            self._isolate_tasks.add(iso_task)
                            iso_task.add_done_callback(self._isolate_tasks.discard)
                        except RuntimeError:
                            pass
                    if observer is not None and hasattr(observer, "wakeup"):
                        try:
                            observer.wakeup({'kind': 'agent_degraded', 'agent_id': agent,
                                             'status': status})
                        except Exception:
                            pass
            elif error_kind or status in FATAL_AGENT_STATUSES:
                self._fail_run_triggered = True
                return True
        return False

    def _legacy_final_status(self, outcomes, result):
        """The pre-isolation status mapping, kept for fail_run compatibility."""
        statuses = {x.get("status") for x in outcomes if isinstance(x, dict)}
        if any(isinstance(x, BaseException) and not isinstance(x, asyncio.CancelledError)
               for x in outcomes) or "infra_failed" in statuses:
            return "infra_failed"
        if "model_failed" in statuses:
            return "model_failed"
        if result["status"] in {"succeeded", "diagnostic_pass"}:
            return result["status"]
        if "budget_exhausted" in statuses or time.monotonic() >= self.budget.deadline:
            return "budget_exhausted"
        if statuses == {"stalled"}:
            return "stalled"
        if statuses == {"turns_exhausted"}:
            return "not_succeeded"
        return "not_succeeded"

    def _isolated_final_status(self, outcomes, result):
        """Status mapping for ``agent_failure_policy=isolate``.

        When every player ends in a degraded state the run reports the aggregate
        failure kind: all-model failures => model_failed, any infra/reliability
        failure => infra_failed, only bounded endings => completed.
        """
        statuses = set()
        for item in outcomes:
            if isinstance(item, dict):
                statuses.add(str(item.get("status") or "unknown"))
            elif isinstance(item, BaseException):
                statuses.add("infra_failed")
        if not statuses:
            return None
        # Preserve a verified deterministic success/diagnostic evaluation before
        # collapsing to budget_exhausted or degraded endings — deliberate
        # shutdown sets budget.stopped=True so in-flight agents may exit with
        # budget_exhausted while unwinding after a verified win.
        if result["status"] in {"succeeded", "diagnostic_pass"}:
            return result["status"]
        budget_deliberately_stopped = (
            self.budget is not None
            and getattr(self.budget, "stopped", False)
            and hasattr(self.budget, "is_exhausted")
            and not self.budget.is_exhausted()
        )
        # The team budget is shared: one agent hitting genuine budget exhaustion
        # means the run ended for budget reasons, not that the remaining team
        # failed on its own.
        if "budget_exhausted" in statuses and not budget_deliberately_stopped:
            return "budget_exhausted"
        failures = statuses - {"turns_exhausted", "stalled", "stopped", "budget_exhausted"}
        if all(status in DEGRADED_AGENT_STATUSES for status in statuses):
            if not failures:
                return "completed"
            if failures <= {"model_failed"}:
                return "model_failed"
            return "infra_failed"
        if self.budget is not None and (
            self.budget.is_exhausted()
            if hasattr(self.budget, "is_exhausted")
            else time.monotonic() >= self.budget.deadline
        ):
            return "budget_exhausted"
        if not failures:
            return "completed"
        if failures <= {"model_failed"}:
            return "model_failed"
        return "infra_failed"

    async def _collect(self, collector, server, baseline=False, flush=True):
        if flush:
            try:
                await server.save()
            except RuntimeError as exc:
                raise RuntimeUnavailable("world save unavailable: " + str(exc)[:1000]) from exc
        world = self.config["server"].get("world_dir")
        if world:
            player_ids = [str(uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + agent).encode()).digest(), version=3)) for agent in self.config["agents"]["ids"]]
            await self._copy_safely(collector.collect_world, world, world_epoch=self.gateway.world_epoch, baseline=baseline, player_ids=player_ids)
        await self._collect_logs(collector)

    async def _collect_logs(self,collector,*,final=False):
        log=self.config['server'].get('log_path')
        if log and Path(log).exists():
            deadline=time.monotonic()+self.config['server']['control_timeout_s']
            while True:
                await self._copy_safely(collector.collect_log, log, world_epoch=self.gateway.world_epoch,
                                       source_timezone=self.config['server']['log_timezone'],final=final)
                if not final:break
                status=await self._copy_safely(collector.log_status,log)
                if status.get('pending_bytes')==0:break
                if time.monotonic()>=deadline:
                    raise RuntimeError('final server log collection deadline exceeded with unarchived bytes')
        elif final and log:
            self.recorder.append('server_log_unavailable',{'path':log,'final':True})

    def _evaluation(self, final=False):
        result = evaluate(self.run_dir, self.config["experiment"]["task"]) if final else self.evaluator.evaluate()
        if (self.config["runtime"]["mode"] == "fake" or self.config["model"]["kind"] == "fake") and result.get("capability_success"):
            result = {**result, "status": "diagnostic_pass", "capability_success": None, "diagnostic_only": True}
        return result

    def _record_error(self, kind, exc):
        try:
            self.recorder.append(kind, {"type": type(exc).__name__, "message": str(exc)[:4000]})
        except Exception:
            try:
                atomic_json(self.run_dir / "emergency.json", {"status": "infra_failed", "kind": kind, "error": str(exc)[:1000], "pid": os.getpid()})
            except OSError:
                pass

    async def _resource_guard(self):
        import shutil
        next_sample = 0
        last_full_scan = -300.0
        while True:
            now = time.monotonic()
            full_scan = now - last_full_scan >= 300
            if full_scan:
                last_full_scan = now
            status = await self._copy_safely(self.recorder.storage_status, full=full_scan)
            resources = {'python_rss_bytes': None, 'sampled_at': datetime.now(timezone.utc).isoformat()}
            try:
                memory = next(line for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('VmRSS:'))
                resources = {'python_rss_bytes': int(memory.split()[1]) * 1024, 'sampled_at': datetime.now(timezone.utc).isoformat()}
                await self._copy_safely(self.recorder.set_state, 'resources', resources)
            except (OSError, StopIteration):
                pass
            world = self.config["server"].get("world_dir")
            if world:
                path = Path(world)
                while not path.exists() and path != path.parent:
                    path = path.parent
                status["world_free_bytes"] = shutil.disk_usage(path).free
                if status["world_free_bytes"] < self.config.get("storage", {}).get("min_free_disk_bytes", 268435456):
                    status["limit_exceeded"] = True
            await self._copy_safely(self.recorder.set_state, "storage", status)
            # Long runs must surface quota pressure before the hard stop, so an
            # operator can archive or raise the cap while the experiment runs.
            limit_bytes = int(self.config.get("storage", {}).get("max_run_bytes") or 107374182400)
            measured = int(status.get("measured_run_bytes") or 0)
            for fraction in (0.5, 0.75, 0.9):
                if measured < limit_bytes * fraction:
                    continue
                alert_key = f"storage_alert:{int(fraction * 100)}"
                if await self._copy_safely(self.recorder.get_state, alert_key, False):
                    continue
                await self._copy_safely(self.recorder.append, 'storage_alert', {
                    'fraction': fraction, 'measured_run_bytes': measured,
                    'max_run_bytes': limit_bytes,
                    'free_disk_bytes': status.get('free_disk_bytes'),
                    'world_free_bytes': status.get('world_free_bytes')},
                    world_epoch=self.gateway.world_epoch if self.gateway else 0)
                await self._copy_safely(self.recorder.set_state, alert_key, True)
            if status["limit_exceeded"]:
                raise StorageLimitError("run quota or filesystem free-space reserve exceeded")
            now = time.monotonic()
            if now >= next_sample:
                budget = self.budget.state if self.budget else {}
                worker_rss = {}
                if self.gateway:
                    for agent, session in self.gateway.sessions.items():
                        value = session.get('worker_rss_bytes')
                        if isinstance(value, int) and value >= 0:
                            worker_rss[agent] = value
                sample = {**resources, 'storage': status, 'worker_rss_bytes': worker_rss,
                    'budget': {key: budget.get(key) for key in ('calls', 'input_tokens', 'output_tokens', 'cost_usd', 'unknown_usage_calls')},
                    'source': 'supervisor', 'measurement': 'supervisor_python_rss_not_worker_or_server_memory'}
                await self._copy_safely(self.recorder.append, 'resource_sample', sample,
                    world_epoch=self.gateway.world_epoch if self.gateway else 0)
                next_sample = now + self.config.get('supervision', {}).get('resource_sample_interval_s', 10)
            await asyncio.sleep(self.config.get("supervision", {}).get("resource_check_interval_s", 5))

    async def _stop_wedged_server(self, server):
        """Stop a running managed server container whose readiness probe fails."""
        ready = False
        if hasattr(server, "ready"):
            try:
                await server.ready()
                ready = True
            except Exception:
                ready = False
        if ready:
            return
        running = True
        if hasattr(server, "_docker"):
            try:
                state = await server._docker("inspect", "--format", "{{.State.Running}}", server.container)
                running = state.strip() == "true"
            except Exception:
                running = True
        if not running:
            return
        stopped = False
        if hasattr(server, "stop"):
            try:
                await server.stop(timeout_s=min(float(getattr(server, "timeout_s", 90)), 30.0))
                stopped = True
            except TypeError:
                try:
                    await server.stop()
                    stopped = True
                except Exception as exc:
                    self._record_error("wedged_server_graceful_stop_failed", exc)
            except Exception as exc:
                self._record_error("wedged_server_graceful_stop_failed", exc)
        if not stopped and hasattr(server, "_docker"):
            timeout = min(float(getattr(server, "timeout_s", 90)), 45.0)
            await server._docker(
                "stop", "--time", str(max(1, min(30, int(timeout - 2)))),
                server.container, timeout_s=timeout,
            )
            state = await server._docker("inspect", "--format", "{{.State.Running}}", server.container, timeout_s=10)
            if state.strip() != "false":
                raise RuntimeError("Wedged Minecraft container is still running after stop")
            self.recorder.append("world_stopped", {"container": server.container, "reason": "wedged_server_recovery"})

    async def _recover_runtime(self, server, collector):
        settings = self.config.get("supervision", {})
        recoveries = self.recorder.get_state("runtime_recoveries", 0)
        if recoveries >= settings.get("max_recoveries", 20):
            raise RuntimeUnavailable("total runtime recovery limit exhausted")
        self.recorder.set_state("runtime_recoveries", recoveries + 1)
        self.budget.admission.clear()
        self.gateway.admission.clear()
        self.status = "recovering"
        self.recorder.set_state("status", self.status)
        last = None
        for attempt in range(settings.get("recovery_attempts", 3)):
            try:
                self.recorder.append("runtime_recovery_started", {"attempt": attempt + 1, "reason": str(self.gateway.fault)[:1000]})
                # The managed server may rotate latest.log on restart. Drain the
                # pre-crash tail before stopping/starting it so recovery does not
                # manufacture a server_log_gap and lose authoritative chat/deaths.
                try:
                    await self._collect_logs(collector)
                except Exception as exc:
                    self._record_error("pre_recovery_log_collection_failed", exc)
                self._sync_gateway_deadline()
                if server.container:
                    self.sessions_fenced = True
                    await self.gateway.fence_with_cleanup()
                    await self._stop_wedged_server(server)
                    await self._reconcile_world(server)
                    await server.start()
                    await self.gateway.reset_world(already_fenced=True, paused=True)
                    self.sessions_fenced = False
                else:
                    self.sessions_fenced = True
                    await self.gateway.recover(paused=True)
                    self.sessions_fenced = False
                await self._collect(collector, server)
                await self.gateway.resume_sessions()
                self.gateway.admission.set()
                self.budget.admission.set()
                self.status = "running"
                self.recorder.set_state("status", self.status)
                self.recorder.append("runtime_recovery_completed", {"attempt": attempt + 1}, world_epoch=self.gateway.world_epoch)
                return
            except RuntimeReliabilityError:
                raise
            except Exception as exc:
                last = exc
                self._record_error("runtime_recovery_failed", exc)
                if attempt + 1 < settings.get("recovery_attempts", 3):
                    await asyncio.sleep(min(settings.get("recovery_max_s", 30), settings.get("recovery_base_s", 1) * 2 ** attempt))
        raise RuntimeUnavailable("bounded runtime recovery exhausted") from last

    async def run(self):
        self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = (self.run_dir / ".supervisor.lock").open("a")
        ownership = RuntimeOwnership(self.config["runtime"], self.config["server"])
        tasks, models, outcomes = [], [], []
        memory = guard = operation = log_guard = observer_task = observer = workspaces = None
        server = collector = None
        paths, result = {}, {"status": "not_succeeded", "capability_success": False}
        already_elapsed, start = 0, time.monotonic()
        owned = runtime_started = config_migrated = False
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("this run already has a live supervisor") from None
            manifest_path = self.run_dir / "manifest.json"
            if manifest_path.exists() and not self.resume:
                raise ValueError("run directory already exists; resume it or choose a new directory")
            if self.resume:
                if not manifest_path.exists():
                    raise ValueError("cannot resume a directory without manifest.json")
                saved_config = json.loads(manifest_path.read_text())["config"]
                if validate_config(saved_config) != self.config:
                    raise ValueError("resumed run configuration must match its frozen manifest")
                config_migrated = saved_config != self.config
            else:
                atomic_json(manifest_path, self._manifest())
            self.recorder = Recorder(self.run_dir, limits=self.config.get("storage"))
            if config_migrated:
                self.recorder.append("config_defaults_migrated", {"reason": "new bounded runtime defaults added; original frozen values retained", "wall_deadline_origin": "manifest.created_at if no persisted deadline"})
            self.recorder.interrupt_controls()
            self.recorder.set_state("supervisor_pid", os.getpid())
            self.recorder.set_state("status", "starting")
            already_elapsed = self.recorder.get_state("active_wall_seconds", 0)
            self.budget = Budget(
                self.config["budgets"],
                self.recorder,
                max_output_tokens=self.config["model"]["max_output_tokens"],
                max_request_bytes=self.config["model"].get("max_request_bytes"),
            )
            agents = self.config["agents"]["ids"]
            gateway_runtime_cfg = {
                **self.config["runtime"],
                "paper_single_program": bool(self.config["agents"].get("paper_single_program", False)),
            }
            self.gateway = ExecutionGateway(gateway_runtime_cfg, self.recorder, agents, self.run_dir)
            engine = self._container_engine()
            self._resolved_container_engine = engine
            server = ServerControl(self.config["server"], self.recorder, engine=engine)
            self._observer_server = server
            collector = ServerEvidenceCollector(self.run_dir, self.recorder)
            self.evaluator = IncrementalEvaluator(self.run_dir, self.config["experiment"]["task"])
            ownership.acquire()
            owned = True
            memory = MemoryStore(self.run_dir / "memory", self.recorder, shared_enabled=self.config["collaboration"]["shared_memory"])
            if self.budget.stop_requested():
                raise BudgetExhausted("saved wall-time deadline has expired; no new sessions started")
            world = self.config["server"].get("world_dir")
            if world:
                await self._reconcile_world(server)
            if self.resume and server.container:
                await server.start()
            # World/config admission must happen BEFORE fencing live bot
            # sessions. A stale marker or an occupied world should fail without
            # deleting another run's sessions; only a validated new run may
            # fence the runtime URLs.
            environment = await self._copy_safely(inspect_environment, self.config, run_id=self.recorder.run_id, resume=self.resume)
            self.recorder.set_state('effective_environment', environment)
            self.recorder.append('effective_environment_verified', environment)
            manifest = json.loads(manifest_path.read_text())
            manifest['effective_environment'] = environment
            atomic_json(manifest_path, manifest)
            if self.config["runtime"].get("url") or self.config["runtime"].get("urls"):
                await self.gateway.fence_with_cleanup()
            self._sync_gateway_deadline()
            workspaces = WorkspaceProvisioner(self.config['workspace'], self.run_dir, run_id=self.recorder.run_id, engine=engine)
            workspace_agents = agents + (['observer'] if self.config['observer']['mode'] == 'llm' else [])
            runner_mode = self.config['runtime'].get('runner_mode', 'inprocess')
            runner_runtime = self.config['runtime'].get('runner_runtime', 'python')
            if runner_runtime in {'pi', 'codex', 'dsh'} and runner_mode in {'process', 'container'}:
                coding_containers = await self._provision_pi_workspaces(
                    workspaces, workspace_agents, runner_mode=runner_mode)
            else:
                coding_containers = await workspaces.provision(workspace_agents)
                if coding_containers:
                    self.gateway.config['cli_broker_socket'] = str(self.run_dir / 'broker' / 'socket')
                    self.gateway.config['cli_broker_socket_advertise'] = '/run/mc-broker/socket'
            source_epoch = self.gateway.world_epoch
            self.gateway.world_epoch += int(self.resume)
            self.recorder.set_state("world_epoch", self.gateway.world_epoch)
            if self.resume:
                lineage = {"source_world_epoch": source_epoch}
                self.recorder.append("world_restored", {"requires_reobservation": True, "globals_lost": True, "rollback": False, **lineage}, world_epoch=self.gateway.world_epoch)
                self.gateway.announce_restored(**lineage)
            guard = asyncio.create_task(self._resource_guard(), name="storage-guard")
            await self.gateway.start(paused=True)
            runtime_started = True
            runtime_health = {}
            for agent in agents:
                runtime_health[agent] = await self.gateway._request('GET', '/health', agent_id=agent)
            environment['runtime_health'] = runtime_health
            environment['runner_mode'] = self.config['runtime'].get('runner_mode', 'inprocess')
            environment['runner_runtime'] = self.config['runtime'].get('runner_runtime', 'python')
            environment['runner_egress'] = _effective_runner_egress(self.config)
            environment['deployment'] = await capture_deployment(self.config, dict(self.gateway.sessions), coding_containers, run_id=self.recorder.run_id)
            self.recorder.append('deployment_provenance_verified', environment['deployment'])
            if not self.config['web']['enabled'] or (
                self.config['web'].get('mode', 'bridge') != 'deepseek_native'
                and not self.config['web'].get('search_url')
            ):
                environment.setdefault('deviations', []).append('web_search_unconfigured')
            if self.config['observer']['mode'] != 'llm':
                environment.setdefault('deviations', []).append('rules_observer')
            self.recorder.set_state('effective_environment', environment)
            manifest['effective_environment'] = environment
            manifest['agent_interfaces'] = {}
            atomic_json(manifest_path, manifest)  # Deployment evidence is durable before model construction.
            await self._collect(collector, server, baseline=not self.resume)
            await self.gateway.resume_sessions()
            self.recorder.set_state("world_frozen", False)
            self.recorder.append("run_resumed" if self.resume else "run_started", {"agents": agents, "mode": self.config["runtime"]["mode"]}, world_epoch=self.gateway.world_epoch)
            log_guard = asyncio.create_task(self._log_guard(collector), name='server-log-collector')
            runner_mode = self.config["runtime"].get("runner_mode", "inprocess")
            if runner_mode in {"process", "container"}:
                tasks, observer_task, observer = await self._start_runner_agents(
                    agents, manifest, manifest_path, coding_containers, memory)
            else:
                for agent in agents:
                    model = build_model(self.config["model"])
                    models.append(model)
                    agent_config = {**self.config["agents"], "agent_id": agent, "peers": [x for x in agents if x != agent], "goal": self.config["experiment"]["goal"],
                        'profile': self.config['experiment']['profile'], 'lifecycle': self.config['runtime']['lifecycle'], 'web': self._web_config(agent),
                        "shared_memory": self.config["collaboration"]["shared_memory"],
                        "game_chat": self.config["collaboration"]["game_chat"], "chat_delivery": self.config["collaboration"].get("chat_delivery", "events"), "model_request_timeout_s": self.config["agents"].get("model_request_timeout_s", self.config["model"]["timeout_s"] + 5),
                        "program_timeout_ms": int(self.config["runtime"]["program_timeout_default_s"] * 1000),
                        "leftover_policy": self.config["runtime"].get("leftover_policy", "reset"), "paper_tight_interface": self.config["agents"].get("paper_tight_interface", False)}
                    if agent in coding_containers:
                        agent_config.update(shell_enabled=True, shell_container=coding_containers[agent], shell_env=self.gateway.cli_environment(agent))
                    loop = AgentLoop(agent_config, self.run_dir, self.recorder, self.gateway, model, self.budget, memory, container_engine=engine)
                    manifest['agent_interfaces'][agent] = {'prompt_sha256': hashlib.sha256(loop.messages[0]['content'].encode()).hexdigest(),
                        'tools_sha256': hashlib.sha256(json.dumps(loop.schemas, sort_keys=True).encode()).hexdigest()}
                    tasks.append(asyncio.create_task(loop.run(), name=agent))
                if self.config['observer']['mode'] == 'llm':
                    from .observer.agent import ObserverAgent
                    observer_model = build_model(self.config['model'])
                    models.append(observer_model)
                    observer_config = {**self.config['agents'], **self.config['observer'],
                                       'profile': self.config['experiment']['profile'],
                                       'web': self._web_config('observer'),
                                       'shared_memory': self.config['collaboration']['shared_memory'],
                                       'lifecycle': self.config['runtime']['lifecycle']}
                    if 'observer' in coding_containers:
                        observer_config.update(shell_enabled=True, shell_container=coding_containers['observer'])
                    observer = ObserverAgent(observer_config, self.run_dir, self.recorder, observer_model, self.budget, infra_callback=self._observer_infra_issue, container_engine=engine)
                    manifest['agent_interfaces']['observer'] = {'prompt_sha256': hashlib.sha256(observer.messages[0]['content'].encode()).hexdigest(),
                        'tools_sha256': hashlib.sha256(json.dumps(observer.schemas, sort_keys=True).encode()).hexdigest()}
                    observer_task = asyncio.create_task(observer.run(), name='observer')
                    self.recorder.set_state('observer_outcome', None)
                    self.recorder.state_event('observer_degraded', False, 'observer_started', {'mode': 'llm', 'required': self.config['experiment']['profile'] == 'paper_aligned'})
            atomic_json(manifest_path, manifest)
            self.status = "running"
            self.recorder.set_state("status", self.status)
            settings = self.config.get("supervision", {})
            next_save = time.monotonic() + self.config["server"]["save_interval_s"]
            next_eval = next_heartbeat = time.monotonic()
            next_server_check = time.monotonic() + 30
            while not all(task.done() for task in tasks):
                now = time.monotonic()
                if guard.done():
                    guard.result()
                if log_guard.done():
                    log_guard.result()
                if observer_task and observer_task.done() and not self._observer_outcome_recorded:
                    if observer_task.cancelled():
                        observer_outcome = {'status': 'interrupted', 'reason': 'Observer unexpectedly cancelled'}
                    elif observer_task.exception():
                        observer_outcome = {'status': 'infra_failed', 'error': type(observer_task.exception()).__name__}
                    else:
                        observer_outcome = observer_task.result()
                    if self._consume_observer_outcome(observer_outcome):
                        break
                if self._reap_agent_tasks(tasks, observer):
                    break
                if operation and operation.done():
                    try:
                        operation.result()
                    except RuntimeUnavailable as exc:
                        self.gateway.fault = exc
                        # Do not spin: bounded recovery failures get a backoff
                        # window, and a total-limit failure stops automatic
                        # recovery so operator pause/stop controls can apply.
                        settings = self.config.get("supervision", {})
                        recoveries = self.recorder.get_state("runtime_recoveries", 0)
                        if ("total runtime recovery limit exhausted" in str(exc)
                                or recoveries >= settings.get("max_recoveries", 20)):
                            self._runtime_recovery_exhausted = True
                        else:
                            self._next_recovery_at = time.monotonic() + min(
                                float(settings.get("recovery_max_s", 30)), 30.0)
                    operation = None
                if now >= next_heartbeat:
                    await asyncio.to_thread(self.recorder.set_state, "active_wall_seconds",
                                            self._active_wall_seconds(already_elapsed, start, now))
                    next_heartbeat = now + 1
                control = await asyncio.to_thread(self.recorder.claim_control)
                if control:
                    if control["command"] == "stop":
                        self.budget.stopped = True
                        self.recorder.finish_control(control["control_id"], "applied", {"status": "stopped"})
                    elif operation:
                        # Pause/freeze is an operator override even while a
                        # runtime-recovery/server-health task is in flight: set
                        # the paused gate, cancel that automatic operation and
                        # apply the control immediately.
                        if (control["command"] in {"pause", "freeze"}
                                and operation.get_name() in {"runtime-recovery",
                                                             "server-health"}):
                            self.paused = True
                            operation.cancel()
                            try:
                                await operation
                            except BaseException:
                                pass
                            operation = None
                            operation = asyncio.create_task(
                                self._apply_control(control, server, collector),
                                name="operator-maintenance")
                        else:
                            self.recorder.finish_control(
                                control["control_id"], "failed",
                                {"error": "maintenance operation already in progress"})
                    else:
                        operation = asyncio.create_task(
                            self._apply_control(control, server, collector),
                            name="operator-maintenance")
                if self.budget.stop_requested():
                    self.status = (
                        "budget_exhausted"
                        if (hasattr(self.budget, "is_exhausted") and self.budget.is_exhausted())
                        else ("stopped" if self.budget.stopped else "budget_exhausted")
                    )
                    break
                if (self.paused and not self.frozen and not operation
                        and self._quota_auto_resume_at is not None
                        and now >= self._quota_auto_resume_at):
                    self._quota_auto_resume_at = None
                    try:
                        if self.gateway is not None and not self.sessions_fenced and hasattr(self.gateway, "resume_sessions"):
                            await self.gateway.resume_sessions()
                        if self.budget is not None and hasattr(self.budget, "admission"):
                            self.budget.admission.set()
                        if self.gateway is not None and hasattr(self.gateway, "admission"):
                            self.gateway.admission.set()
                        self._resume_clock()
                        self.paused = False
                        self.status = "running"
                        self.recorder.set_state("status", self.status)
                        self.recorder.append("quota_pause_resumed", {"automatic": True})
                    except Exception as exc:
                        self._record_error("quota_auto_resume_failed", exc)
                if (not operation and not self.frozen and not self.paused
                        and not self._runtime_recovery_exhausted
                        and self.gateway.fault and now >= self._next_recovery_at):
                    if isinstance(self.gateway.fault, RuntimeReliabilityError):
                        raise self.gateway.fault
                    operation = asyncio.create_task(
                        self._recover_runtime(server, collector),
                        name="runtime-recovery")
                if (not operation and not self.frozen and not self.paused
                        and server.container and now >= next_server_check):
                    async def check_server():
                        try:
                            await server.ready()
                        except Exception as exc:
                            self.gateway.fault = RuntimeUnavailable(f"server readiness failed: {exc}")
                    operation = asyncio.create_task(check_server(), name="server-health")
                    next_server_check = now + 30
                if not operation and not self.frozen and now >= next_save:
                    operation = asyncio.create_task(self._collect(collector, server), name="periodic-evidence")
                    next_save = now + self.config["server"]["save_interval_s"]
                if now >= next_eval:
                    result = await asyncio.to_thread(self._evaluation)
                    self.recorder.set_state('evaluation', result)
                    next_eval = now + settings.get("evaluation_interval_s", 2)
                    if result["status"] == "succeeded":
                        if not self.recorder.get_state('first_success'):
                            self.recorder.set_state('first_success', result)
                            self.recorder.append('first_success_verified', result)
                            if observer:
                                observer.wakeup({'kind': 'success_candidate', 'evaluation': result})
                        if self.config['experiment']['stop_on_success']:
                            self.status = "succeeded"
                            break
                await asyncio.sleep(settings.get("poll_interval_s", .2))
            # Reap the final completions that arrived during the last sleep. This
            # also applies the isolate policy to the last finished agent.
            self._reap_agent_tasks(tasks, observer)
            if self.status == "running":
                self.status = "completed"
        except asyncio.CancelledError:
            self.status = "stopped"
        except Exception as exc:
            if self.recorder is None:
                raise
            self.status = "budget_exhausted" if isinstance(exc, BudgetExhausted) else "resource_exhausted" if isinstance(exc, StorageLimitError) else "reliability_failed" if isinstance(exc, RuntimeReliabilityError) else "infra_failed"
            self._record_error("infrastructure_error", exc)
        finally:
            try:
                if self.budget:
                    self.budget.stopped = True
                    self.budget.admission.set()
                if self.gateway:
                    self.gateway.admission.clear()
                if observer:
                    observer.stop()
                # Deliberate endings get a bounded grace period for in-flight model
                # calls to settle. Cancelling immediately recorded them as unknown
                # usage and made the final token/cost totals null even after a win.
                shutdown_grace = float(self.config.get("supervision", {}).get("shutdown_timeout_s", 30))
                deliberate = self.status in {"succeeded", "stopped", "budget_exhausted", "completed"}
                if self.runners is not None:
                    try:
                        await self.runners.stop(grace=shutdown_grace if deliberate else min(shutdown_grace, 15))
                    except Exception as exc:
                        self.status = "infra_failed"
                        self._record_error("runner_shutdown_failed", exc)
                if self._model_forwarder is not None:
                    try:
                        await asyncio.to_thread(self._model_forwarder.stop)
                    except Exception as exc:
                        self._record_error("model_forwarder_cleanup_failed", exc)
                    self._model_forwarder = None
                if deliberate and observer_task and not observer_task.done():
                    await asyncio.wait({observer_task}, timeout=shutdown_grace)
                if observer_task:
                    if not observer_task.done():
                        observer_task.cancel()
                    await asyncio.gather(observer_task, return_exceptions=True)
                    if not self._observer_outcome_recorded:
                        # A natural Observer exit during a deliberate shutdown
                        # (operator stop, wall deadline, success) is expected;
                        # only an exit while the run should continue is a fault.
                        # The soak race: the Observer sees budget.stop_requested()
                        # and exits by itself before this cancellation, which used
                        # to be misclassified as unexpected -> infra_failed.
                        expected_observer_shutdown = (
                            observer_task.cancelled()
                            or self.budget.stop_requested()
                            or self.status in {
                                'succeeded', 'diagnostic_pass', 'stopped', 'budget_exhausted',
                                'completed', 'infra_failed', 'model_failed',
                                'reliability_failed', 'resource_exhausted',
                            })
                        if observer_task.cancelled():
                            observer_outcome = {'status': 'stopped', 'reason': 'Supervisor shutdown',
                                                'turns': observer.turns if observer is not None else None}
                        elif observer_task.exception():
                            observer_outcome = {'status': 'infra_failed', 'error': type(observer_task.exception()).__name__}
                            expected_observer_shutdown = False
                        else:
                            observer_outcome = observer_task.result()
                        self._consume_observer_outcome(observer_outcome, expected_shutdown=expected_observer_shutdown)
                if log_guard:
                    log_guard.cancel()
                    await asyncio.gather(log_guard, return_exceptions=True)
                if deliberate and tasks:
                    pending_agents = [task for task in tasks if not task.done()]
                    if pending_agents:
                        # Agents already observe budget.stop_requested() at their
                        # next boundary; let a current model call settle so the
                        # report keeps known usage, then cancel the remainder.
                        await asyncio.wait(pending_agents, timeout=shutdown_grace)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if operation:
                    # _copy_safely waits for its thread before propagating cancellation.
                    if operation.get_name() not in {"periodic-evidence", "server-health"}:
                        operation.cancel()
                    try:
                        await asyncio.shield(operation)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        self._record_error("maintenance_failed", exc)
                        self.status = "infra_failed"
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    try:
                        outcomes = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), self.config.get("supervision", {}).get("shutdown_timeout_s", 30))
                    except asyncio.TimeoutError as exc:
                        self.status = "infra_failed"
                        self._record_error("agent_shutdown_timeout", exc)
                if guard:
                    if guard.done() and not guard.cancelled() and guard.exception():
                        guard_error = guard.exception()
                        self.status = "resource_exhausted" if isinstance(guard_error, StorageLimitError) else "infra_failed"
                        self._record_error("resource_guard_failed", guard_error)
                    guard.cancel()
                    await asyncio.gather(guard, return_exceptions=True)
                if self.budget:
                    recover_pending = getattr(self.budget, "recover_all_pending", None)
                    if recover_pending is not None:
                        try:
                            # Any in-flight model admission that outlived the
                            # bounded shutdown grace must not remain pending.
                            await recover_pending()
                        except Exception as exc:
                            self._record_error("budget_cleanup_failed", exc)
                if self._isolate_tasks:
                    pending_isolate = [task for task in list(self._isolate_tasks) if not task.done()]
                    if pending_isolate:
                        done_iso, remaining_iso = await asyncio.wait(pending_isolate, timeout=15)
                        for task in remaining_iso:
                            task.cancel()
                        if remaining_iso:
                            await asyncio.gather(*remaining_iso, return_exceptions=True)
                        if done_iso:
                            await asyncio.gather(*done_iso, return_exceptions=True)
                    self._isolate_tasks.clear()
                if self.gateway:
                    try:
                        await self.gateway.close(fence=owned)
                    except Exception as exc:
                        self.status = "infra_failed"
                        self._record_error("cleanup_failed", exc)
                if owned and runtime_started and collector and not self.frozen:
                    try:
                        await self._collect(collector, server)
                    except Exception as exc:
                        self.status = "infra_failed"
                        self._record_error("evidence_collection_failed", exc)
                if owned and collector:
                    try:
                        # Drain bounded chunks even when the world is frozen or
                        # its final save failed. Partial EOF remains raw evidence
                        # with an incomplete marker, never a normalized fact.
                        await self._collect_logs(collector,final=True)
                    except Exception as exc:
                        self.status='infra_failed'
                        self._record_error('server_log_collection_failed',exc)
                for model in models:
                    close = getattr(model, "aclose", None)
                    if close:
                        try:
                            await asyncio.wait_for(close(), 5)
                        except Exception as exc:
                            self._record_error("model_cleanup_failed", exc)
                if workspaces:
                    try:
                        await workspaces.close()
                    except Exception as exc:
                        self.status = 'infra_failed'
                        self._record_error('workspace_cleanup_failed', exc)
                if self.recorder:
                    try:
                        result = await asyncio.to_thread(self._evaluation, True) if hasattr(self, "evaluator") else result
                        if self.status not in {"infra_failed", "model_failed", "reliability_failed", "resource_exhausted", "stopped", "budget_exhausted", "succeeded", "diagnostic_pass"}:
                            if self.agent_failure_policy == "isolate":
                                computed = self._isolated_final_status(outcomes, result)
                                if computed is None:
                                    computed = self._legacy_final_status(outcomes, result)
                            else:
                                computed = self._legacy_final_status(outcomes, result)
                            self.status = computed
                        self.recorder.set_state("active_wall_seconds",
                                                self._active_wall_seconds(already_elapsed, start, time.monotonic()))
                        self.recorder.set_state("status", self.status)
                        self.recorder.append("agent_outcomes", {"agents": [
                            x if isinstance(x, dict) else {'status': type(x).__name__} if isinstance(x, BaseException) else x
                            for x in outcomes]})
                        self.recorder.append("run_finished", {"status": self.status, "evaluation": result, "budget": self.budget.state if self.budget else {}}, world_epoch=self.gateway.world_epoch if self.gateway else 0)
                        await asyncio.to_thread(self.recorder.export_jsonl)
                        paths = await asyncio.to_thread(write_report, self.run_dir, evaluation_result=result, task_config=self.config["experiment"]["task"])
                    except Exception as exc:
                        self.status = "infra_failed"
                        self._record_error("finalization_failed", exc)
                        try:
                            self.recorder.set_state("status", self.status)
                        except Exception:
                            pass
            finally:
                try:
                    if memory:
                        memory.close()
                finally:
                    try:
                        if self.recorder:
                            self.recorder.close()
                    finally:
                        ownership.close()
                        lock.close()
        return {"run_dir": str(self.run_dir), "status": self.status, "evaluation": result, "reports": paths}

    async def _start_runner_agents(self, agents, manifest, manifest_path, coding_containers, memory):
        """Start one independent process per agent; control plane keeps all state."""
        from .agents.tools import WorkspaceTools
        from .runners import ArtifactVault, RunnerManager, ServiceHub

        observer_enabled = self.config['observer']['mode'] == 'llm'
        identifiers = list(agents) + (['observer'] if observer_enabled else [])
        engine = self._resolved_container_engine if self._resolved_container_engine is not None else self._container_engine()
        workspace_tools = {}
        for agent in identifiers:
            shell_container = coding_containers.get(agent)
            shell_env = (self.gateway.cli_environment(agent)
                         if shell_container and agent != 'observer' else None)
            workspace_tools[agent] = WorkspaceTools(
                self.run_dir / 'workspaces' / agent,
                shell_enabled=bool(shell_container), shell_container=shell_container,
                max_workspace_bytes=self.config['agents']['max_workspace_bytes'],
                max_workspace_files=self.config['agents']['max_workspace_files'],
                shell_env=shell_env,
                max_shell_output_bytes=self.config['agents']['max_shell_output_bytes'],
                max_shell_timeout_s=self.config['agents']['max_shell_timeout_s'],
                default_shell_timeout_s=self.config['agents']['default_shell_timeout_s'],
                engine=engine)
        artifacts = ArtifactVault(self.recorder, self.run_dir)
        hub = ServiceHub(recorder=self.recorder, budget=self.budget, memory=memory,
                         gateway=self.gateway, workspaces=workspace_tools,
                         artifacts=artifacts, config=self.config,
                         observer_callback=self._observer_infra_issue)
        token_map, specs = {}, {}
        for agent in identifiers:
            role = 'observer' if agent == 'observer' else 'player'
            token_map[secrets.token_urlsafe(32)] = {'agent_id': agent, 'role': role}

        runner_mode = self.config["runtime"].get("runner_mode", "process")
        runner_runtime = self.config["runtime"].get("runner_runtime", "python")
        pi_mode = runner_runtime in {"pi", "codex", "dsh"}
        shared_memory = bool(self.config["collaboration"]["shared_memory"])
        reference_root = (
            "/reference" if runner_mode == "container"
            else str(self.run_dir / "reference-docs")
        )

        def player_config(agent):
            config = {**self.config["agents"], "agent_id": agent,
                      "peers": [x for x in agents if x != agent],
                      "goal": self.config["experiment"]["goal"],
                      'profile': self.config['experiment']['profile'],
                      'lifecycle': self.config['runtime']['lifecycle'],
                      'web': self._web_config(agent),
                      "shared_memory": shared_memory,
                      "reference_root": reference_root,
                      "game_chat": self.config["collaboration"]["game_chat"],
                      "chat_delivery": self.config["collaboration"].get("chat_delivery", "events"),
                      "model_request_timeout_s": self.config["agents"].get(
                          "model_request_timeout_s", self.config["model"]["timeout_s"] + 5),
                      "program_timeout_ms": int(self.config["runtime"]["program_timeout_default_s"] * 1000),
                      "leftover_policy": self.config["runtime"].get("leftover_policy", "reset"),
                      "paper_tight_interface": self.config["agents"].get("paper_tight_interface", False)}
            config["shell_enabled"] = (agent in coding_containers) or pi_mode
            return config

        for agent in agents:
            specs[agent] = {
                "schema_version": 1, "run_id": self.recorder.run_id, "agent_id": agent,
                "role": "player", "state_root": str(self.run_dir / 'agents' / agent),
                "shell_enabled": (agent in coding_containers) or pi_mode, "heartbeat_s": 10,
                "agent_config": player_config(agent),
                "model": json.loads(json.dumps(self.config["model"])),
                # Pi-runtime integration: the per-agent submission-broker CLI
                # environment and the model copy the Pi model proxy meters.
                "cli_environment": self._runner_cli_environment(agent),
                "pi_model": json.loads(json.dumps(self.config["model"])),
            }
        if observer_enabled:
            observer_model_cfg = json.loads(json.dumps(self.config["model"]))
            obs_model_override = self.config["observer"].get("model")
            if isinstance(obs_model_override, dict):
                observer_model_cfg.update(json.loads(json.dumps(obs_model_override)))
            observer_config = {**self.config['agents'], **self.config['observer'],
                               'profile': self.config['experiment']['profile'],
                               'web': self._web_config('observer'),
                               'shared_memory': shared_memory,
                               'lifecycle': self.config['runtime']['lifecycle'],
                               'agent_id': 'observer'}
            observer_config["shell_enabled"] = ('observer' in coding_containers) or pi_mode
            specs['observer'] = {
                "schema_version": 1, "run_id": self.recorder.run_id, "agent_id": "observer",
                "role": "observer", "state_root": str(self.run_dir / 'agents' / 'observer'),
                "shell_enabled": ('observer' in coding_containers) or pi_mode, "heartbeat_s": 10,
                "agent_config": observer_config,
                "model": observer_model_cfg,
                "cli_environment": {},
                "pi_model": json.loads(json.dumps(observer_model_cfg)),
                # Pi/Codex/DSH observer tuning (interval_s/max_reviews/max_turns) is read
                # from here by RunnerManager when runtime.runner_runtime in {pi, codex, dsh};
                # the Python ObserverAgent ignores this extra spec key.
                "observer": dict(self.config["observer"]),
            }

        # Restricted-egress Pi runner containers have no network; the host-side
        # forwarder over a bind-mounted UDS is their only path to the model
        # provider. It lives in the Supervisor process and keeps the provider
        # credential out of the runner environment.
        from .runners import resolve_runner_egress
        egress = resolve_runner_egress(self.config)
        forwarder_socket = None
        forwarder_token = None
        if egress == "model_only":
            from .pi_model_proxy import (MODEL_FORWARDER_SOCKET_NAME,
                                         PiModelForwarder)
            forwarder_token = secrets.token_urlsafe(32)
            forwarder_socket = self._model_forwarder_socket_path(MODEL_FORWARDER_SOCKET_NAME)
            try:
                run_stat = self.run_dir.stat()
                owner_uid, owner_gid = run_stat.st_uid, run_stat.st_gid
            except OSError:
                owner_uid, owner_gid = None, None
            forwarder = PiModelForwarder(self.config["model"],
                                         socket_path=forwarder_socket,
                                         token=forwarder_token,
                                         owner_uid=owner_uid, owner_gid=owner_gid)
            await asyncio.to_thread(forwarder.start)
            self._model_forwarder = forwarder
        try:
            manager = RunnerManager(
                run_dir=self.run_dir, config=self.config, specs=specs,
                token_map=token_map, service_handler=hub.handle,
                runner_env=self._runner_environment(), recorder=self.recorder,
                budget=self.budget, on_runner_lost=self._runner_lost,
                model_forwarder_socket=(str(forwarder_socket)
                                        if forwarder_socket is not None else None),
                model_forwarder_token=forwarder_token)
            hub.manager = manager
            self.runners = manager
            ready = await manager.start()
        except BaseException:
            if self._model_forwarder is not None:
                try:
                    await asyncio.to_thread(self._model_forwarder.stop)
                except Exception:
                    pass
                self._model_forwarder = None
            raise
        for agent, info in ready.items():
            manifest['agent_interfaces'][agent] = {
                'prompt_sha256': info['prompt_sha256'],
                'tools_sha256': info['tools_sha256'],
                'runner_pid': info.get('pid'),
            }
        manifest['runner_mode'] = self.config["runtime"].get("runner_mode", "process")
        manifest['runner_runtime'] = self.config["runtime"].get("runner_runtime", "python")
        manifest['runner_processes'] = manager.snapshot()
        manifest['runner_egress'] = getattr(manager, "runner_egress", egress)
        if getattr(manager, "runner_egress", egress) == "model_only":
            from .pi_model_proxy import (MODEL_FORWARDER_ALLOWED_PATH,
                                         MODEL_FORWARDER_CODEX_PATH,
                                         MODEL_FORWARDER_CONTAINER_DIRECTORY,
                                         MODEL_FORWARDER_CONTAINER_SOCKET)
            allowed_path = (
                MODEL_FORWARDER_CODEX_PATH
                if self.config["model"].get("kind") in {"codex_responses", "openai_responses"}
                else MODEL_FORWARDER_ALLOWED_PATH
            )
            manifest['model_forwarder'] = {
                'mode': 'model_only',
                'socket': str(forwarder_socket),
                'container_socket': MODEL_FORWARDER_CONTAINER_SOCKET,
                'container_directory': MODEL_FORWARDER_CONTAINER_DIRECTORY,
                'allowed_path': allowed_path,
                'provider_credential_in_runner': False,
            }
        else:
            manifest['model_forwarder'] = None
        # Durable evidence of which source tree every runner will load, even
        # after a restart. The snapshot itself lives under the run directory.
        manifest['runner_source_snapshot'] = {
            'source_sha256': getattr(manager, "source_sha256", None),
            'source_files': getattr(manager, "source_snapshot_files", None),
            'snapshot': str(getattr(manager, "source_snapshot_src", "")),
            'created_this_start': bool(getattr(manager, "source_snapshot_created", False)),
            'live_source_drift': bool(getattr(manager, "source_snapshot_live_drift", False)),
            'pi_runtime_sha256': getattr(manager, "pi_runtime_sha256", None),
        }
        atomic_json(manifest_path, manifest)
        tasks = [asyncio.create_task(manager.wait(agent), name=agent) for agent in agents]
        observer_task = None
        if observer_enabled:
            observer_task = asyncio.create_task(manager.wait('observer'), name='observer')
            self.recorder.set_state('observer_outcome', None)
            self.recorder.state_event(
                'observer_degraded', False, 'observer_started',
                {'mode': 'llm',
                 'required': self.config['experiment']['profile'] == 'paper_aligned',
                 'transport': ('dsh_observer'
                               if self.config['runtime'].get('runner_runtime') == 'dsh'
                               else 'codex_observer'
                               if self.config['runtime'].get('runner_runtime') == 'codex'
                               else 'pi_observer'
                               if self.config['runtime'].get('runner_runtime') == 'pi'
                               else 'runner_process')})
        return tasks, observer_task, None

    def _model_forwarder_socket_path(self, socket_name):
        """Return a collision-free AF_UNIX socket path (<= 107 bytes) for PiModelForwarder."""
        run_id = getattr(self.recorder, "run_id", None) or self.run_dir.name
        identity = f"{self.run_dir.resolve()}:{run_id}:model"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        runtime_settings = self.config.get("runtime") or {}
        shared_dir = runtime_settings.get("runner_container_shared_dir")
        if isinstance(shared_dir, str) and shared_dir.strip():
            forwarder_dir = Path(shared_dir).expanduser().resolve() / (".mc-model-forwarder-" + digest)
            forwarder_socket = forwarder_dir / socket_name
            if len(os.fsencode(str(forwarder_socket))) > 107:
                raise RuntimeError(
                    "model forwarder socket path is too long; set "
                    "runtime.runner_container_shared_dir to a short path")
            forwarder_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            return forwarder_socket
        default_socket = self.run_dir / "model-forwarder" / socket_name
        if len(os.fsencode(str(default_socket))) <= 107:
            return default_socket
        candidates = []
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if isinstance(xdg, str) and xdg.strip():
            candidates.append(Path(xdg).expanduser())
        candidates.append(Path("/tmp"))
        for base in candidates:
            try:
                resolved = base.resolve()
            except OSError:
                continue
            if not resolved.is_dir() or not os.access(resolved, os.W_OK | os.X_OK):
                continue
            forwarder_dir = resolved / (".mc-model-forwarder-" + digest)
            forwarder_socket = forwarder_dir / socket_name
            if len(os.fsencode(str(forwarder_socket))) <= 107:
                forwarder_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                return forwarder_socket
        raise RuntimeError(
            "model forwarder socket path is too long; set "
            "runtime.runner_container_shared_dir to a short path")

    def _runner_environment(self):
        """Give runners only model/web credentials and a usable Python path."""
        keep = {"PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "PYTHONPATH",
                "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY",
                "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"}
        environment = {key: value for key, value in os.environ.items() if key in keep}
        root = Path(__file__).resolve().parents[2]
        existing = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = str(root / "src") + (
            os.pathsep + existing if existing else "")
        for group in (self.config["model"], self.config["web"]):
            for key in ("api_key_env", "search_key_env", "fetch_key_env"):
                name = group.get(key)
                if isinstance(name, str) and name in os.environ:
                    environment[name] = os.environ[name]
        home = self.run_dir / "runners" / "home"
        try:
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            environment["HOME"] = str(home)
        except OSError:
            pass
        # Process runners inherit this and bound their RPC client from the frozen
        # config; the container spawner currently uses the 120 s default because
        # its environment whitelist lives in runners.py.
        environment["HARNESS_RUNNER_RPC_TIMEOUT_S"] = str(
            self.config.get("runtime", {}).get("runner_rpc_timeout_s", 120))
        return environment

    def _runner_cli_environment(self, agent):
        """Submission-broker CLI environment for a runner spec, when available.

        The broker only exists when coding workspaces (and their submission
        proxy) are provisioned; a runner without one gets an empty environment
        and the Pi runtime simply runs without the game CLI.
        """
        try:
            return dict(self.gateway.cli_environment(agent))
        except Exception:
            return {}

    async def _runner_lost(self, agent):
        recovered = await self.budget.recover_abandoned(agent)
        self.recorder.append('runner_budget_recovered',
                             {'agent_id': agent, 'reservations': recovered})

    async def _reconcile_world(self, server):
        world = self.config["server"].get("world_dir")
        if not world:
            return
        data_dir = Path(world).parent
        if has_interrupted_restore(data_dir):
            if not server.container:
                raise RuntimeError("interrupted restore requires a managed, confirmed stopped server")
            running = await server._docker("inspect", "--format", "{{.State.Running}}", server.container)
            if running.strip() != "false":
                raise RuntimeError("interrupted restore: stop server before recovery")
            recovery = await self._copy_safely(recover_pending_restore, data_dir)
            self.recorder.append("interrupted_restore_recovered", recovery)
        receipt = await self._copy_safely(read_pending_restore_receipt, data_dir)
        if receipt:
            await self._commit_restore_receipt(receipt)

    async def _commit_restore_receipt(self, receipt):
        metadata = receipt["metadata"]
        if metadata.get("run_id") != self.recorder.run_id:
            raise RuntimeReliabilityError("pending restore belongs to another run; retain receipt for operator inspection")
        if "world_epoch" not in metadata or "restore_point_event_seq" not in metadata:
            raise RuntimeReliabilityError("restore receipt lacks scoring lineage; cannot safely continue")
        payload = {"rollback": True, "globals_lost": True, "requires_reobservation": True,
                   "restore_id": receipt["restore_id"], "checkpoint_id": receipt["checkpoint_id"],
                   "source_world_epoch": metadata["world_epoch"], "restore_point_event_seq": metadata["restore_point_event_seq"]}
        self.gateway.world_epoch = await self._copy_safely(self.recorder.apply_restore_transition,
            receipt["restore_id"], payload, self.config["agents"]["ids"])
        await self._copy_safely(acknowledge_restore_receipt, receipt["data_dir"], receipt["restore_id"])

    async def _copy_safely(self, function, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise

    async def _apply_control(self, control, server, collector):
        try:
            await self._control(control["command"], server, collector, **control["arguments"])
            self.recorder.finish_control(control["control_id"], "applied", {"status": self.status})
        except Exception as exc:
            self._record_error("control_failed", exc)
            self.recorder.finish_control(control["control_id"], "failed", {"error": str(exc)[:4000]})
            if not self.gateway.admission.is_set():
                self.status = "world_frozen" if self.frozen else "maintenance_paused"
                self.recorder.set_state("status", self.status)

    async def _control(self, command, server, collector, **arguments):
        if command in {"checkpoint", "restore"}:
            if not server.container or not self.config["server"].get("world_dir"):
                raise RuntimeError("world checkpoints require a managed container and server.world_dir")
            checkpoint_root = self.run_dir / "checkpoints"
            checkpoint_id = arguments.get("checkpoint_id")
            if command == "restore" and (not isinstance(checkpoint_id, str) or not checkpoint_id or Path(checkpoint_id).name != checkpoint_id or checkpoint_id in {".", ".."}):
                raise ValueError("restore requires a checkpoint ID inside this run")
            was_paused = self.paused
            was_frozen = self.frozen
            self.budget.admission.clear()
            self.gateway.admission.clear()
            self._pause_clock()
            await self.gateway.fence_with_cleanup()
            self.sessions_fenced = True
            if not self.frozen:
                await self._collect(collector, server)
                await server.stop()
            self.frozen = True
            self.recorder.set_state("world_frozen", True)
            self.status = "world_frozen"
            await self._collect(collector, server, flush=False)
            data_dir = Path(self.config["server"]["world_dir"]).parent
            await self._reconcile_world(server)
            minimum = self.config.get("storage", {}).get("min_free_disk_bytes", 268435456)
            if command == "checkpoint":
                metadata = {"world_epoch": self.gateway.world_epoch, "run_id": self.recorder.run_id,
                    "restore_point_event_seq": self.recorder.latest_event_seq(), "created_at": datetime.now(timezone.utc).isoformat()}
                checkpoint = await self._copy_safely(create_checkpoint, data_dir, checkpoint_root, metadata, min_free_disk_bytes=minimum)
                self.recorder.set_state("latest_world_checkpoint", checkpoint)
                self.recorder.append("world_checkpoint_created", checkpoint, world_epoch=self.gateway.world_epoch)
            else:
                checkpoint = await self._copy_safely(restore_checkpoint, checkpoint_root / checkpoint_id, data_dir,
                    self.run_dir / "world_backups" / uuid.uuid4().hex, min_free_disk_bytes=minimum, expected_run_id=self.recorder.run_id)
                self.recorder.append("world_checkpoint_restored", checkpoint, world_epoch=self.gateway.world_epoch)
            if command == "restore":
                await self._commit_restore_receipt(checkpoint)
            if was_paused and was_frozen:
                # Preserve the operator's frozen state: keep the server stopped,
                # sessions fenced, admissions closed, and wall clock paused.
                if command == "restore":
                    self._sessions_need_start = True
                self.paused = True
                self.frozen = True
                self.sessions_fenced = True
                self.recorder.set_state("world_frozen", True)
                self.status = "world_frozen"
            else:
                await server.start()
                self.frozen = False
                self.recorder.set_state("world_frozen", False)
                self._sync_gateway_deadline()
                if command == "restore":
                    await self.gateway.start(paused=True)
                else:
                    await self.gateway.reset_world(already_fenced=True, paused=True)
                self.sessions_fenced = False
                self._sessions_need_start = False
                await self._collect(collector, server)
                if was_paused:
                    # Preserve the operator's paused state consistently: keep
                    # sessions paused, admissions closed, and wall clock paused.
                    self.paused = True
                    self.status = "reasoning_paused_world_running"
                else:
                    await self.gateway.resume_sessions()
                    self.budget.admission.set()
                    self.gateway.admission.set()
                    self._resume_clock()
                    self.paused = False
                    self.status = "running"
        elif command in {"pause", "freeze"}:
            if command == "freeze" and not server.container:
                raise RuntimeError("world freeze requires server.managed_container")
            self._quota_auto_resume_at = None
            self.paused = True
            self.budget.admission.clear()
            self.gateway.admission.clear()
            self._pause_clock()
            if not self.sessions_fenced:
                await self.gateway.pause_sessions()
            if command == "freeze":
                await self.gateway.fence_with_cleanup()
                self.sessions_fenced = True
                await server.stop()
                self.frozen = True
                self.recorder.set_state("world_frozen", True)
            elif self.sessions_fenced:
                # Recovery already began fencing sessions before pause preempted
                # it; finish fencing cleanly instead of failing with KeyError.
                await self.gateway.fence_with_cleanup()
                self.sessions_fenced = True
            self.status = "world_frozen" if self.frozen else "reasoning_paused_world_running"
        elif command == "resume":
            self.paused = False
            self._runtime_recovery_exhausted = False
            self._next_recovery_at = 0.0
            if self.frozen or self.sessions_fenced:
                if server is not None:
                    await self._reconcile_world(server)
                if server is not None and server.container:
                    await server.start()
                self._sync_gateway_deadline()
                if self._sessions_need_start:
                    await self.gateway.start(paused=True)
                    self._sessions_need_start = False
                else:
                    await self.gateway.reset_world(already_fenced=True, paused=True)
                self.sessions_fenced = False
                self.frozen = False
                self.recorder.set_state("world_frozen", False)
                if collector is not None and server is not None:
                    await self._collect(collector, server)
            await self.gateway.resume_sessions()
            self.budget.admission.set()
            self.gateway.admission.set()
            self._resume_clock()
            self.status = "running"
        elif command == "stop":
            self.budget.stopped = True
            self.status = "stopped"
        self.recorder.set_state("status", self.status)
        self.recorder.append("control_applied", {"command": command, "status": self.status}, world_epoch=self.gateway.world_epoch)
