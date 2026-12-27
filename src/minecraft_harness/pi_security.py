"""Linux credential-hygiene, AF_UNIX SO_PEERCRED, and lifecycle helpers.

The Pi runner and builtin runner hold upstream model credentials and harness
tokens strictly in process memory. Clearing the process dumpable flag makes
``/proc/<pid>/environ`` and ptrace inaccessible to same-UID child processes.
IPC between the Pi runner and its Pi CLI child uses kernel-authenticated
``AF_UNIX`` sockets (abstract namespace on Linux) gated by ``SO_PEERCRED`` and
a one-shot inherited bootstrap FD, eliminating ``models.json`` and loopback
TCP entirely.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_UCRED_STRUCT = struct.Struct("3i")

PRCTL_GUARD_FILENAME = "prctl_guard.so"
PRCTL_GUARD_SOURCE_FILENAME = "prctl_guard.c"
ENV_PRCTL_GUARD_SO = "HARNESS_PRCTL_GUARD_SO"
ENV_RUNNER_SECRETS_STDIN = "HARNESS_RUNNER_SECRETS_STDIN"
MAX_SECRETS_ENVELOPE_BYTES = 65536

SECRET_CLI_ENV_KEYS = frozenset({
    "MC_AGENT_TOKEN",
    "MC_SUBMISSION_AUTHORITY",
    "MC_RUNTIME_TOKEN",
    "HARNESS_RUNNER_TOKEN",
    "HARNESS_MODEL_FORWARDER_TOKEN",
})

_managed_child_lock = threading.Lock()
_managed_child_pids: set[int] = set()


class CredentialHygieneError(RuntimeError):
    pass


def set_process_dumpable(dumpable: bool = False) -> bool:
    """Set the calling process' dumpable flag; returns the applied bool."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        result = int(prctl(PR_SET_DUMPABLE, 0 if not dumpable else 1, 0, 0, 0))
    except (OSError, AttributeError, TypeError) as exc:
        raise CredentialHygieneError(
            "could not change process dumpability") from exc
    if result != 0:
        errno = ctypes.get_errno()
        raise CredentialHygieneError(
            "prctl(PR_SET_DUMPABLE) failed with errno " + str(errno))
    return dumpable


def get_process_dumpable() -> int | None:
    """Read the calling process' dumpable flag on Linux (None elsewhere)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        result = int(prctl(PR_GET_DUMPABLE, 0, 0, 0, 0))
    except (OSError, AttributeError, TypeError):
        return None
    return result if result >= 0 else None


def harden_process_credentials() -> bool:
    """Disable same-uid /proc/<pid>/environ access on Linux.

    Returns True when the flag was applied, False on non-Linux platforms. On
    Linux, failure to apply the flag is fatal so a run cannot silently expose
    the model key or runner token to a model-controlled shell.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        result = int(prctl(PR_SET_DUMPABLE, 0, 0, 0, 0))
    except (OSError, AttributeError, TypeError) as exc:
        raise CredentialHygieneError(
            "could not disable process dumpability for credential hygiene") from exc
    if result != 0:
        errno = ctypes.get_errno()
        raise CredentialHygieneError(
            "prctl(PR_SET_DUMPABLE, 0) failed with errno " + str(errno))
    return True


def prctl_guard_path(pi_runtime_root: Path | str) -> Path:
    """Legacy guard path inside a Pi runtime tree (prefer ensure_prctl_guard_so)."""
    return Path(pi_runtime_root) / PRCTL_GUARD_FILENAME


def prctl_guard_source_path(pi_runtime_root: Path | str) -> Path:
    """Path to ``prctl_guard.c`` inside the pinned Pi runtime tree."""
    return Path(pi_runtime_root) / PRCTL_GUARD_SOURCE_FILENAME


def _default_prctl_guard_cache_dir() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        base = Path(xdg)
    else:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        base = Path(tempfile.gettempdir()) / f"mc-harness-cache-{uid}"
    return base / "minecraft-harness" / "prctl-guard"


