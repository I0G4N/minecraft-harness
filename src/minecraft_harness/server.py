"""Operator-only lifecycle with bounded, cancellation-safe container control."""
from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path

from .container_runtime import ContainerEngine, ContainerRuntimeError, resolve_container_engine
from .subprocesses import bounded_reap
from .world_checkpoints import has_interrupted_restore


class ServerControl:
    def __init__(self, config, recorder, *, engine: ContainerEngine | None = None):
        self.config, self.recorder = config, recorder
        self._configured_engine = engine
        self.container = config.get("managed_container")
        if self.container and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", self.container):
            raise ValueError("invalid managed_container name")
        self.timeout_s = float(config.get("control_timeout_s", 90))
        self.startup_timeout_s = float(config.get("startup_timeout_s", 120))

    def _engine(self) -> ContainerEngine:
        if self._configured_engine is not None:
            return self._configured_engine
        try:
            return resolve_container_engine(self.config)
        except ContainerRuntimeError:
            return ContainerEngine(kind="docker", binary="docker")

    async def _docker(self, *arguments, timeout_s=None):
        engine = self._engine()
        binary = engine.resolved_binary()
        process = await asyncio.create_subprocess_exec(
            binary, *arguments,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        async def capture(stream, maximum):
            data = bytearray()
            while chunk := await stream.read(8192):
                data.extend(chunk[:max(0, maximum - len(data))])
            return bytes(data)
        readers = [
            asyncio.create_task(capture(process.stdout, 64 * 1024)),
            asyncio.create_task(capture(process.stderr, 16 * 1024)),
        ]
        try:
            async with asyncio.timeout(timeout_s or self.timeout_s):
                out, err = await asyncio.gather(*readers)
                await process.wait()
        except (TimeoutError, asyncio.TimeoutError):
            await bounded_reap(process, readers, kill_group=True)
            raise RuntimeError(
                "Container control deadline exceeded; remote operation may already have executed; "
                "inspect server state before retrying"
            ) from None
        except BaseException:
            await bounded_reap(process, readers, kill_group=True)
            raise
        if process.returncode:
            raise RuntimeError("Container server control failed: " + err.decode(errors="replace")[-1000:])
        return out.decode(errors="replace")

    async def save(self, *, timeout_s=None):
        if self.container:
            duration = min(timeout_s or self.timeout_s, self.timeout_s)
            # The inner timeout survives disconnection of the Docker client.
            # A killed helper releases save.lock via its TERM trap.
            remote_duration = max(1, int(duration - 2))
            await self._docker("exec", self.container, "timeout", "--signal=TERM", "--kill-after=2",
                               str(remote_duration), "harness-control", "save", timeout_s=duration)
            self.recorder.append("world_saved", {"method": "save-all flush", "container": self.container})

    async def stop(self, *, timeout_s=None):
        if not self.container:
            raise RuntimeError("world freeze requires server.managed_container; reasoning-only pause is available")
        total = float(timeout_s or self.timeout_s)
        deadline = time.monotonic() + total
        # Reserve both final state inspection and adequate docker/podman stop
        # grace so a slow save-all flush cannot starve `stop --time` to 1s.
        inspect_reserve = min(5.0, max(0.5, total * 0.15))
        stop_reserve = min(45.0, max(2.0, total * 0.45))
        save_budget = max(0.5, total - inspect_reserve - stop_reserve)
        await self.save(timeout_s=min(save_budget, max(0.001, deadline - time.monotonic())))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Server stop deadline exceeded after saving")
        stop_budget = max(0.5, remaining - inspect_reserve)
        await self._docker(
            "stop", "--time", str(max(1, min(45, int(stop_budget - 1)))),
            self.container, timeout_s=stop_budget,
        )
        # A successful container stop is the prerequisite for host filesystem
        # checkpoint work; an uncertain stop must not certify a frozen world.
        inspect_budget = max(2.0, min(10.0, deadline - time.monotonic()))
        state = await self._docker(
            "inspect", "--format", "{{.State.Running}}", self.container,
            timeout_s=inspect_budget,
        )
        if state.strip() != "false":
            raise RuntimeError("Minecraft container is still running after stop")
        self.recorder.append("world_stopped", {"container": self.container})

    async def ready(self, *, timeout_s=None):
        if not self.container:
            raise RuntimeError("no managed world container configured")
        await self._docker("exec", self.container, "timeout", "--signal=TERM", "--kill-after=1", "3",
                           "harness-control", "ready", timeout_s=timeout_s or min(5, self.timeout_s))
        return True

    async def start(self, *, timeout_s=None):
        if not self.container:
            raise RuntimeError("no managed world container configured")
        if self.config.get("world_dir") and has_interrupted_restore(Path(self.config["world_dir"]).parent):
            raise RuntimeError("Interrupted world restore detected; recover_interrupted_restore with the server stopped before starting Minecraft")
        deadline = time.monotonic() + (timeout_s or self.startup_timeout_s)
        await self._docker("start", self.container, timeout_s=min(self.timeout_s, max(0.001, deadline - time.monotonic())))
        last_error = None
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                await self.ready(timeout_s=min(5, remaining))
                self.recorder.append("server_started", {"container": self.container})
                return
            except RuntimeError as error:
                last_error = error
            await asyncio.sleep(min(1, max(0, deadline - time.monotonic())))
        raise RuntimeError(f"Minecraft server did not become ready within startup deadline: {last_error}")
