"""Find, spawn, and lease the shared standalone broker for one stdio bridge.

Each MCP client starts its own stdio bridge process, but the EDA extension can
only connect to one fixed WebSocket address. So the bridges share a single
broker (``main.py``) running as an independent background process:

* the first bridge that finds no broker spawns one, detached from its own
  process tree, and then waits up to ``extension_wait_seconds`` for the EDA
  extension to register (returning early as soon as it does);
* every bridge renews a lease every ``lease_renew_seconds``;
* the broker exits by itself after ``spawned_idle_exit_seconds`` without any
  lease, so it outlives individual IDEs but not all of them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from broker.router import BrokerError
from protocol.bridge import BRIDGE_API_VERSION, decode_error
from settings import Settings

logger = logging.getLogger(__name__)

SERVICE_NAME = "jlceda-ai-agent"
SPAWNED_IDLE_EXIT_SECONDS = 120.0
BROKER_LOG_NAME = "jlceda-ai-agent-broker.log"
_MAX_LOG_BYTES = 5 * 1024 * 1024
_HEALTH_POLL_SECONDS = 0.2
_EXTENSION_POLL_SECONDS = 0.5


class BrokerUnavailableError(BrokerError):
    code = "BROKER_UNAVAILABLE"


class _BrokerUnreachable(Exception):
    """Nothing accepted the connection, so the request was never delivered."""


# The broker is always reached directly.  urllib otherwise honours HTTP(S)_PROXY
# and, on macOS/Windows, the system proxy settings -- which often do not exempt
# 127.0.0.1, so a local proxy answers instead of the broker (e.g. with 503).
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _client_host(host: str) -> str:
    return "127.0.0.1" if host in {"", "0.0.0.0", "::"} else host


def _http_json(
    method: str, url: str, body: dict[str, Any] | None, timeout: float
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with _DIRECT_OPENER.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            raise _BrokerUnreachable(str(error.reason)) from error
        raise
    except ConnectionRefusedError as error:
        raise _BrokerUnreachable(str(error)) from error
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def broker_log_path() -> Path:
    # The installed launcher points this into the application directory.
    configured = os.getenv("JLCEDA_BROKER_LOG")
    if configured:
        return Path(configured).expanduser()
    return Path(tempfile.gettempdir()) / BROKER_LOG_NAME


def spawn_broker(settings: Settings, server_dir: Path) -> subprocess.Popen[bytes]:
    """Start ``main.py`` as a background process that survives this bridge."""

    log_path = broker_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.stat().st_size > _MAX_LOG_BYTES:
            log_path.unlink()
    except OSError:
        pass
    env = {
        **os.environ,
        "JLCEDA_HOST": settings.host,
        "JLCEDA_PORT": str(settings.port),
        "JLCEDA_IDLE_EXIT": os.getenv(
            "JLCEDA_SPAWNED_IDLE_EXIT", str(SPAWNED_IDLE_EXIT_SECONDS)
        ),
        "JLCEDA_LEASE_TTL": str(settings.lease_ttl_seconds),
    }
    command = [sys.executable, str(server_dir / "main.py")]
    with open(log_path, "ab") as log:
        kwargs: dict[str, Any] = {
            "cwd": str(server_dir),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if sys.platform == "win32":
            detached = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                # Leave the IDE's job object too, or closing the IDE kills us.
                return subprocess.Popen(
                    command,
                    creationflags=detached | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                    **kwargs,
                )
            except OSError:
                return subprocess.Popen(command, creationflags=detached, **kwargs)
        # A new session keeps the broker alive when the IDE kills our group.
        return subprocess.Popen(command, start_new_session=True, **kwargs)


class BrokerSupervisor:
    def __init__(
        self,
        settings: Settings,
        *,
        server_dir: Path,
        spawn: Callable[[Settings, Path], Any] = spawn_broker,
    ) -> None:
        self.settings = settings
        self.server_dir = server_dir
        self.base_url = f"http://{_client_host(settings.host)}:{settings.port}"
        self.bridge_id = f"bridge-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._spawn = spawn
        self._ready: asyncio.Task[None] | None = None

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> tuple[int, Any]:
        return await asyncio.to_thread(
            _http_json, method, self.base_url + path, body, timeout
        )

    async def _health(self) -> dict[str, Any] | None:
        """Return the broker's /health payload, or None if nothing listens."""

        try:
            status, payload = await self._call("GET", "/health", None, 2.0)
        except (_BrokerUnreachable, OSError):
            return None
        if status != 200 or not isinstance(payload, dict):
            return {}
        return payload

    def _check_health(self, health: dict[str, Any]) -> None:
        if health.get("service") != SERVICE_NAME:
            raise BrokerUnavailableError(
                f"{self.base_url} is in use by another program; free the port or "
                "set JLCEDA_PORT"
            )
        if health.get("bridge_api") != BRIDGE_API_VERSION:
            raise BrokerUnavailableError(
                f"the broker at {self.base_url} (version {health.get('version')}) "
                "is incompatible with this bridge; stop it (for example a manually "
                "started main.py) so a current one can be started"
            )

    async def _renew(self) -> dict[str, Any]:
        status, payload = await self._call(
            "POST", "/bridge/lease", {"bridge_id": self.bridge_id}, 5.0
        )
        if status != 200 or not isinstance(payload, dict):
            raise BrokerUnavailableError(f"broker rejected lease (HTTP {status})")
        return payload

    async def _establish(self) -> None:
        health = await self._health()
        spawned_at: float | None = None
        if health is None:
            spawned_at = time.monotonic()
            logger.info("no broker at %s; starting one", self.base_url)
            process = self._spawn(self.settings, self.server_dir)
            deadline = spawned_at + self.settings.broker_start_timeout_seconds
            while health is None:
                if time.monotonic() >= deadline:
                    raise BrokerUnavailableError(
                        f"broker did not start at {self.base_url} within "
                        f"{self.settings.broker_start_timeout_seconds:.0f}s; "
                        f"see {broker_log_path()}"
                    )
                await asyncio.sleep(_HEALTH_POLL_SECONDS)
                health = await self._health()
                exited = getattr(process, "poll", lambda: None)()
                if health is None and exited is not None:
                    # Usually another bridge won the race for the port; keep
                    # polling for its broker until the deadline.
                    logger.info("spawned broker exited with %s", exited)
        self._check_health(health)
        lease = await self._renew()
        logger.info("leased broker at %s as %s", self.base_url, self.bridge_id)
        if spawned_at is None:
            return
        # A freshly started broker has no extension yet; the extension retries
        # every few seconds, so hold tool calls until it registers.
        deadline = spawned_at + self.settings.extension_wait_seconds
        connected = int(lease.get("connected_projects") or 0)
        while connected == 0 and time.monotonic() < deadline:
            await asyncio.sleep(_EXTENSION_POLL_SECONDS)
            health = await self._health() or {}
            connected = int(health.get("connected_projects") or 0)
        if connected:
            logger.info("extension connected to the new broker")
        else:
            logger.warning(
                "no extension connected within %.0fs; continuing",
                self.settings.extension_wait_seconds,
            )

    async def ready(self) -> None:
        """Ensure a usable, leased broker; concurrent callers share one attempt."""

        task = self._ready
        if task is None or (
            task.done() and (task.cancelled() or task.exception() is not None)
        ):
            task = self._ready = asyncio.create_task(self._establish())
        try:
            await asyncio.shield(task)
        except _BrokerUnreachable as error:
            raise BrokerUnavailableError(
                f"broker at {self.base_url} went away: {error}"
            ) from error
        except OSError as error:
            raise BrokerUnavailableError(
                f"cannot reach broker at {self.base_url}: {error}"
            ) from error

    def _invalidate(self) -> None:
        if self._ready is not None and self._ready.done():
            self._ready = None

    async def request(
        self, method: str, path: str, body: dict[str, Any] | None, timeout: float
    ) -> Any:
        for attempt in (1, 2):
            await self.ready()
            try:
                status, payload = await self._call(method, path, body, timeout)
            except _BrokerUnreachable:
                # Refused means it was never delivered, so one retry against a
                # restarted broker cannot duplicate a mutation.
                self._invalidate()
                if attempt == 2:
                    raise BrokerUnavailableError(
                        f"broker at {self.base_url} is not reachable"
                    ) from None
                continue
            except OSError as error:
                raise BrokerUnavailableError(
                    f"request to broker failed: {error}"
                ) from error
            if status != 200:
                message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
                raise BrokerUnavailableError(
                    f"broker returned HTTP {status} for {path}: {message or payload!r}"
                )
            return payload
        raise AssertionError("unreachable")

    async def keep_alive(self) -> None:
        """Start (or attach to) the broker now and renew the lease forever."""

        while True:
            try:
                await self.ready()
                await self._renew()
            except _BrokerUnreachable:
                logger.warning("broker at %s disappeared; restarting it", self.base_url)
                self._invalidate()
                continue
            except (BrokerError, OSError) as error:
                logger.warning("broker lease failed: %s", error)
                self._invalidate()
            await asyncio.sleep(self.settings.lease_renew_seconds)

    async def close(self) -> None:
        """Release the lease so the broker's idle timer starts right away."""

        try:
            await self._call("DELETE", f"/bridge/lease/{self.bridge_id}", None, 2.0)
        except (_BrokerUnreachable, OSError):
            pass


