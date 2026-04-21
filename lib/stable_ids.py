from __future__ import annotations

import base64
import secrets


def generate_stable_id(prefix: str) -> str:
    clean_prefix = str(prefix or "").strip().rstrip("_")
    if not clean_prefix:
        raise ValueError("Stable ID prefix is required.")
    token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    return f"{clean_prefix}_{token}"


__all__ = ["generate_stable_id"]
