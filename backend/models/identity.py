from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


IdentityKind = Literal["core", "facet", "agent"]
IdentityLinkPolicy = Literal["private", "disclosed"]


@dataclass(slots=True)
class Identity:
    id: int
    stable_id: str
    owner_user_id: int
    parent_identity_id: int | None
    kind: IdentityKind
    display_name: str
    description: str
    link_policy: IdentityLinkPolicy
    browser_storage_key: str | None
    metadata_json: dict[str, object]
    disabled: bool
    created_at: str
    updated_at: str


__all__ = ["Identity", "IdentityKind", "IdentityLinkPolicy"]
