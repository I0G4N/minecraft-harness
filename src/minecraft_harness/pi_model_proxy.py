"""Local OpenAI-compatible model proxy used by the Pi agent runtime.

The Pi coding-agent CLI is pointed at this proxy through a generated
``models.json`` custom provider.  For every chat-completion attempt the proxy:

1. asks the control plane for budget admission (``budget.wait_admission``);
2. validates and reserves one model call (``budget.validate_request`` /
   ``budget.reserve`` with ``purpose``/``role``);
3. records a durable ``model_request`` ledger event plus a bounded request
   artifact;
4. forwards the request to the real upstream ``/chat/completions`` endpoint and
   relays the SSE/JSON bytes to Pi unchanged;
5. settles the reservation with the upstream usage (conservative unknown usage
   when the stream failed or reported none) and records ``model_response`` plus
   a bounded response artifact.

All control-plane traffic uses the runner's synchronous RPC client from the
HTTP server's worker threads.  The proxy binds only to a randomized
``127.0.0.1`` port, never logs request/response bodies or credentials, and never
forwards its own upstream credential to Pi.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import contextlib
import json
import os
import select
import socket
import sys
import socketserver
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .pi_security import PeerCredGate, is_abstract_unix_socket

_UMASK_LOCK = threading.Lock()

# Conservative unknown-usage marker: the budget charges the admission-time
# reservation when token usage cannot be established.
UNKNOWN_USAGE = {"prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
# A provider that returns an HTTP error before producing a completion has not
# generated billable output. Settle zero (rather than the admission-time
# worst-case reservation) so a retry loop cannot drain the budget as "unknown".
ZERO_USAGE = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0},
}
# The pause gate can stay closed for hours. A proxy handler that waits forever
# keeps a disconnected Pi request alive and can spend a model call after resume;
# bound the wait and abort the attempt instead.
ADMISSION_WAIT_TIMEOUT_S = 30.0
_HTTP_POOL_LIMITS = httpx.Limits(
    max_connections=16, max_keepalive_connections=8, keepalive_expiry=25.0
)
_HANDLER_IDLE_TIMEOUT_S = 30.0
# Random per-run credential Pi must present on every loopback model request.
# Pi's models.json provider apiKey carries it; the file is removed after the
# first authenticated request so a model-directed shell cannot read it.
LOCAL_AUTH_SCHEME = "Bearer"

MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024
MAX_REQUEST_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_ARTIFACT_BYTES = 2 * 1024 * 1024

# Keys owned by the request/protocol that model.extra_body must never clobber.
_PROTECTED_UPSTREAM_KEYS = frozenset({
    "messages",
    "tools",
    "model",
    "max_tokens",
    "max_completion_tokens",
    "stream",
    "stream_options",
})
ALLOWED_SERVER_TOOL_TYPES = frozenset({
    "deepseek_web_search",
    "deepseek_read_url",
})
DEFAULT_DEEPSEEK_NATIVE_SERVER_TOOLS = (
    {"type": "deepseek_web_search", "name": "deepseek_web_search"},
    {"type": "deepseek_read_url", "name": "deepseek_read_url"},
)
MAX_CAPTURE_SERVER_ENTRIES = 64


def normalize_server_tools(value: Any) -> list[dict[str, str]]:
    """Validate and deduplicate opt-in provider server-side tool entries."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("server_tools must be a list of allowed server tool specs")
    normalized: list[dict[str, str]] = []
    seen_types: set[str] = set()
    for item in value:
        if isinstance(item, str):
            tool_type = item
            tool_name = item
        elif isinstance(item, dict):
            extra_keys = set(item) - {"type", "name"}
            if extra_keys:
                raise ValueError(
                    f"server_tools entry has unsupported keys: {sorted(extra_keys)}"
                )
            tool_type = item.get("type")
            tool_name = item.get("name", tool_type)
        else:
            raise ValueError("each server_tools entry must be a string or object")
        if not isinstance(tool_type, str) or tool_type not in ALLOWED_SERVER_TOOL_TYPES:
            raise ValueError(
                f"unsupported server tool type: {tool_type!r}; "
                f"allowed: {sorted(ALLOWED_SERVER_TOOL_TYPES)}"
            )
        if not isinstance(tool_name, str) or tool_name != tool_type:
            raise ValueError(
                f"server tool name must match type {tool_type!r}, got {tool_name!r}"
            )
        if tool_type not in seen_types:
            seen_types.add(tool_type)
            normalized.append({"type": tool_type, "name": tool_name})
    return normalized


def _flatten_text_content_messages(messages: Any) -> Any:
    """Flatten text-only OpenAI content part arrays to plain strings.

    Pi's OpenAI completions adapter sends user/tool messages as single-element
    ``[{"type": "text", "text": "..."}]`` arrays, which triggers an upstream bug
    when combined with DeepSeek server-side web tools. Leave strings, empty
    lists, and multimodal arrays untouched without mutating caller inputs.
    """
    if not isinstance(messages, list):
        return messages
    flattened: list[Any] = []
    for item in messages:
        if (isinstance(item, dict)
                and isinstance(item.get("content"), list)
                and len(item["content"]) > 0
                and all(
                    isinstance(part, dict)
                    and set(part.keys()) == {"type", "text"}
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                    for part in item["content"]
                )):
            copied = dict(item)
            copied["content"] = "\n".join(part["text"] for part in item["content"])
            flattened.append(copied)
        else:
            flattened.append(item)
    return flattened
MAX_CAPTURE_CHARS = 512 * 1024
DEFAULT_TIMEOUT_S = 90.0
DEFAULT_ARTIFACT_MAX_BYTES = 4_000_000_000
RETAINED_METADATA_CHARS = 512
RETENTION_PRESSURE_THRESHOLD = 0.9
BUDGET_STATE_SCHEMA_VERSION = 1
BUDGET_STATE_SAVE_INTERVAL_S = 0.5

# Host-side egress allowlist for restricted Pi runner containers (design A from
# AUDIT_2026-10-23_POST_FIXES.md P1-3). The Supervisor runs this forwarder over a
# bind-mounted Unix domain socket; the runner container has no network at all and
# only the runner-owned PiModelProxy (which meters budget/ledger) can reach the
# provider. The provider credential lives only in the Supervisor environment.
ENV_MODEL_FORWARDER_TOKEN = "HARNESS_MODEL_FORWARDER_TOKEN"
FORWARDER_TOKEN_HEADER = "x-harness-model-forwarder-token"
MODEL_FORWARDER_SOCKET_NAME = "socket"
MODEL_FORWARDER_CONTAINER_DIRECTORY = "/run/mc-model"
MODEL_FORWARDER_CONTAINER_SOCKET = (
    MODEL_FORWARDER_CONTAINER_DIRECTORY + "/" + MODEL_FORWARDER_SOCKET_NAME)
MODEL_FORWARDER_ALLOWED_PATH = "/v1/chat/completions"
MODEL_FORWARDER_ENDPOINT = "http://model-forwarder" + MODEL_FORWARDER_ALLOWED_PATH
MODEL_FORWARDER_CODEX_PATH = "/backend-api/codex/responses"
MODEL_FORWARDER_CODEX_ENDPOINT = "http://model-forwarder" + MODEL_FORWARDER_CODEX_PATH
DEFAULT_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
RESPONSES_MODEL_KINDS = frozenset({"codex_responses", "openai_responses"})
_CODEX_FORWARDED_HEADER_PREFIXES = ("x-codex-", "x-openai-internal-")
_CODEX_FORWARDED_HEADERS = frozenset({
    "x-client-request-id", "session-id", "thread-id", "user-agent", "openai-beta",
})
MODEL_FORWARDER_MAX_REQUEST_BYTES = 4_000_000
MODEL_FORWARDER_MAX_RESPONSE_BYTES = 2_000_000
CODEX_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
CODEX_MAX_RESPONSE_BYTES_CEILING = 64 * 1024 * 1024

_FATAL_RESPONSE_ERROR_CODES = frozenset({
    "invalid_api_key",
    "authentication_error",
    "invalid_authentication",
    "model_not_found",
    "insufficient_permissions",
    "permission_denied",
    "account_deactivated",
    "refresh_token_reused",
    "invalid_grant",
})


def _read_http_request_body(handler: BaseHTTPRequestHandler, max_bytes: int) -> tuple[bytes | None, int]:
    """Read a bounded POST request body supporting Content-Length and chunked encoding."""
    transfer_encoding = str(handler.headers.get("transfer-encoding", "")).lower()
    if "chunked" in transfer_encoding:
        buf = bytearray()
        while True:
            size_line = handler.rfile.readline(4096)
            if not size_line:
                return None, 400
            token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_len = int(token, 16)
            except ValueError:
                return None, 400
            if chunk_len < 0:
                return None, 400
            if chunk_len == 0:
                # Consume optional trailer headers until empty line.
                for _ in range(64):
                    trailer = handler.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                if not buf:
                    return None, 413
                return bytes(buf), 200
            if len(buf) + chunk_len > max_bytes:
                return None, 413
            data = handler.rfile.read(chunk_len)
            if len(data) != chunk_len:
                return None, 400
            buf.extend(data)
            crlf = handler.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                return None, 400
    try:
        length = int(handler.headers.get("content-length", "0"))
    except (TypeError, ValueError):
        length = 0
    if length <= 0 or length > max_bytes:
        return None, 413
    raw = handler.rfile.read(length)
    if len(raw) != length:
        return None, 400
    return raw, 200


class ProxyInfraError(RuntimeError):
    """A control-plane dependency failed before the upstream could be called."""


