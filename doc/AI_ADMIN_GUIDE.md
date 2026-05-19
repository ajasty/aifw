# AI Admin Guide

This document explains the current workspace admin model to an AI agent.
It is practical operating guidance for the current implementation, plus enough
node topology context to avoid confusing paths, users, aliases, and authority.

Related design docs:

- [`NODE_GRAPH_SPEC.md`](/home/bill/src/aifw/doc/NODE_GRAPH_SPEC.md)
- [`schema.md`](/home/bill/src/aifw/doc/schema.md)
- [`CLIENT_PROTOCOL.md`](/home/bill/src/aifw/doc/CLIENT_PROTOCOL.md)

## Short Version

The workspace is a hierarchical tree of nodes. Users and agents see friendly
paths, but durable identity is moving toward stable opaque node IDs.

Current admin power exists in two temporary surfaces:

- `cli/admin_tool.py`, for local command-line admin operations.
- `executors/admin_executor.py`, for AI-callable admin operations inside a
  conversation.

The admin executor is intentionally privileged and temporary. Treat it like a
root maintenance console. It can change users, roles, passwords, permissions,
and remote aliases.

Do not assume a friendly path is authority. A path is navigation. Authority
comes from user role, access groups, explicit grants, and, for the temporary
admin executor, direct DB access through its backend config.

## Current Node Topology

The current implementation uses `tree_nodes` as the live tree.

Important fields:

- `tree_nodes.id`: local integer ID used by current DB/RPC calls.
- `tree_nodes.stable_id`: durable opaque ID like `node_<token>`.
- `tree_nodes.parent_id`: parent tree node, or `NULL` for backing project
  roots. The visible workspace roots are categories under the hidden `top`
  project root.
- `tree_nodes.node_type`: `project`, `category`, `conversation`,
  `remote_alias`, or `file`.
- `tree_nodes.title`: display segment used in human paths.
- `tree_nodes.metadata_json`: category settings and temporary alias metadata.
- `tree_nodes.access_group_id`: optional access group for node grants.

The intended long-term model separates human-facing aliases from durable node
identity. Current `tree_nodes.stable_id` is the first bridge toward that model.

### Virtual Node 0

Admin tooling treats node `0` as a virtual root called "everything".

It is not a real DB row.

Equivalent references:

```text
0
top
root
everything
all
id:0
node:0
```

Useful examples:

```bash
python3 cli/admin_tool.py --config config/backend.yaml list_nodes 0 --recursive
python3 cli/admin_tool.py --config config/backend.yaml dump_node 0 > everything.json
python3 cli/admin_tool.py --config config/backend.yaml dump_node "0/Dev" > dev.json
```

Restore cannot target `0` directly, because restore needs a concrete category
target. Use a path below an existing root or child category:

```bash
python3 cli/admin_tool.py --config config/backend.yaml restore_node "0/AI/Imported" < dev.json
```

## Human Views

A user may see a personalized root such as:

```text
Me
```

For Bill, `Me` is intended to be an alias to Bill's home area. Under it he might
see:

```text
Me/admin/admin
```

where the first `admin` is a category and the second `admin` is a conversation.

Do not treat `Me` as a canonical global path. It is a user-facing view. When
operating from the admin CLI, paths are resolved against the current tree, not
against a complete future actor-view resolver.

## Users And Roles

The current `users` table has roles:

```text
admin
agent
agent_connector
connector
executor
guest
user
```

Current role meaning:

- `admin`: can administer through backend APIs that require admin.
- `agent`: backend-login participant account managed directly or by an agent connector.
- `agent_connector`: can register externally hosted agent workers.
- `connector`: can dial in as a workspace connector and expose live nodes.
- `executor`: can register executors when auth is enabled.
- `user`: normal login user.
- `guest`: limited unauthenticated-style user.

User rows can also carry a private account-level `credentials` array. These are
JSON credential objects keyed by normalized `name` or `grantor`; they are not
included in normal user/session payloads. For now, read access is limited to
admin accounts through the `get_credentials` backend tool/RPC.

Connector-local agent accounts can also carry an `extra_tools` array. In
`agent-connector.yaml`, put it on an `agents:` entry to expose additional
backend-routed tools to that hosted agent at startup. For connector admin
agents, seed `get_credentials` there and have the agent check for an
`agent-admin` credential; writes should require `write_access: true`.

