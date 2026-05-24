# OpenAI Workspace Client Backend Protocol

This document describes the HTTP and WebSocket protocol exposed by the backend server in
[`backend/json_server.py`](/home/bill/src/aifw/backend/json_server.py).
It is written so another Codex instance can build a separate client against the
existing backend, for example Android, iOS, web, or another desktop UI.

This is the implementation contract as it exists today, not a speculative API
design.

## Purpose

The backend is the shared source of truth for:

- workspace tree
- the hidden `top` project that backs workspace-wide defaults
- root categories
- categories
- conversations
- global agents
- per-conversation agent instances
- per-user conversation subscriptions
- messages
- hidden conversation summaries
- remote tool requests for executor clients
- shared backend settings
- backend-managed agent consultation
- backend-managed cross-conversation agent handoff
- LLM request execution through OpenAI, Ollama, vLLM, or an external provider

The database also contains schema-only access-group groundwork for future
multi-user rights. That groundwork is not enforced by the backend yet and is not
currently a complete client-visible API.

The intended deployment model is:

- one long-running backend instance
- multiple clients connected to that backend
- one shared database behind the backend, usually SQLite and optionally MySQL

Clients should treat the backend, not their own local UI cache, as canonical.

## Workspace Tree Compatibility

The visible workspace is now modeled as root categories, child categories, and
conversations. For compatibility, the database and protocol still expose a
`Project` shape and legacy-named methods such as `workspace.create_project`.
Clients should treat the single hidden project named `top` as the workspace
root, not as a visible tree item.

`workspace.create_category` with `parent`, `parent_node_id`, or
`selected_node_id` set to `0` creates a root category under `top`. The
legacy-named `workspace.create_project` method remains as a compatibility shim.
Workspace-wide defaults, historically called global defaults in parts of the
protocol, are stored on the hidden `top` project and then inherited through
categories and conversations.

Remote backends are peer workspace backends that speak the same tree protocol.
A local `remote_alias` node is a local graft point to a remote backend; local
permissions control visibility and write routing for the graft point, and the
remote backend controls access below it. The target model is that UI clients
resolve the alias and connect to the remote backend directly.

Connectors are the reverse direction: an external process, service, or embedded
device dials in to the main backend, registers nodes/capabilities, receives
backend-routed requests over that session, and replies with JSON.

Executor-advertised tools are conversation-scoped and automatic. Known executor
tools are exposed whenever at least one matching executor is currently
registered for that conversation and advertises support for them via
`supported_tools`.

Currently auto-exposed executor tools use GPT-style snake_case names:

- `read_text_file`
- `write_file`
- `create_directory`
- `move_file`
- `apply_patch`
- `list_files`
- `find_files`
- `classify_file`
- `stat_file`
- `search_text`
- `run_git`
- `run_build`
- `read_document`
- `check_email_connection`
- `list_mailboxes`
- `list_email_messages`
- `read_email_message`
- `read_email_attachment`
- `delete_email_messages`
- `copy_email_messages`
- `move_email_messages`
- `send_email`
- `create_mailbox`
- `rename_mailbox`
- `delete_mailbox`
- `get_browser_url`
- `set_browser_url`
- `lookup_memory`
- `write_memory`
- `repo_map`
- `symbol_lookup`
- `search_code_lexical`
- `expand_neighbors`
- `memory_lookup`
- `read_span`
- `read_file`
- `write_memory_note`
- `get_file_hash`
- `reindex_file`
- `reindex_repo`
- `exec_command` when an unsafe executor advertises it

`run_git` and `run_build` are only exposed when a connected file executor was
started with the matching `--enable` capability.

## Transport

Two wire transports are available on the same backend port:

- HTTP JSON with session-based long-poll events
- WebSocket at `/ws`

Shared basics:

- Encoding: UTF-8 JSON
- Current protocol version: `27`
- Default bind: `127.0.0.1:8765`
- Request/response correlation: client-generated `id`
- The request, response, and event JSON envelopes are the same on both
  transports
- Clients must send `protocol_version` during session/login handshakes. The
  backend rejects missing or mismatched versions instead of accepting a stale
  client.

HTTP endpoints:

- Session open: `POST /session/open`
- RPC endpoint: `POST /rpc`
- Event endpoint: `GET /events?client_id=...&timeout=...`
- Session close: `POST /session/close`
- Health endpoint: `GET /healthz`

WebSocket endpoint:

- `ws://127.0.0.1:8765/ws?protocol_version=27`
- after the initial `server.ready` event, send request envelopes as text frames
- responses and async events are returned as text frames

The backend can now run against either:

- `openai`
- `ollama`
- `external`
- `llm_run`
- `vllm`
- `claude`

Provider selection is done at backend startup, not per request.

The protocol is browser-friendly now because it is plain HTTP. The backend now
has application-level login state and roles, but it still does not provide
built-in transport security or TLS. It is intended for localhost or another
trusted network boundary. If exposing it to a phone or remote machine, use a
secure tunnel or VPN rather than opening it publicly.

## Connection Model

HTTP mode opens a client session first:

`POST /session/open`

Request:

```json
{"protocol_version":27}
```

Successful result:

```json
{"ok":true,"result":{"client_id":"<server-generated-id>","protocol_version":27}}
```

After session creation, the first event returned from `/events` is:

```json
{
  "type": "event",
  "event": "server.ready",
  "data": {
    "client_id": "<server-generated-id>",
    "protocol_version": 27,
    "authenticated": false,
    "guest": false,
    "auth_required": true,
    "no_auth": false,
    "sqlite_allow_all_logins": false,
    "user_id": null,
    "login_name": "",
    "display_name": "",
    "user_role": "",
    "user": null
  }
}
```

The client must include `X-Workspace-Client-ID: <client-id>` on `POST /rpc`
calls. The same `client_id` is also used when polling `GET /events`.
Clients should close the session with `POST /session/close` when they are done,
although the backend will also reap idle sessions automatically.

WebSocket mode does not require a separate `session.open` request. Connecting to
`/ws?protocol_version=27` implicitly creates a client session, and the first text
frame sent by the server is still:

```json
{"type":"event","event":"server.ready","data":{"client_id":"<server-generated-id>","protocol_version":27}}
```

Important behavior:

- HTTP RPC responses are returned directly from `/rpc`
- HTTP async events are delivered separately via `/events`
- WebSocket responses and async events share the same persistent connection
- a client may have multiple RPC requests in flight
- if a client disconnects during a chat response, the backend should continue the
  OpenAI request and persist the final result anyway

That last point is deliberate. Reconnecting clients should fetch fresh snapshots
instead of assuming they missed the only copy of the result.

## Protocol Versioning

The canonical version lives in
[`lib/workspace_protocol/version.py`](/home/bill/src/aifw/lib/workspace_protocol/version.py)
as `WORKSPACE_PROTOCOL_VERSION`.

Version rules:

- increment `WORKSPACE_PROTOCOL_VERSION` by exactly one whenever a client-visible
  request, response, event, login, or session contract changes
- update this document in the same change
- update all in-repo clients and executors in the same change
- stale clients fail at `POST /session/open`, WebSocket connect, `auth.status`,
  or `auth.login` with a protocol mismatch error
- DB-only schema additions that are not returned through RPC do not require a
  protocol bump; the current access-group schema is in this category until the
  models, serializers, and methods expose it

The backend returns `protocol_version` in `GET /healthz`, `POST /session/open`,
`server.ready`, `auth.status`, and `auth.login` so clients can display useful
diagnostics.

## Connector Protocol

Dial-in workspace connectors use the same transports, envelopes, authentication
flow, and `WORKSPACE_PROTOCOL_VERSION` as normal backend clients. There is no
separate connector-only protocol version.

Current connector protocol version: `27`

Connector startup flow:

1. Open a session with `{"protocol_version": 27}` or connect to
   `/ws?protocol_version=27`.
2. Authenticate with `auth.login`, also carrying `"protocol_version": 27`.
3. Register the connector with `connector.register`.
4. Receive backend-routed `connector.request` events on the same session.
5. Answer each routed request with `connector.reply`.

Connector-visible request, response, or event shape changes require the same
version bump as UI-visible backend changes: increment
`WORKSPACE_PROTOCOL_VERSION`, update this document, and update in-repo connector
clients in the same change.

## Message Envelopes

### Client request

Sent as the JSON body of `POST /rpc` in HTTP mode, or as a text frame in
WebSocket mode.

```json
{
  "id": "req-123",
  "method": "workspace.load",
  "params": {}
}
```

Rules:

- `id` should be unique per request
- `method` is a string
- `params` must be a JSON object

### Successful response

```json
{
  "type": "response",
  "id": "req-123",
  "ok": true,
  "result": {
    "...": "..."
  }
}
```

### Failed response

```json
{
  "type": "response",
  "id": "req-123",
  "ok": false,
  "error": {
    "message": "Human-readable error text"
  }
}
```

### Event

```json
{
  "type": "event",
  "event": "workspace.changed",
  "data": {
    "...": "..."
  }
}
```

## Synchronization Model

With one shared backend instance:

- all connected clients receive the same `settings.changed`
- clients receive `workspace.changed` and `conversation.changed` only when the
  target is visible to the session at delivery time
- persisted conversation subscriptions are tracked per user; subscribed
  conversations surface unread update state in `workspace.load` and may add
  `subscription_update_available` plus `subscription` to delivered conversation
  update events
- clients receive `workspace.visibility_changed` only when their visible tree may
  have changed because of a permission, role, or user-state update
- all connected clients receive shared `tool.*` state events like `tool.claimed`
  and `tool.completed`
- only registered executor clients receive targeted `tool.requested` events for
  conversations they have claimed responsibility for
- only the client that initiated a chat send receives the per-stream `chat.*`
  events directly

This means:

- use `workspace.changed`, `workspace.visibility_changed`, and
  `conversation.changed` to invalidate UI caches
- use `chat.delta` only as a smooth live-update hint for the initiating client
- always reconcile from `conversation.get_snapshot` after important events

Recommended client rule:

- treat events as invalidation hints, not as complete state payloads

The event payloads usually include IDs and a reason, but not a full updated
object graph. Permission-related visibility events are intentionally redacted so
the payload does not reveal a hidden node path or ID.

The backend also exposes cheap state-token methods:

- `workspace.get_state_token`
- `conversation.get_state_token`

These are intended for fallback polling. Clients can compare tokens first and
only request a full snapshot if the token changed.

## Update And Invalidation Schema

Async events fall into two client-facing categories:

- **Update events** identify a visible object that changed. They may include
  IDs such as `project_id`, `node_id`, or `conversation_id`. Clients can use
  those IDs to refresh a specific branch or snapshot, but should still treat the
  event as a hint and reconcile from the backend.
- **Invalidation events** say that a visible cache may no longer be valid, but
  deliberately avoid naming the hidden object that caused the change. Clients
  should reload the relevant snapshot or state token.

Every persisted update or invalidation event may include:

```json
{
  "change_event_id": 42,
  "reason": "conversation_updated"
}
```

`change_event_id` is a monotonic database-local event ID. It is useful for
diagnostics, deduplication, or "last event seen" bookkeeping inside one backend
database. It is not a durable cross-shard identity and clients must not treat it
as globally meaningful.

Workspace update payloads follow this loose shape:

```json
{
  "reason": "conversation_updated",
  "project_id": 1,
  "node_id": 25,
  "conversation_id": 100,
  "scope": "metadata",
  "change_event_id": 42
}
```

Fields are optional because different reasons affect different resources.
Common fields:

- `reason`: short machine-readable cause.
- `project_id`: local project ID when known and visible.
- `node_id`: local tree node ID when known and visible.
- `target_node_id`: alternate node ID field used by some tool/executor paths.
- `conversation_id`: local conversation ID when known and visible.
- `conversation_ids`: list of affected conversation IDs for some broad events.
- `scope`: optional narrower hint such as `metadata`.
- `change_event_id`: local persisted event ID.

Visibility invalidation payloads follow this redacted shape:

```json
{
  "reason": "permission_added",
  "scope": "visibility",
  "requires_workspace_reload": true,
  "requires_auth_refresh": true,
  "change_event_id": 43
}
```

`workspace.visibility_changed` intentionally omits `project_id`, `node_id`,
`conversation_id`, target path, and permission details. A permission grant might
refer to a node the user could not previously see, and a permission revocation
might refer to a node the user can no longer see. The safe client behavior is:

- reload `workspace.load`, or reload the currently mounted branch if the client
  has a branch-level cache
- refresh authentication/session state when `requires_auth_refresh` is present
- preserve a selected/open conversation only if the refreshed workspace still
  contains it

Subscriptions are independent from visibility. A user can only subscribe to a
conversation they can browse, but losing visibility still prevents delivery even
if a stale subscription row exists.

## Core Data Shapes

All dates are string timestamps as stored by the backend.

### `Project`

Compatibility shape for the hidden workspace root. New user-facing roots should
be represented as category `TreeNode` rows under the hidden `top` project.

```json
{
  "id": 1,
  "name": "top",
  "description": "Workspace defaults",
  "default_model": "gpt-5",
  "default_response_profile": "balanced",
  "default_reasoning_effort": null,
  "instruction_text": "Workspace-level instructions",
  "instruction_mode": "inherit",
  "default_temperature": 0.2,
  "inherit_by_default": true,
  "archived": false,
  "created_at": "2026-03-29T12:34:56.000Z",
  "updated_at": "2026-03-29T12:34:56.000Z"
}
```

Project `instruction_mode` uses the same values as category settings:
`inherit`, `override`, or `append`. For `top`, it describes workspace default
instruction behavior.

