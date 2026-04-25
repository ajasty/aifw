Change log for backend and client communication protocols to help migrate external clients.

## 16

- Added backend chat command handling for `!invite <botname>` through
  `chat.send` and `chat.append_message`.
- Successful invite commands add the target role=`agent` bot to the
  conversation, subscribe the bot account, and return a private command result
  instead of persisting the command as a chat message.
- Added `agent_invited` as a `conversation.changed` reason.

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
