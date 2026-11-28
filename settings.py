"""Runtime settings loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8000
    rpc_timeout_seconds: float = 30.0
    registration_timeout_seconds: float = 5.0
    heartbeat_timeout_seconds: float = 30.0
    heartbeat_check_seconds: float = 5.0
    image_ttl_seconds: float = 300.0
    max_image_bytes: int = 12 * 1024 * 1024
    max_artifact_bytes: int = 128 * 1024 * 1024
    public_base_url: str | None = None
    log_level: str = "INFO"
    access_log: bool = False
    # Standalone broker lifecycle. idle_exit_seconds=0 keeps the broker running
    # forever (manual ``python main.py``); the stdio bridge spawns it with a
    # positive value so it exits once no bridge has held a lease for that long.
    idle_exit_seconds: float = 0.0
    lease_ttl_seconds: float = 30.0
    lease_renew_seconds: float = 10.0
    # How long a bridge that just spawned the broker waits for an extension to
    # register before letting tool calls through.
    extension_wait_seconds: float = 30.0
    broker_start_timeout_seconds: float = 15.0

    @classmethod
    def from_env(cls) -> "Settings":
        defaults = cls()
        return cls(
            host=os.getenv("JLCEDA_HOST", defaults.host),
            port=int(os.getenv("JLCEDA_PORT", str(defaults.port))),
            rpc_timeout_seconds=float(
                os.getenv("JLCEDA_RPC_TIMEOUT", str(defaults.rpc_timeout_seconds))
            ),
            registration_timeout_seconds=float(
                os.getenv(
                    "JLCEDA_REGISTRATION_TIMEOUT",
                    str(defaults.registration_timeout_seconds),
                )
            ),
            heartbeat_timeout_seconds=float(
                os.getenv(
                    "JLCEDA_HEARTBEAT_TIMEOUT",
                    str(defaults.heartbeat_timeout_seconds),
                )
            ),
            heartbeat_check_seconds=float(
                os.getenv(
                    "JLCEDA_HEARTBEAT_CHECK",
                    str(defaults.heartbeat_check_seconds),
                )
            ),
            image_ttl_seconds=float(
                os.getenv("JLCEDA_IMAGE_TTL", str(defaults.image_ttl_seconds))
            ),
            max_image_bytes=int(
                os.getenv("JLCEDA_MAX_IMAGE_BYTES", str(defaults.max_image_bytes))
            ),
            max_artifact_bytes=int(
                os.getenv(
                    "JLCEDA_MAX_ARTIFACT_BYTES", str(defaults.max_artifact_bytes)
                )
            ),
            public_base_url=os.getenv("JLCEDA_PUBLIC_BASE_URL") or None,
            log_level=os.getenv("JLCEDA_LOG_LEVEL", defaults.log_level).upper(),
            access_log=os.getenv("JLCEDA_ACCESS_LOG", "").strip().lower()
            in {"1", "true", "yes", "on"},
            idle_exit_seconds=float(
                os.getenv("JLCEDA_IDLE_EXIT", str(defaults.idle_exit_seconds))
            ),
            lease_ttl_seconds=float(
                os.getenv("JLCEDA_LEASE_TTL", str(defaults.lease_ttl_seconds))
            ),
            lease_renew_seconds=float(
                os.getenv("JLCEDA_LEASE_RENEW", str(defaults.lease_renew_seconds))
            ),
            extension_wait_seconds=float(
                os.getenv(
                    "JLCEDA_EXTENSION_WAIT", str(defaults.extension_wait_seconds)
                )
            ),
            broker_start_timeout_seconds=float(
                os.getenv(
                    "JLCEDA_BROKER_START_TIMEOUT",
                    str(defaults.broker_start_timeout_seconds),
                )
            ),
        )