def ensure_prctl_guard_so(source_path: Path | str,
                          cache_dir: Path | str | None = None) -> Path:
    """Compile ``prctl_guard.c`` on demand into a cache outside ``pi_runtime/``.

    The output filename is keyed by source SHA-256 and host architecture and
    installed atomically with mode ``0755``. On Linux, any missing source,
    missing compiler, or compilation error fails closed with
    :class:`CredentialHygieneError`.
    """
    if not sys.platform.startswith("linux"):
        raise CredentialHygieneError(
            "prctl_guard.so compilation is only supported on Linux")
    source = Path(source_path)
    try:
        source_bytes = source.read_bytes()
    except OSError as exc:
        raise CredentialHygieneError(
            f"prctl_guard.c could not be read at {source}: {exc}") from exc
    digest = hashlib.sha256(source_bytes).hexdigest()[:16]
    arch = re.sub(r"[^A-Za-z0-9_.-]", "_", platform.machine() or "unknown")
    cache = Path(cache_dir) if cache_dir is not None else _default_prctl_guard_cache_dir()
    try:
        cache.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(cache, 0o700)
        except OSError:
            pass
    except OSError as exc:
        raise CredentialHygieneError(
            f"cannot prepare prctl_guard cache directory {cache}: {exc}") from exc

    target = cache / f"prctl_guard-{digest}-{arch}.so"
    try:
        if not target.is_symlink() and target.is_file() and target.stat().st_size > 0:
            try:
                os.chmod(target, 0o755)
            except OSError:
                pass
            if os.access(target, os.R_OK | os.X_OK):
                return target
    except OSError:
        pass

    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not compiler:
        raise CredentialHygieneError(
            "no C compiler (cc/gcc/clang) available to build prctl_guard.so")

    fd, tmp_name = tempfile.mkstemp(
        dir=str(cache), prefix=".prctl_guard.", suffix=".so.tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        completed = subprocess.run(
            [compiler, "-shared", "-fPIC", "-O2", "-Wall", "-Werror",
             "-o", str(tmp_path), str(source)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()[:400]
            raise CredentialHygieneError(
                f"failed to compile {source} with {compiler}: {detail}")
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)
    except CredentialHygieneError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise CredentialHygieneError(
            f"prctl_guard.so build failed: {exc}") from exc
    return target


def is_abstract_unix_socket(socket_path: str | Path | None) -> bool:
    return isinstance(socket_path, str) and socket_path.startswith("\0")


def abstract_unix_socket_name(role: str) -> str:
    """Return a unique Linux abstract-namespace AF_UNIX socket address."""
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(role or "ipc"))[:16] or "ipc"
    return f"\0mc-pi-{clean}-{os.getpid()}-{secrets.token_hex(8)}"


def make_pi_ipc_socket_path(role: str,
                            fallback_dir: Path | str | None = None) -> str:
    """Choose a secure AF_UNIX socket address for runner <-> Pi CLI IPC.

    On Linux, uses the abstract AF_UNIX namespace so same-UID shells cannot
    unlink/squat the path and no stale socket files remain after SIGKILL.
    Elsewhere, creates a socket path inside a private 0700 temp directory.
    """
    if sys.platform.startswith("linux"):
        return abstract_unix_socket_name(role)
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(role or "ipc"))[:16] or "ipc"
    if fallback_dir is not None:
        directory = Path(fallback_dir)
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    else:
        directory = Path(tempfile.mkdtemp(prefix=f"mc-pi-{clean}-"))
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    return str(directory / f"{clean}-{os.getpid()}-{secrets.token_hex(6)}.sock")


