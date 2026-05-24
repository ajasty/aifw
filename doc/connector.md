# Connector Guide

This guide describes remote connectors: external processes, services, or
embedded devices that dial in to the main AIFW backend.

## Backend Protocol Version

Connectors use the same backend protocol version as UI clients, executors, and
agent connectors. There is no separate connector-only protocol version.

- Current protocol version: `26`
- Canonical constant:
  [`WORKSPACE_PROTOCOL_VERSION`](/home/bill/src/aifw/lib/workspace_protocol/version.py)
- Protocol field: `protocol_version`
- WebSocket query/header: `protocol_version=26` or
  `X-Workspace-Protocol-Version: 26`

HTTP connectors open a backend session with the shared version:

```json
{"protocol_version": 26}
```

Authenticated connectors also include the shared version in `auth.login`:

```json
{
  "protocol_version": 26,
  "login_name": "lab-device",
  "password": "secret"
}
```

The connector RPCs below (`connector.register`, `connector.heartbeat`,
`connector.unregister`, and `connector.reply`) were introduced in backend
protocol version `16` and remain part of the shared current protocol. If any
connector request, response, or event shape changes, bump
`WORKSPACE_PROTOCOL_VERSION` and update the backend protocol documentation in
the same change.

## Target Model

There are two different integration shapes. Keep the names separate.

`Remote backend`:

- Is a normal AIFW-compatible backend, or close enough to behave like one.
- Is mounted through a local `remote_alias`.
- Exposes a full workspace tree or a subtree.
- Is contacted directly by the UI after the UI resolves the alias.
- Owns access control and state below the mounted backend boundary.

`Remote connector`, or just `connector`:

- Is an external integration process, service, or embedded device.
- Dials in to the main backend.
- Authenticates and registers nodes/capabilities.
- Receives routed backend requests over the existing connector session.
- Replies with structured JSON payloads.

In short:

```text
Remote backend:
UI -> remote backend

Connector:
connector -> main backend
UI -> main backend -> connector over the registered session
```

`remote_alias` is for remote backends. `connector` is for dial-in
integrations. Do not use `remote_alias` for an embedded device connector unless
that device is intentionally acting as a directly reachable backend.

## Existing Dial-In Pattern

`executors/agent_connector.py` already follows the dial-in side of this model
for externally hosted agents:

- It opens a client session to the main backend.
- It authenticates with a backend login.
- It calls `agent_connector.register`.
- It keeps the registration fresh with `agent_connector.heartbeat`.
- For hosted role-agent workers, each connector heartbeat includes the currently
  live `agent_login_names` roster. The backend refreshes only those role-agent
  registrations; omitted agents age out after `agents.registration_timeout_seconds`
  in `backend.yaml`. The heartbeat cadence is set with
  `connector.heartbeat_interval_seconds` in `agent-connector.yaml`.
- It receives backend events and replies through backend RPCs.

A general remote connector should use the same basic direction, but expose
workspace nodes and interface/file operations instead of hosted agent workers.

## Role-Agent Connector Handoff

Hosted role-agent workers receive normal room traffic through `chat.message`
events only for conversations they are subscribed to or explicitly attending
with `agent_conversation_membership.can_hear = true`. Workspace visibility is
not enough to make a role-agent worker hear a room.

Accepted response requests arrive as direct `agent.response_requested` events.
Those events include:

- `response_request`: the accepted request to answer.
- `agent_speaking`: the current room speaking/squelch state.
- `backend_tools`: backend-advertised tools available for that turn.

The primary cross-conversation handoff tool for role agents is `agent.address`:

```json
{
  "conversation_id": 73,
  "target_conversation": "Thinking room",
  "target_agent": "@all",
  "task": "Give one focused diagnostic suggestion.",
  "timeout_seconds": 60
}
```

`target_agent = "@all"` is scoped to the destination conversation. The backend
posts a visible agent-authored message in that room, selects registered
role-agent attendees with `can_hear`, excludes the requester, creates one
accepted response request per selected attendee, and returns the first replies
or timeout records to the calling agent as tool output.

Responder request ids for these handoffs start with `agentaddr_`. A responder
must treat the request as addressed to itself and answer in the destination
room with `agent.response.submit`; it should not call `agent.address` to route
its answer back. The backend omits `agent.address` from `backend_tools` for
these reply turns to avoid handoff loops.

Role-agent turns may also receive identity-management tools. In protocol 22,
`identity.alter` is routed directly back to the backend RPC surface so an agent
can alter non-name aspects of an identity it has rights to manage, including
exposure handles and private credentials. Human-session backend agents may also
receive `identity.create`; role-agent accounts do not get facets yet.