### `TreeNode`

```json
{
  "id": 10,
  "stable_id": "node_s9oP...",
  "project_id": 1,
  "parent_id": 5,
  "node_type": "category",
  "title": "Research",
  "sort_order": 20,
  "remote_alias": null,
  "local_alias": null,
  "subscription": null,
  "hidden": false,
  "metadata_json": {},
  "created_at": "...",
  "updated_at": "..."
}
```

`stable_id` is the durable opaque graph identity for the node. The integer `id`
remains the local database/RPC identifier used by existing methods.

`remote_alias` is `null` for ordinary nodes. When present, the node is a lazy
remote mount and clients should call `workspace.resolve_remote_alias` before
connecting to the remote backend.

`local_alias` is `null` for ordinary nodes. When present, the node is a local
shortcut to another category in the same workspace.

`hidden` is a client-facing boolean derived from `metadata_json["hidden"]`.
Clients should hide hidden nodes and their descendants by default and offer a
local "show hidden" view toggle.

`subscription` is present only for visible conversation nodes when the current
user is subscribed:

```json
{
  "node_id": 10,
  "user_id": null,
  "identity_id": 12,
  "identity": {
    "id": 12,
    "stable_id": "ident_7Jm...",
    "kind": "facet",
    "display_name": "Work Bill",
    "link_policy": "private",
    "disclosed_owner_user_id": null
  },
  "subscribed": true,
  "last_event_id": 42,
  "last_seen_event_id": 39,
  "has_updates": true,
  "created_at": "...",
  "updated_at": "..."
}
```

`identity_id` is the identity selected by the subscribing user. If the client
does not choose one, the backend uses that account's core identity for human
users or agent identity for role=`agent` users. `identity` is a participant-safe
summary of the selected identity; non-disclosing facets do not expose their
owning `user_id`.

`node_type` is one of:

- `project`
- `category`
- `conversation`
- `remote_alias`
- `file`

`remote_alias` nodes are local graft points with `remote_alias` metadata. `file`
nodes are leaves produced by connector backends and may be writable when their
metadata and `workspace.read_file` payloads report `"read_only": false`.
If a connector mount fails, clients should surface the failure on the preview
for the alias node; the Qt client renders error text from `remote_alias_error`,
`last_error`, or `error` in node metadata.

### `RemoteAlias`

```json
{
  "host": "127.0.0.1",
  "port": 8766,
  "path": "/",
  "label": "Research shard",
  "mount_node_id": 25,
  "mount_stable_id": "node_s9oP..."
}
```

### `LocalAlias`

```json
{
  "target_node_id": 10,
  "target_stable_id": "node_s9oP...",
  "label": "Research",
  "mount_node_id": 42,
  "mount_stable_id": "node_H4k..."
}
```

Remote aliases are endpoint hints only. The local backend does not fetch remote
children during `workspace.load` or `workspace.list`; the UI mounts the remote
tree lazily after connecting to `host:port`. For now, the user must already be
authorized on both backend instances.

### `User`

```json
{
  "id": 3,
  "login_name": "builder",
  "display_name": "Builder",
  "role": "executor",
  "disabled": false,
  "created_at": "...",
  "updated_at": "..."
}
```

`role` is one of:

- `admin`
- `agent`
- `agent_connector`
- `connector`
- `executor`
- `guest`
- `user`

Database-only note:

- `users` now also has `access_group_ids_json`, a JSON array reserved for direct
  access-group memberships
- `users.credentials_json` stores private account-level credential objects and
  is not serialized in ordinary user/session payloads
- the normalized schema also has `access_group_users`, so this array is
  currently a denormalized/user-row convenience for the ongoing permissions
  rollout
- the current `User` protocol payload above does not serialize
  `access_group_ids_json` or `credentials_json` yet

### `Identity`

Participant presentation identity for a human user or role-agent account.

```json
{
  "id": 12,
  "stable_id": "ident_7Jm...",
  "kind": "facet",
  "display_name": "Work Bill",
  "description": "",
  "link_policy": "private",
  "disclosed_owner_user_id": null,
  "disabled": false,
  "created_at": "...",
  "updated_at": "...",
  "browser_storage_key": "idstore_8K...",
  "exposures": [
    {
      "handle": "exp_R4...",
      "key": "is_human",
      "disclosure_mode": "verify_only",
      "verification_state": "self_asserted"
    }
  ],
  "credentials": [
    {
      "name": "google",
      "grantor": "Google",
      "payload": {"scope": ["email"]},
      "rights": ["oauth"]
    }
  ]
}
```

`kind` is one of:

- `core`
- `facet`
- `agent`

`link_policy` is one of:

- `private`
- `disclosed`

Core identities are the default presentation identity for human users. Facets
are additional local identities owned by a human account. Role=`agent` users get
one `agent` identity and do not have facets yet.

`disclosed_owner_user_id` is present only when the identity intentionally allows
linkage back to the owning backend user. `browser_storage_key` is returned only
by identity-management calls for the current authenticated user; participant
summaries embedded in messages and subscriptions omit it.

`exposures` is a metadata-backed v0.4 handle list. Current-user management
responses include private exposure values when present. Public identity queries
return only handle/type/mode metadata, not raw values. Full exposure verification
is still a later protocol slice.

`credentials` is a private metadata-backed JSON list for third-party grants
attached to the identity. Management payloads can include credential JSON;
public identity queries return an empty credential list. Each credential has a
stable local `name`, usually derived from the `grantor`, plus an arbitrary
`payload`.

### Access Group Schema Groundwork

The backend database now has these tables for future hierarchical group rights:

- `access_groups`
- `access_group_users`
- `access_group_groups`
- `access_group_rights`

Supported right names in the schema are:

- `visibility`
- `browse`
- `join`
- `write`
- `admin`
- `moderate`
- `ownership`

Projects and tree nodes also have nullable `access_group_id` columns in the DB.
For categories, the category row is the `tree_nodes` row with
`node_type = "category"`.

Current limitation:

- these fields are persistence scaffolding only
- there are no RPC methods to manage groups or rights yet
- `Project` and `TreeNode` protocol payloads do not serialize `access_group_id`
  yet
- the backend does not enforce visibility, browse, join, write, admin,
  moderate, or ownership rights yet

### `WorkspaceBrowseEntry`

Direct child entry returned by `workspace.list`.

```json
{
  "node_id": 25,
  "project_id": 1,
  "node_type": "category",
  "title": "Research",
  "path": "Work / Research",
  "is_container": true,
  "child_count": 3,
  "conversation_id": null,
  "remote_alias": null,
  "local_alias": null
}
```

Notes:

- `is_container` is `true` for `project` and `category`
- `child_count` is the number of direct children for containers
- `conversation_id` is populated only when `node_type` is `conversation`
- `remote_alias` is populated for lazy remote mounts
- `local_alias` is populated for user-created local shortcuts

### `WorkspaceBrowseResult`

```json
{
  "requested_path": "/",
  "resolved_path": "/",
  "current_node_id": null,
  "current_node_type": "root",
  "entries": [WorkspaceBrowseEntry, "..."]
}
```

### `Conversation`

```json
{
  "id": 100,
  "project_id": 1,
  "tree_node_id": 25,
  "title": "New Chat",
  "model_override": null,
  "response_profile_override": null,
  "reasoning_effort_override": null,
  "instruction_override": null,
  "temperature_override": null,
  "inherits_project_defaults": true,
  "allow_remote_file_tools": false,
  "apply_global_agent_instructions": false,
  "disabled_executor_keys": [],
  "auto_compress_enabled": false,
  "auto_compress_threshold_chars": 65536,
  "summary_agent_id": null,
  "remote_conversation_id": "resp_...",
  "created_at": "...",
  "updated_at": "...",
  "archived": false
}
```

Notes:

- `allow_remote_file_tools` is legacy stored state and is no longer used to gate
  executor tool exposure
- `auto_compress_enabled`, `auto_compress_threshold_chars`, and
  `summary_agent_id` configure optional automatic hidden summary refreshes for
  this conversation
- `summary_agent_id = null` means `chat.generate_summary` uses the default
  global agent named `summarizer`
- `remote_conversation_id` is now legacy compatibility state
- normal OpenAI thread continuation is tracked per `AgentInstance` via
  `openai_response_id`

### `Agent`

```json
{
  "id": 2,
  "name": "Researcher",
  "description": "Second-opinion agent",
  "model": "gpt-5-mini",
  "response_profile": "fast",
  "reasoning_effort": null,
  "instruction_text": "Focus on fact-checking and gaps.",
  "instruction_mode": "append",
  "temperature": 0.2,
  "builtin_key": null,
  "archived": false,
  "created_at": "...",
  "updated_at": "..."
}
```

### `AgentInstance`

```json
{
  "id": 7,
  "conversation_id": 100,
  "agent_id": 2,
  "sort_order": 1,
  "is_active": false,
  "openai_response_id": "resp_...",
  "state_json": null,
  "created_at": "...",
  "updated_at": "..."
}
```

Notes:

- `openai_response_id` is per agent instance, per conversation
- it is only meaningful for providers that support remote thread continuation
- Ollama-backed conversations generally leave it `null`

### `AgentRegistration`

Live registration for a connected role=`agent` worker session.

```json
{
  "client_id": "agent-client-id",
  "user_id": 12,
  "login_name": "consulting-agent",
  "display_name": "Consulting Agent",
  "can_speak": true,
  "squelch": 0.5,
  "supported_response_modes": ["text"],
  "registered_at": "...",
  "last_heartbeat_at": "..."
}
```

### `AgentConnectorRegistration`

Live registration for a connector process that hosts one or more role-agent
workers.

```json
{
  "client_id": "connector-client-id",
  "user_id": 20,
  "login_name": "research-connector",
  "display_name": "Research Connector",
  "name": "Research Connector",
  "admin_agent_login": "agentadmin1",
  "agent_login_names": ["agentadmin1", "consulting-agent"],
  "registered_at": "...",
  "last_heartbeat_at": "..."
}
```

### `AgentResponseRequest`

Durable request for a role-agent account to answer in a conversation.

```json
{
  "id": "agentreq_...",
  "conversation_id": 100,
  "target_user_id": 12,
  "target_login_name": "consulting-agent",
  "target_display_name": "Consulting Agent",
  "request_kind": "direct",
  "status": "accepted",
  "cause_request_id": null,
  "cause_message_id": 240,
  "requested_by_user_id": 1,
  "requesting_user_id": 1,
  "cause_user_id": 1,
  "requested_by_client_id": "client-id",
  "response_message_id": null,
  "reason": "Please answer.",
  "created_at": "...",
  "updated_at": "..."
}
```

`request_kind` is one of `direct`, `raise_hand`, `default_invite`, or `system`.
`status` is one of `pending`, `accepted`, `declined`, `completed`, `expired`, or
`cancelled`.

`requested_by_user_id` is the immediate backend user that created or accepted the
request. `requesting_user_id` is the user id an agent should use when validating
the authority behind the request. For ordinary direct requests it usually matches
`requested_by_user_id`; for response requests caused by a message, it is derived
from the author of `cause_message_id` when available. `cause_user_id` is that
derived message author id, or `null` when the request was not caused by a
message.

### `Message`

```json
{
  "id": 200,
  "conversation_id": 100,
  "role": "user",
  "content_markdown": "Hello",
  "user_id": 3,
  "identity_id": 12,
  "identity": {
    "id": 12,
    "stable_id": "ident_7Jm...",
    "kind": "facet",
    "display_name": "Work Bill",
    "link_policy": "private",
    "disclosed_owner_user_id": null
  },
  "identity_display_name_snapshot": "Work Bill",
  "identity_public_id_snapshot": "ident_7Jm...",
  "identity_kind_snapshot": "facet",
  "identity_link_disclosed": false,
  "agent_instance_id": null,
  "agent_name_snapshot": null,
  "content_structured_json": null,
  "status": "complete",
  "created_at": "...",
  "updated_at": "..."
}
```

`role` is one of:

- `system`
- `user`
- `agent`
- `assistant`
- `tool`

`status` is one of:

- `complete`
- `streaming`
- `error`

Tool-role messages can also carry backend diagnostics. When
`content_structured_json.kind = "thinking_feedback"`, the message contains
provider- or connector-supplied thinking feedback for the linked assistant turn
or role-agent response request:

```json
{
  "role": "tool",
  "content_markdown": "Provider-supplied thinking text.",
  "content_structured_json": {
    "kind": "thinking_feedback",
    "tool_name": "thinking",
    "assistant_message_id": 201,
    "response_request_id": "agentreq_...",
    "requested_by_client_id": "client-id"
  }
}
```

Clients should treat thinking feedback like latest tool output: hide it by
default, and only reveal it for the current or most recently completed assistant
turn when the user enables tool/diagnostic output.

When `content_structured_json.kind = "agent_response_tool_trace"`, the message
contains role-agent tool call/result trace for the linked response request:

```json
{
  "role": "tool",
  "content_markdown": "**Tool call: `read_file`**",
  "content_structured_json": {
    "kind": "agent_response_tool_trace",
    "tool_name": "read_file",
    "event_type": "tool_call",
    "response_request_id": "agentreq_..."
  }
}
```

Identity notes:

- `identity_id` and `identity` describe the presentation identity used for
  authorship when the message was created.
- `user_id` is redacted to `null` for private identities. It is only exposed in
  normal message payloads when the identity linkage was disclosed.
- snapshot fields preserve the visible identity name and public ID even if the
  identity is renamed later.
- `identity_link_disclosed = false` means normal participant surfaces should not
  reveal that identity's owning user or core identity.

### `ConversationSummary`

