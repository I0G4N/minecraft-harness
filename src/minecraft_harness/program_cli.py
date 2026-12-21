"""Player-scoped Mineflayer CLI; run only with that player's runtime token."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlparse
import uuid

import httpx


_PENDING_STATUSES = frozenset({"queued", "accepted", "running"})
_DEFAULT_PROGRAM_TIMEOUT_MS = 180000


def _default_timeout_ms() -> int:
    raw = os.environ.get("MC_PROGRAM_TIMEOUT_MS")
    if raw is None or not str(raw).strip():
        return _DEFAULT_PROGRAM_TIMEOUT_MS
    try:
        value = int(str(raw).strip())
    except ValueError:
        return _DEFAULT_PROGRAM_TIMEOUT_MS
    return value if value >= 10 else _DEFAULT_PROGRAM_TIMEOUT_MS


def _resolve_wait_ms(args) -> int:
    wait_ms = getattr(args, "wait_ms", None)
    if args.command == "exec":
        if wait_ms is None:
            return int(args.timeout_ms) + 5000
        return int(wait_ms)
    if args.command == "submit":
        return 0 if wait_ms is None else int(wait_ms)
    return 0


def _format_cli_error(exc: Exception, *, secret: str | None = None) -> str:
    detail = ""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status = exc.response.status_code
        body_detail = ""
        try:
            payload = exc.response.json()
            if isinstance(payload, dict) and payload.get("error"):
                body_detail = str(payload["error"])
        except Exception:
            body_detail = (exc.response.text or "").strip()
        detail = f"HTTP {status}: {body_detail}" if body_detail else f"HTTP {status}"
    else:
        detail = str(exc).strip()
    if secret and detail:
        detail = detail.replace(secret, "[REDACTED]")
    detail = detail.replace("\r", " ").replace("\n", " ").strip()[:500]
    if detail:
        return f"{type(exc).__name__}: {detail}"
    return type(exc).__name__


async def invoke(args):
    url = args.url or os.environ.get("MC_RUNTIME_URL")
    agent = args.agent or os.environ.get("MC_AGENT_ID")
    token = os.environ.get(args.token_env)
    if not url or not agent or not token:
        raise ValueError("runtime URL, player ID and player-token environment variable are required")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid runtime URL")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", agent):
        raise ValueError("invalid Minecraft player ID")
    wait_ms = _resolve_wait_ms(args)
    if args.command in {"exec", "submit"}:
        if wait_ms < 0 or args.timeout_ms < 10:
            raise ValueError("wait must be nonnegative and execution timeout at least 10ms")
    endpoint = url.rstrip("/") + f"/v1/sessions/{agent}/programs"
    effective_wait_s = (wait_ms / 1000.0) if args.command == "exec" else 0.0
    read_timeout = max(60.0, effective_wait_s + 15.0)
    client_options = {
        "timeout": httpx.Timeout(connect=15.0, read=read_timeout, write=30.0, pool=15.0),
        "trust_env": False,
        "headers": {"Authorization": f"Bearer {token}"},
    }
    if os.environ.get("MC_RUNTIME_SOCKET"):
        client_options["transport"] = httpx.AsyncHTTPTransport(uds=os.environ["MC_RUNTIME_SOCKET"])
    async with httpx.AsyncClient(**client_options) as client:
        if args.command in {"exec", "submit"}:
            with args.file.open("rb") as stream:
                raw_source = stream.read(524289)
            if len(raw_source) > 524288:
                raise ValueError("program exceeds 512 KiB")
            source = raw_source.decode("utf-8")
            request_id = args.request_id or uuid.uuid4().hex
            metadata = await client.get(url.rstrip("/") + f"/v1/sessions/{agent}")
            metadata.raise_for_status()
            session = metadata.json()
            if session.get("lifecycle") == "paper_aligned" and session.get("submission_authority") != "durable_gateway":
                raise ValueError("paper_aligned CLI requires the durable Supervisor submission broker")
            try:
                response = await client.post(endpoint, json={"request_id": request_id, "source": source, "timeout_ms": args.timeout_ms, "world_epoch": session["world_epoch"], "run_id": session["run_id"], "session_id": session.get("session_id")})
                if response.status_code == 409:
                    return {"status": "rejected", "request_id": request_id, "reason": "session paused or run/epoch changed; observe before deciding again"}
                response.raise_for_status()
            except httpx.TransportError:
                return {"status": "unknown", "request_id": request_id, "reason": "submission may have reached the world; do not automatically resubmit"}
            result = response.json()
            if args.command == "submit":
                return result
            wait_until = time.monotonic() + wait_ms / 1000.0
            while result.get("status") in _PENDING_STATUSES:
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    return {**result, "wait_expired": True}
                await asyncio.sleep(min(0.1, remaining))
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    return {**result, "wait_expired": True}
                try:
                    async with asyncio.timeout(remaining):
                        response = await client.get(endpoint + "/" + result["execution_id"])
                        response.raise_for_status()
                        result = response.json()
                except asyncio.TimeoutError:
                    return {**result, "wait_expired": True}
                except httpx.HTTPError:
                    return {**result, "status": "unknown", "request_id": request_id, "reason": "lost status connection; query the same execution_id, do not resubmit"}
            return result
        if args.command == "jobs":
            response = await client.get(url.rstrip("/") + f"/v1/sessions/{agent}/jobs")
            response.raise_for_status()
            return response.json()
        if args.command == "job-cancel":
            job_id = str(uuid.UUID(args.job_id))
            response = await client.post(url.rstrip("/") + f"/v1/sessions/{agent}/jobs/{job_id}/cancel", json={})
            response.raise_for_status()
            return response.json()
        execution_id = str(uuid.UUID(args.execution_id))
        response = await (client.post(endpoint + "/" + execution_id + "/cancel", json={}) if args.command == "cancel" else client.get(endpoint + "/" + execution_id))
        if response.status_code in {404, 410}:
            return {"status": "unknown", "execution_id": execution_id, "reason": "runtime retired this record; inspect the durable Supervisor ledger and never resubmit an uncertain action"}
        response.raise_for_status()
        return response.json()


_EXECUTION_LOCATION = re.compile(r"^(execution-[A-Za-z0-9-]+\.js):(\d+)$")
_EXECUTION_FRAME = re.compile(r"(execution-[A-Za-z0-9-]+\.js):(\d+):(\d+)")


def _render_error_location(stack):
    """Return a bounded source location/code-frame for a program error.

    The worker's SyntaxError stack starts with the execution file, the offending
    source line and a caret, e.g.::

        execution-<id>.js:11
        for (let dz = -10;__mcWindowCheck(); dz <= 10; dz++) { ...
                                                         ^

        SyntaxError: Unexpected token ';'

    Rendering the message alone loses the line number, which makes the agent
    repeat the same bad edit. Keep this compact (at most 4 short lines).
    """
    if not isinstance(stack, str) or not stack:
        return []
    source_lines = stack.splitlines()
    match = _EXECUTION_LOCATION.match(source_lines[0]) if source_lines else None
    if match:
        location = [f"  at {match.group(1)}:{match.group(2)}"]
        # The next two lines are the offending source and its caret when the
        # error is a VM compile error.
        if len(source_lines) >= 3:
            code = source_lines[1].rstrip()
            caret = source_lines[2].rstrip()
            if code and caret and set(caret.strip()) == {"^"}:
                location.append("    " + code[:240])
                location.append("    " + caret[:240])
        return location
    frame = _EXECUTION_FRAME.search(stack)
    if frame:
        return [f"  at {frame.group(1)}:{frame.group(2)}:{frame.group(3)}"]
    return []


def render_program_text(result):
    """Paper CLI output: the program's logs followed by its returned value."""
    lines = []
    for entry in result.get("logs") or []:
        if isinstance(entry, dict):
            lines.append(str(entry.get("message", "")))
        else:
            lines.append(str(entry))
    returned = result.get("result")
    if returned is not None:
        if isinstance(returned, str):
            lines.append("Returned: " + returned)
        else:
            lines.append("Returned: " + json.dumps(returned, ensure_ascii=False, default=str))
    if result.get("output_truncated"):
        lines.append("[truncated: program return value exceeded size limit]")
    cleanup = result.get("cleanup")
    if isinstance(cleanup, dict):
        logs_truncated = cleanup.get("logs_truncated")
        logs_suppressed = cleanup.get("logs_suppressed")
        if logs_truncated:
            count = f" ({logs_truncated} message(s))" if isinstance(logs_truncated, int) and not isinstance(logs_truncated, bool) else ""
            lines.append(f"[truncated: program logs exceeded limit{count}]")
        if logs_suppressed:
            count = f" ({logs_suppressed} message(s))" if isinstance(logs_suppressed, int) and not isinstance(logs_suppressed, bool) else ""
            lines.append(f"[truncated: program logs suppressed{count}]")
    error = result.get("error")
    if isinstance(error, dict):
        lines.append("Error: " + str(error.get("message", error)))
        lines.extend(_render_error_location(error.get("stack")))
    elif error:
        lines.append("Error: " + str(error))
    if result.get("reason") and not error:
        lines.append("Reason: " + str(result["reason"]))
    status = result.get("status")
    if status and status not in {"succeeded", "done"}:
        lines.append("Status: " + str(status))
    if result.get("wait_expired"):
        execution_id = result.get("execution_id")
        if execution_id:
            lines.append(f"Wait expired; execution is still in progress (execution_id: {execution_id})")
        else:
            lines.append("Wait expired; execution is still in progress")
    elif result.get("reason") and not error and result.get("execution_id"):
        lines.append("Execution ID: " + str(result["execution_id"]))
    return "\n".join(lines) if lines else "(program produced no output)"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Submit agent-written JS to your Mineflayer bot")
    parser.add_argument("--url")
    parser.add_argument("--agent")
    parser.add_argument("--token-env", default="MC_AGENT_TOKEN")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("exec", "submit"):
        execute = commands.add_parser(command)
        execute.add_argument("--file", required=True, type=Path)
        execute.add_argument("--timeout-ms", type=int, default=_default_timeout_ms())
        execute.add_argument("--wait-ms", type=int, default=None if command == "exec" else 0)
        execute.add_argument("--request-id")
        execute.add_argument("--json", action="store_true", help="print the raw JSON result")
    commands.add_parser("jobs")
    job_cancel = commands.add_parser("job-cancel")
    job_cancel.add_argument("--job-id", required=True)
    for name in ("status", "cancel"):
        p = commands.add_parser(name)
        p.add_argument("--execution-id", required=True)
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(invoke(args))
        if args.command == "exec" and not getattr(args, "json", False):
            print(render_program_text(result))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("status") in {"failed", "timed_out", "unknown", "interrupted", "rejected"} else 0
    except (ValueError, OSError, httpx.HTTPError) as exc:
        secret = os.environ.get(args.token_env)
        print(f"mc error: {_format_cli_error(exc, secret=secret)}", file=sys.stderr)
        return 2
