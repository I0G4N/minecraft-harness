"""Player-scoped Mineflayer CLI; run only with that player's runtime token."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from urllib.parse import urlparse
import uuid

import httpx


_PENDING_STATUSES = frozenset({"queued", "accepted", "running"})
_DEFAULT_PROGRAM_TIMEOUT_MS = 180000
_LOCAL_REQUIRE_RE = re.compile(r"""(?<![.\w$])require\s*\(\s*(['"])([^'"\n\r]+)\1\s*\)""")
_MAX_BUNDLED_MODULES = 64


def _is_local_require_specifier(spec: str) -> bool:
    return spec.startswith((
        "./", "../",
        "/workspace/",
        "/memory/team/", "~/memory/team/",
        "/memory/private/", "~/memory/private/",
    ))


_REGEX_PREV_KEYWORDS = frozenset({
    "return", "case", "throw", "typeof", "void", "delete", "in",
    "instanceof", "new", "yield", "await", "of", "else", "do",
})
_EXPR_BRACE_PREV_KEYWORDS = _REGEX_PREV_KEYWORDS - {"else", "do"}


def _is_regex_start(last_sig_char: str, last_ident: str, last_closed_brace_kind: str) -> bool:
    if last_sig_char == "":
        return True
    if last_sig_char in "([{,;:=!&|?+-*%<>~^":
        return True
    if last_ident in _REGEX_PREV_KEYWORDS:
        return True
    if last_sig_char == "}" and last_closed_brace_kind == "block":
        return True
    return False


def _scan_js_code(code: str, *, collect_requires: bool = False) -> tuple[str, list[str]]:
    """Single-pass JS lexer handling comments, strings, regexes, block/expr braces, and nested template `${...}`."""
    out: list[str] | None = None if collect_requires else []
    specs: list[str] = []
    i = 0
    n = len(code)
    in_quote: str | None = None
    in_template = False
    in_regex = False
    in_regex_class = False
    brace_stack: list[str] = []
    last_closed_brace_kind = ""
    last_sig_char = ""
    prev_sig_char = ""
    last_ident = ""

    def emit(text: str) -> None:
        if out is not None:
            out.append(text)

    while i < n:
        ch = code[i]
        if in_quote is not None:
            emit(ch)
            if ch == "\\" and i + 1 < n:
                emit(code[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                prev_sig_char = last_sig_char
                last_sig_char = ch
                last_ident = ""
            i += 1
            continue
        if in_template:
            if ch == "\\" and i + 1 < n:
                emit(ch)
                emit(code[i + 1])
                i += 2
                continue
            if ch == "`":
                in_template = False
                emit(ch)
                prev_sig_char = last_sig_char
                last_sig_char = "`"
                last_ident = ""
                i += 1
                continue
            if ch == "$" and i + 1 < n and code[i + 1] == "{":
                in_template = False
                brace_stack.append("template_expr")
                emit("${")
                prev_sig_char = last_sig_char
                last_sig_char = "{"
                last_ident = ""
                i += 2
                continue
            emit(ch)
            i += 1
            continue
        if in_regex:
            emit(ch)
            if ch == "\\" and i + 1 < n:
                emit(code[i + 1])
                i += 2
                continue
            if ch == "[":
                in_regex_class = True
            elif ch == "]":
                in_regex_class = False
            elif ch == "/" and not in_regex_class:
                in_regex = False
                prev_sig_char = last_sig_char
                last_sig_char = "/"
                last_ident = ""
            elif ch == "\n":
                in_regex = False
                in_regex_class = False
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            emit(ch)
            i += 1
            continue
        if ch == "`":
            in_template = True
            emit(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            emit("  ")
            i += 2
            while i < n and code[i] != "\n":
                emit(" ")
                i += 1
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            emit("  ")
            i += 2
            while i < n:
                if code[i] == "*" and i + 1 < n and code[i + 1] == "/":
                    emit("  ")
                    i += 2
                    break
                emit("\n" if code[i] == "\n" else " ")
                i += 1
            continue
        if ch == "/" and _is_regex_start(last_sig_char, last_ident, last_closed_brace_kind):
            in_regex = True
            in_regex_class = False
            emit(ch)
            i += 1
            continue
        if collect_requires and ch == "r" and code.startswith("require", i):
            prev_ok = i == 0 or (code[i - 1] not in ".$_" and not code[i - 1].isalnum())
            end_kw = i + 7
            next_ok = end_kw < n and (code[end_kw].isspace() or code[end_kw] == "(")
            if prev_ok and next_ok:
                m = _LOCAL_REQUIRE_RE.match(code, i)
                if m:
                    spec = m.group(2)
                    if _is_local_require_specifier(spec):
                        specs.append(spec)
                    i = m.end()
                    prev_sig_char = last_sig_char
                    last_sig_char = ")"
                    last_ident = ""
                    continue
        if ch == "{":
            is_arrow_body = prev_sig_char == "=" and last_sig_char == ">"
            is_expr = (
                not is_arrow_body
                and (last_sig_char in "=([,:?!&|+-*%<>~^" or last_ident in _EXPR_BRACE_PREV_KEYWORDS)
            )
            brace_stack.append("expr" if is_expr else "block")
            emit(ch)
            prev_sig_char = last_sig_char
            last_sig_char = "{"
            last_ident = ""
            i += 1
            continue
        if ch == "}":
            kind = brace_stack.pop() if brace_stack else "block"
            emit(ch)
            if kind == "template_expr":
                in_template = True
                i += 1
                continue
            last_closed_brace_kind = kind
            prev_sig_char = last_sig_char
            last_sig_char = "}"
            last_ident = ""
            i += 1
            continue
        emit(ch)
        if ch.isalnum() or ch in ("_", "$"):
            last_ident += ch
            prev_sig_char = last_sig_char
            last_sig_char = ch
        elif not ch.isspace():
            last_ident = ""
            prev_sig_char = last_sig_char
            last_sig_char = ch
        i += 1
    return ("" if out is None else "".join(out)), specs


def _strip_js_comments(code: str) -> str:
    """Replace // and /* ... */ JS comments with spaces, preserving strings, templates, regexes, and newlines."""
    stripped, _ = _scan_js_code(code, collect_requires=False)
    return stripped


def _iter_local_require_specs(code: str) -> list[str]:
    """Return local require('...') specifiers outside JS comments, string/template literals, and regexes."""
    _, specs = _scan_js_code(code, collect_requires=True)
    return specs


def _allowed_bundle_roots(entry_file: Path) -> tuple[list[Path], Path | None, Path | None]:
    roots: list[Path] = []
    team_root: Path | None = None
    private_root: Path | None = None
    for candidate in (Path.home() / "memory" / "team", Path("/memory/team")):
        try:
            if candidate.exists():
                resolved = candidate.resolve()
                if team_root is None:
                    team_root = resolved
                if resolved not in roots:
                    roots.append(resolved)
        except OSError:
            continue
    for candidate in (Path.home() / "memory" / "private", Path("/workspace/memory/private"), Path("/memory/private")):
        try:
            if candidate.exists():
                resolved = candidate.resolve()
                if private_root is None:
                    private_root = resolved
                if resolved not in roots:
                    roots.append(resolved)
        except OSError:
            continue
    for candidate in (Path.cwd(), Path("/workspace"), entry_file.parent):
        try:
            resolved = candidate.resolve()
            if resolved not in roots:
                roots.append(resolved)
        except OSError:
            continue
    return roots, team_root, private_root


def _resolve_local_module_path(
    spec: str,
    from_dir: Path,
    allowed_roots: list[Path],
    team_root: Path | None,
    private_root: Path | None = None,
) -> Path:
    if spec.startswith("~/memory/team/"):
        if team_root is None:
            raise ValueError(f"local require target unavailable: {spec}")
        base = team_root / spec[len("~/memory/team/"):]
    elif spec.startswith("/memory/team/"):
        if team_root is None:
            base = Path(spec)
        else:
            base = team_root / spec[len("/memory/team/"):]
    elif spec.startswith("~/memory/private/"):
        if private_root is None:
            raise ValueError(f"local require target unavailable: {spec}")
        base = private_root / spec[len("~/memory/private/"):]
    elif spec.startswith("/memory/private/"):
        if private_root is None:
            base = Path(spec)
        else:
            base = private_root / spec[len("/memory/private/"):]
    elif spec.startswith("/"):
        base = Path(spec)
    else:
        base = from_dir / spec
    candidates = [base]
    if base.suffix == "":
        candidates.extend([
            base.with_suffix(".js"),
            base.with_suffix(".cjs"),
            base.with_suffix(".json"),
            base / "index.js",
        ])
    elif not base.exists():
        candidates.append(base / "index.js")
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if not any(resolved == root or root in resolved.parents for root in allowed_roots):
            raise ValueError(f"local require escapes allowed workspace/team roots: {spec}")
        return resolved
    raise ValueError(f"local require target not found or outside allowed roots: {spec}")


def bundle_local_requires(source: str, entry_file: Path, *, max_bytes: int = 524288) -> str:
    """Inline read-only local JS/JSON `require()` targets from workspace/team/private roots."""
    if "require" not in source:
        return source
    if not _iter_local_require_specs(source):
        return source

    entry_resolved = entry_file.resolve()
    allowed_roots, team_root, private_root = _allowed_bundle_roots(entry_resolved)
    modules: dict[str, dict[str, str]] = {}
    spec_maps: dict[str, dict[str, str]] = {}

    def scan_file_specs(code: str, from_dir: Path, map_key: str) -> None:
        mapping: dict[str, str] = {}
        spec_maps[map_key] = mapping
        for spec in _iter_local_require_specs(code):
            target = _resolve_local_module_path(spec, from_dir, allowed_roots, team_root, private_root)
            mod_id = str(target)
            mapping[spec] = mod_id
            if mod_id in modules:
                continue
            if len(modules) >= _MAX_BUNDLED_MODULES:
                raise ValueError(f"too many bundled local modules (max {_MAX_BUNDLED_MODULES})")
            raw = target.read_bytes()
            if len(raw) > max_bytes:
                raise ValueError(f"bundled module exceeds {max_bytes} bytes: {target.name}")
            text = raw.decode("utf-8")
            if target.suffix.lower() == ".json":
                modules[mod_id] = {"kind": "json", "code": text}
            else:
                modules[mod_id] = {"kind": "js", "code": text}
                scan_file_specs(text, target.parent, mod_id)

    entry_key = "__entry__"
    scan_file_specs(source, entry_resolved.parent, entry_key)
    if not modules:
        return source

    header = "return await (async (require) => {\n"
    entry_block = f"{source}\n"
    mid = (
        f"}})(__mcMakeReq({json.dumps(entry_key)}));\n"
        "function __mcMakeReq(owner) {\n"
        "  const __mcOrigRequire = require;\n"
        f"  const __mcSpecMaps = {json.dumps(spec_maps, ensure_ascii=False)};\n"
        "  const __mcModules = {\n"
    )
    # Line numbers are in execution-<id>.js coordinates (+1 for worker.js wrapper line).
    file_map: list[list[object]] = []
    entry_start = 2 + header.count("\n")
    entry_end = entry_start + source.count("\n")
    file_map.append([entry_resolved.name, entry_start, entry_end])
    cur_line = 2 + (header + entry_block + mid).count("\n")
    entries_js: list[str] = []
    mod_items = list(modules.items())
    for idx, (mod_id, info) in enumerate(mod_items):
        mod_name = Path(mod_id).name
        if info["kind"] == "json":
            parsed = json.loads(info["code"])
            chunk = f"{json.dumps(mod_id)}: function(module){{module.exports={json.dumps(parsed, ensure_ascii=False)};}}"
            entries_js.append(chunk)
            chunk_lines = chunk.count("\n")
            file_map.append([mod_name, cur_line, cur_line + chunk_lines])
        else:
            chunk = f"{json.dumps(mod_id)}: function(module,exports,require){{\n{info['code']}\n}}"
            entries_js.append(chunk)
            mod_start = cur_line + 1
            mod_end = mod_start + info["code"].count("\n")
            file_map.append([mod_name, mod_start, mod_end])
            chunk_lines = chunk.count("\n")
        cur_line += chunk_lines + (1 if idx < len(mod_items) - 1 else 0)
    # Place entry source first and hoist bundled module table in a function
    # declaration below it so entry line numbers stay stable (+1 constant line)
    # instead of shifting by hundreds of lines on SyntaxError / stack traces.
    bundled = (
        header
        + entry_block
        + mid
        + ",\n".join(entries_js)
        + "\n  };\n"
        "  const __mcCache = __mcMakeReq.__c || (__mcMakeReq.__c = Object.create(null));\n"
        "  const __mcLoad = (id) => {\n"
        "    if (id in __mcCache) return __mcCache[id].exports;\n"
        "    const mod = { exports: {} };\n"
        "    __mcCache[id] = mod;\n"
        "    __mcModules[id](mod, mod.exports, __mcBind(id));\n"
        "    return mod.exports;\n"
        "  };\n"
        "  const __mcBind = (cur) => (name) => {\n"
        "    const map = __mcSpecMaps[cur];\n"
        "    if (map && Object.prototype.hasOwnProperty.call(map, name)) return __mcLoad(map[name]);\n"
        "    return __mcOrigRequire(name);\n"
        "  };\n"
        "  return __mcBind(owner);\n"
        "}\n"
        f"// __mcFileMap: {json.dumps(file_map, ensure_ascii=False)}\n"
    )
    if len(bundled.encode("utf-8")) > max_bytes:
        raise ValueError(f"bundled program exceeds {max_bytes // 1024} KiB")
    return bundled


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
            if args.command in {"exec", "submit"}:
                source = bundle_local_requires(source, args.file)
            request_id = args.request_id or uuid.uuid4().hex
            metadata = await client.get(url.rstrip("/") + f"/v1/sessions/{agent}")
            metadata.raise_for_status()
            session = metadata.json()
            if session.get("lifecycle") == "paper_aligned" and session.get("submission_authority") != "durable_gateway":
                raise ValueError("paper_aligned CLI requires the durable Supervisor submission broker")
            loop = asyncio.get_running_loop()
            current_task = asyncio.current_task()
            installed_signals = []
            if args.command == "exec":
                for sig_name in ("SIGTERM", "SIGINT"):
                    sig = getattr(signal, sig_name, None)
                    if sig is None or current_task is None:
                        continue
                    try:
                        loop.add_signal_handler(sig, current_task.cancel)
                        installed_signals.append(sig)
                    except (NotImplementedError, RuntimeError, ValueError):
                        pass
            active_execution_id = None
            result = {}
            post_task = None
            try:
                try:
                    post_task = asyncio.create_task(
                        client.post(
                            endpoint,
                            json={"request_id": request_id, "source": source, "timeout_ms": args.timeout_ms, "world_epoch": session["world_epoch"], "run_id": session["run_id"], "session_id": session.get("session_id")},
                        )
                    )
                    response = await post_task
                    if response.status_code == 409:
                        return {"status": "rejected", "request_id": request_id, "reason": "session paused or run/epoch changed; observe before deciding again"}
                    if response.status_code == 504:
                        return {"status": "unknown", "request_id": request_id, "reason": "broker deadline exceeded; submission may have reached the world; inspect status before retrying"}
                    response.raise_for_status()
                except httpx.TransportError:
                    return {"status": "unknown", "request_id": request_id, "reason": "submission may have reached the world; do not automatically resubmit"}
                result = response.json()
                if args.command == "submit":
                    return result
                active_execution_id = result.get("execution_id")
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
            except asyncio.CancelledError:
                if post_task is not None and not post_task.done():
                    post_task.cancel()
                    try:
                        await asyncio.wait_for(asyncio.shield(post_task), timeout=0.0)
                    except Exception:
                        pass
                if active_execution_id is None and post_task is not None and post_task.done() and not post_task.cancelled():
                    try:
                        done_resp = post_task.result()
                        if done_resp.status_code < 400:
                            done_json = done_resp.json()
                            if isinstance(done_json, dict):
                                result = done_json
                                active_execution_id = done_json.get("execution_id")
                    except Exception:
                        pass
                if active_execution_id and result.get("status") in _PENDING_STATUSES:
                    try:
                        await asyncio.shield(client.post(endpoint + "/" + active_execution_id + "/cancel", json={}, timeout=2.0))
                    except Exception:
                        pass
                elif args.command == "exec" and active_execution_id is None:
                    print(
                        f"mc warning: interrupted while submission was in flight (request_id: {request_id}); check status before resubmitting",
                        file=sys.stderr,
                    )
                raise
            finally:
                for sig in installed_signals:
                    try:
                        loop.remove_signal_handler(sig)
                    except (NotImplementedError, RuntimeError, ValueError):
                        pass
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
    frames = []
    for raw_line in source_lines:
        stripped = raw_line.strip()
        if stripped.startswith("at "):
            frames.append("  " + stripped[:240])
            if len(frames) >= 5:
                break
    if frames:
        return frames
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
        err_name = str(error.get("name") or "").strip()
        err_msg = str(error.get("message", error))
        if err_name and err_name != "Error" and not err_msg.startswith(err_name + ":"):
            lines.append(f"{err_name}: {err_msg}")
        else:
            lines.append("Error: " + err_msg)
        lines.extend(_render_error_location(error.get("stack")))
    elif error:
        lines.append("Error: " + str(error))
    if result.get("reason") and not error:
        lines.append("Reason: " + str(result["reason"]))
    status = result.get("status")
    reset_reason = result.get("reset_reason")
    if reset_reason and status not in {"succeeded", "done"}:
        lines.append("Reset reason: " + str(reset_reason))
    detail = result.get("detail") or (error.get("detail") if isinstance(error, dict) else None)
    if detail and status not in {"succeeded", "done"}:
        if isinstance(detail, str):
            detail_text = detail
        else:
            detail_text = json.dumps(detail, ensure_ascii=False, default=str)
        detail_text = detail_text.replace("\r", " ").replace("\n", " ").strip()[:300]
        if detail_text:
            lines.append("Detail: " + detail_text)
    if status and status not in {"succeeded", "done"}:
        lines.append("Status: " + str(status))
    if result.get("wait_expired"):
        execution_id = result.get("execution_id")
        if execution_id:
            lines.append(
                f"Wait expired; execution is still in progress (execution_id: {execution_id}; "
                f"check with `mc status --execution-id {execution_id}` or stop with "
                f"`mc cancel --execution-id {execution_id}`; omit `--wait-ms` on `mc exec` to wait until completion)"
            )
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
        p.add_argument("--json", action="store_true", help="print the raw JSON result")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(invoke(args))
        if args.command in {"exec", "status"} and not getattr(args, "json", False):
            print(render_program_text(result))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        nonzero_statuses = {"failed", "timed_out", "unknown", "interrupted", "rejected"}
        if args.command != "cancel":
            nonzero_statuses.add("cancelled")
        return 1 if result.get("status") in nonzero_statuses else 0
    except (asyncio.CancelledError, KeyboardInterrupt):
        return 143
    except (ValueError, OSError, httpx.HTTPError) as exc:
        secret = os.environ.get(args.token_env)
        print(f"mc error: {_format_cli_error(exc, secret=secret)}", file=sys.stderr)
        return 2