def _bounded(value: Any, limit: int) -> tuple[str, bool]:
    """Serialize bounded UTF-8 text with an explicit truncation marker."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    marker = "\n[model proxy: payload truncated at the durable event limit]"
    keep = max(0, limit - len(marker.encode("utf-8")))
    truncated = encoded[:keep].decode("utf-8", errors="ignore")
    return truncated + marker, True


def _is_loopback_url(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


class ArtifactBudget:
    """Run-wide (restart-safe) byte budget for the Pi runner's artifacts.

    Request, response, tool-result and compaction artifacts all draw from the
    same cap. Once the cap would be exceeded, call sites store a small
    metadata-only projection instead of the full content. Metadata projections
    are charged too, so the ledger cannot grow past the cap through fallbacks.

    Usage is persisted atomically in the runner state directory so a runner
    restart never resets the cap (missing marker = fresh run; a corrupt marker is
    treated conservatively as a full budget, i.e. metadata-only from then on).
    A one-time ``pi_retention_pressure`` event fires at >=90% of the cap.
    """

    def __init__(self, max_bytes: int = DEFAULT_ARTIFACT_MAX_BYTES, *,
                 event: Any = None,
                 state_path: Path | str | None = None,
                 save_interval_s: float = BUDGET_STATE_SAVE_INTERVAL_S,
                 rpc_client: Any = None,
                 agent_id: str | None = None) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self._event = event
        self._state_path = Path(state_path) if state_path is not None else None
        self._save_interval_s = max(0.0, float(save_interval_s))
        # When a control-plane RPC client is supplied the authoritative
        # accounting lives in ServiceHub (pi-budget.sqlite3, not mounted into the
        # runner); the local JSON marker is then never read or trusted, so a
        # model-writable marker cannot reset usage after a restart.
        self._rpc_client = rpc_client
        self._agent_id = agent_id
        self._rpc_errors = 0
        self._central_global_used = 0
        self._central_global_limit = 0
        self._lock = threading.Lock()
        self._used = 0
        self._retained = 0
        self._metadata_bytes = 0
        self._retention_recorded = False
        self._pressure_recorded = False
        self._dirty = False
        self._last_flush = 0.0
        self.state_status = "fresh"
        self._load()

    # -- control-plane (trusted) accounting -----------------------------
    @property
    def central(self) -> bool:
        return self._rpc_client is not None

    def _central_call(self, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        client = self._rpc_client
        if client is None:
            return None
        try:
            try:
                response = client.call_sync(method, params, timeout_s=30)
            except TypeError:
                response = client.call_sync(method, params)
        except Exception:
            self._central_failure()
            return None
        if not isinstance(response, dict):
            self._central_failure()
            return None
        return response

    def _central_failure(self) -> None:
        # Fail closed: without trusted accounting we cannot know what was already
        # stored, so behave like a full budget (metadata-only) from now on.
        with self._lock:
            self._rpc_errors += 1
            self._used = self.max_bytes
            self._pressure_recorded = True
            self.state_status = "conservative_central_unavailable"

    def _sync_from_central(self, response: dict[str, Any]) -> None:
        with self._lock:
            try:
                self._used = max(0, int(response.get("used_bytes", self._used)))
                self._metadata_bytes = max(0, int(response.get("metadata_bytes",
                                                               self._metadata_bytes)))
                self._retained = max(0, int(response.get("retained_count",
                                                         self._retained)))
                limit = response.get("limit_bytes")
                if type(limit) is int and limit >= 0:
                    # The control plane's configured cap is authoritative if it
                    # changed across a restart.
                    self.max_bytes = limit
            except (TypeError, ValueError):
                self._central_failure()
                return
            self._pressure_recorded = bool(
                response.get("pressure_recorded", self._pressure_recorded))
            retention_recorded = response.get("retention_recorded")
            if isinstance(retention_recorded, bool):
                self._retention_recorded = retention_recorded
            self._central_global_used = max(
                0, int(response.get("global_used_bytes") or 0))
            self._central_global_limit = max(
                0, int(response.get("global_limit_bytes") or 0))
            self.state_status = "central"

    def _load_central(self) -> None:
        response = self._central_call("pi.budget.snapshot", {})
        if response is None:
            return
        row = response.get("self")
        limits = response.get("limits")
        global_usage = response.get("global")
        merged: dict[str, Any] = dict(row) if isinstance(row, dict) else {}
        if isinstance(limits, dict):
            merged.setdefault("limit_bytes", limits.get("per_agent_bytes"))
        if isinstance(global_usage, dict):
            merged.setdefault("global_used_bytes", global_usage.get("used_bytes"))
            merged.setdefault("global_limit_bytes", global_usage.get("limit_bytes"))
        self._sync_from_central(merged)

    # -- persistence ----------------------------------------------------
    def _load(self) -> None:
        if self._rpc_client is not None:
            self._load_central()
            return
        path = self._state_path
        if path is None:
            return
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self.state_status = "fresh"
            return
        except OSError:
            self._conservative_state("unreadable")
            return
        try:
            document = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            self._conservative_state("corrupt")
            return
        if (not isinstance(document, dict)
                or document.get("schema_version") != BUDGET_STATE_SCHEMA_VERSION
                or type(document.get("used_bytes")) is not int
                or document["used_bytes"] < 0):
            self._conservative_state("corrupt")
            return
        limit = document.get("limit_bytes")
        used = document["used_bytes"]
        limit_changed = type(limit) is int and limit != self.max_bytes
        # Metadata projections are charged and may legitimately push usage
        # past the full-artifact cap; preserve the exact persisted total.
        self._used = used
        self._retained = max(0, int(document.get("retained_count") or 0))
        self._metadata_bytes = max(0, int(document.get("metadata_bytes") or 0))
        self._retention_recorded = bool(document.get("retention_recorded"))
        self._pressure_recorded = bool(document.get("pressure_recorded"))
        if self._pressure_recorded and self._used < self.max_bytes:
            pass
        # A cap change across restarts must not credit the old usage away.
        self.state_status = "limit_changed" if limit_changed else "restored"

    def _conservative_state(self, reason: str) -> None:
        # Fail-safe: a damaged marker means we cannot know how much was already
        # stored, so stop storing full artifacts for this process.
        self._used = self.max_bytes
        self._retention_recorded = True
        self._pressure_recorded = True
        self.state_status = "conservative_" + reason

    def _state_document(self) -> dict[str, Any]:
        return {"schema_version": BUDGET_STATE_SCHEMA_VERSION,
                "limit_bytes": self.max_bytes,
                "used_bytes": self._used,
                "retained_count": self._retained,
                "metadata_bytes": self._metadata_bytes,
                "retention_recorded": self._retention_recorded,
                "pressure_recorded": self._pressure_recorded}

    def _save_locked(self) -> None:
        path = self._state_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            import tempfile

            descriptor, temporary = tempfile.mkstemp(
                prefix=".pi-artifact-budget-", dir=path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(self._state_document(), handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self._dirty = False
            self._last_flush = time.monotonic()
        except OSError:
            # The state marker is a best-effort durability aid; accounting in
            # memory must keep working even if the disk is unavailable.
            return

    def _maybe_flush_locked(self) -> None:
        if not self._dirty or self._state_path is None:
            return
        now = time.monotonic()
        if self._last_flush == 0.0 or now - self._last_flush >= self._save_interval_s:
            self._save_locked()

    def flush(self) -> None:
        """Force-persist accounting (called from heartbeat/finished/shutdown).

        In control-plane mode the SQLite authority is already durable, so the
        model-writable local marker is neither written nor consulted.
        """
        if self._rpc_client is not None:
            return
        with self._lock:
            if self._dirty:
                self._save_locked()

    # -- accounting -----------------------------------------------------
    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used

    @property
    def metadata_bytes(self) -> int:
        with self._lock:
            return self._metadata_bytes

    @property
    def retained_count(self) -> int:
        with self._lock:
            return self._retained

    def snapshot(self) -> dict[str, Any]:
        if self._rpc_client is not None:
            response = self._central_call("pi.budget.snapshot", {})
            if response is not None:
                row = response.get("self")
                limits = response.get("limits")
                global_usage = response.get("global")
                merged: dict[str, Any] = dict(row) if isinstance(row, dict) else {}
                if isinstance(limits, dict):
                    merged.setdefault("limit_bytes", limits.get("per_agent_bytes"))
                if isinstance(global_usage, dict):
                    merged.setdefault("global_used_bytes", global_usage.get("used_bytes"))
                    merged.setdefault("global_limit_bytes", global_usage.get("limit_bytes"))
                self._sync_from_central(merged)
        with self._lock:
            result = {"limit_bytes": self.max_bytes, "used_bytes": self._used,
                      "retained_count": self._retained,
                      "metadata_bytes": self._metadata_bytes,
                      "pressure_recorded": self._pressure_recorded,
                      "retention": "metadata_only" if self._retained else "full",
                      "state": self.state_status}
            if self._rpc_client is None:
                self._maybe_flush_locked()
            else:
                result["global_used_bytes"] = self._central_global_used
                result["global_limit_bytes"] = self._central_global_limit
            return result

    def _maybe_pressure_locked(self) -> dict[str, Any] | None:
        if (not self._pressure_recorded and self.max_bytes > 0
                and self._used >= self.max_bytes * RETENTION_PRESSURE_THRESHOLD):
            self._pressure_recorded = True
            percent = round(100.0 * self._used / self.max_bytes, 2)
            return {"event": "pi_retention_pressure", "kind": "artifact",
                    "reason": "pi_artifact_max_bytes_pressure",
                    "used_bytes": self._used, "limit_bytes": self.max_bytes,
                    "percent": percent,
                    "threshold": RETENTION_PRESSURE_THRESHOLD}
        return None

    def _emit(self, payload: dict[str, Any] | None) -> None:
        if payload is not None and self._event is not None:
            try:
                self._event(payload)
            except Exception:
                pass

    def take(self, size: int) -> bool:
        """Account a full artifact of ``size`` bytes when the cap allows it."""
        size = max(0, int(size))
        if self._rpc_client is not None:
            response = self._central_call("pi.budget.take", {"bytes": size})
            if response is None:
                return False
            self._sync_from_central(response)
            self._emit(response.get("pressure") or response.get("retention"))
            return bool(response.get("allowed"))
        payload = None
        with self._lock:
            if self._used + size <= self.max_bytes:
                self._used += size
                self._dirty = True
                payload = self._maybe_pressure_locked()
                self._maybe_flush_locked()
                return_ok = True
            else:
                self._retained += 1
                self._dirty = True
                if not self._retention_recorded:
                    self._retention_recorded = True
                    payload = {"event": "pi_artifact_retention",
                               "reason": "pi_artifact_max_bytes",
                               "limit_bytes": self.max_bytes,
                               "used_bytes": self._used,
                               "retained_count": 1}
                self._maybe_flush_locked()
                return_ok = False
        self._emit(payload)
        return return_ok

    def charge_metadata(self, size: int) -> None:
        """Charge stored metadata-projection bytes against the same budget."""
        size = max(0, int(size))
        if self._rpc_client is not None:
            response = self._central_call("pi.budget.charge_metadata", {"bytes": size})
            if response is not None:
                self._sync_from_central(response)
                self._emit(response.get("pressure") or response.get("retention"))
            return
        payload = None
        with self._lock:
            self._used += size
            self._metadata_bytes += size
            self._dirty = True
            payload = self._maybe_pressure_locked()
            self._maybe_flush_locked()
        self._emit(payload)

    @staticmethod
    def metadata_text(kind: str, text: str) -> str:
        encoded = text.encode("utf-8", errors="replace")
        head = text[:RETAINED_METADATA_CHARS]
        tail = text[-RETAINED_METADATA_CHARS:]
        projection = {
            "retention": "metadata_only",
            "reason": "pi_artifact_max_bytes",
            "kind": str(kind)[:100],
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "bytes": len(encoded),
            "full_text_omitted": True,
            "head": head,
            "tail": tail,
        }
        return json.dumps(projection, ensure_ascii=False)


def budgeted_artifact_text(budget: ArtifactBudget, kind: str, text: str) -> str:
    """Return full artifact text while the shared budget allows, else metadata.

    Metadata-only fallbacks are themselves charged so repeated fallbacks cannot
    grow storage without bound.
    """
    if budget.take(len(text.encode("utf-8", errors="replace"))):
        return text
    metadata = budget.metadata_text(kind, text)
    budget.charge_metadata(len(metadata.encode("utf-8", errors="replace")))
    return metadata


def _upstream_chat_url(base_url: str) -> str:
    parsed = urlsplit(str(base_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProxyInfraError("model base_url must be an http(s) endpoint")
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _upstream_codex_responses_url(base_url: str) -> str:
    raw = str(base_url or "").strip() or DEFAULT_CODEX_BASE_URL
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ProxyInfraError("model base_url must be an http(s) endpoint")
    path = parsed.path.rstrip("/")
    if not path.endswith("/responses"):
        path += "/responses"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _extract_codex_headers(headers: Any) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    if headers is None:
        return forwarded
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        low = key.lower()
        if low in _CODEX_FORWARDED_HEADERS or any(
            low.startswith(prefix) for prefix in _CODEX_FORWARDED_HEADER_PREFIXES
        ):
            forwarded[low] = value
    return forwarded


def _is_codex_compaction_headers(headers: Any) -> bool:
    if headers is None:
        return False
    raw = headers.get("x-codex-turn-metadata")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        meta = json.loads(raw)
    except ValueError:
        return False
    return isinstance(meta, dict) and meta.get("request_kind") == "compaction"


def _usage_from_payload(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
        return dict(payload["usage"])
    return None


class _SSECapture:
    """Incrementally parse OpenAI SSE chunks while the raw bytes are relayed.

    Only bounded text/tool-call metadata are retained for the response artifact;
    raw bytes go to Pi unchanged.
    """

    def __init__(self) -> None:
        self._buffer = b""
        self.usage: dict[str, Any] | None = None
        self.model: str | None = None
        self.finish_reason: str | None = None
        self.chunks = 0
        self.truncated = False
        self.done = False
        self._content: list[str] = []
        self._content_chars = 0
        self._reasoning: list[str] = []
        self._reasoning_chars = 0
        self._tool_calls: dict[int, dict[str, Any]] = {}
        self._tool_call_chars = 0
        self._server_tool_calls: list[Any] = []
        self._server_tool_calls_chars = 0
        self._annotations: list[Any] = []
        self._annotations_chars = 0
        self._server_truncated = False

    def _append_bounded_entries(self, target: list[Any], current_chars: int,
                                items: Any) -> int:
        if not isinstance(items, list):
            return current_chars
        for item in items:
            if len(target) >= MAX_CAPTURE_SERVER_ENTRIES:
                self._server_truncated = True
                break
            try:
                encoded_len = len(json.dumps(item, ensure_ascii=False, default=str))
            except Exception:
                encoded_len = MAX_CAPTURE_CHARS + 1
            if current_chars + encoded_len > MAX_CAPTURE_CHARS:
                self._server_truncated = True
                break
            target.append(item)
            current_chars += encoded_len
        return current_chars

    def _process_line(self, line: bytes) -> None:
        line = line.strip()
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data:
            return
        if data == b"[DONE]":
            self.done = True
            return
        try:
            record = json.loads(data)
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(record, dict):
            return
        self.chunks += 1
        if isinstance(record.get("usage"), dict):
            self.usage = dict(record["usage"])
        model = record.get("model")
        if isinstance(model, str) and model:
            self.model = model
        choices = record.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            if isinstance(reason, str):
                self.finish_reason = reason
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            if isinstance(content, str) and content and not self.truncated:
                self._content.append(content)
                self._content_chars += len(content)
                if self._content_chars > MAX_CAPTURE_CHARS:
                    self.truncated = True
            reasoning = delta.get("reasoning_content")
            if not isinstance(reasoning, str) or not reasoning:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning and self._reasoning_chars < MAX_CAPTURE_CHARS:
                remaining = MAX_CAPTURE_CHARS - self._reasoning_chars
                self._reasoning.append(reasoning[:remaining])
                self._reasoning_chars += min(len(reasoning), remaining)
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    index = call.get("index")
                    if not isinstance(index, int):
                        index = len(self._tool_calls)
                    target = self._tool_calls.setdefault(
                        index, {"id": None, "type": "function",
                                "function": {"name": None, "arguments": ""}})
                    if isinstance(call.get("id"), str):
                        target["id"] = call["id"]
                    function = call.get("function")
                    if isinstance(function, dict):
                        if isinstance(function.get("name"), str):
                            target["function"]["name"] = function["name"]
                        arguments = function.get("arguments")
                        if isinstance(arguments, str):
                            if self._tool_call_chars <= MAX_CAPTURE_CHARS:
                                target["function"]["arguments"] += arguments
                                self._tool_call_chars += len(arguments)
                            else:
                                self.truncated = True
            self._server_tool_calls_chars = self._append_bounded_entries(
                self._server_tool_calls,
                self._server_tool_calls_chars,
                delta.get("server_tool_calls"),
            )
            self._annotations_chars = self._append_bounded_entries(
                self._annotations,
                self._annotations_chars,
                delta.get("annotations"),
            )

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            line, self._buffer = self._buffer[:index], self._buffer[index + 1:]
            self._process_line(line)

    def finish(self) -> None:
        """Flush a final SSE line that was not terminated by a trailing newline."""
        if self._buffer:
            line, self._buffer = self._buffer, b""
            self._process_line(line)

    def document(self) -> dict[str, Any]:
        content = "".join(self._content)
        if len(content) > MAX_CAPTURE_CHARS:
            content = content[:MAX_CAPTURE_CHARS]
            self.truncated = True
        result = {
            "content": content,
            "tool_calls": [self._tool_calls[index] for index in sorted(self._tool_calls)],
            "finish_reason": self.finish_reason,
            "model": self.model,
            "chunks": self.chunks,
            "truncated": bool(self.truncated or self._server_truncated),
        }
        if self._reasoning:
            result["reasoning_content"] = "".join(self._reasoning)[:MAX_CAPTURE_CHARS]
        if self._server_tool_calls:
            result["server_tool_calls"] = self._server_tool_calls
        if self._annotations:
            result["annotations"] = self._annotations
        return result


class _ResponsesSSECapture:
    """Incrementally parse OpenAI Responses API SSE events while relaying bytes.

    Codex Responses streams terminate on ``response.completed`` / ``response.done``
    (never ``data: [DONE]``) and carry token usage under ``response.usage``.
    """

    def __init__(self) -> None:
        self._buffer = b""
        self._current_event: str | None = None
        self._data_lines: list[str] = []
        self.usage: dict[str, Any] | None = None
        self.model: str | None = None
        self.response_id: str | None = None
        self.finish_reason: str | None = None
        self.chunks = 0
        self.truncated = False
        self.done = False
        self.failed = False
        self.error_message: str | None = None
        self.error_code: str | None = None
        self.incomplete_details: dict[str, Any] | None = None
        self._content: list[str] = []
        self._content_chars = 0
        self._had_text_deltas = False
        self._reasoning: list[str] = []
        self._reasoning_chars = 0
        self._had_reasoning_deltas = False
        self._tool_calls: list[dict[str, Any]] = []
        self._seen_tool_call_ids: set[str] = set()
        self._tool_call_chars = 0

    def _append_content(self, text: str) -> None:
        if not text:
            return
        if self._content_chars < MAX_CAPTURE_CHARS:
            remaining = MAX_CAPTURE_CHARS - self._content_chars
            self._content.append(text[:remaining])
            self._content_chars += min(len(text), remaining)
            if len(text) > remaining:
                self.truncated = True
        else:
            self.truncated = True

    def _append_reasoning(self, text: str) -> None:
        if not text:
            return
        if self._reasoning_chars < MAX_CAPTURE_CHARS:
            remaining = MAX_CAPTURE_CHARS - self._reasoning_chars
            self._reasoning.append(text[:remaining])
            self._reasoning_chars += min(len(text), remaining)
            if len(text) > remaining:
                self.truncated = True

    def _append_tool_call(self, item: dict[str, Any]) -> None:
        call_id = item.get("call_id") or item.get("id")
        if isinstance(call_id, str) and call_id:
            if call_id in self._seen_tool_call_ids:
                return
        if len(self._tool_calls) >= MAX_CAPTURE_SERVER_ENTRIES:
            self.truncated = True
            return
        item_type = item.get("type")
        if item_type == "function_call":
            args = item.get("arguments")
            args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, default=str)
            entry = {
                "id": call_id,
                "type": "function",
                "function": {"name": item.get("name"), "arguments": args_str},
            }
        elif item_type == "custom_tool_call":
            raw_input = item.get("input")
            inp_str = raw_input if isinstance(raw_input, str) else json.dumps(raw_input, ensure_ascii=False, default=str)
            entry = {
                "id": call_id,
                "type": "custom",
                "function": {"name": item.get("name"), "arguments": inp_str},
            }
        else:
            return
        try:
            encoded_len = len(json.dumps(entry, ensure_ascii=False, default=str))
        except Exception:
            encoded_len = MAX_CAPTURE_CHARS + 1
        if self._tool_call_chars + encoded_len > MAX_CAPTURE_CHARS:
            self.truncated = True
            return
        if isinstance(call_id, str) and call_id:
            self._seen_tool_call_ids.add(call_id)
        self._tool_calls.append(entry)
        self._tool_call_chars += encoded_len

    def _record_output_item(self, item: Any, *, backfill_text: bool = False) -> None:
        if not isinstance(item, dict):
            return
        item_type = item.get("type")
        if not backfill_text and item_type in {"function_call", "custom_tool_call"}:
            self._append_tool_call(item)
        elif backfill_text and item_type == "message" and not self._had_text_deltas:
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                    text = part.get("text")
                    if isinstance(text, str):
                        self._append_content(text)
        elif backfill_text and item_type == "reasoning" and not self._had_reasoning_deltas:
            for part in (item.get("summary") or []) + (item.get("content") or []):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    self._append_reasoning(part["text"])

    def _dispatch_event(self, event_name: str | None, data_text: str) -> None:
        if not data_text:
            return
        if data_text == "[DONE]":
            self.done = True
            return
        try:
            record = json.loads(data_text)
        except ValueError:
            return
        if not isinstance(record, dict):
            return
        self.chunks += 1
        ev_type = record.get("type") or event_name or ""
        if ev_type == "response.output_text.delta":
            delta = record.get("delta")
            if isinstance(delta, str) and delta:
                self._had_text_deltas = True
                self._append_content(delta)
        elif ev_type in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            delta = record.get("delta")
            if isinstance(delta, str) and delta:
                self._had_reasoning_deltas = True
                self._append_reasoning(delta)
        elif ev_type == "response.output_item.done":
            self._record_output_item(record.get("item"), backfill_text=False)
        elif ev_type in {"response.completed", "response.done", "response.incomplete"}:
            self.done = True
            resp = record.get("response") if isinstance(record.get("response"), dict) else record
            if isinstance(resp.get("usage"), dict):
                self.usage = dict(resp["usage"])
            model = resp.get("model")
            if isinstance(model, str) and model:
                self.model = model
            resp_id = resp.get("id")
            if isinstance(resp_id, str) and resp_id:
                self.response_id = resp_id
            status = resp.get("status")
            if isinstance(status, str) and status:
                self.finish_reason = status
            elif ev_type == "response.incomplete":
                self.finish_reason = "incomplete"
            inc_details = resp.get("incomplete_details")
            if isinstance(inc_details, dict):
                self.incomplete_details = dict(inc_details)
            outputs = resp.get("output")
            if isinstance(outputs, list):
                for item in outputs:
                    self._record_output_item(item, backfill_text=False)
                for item in outputs:
                    self._record_output_item(item, backfill_text=True)
        elif ev_type in {"response.failed", "error"}:
            self.failed = True
            resp = record.get("response") if isinstance(record.get("response"), dict) else record
            err = resp.get("error") if isinstance(resp.get("error"), dict) else record.get("error")
            if isinstance(err, dict):
                raw_code = err.get("code") or err.get("type")
                if isinstance(raw_code, str) and raw_code.strip():
                    self.error_code = raw_code.strip().lower()[:100]
            elif isinstance(record.get("code"), str) and record["code"].strip():
                self.error_code = record["code"].strip().lower()[:100]
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                self.error_message = err["message"][:400]
            elif isinstance(record.get("message"), str):
                self.error_message = record["message"][:400]
            else:
                self.error_message = ev_type
            status = resp.get("status")
            if isinstance(status, str) and status:
                self.finish_reason = status
            if isinstance(resp.get("usage"), dict):
                self.usage = dict(resp["usage"])

    def _process_line(self, raw_line: bytes) -> None:
        line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
        if line == "":
            if self._data_lines:
                self._dispatch_event(self._current_event, "\n".join(self._data_lines))
                self._data_lines = []
            self._current_event = None
            return
        if line.startswith(":"):
            return
        if line.startswith("event:"):
            self._current_event = line[6:].strip()
        elif line.startswith("data:"):
            self._data_lines.append(line[5:].lstrip(" "))

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while True:
            index = self._buffer.find(b"\n")
            if index < 0:
                break
            line, self._buffer = self._buffer[:index], self._buffer[index + 1:]
            self._process_line(line)

    def finish(self) -> None:
        if self._buffer:
            line, self._buffer = self._buffer, b""
            self._process_line(line)
        if self._data_lines:
            self._dispatch_event(self._current_event, "\n".join(self._data_lines))
            self._data_lines = []
        self._current_event = None

    def document(self) -> dict[str, Any]:
        content = "".join(self._content)
        if len(content) > MAX_CAPTURE_CHARS:
            content = content[:MAX_CAPTURE_CHARS]
            self.truncated = True
        result: dict[str, Any] = {
            "content": content,
            "tool_calls": list(self._tool_calls),
            "finish_reason": self.finish_reason,
            "model": self.model,
            "response_id": self.response_id,
            "chunks": self.chunks,
            "truncated": bool(self.truncated),
        }
        if self._reasoning:
            result["reasoning_content"] = "".join(self._reasoning)[:MAX_CAPTURE_CHARS]
        if self.incomplete_details is not None:
            result["incomplete_details"] = dict(self.incomplete_details)
        return result


class PiModelProxy:
    """The loopback OpenAI-compatible proxy for one Pi runner process."""

    def __init__(self, model: dict[str, Any], rpc_client: Any, *,
                 agent_id: str, role: str = "player",
                 purpose: str = "agent_decision",
                 host: str = "127.0.0.1",
                 socket_path: str | os.PathLike[str] | None = None,
                 transport: httpx.BaseTransport | None = None,
                 artifact_budget: ArtifactBudget | None = None,
                 client_api_key: str | None = None,
                 on_client_authenticated: Any = None,
                 allowed_peer_pid: int | None = None,
                 forwarder_token: str | None = None,
                 upstream_api_key: str | None = None,
                 runtime_label: str = "pi",
                 codex_auth: Any = None) -> None:
        if not isinstance(model, dict):
            raise ValueError("Pi model config must be an object")
        self.model = model
        self.model_id = str(model.get("model") or "")
        if not self.model_id:
            raise ValueError("Pi model config needs a model id")
        kind = str(model.get("kind") or "")
        self.is_codex = kind in RESPONSES_MODEL_KINDS
        self.uses_codex_oauth = kind == "codex_responses"
        self.runtime_label = str(runtime_label or "pi")
        self._codex_auth = codex_auth if self.uses_codex_oauth else None
        self.server_tools = (
            [] if self.is_codex else normalize_server_tools(model.get("server_tools"))
        )
        forwarder_socket = model.get("model_forwarder_socket")
        if forwarder_socket is not None:
            if not isinstance(forwarder_socket, str) or not forwarder_socket:
                raise ValueError("Pi model forwarder socket must be a path")
            token = (forwarder_token if isinstance(forwarder_token, str) and forwarder_token
                     else os.environ.get(ENV_MODEL_FORWARDER_TOKEN))
            if not isinstance(token, str) or not token:
                raise ProxyInfraError(
                    "model forwarder token is missing from the runner environment")
            self.forwarder_socket = forwarder_socket
            self.forwarder_token = token
            self.upstream_url = (
                MODEL_FORWARDER_CODEX_ENDPOINT if self.is_codex
                else MODEL_FORWARDER_ENDPOINT
            )
            self._transport = (transport if transport is not None
                               else httpx.HTTPTransport(uds=forwarder_socket))
        else:
            self.forwarder_socket = None
            self.forwarder_token = None
            if self.uses_codex_oauth:
                self.upstream_url = _upstream_codex_responses_url(
                    str(model.get("base_url") or DEFAULT_CODEX_BASE_URL)
                )
                if self._codex_auth is None:
                    from .codex_auth import CodexOAuthManager
                    self._codex_auth = CodexOAuthManager(model.get("codex_auth_path"))
            elif self.is_codex:
                raw_base = str(model.get("base_url") or "").strip()
                if not raw_base:
                    raise ProxyInfraError("model base_url is required for openai_responses")
                self.upstream_url = _upstream_codex_responses_url(raw_base)
            else:
                self.upstream_url = _upstream_chat_url(str(model.get("base_url") or ""))
        self.rpc = rpc_client
        self.agent_id = agent_id
        self.role = role if role in {"player", "observer"} else "player"
        self.purpose = purpose if purpose in {"agent_decision", "observer_review",
                                              "context_compaction"} else "agent_decision"
        self.host = host
        if socket_path is None:
            self._socket_path: str | None = None
        elif is_abstract_unix_socket(socket_path):
            self._socket_path = str(socket_path)
        else:
            self._socket_path = str(Path(socket_path))
        self.socket_path: str | None = self._socket_path
        if self.forwarder_socket is None:
            self._transport = transport
        timeout = model.get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            self.timeout_s = max(1.0, float(timeout))
        except (TypeError, ValueError):
            self.timeout_s = DEFAULT_TIMEOUT_S
        default_resp_cap = CODEX_MAX_RESPONSE_BYTES if self.is_codex else MAX_RESPONSE_ARTIFACT_BYTES
        ceiling_resp_cap = CODEX_MAX_RESPONSE_BYTES_CEILING if self.is_codex else MAX_RESPONSE_ARTIFACT_BYTES
        try:
            self.max_response_bytes = max(
                1024,
                min(int(model.get("max_response_bytes") or default_resp_cap), ceiling_resp_cap),
            )
        except (TypeError, ValueError):
            self.max_response_bytes = default_resp_cap
        self.api_key_env = model.get("api_key_env")
        self.upstream_api_key = (
            str(upstream_api_key) if isinstance(upstream_api_key, str) and upstream_api_key
            else None
        )
        self.client_api_key = (str(client_api_key) if client_api_key else None)
        self._on_client_authenticated = on_client_authenticated
        # Fail-closed kernel SO_PEERCRED gate for AF_UNIX mode.
        self._peer_gate = PeerCredGate(allowed_pid=allowed_peer_pid)
        self._client_authenticated = False
        self._auth_lock = threading.Lock()
        self.artifact_budget = (artifact_budget if artifact_budget is not None
                                else ArtifactBudget())
        self._lock = threading.Lock()
        self._request_count = 0
        self.denials = 0
        self.upstream_errors = 0
        self.consecutive_upstream_errors = 0
        self.fatal_upstream_error = False
        self.last_upstream_status: int | None = None
        self.ledger_errors = 0
        self.proxy_errors = 0
        self.consecutive_proxy_errors = 0
        self.last_proxy_error: str | None = None
        self.closed = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._socket_stat: os.stat_result | None = None
        self._http_client: httpx.Client | None = None
        self._http_client_lock = threading.Lock()
        self.base_url = ""

    # -- lifecycle ------------------------------------------------------
    def start(self) -> str:
        """Bind on AF_UNIX (preferred) or optional loopback TCP and serve."""
        if self._server is not None:
            return self.base_url
        handler_class = type("BoundProxyHandler", (_ProxyHandler,), {"proxy": self})
        if self._socket_path is not None:
            if is_abstract_unix_socket(self._socket_path):
                server: ThreadingHTTPServer = _ProxyUnixHTTPServer(
                    self._socket_path, handler_class)
            else:
                path = Path(self._socket_path)
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    existing = path.lstat()
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if not stat.S_ISSOCK(existing.st_mode):
                        raise ValueError("model proxy socket path is occupied by a non-socket")
                    path.unlink()
                with _UMASK_LOCK:
                    old_umask = os.umask(0o077)
                    try:
                        server = _ProxyUnixHTTPServer(str(path), handler_class)
                    finally:
                        os.umask(old_umask)
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                self._socket_stat = path.lstat()
            self._server = server
            self.base_url = "http://mcproxy.invalid/v1"
        else:
            server = _ProxyHTTPServer((self.host, 0), handler_class)
            port = int(server.server_address[1])
            self._server = server
            self.base_url = f"http://{self.host}:{port}/v1"
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.1},
                                  name="pi-model-proxy", daemon=True)
        self._thread = thread
        thread.start()
        return self.base_url

    def _upstream_client(self) -> httpx.Client:
        """Reuse the provider connection pool across Pi turns.

        Pi issues one model call after another for an agent. Creating and
        tearing down an httpx client (and a Unix-socket connection for the
        forwarder path) on every turn adds avoidable handshake latency to the
        model chain. The client is thread-safe for this proxy's request rate.
        """
        with self._http_client_lock:
            if self._http_client is None:
                self._http_client = httpx.Client(
                    timeout=self.timeout_s, transport=self._transport,
                    limits=_HTTP_POOL_LIMITS,
                    trust_env=(self.forwarder_socket is None
                               and not _is_loopback_url(self.upstream_url)))
            return self._http_client

    def stop(self) -> None:
        self.closed = True
        client, self._http_client = self._http_client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        saved, self._socket_stat = self._socket_stat, None
        if saved is not None and self._socket_path and not is_abstract_unix_socket(self._socket_path):
            path = Path(self._socket_path)
            try:
                current = path.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and current.st_dev == saved.st_dev and current.st_ino == saved.st_ino:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

    def __enter__(self) -> "PiModelProxy":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> bool:
        self.stop()
        return False

    # -- durable metering ----------------------------------------------
    def _call(self, method: str, params: dict[str, Any] | None = None,
              *, timeout_s: float | None = None) -> Any:
        if timeout_s is None:
            return self.rpc.call_sync(method, params if params is not None else {})
        return self.rpc.call_sync(method, params if params is not None else {},
                                  timeout_s=timeout_s)

    def _append(self, kind: str, payload: dict[str, Any]) -> None:
        self._call("recorder.append", {"kind": kind, "payload": payload,
                                       "kwargs": {"actor_id": self.agent_id}})

    def _put_artifact(self, value: Any, limit: int,
                      kind: str = "artifact") -> dict[str, Any] | None:
        text, _truncated = _bounded(value, limit)
        text = budgeted_artifact_text(self.artifact_budget, kind, text)
        result = self._call("recorder.put_artifact", {"text": text})
        return result if isinstance(result, dict) else None

    def _next_turn(self) -> int:
        with self._lock:
            self._request_count += 1
            return self._request_count

    def _note_denial(self) -> None:
        with self._lock:
            self.denials += 1

    def _note_upstream_error(self, status: int | None = None, *, fatal: bool = False) -> None:
        with self._lock:
            self.upstream_errors += 1
            self.consecutive_upstream_errors += 1
            if fatal:
                self.fatal_upstream_error = True
            if status is not None:
                self.last_upstream_status = status
                # Authentication/authorization and malformed-request errors
                # cannot be fixed by Pi retrying or continuing the session.
                if 400 <= status < 500 and status not in {408, 409, 425, 429}:
                    self.fatal_upstream_error = True

    def _note_upstream_success(self) -> None:
        with self._lock:
            self.consecutive_upstream_errors = 0
            self.last_upstream_status = None
            self.fatal_upstream_error = False
            self.consecutive_proxy_errors = 0
            self.last_proxy_error = None

    def _note_proxy_error(self, reason: str) -> None:
        with self._lock:
            self.proxy_errors += 1
            self.consecutive_proxy_errors += 1
            self.last_proxy_error = str(reason)[:200]

    def _clear_proxy_errors(self) -> None:
        with self._lock:
            self.consecutive_proxy_errors = 0
            self.last_proxy_error = None

    @staticmethod
    def _client_alive(handler: "_ProxyHandler") -> bool:
        """Best-effort detection of a Pi client that disconnected while paused."""
        connection = getattr(handler, "connection", None)
        if connection is None:
            return False
        try:
            fd = connection.fileno()
            if fd < 0:
                return False
            if hasattr(select, "poll"):
                poller = select.poll()
                poller.register(
                    fd,
                    select.POLLIN | select.POLLERR | select.POLLHUP | select.POLLNVAL,
                )
                events = poller.poll(0)
                if not events:
                    return True
                if events[0][1] & (select.POLLERR | select.POLLNVAL):
                    return False
            else:
                readable, _, _ = select.select([connection], [], [], 0)
                if not readable:
                    return True
            return bool(connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT))
        except (BlockingIOError, InterruptedError):
            return True
        except (OSError, ValueError):
            return False

    def _note_ledger_error(self) -> None:
        with self._lock:
            self.ledger_errors += 1

    # -- AF_UNIX SO_PEERCRED allowlist ----------------------------------
    def set_allowed_peer_pid(self, pid: int | None) -> None:
        self._peer_gate.set_allowed_pid(pid)

    @property
    def allowed_peer_pid(self) -> int | None:
        return self._peer_gate.allowed_pid

    def peer_allowed(self, connection: Any) -> bool:
        """Verify peer identity via kernel SO_PEERCRED (fail-closed on UDS)."""
        if self._socket_path is not None:
            return self._peer_gate.peer_allowed(connection)
        # Optional loopback TCP mode (used only by legacy unit tests when
        # socket_path is None): allow only when no PID allowlist was requested.
        if self._peer_gate.allowed_pid is None:
            return True
        return False

    # -- HTTP handling --------------------------------------------------

    def _authenticate_client(self, handler: "_ProxyHandler") -> bool:
        """Validate the per-run Pi CLI credential on local model requests.

        This is not an operator secret: it only stops a model-directed shell from
        using the runner's loopback model proxy directly. A missing/wrong key is
        rejected before any budget spend or upstream call.
        """
        if self.client_api_key is None:
            return True
        header = handler.headers.get("authorization", "")
        expected = LOCAL_AUTH_SCHEME + " " + self.client_api_key
        if not isinstance(header, str) or not hmac.compare_digest(header, expected):
            handler._send_json(401, {"error": {
                "message": "invalid local model proxy credential",
                "type": "invalid_request_error"}})
            return False
        callback = None
        with self._auth_lock:
            if not self._client_authenticated:
                self._client_authenticated = True
                callback = self._on_client_authenticated
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
        return True

    def _handle_get(self, handler: "_ProxyHandler") -> None:
        path = urlsplit(handler.path).path.rstrip("/")
        if not self._authenticate_client(handler):
            return
        if path == "/v1/models":
            handler._send_json(200, {"object": "list", "data": [{
                "id": self.model_id, "object": "model", "owned_by": "mcproxy",
                "created": int(time.time())}]})
            return
        handler._send_json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def _handle_post(self, handler: "_ProxyHandler") -> None:
        path = urlsplit(handler.path).path.rstrip("/")
        if self.is_codex:
            if path not in {MODEL_FORWARDER_CODEX_PATH, "/v1/responses"}:
                handler._send_json(404, {"error": {"message": "not found",
                                                   "type": "invalid_request_error"}})
                return
        elif path != "/v1/chat/completions":
            handler._send_json(404, {"error": {"message": "not found",
                                               "type": "invalid_request_error"}})
            return
        if not self._authenticate_client(handler):
            return
        raw, read_status = _read_http_request_body(handler, MAX_REQUEST_BODY_BYTES)
        if raw is None:
            handler._send_json(read_status, {"error": {
                "message": "request body size is invalid" if read_status == 413 else "malformed request body",
                "type": "invalid_request_error"}})
            return
        try:
            body = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            handler._send_json(400, {"error": {"message": "request body is not valid JSON",
                                               "type": "invalid_request_error"}})
            return
        if not isinstance(body, dict):
            handler._send_json(400, {"error": {"message": "request body must be an object",
                                               "type": "invalid_request_error"}})
            return
        try:
            if self.is_codex:
                self._serve_responses(handler, body, raw)
            else:
                self._serve_chat(handler, body, raw)
        except (BrokenPipeError, ConnectionResetError):
            # Client went away mid-stream; the reservation is settled by the
            # inner finally block and no response can be delivered.
            return

    @staticmethod
    def _is_compaction_request(body: dict[str, Any]) -> bool:
        messages = body.get("messages")
        if not isinstance(messages, list):
            return False
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") not in {"system", "developer"}:
                continue
            content = msg.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = " ".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
                )
            else:
                text = ""
            if "context summarization assistant" in text.lower():
                return True
        return False

    def _build_upstream_body(self, body: dict[str, Any], *, is_compaction: bool = False) -> dict[str, Any]:
        """Apply operator-configured extra_body defaults without clobbering protocol keys."""
        upstream_body = dict(body)
        extra_body = self.model.get("extra_body")
        if is_compaction:
            raw_effort = self.model.get("compaction_reasoning_effort")
            compaction_effort = (
                raw_effort.strip().lower()
                if isinstance(raw_effort, str)
                else "low"
            )
            extra_thinking_enabled = (
                isinstance(extra_body, dict)
                and isinstance(extra_body.get("thinking"), dict)
                and extra_body["thinking"].get("type") == "enabled"
            ) or (
                isinstance(upstream_body.get("thinking"), dict)
                and upstream_body["thinking"].get("type") == "enabled"
            )
            use_low_thinking = (
                extra_thinking_enabled
                and compaction_effort not in {"off", "none", "disabled", ""}
            )
            if isinstance(extra_body, dict):
                for key, value in extra_body.items():
                    if not isinstance(key, str) or key in _PROTECTED_UPSTREAM_KEYS:
                        continue
                    if key in {"reasoning_effort", "thinking"}:
                        continue
                    upstream_body[key] = copy.deepcopy(value)
            if use_low_thinking:
                upstream_body["thinking"] = {"type": "enabled"}
                upstream_body["reasoning_effort"] = compaction_effort
            else:
                upstream_body.pop("reasoning_effort", None)
                if (isinstance(extra_body, dict) and "thinking" in extra_body) or "thinking" in upstream_body:
                    upstream_body["thinking"] = {"type": "disabled"}
            upstream_body["model"] = self.model_id
            return upstream_body
        if isinstance(extra_body, dict):
            for key, value in extra_body.items():
                if isinstance(key, str) and key not in _PROTECTED_UPSTREAM_KEYS:
                    upstream_body[key] = copy.deepcopy(value)
        if self.server_tools:
            tools = upstream_body.get("tools")
            if isinstance(tools, list) and len(tools) > 0:
                existing_types = {
                    item.get("type") for item in tools if isinstance(item, dict)
                }
                merged = list(tools)
                for server_tool in self.server_tools:
                    if server_tool["type"] not in existing_types:
                        merged.append(copy.deepcopy(server_tool))
                        existing_types.add(server_tool["type"])
                upstream_body["tools"] = merged
                if isinstance(upstream_body.get("messages"), list):
                    upstream_body["messages"] = _flatten_text_content_messages(
                        upstream_body["messages"]
                    )
        upstream_body["model"] = self.model_id
        return upstream_body

    # -- one model attempt ----------------------------------------------
    def _serve_chat(self, handler: "_ProxyHandler", body: dict[str, Any],
                    raw: bytes) -> None:
        # 1. Admission gate: paused/stopped runs and exhausted budgets never
        #    reach the upstream model. The wait is bounded and the client is
        #    re-checked afterwards so a disconnected request that was queued
        #    behind a long pause cannot spend a model call after resume.
        if not self._client_alive(handler):
            return
        try:
            admission = self._call("budget.wait_admission",
                                   timeout_s=ADMISSION_WAIT_TIMEOUT_S)
        except Exception as exc:
            if getattr(exc, "error_type", "") == "TimeoutError":
                handler._send_json(503, {"error": {
                    "message": "run is paused; model admission timed out",
                    "type": "service_unavailable"}})
            else:
                self._note_proxy_error("budget admission unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {"message": "budget admission unavailable",
                                                   "type": "service_unavailable"}})
            return
        if not self._client_alive(handler):
            return
        if isinstance(admission, dict) and (admission.get("admitted") is False
                                            or admission.get("stop") is True):
            self._note_denial()
            message = ("run is paused or stopped" if admission.get("stop")
                       else "budget admission is closed")
            handler._send_json(429, {"error": {"message": message,
                                               "type": "budget_exhausted"}})
            return
        try:
            self._call("budget.validate_request", {"request_bytes": len(raw)})
        except Exception as exc:
            if getattr(exc, "error_type", "") in {"BudgetExhausted"}:
                self._note_denial()
                handler._send_json(429, {"error": {
                    "message": "model request exceeds the budget bound",
                    "type": "budget_exhausted"}})
            else:
                self._note_proxy_error("budget validation unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "budget validation unavailable",
                    "type": "service_unavailable"}})
            return
        if not self._client_alive(handler):
            return

        is_compaction = (
            str(handler.headers.get("x-mc-request-purpose", "")).strip().lower() == "compaction"
            or self._is_compaction_request(body)
        )
        budget_purpose = "context_compaction" if is_compaction else self.purpose
        effective_purpose = "compaction" if is_compaction else self.purpose

        # 2. Reserve exactly one model attempt.
        try:
            reservation = self._call("budget.reserve",
                                     {"purpose": budget_purpose, "role": self.role})
        except Exception as exc:
            if getattr(exc, "error_type", "") in {"BudgetExhausted"}:
                self._note_denial()
                handler._send_json(429, {"error": {
                    "message": "team model budget exhausted",
                    "type": "budget_exhausted"}})
            else:
                self._note_proxy_error("model admission unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "model admission unavailable",
                    "type": "service_unavailable"}})
            return
        if not isinstance(reservation, str) or not reservation:
            self._note_proxy_error("model admission returned no reservation")
            handler.close_connection = True
            handler._send_json(503, {"error": {"message": "model admission returned no reservation",
                                              "type": "service_unavailable"}})
            return

        turn = self._next_turn()
        started = time.monotonic()
        usage: dict[str, Any] = copy.deepcopy(ZERO_USAGE)
        response_document: dict[str, Any] | None = None
        sent = False
        client_gone = False
        response_started = False
        stream_error: BaseException | None = None
        upstream_error_status: int | None = None
        upstream_error_excerpt = ""
        try:
            upstream_body = self._build_upstream_body(body, is_compaction=is_compaction)
            # 3. Durable request evidence before invoking the provider. A ledger
            #    failure is fail-closed: never spend budget without the record.
            try:
                request_ref = self._put_artifact(upstream_body, MAX_REQUEST_ARTIFACT_BYTES,
                                                 kind="model_request")
                self._append("model_request", {
                    "turn": turn, "request_ref": request_ref, "purpose": effective_purpose,
                    "role": self.role, "reservation_id": reservation, "runtime": "pi"})
            except Exception:
                self._note_ledger_error()
                self._note_proxy_error("model request could not be recorded")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "model request could not be recorded",
                    "type": "service_unavailable"}})
                return
            self._clear_proxy_errors()

            # 4. Upstream call; relay bytes and capture bounded evidence.
            encoded = json.dumps(upstream_body, ensure_ascii=False, default=str).encode("utf-8")
            headers = {"content-type": "application/json", "accept": "text/event-stream, application/json"}
            if self.forwarder_socket is not None:
                # The provider credential is added by the host-side forwarder and
                # never enters the runner container environment.
                headers[FORWARDER_TOKEN_HEADER] = self.forwarder_token
            else:
                api_key = (
                    self.upstream_api_key
                    or (os.environ.get(str(self.api_key_env)) if self.api_key_env else None)
                )
                if api_key:
                    headers["authorization"] = "Bearer " + api_key
            try:
                # Reuse one client per proxy; close it in stop(). Do not use a
                # context manager here, as that would tear down the pool after
                # every turn.
                with contextlib.nullcontext(self._upstream_client()) as client:
                    with client.stream("POST", self.upstream_url, content=encoded,
                                       headers=headers) as response:
                        sent = True
                        usage = dict(UNKNOWN_USAGE)
                        content_type = response.headers.get("content-type", "")
                        if response.status_code >= 400:
                            self._note_upstream_error(response.status_code)
                            upstream_error_status = response.status_code
                            # No completion was produced; do not charge the
                            # worst-case reservation for the failed attempt.
                            usage = copy.deepcopy(ZERO_USAGE)
                            payload = b""
                            for chunk in response.iter_bytes():
                                if len(payload) < 256 * 1024:
                                    payload += chunk[:256 * 1024 - len(payload)]
                            upstream_error_excerpt = payload.decode(
                                "utf-8", errors="replace")[:400]
                            response_document = None
                            handler._send_raw(response.status_code,
                                              {"content-type": "application/json",
                                               "connection": "close"},
                                              payload or json.dumps({
                                                  "error": {"message": "upstream model error",
                                                            "type": "upstream_error"}}).encode())
                            return
                        if "text/event-stream" in content_type:
                            capture = _SSECapture()
                            handler._send_stream_headers()
                            response_started = True
                            try:
                                for chunk in response.iter_bytes():
                                    capture.feed(chunk)
                                    handler._write_stream_chunk(chunk)
                            except (BrokenPipeError, ConnectionResetError):
                                client_gone = True
                                raise
                            except httpx.HTTPError as exc:
                                # Headers/chunks are already on the wire: a second
                                # HTTP response would corrupt Pi's SSE parser.
                                stream_error = exc
                                self._note_upstream_error(None)
                            capture.finish()
                            if stream_error is None and not capture.done:
                                stream_error = RuntimeError(
                                    "upstream SSE stream ended before the [DONE] terminator")
                                self._note_upstream_error(None)
                            if stream_error is not None:
                                handler.close_connection = True
                                usage = dict(UNKNOWN_USAGE)
                                response_document = None
                            else:
                                handler._end_stream()
                                usage = capture.usage or dict(UNKNOWN_USAGE)
                                response_document = capture.document()
                                self._note_upstream_success()
                        else:
                            payload = bytearray()
                            for chunk in response.iter_bytes():
                                if len(payload) < MAX_RESPONSE_ARTIFACT_BYTES:
                                    payload.extend(chunk[:MAX_RESPONSE_ARTIFACT_BYTES - len(payload)])
                            parsed = None
                            try:
                                parsed = json.loads(bytes(payload))
                            except (UnicodeDecodeError, ValueError):
                                parsed = None
                            usage = _usage_from_payload(parsed) or dict(UNKNOWN_USAGE)
                            response_document = {"json": parsed if parsed is not None
                                                 else bytes(payload).decode("utf-8", errors="replace")[:MAX_CAPTURE_CHARS]}
                            self._note_upstream_success()
                            handler._send_raw(200, {"content-type": content_type or "application/json",
                                                    "content-length": str(len(payload))},
                                              bytes(payload))
            except ProxyInfraError:
                raise
            except (BrokenPipeError, ConnectionResetError):
                client_gone = True
                raise
            except httpx.HTTPError as exc:
                self._note_upstream_error(None)
                stream_error = exc
                if not response_started:
                    handler._send_json(502, {
                        "error": {"message": "upstream model request failed",
                                  "type": "upstream_error"}})
                else:
                    # Never append a second HTTP response to a started stream.
                    handler.close_connection = True
                return
        finally:
            latency_ms = (time.monotonic() - started) * 1000
            # 5. Settle exactly once. Pre-send failures (sent=False) never
            #    incurred upstream work and settle ZERO_USAGE; sent failures
            #    settle conservative UNKNOWN_USAGE (except explicit HTTP >= 400
            #    which already set ZERO_USAGE).
            if not sent:
                settle_usage = copy.deepcopy(ZERO_USAGE)
            elif client_gone:
                settle_usage = dict(UNKNOWN_USAGE)
            else:
                settle_usage = dict(usage) if isinstance(usage, dict) else dict(UNKNOWN_USAGE)
            try:
                self._call("budget.settle", {"reservation_id": reservation,
                                             "usage": settle_usage})
            except Exception:
                self._note_ledger_error()
            if sent and not client_gone and response_document is not None \
                    and stream_error is None and upstream_error_status is None:
                try:
                    response_ref = self._put_artifact(response_document,
                                                      MAX_RESPONSE_ARTIFACT_BYTES,
                                                      kind="model_response")
                    self._append("model_response", {
                        "turn": turn, "response_ref": response_ref, "usage": settle_usage,
                        "latency_ms": round(latency_ms, 3), "purpose": effective_purpose,
                        "role": self.role, "reservation_id": reservation, "runtime": "pi"})
                except Exception:
                    self._note_ledger_error()
            elif upstream_error_status is not None and not client_gone:
                try:
                    self._append("model_error", {
                        "turn": turn,
                        "runtime": "pi",
                        "phase": "upstream_http",
                        "status_code": upstream_error_status,
                        "error": f"HTTP{upstream_error_status}",
                        "message": (upstream_error_excerpt
                                    or f"upstream model returned HTTP {upstream_error_status}"),
                        "latency_ms": round(latency_ms, 3),
                        "purpose": effective_purpose,
                        "role": self.role,
                        "reservation_id": reservation,
                    })
                except Exception:
                    self._note_ledger_error()
            elif (sent or stream_error is not None) and not client_gone:
                try:
                    error = stream_error
                    phase = "upstream_stream" if sent else "upstream_request"
                    self._append("model_error", {
                        "turn": turn,
                        "runtime": self.runtime_label,
                        "phase": phase,
                        "error": type(error).__name__ if error is not None else "IncompleteUpstreamStream",
                        "message": (str(error)[:300] if error is not None else
                                    "upstream stream ended before completion"),
                        "purpose": effective_purpose,
                        "role": self.role,
                        "reservation_id": reservation,
                    })
                except Exception:
                    self._note_ledger_error()

    def _serve_responses(self, handler: "_ProxyHandler", body: dict[str, Any],
                         raw: bytes) -> None:
        if not self._client_alive(handler):
            return
        try:
            admission = self._call("budget.wait_admission",
                                   timeout_s=ADMISSION_WAIT_TIMEOUT_S)
        except Exception as exc:
            if getattr(exc, "error_type", "") == "TimeoutError":
                handler._send_json(503, {"error": {
                    "message": "run is paused; model admission timed out",
                    "type": "service_unavailable"}})
            else:
                self._note_proxy_error("budget admission unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {"message": "budget admission unavailable",
                                                   "type": "service_unavailable"}})
            return
        if not self._client_alive(handler):
            return
        if isinstance(admission, dict) and (admission.get("admitted") is False
                                            or admission.get("stop") is True):
            self._note_denial()
            message = ("run is paused or stopped" if admission.get("stop")
                       else "budget admission is closed")
            handler._send_json(429, {"error": {"message": message,
                                               "type": "budget_exhausted"}})
            return
        try:
            self._call("budget.validate_request", {"request_bytes": len(raw)})
        except Exception as exc:
            if getattr(exc, "error_type", "") in {"BudgetExhausted"}:
                self._note_denial()
                handler._send_json(429, {"error": {
                    "message": "model request exceeds the budget bound",
                    "type": "budget_exhausted"}})
            else:
                self._note_proxy_error("budget validation unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "budget validation unavailable",
                    "type": "service_unavailable"}})
            return
        if not self._client_alive(handler):
            return

        is_compaction = _is_codex_compaction_headers(handler.headers)
        budget_purpose = "context_compaction" if is_compaction else self.purpose
        effective_purpose = "compaction" if is_compaction else self.purpose

        try:
            reservation = self._call("budget.reserve",
                                     {"purpose": budget_purpose, "role": self.role})
        except Exception as exc:
            if getattr(exc, "error_type", "") in {"BudgetExhausted"}:
                self._note_denial()
                handler._send_json(429, {"error": {
                    "message": "team model budget exhausted",
                    "type": "budget_exhausted"}})
            else:
                self._note_proxy_error("model admission unavailable")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "model admission unavailable",
                    "type": "service_unavailable"}})
            return
        if not isinstance(reservation, str) or not reservation:
            self._note_proxy_error("model admission returned no reservation")
            handler.close_connection = True
            handler._send_json(503, {"error": {"message": "model admission returned no reservation",
                                              "type": "service_unavailable"}})
            return

        turn = self._next_turn()
        started = time.monotonic()
        usage: dict[str, Any] = copy.deepcopy(ZERO_USAGE)
        response_document: dict[str, Any] | None = None
        sent = False
        client_gone = False
        response_started = False
        stream_error: BaseException | None = None
        upstream_error_status: int | None = None
        upstream_error_excerpt = ""
        try:
            try:
                request_ref = self._put_artifact(body, MAX_REQUEST_ARTIFACT_BYTES,
                                                 kind="model_request")
                self._append("model_request", {
                    "turn": turn, "request_ref": request_ref, "purpose": effective_purpose,
                    "role": self.role, "reservation_id": reservation,
                    "runtime": self.runtime_label, "model": str(body.get("model") or self.model_id)})
            except Exception:
                self._note_ledger_error()
                self._note_proxy_error("model request could not be recorded")
                handler.close_connection = True
                handler._send_json(503, {"error": {
                    "message": "model request could not be recorded",
                    "type": "service_unavailable"}})
                return
            self._clear_proxy_errors()

            headers = _extract_codex_headers(handler.headers) if self.uses_codex_oauth else {}
            headers["content-type"] = "application/json"
            headers["accept"] = "text/event-stream"
            if self.forwarder_socket is not None:
                headers[FORWARDER_TOKEN_HEADER] = self.forwarder_token
            elif self.uses_codex_oauth:
                if self._codex_auth is None:
                    raise ProxyInfraError("Codex OAuth manager is unavailable")
                try:
                    access_token, account_id = self._codex_auth.get_credentials()
                except Exception as exc:
                    is_transient = bool(getattr(exc, "transient", False))
                    self._note_upstream_error(503 if is_transient else 401)
                    upstream_error_status = 503 if is_transient else 401
                    upstream_error_excerpt = str(exc)[:300]
                    handler._send_json(503 if is_transient else 502, {
                        "error": {"message": (
                            "codex oauth refresh temporarily unavailable"
                            if is_transient else "codex oauth credentials unavailable"
                        ),
                                  "type": "service_unavailable" if is_transient else "authentication_error"}})
                    return
                headers["authorization"] = "Bearer " + access_token
                headers["chatgpt-account-id"] = account_id
                headers["originator"] = "codex_cli_rs"
            else:
                api_key = (
                    self.upstream_api_key
                    or (os.environ.get(str(self.api_key_env)) if self.api_key_env else None)
                )
                if not api_key:
                    self._note_upstream_error(401)
                    upstream_error_status = 401
                    upstream_error_excerpt = "missing upstream API key"
                    handler._send_json(401, {
                        "error": {"message": "missing upstream API key",
                                  "type": "authentication_error"}})
                    return
                headers["authorization"] = "Bearer " + api_key

            try:
                with contextlib.nullcontext(self._upstream_client()) as client:
                    attempt = 0
                    while True:
                        attempt += 1
                        with client.stream("POST", self.upstream_url, content=raw,
                                           headers=headers) as response:
                            sent = True
                            usage = dict(UNKNOWN_USAGE)
                            content_type = response.headers.get("content-type", "")
                            if (
                                response.status_code == 401
                                and self.uses_codex_oauth
                                and self.forwarder_socket is None
                                and self._codex_auth is not None
                                and attempt == 1
                            ):
                                failed_tok = headers.get("authorization", "")[7:]
                                try:
                                    new_tok, new_acct = self._codex_auth.get_credentials(
                                        force_refresh=True, failed_token=failed_tok)
                                    headers["authorization"] = "Bearer " + new_tok
                                    headers["chatgpt-account-id"] = new_acct
                                    continue
                                except Exception as exc:
                                    if getattr(exc, "transient", False):
                                        self._note_upstream_error(503)
                                        upstream_error_status = 503
                                        upstream_error_excerpt = str(exc)[:300]
                                        usage = copy.deepcopy(ZERO_USAGE)
                                        response_document = None
                                        handler._send_json(503, {
                                            "error": {
                                                "message": "codex oauth refresh temporarily unavailable",
                                                "type": "service_unavailable",
                                            }
                                        })
                                        return
                            if response.status_code >= 400:
                                self._note_upstream_error(response.status_code)
                                upstream_error_status = response.status_code
                                usage = copy.deepcopy(ZERO_USAGE)
                                payload = b""
                                for chunk in response.iter_bytes():
                                    if len(payload) < 256 * 1024:
                                        payload += chunk[:256 * 1024 - len(payload)]
                                upstream_error_excerpt = payload.decode(
                                    "utf-8", errors="replace")[:400]
                                response_document = None
                                err_headers = {
                                    "content-type": content_type or "application/json",
                                    "connection": "close",
                                }
                                for hk, hv in response.headers.items():
                                    lk = hk.lower()
                                    if lk == "retry-after" or lk.startswith("x-codex-"):
                                        err_headers[lk] = hv
                                handler._send_raw(response.status_code,
                                                  err_headers,
                                                  payload or json.dumps({
                                                      "error": {"message": "upstream model error",
                                                                "type": "upstream_error"}}).encode())
                                return
                            if (
                                "text/event-stream" in content_type.lower()
                                or (response.status_code == 200 and "json" not in content_type.lower())
                            ):
                                capture = _ResponsesSSECapture()
                                handler._send_stream_headers()
                                response_started = True
                                try:
                                    for chunk in response.iter_bytes():
                                        capture.feed(chunk)
                                        handler._write_stream_chunk(chunk)
                                except (BrokenPipeError, ConnectionResetError):
                                    client_gone = True
                                    raise
                                except httpx.HTTPError as exc:
                                    stream_error = exc
                                    self._note_upstream_error(None)
                                capture.finish()
                                if stream_error is None and not capture.done and not capture.failed:
                                    stream_error = RuntimeError(
                                        "upstream Responses SSE stream ended before response.completed")
                                    self._note_upstream_error(None)
                                if capture.failed:
                                    handler._end_stream()
                                    is_fatal = bool(
                                        capture.error_code
                                        and capture.error_code in _FATAL_RESPONSE_ERROR_CODES
                                    )
                                    self._note_upstream_error(None, fatal=is_fatal)
                                    stream_error = RuntimeError(
                                        capture.error_message or "upstream response failed")
                                    usage = capture.usage or dict(UNKNOWN_USAGE)
                                    response_document = None
                                    handler.close_connection = True
                                elif stream_error is not None:
                                    handler.close_connection = True
                                    usage = capture.usage or dict(UNKNOWN_USAGE)
                                    response_document = None
                                else:
                                    handler._end_stream()
                                    usage = capture.usage or dict(UNKNOWN_USAGE)
                                    response_document = capture.document()
                                    self._note_upstream_success()
                            else:
                                payload = bytearray()
                                too_large = False
                                for chunk in response.iter_bytes():
                                    if len(payload) + len(chunk) > self.max_response_bytes:
                                        too_large = True
                                        break
                                    payload.extend(chunk)
                                if too_large:
                                    self._note_upstream_error(None)
                                    upstream_error_status = 502
                                    upstream_error_excerpt = "upstream model response exceeded size limit"
                                    usage = dict(UNKNOWN_USAGE)
                                    response_document = None
                                    response_started = True
                                    handler._send_json(502, {
                                        "error": {"message": "upstream model response exceeded size limit",
                                                  "type": "upstream_error"}})
                                    return
                                parsed = None
                                try:
                                    parsed = json.loads(bytes(payload))
                                except (UnicodeDecodeError, ValueError):
                                    parsed = None
                                raw_bytes = bytes(payload)
                                if parsed is None and raw_bytes.lstrip().startswith((b"event:", b"data:", b":", b"id:")):
                                    capture = _ResponsesSSECapture()
                                    capture.feed(raw_bytes)
                                    capture.finish()
                                    if capture.failed:
                                        is_fatal = bool(
                                            capture.error_code
                                            and capture.error_code in _FATAL_RESPONSE_ERROR_CODES
                                        )
                                        self._note_upstream_error(None, fatal=is_fatal)
                                        stream_error = RuntimeError(
                                            capture.error_message or "upstream response failed")
                                        usage = capture.usage or dict(UNKNOWN_USAGE)
                                        response_document = None
                                        handler.close_connection = True
                                    elif not capture.done:
                                        self._note_upstream_error(None)
                                        stream_error = RuntimeError(
                                            "upstream Responses SSE stream ended before response.completed")
                                        usage = capture.usage or dict(UNKNOWN_USAGE)
                                        response_document = None
                                        handler.close_connection = True
                                    else:
                                        usage = capture.usage or dict(UNKNOWN_USAGE)
                                        response_document = capture.document()
                                        self._note_upstream_success()
                                else:
                                    usage = _usage_from_payload(parsed) or dict(UNKNOWN_USAGE)
                                    response_document = {"json": parsed if parsed is not None
                                                         else raw_bytes.decode("utf-8", errors="replace")[:MAX_CAPTURE_CHARS]}
                                    self._note_upstream_success()
                                response_started = True
                                handler._send_raw(200, {"content-type": content_type or "application/json",
                                                        "content-length": str(len(raw_bytes))},
                                                  raw_bytes)
                            return
            except ProxyInfraError:
                raise
            except (BrokenPipeError, ConnectionResetError):
                client_gone = True
                raise
            except httpx.HTTPError as exc:
                self._note_upstream_error(None)
                stream_error = exc
                if not response_started:
                    handler._send_json(502, {
                        "error": {"message": "upstream model request failed",
                                  "type": "upstream_error"}})
                else:
                    handler.close_connection = True
                return
        finally:
            latency_ms = (time.monotonic() - started) * 1000
            if not sent:
                settle_usage = copy.deepcopy(ZERO_USAGE)
            elif client_gone:
                settle_usage = dict(UNKNOWN_USAGE)
            else:
                settle_usage = dict(usage) if isinstance(usage, dict) else dict(UNKNOWN_USAGE)
            try:
                self._call("budget.settle", {"reservation_id": reservation,
                                             "usage": settle_usage})
            except Exception:
                self._note_ledger_error()
            if sent and not client_gone and response_document is not None \
                    and stream_error is None and upstream_error_status is None:
                try:
                    response_ref = self._put_artifact(response_document,
                                                      MAX_RESPONSE_ARTIFACT_BYTES,
                                                      kind="model_response")
                    self._append("model_response", {
                        "turn": turn, "response_ref": response_ref, "usage": settle_usage,
                        "latency_ms": round(latency_ms, 3), "purpose": effective_purpose,
                        "role": self.role, "reservation_id": reservation,
                        "runtime": self.runtime_label,
                        "model": response_document.get("model") or str(body.get("model") or self.model_id)})
                except Exception:
                    self._note_ledger_error()
            elif upstream_error_status is not None and not client_gone:
                try:
                    self._append("model_error", {
                        "turn": turn,
                        "runtime": self.runtime_label,
                        "phase": "upstream_http",
                        "status_code": upstream_error_status,
                        "error": f"HTTP{upstream_error_status}",
                        "message": (upstream_error_excerpt
                                    or f"upstream model returned HTTP {upstream_error_status}"),
                        "latency_ms": round(latency_ms, 3),
                        "purpose": effective_purpose,
                        "role": self.role,
                        "reservation_id": reservation,
                    })
                except Exception:
                    self._note_ledger_error()
            elif (sent or stream_error is not None) and not client_gone:
                try:
                    error = stream_error
                    phase = "upstream_stream" if sent else "upstream_request"
                    self._append("model_error", {
                        "turn": turn,
                        "runtime": self.runtime_label,
                        "phase": phase,
                        "error": type(error).__name__ if error is not None else "IncompleteUpstreamStream",
                        "message": (str(error)[:300] if error is not None else
                                    "upstream Responses stream ended before completion"),
                        "purpose": effective_purpose,
                        "role": self.role,
                        "reservation_id": reservation,
                    })
                except Exception:
                    self._note_ledger_error()


class _ProxyHandler(BaseHTTPRequestHandler):
    """One HTTP handler bound to a :class:`PiModelProxy` instance."""

    protocol_version = "HTTP/1.1"
    proxy: "PiModelProxy"

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(_HANDLER_IDLE_TIMEOUT_S)
        except OSError:
            pass

    def address_string(self) -> str:
        if isinstance(self.client_address, tuple) and self.client_address:
            return str(self.client_address[0])
        return "unix"

    def log_message(self, *_args: Any) -> None:
        # Never log request/response bodies or headers: they can contain
        # prompts, tool output and (for upstream calls) credentials.
        return

    def handle_one_request(self) -> None:
        # Reject non-Pi loopback peers before reading a request line so a
        # model-directed shell cannot even probe the endpoint (no HTTP reply).
        if not getattr(self, "_peer_checked", False):
            self._peer_checked = True
            self._peer_ok = self.proxy.peer_allowed(self.connection)
        if not self._peer_ok:
            self.close_connection = True
            return
        super().handle_one_request()

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.proxy._handle_get(self)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        try:
            self.connection.settimeout(max(_HANDLER_IDLE_TIMEOUT_S, self.proxy.timeout_s + 30.0))
        except OSError:
            pass
        try:
            self.proxy._handle_post(self)
        finally:
            try:
                self.connection.settimeout(_HANDLER_IDLE_TIMEOUT_S)
            except OSError:
                pass

    def _send_json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, {"content-type": "application/json",
                                "content-length": str(len(payload))}, payload)

    def _send_raw(self, status: int, headers: dict[str, str], payload: bytes) -> None:
        try:
            self.send_response(status)
            has_connection = any(k.lower() == "connection" for k in headers)
            for name, value in headers.items():
                self.send_header(name, str(value))
            if self.close_connection and not has_connection:
                self.send_header("connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_stream_headers(self) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close" if self.close_connection else "keep-alive")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()

    def _write_stream_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
        self.wfile.write(chunk)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _end_stream(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


# ---------------------------------------------------------------------------
# Host-side model forwarder (restricted-egress runner containers)
# ---------------------------------------------------------------------------

class _ProxyHTTPServer(ThreadingHTTPServer):
    """Proxy HTTP server that treats client disconnects as normal."""

    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _ProxyUnixHTTPServer(_ProxyHTTPServer):
    """Proxy HTTP server bound to an AF_UNIX socket (abstract or filesystem)."""

    address_family = socket.AF_UNIX

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "mcproxy.invalid"
        self.server_port = 0


class _ForwarderHandler(BaseHTTPRequestHandler):
    """One HTTP request relayed to the configured provider by the host."""

    protocol_version = "HTTP/1.1"
    forwarder: "PiModelForwarder"

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(_HANDLER_IDLE_TIMEOUT_S)
        except OSError:
            pass

    def address_string(self) -> str:
        if isinstance(self.client_address, tuple) and self.client_address:
            return str(self.client_address[0])
        return "unix"

    def log_message(self, *_args: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._send_json(405, {"error": {"message": "method not allowed",
                                        "type": "invalid_request_error"}})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        try:
            self.connection.settimeout(max(_HANDLER_IDLE_TIMEOUT_S, self.forwarder.timeout_s + 30.0))
        except OSError:
            pass
        try:
            self.forwarder._handle_post(self)
        finally:
            try:
                self.connection.settimeout(_HANDLER_IDLE_TIMEOUT_S)
            except OSError:
                pass

    def _send_json(self, status: int, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send_raw(status, {"content-type": "application/json",
                                "content-length": str(len(payload))}, payload)

    def _send_raw(self, status: int, headers: dict[str, str], payload: bytes) -> None:
        try:
            self.send_response(status)
            has_connection = any(k.lower() == "connection" for k in headers)
            for name, value in headers.items():
                self.send_header(name, str(value))
            if self.close_connection and not has_connection:
                self.send_header("connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_stream_headers(self, content_type: str) -> None:
        self.send_response(200)
        self.send_header("content-type", content_type or "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()

    def _write_stream_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
        self.wfile.write(chunk)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _end_stream(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


class _ThreadingUnixHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server bound to a Unix domain socket."""

    daemon_threads = True
    address_family = socket.AF_UNIX

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "model-forwarder"
        self.server_port = 0

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class PiModelForwarder:
    """Loopback-free egress allowlist for Pi runner containers.

    The Supervisor process owns this server: it binds a Unix domain socket inside
    the run directory (bind-mounted into the network-less runner container),
    authenticates a per-run token that only the runner-owned ``PiModelProxy``
    learns, and relays exactly ``POST /v1/chat/completions`` to the configured
    model endpoint with the Supervisor's provider credential. No other host or
    path is reachable, so a model-directed shell in the runner container cannot
    exfiltrate data or spend provider quota through arbitrary egress.
    """

    def __init__(self, model: dict[str, Any], *, socket_path: str | os.PathLike[str],
                 token: str, allowed_path: str | None = None,
                 owner_uid: int | None = None, owner_gid: int | None = None,
                 transport: httpx.BaseTransport | None = None,
                 codex_auth: Any = None) -> None:
        if not isinstance(model, dict):
            raise ValueError("Model forwarder needs a model configuration object")
        if not isinstance(token, str) or len(token) < 16 or "\x00" in token:
            raise ValueError("Model forwarder token must be a non-trivial string")
        kind = str(model.get("kind") or "")
        self.is_codex = kind in RESPONSES_MODEL_KINDS
        self.uses_codex_oauth = kind == "codex_responses"
        effective_path = (
            allowed_path
            if allowed_path is not None
            else (MODEL_FORWARDER_CODEX_PATH if self.is_codex else MODEL_FORWARDER_ALLOWED_PATH)
        )
        if not isinstance(effective_path, str) or not effective_path.startswith("/"):
            raise ValueError("Model forwarder path must be absolute")
        if self.uses_codex_oauth:
            self.upstream_url = _upstream_codex_responses_url(
                str(model.get("base_url") or DEFAULT_CODEX_BASE_URL)
            )
            if codex_auth is None:
                from .codex_auth import CodexOAuthManager
                codex_auth = CodexOAuthManager(model.get("codex_auth_path"))
            self._codex_auth = codex_auth
        elif self.is_codex:
            raw_base = str(model.get("base_url") or "").strip()
            if not raw_base:
                raise ProxyInfraError("model base_url is required for openai_responses")
            self.upstream_url = _upstream_codex_responses_url(raw_base)
            self._codex_auth = None
        else:
            self.upstream_url = _upstream_chat_url(str(model.get("base_url") or ""))
            self._codex_auth = None
        self.api_key_env = model.get("api_key_env")
        timeout = model.get("timeout_s", DEFAULT_TIMEOUT_S)
        try:
            self.timeout_s = max(1.0, min(float(timeout), 3600.0))
        except (TypeError, ValueError):
            self.timeout_s = DEFAULT_TIMEOUT_S
        try:
            self.max_request_bytes = max(
                1024, min(int(model.get("max_request_bytes") or
                             MODEL_FORWARDER_MAX_REQUEST_BYTES),
                          MAX_REQUEST_BODY_BYTES))
        except (TypeError, ValueError):
            self.max_request_bytes = MODEL_FORWARDER_MAX_REQUEST_BYTES
        default_resp_bytes = CODEX_MAX_RESPONSE_BYTES if self.is_codex else MODEL_FORWARDER_MAX_RESPONSE_BYTES
        resp_ceiling = CODEX_MAX_RESPONSE_BYTES_CEILING if self.is_codex else MAX_RESPONSE_ARTIFACT_BYTES
        try:
            self.max_response_bytes = max(
                1024, min(int(model.get("max_response_bytes") or default_resp_bytes),
                          resp_ceiling))
        except (TypeError, ValueError):
            self.max_response_bytes = default_resp_bytes
        self.socket_path = Path(socket_path)
        self.allowed_path = effective_path
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        self.token = token
        self._transport = transport
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._socket_stat: os.stat_result | None = None
        self._http_client: httpx.Client | None = None
        self._http_client_lock = threading.Lock()

    def _upstream_client(self) -> httpx.Client:
        with self._http_client_lock:
            if self._http_client is None:
                self._http_client = httpx.Client(
                    timeout=self.timeout_s, transport=self._transport,
                    limits=_HTTP_POOL_LIMITS,
                    trust_env=False)
            return self._http_client

    # -- lifecycle ------------------------------------------------------
    def start(self) -> str:
        if self._server is not None:
            return str(self.socket_path)
        path = self.socket_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        try:
            # The runner container often uses the run directory owner's uid
            # (Supervisor itself may be root). Let that uid traverse the mount
            # and read the socket; the per-run capability token still gates use.
            os.chmod(path.parent, 0o750)
            if self.owner_uid is not None and self.owner_gid is not None:
                os.chown(path.parent, self.owner_uid, self.owner_gid)
        except OSError:
            pass
        try:
            existing = path.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode):
                raise ValueError("model forwarder socket path is occupied by a non-socket")
            path.unlink()
        handler_class = type("BoundForwarderHandler", (_ForwarderHandler,),
                             {"forwarder": self})
        with _UMASK_LOCK:
            old_umask = os.umask(0o077)
            try:
                server = _ThreadingUnixHTTPServer(str(path), handler_class)
            finally:
                os.umask(old_umask)
        os.chmod(path, 0o600)
        if self.owner_uid is not None and self.owner_gid is not None:
            try:
                os.chown(path, self.owner_uid, self.owner_gid)
            except OSError:
                pass
        self._socket_stat = path.lstat()
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        name="pi-model-forwarder", daemon=True)
        self._thread.start()
        return str(path)

    def stop(self) -> None:
        with self._http_client_lock:
            client, self._http_client = self._http_client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        server, self._server = self._server, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        saved, self._socket_stat = self._socket_stat, None
        if saved is None:
            return
        try:
            current = self.socket_path.lstat()
        except FileNotFoundError:
            return
        try:
            if current.st_dev == saved.st_dev and current.st_ino == saved.st_ino:
                self.socket_path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> "PiModelForwarder":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> bool:
        self.stop()
        return False

    # -- relay ----------------------------------------------------------
    def _authorized(self, handler: _ForwarderHandler) -> bool:
        supplied = handler.headers.get(FORWARDER_TOKEN_HEADER, "")
        if not isinstance(supplied, str) or not supplied:
            return False
        return hmac.compare_digest(supplied, self.token)

    def _handle_post(self, handler: _ForwarderHandler) -> None:
        path = handler.path.split("?", 1)[0]
        if path != self.allowed_path:
            handler._send_json(404, {"error": {"message": "not found",
                                               "type": "invalid_request_error"}})
            return
        if not self._authorized(handler):
            handler._send_json(401, {"error": {"message": "unauthorized",
                                               "type": "authentication_error"}})
            return
        raw, read_status = _read_http_request_body(handler, self.max_request_bytes)
        if raw is None:
            handler._send_json(read_status, {"error": {
                "message": "request body size is invalid" if read_status == 413 else "malformed request body",
                "type": "invalid_request_error"}})
            return
        if self.is_codex and self.uses_codex_oauth:
            headers = _extract_codex_headers(handler.headers)
            headers["content-type"] = "application/json"
            headers["accept"] = "text/event-stream"
            try:
                access_token, account_id = self._codex_auth.get_credentials()
            except Exception as exc:
                is_transient = bool(getattr(exc, "transient", False))
                handler._send_json(503 if is_transient else 401, {
                    "error": {"message": (
                        "codex oauth refresh temporarily unavailable"
                        if is_transient else "codex oauth credentials unavailable"
                    ),
                              "type": "service_unavailable" if is_transient else "authentication_error"}})
                return
            headers["authorization"] = "Bearer " + access_token
            headers["chatgpt-account-id"] = account_id
            headers["originator"] = "codex_cli_rs"
        elif self.is_codex:
            headers = {"content-type": "application/json",
                       "accept": "text/event-stream"}
            api_key = os.environ.get(str(self.api_key_env)) if self.api_key_env else None
            if not api_key:
                handler._send_json(401, {
                    "error": {"message": "missing upstream API key",
                              "type": "authentication_error"}})
                return
            headers["authorization"] = "Bearer " + api_key
        else:
            headers = {"content-type": "application/json",
                       "accept": handler.headers.get("accept", "text/event-stream, application/json")}
            api_key = os.environ.get(str(self.api_key_env)) if self.api_key_env else None
            if api_key:
                headers["authorization"] = "Bearer " + api_key
        response_started = False
        try:
            with contextlib.nullcontext(self._upstream_client()) as client:
                attempt = 0
                while True:
                    attempt += 1
                    with client.stream("POST", self.upstream_url, content=raw,
                                       headers=headers) as response:
                        content_type = response.headers.get("content-type", "")
                        if (
                            self.uses_codex_oauth
                            and response.status_code == 401
                            and self._codex_auth is not None
                            and attempt == 1
                        ):
                            failed_tok = headers.get("authorization", "")[7:]
                            try:
                                new_tok, new_acct = self._codex_auth.get_credentials(
                                    force_refresh=True, failed_token=failed_tok)
                                headers["authorization"] = "Bearer " + new_tok
                                headers["chatgpt-account-id"] = new_acct
                                continue
                            except Exception as exc:
                                if getattr(exc, "transient", False):
                                    response_started = True
                                    handler._send_json(503, {
                                        "error": {
                                            "message": "codex oauth refresh temporarily unavailable",
                                            "type": "service_unavailable",
                                        }
                                    })
                                    return
                        if response.status_code >= 400:
                            payload = bytearray()
                            for chunk in response.iter_bytes():
                                if len(payload) < self.max_response_bytes:
                                    payload.extend(
                                        chunk[:self.max_response_bytes - len(payload)])
                            response_started = True
                            err_headers = {
                                "content-type": content_type or "application/json",
                                "content-length": str(len(payload)),
                            }
                            for hk, hv in response.headers.items():
                                lk = hk.lower()
                                if lk == "retry-after" or lk.startswith("x-codex-"):
                                    err_headers[lk] = hv
                            handler._send_raw(response.status_code, err_headers, bytes(payload))
                            return
                        if (
                            "text/event-stream" in content_type.lower()
                            or (self.is_codex and response.status_code == 200 and "json" not in content_type.lower())
                        ):
                            response_started = True
                            stream_ct = (
                                content_type
                                if "text/event-stream" in content_type.lower()
                                else "text/event-stream"
                            )
                            handler._send_stream_headers(stream_ct)
                            try:
                                for chunk in response.iter_bytes():
                                    handler._write_stream_chunk(chunk)
                            except (BrokenPipeError, ConnectionResetError):
                                handler.close_connection = True
                                return
                            handler._end_stream()
                        else:
                            payload = bytearray()
                            for chunk in response.iter_bytes():
                                if len(payload) + len(chunk) > self.max_response_bytes:
                                    response_started = True
                                    handler._send_json(502, {
                                        "error": {"message": "upstream model response exceeded size limit",
                                                  "type": "upstream_error"}})
                                    return
                                payload.extend(chunk)
                            response_started = True
                            handler._send_raw(200, {
                                "content-type": content_type or "application/json",
                                "content-length": str(len(payload))}, bytes(payload))
                        return
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            handler.close_connection = True
        except httpx.HTTPError:
            if response_started:
                # Never append a second HTTP response to a started stream.
                handler.close_connection = True
            else:
                handler._send_json(502, {
                    "error": {"message": "upstream model request failed",
                              "type": "upstream_error"}})
        except OSError:
            handler.close_connection = True