Returned inside `conversation.get_snapshot` as `summary` when a stored hidden
summary is available.

```json
{
  "id": 9,
  "conversation_id": 100,
  "summary_markdown": "Durable compact state for future prompts.",
  "manual_append_markdown": "Manual durable notes preserved across generated summary refreshes.",
  "through_message_id": 240,
  "created_by_agent_id": 4,
  "created_by_agent_name": "summarizer",
  "status": "complete",
  "error_text": null,
  "created_at": "...",
  "updated_at": "..."
}
```

Notes:

- summaries are not visible chat messages
- `manual_append_markdown` is an operator-maintained appendix that is appended
  to the generated `summary_markdown` when building prompts
- refreshing a summary with `chat.generate_summary` replaces `summary_markdown`
  but preserves `manual_append_markdown`
- both `summary_markdown` and `manual_append_markdown` may be edited with
  `chat.update_summary`
- the backend sends the latest complete summary plus messages newer than
  `through_message_id` when constructing future model prompts
- summary-backed prompts do not continue OpenAI remote response threads, so the
  compacted prompt is authoritative
- `status = "error"` rows are persisted for diagnostics but are not used as the
  active prompt summary

### `CategorySettings`

Returned by `workspace.get_category_settings`:

```json
{
  "description": "Optional category description",
  "default_model": "gpt-5-mini",
  "default_response_profile": "fast",
  "default_reasoning_effort": null,
  "instruction_text": "Category instructions",
  "instruction_mode": "append",
  "default_temperature": 0.4,
  "additional_metadata": {}
}
```

`instruction_mode` is:

- `inherit`
- `override`
- `append`

### `EffectiveConversationConfig`

Returned inside `conversation.get_snapshot` and `chat.send`:

```json
{
  "model": "gpt-5",
  "response_profile": "balanced",
  "reasoning_effort": "medium",
  "reasoning_requested": true,
  "instruction_text": "Resolved final instructions",
  "temperature": 0.2,
  "inherits_project_defaults": true,
  "allow_remote_file_tools": false,
  "source_label": "Workspace + category defaults",
  "reasoning_supported": true,
  "applied_category_titles": ["Research", "Planning"],
  "active_agent_id": 2,
  "active_agent_name": "Researcher",
  "active_agent_instance_id": 7
}
```

`allow_remote_file_tools` remains in the payload for backward compatibility, but
executor tool availability is now determined by connected executor capabilities.

### `ConversationTokenUsageSummary`

Returned inside `conversation.get_snapshot`:

```json
{
  "active_agent_instance_id": 7,
  "input_tokens_used": 1234,
  "output_tokens_used": 567,
  "total_tokens_used": 1801,
  "estimated_context_tokens": 940,
  "estimated_instruction_tokens": 120,
  "estimated_message_tokens": 820,
  "estimation_method": "tiktoken",
  "per_agent": [
    {
      "agent_id": 1,
      "agent_instance_id": 6,
      "agent_name": "Default",
      "is_active": false,
      "input_tokens_used": 1000,
      "output_tokens_used": 400,
      "total_tokens_used": 1400,
      "estimated_context_tokens": 0,
      "estimated_instruction_tokens": 0,
      "estimated_message_tokens": 0
    },
    {
      "agent_id": 2,
      "agent_instance_id": 7,
      "agent_name": "Researcher",
      "is_active": true,
      "input_tokens_used": 234,
      "output_tokens_used": 167,
      "total_tokens_used": 401,
      "estimated_context_tokens": 940,
      "estimated_instruction_tokens": 120,
      "estimated_message_tokens": 820
    }
  ]
}
```

### `ToolRequest`

Returned by `tool.get_request`, `tool.list_requests`, `tool.create_request`,
`tool.claim`, `tool.submit_result`, and `tool.submit_error`:

```json
{
  "id": 12,
  "conversation_id": 100,
  "tool_name": "read_file",
  "arguments_json": {
    "path": "/workspace/ui/app/main.py"
  },
  "status": "claimed",
  "requested_by_client_id": "ui-client-id",
  "request_message_id": null,
  "assistant_message_id": null,
  "claimed_by_client_id": "executor-client-id",
  "claimed_by_name": "builder-host",
  "claimed_by_unsafe": false,
  "result_json": null,
  "error_text": null,
  "lease_expires_at": "2026-03-31T18:20:00.000+00:00",
  "created_at": "2026-03-31T18:19:30.000+00:00",
  "updated_at": "2026-03-31T18:19:30.000+00:00"
}
```

Current statuses are:

- `pending`
- `claimed`
- `complete`
- `error`
- `timed_out`
- `cancelled`

### `ExecutorRegistration`

Returned by `executor.register` and `executor.heartbeat`:

```json
{
  "client_id": "executor-client-id",
  "name": "builder-host",
  "scope": "category",
  "target_node_id": 45,
  "target_path_label": "Work / Backend",
  "allowed_roots": ["/workspace/project-a"],
  "unsafe_full_access": false,
  "supported_tools": ["read_file", "apply_patch"],
  "registered_at": "2026-03-31T18:19:00.000+00:00",
  "last_heartbeat_at": "2026-03-31T18:19:45.000+00:00"
}
```

Safe executors vs unsafe executors:

- safe executors with file tools must declare `allowed_roots`
- safe executors can claim:
  - the standard file tools
  - `get_browser_url` / `set_browser_url`
  - the repository-memory tools
- safe executors can only claim requests whose path-like arguments stay within
  those roots when the tool operates on paths
- for safe executors, `"/"` is treated as the executor's first allowed root
- unsafe executors set `unsafe_full_access = true`; that bypasses root and
  whitelist enforcement and allows shell-style tools later

## Method Catalog

Every method is invoked with a request like:

```json
{"id":"req-1","method":"method.name","params":{...}}
```

### `ping`

Params:

```json
{}
```

Result:

```json
{"ok": true, "server": "openai_workspace_backend", "llm_provider": "openai"}
```

Use it as a heartbeat if needed.

### `settings.get`

Returns shared backend settings:

```json
{
  "api_key": "",
  "resolved_api_key": "",
  "admin_api_key": "",
  "resolved_admin_api_key": "",
  "authenticated_user_id": 3,
  "login_name": "builder",
  "user_display_name": "Builder",
  "user_role": "executor",
  "can_manage_global_settings": false,
  "agent_instructions": "",
  "default_model": "gpt-5",
  "default_response_profile": "balanced",
  "default_reasoning_effort": null,
  "default_instruction_text": "",
  "default_temperature": null,
  "new_conversation_inherits_project_settings": true,
  "auto_generate_titles": true,
  "llm_provider": "openai",
  "available_models": ["gpt-5", "gpt-5-mini"],
  "provider_capabilities": {
    "provider_name": "openai",
    "supports_remote_threads": true,
    "supports_response_retrieval": true,
    "supports_usage_metrics": true,
    "supports_reasoning_effort": true,
    "supports_web_search": true
  }
}
```

Notes:

- `authenticated_user_id` is `null` when no logged-in user is attached to the
  session
- `user_role` is the backend-authoritative role for the current session
- `can_manage_global_settings` is currently `true` only for `admin`

### `auth.status`

Returns the current authentication state for the client session.

Params:

```json
{"protocol_version":27}
```

Result:

```json
{
  "protocol_version": 27,
  "authenticated": true,
  "guest": false,
  "auth_required": true,
  "no_auth": false,
  "sqlite_allow_all_logins": false,
  "user_id": 3,
  "login_name": "builder",
  "display_name": "Builder",
  "user_role": "executor",
  "user": {
    "id": 3,
    "login_name": "builder",
    "display_name": "Builder",
    "role": "executor",
    "disabled": false,
    "created_at": "...",
    "updated_at": "..."
  }
}
```

Meaning:

- `authenticated = true` means a non-guest backend user is attached
- `guest = true` means the session is running under guest access
- `auth_required` is `false` only when the backend is running in a guest/noauth
  mode
- `sqlite_allow_all_logins` is a SQLite-only convenience mode where unknown
  login names can be auto-created server-side

### `auth.login`

Authenticates the current client session as a backend user.

Params:

```json
{
  "protocol_version": 27,
  "login_name": "builder",
  "password": "secret"
}
```

Result:

```json
{
  "protocol_version": 27,
  "authenticated": true,
  "guest": false,
  "auth_required": true,
  "no_auth": false,
  "sqlite_allow_all_logins": false,
  "user_id": 3,
  "login_name": "builder",
  "display_name": "Builder",
  "user_role": "executor",
  "user": {
    "id": 3,
    "login_name": "builder",
    "display_name": "Builder",
    "role": "executor",
    "disabled": false,
    "created_at": "...",
    "updated_at": "..."
  },
  "settings": {
    "...": "current settings snapshot for that user"
  }
}
```

Notes:

- the backend is authoritative for `display_name` and `user_role`
- on SQLite with `sqlite_allow_all_logins`, `password` may be blank and an
  unknown login name may be auto-created
- normal human authenticated roles are `admin` and `user`; service roles are
  `agent`, `agent_connector`, `connector`, and `executor`

### `credentials.get` / `get_credentials`

Admin-only lookup for account-level user credentials. The model-facing backend
tool is named `get_credentials`; the RPC accepts either `credentials.get` or
`get_credentials`.

Params:

```json
{
  "user_id": 3,
  "credentials": ["linux-dev", "billing"]
}
```

Result:

```json
{
  "user_id": 3,
  "credentials": [
    {
      "name": "linux-dev",
      "grantor": "linux-dev",
      "payload": {"role": "admin"},
      "updated_at": "..."
    }
  ]
}
```

If no requested credentials exist, the result is `{}`. Non-admin users receive a
permission error.

### `auth.logout`

Logs out the current client session.

Result:

- when the backend is running with `--noauth`, logout falls back to a new guest
  session
- otherwise the session returns to an unauthenticated state

The returned payload has the same shape as `auth.status` plus a refreshed
`settings` snapshot.

### `identity.list`

Lists the current authenticated user's identities, including disabled identities
so management UIs can show prior facets.

Params:

```json
{}
```

Result:

```json
{"identities": [Identity, "..."]}
```

The returned identities include private current-user management fields such as
`browser_storage_key`. Participant summaries embedded in messages and
subscriptions are smaller and omit those fields.

### `identity.query`

Returns public information for one identity on this backend by stable ID. This
is the first identity-server query interface: an AIFW backend can answer
identity lookups without exposing the local owner graph.

Params:

```json
{"stable_id": "ident_7Jm..."}
```

Result:

```json
{"identity": Identity}
```

The result omits private fields such as `browser_storage_key` and
`parent_identity_id`. Private identities do not disclose `owner_user_id`.
Exposure entries are reduced to public handle metadata.

### `identity.create`

Creates a human facet for the current authenticated `admin` or `user` account.
Role-agent accounts have one default agent identity and cannot create facets in
this version.

Params:

```json
{
  "name": "Work Bill",
  "description": "",
  "link_policy": "private",
  "exposures": [
    {
      "key": "is_human",
      "value": true,
      "disclosure_mode": "verify_only"
    }
  ],
  "credentials": [
    {
      "grantor": "Google",
      "payload": {"scope": ["email"]},
      "rights": ["oauth"]
    }
  ]
}
```

`display_name` is accepted as an alias for `name` for UI compatibility.
`link_policy` defaults to `private`. Use `disclosed` only when the facet should
intentionally reveal linkage to the owning backend user. Exposure entries get
opaque `exp_...` handles if the caller does not supply one.

Result:

```json
{"identity": Identity}
```

The backend-advertised tool form uses the same name, `identity.create`, and the
same parameters.

### `identity.update`

Updates an identity owned by the current authenticated user.

Params:

```json
{
  "identity_id": 12,
  "display_name": "Work Bill",
  "description": "Work-facing profile",
  "link_policy": "private"
}
```

Omitted profile fields keep their previous values.

Result:

```json
{"identity": Identity}
```

### `identity.alter`

Changes non-name aspects of an identity the current user has rights to manage.
The owner can alter their own identities; admins can alter any local identity.
If no identity target is supplied, the backend uses the current account's
default core or agent identity.

Params:

```json
{
  "identity_id": 12,
  "description": "Updated work-facing note",
  "link_policy": "private",
  "disabled": false,
  "add_exposures": [
    {
      "key": "citizen_of_us",
      "value": true,
      "disclosure_mode": "verify_only"
    }
  ],
  "remove_exposure_handles": ["exp_old..."],
  "add_credentials": [
    {
      "grantor": "Google",
      "payload": {"scope": ["email"]},
      "rights": ["oauth"]
    }
  ],
  "remove_credential_names": ["old_grantor"]
}
```

`stable_id` or `identity_stable_id` may be used instead of `identity_id`.
`identity.alter` intentionally does not accept `name` or `display_name`; use
`identity.update` for explicit UI-driven renames. Sending `exposures` replaces
the exposure list, while `add_exposures` appends entries. Sending `credentials`
replaces the private credential list, while `add_credentials` adds or replaces
credentials by normalized name.

Result:

```json
{"identity": Identity}
```

The backend-advertised tool form uses the same name, `identity.alter`, and the
same parameters.

### `identity.disable`

Disables a facet owned by the current authenticated user.

Params:

```json
{"identity_id": 12}
```

Result:

```json
{"identity": Identity}
```

Core human identities and default agent identities cannot be disabled.

### `executor.register`

Marks the current client session as an executor-capable client. This is separate from
normal UI clients.

Authentication rules:

- when backend auth is enabled, the session must already be logged in as an
  `executor` or `admin` account
- normal `user` accounts cannot register executors
- when the backend runs with `--noauth`, guest sessions may still register
  executors