class RemoteRegistry:
    def __init__(self, supervisor: BrokerSupervisor) -> None:
        self._supervisor = supervisor

    async def list_projects(self) -> list[dict[str, Any]]:
        payload = await self._supervisor.request("GET", "/bridge/projects", None, 10.0)
        return list(payload.get("projects", []))


class RemoteRouter:
    def __init__(self, supervisor: BrokerSupervisor) -> None:
        self._supervisor = supervisor

    async def request(
        self,
        project_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        capability: str | None = None,
    ) -> Any:
        payload = await self._supervisor.request(
            "POST",
            "/bridge/rpc",
            {
                "project_id": project_id,
                "method": method,
                "params": params or {},
                "capability": capability,
            },
            # The broker enforces its own RPC timeout; leave room for it.
            self._supervisor.settings.rpc_timeout_seconds + 15.0,
        )
        if payload.get("ok"):
            return payload.get("result")
        raise decode_error(payload.get("error"))


class RemoteEvents:
    def __init__(self, supervisor: BrokerSupervisor) -> None:
        self._supervisor = supervisor

    async def poll(
        self,
        project_id: str,
        after_sequence: int = 0,
        limit: int = 100,
        timeout_seconds: float = 0,
    ) -> dict[str, Any]:
        return await self._supervisor.request(
            "POST",
            "/bridge/events",
            {
                "project_id": project_id,
                "after_sequence": after_sequence,
                "limit": limit,
                "timeout_seconds": timeout_seconds,
            },
            float(timeout_seconds) + 15.0,
        )
