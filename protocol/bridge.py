"""Wire format between stdio bridges and the standalone broker's ``/bridge`` API."""

from __future__ import annotations

from typing import Any

from broker.router import (
    BrokerError,
    CapabilityUnavailableError,
    ExtensionRpcError,
    ProjectOfflineError,
)

# Bumped when the /bridge endpoints change incompatibly. A bridge refuses to
# use a broker that reports a different version (for example an old main.py).
BRIDGE_API_VERSION = 1


class RemoteBrokerError(BrokerError):
    """A broker-side error without a dedicated local class (e.g. timeouts)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def encode_error(error: BrokerError) -> dict[str, Any]:
    if isinstance(error, ProjectOfflineError):
        kind = "project_offline"
    elif isinstance(error, CapabilityUnavailableError):
        kind = "capability_unavailable"
    elif isinstance(error, ExtensionRpcError):
        kind = "extension_rpc"
    else:
        kind = "broker"
    return {
        "kind": kind,
        "code": error.code,
        "message": str(error),
        "data": getattr(error, "data", None),
    }


def decode_error(payload: Any) -> BrokerError:
    if not isinstance(payload, dict):
        return RemoteBrokerError("BROKER_ERROR", f"malformed broker error: {payload!r}")
    kind = payload.get("kind")
    code = str(payload.get("code") or "BROKER_ERROR")
    message = str(payload.get("message") or "broker request failed")
    if kind == "project_offline":
        return ProjectOfflineError(message)
    if kind == "capability_unavailable":
        return CapabilityUnavailableError(message)
    if kind == "extension_rpc":
        return ExtensionRpcError(code, message, payload.get("data"))
    return RemoteBrokerError(code, message)
