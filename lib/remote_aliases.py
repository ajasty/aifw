from __future__ import annotations

from typing import Any

from lib.workspace_protocol.entities import RemoteAlias


REMOTE_ALIAS_METADATA_KEY = "remote_alias"


def normalize_remote_alias(
    value: object,
    *,
    mount_node_id: int | None = None,
    mount_stable_id: str = "",
    strict: bool = False,
) -> RemoteAlias | None:
    if not isinstance(value, dict):
        if strict:
            raise ValueError("Remote alias payload must be an object.")
        return None

    host = str(value.get("host") or "").strip()
    if not host:
        if strict:
            raise ValueError("Remote alias host is required.")
        return None

    try:
        port = int(value.get("port"))
    except (TypeError, ValueError):
        if strict:
            raise ValueError("Remote alias port must be an integer.") from None
        return None
    if port < 1 or port > 65535:
        if strict:
            raise ValueError("Remote alias port must be between 1 and 65535.")
        return None

    path = normalize_remote_path(value.get("path"))
    label = str(value.get("label") or "").strip()
    return RemoteAlias(
        host=host,
        port=port,
        path=path,
        label=label,
        mount_node_id=mount_node_id,
        mount_stable_id=mount_stable_id,
    )


def normalize_remote_path(value: object) -> str:
    path = str(value or "/").strip() or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    return path


def remote_alias_metadata(host: str, port: int, path: str = "/", label: str = "") -> dict[str, Any]:
    alias = normalize_remote_alias(
        {"host": host, "port": port, "path": path, "label": label},
        strict=True,
    )
    if alias is None:
        raise ValueError("Remote alias could not be normalized.")
    return {
        "host": alias.host,
        "port": alias.port,
        "path": alias.path,
        "label": alias.label,
    }


__all__ = [
    "REMOTE_ALIAS_METADATA_KEY",
    "normalize_remote_alias",
    "normalize_remote_path",
    "remote_alias_metadata",
]