Executor registration currently requires role `admin` or `executor`, unless the
backend is running with no auth.

The temporary admin executor does not gain its DB mutation power from its login
role. Its DB mutation power comes from the database config it opens locally.
The login role only lets it register with the backend as an executor.

Recommended setup for the temporary admin executor:

```bash
python3 cli/admin_tool.py --config config/backend.yaml create_user admin-executor \
  --role executor \
  --password 'some-strong-password' \
  --name "Admin Executor"
```

Then run:

```bash
python3 -m executors.admin_executor \
  --config config/backend.yaml \
  --host 127.0.0.1 \
  --login admin-executor \
  --password 'some-strong-password' \
  --name "Admin"
```

Use `--host 127.0.0.1` locally even if the backend binds to `0.0.0.0`, because
`0.0.0.0` is a bind address, not the best client destination.

## Permissions

The current permission system uses access groups.

Rights names:

```text
visibility
browse
join
write
admin
moderate
ownership
```

CLI aliases:

```text
read  -> visibility,browse
view  -> visibility,browse
rw    -> visibility,browse,write
write -> write
owner -> all rights
full  -> all rights
all   -> all rights
```

Permissions are grants from a user-linked access group to a node-linked access
group. If a node has no access group, the admin tool creates one as needed.

Examples:

```bash
python3 cli/admin_tool.py --config config/backend.yaml add_perm bill "Me/admin" rw
python3 cli/admin_tool.py --config config/backend.yaml rm_perm bill "Me/admin" write
python3 cli/admin_tool.py --config config/backend.yaml list_perms "Me/admin"
```

AI rule: never assume a mount or alias grants permission. Mounts and aliases are
placement and naming. Permission is checked against the target.

## Update And Invalidation Events

Admin mutations should cause connected UIs to reconcile automatically.

The backend and admin tools use two event shapes:

1. Visible updates: `workspace.changed`
2. Redacted visibility invalidations: `workspace.visibility_changed`

Visible updates are used when the event can safely name a visible resource, for
example setting or clearing a remote alias:

```json
{
  "reason": "remote_alias_updated",
  "project_id": 1,
  "node_id": 25,
  "change_event_id": 42
}
```

Visibility invalidations are used when an admin action may make something appear
or disappear for a user, for example `add_perm`, `rm_perm`, `set_role`,
`enable_user`, or `disable_user`:

```json
{
  "reason": "permission_added",
  "scope": "visibility",
  "requires_workspace_reload": true,
  "change_event_id": 43
}
```

AI rule: treat these events as cache invalidation hints, not as proof of access.
After seeing an event, reload or query the canonical backend state before acting.

AI rule: never include hidden target paths, node IDs, project IDs, conversation
IDs, or exact grants in a visibility invalidation sent to ordinary clients. A
permission grant can refer to something the user could not previously see, and a
permission revocation can refer to something they can no longer see.

Current admin event behavior:

- `set_remote_alias`: emits `workspace.changed` with
  `reason = "remote_alias_updated"`.
- `clear_remote_alias`: emits `workspace.changed` with
  `reason = "remote_alias_cleared"` when an alias existed.
- `restore_node`: emits `workspace.changed` with `reason = "node_restored"`.
- `add_perm`: emits `workspace.visibility_changed` with
  `reason = "permission_added"` for the affected user when rights changed.
- `rm_perm`: emits `workspace.visibility_changed` with
  `reason = "permission_removed"` for the affected user when rights changed.
- `create_user`: emits `workspace.visibility_changed` with
  `reason = "user_created"` for the created user.
- `set_role`: emits `workspace.visibility_changed` with
  `reason = "user_role_changed"` for the affected user.
- `enable_user`: emits `workspace.visibility_changed` with
  `reason = "user_enabled"` for the affected user.
- `disable_user`: emits `workspace.visibility_changed` with
  `reason = "user_disabled"` and clients should refresh auth state.

## Aliases, Mounts, And Remote Aliases

There are two related ideas:

1. The intended graph model has mounts/aliases as first-class policy objects.
2. The current implementation has `remote_alias` nodes and legacy lazy remote
   alias metadata stored on `tree_nodes`.

### Intended Mount Rule

A mount places a target node under some actor's view. It points to target
identity, not target path.

Important invariant:

```text
mounts do not grant permissions
```