- the shared headless executor CLI now performs `auth.status` and optionally
  `auth.login` before calling `executor.register`

Params:

```json
{
  "name": "builder-host",
  "scope": "conversation",
  "target_node_id": 25,
  "allowed_roots": ["/workspace/project-a"],
  "unsafe_full_access": false,
  "supported_tools": ["read_file", "symbol_lookup", "search_code_lexical", "get_browser_url"]
}
```

Rules:

- safe executors must provide at least one `allowed_roots` entry unless they
  only advertise rootless browser tools
- in safe mode, `"/"` is interpreted as the executor's first allowed root when
  validating request paths
- `scope` can be `conversation`, `category`, `project`, or `global`
- `target_node_id` is required for `conversation`, `category`, and `project`
  scope and omitted for `global`
- `global` acts as the parent of all root categories, so a global executor is
  available in every conversation unless that conversation disables it
- category and compatibility project executors are available in all descendant conversations
- `supported_tools` now controls which tool requests are routed to the executor
  and which known executor tools are exposed to models for that conversation
- routing is argument-aware: a safe executor may advertise `read_file`, but a
  request for a path outside its allowed roots will not be sent to it

Result:

```json
{
  "client_id": "executor-client-id",
  "executor": ExecutorRegistration,
  "tool_requests": [ToolRequest, "... matching open requests ..."]
}
```

### `executor.heartbeat`

Refreshes executor liveness and renews any active tool-request leases held by
this executor.

Params:

```json
{
  "lease_seconds": 30
}
```

`lease_seconds` is optional. The backend bounds it into a safe range.

Result:

```json
{
  "executor": ExecutorRegistration,
  "renewed_tool_request_ids": [12, 13]
}
```

### `executor.unregister`

Removes executor registration for the current client session.

Any claimed tool requests for that executor are requeued.

Result:

```json
{
  "client_id": "executor-client-id",
  "released_tool_request_ids": [12]
}
```

### `connector.register`

Registers the current authenticated session as a dial-in workspace connector.
The session must already have passed the shared backend protocol-version
handshake and must be logged in as a `connector` or `admin` account.

The connector may announce a backend workspace mount path. The backend derives
the stable live mount ID from the authenticated connector login:
`connector:<normalized-login>`, resolves the requested mount parent as the
connector user, and rejects the registration unless that user can write there.
Connector child node IDs are then formed under that mount, for example
`connector:lab-device/config/network`; routed `connector.request` events strip
the mount prefix before delivery to the connector.

Params:

```json
{
  "name": "Lab Device",
  "mount_path": "Devices/Lab Device",
  "root_child_count": 3,
  "supported_methods": [
    "workspace.list",
    "workspace.read_file",
    "workspace.write_file",
    "workspace.read_interface",
    "workspace.read_interface_updates",
    "workspace.update_interface",
    "workspace.invoke_interface_action",
    "workspace.begin_interface_upload",
    "workspace.upload_interface_file_chunk",
    "workspace.finish_interface_upload",
    "workspace.cancel_interface_upload"
  ],
  "metadata_json": {
    "device_model": "sensor-hub-v1"
  }
}
```

Result:

```json
{
  "client_id": "connector-client-id",
  "connector": {
    "client_id": "connector-client-id",
    "user_id": 7,
    "login_name": "lab-device",
    "display_name": "Lab Device",
    "name": "Lab Device",
    "mount_node_id": "connector:lab-device",
    "mount_parent_id": 42,
    "mount_title": "Lab Device",
    "mount_path": "Devices/Lab Device",
    "root_child_count": 3,
    "supported_methods": ["workspace.list", "workspace.read_interface"],
    "metadata_json": {
      "connector": "Lab Device",
      "live_connector": true,
      "read_only": true
    },
    "registered_at": "...",
    "last_heartbeat_at": "..."
  }
}
```

`mount_path` is optional. The final path segment becomes `mount_title`; the
parent path must already exist and must be local to this backend. Connectors may
also send `mount_parent_path`, `mount_parent_node_id`, or `mount_parent_id`
with `mount_title`. If no mount path or parent is supplied, the backend falls
back to a root-level live mount using `mount_title` or `name`.

### `connector.heartbeat`

Refreshes connector liveness and may update lightweight registration metadata.

Params:

```json
{
  "root_child_count": 4,
  "supported_methods": ["workspace.list", "workspace.read_interface"],
  "mount_path": "Devices/Lab Device"
}
```

Result:

```json
{
  "connector": {
    "...": "same shape as connector.register result connector"
  }
}
```

### `connector.unregister`

Removes the live connector registration for the current session and fails any
pending backend-routed connector requests for that session.

Result:

```json
{
  "client_id": "connector-client-id",
  "unregistered": true
}
```

### `connector.reply`

Answers one `connector.request` event delivered by the backend. The connector
must reply on the same session that received the request.

Success params:

```json
{
  "request_id": "req-123",
  "ok": true,
  "result": {
    "node_id": "config/network",
    "state_json": {
      "values": {
        "ssid": "lab-ap"
      }
    },
    "state_token": "s1"
  }
}
```

Error params:

```json
{
  "request_id": "req-123",
  "ok": false,
  "error": "Device is busy"
}
```

Result:

```json
{
  "request_id": "req-123",
  "accepted": true
}
```

### `agent_connector.register`

Registers the current authenticated session as an agent connector host. This is
the aggregate controller for one or more hosted role=`agent` worker sessions.
The session must be logged in as an `agent_connector` or `admin` account.

Params:

```json
{
  "name": "Research Agent Connector",
  "admin_agent_login": "agentadmin1",
  "agent_login_names": ["agentadmin1", "consulting-agent", "named-researcher"]
}
```

Result:

```json
{
  "client_id": "connector-client-id",
  "agent_connector": AgentConnectorRegistration
}
```

### `agent_connector.heartbeat`

Refreshes agent-connector liveness and may publish the current hosted
role-agent roster.

Params:

```json
{
  "admin_agent_login": "agentadmin1",
  "agent_login_names": ["agentadmin1", "consulting-agent", "named-researcher"]
}
```

When `agent_login_names` is present, the backend refreshes only live role-agent
registrations whose login names are in the list. Hosted agents omitted from the
list naturally age out after `agents.registration_timeout_seconds` from
`backend.yaml`.

Result:

```json
{
  "agent_connector": AgentConnectorRegistration,
  "refreshed_agent_login_names": ["consulting-agent", "named-researcher"]
}
```

### `agent_connector.unregister`

Removes the live agent-connector registration for the current session.

Result:

```json
{
  "client_id": "connector-client-id",
  "unregistered": true
}
```

### `agent.register`

Registers the current authenticated role=`agent` session as a live connector
agent worker.

Params:

```json
{
  "display_name": "Consulting Agent",
  "supported_response_modes": ["text"]
}
```

Result:

```json
{
  "client_id": "agent-client-id",
  "agent": AgentRegistration,
  "conversation_memberships": [
    {
      "node_id": 25,
      "user_id": 12,
      "can_hear": true,
      "can_speak": true,
      "squelch": 0.5,
      "conversation_id": 100,
      "subscription": ConversationSubscription
    }
  ]
}
```

Restored memberships are persisted conversation attendance rows for that agent.
If one has unread subscription updates, the backend enqueues a `chat.message`
event with `reason = "subscription_replay"`.

### `agent.heartbeat`

Refreshes liveness for one role=`agent` worker session. Agent connectors that
send aggregate `agent_connector.heartbeat` with `agent_login_names` do not need
separate worker heartbeats.

Result:

```json
{"agent": AgentRegistration}
```

### `agent.raise_hand`

Called by a registered role=`agent` session after it receives an unsolicited
`chat.message` event and decides its answer would be useful.

Params:

```json
{
  "conversation_id": 100,
  "reason": "I can answer this.",
  "score": 0.7,
  "squelch": 0.5,
  "cause_message_id": 240,
  "cause_request_id": null
}
```

If the agent already has speaking permission in the conversation and the
optional `score` is greater than or equal to the conversation `squelch`, the
response request is created with `status = "accepted"` and the backend
immediately sends `agent.response_requested` back to that agent. If `score` is
below `squelch`, or the agent does not have speaking permission, the request
remains pending for moderation. Omitting `score` preserves the older behavior:
speaking permission alone can auto-accept the hand.

Result:

```json
{"response_request": AgentResponseRequest}
```

### `agent.response.thinking`

Adds or replaces thinking feedback for an accepted role-agent response request.
Registered role=`agent` sessions may call this while processing
`agent.response_requested`.

Params:

```json
{
  "response_request_id": "agentreq_...",
  "delta": "I should inspect the file before answering.",
  "replace": false
}
```

Result:

```json
{"message": Message}
```

The backend persists the trace as a `role = "tool"` message with
`content_structured_json.kind = "thinking_feedback"` and
`response_request_id` set to the linked request. It also broadcasts
`conversation.changed` with `reason = "thinking_feedback"` and the serialized
tool `message`.

### `agent.response.tool`

Adds or appends tool call/result trace feedback for an accepted role-agent
response request. Registered role=`agent` sessions may call this while
processing `agent.response_requested`.

Params:

```json
{
  "response_request_id": "agentreq_...",
  "event_type": "tool_call",
  "tool_name": "read_file",
  "arguments": {"path": "README.md"}
}
```

For tool results:

```json
{
  "response_request_id": "agentreq_...",
  "event_type": "tool_result",
  "tool_name": "read_file",
  "result": "{\"content\":\"...\"}"
}
```

Result:

```json
{"message": Message}
```

The backend persists the trace as a `role = "tool"` message with
`content_structured_json.kind = "agent_response_tool_trace"` and
`response_request_id` set to the linked request. It broadcasts
`conversation.changed` with `reason = "agent_response_tool"` and the serialized
tool `message`.

### `agent.response.status`

Updates the transient UI/status phase for an accepted role-agent response
request. Registered role=`agent` sessions may call this while processing
`agent.response_requested`.

Params:

```json
{
  "response_request_id": "agentreq_...",
  "phase": "running_tools",
  "event_type": "tool_call",
  "tool_name": "read_file"
}
```

The backend emits a transient `chat.progress` event for the conversation using
the supplied phase. Private agent-command requests are delivered only to the
requesting client/user.

### `agent.response.submit`

Completes an accepted role-agent response request by appending a normal visible
`role = "agent"` message in that request's conversation.

For private command requests created by `!@<name> <message>`, where
`host_payload_json.kind = "private_agent_command"`, the backend completes the
request without appending a public message. The response is returned to the
requesting client as `chat.private_response`; the completed response request has
`response_message_id = null`.

Params:

```json
{
  "response_request_id": "agentreq_...",
  "text": "Focused answer."
}
```

Result:

```json
{
  "message": Message,
  "response_request": AgentResponseRequest
}
```

### `settings.update`

Updates any subset of shared backend settings.

Supported fields:

- `api_key`
- `admin_api_key`
- `user_display_name`
- `agent_instructions`
- `default_model`
- `default_response_profile`
- `default_reasoning_effort`
- `default_instruction_text`
- `default_temperature`
- `new_conversation_inherits_project_settings`
- `auto_generate_titles`

Returns the same shape as `settings.get`.

Broadcasts:

- `settings.changed`

### `workspace.load`

Loads the full active workspace.

Result:

```json
{
  "projects": [Project, ...],
  "tree_nodes": [TreeNode, ...],
  "conversations_by_tree_node": {
    "25": Conversation,
    "26": Conversation
  }
}
```

Notes:

- archived projects are excluded
- the hidden `top` root node is excluded from `tree_nodes`; its child
  categories appear as visible roots
- archived conversations are excluded
- `conversations_by_tree_node` uses stringified node IDs as keys in JSON

### `workspace.get_state_token`

Params:

```json
{}
```

Result:

```json
{"token": "settings:...|projects:...|tree:...|agents:..."}
```

This is a cheap invalidation token for shared/global state. It is meant for
fallback polling, not detailed rendering.

### `workspace.list`

Lists the direct children for a workspace path.

Params:

```json
{"path": "/"}
```

Examples:

- `"/"` lists root categories
- `"Work"` lists direct children of that root category
- `"Work / Research"` lists direct children of that category

Result:

```json
{
  "requested_path": "Work",
  "resolved_path": "Work",
  "current_node_id": 5,
  "current_node_type": "category",
  "entries": [
    {
      "node_id": 10,
      "project_id": 1,
      "node_type": "category",
      "title": "Research",
      "path": "Work / Research",
      "is_container": true,
      "child_count": 4,
      "conversation_id": null
    },
    {
      "node_id": 25,
      "project_id": 1,
      "node_type": "conversation",
      "title": "General",
      "path": "Work / General",
      "is_container": false,
      "child_count": 0,
      "conversation_id": 100
    }
  ]
}
```

Notes:

- path matching is case-insensitive
- matching is exact within each hierarchy level
- duplicate names within the same parent make that segment ambiguous and are rejected
- listing a conversation path returns that conversation as the current node with an empty `entries` list

### `workspace.get_node`

Params:

```json
{"node_id": 25}
```

Result:

- one `TreeNode`

### `workspace.get_project`

Params:

```json
{"project_id": 1}
```

Result:

- one `Project`

### `workspace.get_conversation_for_node`

Params:

```json
{"node_id": 25}
```

Result:

- one `Conversation`

### `workspace.get_node_path`

Params:

```json
{"node_id": 25}
```

Result:

```json
{
  "path": [TreeNode, TreeNode, TreeNode]
}
```

The path runs from the visible root category to the requested node. The hidden
`top` node is omitted from client-facing paths.

