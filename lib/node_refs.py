from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NodeRef:
    authority: str
    node_id: str


def backend_authority(host: str, port: int) -> str:
    normalized_host = str(host or "").strip() or "127.0.0.1"
    if normalized_host.startswith("[") and "]" in normalized_host:
        formatted_host = normalized_host
    elif ":" in normalized_host:
        formatted_host = f"[{normalized_host}]"
    else:
        formatted_host = normalized_host
    return f"{formatted_host}:{int(port)}"


def format_node_ref(authority: str, node_id: object) -> str:
    normalized_authority = str(authority or "").strip()
    if not normalized_authority:
        raise ValueError("NodeRef authority is required.")
    local_id = "" if node_id is None else str(node_id).strip()
    if not local_id:
        raise ValueError("NodeRef node_id is required.")
    if local_id.startswith("/"):
        local_id = local_id[1:]
    return f"{normalized_authority}/{local_id}"


def parse_node_ref(value: object, *, default_authority: str = "") -> NodeRef:
    text = "" if value is None else str(value).strip()
    if not text:
        raise ValueError("NodeRef is required.")
    if text.startswith("/"):
        local_id = text[1:].strip()
        if not local_id:
            raise ValueError("Local NodeRef must include a node id after '/'.")
        return NodeRef(authority=str(default_authority or "").strip(), node_id=local_id)
    if "/" not in text:
        return NodeRef(authority=str(default_authority or "").strip(), node_id=text)
    authority, local_id = text.split("/", 1)
    authority = authority.strip()
    local_id = local_id.strip()
    if not authority:
        authority = str(default_authority or "").strip()
    if not local_id:
        raise ValueError("NodeRef must include a node id after the authority.")
    _validate_authority(authority)
    return NodeRef(authority=authority, node_id=local_id)


def node_ref_local_id(value: object) -> str:
    return parse_node_ref(value).node_id


def local_sql_node_id(value: object, *, expected_authority: str = "") -> int:
    ref = parse_node_ref(value, default_authority=expected_authority)
    if expected_authority and ref.authority and ref.authority != expected_authority:
        raise ValueError(
            f"NodeRef '{value}' belongs to backend '{ref.authority}', not '{expected_authority}'."
        )
    try:
        return int(ref.node_id)
    except ValueError as exc:
        raise ValueError(f"Local SQL node id must be an integer, got '{ref.node_id}'.") from exc


def maybe_local_sql_node_id(value: object, *, expected_authority: str = "") -> int | None:
    if value is None or value == "":
        return None
    return local_sql_node_id(value, expected_authority=expected_authority)


def qualify_node_id(value: object, *, authority: str | None) -> object:
    if value is None or authority is None:
        return value
    text = str(value).strip()
    if not text:
        return value
    if _looks_absolute_node_ref(text):
        return text
    return format_node_ref(authority, text)


def qualify_optional_node_id(value: object, *, authority: str | None) -> object | None:
    if value is None:
        return None
    return qualify_node_id(value, authority=authority)


def _validate_authority(authority: str) -> None:
    if not authority:
        return
    if authority.startswith("["):
        end = authority.find("]")
        if end <= 0 or len(authority) <= end + 2 or authority[end + 1] != ":":
            raise ValueError(f"Invalid bracketed NodeRef authority: {authority}")
        _validate_port(authority[end + 2 :], authority=authority)
        return
    if authority.count(":") != 1:
        raise ValueError(f"NodeRef authority must include a port: {authority}")
    host, port = authority.rsplit(":", 1)
    if not host:
        raise ValueError(f"NodeRef authority must include a host: {authority}")
    _validate_port(port, authority=authority)


def _validate_port(value: str, *, authority: str) -> None:
    try:
        port = int(value)
    except ValueError as exc:
        raise ValueError(f"NodeRef authority must include a numeric port: {authority}") from exc
    if port < 0 or port > 65535:
        raise ValueError(f"NodeRef authority port is out of range: {authority}")


def _looks_absolute_node_ref(value: str) -> bool:
    if value.startswith("/") or "/" not in value:
        return False
    authority, _local_id = value.split("/", 1)
    try:
        _validate_authority(authority)
    except ValueError:
        return False
    return True


__all__ = [
    "NodeRef",
    "backend_authority",
    "format_node_ref",
    "local_sql_node_id",
    "maybe_local_sql_node_id",
    "node_ref_local_id",
    "parse_node_ref",
    "qualify_node_id",
    "qualify_optional_node_id",
]
