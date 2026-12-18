#!/usr/bin/env python3
"""Loopback-only authenticated HTTP search adapter for coding agents.

The experiment's players never receive a browser or arbitrary network socket;
the supervisor exposes this bounded operator service through the existing
``web_search`` tool. Hardened for ``httpx >= 0.28`` (``proxy=``), non-colliding
default port ``8898``, mandatory Bearer authentication, strict loopback
Host/Origin validation, ``Content-Type: application/json``, disabled blind
redirects, bounded upstream bytes, and sanitized URLs/errors.
"""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

DEFAULT_PORT = 8898
MAX_REQUEST_BYTES = 32_000
MAX_UPSTREAM_BYTES = 1_048_576
RESULTS = re.compile(r'<li class="b_algo".*?</li>', re.S)
TITLE = re.compile(r'<h2[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)
SNIPPET = re.compile(r'<p[^>]*>(.*?)</p>', re.S)
TAG = re.compile(r"<[^>]+>")


def clean(value: str) -> str:
    return html.unescape(TAG.sub("", value or "")).strip()


def sanitize_href(raw_href: str) -> str | None:
    unescaped = html.unescape(raw_href or "").strip()
    if not unescaped or len(unescaped) > 2048:
        return None
    parsed = urlsplit(unescaped)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return unescaped[:1000]


def parse_results(page_html: str) -> list[dict[str, str]]:
    output: list[dict[str, str]] = []
    for block in RESULTS.findall(page_html)[:8]:
        match = TITLE.search(block)
        if not match:
            continue
        raw_href, title = match.groups()
        href = sanitize_href(raw_href)
        if not href:
            continue
        snippet = SNIPPET.search(block)
        output.append({
            "title": clean(title)[:300],
            "url": href,
            "snippet": (clean(snippet.group(1))[:600] if snippet else ""),
        })
    return output


def search(query: str, *, proxy: str | None = None, transport: httpx.BaseTransport | None = None) -> list[dict[str, str]]:
    resolved_proxy = os.environ.get("SEARCH_UPSTREAM_PROXY", "") if proxy is None else proxy
    client_kwargs: dict = {
        "timeout": 15.0,
        "follow_redirects": False,
        "headers": {"User-Agent": "Mozilla/5.0 MinecraftHarness observation search"},
    }
    if resolved_proxy:
        client_kwargs["proxy"] = resolved_proxy
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:
        with client.stream("GET", "https://www.bing.com/search", params={"q": query}) as response:
            if response.status_code >= 400 or response.is_redirect:
                raise RuntimeError(f"upstream HTTP {response.status_code}")
            buf = bytearray()
            for chunk in response.iter_bytes():
                remaining = MAX_UPSTREAM_BYTES - len(buf)
                if remaining <= 0:
                    break
                buf.extend(chunk[:remaining])
            text = buf.decode(response.encoding or "utf-8", errors="replace")
    return parse_results(text)


class _BoundedSearchServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _is_loopback_authority(raw_value: str) -> bool:
    try:
        parsed = urlsplit("http://" + raw_value.strip())
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        and (port is None or 1 <= port <= 65535)
        and not parsed.username
        and not parsed.password
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
    )


def _is_valid_origin(origin: str | None) -> bool:
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin.strip())
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        and (port is None or 1 <= port <= 65535)
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
    )


def create_server(
    port: int = DEFAULT_PORT,
    *,
    token: str,
    search_fn=search,
) -> ThreadingHTTPServer:
    if not isinstance(token, str) or len(token) < 16 or not token.isascii():
        raise ValueError("WEB_SEARCH_PROXY_TOKEN must be an ASCII secret of at least 16 characters")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_args):
            pass

        def _check_local_host(self) -> bool:
            if self.client_address[0] not in {"127.0.0.1", "::1"}:
                return False
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or not _is_loopback_authority(hosts[0]):
                return False
            if not _is_valid_origin(self.headers.get("Origin")):
                return False
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in {"same-origin", "same-site", "none"}:
                return False
            return True

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                return False
            supplied = auth[len(prefix):]
            return supplied.isascii() and secrets.compare_digest(supplied, token)

        def do_GET(self):
            if not self._check_local_host():
                self._json({"error": "forbidden"}, 403)
                return
            if self.path == "/health":
                self._json({"status": "ok"})
                return
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._check_local_host():
                self._json({"error": "forbidden"}, 403)
                return
            if self.path != "/search":
                self._json({"error": "not found"}, 404)
                return
            if not self._check_auth():
                self._json({"error": "unauthorized"}, 401)
                return
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._json({"error": "Content-Type must be application/json"}, 415)
                return
            if self.headers.get("Transfer-Encoding"):
                self._json({"error": "chunked encoding unsupported"}, 400)
                return
            cl_headers = self.headers.get_all("Content-Length", [])
            if len(cl_headers) != 1:
                self._json({"error": "invalid Content-Length"}, 400)
                return
            try:
                length = int(cl_headers[0])
            except ValueError:
                self._json({"error": "invalid Content-Length"}, 400)
                return
            if not 0 < length <= MAX_REQUEST_BYTES:
                self._json({"error": "request body out of bounds"}, 413 if length > MAX_REQUEST_BYTES else 400)
                return
            try:
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("body must be JSON object")
                query = body.get("query")
                if not isinstance(query, str) or not 1 <= len(query.strip()) <= 1000:
                    raise ValueError("invalid query")
            except (ValueError, UnicodeError):
                self._json({"error": "invalid JSON search request"}, 400)
                return
            try:
                results = search_fn(query.strip())
                self._json({"status": "ok", "query": query.strip(), "results": results})
            except Exception:
                # Never leak raw exception text (may contain upstream proxy URL/credentials).
                self._json({"status": "unavailable", "error": "upstream search failed"}, 503)

        def _json(self, value, code=200):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return _BoundedSearchServer(("127.0.0.1", port), Handler)


def main() -> int:
    port_raw = os.environ.get("WEB_SEARCH_PROXY_PORT", str(DEFAULT_PORT)).strip()
    try:
        port = int(port_raw)
        if not 1 <= port <= 65535:
            raise ValueError("port out of range")
    except ValueError:
        print(f"web-search-proxy: invalid WEB_SEARCH_PROXY_PORT={port_raw!r}", file=sys.stderr)
        return 2
    token = os.environ.get("WEB_SEARCH_PROXY_TOKEN", "").strip()
    if len(token) < 16:
        print(
            "web-search-proxy: set WEB_SEARCH_PROXY_TOKEN (>= 16 ASCII chars) before starting.",
            file=sys.stderr,
        )
        return 2
    server = create_server(port=port, token=token)
    try:
        print(f"web-search-proxy listening on http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