### `workspace.get_project_summary`

Params:

```json
{"project_id": 1}
```

Result:

```json
{
  "project": Project,
  "root_node": TreeNode,
  "category_count": 3,
  "conversation_count": 12,
  "instruction_preview": "Truncated preview"
}
```

### `workspace.get_category_settings`

Params:

```json
{"node_id": 10}
```

Result:

- one `CategorySettings`

### `workspace.get_category_summary`

Params:

```json
{"node_id": 10}
```

Result:

```json
{
  "node": TreeNode,
  "settings": CategorySettings,
  "child_category_count": 2,
  "child_conversation_count": 5,
  "instruction_preview": "Truncated preview"
}
```

### `workspace.resolve_remote_alias`

Lazy resolution for a local node that represents a remote mount.

Params:

```json
{"node_id": 25}
```

Result:

```json
{
  "remote_alias": RemoteAlias
}
```

The backend returns the remote endpoint. Remote backend nodes use absolute
NodeRefs such as `127.0.0.1:9100/src/app.py` and route by NodeRef authority.
Dial-in connector nodes use live IDs such as `connector:lab-device/config/network`
and route through the connector's registered backend session.

### `workspace.list_node_children`

Returns direct children for a local container, mounted remote-backend
container, or live connector container. Remote backend children keep their
`host:port/node_id` identity; live connector children keep their
`connector:<connector-id>/<node_id>` identity. These children are not written
into the local SQL database.

Params:

```json
{"node_id": "127.0.0.1:9100/src"}
```

Result:

```json
{
  "tree_nodes": [TreeNode]
}
```

### `workspace.read_file`

Reads a `file` node produced by a mounted remote backend or live connector.
Absolute remote NodeRefs route to the remote backend after checking that the
node is under a visible `remote_alias`; live connector IDs route over the
registered connector session.

Params:

```json
{
  "node_id": "127.0.0.1:9100/src/app.py",
  "max_bytes": 1048576
}
```

Result:

```json
{
  "node_id": "127.0.0.1:9100/src/app.py",
  "path": "src / app.py",
  "content": "print('hello')\n",
  "truncated": false,
  "read_only": false,
  "context_type": "source.python",
  "mime_type": "text/x-python",
  "language": "python",
  "metadata_json": {
    "context_type": "source.python",
    "mime_type": "text/x-python",
    "language": "python",
    "is_text": true,
    "text_encoding": "utf-8"
  }
}
```

### `workspace.write_file`

Replaces a writable remote `file` node with UTF-8 text. The backend checks that
the remote node is mounted locally and that the current user can write to the
mount point before routing to the remote backend or live connector.

Params:

```json
{
  "node_id": "127.0.0.1:9100/src/app.py",
  "content": "print('saved')\n",
  "max_bytes": 1048576
}
```

Result:

```json
{
  "node_id": "127.0.0.1:9100/src/app.py",
  "path": "src / app.py",
  "content": "print('saved')\n",
  "truncated": false,
  "read_only": false,
  "written": true,
  "node": TreeNode
}
```

### `workspace.read_interface`

Reads a connector-backed `interface` node. The connector owns both the
descriptor JSON and the live state JSON.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network"
}
```

Result:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "title": "Network Panel",
  "path": "panel / network",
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
  "state_token": "s1",
  "read_only": false
}
```

### `workspace.read_interface_updates`

Long-polls incremental updates for a connector-backed `interface` node. The UI
can merge `changes` into the current `state_json` without reloading the whole
descriptor.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "since_state_token": "s1",
  "timeout_seconds": 20
}
```

Result:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "changes": [
    {"field_id": "ssid", "value": "lab-ap-2"}
  ],
  "state_token": "s2"
}
```

### `workspace.update_interface`

Sends only changed fields back to a connector-backed `interface` node.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "base_state_token": "s2",
  "client_mutation_id": "interface-7",
  "changes": [
    {"field_id": "ssid", "value": "lab-ap-3"}
  ]
}
```

Result:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "changes": [
    {"field_id": "ssid", "value": "lab-ap-3"}
  ],
  "state_token": "s3"
}
```

### `workspace.invoke_interface_action`

Invokes a scripted action exposed by a connector-backed `interface` node.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "action_id": "apply",
  "arguments_json": {},
  "base_state_token": "s3"
}
```

Result:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "action_result_json": {"ok": true},
  "state_token": "s4"
}
```

### `workspace.begin_interface_upload`

Starts a single-file upload for a connector-backed `file` widget in an
`interface` descriptor. The backend validates the declared size against its
global upload limit, normalizes the requested chunk size, and routes the request
to the connector. The connector may accept, refuse, lower the chunk size, or
ask the UI to throttle between chunks.

Current backend limits: `67108864` bytes per file, `65536` default chunk bytes,
and `262144` maximum decoded chunk bytes.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "field_id": "firmware",
  "filename": "firmware.bin",
  "size_bytes": 524288,
  "content_type": "application/octet-stream",
  "requested_chunk_size": 65536,
  "base_state_token": "s4",
  "client_upload_id": "interface-upload-8",
  "last_modified_ms": 1777046400000
}
```

Result:

```json
{
  "upload_id": "upload-123",
  "accepted": true,
  "chunk_size": 65536,
  "throttle_ms": 0
}
```

The connector can refuse with a failed `connector.reply`, or with a successful
payload such as `{"accepted": false, "error": "Battery too low"}`.

### `workspace.upload_interface_file_chunk`

Uploads one base64-encoded file chunk to the connector. Chunk payloads are still
JSON; the backend validates that `data_base64` is valid base64 and that the
decoded chunk is within the backend chunk limit before forwarding it.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "field_id": "firmware",
  "upload_id": "upload-123",
  "offset": 0,
  "sequence": 0,
  "data_base64": "AAECAwQF...",
  "chunk_byte_length": 65536
}
```

Result:

```json
{
  "upload_id": "upload-123",
  "accepted": true,
  "bytes_received": 65536,
  "chunk_size": 65536,
  "throttle_ms": 25
}
```

`chunk_size` and `throttle_ms` in a chunk result apply to the next chunk.

### `workspace.finish_interface_upload`

Completes an upload after all chunks have been acknowledged. The connector
commits or stages the uploaded file and may return normal interface state
updates.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "field_id": "firmware",
  "upload_id": "upload-123",
  "total_bytes": 524288,
  "base_state_token": "s4"
}
```

Result:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "state_json": {
    "values": {
      "uploads": {
        "firmware": {
          "filename": "firmware.bin",
          "size_bytes": 524288,
          "status": "stored"
        }
      }
    }
  },
  "state_token": "s5"
}
```

### `workspace.cancel_interface_upload`

Cancels a started upload. The UI calls this best-effort when a chunk or finish
request fails after the connector has already returned an `upload_id`.

Params:

```json
{
  "node_id": "connector:lab-device/panel/network",
  "field_id": "firmware",
  "upload_id": "upload-123",
  "reason": "User selected another file"
}
```

Result:

```json
{
  "upload_id": "upload-123",
  "cancelled": true
}
```

### `workspace.set_remote_alias`

Admin-oriented method for attaching a remote alias to an existing project or
category node. Prefer `workspace.create_remote_alias` for new graft points.

Params:

```json
{
  "node_id": 25,
  "host": "127.0.0.1",
  "port": 8766,
  "path": "/",
  "label": "Research shard"
}
```

Result:

```json
{"node": TreeNode}
```

### `workspace.create_remote_alias`

Creates a read-only local graft node whose `node_type` is `remote_alias`.

Params:

```json
{
  "parent": 0,
  "title": "Files",
  "host": "127.0.0.1",
  "port": 9100,
  "remote_node_id": "/",
  "label": "Repo files"
}
```

`parent`, `parent_node_id`, or `selected_node_id` may be used for the parent.
Use `0` to create the remote alias at the root-category level.

Result:

```json
{"node": TreeNode}
```

Broadcasts:

- `workspace.changed` with `reason = "remote_alias_created"`

### `workspace.clear_remote_alias`

Params:

```json
{"node_id": 25}
```

Result:

```json
{"node": TreeNode}
```

### `workspace.list_move_targets`

Params:

```json
{"node_id": 25}
```

Result:

```json
{
  "targets": [
    {
      "node_id": 5,
      "node_type": "project",
      "path_label": "Workspace root"
    },
    {
      "node_id": 10,
      "node_type": "category",
      "path_label": "Work / Research"
    }
  ]
}
```

### `workspace.get_category_drop_options`

Params:

```json
{
  "node_id": 25,
  "target_parent_id": 10
}
```

Result:

```json
{
  "options": {
    "source_node_id": 25,
    "target_parent_id": 10,
    "can_move": true,
    "can_alias": true
  }
}
```

Notes:

- valid targets are the hidden workspace root and category nodes
- moves stay within the backing `top` project
- moving a category into one of its own descendants is rejected

### `workspace.create_project`

Legacy name kept for compatibility. New clients should use
`workspace.create_category` with parent `0`. This method creates a visible root
category under the hidden `top` project. The returned `project` is the hidden
`top` backing project; the returned `root_node` is the category clients should
display.

Params:

```json
{
  "name": "Work",
  "description": "",
  "default_model": null,
  "default_response_profile": null,
  "default_reasoning_effort": null,
  "instruction_text": "",
  "instruction_mode": "inherit",
  "default_temperature": null,
  "inherit_by_default": true,
  "archived": false
}
```

Most fields besides `name` can be omitted.

Result:

```json
{
  "project": Project,
  "root_node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "project_created"`

### `workspace.update_project_settings`

Legacy name kept for compatibility. For the `top` project, this updates
workspace-wide defaults. Root-category settings should be changed with
`workspace.update_category_settings`.

Params:

```json
{
  "project_id": 1,
  "name": "top",
  "description": "",
  "default_model": "gpt-5",
  "default_response_profile": "balanced",
  "default_reasoning_effort": null,
  "instruction_text": "",
  "instruction_mode": "inherit",
  "default_temperature": null,
  "inherit_by_default": true,
  "archived": false
}
```

Result:

```json
{
  "project": Project,
  "root_node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "project_updated"`

### `workspace.create_category`

Params:

```json
{
  "parent": 0,
  "title": "Research",
  "description": "",
  "default_model": null,
  "default_response_profile": null,
  "default_reasoning_effort": null,
  "instruction_text": "",
  "instruction_mode": "inherit",
  "default_temperature": null
}
```

`parent`, `parent_node_id`, or `selected_node_id` may be used. A value of `0`
creates a root category under the hidden `top` workspace root. Otherwise the
parent may point at a project, category, or conversation. If it is a
conversation, the backend creates the new category under that conversation's
parent container.

Result:

```json
{
  "node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "category_created"`

### `workspace.create_local_alias`

Params:

```json
{
  "parent_node_id": 5,
  "target_node_id": 10,
  "title": "Research"
}
```

Creates a category node under `parent_node_id` whose `local_alias` points at
`target_node_id`. The caller needs browse access to the target category and
write access to the parent container. If `parent_node_id` is itself a local
alias, the backend creates the new alias under that alias mount; clients may
also show that alias under sibling aliases that point to the same target.

Result:

```json
{
  "node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "local_alias_created"`

### `workspace.set_node_hidden`

Params:

```json
{
  "node_id": 10,
  "hidden": true
}
```

Sets or clears the metadata-backed hidden flag for a writable local node.
Hidden nodes remain in `workspace.load` results, but clients should filter them
and their descendants unless a local "show hidden" UI setting is enabled.

Result:

```json
{
  "node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "node_hidden_updated"`

### `workspace.update_category_settings`

Params:

```json
{
  "node_id": 10,
  "title": "Research",
  "description": "",
  "default_model": null,
  "default_response_profile": null,
  "default_reasoning_effort": null,
  "instruction_text": "",
  "instruction_mode": "append",
  "default_temperature": null
}
```

Result:

```json
{
  "node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "category_updated"`

### `workspace.create_conversation`

Params:

```json
{
  "selected_node_id": 10,
  "title": "New Chat"
}
```

Notes:

- `title` is optional and defaults to `New Chat`
- the backend applies project inheritance rules when creating the conversation

Result:

```json
{
  "tree_node": TreeNode,
  "conversation": Conversation
}
```

Broadcasts:

- `workspace.changed` with `reason = "conversation_created"`

### `workspace.move_node`

Params:

```json
{
  "node_id": 25,
  "new_parent_id": 10
}
```

Result:

```json
{
  "node": TreeNode
}
```

Broadcasts:

- `workspace.changed` with `reason = "node_moved"`

### `workspace.delete_node`

Params:

```json
{"node_id": 25}
```

Result:

```json
{"deleted_node_id": 25}
```

Behavior:

- conversation nodes are archived
- project nodes are archived
- category nodes delete their subtree

Broadcasts:

- `workspace.changed` with `reason = "node_deleted"`

### `conversation.get_snapshot`

Params:

```json
{"conversation_id": 100}
```

Result:

```json
{
  "conversation": Conversation,
  "project": Project,
  "tree_node": TreeNode,
  "path": [TreeNode, ...],
  "messages": [Message, ...],
  "summary": ConversationSummary,
  "effective_config": EffectiveConversationConfig,
  "token_usage": ConversationTokenUsageSummary,
  "agents": [Agent, ...],
  "agent_instances": [AgentInstance, ...],
  "executors": [ExecutorRegistration, ...],
  "state_token": "conversation:...|messages:...|agent_instances:...|executors:...",
  "global_state_token": "settings:...|projects:...|tree:...|agents:..."
}
```

This is the main canonical fetch for a chat screen.

