from __future__ import annotations

WORKSPACE_PROTOCOL_VERSION = 27
PROTOCOL_VERSION_FIELD = "protocol_version"
PROTOCOL_VERSION_HEADER = "X-Workspace-Protocol-Version"


def protocol_version_payload() -> dict[str, int]:
    return {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION}


__all__ = [
    "PROTOCOL_VERSION_FIELD",
    "PROTOCOL_VERSION_HEADER",
    "WORKSPACE_PROTOCOL_VERSION",
    "protocol_version_payload",
]
