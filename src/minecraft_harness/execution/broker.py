"""Small player-scoped HTTP bridge into the trusted durable submission ledger.

This runs in the Supervisor process. Only distinct player credentials reach a
workspace; raw Node control and execution credentials never do.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from urllib.parse import parse_qs, urlsplit
import re
import os
import stat
from pathlib import Path


PUBLIC_SESSION_FIELDS = (
    "agent_id",
    "username",
    "run_id",
    "world_epoch",
    "runtime_epoch",
    "session_id",
    "paused",
    "closed",
    "mode",
    "lifecycle",
    "protocol_version",
    "background_jobs",
    "remaining_run_ms",
)


class SubmissionBroker:
    def __init__(self, gateway):
        self.gateway = gateway
        self.tokens = {agent: secrets.token_urlsafe(32) for agent in gateway.agent_ids}
        self.server = None
        self.tasks = set()
        self._in_flight_submits = set()
        self.agent_tasks = {}
        self.writers = set()
        self.socket_path = None
        self.socket_inode = None
        config = getattr(gateway, "config", None) or {}
        self.max_connections = max(1, int(config.get("cli_broker_max_connections", 32)))
        self.max_per_agent = max(1, min(self.max_connections, int(config.get("cli_broker_max_per_agent", 6))))
        self.reply_timeout_s = max(0.1, float(config.get("cli_broker_reply_timeout_s", 5.0)))
        self.read_timeout_s = max(1.0, float(config.get("cli_broker_read_timeout_s", 30.0)))
        self.op_timeout_s = max(1.0, float(config.get("cli_broker_op_timeout_s", 60.0)))

    async def start(self):
        configured_socket = self.gateway.config.get("cli_broker_socket")
        if configured_socket:
            path = Path(configured_socket)
            # Linux sun_path is 108 bytes including the trailing NUL; keep one
            # byte of headroom so bind() cannot fail late with
            # "AF_UNIX path too long" after the whole stack is already up.
            if len(os.fsencode(str(path))) > 107:
                raise ValueError(
                    f"broker Unix socket path is too long ({len(os.fsencode(str(path)))} bytes, max 107): "
                    f"choose a shorter run directory: {path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                existing = path.lstat()
            except FileNotFoundError:
                existing = None
            if existing:
                if not stat.S_ISSOCK(existing.st_mode):
                    raise ValueError("broker socket path is occupied by a non-socket")
                path.unlink()
            self.server = await asyncio.start_unix_server(self.handle, str(path), limit=16384)
            os.chmod(path, 0o666)  # Authenticated, mounted only into isolated workspaces.
            self.socket_path, self.socket_inode = path, path.stat().st_ino
            self.url = "http://localhost"
            return
        bind = self.gateway.config.get("cli_broker_bind", "127.0.0.1")
        self.server = await asyncio.start_server(self.handle, bind, 0, limit=16384)
        port = self.server.sockets[0].getsockname()[1]
        host = self.gateway.config.get("cli_broker_advertise_host", bind)
        if ":" in host:
            host = f"[{host}]"
        self.url = f"http://{host}:{port}"

    def environment(self, agent):
        config = getattr(self.gateway, "config", None) or {}
        result = {
            "MC_RUNTIME_URL": self.url,
            "MC_AGENT_ID": agent,
            "MC_AGENT_TOKEN": self.tokens[agent],
            "MC_SUBMISSION_AUTHORITY": "durable_gateway",
        }
        default_timeout_s = config.get("program_timeout_default_s")
        if (
            not isinstance(default_timeout_s, bool)
            and isinstance(default_timeout_s, (int, float))
            and default_timeout_s >= 0.01
        ):
            result["MC_PROGRAM_TIMEOUT_MS"] = str(int(round(default_timeout_s * 1000)))
        if config.get("paper_single_program"):
            result["MC_PAPER_SINGLE_PROGRAM"] = "1"
        if self.socket_path:
            result["MC_RUNTIME_SOCKET"] = config.get("cli_broker_socket_advertise", str(self.socket_path))
        return result

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        for writer in list(self.writers):
            writer.close()
        tasks = list(self.tasks | self._in_flight_submits)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._in_flight_submits.clear()
        self.writers.clear()
        if self.socket_path:
            try:
                if self.socket_path.lstat().st_ino == self.socket_inode:
                    self.socket_path.unlink()
            except FileNotFoundError:
                pass

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        self.writers.add(writer)
        claimed_agent = None
        try:
            if len(self.tasks) > self.max_connections:
                await self.reply(writer, 429, {"error": "broker connection limit"})
                return
            async with asyncio.timeout(self.read_timeout_s):
                header = await reader.readuntil(b"\r\n\r\n")
                if len(header) > 16384:
                    raise ValueError("header too large")
                lines = header.decode("ascii").split("\r\n")
                method, target, version = lines[0].split(" ")
                if version != "HTTP/1.1":
                    raise ValueError("HTTP/1.1 required")
                headers = {}
                for line in lines[1:]:
                    if not line:
                        continue
                    key, value = line.split(":", 1)
                    key = key.lower()
                    if key in headers:
                        raise ValueError("duplicate header")
                    headers[key] = value.strip()
                if "transfer-encoding" in headers:
                    raise ValueError("chunked request unsupported")
                length = int(headers.get("content-length", "0"))
                if not 0 <= length <= 1048576:
                    await self.reply(writer, 413, {"error": "body too large"})
                    return
                parsed = urlsplit(target)
                path = parsed.path.split("/")
                if len(path) < 4 or path[1:3] != ["v1", "sessions"] or not re.fullmatch(r"[A-Za-z0-9_]{1,16}", path[3]):
                    await self.reply(writer, 404, {"error": "route not found"})
                    return
                agent = path[3]
                expected = self.tokens.get(agent)
                auth = headers.get("authorization", "")
                supplied = auth[7:] if auth.startswith("Bearer ") else ""
                if not expected or not supplied or not secrets.compare_digest(supplied, expected):
                    await self.reply(writer, 403, {"error": "forbidden"})
                    return
                bucket = self.agent_tasks.setdefault(agent, set())
                if len(bucket) >= self.max_per_agent:
                    await self.reply(writer, 429, {"error": "per-agent broker connection limit"})
                    return
                bucket.add(task)
                claimed_agent = agent
                raw = await reader.readexactly(length)
                body = json.loads(raw) if raw else {}
                if not isinstance(body, dict):
                    raise ValueError("JSON object required")
            session = self.gateway.sessions.get(agent)
            if not session or self.gateway.closing:
                await self.reply(writer, 409, {"error": "session unavailable"})
                return
            query = parse_qs(parsed.query)
            if query.get("session_id", [session["session_id"]]) != [session["session_id"]]:
                await self.reply(writer, 409, {"error": "stale session"})
                return
            route = path[4:]
            code = 200
            async with asyncio.timeout(self.op_timeout_s):
                if method == "GET" and not route:
                    result = {key: session[key] for key in PUBLIC_SESSION_FIELDS if key in session}
                    result["submission_authority"] = "durable_gateway"
                elif method == "POST" and route == ["programs"]:
                    if any(
                        body.get(key) != session[key] or type(body.get(key)) is not type(session[key])
                        for key in ("run_id", "world_epoch", "session_id")
                    ):
                        await self.reply(writer, 409, {"error": "stale identity"})
                        return
                    if not isinstance(body.get("request_id"), str) or not body["request_id"] or len(body["request_id"]) > 256:
                        raise ValueError("request_id required, max 256 characters")
                    if not self.gateway.admission.is_set() or agent in self.gateway.control_paused:
                        await self.reply(writer, 409, {"error": "session paused"})
                        return
                    # Shield submit() across HTTP timeout so an admitted POST always
                    # finishes persisting its execution_id instead of becoming an orphan.
                    submit_task = asyncio.create_task(
                        self.gateway.submit(
                            agent,
                            body.get("source"),
                            body.get("timeout_ms", 60000),
                            body["request_id"],
                            nonblocking_admission=True,
                        )
                    )
                    self._in_flight_submits.add(submit_task)
                    def _release_submit(done_task):
                        self._in_flight_submits.discard(done_task)
                        if not done_task.cancelled():
                            try:
                                done_task.exception()
                            except Exception:
                                pass
                    submit_task.add_done_callback(_release_submit)
                    result = await asyncio.shield(submit_task)
                    if result.get("status") == "rejected" and "paused" in str(result.get("error", "")):
                        await self.reply(writer, 409, {"error": result.get("error", "session paused")})
                        return
                    code = 202
                elif method == "GET" and len(route) == 2 and route[0] == "programs":
                    result = await self.gateway.status(agent, route[1])
                elif method == "POST" and len(route) == 3 and route[0] == "programs" and route[2] == "cancel":
                    result = await self.gateway.cancel(agent, route[1])
                elif method == "GET" and route == ["jobs"]:
                    if not session.get("background_jobs", True):
                        await self.reply(writer, 404, {"error": "background jobs disabled"})
                        return
                    result = await self.gateway.jobs(agent)
                elif method == "POST" and len(route) == 3 and route[0] == "jobs" and route[2] == "cancel":
                    if not session.get("background_jobs", True):
                        await self.reply(writer, 404, {"error": "background jobs disabled"})
                        return
                    result = await self.gateway.cancel_job(agent, route[1])
                else:
                    await self.reply(writer, 404, {"error": "route not found"})
                    return
            await self.reply(writer, code, result)
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            detail = str(exc).replace("\r", " ").replace("\n", " ").strip()[:300] or "invalid request"
            await self.reply(writer, 400, {"error": detail})
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            await self.reply(writer, 504, {"error": "broker deadline; reconcile existing request, never replay"})
        except Exception as exc:
            await self.reply(writer, 503, {"error": f"broker operation failed: {type(exc).__name__}; reconcile request identity"})
        finally:
            writer.close()
            try:
                async with asyncio.timeout(min(2.0, self.reply_timeout_s)):
                    await writer.wait_closed()
            except (ConnectionError, OSError, TimeoutError):
                pass
            if claimed_agent is not None:
                bucket = self.agent_tasks.get(claimed_agent)
                if bucket is not None:
                    bucket.discard(task)
                    if not bucket:
                        self.agent_tasks.pop(claimed_agent, None)
            self.tasks.discard(task)
            self.writers.discard(writer)

    async def reply(self, writer, code, value, *, timeout_s=None):
        if writer.is_closing():
            return
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(payload) > self.gateway.config.get("response_max_bytes", 4194304):
            code, payload = 413, b'{"error":"broker response too large"}'
        limit = self.reply_timeout_s if timeout_s is None else timeout_s
        try:
            async with asyncio.timeout(limit):
                writer.write(f"HTTP/1.1 {code} Result\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode() + payload)
                await writer.drain()
        except (ConnectionError, OSError, TimeoutError):
            pass