`summary` is `null` until a hidden chat summary has been generated.

### `conversation.get_state_token`

Params:

```json
{"conversation_id": 100}
```

Result:

```json
{"token": "conversation:...|messages:...|agent_instances:...|executors:..."}
```

This is a cheap invalidation token for one conversation, including its matching
executor roster.

### `conversation.subscription.set`

Toggles whether the current authenticated user is subscribed to a visible
conversation. Subscriptions apply to normal user accounts and role=`agent`
bot accounts.

Params:

```json
{
  "conversation_id": 100,
  "subscribed": true,
  "identity_id": 12
}
```

`identity_id` is optional. Clients may send `identity_stable_id` instead. If
neither is supplied, the backend uses the current account's default core or
agent identity. Explicit identities must belong to the current authenticated
user and must not be disabled.

Result:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "subscribed": true,
  "subscription": ConversationSubscription
}
```

When `subscribed` is `false`, `subscription` is `null`.

Broadcasts:

- `conversation.subscription.changed` targeted to that user

### `conversation.subscription.mark_read`

Marks the current user's subscription as caught up to the latest backend event
for that conversation. This is normally called when opening the conversation.

Params:

```json
{"conversation_id": 100}
```

Result:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "subscribed": true,
  "subscription": ConversationSubscription
}
```

Unsubscribed conversations return `"subscribed": false` and
`"subscription": null`.

### `conversation.get`

Params:

```json
{"conversation_id": 100}
```

Result:

- one `Conversation`

### `conversation.update_settings`

Params:

```json
{
  "conversation_id": 100,
  "title": "Custom title",
  "inherits_project_defaults": false,
  "model_override": "gpt-5-mini",
  "response_profile_override": "fast",
  "reasoning_effort_override": null,
  "instruction_override": "Conversation-specific instructions",
  "temperature_override": 0.4,
  "apply_global_agent_instructions": true
}
```

When `inherits_project_defaults` is `true`, clients should still send all fields
they want to preserve, but the override fields are treated as inactive by the
effective-config logic.

`allow_remote_file_tools` may still appear on stored conversations for backward
compatibility, but new clients do not need to send or edit it.

Result:

```json
{
  "conversation": Conversation
}
```

Broadcasts:

- `workspace.changed` with `reason = "conversation_updated"`

### `conversation.update_summary_settings`

Stores per-conversation hidden-summary automation settings. These settings are
used by clients to decide when to automatically call `chat.generate_summary`,
and by the backend to choose the configured summary agent when no explicit
`agent_id` is supplied.

Params:

```json
{
  "conversation_id": 100,
  "auto_compress_enabled": true,
  "auto_compress_threshold_chars": 65536,
  "summary_agent_id": 4
}
```

`summary_agent_id` may be `null`, which restores the default behavior of using
the agent named `summarizer`.

Result:

```json
{
  "conversation": Conversation
}
```

Broadcasts:

- `conversation.changed` with `reason = "summary_settings_updated"`

### `conversation.set_agent_roster`

Replaces the ordered agent roster for a conversation and chooses which agent is
active for the next assistant turn.

Params:

```json
{
  "conversation_id": 100,
  "agent_ids": [1, 2],
  "active_agent_id": 2
}
```

Rules:

- `agent_ids` must contain at least one agent
- `active_agent_id` must be present in `agent_ids`
- agents are global definitions; this call updates per-conversation
  `AgentInstance`s

Result:

```json
{
  "agent_instances": [AgentInstance, ...]
}
```

Broadcasts:

- `workspace.changed` with `reason = "conversation_updated"`

### `agents.list`

Params:

```json
{"include_archived": false}
```

Result:

```json
{"agents": [Agent, ...]}
```

### `agents.get`

Params:

```json
{"agent_id": 2}
```

Result:

```json
{"agent": Agent}
```

### `agents.create`

Params:

```json
{
  "name": "Researcher",
  "description": "",
  "model": "gpt-5-mini",
  "response_profile": "fast",
  "reasoning_effort": null,
  "instruction_text": "Second-opinion specialist",
  "instruction_mode": "append",
  "temperature": 0.2
}
```

Result:

```json
{"agent": Agent}
```

Broadcasts:

- `workspace.changed` with `reason = "agent_created"`

### `agents.update`

Params:

```json
{
  "agent_id": 2,
  "name": "Researcher",
  "description": "",
  "model": "gpt-5-mini",
  "response_profile": "fast",
  "reasoning_effort": null,
  "instruction_text": "Second-opinion specialist",
  "instruction_mode": "append",
  "temperature": 0.2,
  "archived": false
}
```

Result:

```json
{"agent": Agent}
```

Broadcasts:

- `workspace.changed` with `reason = "agent_updated"`

### `agents.archive`

Params:

```json
{
  "agent_id": 2,
  "archived": true
}
```

Result:

```json
{"agent": Agent}
```

Broadcasts:

- `workspace.changed` with `reason = "agent_updated"`

### `agents.consult`

Private backend consultation between one agent and another. This does not create
an assistant turn by itself and does not mutate normal visible thread
continuation state.

Params:

```json
{
  "conversation_id": 100,
  "target_agent_id": 2,
  "task_text": "Give me a concise second opinion.",
  "caller_agent_instance_id": 6,
  "context_mode": "isolated"
}
```

`caller_agent_instance_id` is optional. `context_mode` must be one of:

- `isolated`
- `brief`
- `shared_transcript`

Result:

```json
{
  "consultation": {
    "conversation_id": 100,
    "caller_agent_id": 1,
    "caller_agent_instance_id": 6,
    "caller_agent_name": "Default",
    "target_agent_id": 2,
    "target_agent_name": "Researcher",
    "context_mode": "isolated",
    "model": "gpt-5-mini",
    "text": "Concise consult result",
    "response_id": "resp_...",
    "usage": {
      "input_tokens": 123,
      "output_tokens": 45,
      "total_tokens": 168
    },
    "status": "completed"
  }
}
```

### `conversation.start`

Backend-advertised tool for personal agents. It creates a fresh conversation,
places an agent-authored opening task in that conversation, sets the requested
personal agent as active, and optionally starts that agent's reply.

Tool params:

```json
{
  "title": "Research Spike",
  "target_agent": "Researcher",
  "task": "Investigate the latency issue and propose the safest first experiment.",
  "parent": "Linux / net",
  "additional_agents": ["Critic"],
  "include_self": true,
  "start_response": true
}
```

`parent` is optional. If omitted, the backend creates the conversation beside
the source conversation. `target_agent` may be an exact personal agent name or a
numeric agent id. `start_response` defaults to `true`.

The tool returns text containing the new conversation id, path, opening message
id, roster, and target response stream id when a response was started. It also
persists a `role = "tool"` receipt in the source conversation with
`content_structured_json.kind = "conversation_start"`.

### `agents.address`

Deliver an agent-authored task message into another conversation for a specific
agent participant there, or use `target_agent_ref = "@all"` to address all
eligible role-agent attendees in the destination room. This persists a visible
message in the destination conversation and returns structured delivery
metadata.

Params:

```json
{
  "source_conversation_id": 100,
  "target_conversation_ref": "Linux / net / firewall",
  "target_agent_ref": "qwen-agent",
  "task_text": "Write a script to list current TCP outgoing connections with destination country notes.",
  "caller_agent_instance_id": 6
}
```

`caller_agent_instance_id` is optional. `target_conversation_ref` may be
replaced with `target_conversation_id`. `target_agent_ref = "@all"` is scoped to
the destination conversation. It does not mean every registered agent globally.

Result:

```json
{
  "delivery": {
    "source_conversation_id": 100,
    "source_path_label": "Linux / orchestration",
    "caller_agent_id": 1,
    "caller_agent_instance_id": 6,
    "caller_agent_name": "Default",
    "target_conversation_id": 112,
    "target_conversation_title": "firewall",
    "target_path_label": "Linux / net / firewall",
    "target_agent_id": 9,
    "target_agent_instance_id": 14,
    "target_agent_name": "qwen-agent",
    "target_agent_is_active": false,
    "message_id": 845,
    "text": "Write a script to list current TCP outgoing connections with destination country notes.",
    "status": "delivered"
  }
}
```

When `target_agent_ref = "@all"`, `delivery.target_agent_name` is `"@all"`,
`target_agent_id` and `target_agent_instance_id` are `0`, and the destination
message has `content_structured_json.kind = "agent_address_all"`.

### `agent.address`

Role=`agent` connector clients use this backend RPC/tool to perform the same
visible cross-conversation handoff from an accepted `agent.response_requested`
turn.

Params:

```json
{
  "conversation_id": 100,
  "target_conversation": "Thinking room",
  "target_agent": "@all",
  "task": "Give one focused diagnostic suggestion.",
  "timeout_seconds": 60
}
```

`target_conversation` may be an exact conversation title, a slash-separated
workspace path, or a numeric conversation id. `target_agent` is required. Use an
exact agent name/label for one target, or `"@all"` for all eligible role-agent
attendees in the destination room.

Result:

```json
{
  "result": "Delivered @all task to top / Users / all / bill / thinking / Thinking room\n...",
  "delivery": AgentAddressResult,
  "address_all_result": {
    "target_kind": "role_agent",
    "timeout_seconds": 60,
    "requested": 1,
    "completed": 1,
    "responses": [
      {
        "request_id": "agentaddr_845_12",
        "target_user_id": 12,
        "target_login_name": "researcher",
        "target_display_name": "Researcher",
        "status": "completed",
        "response_message_id": 846,
        "text": "Focused contribution."
      }
    ],
    "timed_out": [],
    "finished_without_response": [],
    "dispatch_errors": []
  }
}
```

For `@all`, the backend posts one visible `role = "agent"` handoff message in
the target room, creates one accepted response request per eligible attendee, and
waits up to `timeout_seconds` for the first submitted replies. Eligible
attendees are registered role=`agent` users with `can_hear` membership in the
destination conversation; the requesting role-agent user is excluded.

Address reply request ids are prefixed with `agentaddr_`. Target agents should
treat these requests as addressed to them and submit a normal
`agent.response.submit` reply in the destination room. The backend does not
advertise `agent.address` back to these reply turns, so responders should not
route their answer back to the source room.

### `conversation.export_markdown`

Params:

```json
{"conversation_id": 100}
```

Result:

```json
{"markdown": "# Conversation export\n..."}
```

### `conversation.upload_file`

Upload text or base64-encoded file content to a connected executor by routing a
durable `write_file` request through the normal executor claim/result flow.

Params:

```json
{
  "conversation_id": 100,
  "filename": "spec.pdf",
  "content": "JVBERi0xLjcK...",
  "encoding": "base64"
}
```

If `path` is omitted, the backend falls back to `filename` and the upload lands
in the executor's current directory/root first. The model can then use
`create_directory` and `move_file` to reorganize it.

Result:

```json
{
  "tool_request": {
    "id": 438,
    "conversation_id": 100,
    "tool_name": "write_file",
    "status": "complete"
  },
  "result": {
    "path": "/workspace/docs/spec.pdf",
    "bytes_written": 24576,
    "encoding": "base64"
  }
}
```

### `metrics.get_snapshot`

Params:

```json
{}
```

Result:

```json
{
  "state": "ready",
  "title_text": "API today $0.12 · 14 req · 22.4k tok used",
  "detail_text": "Spend today: $0.12 | Requests: 14 | Tokens: 22400",
  "cost_amount": 0.12,
  "currency": "usd",
  "request_count": 14,
  "total_tokens": 22400,
  "error_text": null
}
```

Fallback local-only result:

```json
{
  "state": "local",
  "title_text": "API local today 3 req · 4.2k tok used",
  "detail_text": "Local app activity today | Requests: 3 | Tokens: 4200 | Org metric unavailable: ...",
  "cost_amount": null,
  "currency": "usd",
  "request_count": 3,
  "total_tokens": 4200,
  "error_text": "..."
}
```

### `chat.send`

Params:

```json
{
  "conversation_id": 100,
  "text": "Write a summary of this plan.",
  "identity_id": 12
}
```

`identity_id` is optional. Clients may send `identity_stable_id` instead. If
neither is supplied, the backend uses the current account's default core or
agent identity. Explicit identities must belong to the current authenticated
user and must not be disabled.

Behavior:

- auto-titles the conversation from the first user message when enabled
- persists the user message immediately
- broadcasts the user message to subscribed/invited connector agents
- does not create a backend assistant message or start a provider stream

Immediate result:

```json
{
  "conversation_id": 100,
  "user_message_id": 200,
  "user_message": Message
}
```

`chat.append_message` accepts the same params and returns the same shape.

Broadcasts to all clients:

- `conversation.changed` with `reason = "message_appended"`

Invited connector agents receive `chat.message` events for subscribed
conversations and may respond through the `agent.raise_hand` /
`agent.response.submit` flow. These events include `backend_tools`, the
backend-advertised conversation-scoped tools that the connector agent may
combine with its own local tools. Clients that need an explicit backend-managed
agent response should call `chat.respond_as_agent`.

Backend chat commands are intercepted before message persistence. Both
`chat.send` and `chat.append_message` accept the commands below.

Protocol version 27 adds:

```text
!help
```

The backend returns the current backend chat-command list plus known client-local
commands. The command text is not persisted as a public chat message and is not
broadcast to role-agent bots.

Successful command result:

```json
{
  "command": "help",
  "conversation_id": 100,
  "node_id": 25,
  "commands": [
    {
      "command": "!invite <botname>",
      "description": "invite an available role-agent bot into this conversation"
    }
  ],
  "local_commands": [
    {
      "command": "!join <path-or-id>",
      "description": "TUI: join a conversation before sending room messages"
    }
  ],
  "message": "Backend chat commands:\n  !help ..."
}
```

