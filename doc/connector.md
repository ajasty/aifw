# Connector Guide

This guide describes remote connectors: external processes, services, or
embedded devices that dial in to the main AIFW backend.

## Backend Protocol Version

Connectors use the same backend protocol version as UI clients, executors, and
agent connectors. There is no separate connector-only protocol version.

- Current protocol version: `12`
- Canonical constant:
  [`WORKSPACE_PROTOCOL_VERSION`](/home/bill/src/aifw/lib/workspace_protocol/version.py)
- Protocol field: `protocol_version`
- WebSocket query/header: `protocol_version=12` or
  `X-Workspace-Protocol-Version: 12`

HTTP connectors open a backend session with the shared version:

```json
{"protocol_version": 12}
```

Authenticated connectors also include the shared version in `auth.login`:

```json
{
  "protocol_version": 12,
  "login_name": "lab-device",
  "password": "secret"
}
```

The connector RPCs below (`connector.register`, `connector.heartbeat`,
`connector.unregister`, and `connector.reply`) are part of backend protocol
version `12`. If any connector request, response, or event shape changes, bump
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
- It receives backend events and replies through backend RPCs.

A general remote connector should use the same basic direction, but expose
workspace nodes and interface/file operations instead of hosted agent workers.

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
      "local_alias": null
    }
  ]
}
```

`project_id` can be a synthetic value for connector replies. The backend will
map connector entries into the visible local tree for the current session.

## File Nodes

Use `file` nodes for textual status or preview surfaces.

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
  "read_only": true
}
```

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