def unix_peer_credentials(connection: Any) -> tuple[int, int, int] | None:
    """Return kernel-verified ``(pid, uid, gid)`` for a connected AF_UNIX socket."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        if getattr(connection, "family", None) != socket.AF_UNIX:
            return None
        raw = connection.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, _UCRED_STRUCT.size)
    except OSError:
        return None
    if len(raw) < _UCRED_STRUCT.size:
        return None
    pid, uid, gid = _UCRED_STRUCT.unpack_from(raw)
    if pid <= 0:
        return None
    return int(pid), int(uid), int(gid)


def _read_proc_stat_fields(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_bytes()
    except OSError:
        return None
    stat_text = raw.decode("utf-8", errors="replace")
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    return stat_text[rparen + 1:].split()


def _read_proc_ppid(pid: int) -> int | None:
    fields = _read_proc_stat_fields(pid)
    if fields is None or len(fields) <= 1:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _read_proc_start_ticks(pid: int) -> int | None:
    fields = _read_proc_stat_fields(pid)
    if fields is None or len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


class PeerCredGate:
    """Fail-closed kernel ``SO_PEERCRED`` gate for AF_UNIX servers.

    Requests arriving before ``set_allowed_pid`` is called wait briefly for the
    child spawn PID to be published and fail closed if the PID is still unset
    or does not match ``(allowed_pid, allowed_uid)``.
    """

    def __init__(self, *, allowed_pid: int | None = None,
                 allowed_uid: int | None = None,
                 wait_s: float = 0.2,
                 allow_descendants: bool = False) -> None:
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._allowed_pid: int | None = None
        self._allowed_start_ticks: int | None = None
        self._allowed_uid = (
            int(allowed_uid) if allowed_uid is not None
            else (os.getuid() if hasattr(os, "getuid") else 0)
        )
        self._wait_s = max(0.0, float(wait_s))
        self._allow_descendants = bool(allow_descendants)
        if allowed_pid is not None:
            self.set_allowed_pid(allowed_pid)

    @property
    def allowed_pid(self) -> int | None:
        with self._lock:
            return self._allowed_pid

    def set_allowed_pid(self, pid: int | None) -> None:
        start_ticks = _read_proc_start_ticks(int(pid)) if pid is not None else None
        with self._lock:
            if pid is None:
                self._allowed_pid = None
                self._allowed_start_ticks = None
                self._ready.clear()
            else:
                self._allowed_pid = int(pid)
                self._allowed_start_ticks = start_ticks
                self._ready.set()

    def clear(self) -> None:
        self.set_allowed_pid(None)

    def peer_allowed(self, connection: Any) -> bool:
        if not self._ready.is_set() and self._wait_s > 0:
            self._ready.wait(timeout=self._wait_s)
        with self._lock:
            allowed_pid = self._allowed_pid
            allowed_start_ticks = self._allowed_start_ticks
            allowed_uid = self._allowed_uid
        if allowed_pid is None:
            return False
        creds = unix_peer_credentials(connection)
        if creds is None:
            return False
        peer_pid, peer_uid, _peer_gid = creds
        if peer_uid != allowed_uid:
            return False
        if peer_pid == allowed_pid:
            if allowed_start_ticks is not None:
                peer_start = _read_proc_start_ticks(peer_pid)
                if peer_start is not None and peer_start != allowed_start_ticks:
                    return False
            return True
        if not self._allow_descendants:
            return False
        cur = peer_pid
        cur_start = _read_proc_start_ticks(cur)
        seen: set[int] = {cur}
        for _ in range(16):
            ppid = _read_proc_ppid(cur)
            if ppid is None or ppid <= 1 or ppid in seen:
                return False
            parent_start = _read_proc_start_ticks(ppid)
            if cur_start is not None and parent_start is not None and cur_start < parent_start:
                # Reject PID-reuse chains where the purported child started before its parent.
                return False
            if ppid == allowed_pid:
                if allowed_start_ticks is not None and parent_start is not None and parent_start != allowed_start_ticks:
                    return False
                return True
            seen.add(ppid)
            cur = ppid
            cur_start = parent_start
        return False


def read_stdin_secrets_envelope(
    env: Mapping[str, str] | None = None,
    *,
    fd: int = 0,
    max_bytes: int = MAX_SECRETS_ENVELOPE_BYTES,
) -> dict[str, Any] | None:
    """Read one-shot JSON secrets from stdin when ``HARNESS_RUNNER_SECRETS_STDIN=1``.

    Returns ``None`` when the flag is unset so direct unit tests may continue
    supplying credentials via environment variables. When active, reads one
    bounded newline-terminated JSON object directly from ``fd`` and redirects
    ``fd`` to ``/dev/null`` in a ``finally`` block before returning.
    """
    source_env = os.environ if env is None else env
    if str(source_env.get(ENV_RUNNER_SECRETS_STDIN, "")).strip() != "1":
        return None
    if isinstance(source_env, dict):
        source_env.pop(ENV_RUNNER_SECRETS_STDIN, None)
    elif source_env is os.environ:
        os.environ.pop(ENV_RUNNER_SECRETS_STDIN, None)

    limit = max(1, int(max_bytes))
    chunks = bytearray()
    try:
        while True:
            remaining = (limit + 1) - len(chunks)
            if remaining <= 0:
                raise CredentialHygieneError(
                    "runner secret envelope exceeds maximum size")
            chunk = os.read(fd, min(4096, remaining))
            if not chunk:
                break
            newline = chunk.find(b"\n")
            if newline >= 0:
                chunks.extend(chunk[:newline])
                break
            chunks.extend(chunk)
            if len(chunks) > limit:
                raise CredentialHygieneError(
                    "runner secret envelope exceeds maximum size")
    except OSError as exc:
        raise CredentialHygieneError(
            f"failed to read runner secret envelope from stdin: {exc}") from exc
    finally:
        try:
            devnull = os.open(os.devnull, os.O_RDONLY)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
        else:
            try:
                os.dup2(devnull, fd)
            except OSError:
                pass
            finally:
                try:
                    os.close(devnull)
                except OSError:
                    pass

    raw = bytes(chunks).decode("utf-8", errors="strict").strip()
    if not raw:
        raise CredentialHygieneError("runner secret envelope on stdin was empty")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise CredentialHygieneError(
            "runner secret envelope on stdin was invalid JSON") from exc
    if not isinstance(payload, dict):
        raise CredentialHygieneError(
            "runner secret envelope on stdin must be a JSON object")
    return payload


def _canonical_result_bytes(result: dict[str, Any]) -> bytes:
    return json.dumps(
        result, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def sign_runner_result(result: dict[str, Any], runner_token: str) -> str:
    """Compute an HMAC-SHA256 tag over a ``__runner_result__`` payload."""
    if not runner_token:
        return ""
    return hmac.new(
        runner_token.encode("utf-8"),
        _canonical_result_bytes(result),
        hashlib.sha256,
    ).hexdigest()


def verify_runner_result(result: Any, signature: Any, runner_token: str) -> bool:
    """Verify the HMAC-SHA256 tag on a ``__runner_result__`` fallback payload."""
    if (not isinstance(result, dict) or not isinstance(signature, str)
            or not signature or not runner_token):
        return False
    expected = sign_runner_result(result, runner_token)
    return hmac.compare_digest(expected, signature)


def register_managed_child_pid(pid: int | None) -> None:
    if pid is None or int(pid) <= 0:
        return
    with _managed_child_lock:
        _managed_child_pids.add(int(pid))


def unregister_managed_child_pid(pid: int | None) -> None:
    if pid is None:
        return
    with _managed_child_lock:
        _managed_child_pids.discard(int(pid))


def _zombie_child_pids(excluded: set[int]) -> list[int]:
    my_pid = os.getpid()
    zombies: list[int] = []
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return zombies
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in excluded or pid == my_pid:
            continue
        fields = _read_proc_stat_fields(pid)
        if fields is None or len(fields) < 2:
            continue
        state, ppid_raw = fields[0], fields[1]
        if state != "Z":
            continue
        try:
            ppid = int(ppid_raw)
        except ValueError:
            continue
        if ppid == my_pid:
            zombies.append(pid)
    return zombies


def reap_orphaned_zombies(*, exclude_pids: set[int] | None = None) -> list[int]:
    """Reap orphaned zombie children without stealing managed asyncio children."""
    if not hasattr(os, "waitpid") or not hasattr(os, "WNOHANG"):
        return []
    with _managed_child_lock:
        excluded = set(_managed_child_pids)
    if exclude_pids:
        excluded.update(int(pid) for pid in exclude_pids)
    reaped: list[int] = []
    if not excluded:
        while True:
            try:
                pid, _status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            except OSError:
                break
            if pid <= 0:
                break
            reaped.append(pid)
        return reaped
    for pid in _zombie_child_pids(excluded):
        try:
            reaped_pid, _status = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            continue
        if reaped_pid > 0:
            reaped.append(reaped_pid)
    return reaped


def install_zombie_reaper(loop: asyncio.AbstractEventLoop | None = None,
                          *, force: bool = False) -> Callable[[], None]:
    """Install a SIGCHLD orphan zombie reaper when running as container PID 1."""
    if not sys.platform.startswith("linux") or not hasattr(signal, "SIGCHLD"):
        return lambda: None
    if os.getpid() != 1 and not force:
        return lambda: None
    active_loop = loop or asyncio.get_running_loop()

    def _on_sigchld() -> None:
        reap_orphaned_zombies()

    try:
        active_loop.add_signal_handler(signal.SIGCHLD, _on_sigchld)
    except (NotImplementedError, RuntimeError, ValueError):
        return lambda: None

    def _cleanup() -> None:
        try:
            active_loop.remove_signal_handler(signal.SIGCHLD)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        reap_orphaned_zombies()

    return _cleanup


def signal_process_group(pid: int | None, sig: int) -> bool:
    """Signal a child's process group when isolated from our own, else ``pid``."""
    if pid is None or int(pid) <= 0:
        return False
    target_pid = int(pid)
    try:
        pgid = os.getpgid(target_pid)
        own_pgid = os.getpgrp()
    except OSError:
        pgid = -1
        own_pgid = -1
    if pgid > 1 and pgid != own_pgid and hasattr(os, "killpg"):
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    try:
        os.kill(target_pid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False