Accessing a mounted target still requires rights on the target.

### Current Remote Alias Rule

Current remote aliases are preferably stored as `tree_nodes` rows with
`node_type = "remote_alias"`. The endpoint still lives in:

```text
tree_nodes.metadata_json["remote_alias"]
```

Shape:

```json
{
  "host": "127.0.0.1",
  "port": 8766,
  "path": "/Shared",
  "label": "Shard"
}
```

Remote alias nodes can be placed under the workspace root or a category. A
remote alias is lazy: resolving it tells the UI/backend which host and port to
connect to. It does not copy the remote subtree locally. Local permissions
control the graft point; the remote backend controls access below it.

CLI examples:

```bash
python3 cli/admin_tool.py --config config/backend.yaml set_remote_alias "Me/Agents" remote-host 8765 \
  --remote-path "/Agents" \
  --label "Remote Agents"

python3 cli/admin_tool.py --config config/backend.yaml resolve_remote_alias "Me/Agents"
python3 cli/admin_tool.py --config config/backend.yaml clear_remote_alias "Me/Agents"
```

AI rule: recursive node dumping stops at alias boundaries. An alias node is
included, but children behind that alias are not traversed.

## Admin CLI

The local admin CLI is:

```bash
python3 cli/admin_tool.py --config config/backend.yaml <command>
```

Important commands:

```text
list_nodes [parent_node|0|top] [--recursive]
dump_db
restore_db [--replace]
dump_node <node_path> [--include-root] [--include-archived]
restore_node <target_path> [--replace]
migrate_node_ids
set_remote_alias <node_path> <host> <port> [--remote-path PATH] [--label LABEL]
clear_remote_alias <node_path>
resolve_remote_alias <node_path>
add_perm <user_path> <node_path> <permission_set>
rm_perm <user_path> <node_path> <permission_set>
list_perms [node_path]
list_users [--disabled]
create_user <login> --password PASSWORD [--name NAME] [--role ROLE]
create_connector <login> --password PASSWORD [--name NAME]
set_password <user_path> --password PASSWORD
set_role <user_path> <role>
enable_user <user_path>
disable_user <user_path>
```

Use `migrate_node_ids` if old databases are missing `tree_nodes.stable_id`:

```bash
python3 cli/admin_tool.py --config config/backend.yaml migrate_node_ids
```

## Admin Executor

The temporary admin executor is:

```bash
python3 -m executors.admin_executor --config config/backend.yaml --host 127.0.0.1 --name Admin
```

If auth is enabled:

```bash
python3 -m executors.admin_executor \
  --config config/backend.yaml \
  --host 127.0.0.1 \
  --login admin-executor \
  --password 'some-strong-password' \
  --name Admin
```

The admin executor registers globally. It is not attached only to
`Me/admin/admin`. Its tools can appear in conversations where global executors
are enabled and not disabled.

AI-callable tool names:

```text
admin_set_remote_alias
admin_clear_remote_alias
admin_resolve_remote_alias
admin_list_nodes
admin_dump_node
admin_add_perm
admin_rm_perm
admin_list_perm
admin_create_user
admin_set_password
admin_set_role
admin_enable_user
admin_disable_user
admin_list_users
```

Canonical dotted names also exist internally:

```text
admin.set_remote_alias
admin.clear_remote_alias
admin.resolve_remote_alias
admin.list_nodes
admin.dump_node
admin.add_perm
admin.rm_perm
admin.list_perm
admin.create_user
admin.set_password
admin.set_role
admin.enable_user
admin.disable_user
admin.list_users
```

### Admin Executor Tool Arguments

`admin_set_remote_alias`

```json
{
  "node_path": "Me/Agents",
  "host": "remote-host",
  "port": 8765,
  "remote_path": "/Agents",
  "label": "Remote Agents"
}
```

`admin_clear_remote_alias`

```json
{
  "node_path": "Me/Agents"
}
```

`admin_resolve_remote_alias`

```json
{
  "node_path": "Me/Agents"
}
```

`admin_list_nodes`

```json
{
  "parent_node": "0",
  "recursive": true,
  "include_archived": false
}
```

`admin_dump_node`

```json
{
  "node_path": "Me/admin",
  "include_root": false,
  "include_archived": false
}
```

`admin_add_perm` / `admin_rm_perm`