Protocol version 17 adds:

```text
!invite <botname>
```

The backend resolves `<botname>` against available role=`agent` sessions by
login or display name, requires the bot to support text responses and to be able
to access the conversation, then adds conversation membership with hear/speak
enabled and subscribes that bot account.

Successful command result:

```json
{
  "command": "invite",
  "conversation_id": 100,
  "node_id": 25,
  "target_user_id": 12,
  "agent": AgentRegistration,
  "membership": {
    "conversation_id": 100,
    "node_id": 25,
    "target_user_id": 12,
    "can_hear": true,
    "can_speak": true,
    "squelch": 0.5,
    "source": "chat_invite"
  },
  "subscription": ConversationSubscription,
  "message": "Invited Helper."
}
```

Invite command failures are normal request errors, so only the requesting client
receives them.

Protocol version 23 also accepts:

```text
!remove <botname>
```

The backend resolves `<botname>` against role=`agent` accounts currently in the
conversation by login or display name, including persisted memberships for bots
that are offline. The command removes the conversation membership, unsubscribes
the bot account, cancels pending raise-hands for that bot, and does not persist
the command text as a public chat message.

Successful command result:

```json
{
  "command": "remove",
  "conversation_id": 100,
  "node_id": 25,
  "target_user_id": 12,
  "target_login_name": "helper",
  "target_display_name": "Helper",
  "membership": {
    "conversation_id": 100,
    "node_id": 25,
    "target_user_id": 12,
    "can_hear": false,
    "can_speak": false,
    "squelch": 0.5
  },
  "subscription": null,
  "subscribed": false,
  "removed": true,
  "message": "Removed Helper."
}
```

Remove command failures are normal request errors, so only the requesting client
receives them.

Protocol version 22 adds a private inline command:

```text
!@<name> <message>
```

The backend resolves `<name>` against a registered role=`agent` already present
in the conversation, or a connected subscribed member of that conversation. The
command text is not persisted as a public chat message. For role-agent targets,
the backend creates an accepted private `AgentResponseRequest` with
`host_payload_json.kind = "private_agent_command"` and sends
`agent.response_requested` directly to the target agent. That request is omitted
from ordinary response-request snapshots except for the requester and target.

Successful private agent command result:

```json
{
  "command": "private_agent_message",
  "conversation_id": 100,
  "node_id": 25,
  "target_user_id": 12,
  "target_login_name": "helper",
  "target_display_name": "Helper",
  "response_request": AgentResponseRequest,
  "message": Message,
  "status_message": "Sent privately to Helper."
}
```

For connected human members, the result uses `command = "private_message"` and
the backend sends `chat.private_message` only to that target user's active
sessions. Missing, ambiguous, disconnected, or not-present targets are normal
request errors visible only to the requesting client.

When a role=`agent` client reconnects and calls `agent.register`, the response
includes `conversation_memberships` for persisted channel memberships that are
still visible to that agent. Each item includes the membership fields, the
`conversation_id`, and the current `subscription` payload when present. If a
restored subscription has unread updates, the backend also enqueues a
`chat.message` event to that agent with `reason = "subscription_replay"` and the
latest replayable chat message.

When an accepted response request is delivered to a role=`agent` connector
client, the `agent.response_requested` event also includes `backend_tools` with
the same backend-advertised tool schema shape.

### `chat.respond_as_agent`

Manually trigger the next assistant turn for a specific agent already present in
the conversation roster. This does not persist a new human message; it creates
the selected agent's streaming assistant message immediately and asks the model
to respond using the current transcript state.

Params:

```json
{
  "conversation_id": 100,
  "agent_id": 2
}
```

Immediate result:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "assistant_message_id": 201,
  "assistant_message": Message,
  "effective_config": EffectiveConversationConfig
}
```

Followed by async stream events: `chat.delta`, `chat.completed`,
`chat.cancelled`, or `chat.failed`, plus corresponding `conversation.changed`
reasons such as `chat_prepared`, `stream_delta`, `thinking_feedback`,
`agent_response_tool`, and `chat_completed`.

### `chat.summarize_agent`

Manually ask a specific agent already present in the conversation roster to
summarize its own work in the current conversation. This does not persist a new
human message; it creates a streaming assistant message from the selected agent
using summary-mode instructions. Backend executor tools are not exposed for this
summary turn.

Params:

```json
{
  "conversation_id": 100,
  "agent_id": 2
}
```

Immediate result:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "assistant_message_id": 201,
  "assistant_message": Message,
  "effective_config": EffectiveConversationConfig
}
```

Followed by the same async `chat.*` events as `chat.send`.

### `chat.generate_summary`

Generate a hidden conversation-level summary. If `agent_id` is omitted, the
backend uses the conversation's configured `summary_agent_id`; if that is also
`null`, it falls back to the global agent named `summarizer`. The summary agent
does not need to be in the conversation roster. The call starts a background
job, does not create a visible message, and stores the returned summary for
future prompt compaction.

Params:

```json
{
  "conversation_id": 100,
  "agent_id": 4
}
```

`agent_id` is optional and acts as a one-call override for the stored
conversation summary agent.

Immediate result:

```json
{
  "status": "started",
  "summary_job_id": "job-uuid",
  "conversation_id": 100,
  "through_message_id": 240,
  "effective_config": EffectiveConversationConfig
}
```

If a summary job is already running for the conversation, `status` is
`"already_running"` and the existing `summary_job_id` is returned.

Broadcasts:

- `conversation.changed` with `reason = "summary_started"`
- `conversation.changed` with `reason = "summary_updated"` when the summary is stored
- `conversation.changed` with `reason = "summary_failed"` if generation fails

### `chat.update_summary`

Edits both text fields for an existing hidden conversation-level summary. This
preserves the summary row's `through_message_id`, so future prompt compaction
uses the edited generated summary plus the edited manual appendix for the same
summarized snapshot. At least one of the generated summary or manual appendix
must be non-empty.

Params:

```json
{
  "conversation_id": 100,
  "summary_id": 9,
  "summary_markdown": "Edited generated summary.",
  "manual_append_markdown": "Edited manual appendix."
}
```

Result:

```json
{
  "summary": ConversationSummary
}
```

Broadcasts:

- `conversation.changed` with `reason = "summary_updated"` and
  `source = "manual_edit"`

### `chat.update_summary_append`

Updates the manual appendix for an existing hidden conversation-level summary.
This preserves the generated `summary_markdown` and the summary row's
`through_message_id`, so future prompt compaction uses the generated summary plus
the manual appendix for the same summarized snapshot. The appendix is preserved
when `chat.generate_summary` refreshes the generated summary text.

Params:

```json
{
  "conversation_id": 100,
  "summary_id": 9,
  "manual_append_markdown": "Manual durable notes to append to the generated summary."
}
```

Result:

```json
{
  "summary": ConversationSummary
}
```

Broadcasts:

- `conversation.changed` with `reason = "summary_updated"` and
  `source = "manual_append"`

### `chat.clear_history`

Debug/maintenance action that hides all currently visible message rows for a
conversation instead of deleting them. Hidden rows remain in the database with
`messages.hidden = 1`, but ordinary snapshots and prompt construction omit them.
The backend also clears stored remote response ids for the conversation's agent
instances and disables stored conversation summaries so future turns do not
continue prior hidden context.

The caller must be able to moderate the conversation.

Params:

```json
{
  "conversation_id": 100
}
```

Result:

```json
{
  "conversation_id": 100,
  "hidden_message_count": 12,
  "cleared_summary_count": 1,
  "cleared_response_id_count": 1
}
```

Broadcasts:

- `conversation.changed` with `reason = "chat_history_cleared"`

### `chat.stop`

Params:

```json
{
  "stream_id": "stream-uuid"
}
```

or:

```json
{
  "conversation_id": 100
}
```

Result:

```json
{
  "stopped_stream_ids": ["stream-uuid"]
}
```

### `tool.create_request`

Creates a durable remote tool request for a conversation. This is the backend
entry point that future provider integrations can also call internally.

Params:

```json
{
  "conversation_id": 100,
  "tool_name": "read_file",
  "arguments": {
    "path": "/workspace/project-a/README.md"
  },
  "request_message_id": null,
  "assistant_message_id": null
}
```

Result:

```json
{
  "tool_request": ToolRequest
}
```

Notes:

- creation is durable
- later routing to executor clients is filtered by:
  - hierarchy attachment and per-conversation enablement
  - advertised `supported_tools`
  - request/argument compatibility for that executor, including safe-root
    validation when applicable

### `tool.get_request`

Params:

```json
{
  "tool_request_id": 12
}
```

Result:

```json
{
  "tool_request": ToolRequest
}
```

### `tool.list_requests`

Params:

```json
{
  "conversation_id": 100,
  "statuses": ["pending", "timed_out"],
  "claimed_by_client_id": null,
  "only_matching_executor": false,
  "limit": 200
}
```

All params are optional.

Result:

```json
{
  "tool_requests": [ToolRequest, "..."]
}
```

### `tool.claim`

Claims a pending or timed-out tool request for the current registered executor.

Params:

```json
{
  "tool_request_id": 12,
  "lease_seconds": 30
}
```

Result:

```json
{
  "tool_request": ToolRequest
}
```

Failure semantics:

- if the request is already claimed, completed, errored, cancelled, or timed
  out in a conflicting way, the backend returns a specific error message that
  includes the current durable request state when available

### `tool.submit_result`

Completes a claimed tool request.

Params:

```json
{
  "tool_request_id": 12,
  "result": {
    "content": "file body",
    "path": "/workspace/project-a/README.md"
  }
}
```

Result:

```json
{
  "tool_request": ToolRequest
}
```

Failure semantics:

- if the request is no longer claimed by the submitting executor, the backend
  returns a specific error describing the current durable state rather than a
  generic claim failure

### `tool.submit_error`

Marks a claimed tool request as failed.

Params:

```json
{
  "tool_request_id": 12,
  "error_text": "Permission denied"
}
```

Result:

```json
{
  "tool_request": ToolRequest
}
```

Failure semantics:

- mirrors `tool.submit_result`
- if the request is already resolved or owned by another executor, the backend
  returns the current state in the error message when available

## Event Catalog

### `server.ready`

Returned once when a client session starts. In HTTP mode that means after
`POST /session/open`; in WebSocket mode it is the first text frame sent by the
server after connecting to `/ws?protocol_version=27`.

Data:

```json
{"client_id":"server-generated-id","protocol_version":27}
```

### `connector.request`

Delivered only to registered connector sessions. It asks the connector to handle
a workspace request for one of its registered nodes.

Data:

```json
{
  "request_id": "req-123",
  "method": "workspace.read_interface",
  "params": {
    "node_id": "config/network"
  }
}
```

The connector must answer with `connector.reply` on the same backend session.

### `settings.changed`

Broadcast to all clients after `settings.update`.

Data:

```json
{
  "settings": {
    "...": "same shape as settings.get"
  }
}
```

### `workspace.changed`

Sent whenever shared workspace state changes. The backend delivers it only to
clients that can currently see the referenced project, node, or conversation.

Current reasons include:

- `agent_created`
- `agent_updated`
- `project_created`
- `project_updated`
- `category_created`
- `category_updated`
- `conversation_created`
- `conversation_updated`
- `node_moved`
- `node_hidden_updated`
- `node_deleted`
- `node_restored`
- `remote_alias_updated`
- `remote_alias_cleared`
- `local_alias_created`
- `executor_registered`
- `executor_unregistered`

Typical payload:

```json
{
  "reason": "conversation_updated",
  "project_id": 1,
  "conversation_id": 100,
  "node_id": 25
}
```

Some reasons omit some IDs. Clients should code defensively.

### `workspace.visibility_changed`

Sent when a permission, role, or user-state change may alter the connected
user's visible tree. The payload is deliberately generic because the changed
node may have been hidden before the update.

Data:

```json
{
  "reason": "permission_added",
  "scope": "visibility",
  "requires_workspace_reload": true,
  "change_event_id": 42
}
```

Clients should refresh the workspace tree or the currently mounted branch when
this event arrives. If the payload includes `requires_auth_refresh`, refresh
authentication state as well; this is used for events such as `user_disabled`.

This event is a redacted invalidation, not a patch. It must not include the
node, project, conversation, path, or exact grant that caused the invalidation.

### `tool.requested`

Sent only to registered executor clients whose hierarchy attachment includes the
request conversation and whose advertised tool set plus safe/unsafe
capabilities allow that specific request.

Data:

```json
{
  "tool_request": ToolRequest
}
```

### `tool.created`

Broadcast to all clients when a tool request is created.

Data:

```json
{
  "tool_request": ToolRequest,
  "requested_by_client_id": "ui-client-id"
}
```

### `tool.claimed`

Broadcast to all clients when an executor claims a request.

Data:

```json
{
  "tool_request": ToolRequest
}
```

### `tool.completed`

Broadcast to all clients when an executor completes a request.

Data:

```json
{
  "tool_request": ToolRequest
}
```

### `tool.failed`

Broadcast to all clients when an executor reports a failure.

Data:

```json
{
  "tool_request": ToolRequest
}
```

### `tool.requeued`

Broadcast to all clients when a claimed request becomes claimable again, for
example because the executor disconnected or its lease expired.

Data:

```json
{
  "tool_request": ToolRequest,
  "reason": "lease_expired"
}
```

### `conversation.changed`

Broadcast to all clients as a lightweight hint that a conversation is mutating.

Current reason:

- `chat_prepared`
- `chat_completed`
- `chat_cancelled`
- `chat_failed`
- `agent_invited`
- `participants_updated`
- `executors_updated`
- `agent_addressed`
- `summary_started`
- `summary_updated`
- `summary_failed`
- `stream_delta`
- `thinking_feedback`
- `agent_response_tool`
- `tool_result`

Typical payload:

```json
{
  "reason": "stream_delta",
  "conversation_id": 100,
  "node_id": 25,
  "stream_id": "stream-uuid",
  "subscription_update_available": true,
  "subscription": ConversationSubscription
}
```

The subscription fields are present only for subscribed sessions where this
event made unread updates available.

For role=`agent` sessions, conversation-scoped broadcast events are additionally
gated by room attendance. The agent must either be subscribed to the
conversation or have `agent_conversation_membership.can_hear = true`.
Workspace visibility alone does not make an agent hear `chat.*`, `agent.*`, or
`conversation.changed` traffic for that room.

Recommended behavior:

- if that conversation is visible, debounce a `conversation.get_snapshot`
- do not assume the event carries the actual message delta

### `conversation.subscription.changed`

Targeted to connected sessions for the affected user when that user's
conversation subscription changes or is marked read.

Typical payload:

```json
{
  "reason": "conversation_subscribed",
  "conversation_id": 100,
  "node_id": 25,
  "subscribed": true,
  "subscription": ConversationSubscription
}
```

### `chat.message`

Delivered to registered role=`agent` sessions when a message is appended to a
conversation the agent is subscribed to or explicitly attending through
`agent_conversation_membership.can_hear = true`. Normal users should use
`conversation.changed` plus `conversation.get_snapshot`; `chat.message` is the
connector-agent event that drives unsolicited raise-hand decisions.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "message": Message,
  "reason": "message_appended",
  "agent_speaking": {
    "can_speak": true,
    "squelch": 0.5,
    "instruction": "Conversation squelch threshold: ..."
  },
  "agent_instruction": "Conversation squelch threshold: ...",
  "backend_tools": [
    {
      "name": "agent.address",
      "description": "Send a task into another conversation...",
      "parameters_json_schema": {"type": "object", "properties": {}}
    }
  ]
}
```

`backend_tools` contains backend-advertised conversation-scoped tools available
for that turn, such as `agent.address`.

### `chat.private_message`

Delivered only to the connected target user's active sessions when another
member sends `!@<name> <message>` to a human member of the same conversation.
The message is transient and is not part of `conversation.get_snapshot`.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "private": true,
  "target_user_id": 12,
  "sender_user_id": 7,
  "message": Message
}
```

### `chat.private_response`

Delivered only to the requester when a role=`agent` answers a private
`!@<name> <message>` command. The response is transient and is not part of
`conversation.get_snapshot`.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "private": true,
  "target_user_id": 7,
  "agent_user_id": 12,
  "response_request": AgentResponseRequest,
  "message": Message
}
```

### `agent.response_requested`

Delivered directly to the target registered role=`agent` session when the
backend accepts a direct response request or an accepted raise-hand request.
The target agent should answer with `agent.response.submit`.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "response_request": AgentResponseRequest,
  "agent_speaking": {
    "can_speak": true,
    "squelch": 0.5,
    "instruction": "Conversation squelch threshold: ..."
  },
  "agent_instruction": "Conversation squelch threshold: ...",
  "backend_tools": [
    {
      "name": "agent.address",
      "description": "Send a task into another conversation...",
      "parameters_json_schema": {"type": "object", "properties": {}}
    }
  ]
}
```

For `agent.address` reply requests, request ids start with `agentaddr_` and the
agent is already one of the addressed recipients. The responder should submit a
normal answer in that same destination room. The backend omits `agent.address`
from `backend_tools` for those reply turns to prevent handoff loops.

### `agent.response_request.created`

Broadcast when an agent response request is created.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "response_request": AgentResponseRequest
}
```

For normal user sessions, delivery follows conversation visibility. For
role=`agent` sessions, delivery also requires room subscription/attendance, and
targeted response-request lifecycle broadcasts are limited to the target agent,
requesting agent, or untargeted request visibility.

### `agent.response_request.updated`

Broadcast when a response request changes status, for example accepted,
declined, expired, or cancelled. The payload is the same shape as
`agent.response_request.created`.

### `agent.response_completed`

Broadcast when an agent submits a response message and the linked response
request is completed.

Data:

```json
{
  "conversation_id": 100,
  "node_id": 25,
  "message": Message,
  "response_request": AgentResponseRequest
}
```

### `chat.started`

Sent only to the initiating client after backend stream start.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "assistant_message_id": 201
}
```

### `chat.delta`

Sent only to the initiating client with partial assistant text.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "assistant_message_id": 201,
  "delta": "partial text",
  "message": Message
}
```

The `message` object is the backend’s persisted assistant message after the
latest append.

### `chat.progress`

Sent as a lightweight heartbeat during long reasoning, tool-use, or finalization
phases, even when no new text delta is available yet. Local assistant streams
send it to the initiating client; role-agent responses may also emit it from
`agent.response.status` as a transient conversation-visible progress update.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "assistant_message_id": 201,
  "phase": "thinking",
  "last_event_type": "response.created",
  "response_id": "resp_...",
  "elapsed_seconds": 7.2,
  "idle_seconds": 1.0
}
```

Current phases include:

- `starting`
- `thinking`
- `searching_web`
- `consulting_agent`
- `running_tools`
- `streaming`
- `finalizing`

### `chat.completed`

Sent only to the initiating client when the assistant message finishes.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "response_id": "resp_...",
  "message": Message
}
```

### `chat.cancelled`

Sent only to the initiating client when a stream is stopped.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "response_id": "resp_...",
  "message": Message
}
```

Important semantics:

- stop is not treated like a hard error
- the partial assistant message is preserved and persisted
- the backend clears the remote response linkage so the next send rebuilds from
  local history instead of trying to resume a cancelled remote thread

### `chat.failed`

Sent only to the initiating client when the backend marks the assistant message
as errored.

Data:

```json
{
  "stream_id": "stream-uuid",
  "conversation_id": 100,
  "response_id": "resp_...",
  "error": "Human-readable error text",
  "message": Message
}
```

## Effective Configuration Rules

The backend computes the request configuration in this order.

If `conversation.inherits_project_defaults` is `true`:

1. start from workspace defaults backed by the hidden `top` project
2. apply each category in the path from outermost to innermost
3. use the result for the send

If `conversation.inherits_project_defaults` is `false`:

1. use conversation overrides
2. fall back to workspace defaults where needed

Fields affected:

- model
- response profile
- explicit reasoning effort
- instruction text
- temperature

Then the active `Agent` overlay is applied on top of that base conversation
configuration.

The active agent can override:

- model
- response profile
- reasoning effort
- instruction text, using the agent's own `instruction_mode`
- temperature

If `conversation.apply_global_agent_instructions` is `true` and the shared
setting `agent_instructions` is non-empty, the backend prepends that
workspace-wide instruction block ahead of the resolved conversation/agent
instructions.

Current backend request policy:

- `chat.send` only appends the human message and notifies subscribed/invited
  connector agents
- backend-managed provider streams start from explicit response APIs such as
  `chat.respond_as_agent`, summary generation, or backend tool-triggered agent
  consultation
- the backend sends `tools=[{"type":"web_search"}]` and `tool_choice="auto"`
  when the active provider is `openai`, unless the resolved reasoning level is
  `minimal`
- when the resolved reasoning level is `minimal`, web search is omitted
- this is server policy, not something clients need to request explicitly

When the active provider is `ollama`:

- the backend uses Ollama's `/api/chat` API instead of OpenAI Responses
- `previous_response_id` is not used
- response retrieval is not available
- reasoning-effort features are not currently emulated
- if `OLLAMA_API_KEY` or `--ollama-api-key` is configured, the backend exposes
  `web_search` and `web_fetch` tools through Ollama tool calling and executes
  those tool calls server-side
- if a single tool round returns multiple read-only tool calls, the backend may
  execute them in parallel

Reasoning resolution:

- explicit reasoning effort wins
- otherwise response profile maps to a reasoning effort
- unsupported models omit the reasoning parameter in the OpenAI request

Category instruction behavior:

- `override` replaces the inherited instruction text accumulated so far
- `append` appends to the inherited instruction text with a blank-line separator

External provider tool behavior:

- `provider.external.tool_format` / `--external-tool-format` accepts:
  - `auto`
  - `native`
  - `openai_harmony`
  - `xml`
- `auto` keeps native structured tools when the external provider advertises
  them and otherwise auto-enables Harmony tool parsing for `gpt-oss*` model
  names, plus XML tool parsing for `nemotron*` model names
- Harmony mode decorates tool specs with `functions.<tool_name>` recipients and
  accepts Harmony-formatted tool calls in assistant text

llm-run provider behavior:

- the backend uses llm-run's `/v1/responses` and `/v1/responses/stream`
  protocol directly
- `provider.llm_run.base_url` / `--llm-run-base-url` selects the llm-run server
- tool calls use llm-run's native `requires_tool_outputs` continuation flow

vLLM provider behavior:

- the backend uses vLLM's `/v1/chat/completions` API directly
- `previous_response_id` is not used
- response retrieval is not available
- reasoning-effort features are not currently emulated
- `provider.vllm.tool_format` / `--vllm-tool-format` accepts:
  - `auto`
  - `native`
  - `openai_harmony`
  - `xml`
- `auto` prefers Harmony parsing for `gpt-oss*`, XML parsing for `nemotron*`,
  and native structured tools otherwise
- `provider.vllm.extra_body_json` / `--vllm-extra-body-json` is merged into each
  chat-completions request for vLLM-specific sampling or guided-decoding
  options

## Client Recommendations

For Android, iOS, or another UI, this approach should work well.

### 1. Keep one long-lived client session or WebSocket

Open one backend session per app session if possible. For HTTP clients, reuse
the returned `client_id` for all RPC calls and keep polling `/events` in the
background. For WebSocket clients, keep one `/ws` connection open and let it
carry both responses and async events.

### 2. Build around snapshots, not patch-only events

Good pattern:

- load workspace with `workspace.load`
- open a conversation with `conversation.get_snapshot`
- on `workspace.changed`, refresh the affected visible part of the workspace
- on `workspace.visibility_changed`, reload the workspace tree or branch without
  expecting IDs in the payload
- on `conversation.changed`, debounce `conversation.get_snapshot` if that chat is
  visible
- on reconnect, reload all visible state from snapshots

If you need fallback polling, prefer:

- `workspace.get_state_token`
- `conversation.get_state_token`

and only request the full snapshot if the token changed.

### 3. Use `chat.delta` only for explicit backend streams

For the client that started a backend-managed stream such as
`chat.respond_as_agent`:

- show the returned `assistant_message`
- apply `chat.delta` incrementally for smooth rendering
- reconcile with `chat.completed`, `chat.cancelled`, `chat.failed`, or a later
  `conversation.get_snapshot`

For other clients:

- rely on `conversation.changed`, `workspace.changed`, and
  `workspace.visibility_changed`
- fetch the canonical snapshot instead of trying to reconstruct another
  client’s stream delta locally

### 4. Handle disconnects as recoverable

If the app backgrounds, loses network, or reconnects:

- open a new client session or reconnect `/ws`
- wait for `server.ready`
- refetch `workspace.load`
- refetch `conversation.get_snapshot` for any open conversations

Do not assume an in-progress stream was lost. The server may have completed it
while the client was away.

### 5. Debounce refreshes

The backend already persists stream deltas. Another client can see frequent
`conversation.changed` events while a response is streaming. Debounce reloads
instead of fetching on every single event.

Practical mobile guidance:

- foreground visible chat: refresh every 200-500 ms while receiving
  `conversation.changed`
- background chats: wait for `workspace.changed` completion/failure or manual
  reopen

For idle fallback polling:

- poll `conversation.get_state_token` instead of `conversation.get_snapshot`
- poll `workspace.get_state_token` instead of `workspace.load`
- only fetch the heavier snapshot if the token changed

### 6. Expect plain string errors

Backend errors currently come back as:

```json
{"type":"response","id":"req-1","ok":false,"error":{"message":"..."}}
```

Surface that text directly in development builds. It is currently the main error
contract.

## Minimal Client Flow

### App startup

HTTP:

1. `POST /session/open` with `{"protocol_version":27}`
2. start polling `/events`
3. wait for or ignore `server.ready`
4. call `settings.get`
5. call `workspace.load`
6. render the tree

WebSocket:

1. connect `ws://127.0.0.1:8765/ws?protocol_version=27`
2. wait for `server.ready`
3. send `settings.get`
4. send `workspace.load`
5. render the tree

### Open conversation

1. call `conversation.get_snapshot`
2. render messages
3. keep listening for `conversation.changed`, `workspace.changed`, and
   `workspace.visibility_changed`

### Send message

1. call `chat.send`
2. render returned `user_message`
3. listen for connector-agent replies through normal conversation events
4. reconcile from `conversation.get_snapshot` if anything looks inconsistent

### Stop message

1. call `chat.stop` with `stream_id` or `conversation_id`
2. wait for `chat.cancelled`
3. refetch `conversation.get_snapshot` if needed

## Non-Goals of the Current Protocol

The current backend does not provide:

- TLS
- group/right management RPCs
- access-group permission enforcement
- explicit presence or typing indicators
- fine-grained subscriptions per conversation
- delta streams for non-originating clients
- backward-compatibility guarantees across arbitrary future versions

If building another client, code to this document and the live server together.
When in doubt, treat the server implementation as final authority and update this
document when the protocol changes.
