"""Combined HTTP, WebSocket, and MCP ASGI application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute

from broker.router import BrokerError
from protocol.bridge import BRIDGE_API_VERSION, encode_error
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


# Lease holder used for plain HTTP MCP clients, so a spawned broker does not
# exit underneath a client that talks to /mcp directly.
HTTP_MCP_LEASE = "http-mcp"


def _count_http_activity(app: Any, leases: Any) -> Any:
    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            leases.renew(HTTP_MCP_LEASE)
        await app(scope, receive, send)

    return wrapped


def _request_shutdown() -> None:
    # uvicorn installs handlers for SIGTERM via signal.signal, so raising it in
    # the main thread triggers its normal graceful shutdown on every platform.
    signal.raise_signal(signal.SIGTERM)


def create_app(
    settings: Settings | None = None,
    *,
    runtime: Runtime | None = None,
    include_mcp: bool = True,
    on_idle: Callable[[], Awaitable[None] | None] | None = None,
) -> Starlette:
    runtime = runtime or create_runtime(settings)
    settings = runtime.settings
    registry = runtime.registry
    router = runtime.router
    websocket_broker = runtime.websocket_broker
    images = runtime.images
    artifacts = runtime.artifacts
    mcp_server = runtime.mcp_server
    leases = runtime.leases

    async def health(_request: Request) -> JSONResponse:
        projects = await registry.list_projects()
        return JSONResponse(
            {
                "service": "jlceda-ai-agent",
                "version": __version__,
                "status": "ok",
                "connected_projects": len(projects),
                "bridge_api": BRIDGE_API_VERSION,
                "bridge_leases": leases.active_count(),
                "idle_exit_seconds": settings.idle_exit_seconds,
            }
        )

    async def _json_object(request: Request) -> dict[str, Any] | None:
        try:
            body = await request.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _bad_request(message: str) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "BAD_REQUEST", "message": message}}, status_code=400
        )

    async def renew_lease(request: Request) -> JSONResponse:
        body = await _json_object(request)
        holder = body.get("bridge_id") if body else None
        if not isinstance(holder, str) or not holder:
            return _bad_request("bridge_id is required")
        leases.renew(holder)
        return JSONResponse(
            {
                "ok": True,
                "ttl_seconds": settings.lease_ttl_seconds,
                "connected_projects": len(await registry.list_projects()),
            }
        )

    async def release_lease(request: Request) -> JSONResponse:
        released = leases.release(request.path_params["bridge_id"])
        return JSONResponse({"ok": True, "released": released})

    async def bridge_projects(_request: Request) -> JSONResponse:
        return JSONResponse({"projects": await registry.list_projects()})

    async def bridge_rpc(request: Request) -> JSONResponse:
        body = await _json_object(request)
        if body is None:
            return _bad_request("body must be a JSON object")
        project_id = body.get("project_id")
        method = body.get("method")
        params = body.get("params")
        capability = body.get("capability")
        if not isinstance(project_id, str) or not isinstance(method, str):
            return _bad_request("project_id and method must be strings")
        if params is not None and not isinstance(params, dict):
            return _bad_request("params must be an object")
        if capability is not None and not isinstance(capability, str):
            return _bad_request("capability must be a string")
        try:
            result = await router.request(
                project_id, method, params, capability=capability
            )
        except BrokerError as error:
            return JSONResponse({"ok": False, "error": encode_error(error)})
        return JSONResponse({"ok": True, "result": result})

    async def bridge_events(request: Request) -> JSONResponse:
        body = await _json_object(request)
        if body is None or not isinstance(body.get("project_id"), str):
            return _bad_request("project_id is required")
        try:
            result = await runtime.events.poll(
                body["project_id"],
                int(body.get("after_sequence", 0)),
                int(body.get("limit", 100)),
                float(body.get("timeout_seconds", 0)),
            )
        except (TypeError, ValueError):
            return _bad_request("after_sequence, limit and timeout_seconds must be numbers")
        return JSONResponse(result)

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
            tasks = [heartbeat_task, image_task, artifact_task]
            if settings.idle_exit_seconds > 0:
                logger.info(
                    "broker exits after %.0fs without a bridge lease",
                    settings.idle_exit_seconds,
                )
                tasks.append(
                    asyncio.create_task(
                        leases.monitor_idle(
                            settings.idle_exit_seconds,
                            on_idle or _request_shutdown,
                        )
                    )
                )
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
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
        # Internal API used by stdio bridges (see stdio_bridge.py).
        Route("/bridge/lease", renew_lease, methods=["POST"]),
        Route("/bridge/lease/{bridge_id:str}", release_lease, methods=["DELETE"]),
        Route("/bridge/projects", bridge_projects, methods=["GET"]),
        Route("/bridge/rpc", bridge_rpc, methods=["POST"]),
        Route("/bridge/events", bridge_events, methods=["POST"]),
    ]
    if include_mcp:
        routes.append(
            Mount("/", app=_count_http_activity(_create_mcp_app(mcp_server), leases))
        )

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
