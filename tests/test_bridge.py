from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from application import create_app
from bridge.supervisor import BrokerSupervisor, BrokerUnavailableError, RemoteRouter
from broker.leases import LeaseTracker
from broker.router import ExtensionRpcError, ProjectOfflineError
from protocol.bridge import BRIDGE_API_VERSION, RemoteBrokerError, decode_error, encode_error
from settings import Settings


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_lease_idle_time_counts_from_last_release_or_expiry() -> None:
    clock = FakeClock()
    leases = LeaseTracker(ttl_seconds=30, clock=clock)
    clock.now += 50
    assert leases.idle_seconds() == 50  # never leased: idle since creation

    leases.renew("a")
    leases.renew("b")
    clock.now += 20
    assert leases.active_count() == 2
    assert leases.idle_seconds() == 0

    assert leases.release("a")
    assert not leases.release("a")
    clock.now += 10
    leases.renew("b")
    assert leases.idle_seconds() == 0

    # "b" crashes without releasing: idle starts when its lease runs out.
    clock.now += 100
    assert leases.active_count() == 0
    assert leases.idle_seconds() == 70


def test_lease_monitor_calls_on_idle_once() -> None:
    clock = FakeClock()
    leases = LeaseTracker(ttl_seconds=30, clock=clock)
    calls: list[float] = []

    async def scenario() -> None:
        task = asyncio.create_task(
            leases.monitor_idle(120, lambda: calls.append(clock.now), check_seconds=0)
        )
        await asyncio.sleep(0)
        clock.now += 119
        await asyncio.sleep(0)
        assert not calls
        clock.now += 1
        await asyncio.wait_for(task, 1)

    asyncio.run(scenario())
    assert calls == [1120.0]


def test_error_round_trip_keeps_type_and_message() -> None:
    offline = decode_error(encode_error(ProjectOfflineError("project 'x' is not connected")))
    assert isinstance(offline, ProjectOfflineError)
    assert str(offline) == "project 'x' is not connected"

    rpc = decode_error(encode_error(ExtensionRpcError("NOPE", "bad", {"k": 1})))
    assert isinstance(rpc, ExtensionRpcError)
    assert (rpc.code, str(rpc), rpc.data) == ("NOPE", "bad", {"k": 1})

    other = decode_error({"kind": "broker", "code": "EXTENSION_TIMEOUT", "message": "slow"})
    assert isinstance(other, RemoteBrokerError)
    assert other.code == "EXTENSION_TIMEOUT"


def test_bridge_http_api() -> None:
    app = create_app(Settings(image_ttl_seconds=60))
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["bridge_api"] == BRIDGE_API_VERSION
        assert health["bridge_leases"] == 0

        lease = client.post("/bridge/lease", json={"bridge_id": "b1"})
        assert lease.status_code == 200
        assert lease.json()["connected_projects"] == 0
        assert client.get("/health").json()["bridge_leases"] == 1
        assert client.post("/bridge/lease", json={}).status_code == 400

        assert client.get("/bridge/projects").json() == {"projects": []}
        rpc = client.post(
            "/bridge/rpc", json={"project_id": "p", "method": "project.get_info"}
        ).json()
        assert rpc["ok"] is False
        assert rpc["error"]["kind"] == "project_offline"

        events = client.post("/bridge/events", json={"project_id": "p"}).json()
        assert events == {"events": [], "latest_sequence": 0}

        assert client.delete("/bridge/lease/b1").json()["released"] is True
        assert client.get("/health").json()["bridge_leases"] == 0


def test_http_mcp_requests_count_as_a_lease() -> None:
    app = create_app(Settings(image_ttl_seconds=60))
    with TestClient(app) as client:
        client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert client.get("/health").json()["bridge_leases"] == 1


def test_idle_broker_requests_shutdown() -> None:
    stopped: list[bool] = []
    app = create_app(
        Settings(image_ttl_seconds=60, idle_exit_seconds=0.05),
        on_idle=lambda: stopped.append(True),
    )
    with TestClient(app) as client:
        client.post("/bridge/lease", json={"bridge_id": "b1"})
        client.delete("/bridge/lease/b1")
        deadline = asyncio.run(_wait_for(lambda: bool(stopped), 3.0))
        assert deadline, "idle broker did not request shutdown"


