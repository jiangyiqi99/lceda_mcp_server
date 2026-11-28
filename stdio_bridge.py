"""Stdio MCP entry point for every MCP client.

Each client launches its own copy of this bridge. The bridge serves the full
MCP tool surface over stdio and forwards every broker operation over HTTP to
one shared standalone broker (``main.py``), which owns the extension WebSocket
on ``127.0.0.1:8000``. If no broker is running the bridge starts one in the
background; the broker exits on its own once no bridge has held a lease for
two minutes. See ``bridge/supervisor.py`` for the lifecycle.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from bridge.supervisor import (
    BrokerSupervisor,
    RemoteEvents,
    RemoteRegistry,
    RemoteRouter,
)
from mcp_api.server import create_mcp_server
from settings import Settings

SERVER_DIR = Path(__file__).resolve().parent


def create_bridge_server(supervisor: BrokerSupervisor) -> object:
    return create_mcp_server(
        RemoteRegistry(supervisor),  # type: ignore[arg-type]
        RemoteRouter(supervisor),  # type: ignore[arg-type]
        RemoteEvents(supervisor),  # type: ignore[arg-type]
        inline_media=True,
    )


async def run_bridge(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    supervisor = BrokerSupervisor(settings, server_dir=SERVER_DIR)
    server = create_bridge_server(supervisor)
    # Start or attach to the broker right away, without delaying the MCP
    # handshake; tool calls wait on the same readiness gate.
    lease_task = asyncio.create_task(supervisor.keep_alive(), name="lceda-broker-lease")
    try:
        await server.run_stdio_async()  # type: ignore[attr-defined]
    finally:
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)
        await supervisor.close()


def main() -> None:
    settings = Settings.from_env()
    # stdout carries the MCP protocol; logging.basicConfig writes to stderr.
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(run_bridge(settings))


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        main()
