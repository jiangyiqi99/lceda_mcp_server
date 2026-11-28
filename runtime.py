"""Shared runtime objects used by HTTP and stdio transports."""

from __future__ import annotations

from dataclasses import dataclass

from broker.events import EventBuffer
from broker.leases import LeaseTracker
from broker.registry import ProjectRegistry
from broker.router import RequestRouter
from broker.websocket_server import WebSocketBroker
from files.artifact_store import TemporaryArtifactStore
from files.image_store import TemporaryImageStore
from mcp_api.server import create_mcp_server
from settings import Settings


@dataclass(slots=True)
class Runtime:
    settings: Settings
    registry: ProjectRegistry
    router: RequestRouter
    events: EventBuffer
    websocket_broker: WebSocketBroker
    images: TemporaryImageStore
    artifacts: TemporaryArtifactStore
    leases: LeaseTracker
    mcp_server: object


def create_runtime(
    settings: Settings | None = None,
    *,
    inline_media: bool = True,
) -> Runtime:
    settings = settings or Settings.from_env()
    registry = ProjectRegistry(settings.heartbeat_timeout_seconds)
    router = RequestRouter(registry, settings.rpc_timeout_seconds)
    events = EventBuffer()
    websocket_broker = WebSocketBroker(
        registry,
        router,
        events,
        registration_timeout_seconds=settings.registration_timeout_seconds,
        heartbeat_check_seconds=settings.heartbeat_check_seconds,
    )
    images = TemporaryImageStore(settings.image_ttl_seconds)
    artifacts = TemporaryArtifactStore(settings.image_ttl_seconds)
    mcp_server = create_mcp_server(
        registry,
        router,
        events,
        inline_media=inline_media,
    )
    return Runtime(
        settings=settings,
        registry=registry,
        router=router,
        events=events,
        websocket_broker=websocket_broker,
        images=images,
        artifacts=artifacts,
        leases=LeaseTracker(settings.lease_ttl_seconds),
        mcp_server=mcp_server,
    )
