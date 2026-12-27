"""Host-side single-point ChatGPT OAuth credential manager for Codex runs.

Coexists safely with the user's host ``codex app-server`` daemon by acquiring
the same ``auth.lock`` file (``fcntl.flock(LOCK_EX)``) alongside an in-process
threading lock, re-reading ``auth.json`` before refreshing to avoid redundant
refresh-token rotation across concurrent agents, and updating ``auth.json``
atomically with mode ``0600``.

Raw tokens are never logged or included in exception messages.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

DEFAULT_AUTH_PATH = Path.home() / ".codex" / "auth.json"
DEFAULT_TOKEN_URL = "https://auth.openai.com/oauth/token"
DEFAULT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
JWT_AUTH_CLAIM = "https://api.openai.com/auth"


class CodexAuthError(RuntimeError):
    """Raised when Codex OAuth credentials cannot be loaded or refreshed."""


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    segment = parts[1]
    pad = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + pad)
        payload = json.loads(raw.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _extract_exp(token: str) -> float | None:
    payload = _decode_jwt_payload(token)
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def _extract_account_id(tokens: dict[str, Any], access_token: str) -> str:
    account_id = tokens.get("account_id")
    if isinstance(account_id, str) and account_id.strip():
        return account_id.strip()
    payload = _decode_jwt_payload(access_token)
    claim = payload.get(JWT_AUTH_CLAIM)
    if isinstance(claim, dict):
        cid = claim.get("chatgpt_account_id")
        if isinstance(cid, str) and cid.strip():
            return cid.strip()
    return ""


class CodexOAuthManager:
    """Thread-safe and multi-process-safe single-point OAuth reader/refresher."""

    def __init__(
        self,
        auth_path: Path | str | None = None,
        *,
        refresh_margin_s: float = 300.0,
        token_url: str = DEFAULT_TOKEN_URL,
        client_id: str = DEFAULT_CLIENT_ID,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.auth_path = (
            Path(auth_path).expanduser() if auth_path is not None else DEFAULT_AUTH_PATH
        )
        self.lock_path = self.auth_path.parent / "auth.lock"
        self.refresh_margin_s = max(0.0, float(refresh_margin_s))
        self.token_url = token_url
        self.client_id = client_id
        self.timeout_s = max(1.0, float(timeout_s))
        self._transport = transport
        self._lock = threading.Lock()
        self._cached_access_token: str | None = None
        self._cached_account_id: str | None = None
        self._cached_exp: float | None = None

    def get_credentials(
        self,
        *,
        force_refresh: bool = False,
        failed_token: str | None = None,
    ) -> tuple[str, str]:
        """Return ``(access_token, account_id)``, refreshing safely if needed."""
        now = time.time()
        with self._lock:
            if (
                not force_refresh
                and self._cached_access_token
                and self._cached_account_id
                and self._cached_exp is not None
                and self._cached_exp - now > self.refresh_margin_s
            ):
                return self._cached_access_token, self._cached_account_id

            self.auth_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(
                str(self.lock_path),
                os.O_CREAT | os.O_RDWR,
                0o600,
            )
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                return self._locked_get_or_refresh(
                    force_refresh=force_refresh,
                    failed_token=failed_token,
                )
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)

    def _read_auth_document(self) -> dict[str, Any]:
        try:
            raw = self.auth_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise CodexAuthError(
                f"Codex auth file not found: {self.auth_path}"
            ) from None
        except OSError as exc:
            raise CodexAuthError(
                f"Codex auth file is unreadable ({exc.strerror or type(exc).__name__})"
            ) from None
        try:
            doc = json.loads(raw)
        except ValueError:
            raise CodexAuthError("Codex auth file is not valid JSON") from None
        if not isinstance(doc, dict):
            raise CodexAuthError("Codex auth file root must be an object")
        return doc

    def _write_auth_document_atomic(self, doc: dict[str, Any]) -> None:
        encoded = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".auth.json.",
            suffix=".tmp",
            dir=str(self.auth_path.parent),
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, str(self.auth_path))
            tmp_name = ""
        except OSError as exc:
            raise CodexAuthError(
                f"Failed to persist refreshed Codex auth ({exc.strerror or type(exc).__name__})"
            ) from None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _locked_get_or_refresh(
        self,
        *,
        force_refresh: bool,
        failed_token: str | None,
    ) -> tuple[str, str]:
        doc = self._read_auth_document()
        tokens = doc.get("tokens")
        if not isinstance(tokens, dict):
            raise CodexAuthError("Codex auth file is missing ChatGPT OAuth tokens")
        access_token = tokens.get("access_token")
        refresh_token = tokens.get("refresh_token")
        now = time.time()

        if isinstance(access_token, str) and access_token.strip():
            access_token = access_token.strip()
            exp = _extract_exp(access_token)
            account_id = _extract_account_id(tokens, access_token)
            disk_is_fresh = exp is not None and (exp - now > self.refresh_margin_s)
            differs_from_failed = (
                not force_refresh or (failed_token is not None and access_token != failed_token)
            )
            if disk_is_fresh and differs_from_failed and account_id:
                self._cached_access_token = access_token
                self._cached_account_id = account_id
                self._cached_exp = exp
                return access_token, account_id

        if not isinstance(refresh_token, str) or not refresh_token.strip():
            raise CodexAuthError(
                "Codex OAuth access token is expired or invalid and no refresh_token is available"
            )

        new_access, new_refresh, expires_in = self._refresh_token(refresh_token.strip())
        updated_tokens = dict(tokens)
        updated_tokens["access_token"] = new_access
        if new_refresh:
            updated_tokens["refresh_token"] = new_refresh
        account_id = _extract_account_id(updated_tokens, new_access)
        if not account_id:
            raise CodexAuthError("Refreshed Codex OAuth token is missing account_id")
        updated_tokens["account_id"] = account_id
        doc = dict(doc)
        doc["tokens"] = updated_tokens
        doc["last_refresh"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        self._write_auth_document_atomic(doc)

        exp = _extract_exp(new_access)
        if exp is None and expires_in is not None:
            exp = time.time() + expires_in
        self._cached_access_token = new_access
        self._cached_account_id = account_id
        self._cached_exp = exp
        return new_access, account_id

    def _refresh_token(self, refresh_token: str) -> tuple[str, str | None, float | None]:
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
        }
        try:
            with httpx.Client(
                timeout=self.timeout_s,
                transport=self._transport,
                trust_env=True,
            ) as client:
                response = client.post(
                    self.token_url,
                    data=form,
                    headers={"content-type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError as exc:
            raise CodexAuthError(
                f"Codex OAuth token refresh request failed ({type(exc).__name__})"
            ) from None
        if response.status_code >= 400:
            raise CodexAuthError(
                f"Codex OAuth token refresh rejected with HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise CodexAuthError("Codex OAuth token refresh returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise CodexAuthError("Codex OAuth token refresh returned non-object JSON")
        access = payload.get("access_token")
        if not isinstance(access, str) or not access.strip():
            raise CodexAuthError("Codex OAuth token refresh response missing access_token")
        refresh = payload.get("refresh_token")
        new_refresh = refresh.strip() if isinstance(refresh, str) and refresh.strip() else None
        raw_exp = payload.get("expires_in")
        expires_in = (
            float(raw_exp)
            if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and raw_exp > 0
            else None
        )
        return access.strip(), new_refresh, expires_in
