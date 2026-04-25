from __future__ import annotations

import re


def connector_id_from_login(value: object) -> str:
    normalized = str(value or "").strip().lower()
    normalized = re.sub(r"[^a-z0-9_.-]+", "-", normalized).strip("-")
    if not normalized:
        raise ValueError("Connector login name is required.")
    return normalized


__all__ = [
    "connector_id_from_login",
]