async def _wait_for(predicate, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


class FakeBroker:
    """Stands in for the broker HTTP API behind BrokerSupervisor._call."""

    def __init__(self, *, running: bool, extension_after_polls: int | None = None) -> None:
        self.running = running
        self.health_calls = 0
        self.extension_after_polls = extension_after_polls
        self.paths: list[tuple[str, str]] = []
        self.spawned = 0

    def spawn(self, _settings: Settings, _server_dir: Path) -> None:
        self.spawned += 1
        self.running = True

    def connected(self) -> int:
        if self.extension_after_polls is None:
            return 0
        return int(self.health_calls >= self.extension_after_polls)

    async def call(self, method: str, path: str, body, timeout):
        self.paths.append((method, path))
        if not self.running:
            from bridge.supervisor import _BrokerUnreachable

            raise _BrokerUnreachable("refused")
        if path == "/health":
            self.health_calls += 1
            return 200, {
                "service": "jlceda-ai-agent",
                "bridge_api": BRIDGE_API_VERSION,
                "connected_projects": self.connected(),
            }
        if path == "/bridge/lease":
            return 200, {"ok": True, "connected_projects": self.connected()}
        if path == "/bridge/rpc":
            return 200, {"ok": True, "result": {"echo": body["method"]}}
        raise AssertionError(path)


def _supervisor(broker: FakeBroker, **settings) -> BrokerSupervisor:
    supervisor = BrokerSupervisor(
        Settings(**settings), server_dir=Path("."), spawn=broker.spawn
    )
    supervisor._call = broker.call  # type: ignore[method-assign]
    return supervisor


def test_supervisor_attaches_to_running_broker_without_waiting() -> None:
    broker = FakeBroker(running=True)
    supervisor = _supervisor(broker, extension_wait_seconds=30)
    result = asyncio.run(
        asyncio.wait_for(RemoteRouter(supervisor).request("p", "project.get_info"), 2)
    )
    assert result == {"echo": "project.get_info"}
    assert broker.spawned == 0


def test_supervisor_spawns_and_returns_once_extension_connects() -> None:
    broker = FakeBroker(running=False, extension_after_polls=3)
    supervisor = _supervisor(broker, extension_wait_seconds=30)

    async def scenario() -> float:
        loop = asyncio.get_running_loop()
        start = loop.time()
        await supervisor.ready()
        return loop.time() - start

    elapsed = asyncio.run(scenario())
    assert broker.spawned == 1
    assert elapsed < 5  # returned early instead of waiting the full 30s


def test_supervisor_gives_up_waiting_for_extension_after_timeout() -> None:
    broker = FakeBroker(running=False)
    supervisor = _supervisor(broker, extension_wait_seconds=0.6)
    asyncio.run(asyncio.wait_for(supervisor.ready(), 5))
    assert broker.spawned == 1


def test_supervisor_respawns_a_vanished_broker_and_retries() -> None:
    broker = FakeBroker(running=True)
    supervisor = _supervisor(broker, extension_wait_seconds=0)
    router = RemoteRouter(supervisor)

    async def scenario():
        await router.request("p", "first")
        broker.running = False  # broker crashed
        return await router.request("p", "second")

    assert asyncio.run(scenario()) == {"echo": "second"}
    assert broker.spawned == 1


def test_supervisor_rejects_incompatible_broker() -> None:
    broker = FakeBroker(running=True)
    supervisor = _supervisor(broker)

    async def old_health(method, path, body, timeout):
        return 200, {"service": "jlceda-ai-agent", "version": "0.3.0"}

    supervisor._call = old_health  # type: ignore[method-assign]
    with pytest.raises(BrokerUnavailableError, match="incompatible"):
        asyncio.run(supervisor.ready())


def test_broker_requests_ignore_proxy_settings(monkeypatch) -> None:
    """A system/env proxy must never sit between a bridge and the local broker."""

    import http.server
    import threading

    from bridge import supervisor

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'{"service": "direct"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Nothing listens on port 9: going through this proxy would fail.
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    try:
        status, payload = supervisor._http_json(
            "GET", f"http://127.0.0.1:{server.server_port}/health", None, 5
        )
    finally:
        server.shutdown()
        thread.join()

    assert (status, payload) == (200, {"service": "direct"})
