from __future__ import annotations

from typing import Any

from lib.workspace_protocol.entities import LocalAlias


LOCAL_ALIAS_METADATA_KEY = "local_alias"


def normalize_local_alias(
    value: object,
    *,
    mount_node_id: int | None = None,
    mount_stable_id: str = "",
    strict: bool = False,
) -> LocalAlias | None:
    if not isinstance(value, dict):
        if strict:
            raise ValueError("Local alias payload must be an object.")
        return None
    try:
        target_node_id = int(value.get("target_node_id"))
    except (TypeError, ValueError):
        if strict:
            raise ValueError("Local alias target_node_id must be an integer.") from None
        return None
    if target_node_id <= 0:
        if strict:
            raise ValueError("Local alias target_node_id must be positive.")
        return None
    return LocalAlias(
        target_node_id=target_node_id,
        target_stable_id=str(value.get("target_stable_id") or "").strip(),
        label=str(value.get("label") or "").strip(),
        mount_node_id=mount_node_id,
        mount_stable_id=mount_stable_id,
    )


def local_alias_metadata(target_node_id: int, target_stable_id: str = "", label: str = "") -> dict[str, Any]:
    alias = normalize_local_alias(
        {
            "target_node_id": target_node_id,
            "target_stable_id": target_stable_id,
            "label": label,
        },
        strict=True,
    )
    if alias is None:
        raise ValueError("Local alias could not be normalized.")
    return {
        "target_node_id": alias.target_node_id,
        "target_stable_id": alias.target_stable_id,
        "label": alias.label,
    }


__all__ = [
    "LOCAL_ALIAS_METADATA_KEY",
    "local_alias_metadata",
    "normalize_local_alias",
]
