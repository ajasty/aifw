Change log for backend and client communication protocols to help migrate external clients.

## 27

- Added the backend chat command `!help` through `chat.send` and
  `chat.append_message`. It returns a transient command-result payload with the
  current backend chat commands and known client-local commands, without
  persisting the command or broadcasting it to role-agent bots.

## 26

- Added `chat.clear_history`, a moderator-only debug action that hides current
  message rows, clears conversation summaries, and clears stored remote response
  ids so future turns do not continue hidden context.

## 25

- Added the personal-agent backend tool `conversation.start`. Backend-managed
  agents can create a new conversation, seed it with an agent-authored opening
  task, set the requested personal agent as active, and optionally start that
  agent's reply through the normal chat stream path.

## 24

- Added `agent.response.tool` so role=`agent` connectors can route tool call and
  tool result traces separately from model thinking. The backend persists these
  as `role = "tool"` messages with
  `content_structured_json.kind = "agent_response_tool_trace"` and broadcasts
  `conversation.changed` with `reason = "agent_response_tool"`.

## 23

- `TreeNode` payloads now include `hidden`, a boolean view of
  `metadata_json["hidden"]`.
- Added `workspace.set_node_hidden` for toggling the metadata-backed hidden
  flag on writable local nodes.
- Added the chat command `!remove <botname>` through `chat.send` and
  `chat.append_message`. The backend removes the target role=`agent`
  conversation membership, unsubscribes the bot account, and returns a private
  command result instead of persisting the command as a chat message.
- Added `agent.response.status` so role=`agent` connectors can send transient
  thinking/tool/finalizing/idle phase updates through the backend's
  `chat.progress` event path.

## 22

- `Identity` payloads now include a private `credentials` list on
  current-user management responses. Credentials are JSON objects named by
  grantor-derived local names; public `identity.query` responses return an
  empty credential list.
- `identity.create` can attach initial credentials, and `identity.alter` can
  replace, add/replace, or remove credentials by name.
- Added the private chat command `!@<name> <message>`. The backend resolves the
  target to a present role-agent or connected subscribed member, does not
  persist the command as a public chat message, and returns a transient private
  message payload to the requester.
- Role-agent private commands create accepted response requests with
  `host_payload_json.kind = "private_agent_command"`. The target receives
  `agent.response_requested` without transcript context, and
  `agent.response.submit` returns the reply to the requester through
  `chat.private_response` without appending a public message.
- Added transient `chat.private_message` and `chat.private_response` events.

## 21

- Added `identity.query`, a public identity-server lookup for local
  `ident_...` stable IDs that returns participant-safe identity information.
- Added `identity.alter` for changing non-name identity aspects, including
  metadata-backed exposure handles.
- `identity.create` now accepts `name` as the tool-friendly alias for
  `display_name` and can attach initial exposure handles.
- Backend-advertised tools now include `identity.create` for authenticated human
  sessions and `identity.alter` for human or role-agent sessions. Role-agent
  connectors route these tools back through the backend RPC interface.
- `Identity` payloads may include `exposures`. Current-user management payloads
  can include private values; public identity queries include only exposure
  handle/type/mode metadata.

## 20

- Added client-visible identities for human core identities, human facets, and
  role-agent identities.
- Added `identity.list`, `identity.create`, `identity.update`, and
  `identity.disable` for managing the current authenticated user's identities.
- `ConversationSubscription` now includes `identity_id` and an `identity`
  participant summary.
- `Message` now includes `identity_id`, an `identity` participant summary, and
  identity snapshot fields for the visible name, public ID, kind, and link
  disclosure state at send time.
- Message payloads for private identities redact `user_id` to `null`; disclosed
  identities keep owner linkage visible.
- `conversation.subscription.set`, `chat.send`, and `chat.append_message` now
  accept optional `identity_id` or `identity_stable_id`. If omitted, the backend
  uses the current account's default core or agent identity.

## 19

- Added the role-agent `agent.address` backend RPC/tool for visible
  cross-conversation handoff. It accepts `target_conversation`, `target_agent`,
  `task`, and optional `timeout_seconds`.