Private `!@<name> <message>` commands to a present role-agent also arrive as
`agent.response_requested`, with
`response_request.host_payload_json.kind = "private_agent_command"`. Connector
workers should treat these as direct private instructions, not public room
turns. The current implementation builds the response prompt without transcript
messages for these requests, then submits the answer through
`agent.response.submit`; the backend returns it to the requester as a transient
`chat.private_response` instead of appending a public message.

Role-agent connectors may stream diagnostic thinking back with
`agent.response.thinking`. They should send tool call/result traces through
`agent.response.tool`. The backend persists both as `role = "tool"` messages
linked to the response request, with `content_structured_json.kind` set to
`thinking_feedback` or `agent_response_tool_trace`, and includes the serialized
tool message in the `conversation.changed` event so UIs can update directly.
Connectors may also send transient status phases with `agent.response.status`;
the backend relays those as `chat.progress` updates so UIs can show
thinking/tool/finalizing/idle state without adding transcript messages.

For unsolicited room turns, connectors should call `agent.raise_hand` whenever
the agent wants to speak. The connector should include its estimated `score` and
the current room `squelch`; below-threshold hands are moderated instead of being
discarded.

## Connector Responsibilities

A connector owns its external system and presents a bounded workspace surface to
the backend.

For an embedded IoT device, the connector should usually expose:

- `category` nodes for containers.
- `file` nodes for text previews or generated status snapshots.
- `interface` nodes for live forms, panels, and controls.

All structured connector data should be JSON:

- Node metadata is JSON.
- Interface descriptors are JSON.
- Live interface state is JSON.
- Field changes and action results are JSON.

The connector remains authoritative for live device state. The backend routes
requests and stores enough registration information to make the connector
visible, but it should not persist fast-changing form values in local tree
metadata.

## Expected Connector RPC Shape

The general connector RPC surface is versioned with the shared backend protocol:

- `connector.register`: register the connector, display name, root nodes, and
  supported methods.
- `connector.heartbeat`: refresh liveness and optionally update root node
  metadata.
- `connector.unregister`: remove the live registration.
- `connector.reply`: answer a backend-routed request.

### Mount Identity

The connector announces where it wants to appear, and the backend decides
whether that is allowed. The stable mount identity is still derived from the
authenticated connector login:

```text
login_name: lab-device
mount_node_id: connector:lab-device
```

The connector can provide a full backend workspace path with `mount_path`.
The final path segment becomes the visible mount title; the parent path must
already exist, must be local to the backend, and the authenticated connector
user must have `write` permission there.

```json
{
  "method": "connector.register",
  "params": {
    "name": "Lab Device",
    "mount_path": "Devices/Lab Device",
    "root_child_count": 3,
    "supported_methods": ["workspace.list", "workspace.read_interface"]
  }
}
```

Connectors may also provide an explicit parent plus title:

```json
{
  "method": "connector.register",
  "params": {
    "name": "Lab Device",
    "mount_parent_path": "Devices",
    "mount_title": "Lab Device"
  }
}
```

`mount_parent_node_id` or `mount_parent_id` may be used instead of
`mount_parent_path`. If no mount path or parent is provided, the backend falls
back to a live root-level mount using `mount_title` or `name`.

The backend returns the actual mount ID:

```json
{
  "client_id": "connector-client-id",
  "connector": {
    "login_name": "lab-device",
    "mount_node_id": "connector:lab-device",
    "mount_parent_id": 42,
    "mount_title": "Lab Device",
    "mount_path": "Devices/Lab Device"
  }
}
```

UI-visible connector child IDs are formed under that mount:

```text
connector:lab-device/config/network
```

Inside routed `connector.request` events, the backend strips the mount prefix,
so the connector sees only its own local node IDs such as `config/network`.

`mount_path` is a backend workspace path, not a connector-local node path.
Connector-local paths remain inside `workspace.list`, `workspace.read_file`,
`workspace.read_interface`, and similar routed requests.

The admin bot does not need to store a connector-specific mount setting for this
flow. It can create or update a `role=connector` backend login and grant that
login `read,write` on the existing category where the connector is allowed to
mount. The connector then announces its desired `mount_path` during
`connector.register`.

### Directory Connector Legacy Note

Older examples such as `connectors/directory_connector.py` listen on their own
HTTP/WebSocket port and expose backend-compatible workspace methods. In the
distinction used here, that makes them remote-backend-style servers rather than
dial-in connectors.

For example:

```python
Project(
    name=f"directory:{self.root.name or self.root}",
    description=str(self.root),
    ...
)
```

Those fields describe the remote backend's own project. They do not tell the
main backend where to mount the directory. The main backend mount point is
created separately with a local `remote_alias`, for example by calling
`workspace.create_remote_alias` with a local `parent`, visible `title`, remote
`host`, remote `port`, and `remote_node_id`.

In other words:

```text
directory_connector.py:
main backend has remote_alias "Files" -> 127.0.0.1:9100 /

dial-in connector:
connector logs in -> connector.register with mount_path -> backend creates
authorized live mount connector:<login-name>
```

Backend-to-connector requests should be delivered over the connector's existing
session as events, for example:

```json
{
  "type": "event",
  "event": "connector.request",
  "data": {
    "request_id": "req-123",
    "method": "workspace.read_interface",
    "params": {
      "node_id": "network"
    }
  }
}
```

The connector replies through the backend:

```json
{
  "method": "connector.reply",
  "params": {
    "request_id": "req-123",
    "ok": true,
    "result": {
      "node_id": "network",
      "descriptor_json": {
        "fields": [
          {"id": "ssid", "widget": "text", "label": "SSID"},
          {"id": "dhcp", "widget": "checkbox", "label": "Use DHCP"}
        ],
        "actions": [
          {"id": "apply", "label": "Apply", "style": "primary"}
        ]
      },
      "state_json": {
        "values": {"ssid": "lab-ap", "dhcp": true}
      },
      "state_token": "s1"
    }
  }
}
```

Errors use the same reply path:

```json
{
  "method": "connector.reply",
  "params": {
    "request_id": "req-123",
    "ok": false,
    "error": "Device is busy"
  }
}
```

## Node Shape

Connector nodes should separate stable identity from display text.

Use:

- `node_id`: stable machine identity used in later requests.
- `title`: short user-facing label.
- `path`: human breadcrumb or display path.
- `node_type`: one of `category`, `file`, or `interface` for most connectors.
- `is_container`: true for expandable nodes.
- `child_count`: direct child count when cheap to compute.
- `metadata_json`: optional hints, not core identity.

For text file nodes, connectors should include file context hints in
`metadata_json` when they know them. The current UI recognizes
`context_type`, `mime_type`, `language`, `is_text`, and `text_encoding`.
Use source-oriented context values such as `source.python`, data values such as
`data.json`, or text values such as `text.markdown` and `text.plain`.

Good embedded-device examples:

- `node_id = "sensors"`
- `title = "Sensors"`
- `path = "Sensors"`

- `node_id = "sensors/temp"`
- `title = "Temperature"`
- `path = "Sensors / Temperature"`

- `node_id = "config/network"`
- `title = "Network"`
- `path = "Config / Network"`

Avoid using display labels as identity if those labels may change.

## Browse Requests

The backend should ask the connector for children when the UI expands a
connector category.

Typical request:

```json
{
  "method": "workspace.list",
  "params": {
    "node_id": "config"
  }
}
```

Typical result:

```json
{
  "requested_path": "config",
  "resolved_path": "Config",
  "current_node_id": "config",
  "current_node_type": "category",
  "entries": [
    {
      "node_id": "config/network",
      "project_id": 1,
      "node_type": "interface",
      "title": "Network",
      "path": "Config / Network",
      "is_container": false,
      "child_count": 0,
      "conversation_id": null,
      "remote_alias": null,
      "local_alias": null,
      "metadata_json": {
        "context_type": "source.python",
        "mime_type": "text/x-python",
        "language": "python",
        "is_text": true,
        "text_encoding": "utf-8"
      }
    }
  ]
}
```

`project_id` can be a synthetic value for connector replies. The backend will
map connector entries into the visible local tree for the current session.

## File Nodes

Use `file` nodes for textual status or preview surfaces. Set `read_only` to
`false` only when the connector supports `workspace.write_file` for that node.

Request:

```json
{
  "method": "workspace.read_file",
  "params": {
    "node_id": "sensors/temp",
    "max_bytes": 4096
  }
}
```

Result:

```json
{
  "node_id": "sensors/temp",
  "path": "Sensors / Temperature",
  "content": "24.8 C\nsample_age_ms=120\n",
  "truncated": false,
  "read_only": true,
  "context_type": "text.plain",
  "mime_type": "text/plain",
  "language": "text",
  "metadata_json": {
    "context_type": "text.plain",
    "mime_type": "text/plain",
    "language": "text",
    "is_text": true,
    "text_encoding": "utf-8"
  }
}
```

Writable file update:

```json
{
  "method": "workspace.write_file",
  "params": {
    "node_id": "scripts/main.py",
    "content": "print('saved')\n",
    "max_bytes": 4096
  }
}
```

The result should mirror `workspace.read_file` and include `"written": true`.

## Interface Nodes

Use `interface` nodes for live controls. The connector provides the interface
descriptor and the current state.

Initial read:

```json
{
  "method": "workspace.read_interface",
  "params": {
    "node_id": "config/network"
  }
}
```

Result:

```json
{
  "node_id": "config/network",
  "title": "Network",
  "path": "Config / Network",
  "descriptor_json": {
    "fields": [
      {
        "id": "ssid",
        "widget": "text",
        "label": "SSID",
        "bind": "network.ssid",
        "update_mode": "debounced"
      },
      {
        "id": "dhcp",
        "widget": "checkbox",
        "label": "Use DHCP",
        "bind": "network.dhcp"
      }
    ],
    "actions": [
      {"id": "apply", "label": "Apply", "style": "primary"}
    ]
  },
  "state_json": {
    "values": {
      "network": {
        "ssid": "lab-ap",
        "dhcp": true
      }
    }
  },
  "state_token": "s1",
  "read_only": false
}
```

Incremental update from connector:

```json
{
  "node_id": "config/network",
  "changes": [
    {"field_id": "ssid", "value": "lab-ap-2"}
  ],
  "state_token": "s2"
}
```

Changed fields from UI, routed through the backend:

```json
{
  "method": "workspace.update_interface",
  "params": {
    "node_id": "config/network",
    "base_state_token": "s2",
    "client_mutation_id": "interface-7",
    "changes": [
      {"field_id": "ssid", "value": "lab-ap-3"}
    ]
  }
}
```

Action invocation:

```json
{
  "method": "workspace.invoke_interface_action",
  "params": {
    "node_id": "config/network",
    "action_id": "apply",
    "arguments_json": {},
    "base_state_token": "s3"
  }
}
```

## Interface File Upload Fields

Interfaces can expose a single-file upload control with `widget: "file"`. The
file itself is uploaded through dedicated JSON RPCs; normal field changes should
only carry metadata or completed upload state.

Current backend limits: `67108864` bytes per file, `65536` default chunk bytes,
and `262144` maximum decoded chunk bytes. A field can use `max_bytes` to set a
lower UI-visible limit.

Descriptor example:

```json
{
  "id": "firmware",
  "widget": "file",
  "label": "Firmware image",
  "bind": "uploads.firmware",
  "accept": [".bin"],
  "max_bytes": 10485760,
  "chunk_size": 65536
}
```

The bound state remains nested JSON:

```json
{
  "values": {
    "uploads": {
      "firmware": {
        "filename": "firmware.bin",
        "size_bytes": 524288,
        "status": "stored"
      }
    }
  }
}
```

Upload sequence routed by the backend:

1. `workspace.begin_interface_upload`
2. `workspace.upload_interface_file_chunk`
3. `workspace.finish_interface_upload`
4. `workspace.cancel_interface_upload` on best-effort failure/cancel paths

Begin request delivered to the connector:

```json
{
  "method": "workspace.begin_interface_upload",
  "params": {
    "node_id": "config/network",
    "field_id": "firmware",
    "filename": "firmware.bin",
    "size_bytes": 524288,
    "content_type": "application/octet-stream",
    "requested_chunk_size": 65536,
    "base_state_token": "s4",
    "client_upload_id": "interface-upload-8",
    "last_modified_ms": 1777046400000
  }
}
```

Begin result:

```json
{
  "upload_id": "upload-123",
  "accepted": true,
  "chunk_size": 65536,
  "throttle_ms": 0
}
```

The connector can refuse by replying `ok: false`, or by returning
`{"accepted": false, "error": "Device is busy"}`.

Chunk request:

```json
{
  "method": "workspace.upload_interface_file_chunk",
  "params": {
    "node_id": "config/network",
    "field_id": "firmware",
    "upload_id": "upload-123",
    "offset": 0,
    "sequence": 0,
    "data_base64": "AAECAwQF...",
    "chunk_byte_length": 65536
  }
}
```

Chunk result:

```json
{
  "upload_id": "upload-123",
  "accepted": true,
  "bytes_received": 65536,
  "chunk_size": 65536,
  "throttle_ms": 25
}
```

`chunk_size` and `throttle_ms` apply to the next chunk. The backend validates
base64 and enforces its own maximum chunk size before forwarding chunks.

Finish request:

```json
{
  "method": "workspace.finish_interface_upload",
  "params": {
    "node_id": "config/network",
    "field_id": "firmware",
    "upload_id": "upload-123",
    "total_bytes": 524288,
    "base_state_token": "s4"
  }
}
```

Finish results can include normal interface `changes`, `state_json`, and
`state_token` fields.

## Remote Backend Contrast

A remote backend is not a connector. It exposes backend-compatible HTTP or
WebSocket endpoints and is mounted with `remote_alias`.

For a remote backend:

- The UI resolves the alias.
- The UI opens a session to the remote backend.
- The remote backend serves its own tree or subtree directly.

For a connector:

- The connector opens a session to the main backend.
- The connector registers nodes/capabilities.
- The UI stays connected to the main backend.
- The backend routes connector requests over the registered connector session.
