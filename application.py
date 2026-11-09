"""Combined HTTP, WebSocket, and MCP ASGI application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute

from runtime import Runtime, create_runtime
from settings import Settings
from version import __version__

logger = logging.getLogger(__name__)


def _create_mcp_app(server: Any) -> Any:
    try:
        return server.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            json_response=True,
        )
    except TypeError:
        # MCP SDK 1.x takes these options in the FastMCP constructor.
        return server.streamable_http_app()


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    include_mcp: bool = True,
) -> Starlette:
    runtime = runtime or create_runtime(settings)
    settings = runtime.settings
    registry = runtime.registry
    router = runtime.router
    websocket_broker = runtime.websocket_broker
    images = runtime.images
    artifacts = runtime.artifacts
    mcp_server = runtime.mcp_server

    async def health(_request: Request) -> JSONResponse:
        projects = await registry.list_projects()
        return JSONResponse(
            {
                "service": "jlceda-ai-agent",
                "version": __version__,
                "status": "ok",
                "connected_projects": len(projects),
            }
        )

    async def upload_image(request: Request) -> JSONResponse:
        # Legacy HTTP upload compatibility for older clients and manual main.py use.
        # Remove with the next major protocol version after those clients migrate.
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type not in images.allowed_media_types:
            return JSONResponse(
                {
                    "error": {
                        "code": "UNSUPPORTED_IMAGE_TYPE",
                        "message": "content-type must be image/png, image/jpeg, or image/webp",
                    }
                },
                status_code=415,
            )
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > settings.max_image_bytes:
            return JSONResponse(
                {"error": {"code": "IMAGE_TOO_LARGE", "message": "image is too large"}},
                status_code=413,
            )
        data = await request.body()
        if not data:
            return JSONResponse(
                {"error": {"code": "EMPTY_IMAGE", "message": "image body is empty"}},
                status_code=400,
            )
        if len(data) > settings.max_image_bytes:
            return JSONResponse(
                {"error": {"code": "IMAGE_TOO_LARGE", "message": "image is too large"}},
                status_code=413,
            )

        image = await images.save(data, content_type)
        base_url = settings.public_base_url or str(request.base_url).rstrip("/")
        return JSONResponse(
            {
                "url": f"{base_url}/files/{quote(image.image_id)}",
                "expires_in": settings.image_ttl_seconds,
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    async def serve_image(request: Request) -> Response:
        image = await images.get(request.path_params["image_id"])
        if image is None:
            return JSONResponse(
                {
                    "error": {
                        "code": "IMAGE_NOT_FOUND",
                        "message": "image does not exist or has expired",
                    }
                },
                status_code=404,
            )
        return FileResponse(
            image.path,
            media_type=image.media_type,
            headers={"Cache-Control": "no-store"},
        )

    async def upload_artifact(request: Request) -> JSONResponse:
        # Legacy HTTP upload compatibility for older clients and manual main.py use.
        # Remove with the next major protocol version after those clients migrate.
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > settings.max_artifact_bytes:
            return JSONResponse(
                {"error": {"code": "ARTIFACT_TOO_LARGE", "message": "artifact is too large"}},
                status_code=413,
            )
        data = await request.body()
        if not data:
            return JSONResponse(
                {"error": {"code": "EMPTY_ARTIFACT", "message": "artifact body is empty"}},
                status_code=400,
            )
        if len(data) > settings.max_artifact_bytes:
            return JSONResponse(
                {"error": {"code": "ARTIFACT_TOO_LARGE", "message": "artifact is too large"}},
                status_code=413,
            )
        artifact = await artifacts.save(
            data,
            request.headers.get("content-type", "application/octet-stream"),
            request.query_params.get("filename"),
        )
        base_url = settings.public_base_url or str(request.base_url).rstrip("/")
        return JSONResponse(
            {
                "url": f"{base_url}/artifacts/{quote(artifact.artifact_id)}",
                "filename": artifact.filename,
                "size": len(data),
                "expires_in": settings.image_ttl_seconds,
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    async def serve_artifact(request: Request) -> Response:
        artifact = await artifacts.get(request.path_params["artifact_id"])
        if artifact is None:
            return JSONResponse(
                {"error": {"code": "ARTIFACT_NOT_FOUND", "message": "artifact does not exist or has expired"}},
                status_code=404,
            )
        return FileResponse(
            artifact.path,
            media_type=artifact.media_type,
            filename=artifact.filename,
            headers={"Cache-Control": "no-store"},
        )

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            if include_mcp:
                await stack.enter_async_context(mcp_server.session_manager.run())
            heartbeat_task = asyncio.create_task(websocket_broker.monitor_heartbeats())
            image_task = asyncio.create_task(images.cleanup_loop())
            artifact_task = asyncio.create_task(artifacts.cleanup_loop())
            try:
                yield
            finally:
                for task in (heartbeat_task, image_task, artifact_task):
                    task.cancel()
                await asyncio.gather(
                    heartbeat_task,
                    image_task,
                    artifact_task,
                    return_exceptions=True,
                )
                await images.close()
                await artifacts.close()

    routes = [
        Route("/health", health, methods=["GET"]),
        # Legacy HTTP upload/download routes; see handlers above.
        Route("/upload/image", upload_image, methods=["POST"]),
        Route("/files/{image_id:str}", serve_image, methods=["GET"]),
        Route("/upload/artifact", upload_artifact, methods=["POST"]),
        Route("/artifacts/{artifact_id:str}", serve_artifact, methods=["GET"]),
        WebSocketRoute("/ws", websocket_broker.endpoint),
    ]
    if include_mcp:
        routes.append(Mount("/", app=_create_mcp_app(mcp_server)))

    inner_app = Starlette(
        debug=False,
        routes=routes,
        lifespan=lifespan,
    )
    inner_app.state.registry = runtime.registry
    inner_app.state.router = runtime.router
    inner_app.state.events = runtime.events
    inner_app.state.images = runtime.images
    inner_app.state.artifacts = runtime.artifacts

    return CORSMiddleware(
        app=inner_app,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )


app = create_app()
