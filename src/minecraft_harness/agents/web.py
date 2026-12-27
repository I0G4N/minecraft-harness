from __future__ import annotations

import asyncio
from contextvars import ContextVar
import ipaddress
import json
import os
import socket
from typing import Any
from urllib.parse import urlsplit


_WEB_DEADLINE: ContextVar[float | None] = ContextVar("_WEB_DEADLINE", default=None)


class WebTools:
    """Bounded external reference access, separate from the game execution network.

    Fetch destinations must be explicitly allowed public HTTPS hosts. Search is an
    operator-configured POST endpoint; its credential is never returned or recorded.
    Redirects are rejected so they cannot bypass the configured host boundary.
    """

    def __init__(self, config: dict[str, Any] | None = None, *,
                 budget: Any = None, agent_id: str | None = None):
        self.config = config or {}
        # The Supervisor may pass a dict subclass carrying the team Budget and
        # the bound agent identity; explicit keyword arguments win in tests.
        self.budget = budget if budget is not None else getattr(config, "_web_budget", None)
        self.agent_id = agent_id if agent_id is not None else getattr(config, "_web_agent_id", None)
        self.enabled = bool(self.config.get("enabled", False))
        self.timeout_s = min(60.0, max(1.0, float(self.config.get("timeout_s", 15))))
        self.max_response_bytes = min(1_000_000, max(1024, int(self.config.get("max_response_bytes", 128_000))))
        self.allowed_hosts = {str(host).lower() for host in self.config.get("allowed_hosts", [])}
        self.provider = str(self.config.get("provider", "custom")).lower()
        self.fetch_url = self.config.get("fetch_url")
        self.api_key_env = self.config.get("api_key_env") or self.config.get("search_key_env")
        self.fetch_key_env = self.config.get("fetch_key_env") or self.api_key_env
        self.count = max(1, min(50, int(self.config.get("count", 10))))
        self.need_content = bool(self.config.get("need_content", False))

    def _admit(self, tool: str) -> bool:
        """Reserve one team-wide web call; deny closed (no network) on failure."""
        if self.budget is None:
            return True
        try:
            return bool(self.budget.admit_web(self.agent_id or "agent", tool))
        except Exception:
            # Metering must never raise into the agent loop or stop the run.
            return False

    def _web_budget_exhausted(self) -> bool:
        """Non-consuming pre-check so exhausted caps never trigger DNS."""
        if self.budget is None:
            return False
        config = getattr(self.budget, "config", None)
        state = getattr(self.budget, "state", None)
        if not isinstance(config, dict) or not isinstance(state, dict):
            return False
        cap = config.get("max_web_calls")
        if cap is None:
            return False
        try:
            cap_value = int(cap)
            current = int(state.get("web_calls", 0) or 0)
        except (TypeError, ValueError):
            return False
        return current >= cap_value

    @staticmethod
    def _is_public_ip(address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return bool(
            ip.is_global
            and not ip.is_multicast
            and not ip.is_private
            and not ip.is_loopback
            and not ip.is_link_local
            and not ip.is_reserved
            and not ip.is_unspecified
        )

    @staticmethod
    def _is_deepseek_host(hostname: str | None) -> bool:
        return isinstance(hostname, str) and hostname.lower() == "api.deepseek.com"

    @staticmethod
    def _validate_service_url(url: Any, label: str) -> Any:
        if not isinstance(url, str) or not url or len(url) > 4096:
            raise ValueError(f"Configured {label} URL is invalid")
        parsed = urlsplit(url)
        local_adapter = (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.port not in (None, 443)
        )
        if (parsed.scheme != "https" and not local_adapter) or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError(f"Configured {label} service requires HTTPS, or loopback HTTP for an operator-local adapter")
        return parsed

    def _key(self, variable):
        if not variable:
            return None
        value = os.environ.get(str(variable))
        return value if value else None

    def _remaining_timeout(self) -> float:
        deadline = _WEB_DEADLINE.get()
        if deadline is None:
            return self.timeout_s
        return max(0.001, deadline - asyncio.get_running_loop().time())

    async def _official(self, url, payload, key_env, label):
        key = self._key(key_env)
        if not key:
            return {"status": "unavailable", "backend": label, "reason": "API key is unset"}
        result = await self._read("POST", url, json=payload,
                                  headers={"authorization": "Bearer " + key,
                                           "content-type": "application/json"})
        if result.get("status") != "ok":
            return {**result, "backend": label}
        try:
            document = json.loads(result["content"])
        except (TypeError, ValueError):
            return {"status": "unavailable", "backend": label, "reason": "Search/fetch service returned invalid JSON"}
        if not isinstance(document, dict):
            return {"status": "unavailable", "backend": label, "reason": "Search/fetch service returned a non-object"}
        return document

    async def _read(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        import httpx
        effective_timeout = self._remaining_timeout()
        try:
            async with asyncio.timeout(effective_timeout):
                async with httpx.AsyncClient(timeout=effective_timeout, follow_redirects=False, trust_env=False) as client:
                    async with client.stream(method, url, **kwargs) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            return {
                                "status": "redirect",
                                "http_status": response.status_code,
                                "location": response.headers.get("location", ""),
                            }
                        if response.status_code >= 300:
                            return {"status": "unavailable", "http_status": response.status_code}
                        data = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data) + len(chunk) > self.max_response_bytes:
                                return {"status": "oversize", "truncated": True,
                                        "content": bytes(data).decode("utf-8", errors="replace")}
                            data.extend(chunk)
                        return {"status": "ok", "content": bytes(data).decode("utf-8", errors="replace"),
                                "content_type": response.headers.get("content-type", "")[:200], "truncated": False}
        except (TimeoutError, httpx.HTTPError, ValueError):
            return {"status": "unavailable", "error": "Reference request failed"}

    async def search(self, query: str) -> dict[str, Any]:
        if not self.enabled or not self.config.get("search_url"):
            return {"status": "unavailable", "capability": "web_search", "reason": "Search service is not configured"}
        if not isinstance(query, str) or not 1 <= len(query) <= 1000:
            raise ValueError("Search query must contain 1 to 1000 characters")
        url = self.config["search_url"]
        parsed = self._validate_service_url(url, "search")
        headers = {"content-type": "application/json"}
        official = self.provider == "deepseek" or self._is_deepseek_host(parsed.hostname)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s
        if official:
            # Only requests that can actually leave the process consume the cap.
            if not self._key(self.api_key_env):
                return {"status": "unavailable", "backend": "deepseek-search",
                        "reason": "API key is unset"}
            if not self._admit("web_search"):
                return {"status": "unavailable", "capability": "web_search",
                        "reason": "web call budget exhausted"}
            token = _WEB_DEADLINE.set(deadline)
            try:
                async with asyncio.timeout(self.timeout_s):
                    payload = {"query": query, "count": self.count, "need_content": self.need_content}
                    document = await self._official(url, payload, self.api_key_env, "deepseek-search")
                    if document.get("status") == "oversize" and self.need_content:
                        remaining = deadline - loop.time()
                        if remaining > 0.05:
                            # Verbose need_content payloads can exceed max_response_bytes and
                            # return half-JSON; retry once with snippets-only within the shared timeout.
                            fallback_payload = {"query": query, "count": self.count, "need_content": False}
                            fallback_doc = await self._official(url, fallback_payload, self.api_key_env, "deepseek-search")
                            if fallback_doc.get("status") not in {"unavailable", "oversize"}:
                                document = fallback_doc
            except TimeoutError:
                return {"status": "unavailable", "backend": "deepseek-search",
                        "error": "Reference request timed out"}
            finally:
                _WEB_DEADLINE.reset(token)
            if document.get("status") in {"unavailable", "oversize"}:
                return document
            results = document.get("results")
            if not isinstance(results, list):
                return {"status": "unavailable", "backend": "deepseek-search", "reason": "Search response has no results array"}
            normalized = []
            for item in results[:self.count]:
                if not isinstance(item, dict):
                    continue
                entry = {key: item.get(key) for key in
                         ("title", "url", "snippet", "summary", "content", "site_name", "date", "authority", "rerank_score")
                         if key in item}
                if isinstance(entry.get("content"), str) and len(entry["content"]) > 12000:
                    entry["content"] = entry["content"][:12000]
                normalized.append(entry)
            return {"status": "ok", "backend": "deepseek-search", "query": query,
                    "source": parsed.hostname, "results": normalized}
        variable = self.config.get("search_key_env")
        if variable:
            key = os.environ.get(variable)
            if not key:
                return {"status": "unavailable", "reason": "Search credential is unset"}
            headers["authorization"] = "Bearer " + key
        if not self._admit("web_search"):
            return {"status": "unavailable", "capability": "web_search",
                    "reason": "web call budget exhausted"}
        token = _WEB_DEADLINE.set(deadline)
        try:
            result = await self._read("POST", url, json={"query": query}, headers=headers)
        finally:
            _WEB_DEADLINE.reset(token)
        return {**result, "query": query, "source": parsed.hostname}

    async def fetch(self, url: str) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "unavailable", "capability": "web_fetch"}
        if not isinstance(url, str) or len(url) > 4096:
            raise ValueError("Reference URL is too long")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.port not in (None, 443)
                or parsed.hostname.lower() not in self.allowed_hosts):
            raise PermissionError("Fetch requires an explicitly allowed public HTTPS host")
        if self.provider == "deepseek" or self._is_deepseek_host(parsed.hostname):
            if not self.fetch_url:
                return {"status": "unavailable", "backend": "deepseek-fetch", "reason": "Fetch API URL is unset"}
            self._validate_service_url(self.fetch_url, "fetch")
            if not self._key(self.fetch_key_env):
                return {"status": "unavailable", "backend": "deepseek-fetch",
                        "reason": "API key is unset"}
            if not self._admit("web_fetch"):
                return {"status": "unavailable", "capability": "web_fetch",
                        "reason": "web call budget exhausted"}
            token = _WEB_DEADLINE.set(asyncio.get_running_loop().time() + self.timeout_s)
            try:
                async with asyncio.timeout(self.timeout_s):
                    document = await self._official(self.fetch_url, {"url": url}, self.fetch_key_env, "deepseek-fetch")
            except TimeoutError:
                return {"status": "unavailable", "backend": "deepseek-fetch",
                        "error": "Reference request timed out"}
            finally:
                _WEB_DEADLINE.reset(token)
            if document.get("status") in {"unavailable", "oversize"}:
                if (
                    self.provider == "deepseek"
                    and document.get("status") == "unavailable"
                    and document.get("http_status") == 404
                    and parsed.hostname.lower() in self.allowed_hosts
                ):
                    pass  # Fall back to allowlisted direct HTTPS fetch below.
                else:
                    return document
            else:
                return {"status": "ok", "backend": "deepseek-fetch", "source": url,
                        "title": str(document.get("title", ""))[:1000],
                        "content": str(document.get("content", ""))}
        if self._web_budget_exhausted():
            return {"status": "unavailable", "capability": "web_fetch",
                    "reason": "web call budget exhausted"}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s
        current_url = url
        token = _WEB_DEADLINE.set(deadline)
        try:
            async with asyncio.timeout(self.timeout_s):
                try:
                    addresses = await asyncio.wait_for(
                        loop.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM),
                        max(0.001, deadline - loop.time()),
                    )
                except (OSError, TimeoutError):
                    return {"status": "unavailable", "source": url, "error": "Reference hostname could not be resolved"}
                if not addresses or any(not self._is_public_ip(item[4][0]) for item in addresses):
                    raise PermissionError("Private or local fetch destinations are forbidden")
                if not self._admit("web_fetch"):
                    return {"status": "unavailable", "capability": "web_fetch",
                            "reason": "web call budget exhausted"}
                # Use the already-validated address, retaining Host and TLS SNI. A second
                # DNS resolution must not rebind the request to a private destination.
                # Safely follow up to 3 allowlisted public HTTPS redirects, re-validating
                # host allowlist and public IP at every hop within one shared deadline.
                from urllib.parse import urljoin
                current_parsed = parsed
                current_addresses = addresses
                for _hop in range(4):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return {"status": "unavailable", "source": current_url, "error": "Reference request timed out"}
                    address = current_addresses[0][4][0]
                    authority = f"[{address}]" if ":" in address else address
                    pinned = current_parsed._replace(netloc=authority).geturl()
                    res = await self._read("GET", pinned,
                                           headers={"host": current_parsed.hostname},
                                           extensions={"sni_hostname": current_parsed.hostname})
                    if res.get("status") != "redirect":
                        return {**res, "source": current_url}
                    location = str(res.get("location") or "").strip()
                    if not location or _hop == 3:
                        return {"status": "unavailable", "http_status": res.get("http_status"), "source": current_url}
                    next_url = urljoin(current_url, location)
                    if len(next_url) > 4096:
                        return {"status": "unavailable", "http_status": res.get("http_status"), "source": current_url}
                    next_parsed = urlsplit(next_url)
                    if (next_parsed.scheme != "https" or not next_parsed.hostname
                            or next_parsed.username or next_parsed.password
                            or next_parsed.fragment or next_parsed.port not in (None, 443)
                            or next_parsed.hostname.lower() not in self.allowed_hosts):
                        return {"status": "unavailable", "http_status": res.get("http_status"), "source": current_url}
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return {"status": "unavailable", "source": next_url, "error": "Reference request timed out"}
                    try:
                        next_addresses = await asyncio.wait_for(
                            loop.getaddrinfo(next_parsed.hostname, 443, type=socket.SOCK_STREAM),
                            remaining,
                        )
                    except (OSError, TimeoutError):
                        return {"status": "unavailable", "source": next_url, "error": "Reference hostname could not be resolved"}
                    if not next_addresses or any(not self._is_public_ip(item[4][0]) for item in next_addresses):
                        raise PermissionError("Private or local fetch destinations are forbidden")
                    current_url = next_url
                    current_parsed = next_parsed
                    current_addresses = next_addresses
        except TimeoutError:
            return {"status": "unavailable", "source": current_url, "error": "Reference request timed out"}
        finally:
            _WEB_DEADLINE.reset(token)
        return {"status": "unavailable", "source": current_url}
