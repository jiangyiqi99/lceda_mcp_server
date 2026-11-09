"""Run the local Codex stdio MCP bridge and the LCEDA extension broker."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import uvicorn

from application import create_app
from runtime import create_runtime
from settings import Settings


async def run_bridge(settings: Settings | None = None) -> None:
    settings = settings or Settings.from_env()
    runtime = create_runtime(settings)
    app = create_app(runtime=runtime, include_mcp=False)

    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=settings.access_log,
    )
    http_server = uvicorn.Server(config)
    http_task = asyncio.create_task(http_server.serve(), name="lceda-broker-http")
    stdio_task = asyncio.create_task(
        runtime.mcp_server.run_stdio_async(), name="lceda-mcp-stdio"
    )
    try:
        done, _pending = await asyncio.wait(
            {http_task, stdio_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            error = task.exception()
            if error is not None:
                raise error
    finally:
        http_server.should_exit = True
        for task in (http_task, stdio_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(http_task, stdio_task, return_exceptions=True)


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)
    asyncio.run(run_bridge(settings))


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        main()
