Change log for backend and client communication protocols to help migrate external clients.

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
  request.
- Conversation-scoped broadcast events delivered to role=`agent` sessions now
  require the agent to be subscribed to the conversation or have
  `agent_conversation_membership.can_hear = true`; workspace visibility alone no
  longer makes an agent hear room traffic.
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