```json
{
  "user_path": "bill",
  "node_path": "Me/admin",
  "permission_set": "rw"
}
```

`admin_list_perm`

```json
{
  "node_path": "Me/admin"
}
```

`admin_create_user`

```json
{
  "login": "admin-executor",
  "password": "some-strong-password",
  "name": "Admin Executor",
  "role": "executor"
}
```

For a dial-in workspace connector, use `role: "connector"` and grant the
connector user `read,write` on the existing category it is allowed to mount
under. The connector announces its actual `mount_path` during
`connector.register`; the backend accepts it only if that connector login can
write to the requested parent.

`admin_set_password`

```json
{
  "user_path": "admin-executor",
  "password": "new-password"
}
```

`admin_set_role`

```json
{
  "user_path": "admin-executor",
  "role": "executor"
}
```

CLI-only credential seeding:

```bash
python3 cli/admin_tool.py --config config/backend.yaml add_credentials bill \
  '[{"grantor":"linux-dev","payload":{"role":"admin"}}]'
```

`admin_enable_user` / `admin_disable_user`

```json
{
  "user_path": "some-user"
}
```

`admin_list_users`

```json
{
  "include_disabled": true
}
```

## Node Dump And Restore

Node dumps are subtree JSON dumps.

Default behavior dumps only the selected node's children:

```bash
python3 cli/admin_tool.py --config config/backend.yaml dump_node "Me/admin" > admin.json
```

Include the selected node itself:

```bash
python3 cli/admin_tool.py --config config/backend.yaml dump_node "Me/admin" --include-root > admin.json
```

Dump everything below virtual node `0`:

```bash
python3 cli/admin_tool.py --config config/backend.yaml dump_node 0 > everything.json
```

Restore below a concrete root or child category path:

```bash
python3 cli/admin_tool.py --config config/backend.yaml restore_node "Me/imported" < admin.json
```

Replace existing target children first:

```bash
python3 cli/admin_tool.py --config config/backend.yaml restore_node "Me/imported" --replace < admin.json
```

Restore generates fresh `stable_id` values and clears copied `access_group_id`
values. This prevents old node identities and old permission groups from being
silently grafted into a new location.

## How An AI Should Operate

Before changing admin state:

1. Identify the concrete target node path or stable ID.
2. Prefer `admin_list_nodes` / `list_nodes 0 --recursive` or
   `admin_list_perm` style inspection
   before mutation.
3. State the intended mutation clearly.
4. For destructive operations, get explicit human confirmation unless the human
   directly asked for that exact operation.

Destructive or sensitive operations:

- `admin_disable_user`
- `admin_set_password`
- `admin_set_role`
- `admin_rm_perm`
- `admin_clear_remote_alias`
- `restore_node --replace`
- `restore_db --replace`

Do not reveal passwords in conversation summaries or logs. If a human provides
a password for a one-time operation, use it only for that operation.

Do not use the admin executor for ordinary file edits, code changes, or shell
commands. It is for workspace administration only.

## Current Sharp Edges

- The admin executor is temporary and intentionally overpowered.
- It registers globally, not under a single node like `Me/admin/admin`.
- The executor login role only authorizes registration; DB config supplies the
  actual admin power.
- `Me` is a user-facing view concept. Current admin CLI resolution is still
  based on current tree paths and IDs.
- Mounts as first-class policy objects are not fully implemented yet.
- Remote aliases are current implementation metadata, not full mount objects.
- Cycle detection for recursive aliases/mounts is deferred and remains a hard
  problem.
- Denied access is intended to resolve as `not_found` externally for now.
- Audit logging for denied/allowed path resolution is still TODO.

## Useful Recovery Commands

List tree:

```bash
python3 cli/admin_tool.py --config config/backend.yaml list_nodes 0 --recursive
```

Backfill stable node IDs:

```bash
python3 cli/admin_tool.py --config config/backend.yaml migrate_node_ids
```

List users:

```bash
python3 cli/admin_tool.py --config config/backend.yaml list_users --disabled
```

List permissions for a node:

```bash
python3 cli/admin_tool.py --config config/backend.yaml list_perms "Me/admin"
```

Start admin executor:

```bash
python3 -m executors.admin_executor \
  --config config/backend.yaml \
  --host 127.0.0.1 \
  --login admin-executor \
  --password 'some-strong-password' \
  --name Admin
```