- `agent.address` with `target_agent = "@all"` now posts a normal visible
  agent-authored message in the destination conversation, then dispatches one
  accepted `agent.response_requested` request to each eligible registered
  role=`agent` attendee in that destination room. `@all` is scoped to that room,
  requires destination attendance/subscription, and does not target all
  registered agents globally.
- `@all` address replies use response request ids prefixed with `agentaddr_`.
  Target agents must treat the request as addressed to them and reply in the
  destination room. The backend does not advertise `agent.address` back to those
  reply turns, preventing response loops.
- Added `agent.response.thinking`, allowing registered role=`agent` clients to
  persist thinking/tool-call trace text as `role = "tool"` messages with
  `content_structured_json.kind = "thinking_feedback"` linked to a response
  request. Thinking/tool-result `conversation.changed` events now include the
  serialized tool message payload for direct UI updates.
- `agent.raise_hand` may include `score` and `squelch`. Below-threshold hands
  remain pending for moderation even when the agent has speaking permission;
  above-threshold hands can auto-start when speaking permission is present.
- Added `chat.update_summary` for editing both generated hidden summaries and
  manual appended summary notes while preserving the summary coverage point.
- Conversation-scoped broadcast events delivered to role=`agent` sessions now
  require the agent to be subscribed to the conversation or have
  `agent_conversation_membership.can_hear = true`; workspace visibility alone no
  longer makes an agent hear room traffic.
- Direct `chat.message` fanout to role=`agent` sessions now uses the same
  subscribed-or-can-hear rule, so human turns reach subscribed connector agents
  even when no explicit membership row exists.
- `agent_connector.heartbeat` may include `agent_login_names`, an aggregate
  roster of live hosted role-agent workers. The backend refreshes only those
  role-agent registrations; omitted registrations expire after
  `agents.registration_timeout_seconds`.

## 18

- `chat.message` and `agent.response_requested` events sent to role=`agent`
  connector clients now include `backend_tools`, a list of backend-advertised
  conversation-scoped tool schemas that the agent may combine with its
  connector-local tools.

## 17

- Changed `chat.send` to append and broadcast a user message without invoking
  the legacy active/default backend agent or starting a provider stream.
- Clients that need an explicit backend-managed agent response should use
  `chat.respond_as_agent`; invited connector bots participate through
  conversation membership and `chat.message` subscription events.

## 16

- Added backend chat command handling for `!invite <botname>` through
  `chat.send` and `chat.append_message`.
- Successful invite commands add the target role=`agent` bot to the
  conversation, subscribe the bot account, and return a private command result
  instead of persisting the command as a chat message.
- Added `agent_invited` as a `conversation.changed` reason.
- `agent.register` restores persisted conversation memberships in its response
  and replays a `chat.message` event for subscribed conversations with unread
  updates, using `reason = "subscription_replay"`.

## 15

- Added persistent per-user conversation subscriptions.
- `TreeNode` may include a `subscription` object for conversation nodes visible
  to the current user.
- Added `conversation.subscription.set` and
  `conversation.subscription.mark_read`.
- Conversation update events for subscribed conversations may include
  `subscription_update_available` and the refreshed `subscription` payload.

## 14

- Added writable remote file support through `workspace.write_file`.
- Directory connector writes are opt-in with `--writable` and support
  `workspace.write_file`, `workspace.create_category`,
  `workspace.update_category_settings`, `workspace.move_node`, and
  `workspace.delete_node`.

## 13

- Added connector-backed interface file uploads:
  `workspace.begin_interface_upload`,
  `workspace.upload_interface_file_chunk`,
  `workspace.finish_interface_upload`, and
  `workspace.cancel_interface_upload`.
- Added the `file` interface field widget descriptor shape with JSON state,
  base64 JSON chunks, connector refusal, and connector throttle support.
- Added connector-announced mount placement fields on `connector.register` and
  `connector.heartbeat`: `mount_path`, `mount_parent_path`,
  `mount_parent_node_id`, `mount_parent_id`, `mount_title`, and returned
  `mount_parent_id`/`mount_path`. The backend resolves the parent as the
  connector user and requires `write` permission.
