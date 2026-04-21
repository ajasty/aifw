# Node Graph, Actor Homes, and Mounts

This document describes the intended user/bot node graph model. It is a design
spec for the next graph layer, not a description of the current implementation.

## Purpose

The graph should let each actor work from a natural home view while the backend
keeps identity, permissions, and auditability tied to stable internal objects.

The central rule is:

**Human-facing paths are aliases. Stable node identity is authoritative.**

Paths such as `Me/Agents/Thinker` or `Workspace/Users/Categories/Developers/Bill`
are navigation affordances. They must not be treated as durable identity or as
authorization by themselves.

## Concepts

### Canonical Node

A canonical node is the durable object behind a graph location. It has a stable
internal ID and may have one or more human-facing paths that point at it.

The ID format is intentionally opaque. UUIDs would solve the stability problem,
but the preferred direction is a typed opaque ID backed by high-entropy random
bits, for example a 256-bit base64url token:

```text
node_<opaque-token>
actor_<opaque-token>
mount_<opaque-token>
cap_<opaque-token>
```

The exact encoding is not settled. The important constraints are:

- IDs are stable across renames and moves.
- IDs do not encode the current path.
- IDs are not meaningful to users.
- Display paths can be rebuilt from current graph metadata.

### Actor

An actor is a user or a bot/agent that can participate in the graph.

Each actor has a canonical home node where it belongs in the system graph:

```text
Workspace/Users/Categories/Developers/Bill
Agents/General/Thinker
```

Those paths are examples of canonical human-facing locations. The storage layer
still resolves them to stable actor and node IDs.

### Actor View

An actor view is the actor's personalized graph surface. It may contain ordinary
children and mount points.

For example, Bill's view can expose:

```text
Me -> Workspace/Users/Categories/Developers/Bill
Me/Agents/Thinker -> Agents/General/Thinker
```

`Me` is a user-facing alias to Bill's canonical home. `Me/Agents/Thinker` is a
mount owned in Bill's view whose target is Thinker's canonical node.

### Mount

A mount is a policy object that places an accessible canonical node under an
actor's view.

It is not a filesystem symlink and it is not a permission grant. It is a named
view object with a target node ID.

Minimum v1 shape:

```text
Mount:
  id: mount_<opaque-token>
  owner_actor_id: actor_<opaque-token>
  mount_parent_node_id: node_<opaque-token>
  mount_name: Thinker
  target_node_id: node_<opaque-token>
  created_by_actor_id: actor_<opaque-token>
  created_at: <timestamp>
  updated_at: <timestamp>
```

The mount target must be a canonical node ID, not another alias path. This keeps
renames and moved aliases from changing what the mount means.

## Permission Model

Mounts do not grant access.

To use a mounted target, the accessing actor must already have access to the
target through the target's own permissions or through an explicit active
delegation/capability.

For v1:

- The effective permissions are the permissions of the original target.
- A mount cannot broaden access.
- Read-only or reduced-permission mounts are intentionally deferred.
- Attempts to access an inaccessible target should return `not_found` to the
  caller for now.
- Internally, denied accesses should still be distinguishable from true missing
  targets once audit logging exists.

This means a mount is a convenience for placement and naming. Authority comes
from target permissions and explicit capabilities.

## Bot Delegation

Bots do not become the user they are assisting.

When a bot such as `Thinker` acts under Bill's tree, it acts with rights Bill
delegated inside Bill's scope. Separately, the bot may also have its own explicit
rights outside Bill's tree, similar to an application that has been granted
specific privileges.

Effective bot authority is the union of explicit active capabilities available
to that bot/session, not an implicit impersonation of Bill.

Example:

```text
Bill grants Thinker:
  read/write under Workspace/Users/Categories/Developers/Bill

System grants Thinker:
  read under Agents/General/Thinker
  execute capability for selected tools
```

In that session, Thinker can use both sets of rights, but each right must be
explicit and auditable.

## Resolution Rules

Resolution starts with an actor and a human-facing path.

Example:

```text
actor: Bill
path: Me/Agents/Thinker
```

Resolution:

1. Resolve `Me` in Bill's actor view.
2. Find the `Agents/Thinker` mount object below that view.
3. Read the mount's `target_node_id`.
4. Check Bill's current access to the target node.
5. Return the target node if access is allowed.
6. Return `not_found` if the target is missing or access is denied.

Pseudocode:

```text
resolve(actor, path):
  view_entry = resolve_actor_view_entry(actor, path)
  if view_entry is missing:
    return not_found

  if view_entry is mount:
    target = load_node(view_entry.target_node_id)
    if target is missing:
      return broken_mount
    if not can_access(actor, target):
      return not_found
    return target

  if not can_access(actor, view_entry.node):
    return not_found
  return view_entry.node
```

`broken_mount` is visible only where the viewer is allowed to see the mount
object itself. The UI should show a deleted target as a broken link with a red
outline.

## Alias and Lifecycle Rules

Aliases and mounts follow target identity, not target path.

If a target is renamed or moved, existing mounts continue to point at the same
target ID and the display path updates when rendered.

If a target is deleted, the mount is broken:

```text
mount: Me/Agents/Thinker
target_node_id: node_<deleted-token>
status: broken
```

The user-facing UI should render this as a broken link with a red outline.
Access through the broken mount resolves as `not_found`.

If the target still exists but the actor no longer has rights, access also
resolves as `not_found` for v1.

## Update And Invalidation Model

Graph changes are delivered to clients as invalidation hints, not as authority.
A delivered event never grants access to the referenced object; every follow-up
read still goes through normal resolution and permission checks.

There are two event families:

- **Update events** describe a visible object that changed. Example:
  `workspace.changed` with `reason = "node_moved"` and a visible `node_id`.
- **Visibility invalidations** describe a possible change to an actor's visible
  tree without naming the hidden object. Example:
  `workspace.visibility_changed` with `reason = "permission_removed"`.

Visibility invalidations are required for permission, role, user-state, mount,
or alias changes that may cause a node to appear, disappear, or become broken in
an actor view. They must be redacted:

```json
{
  "reason": "permission_added",
  "scope": "visibility",
  "requires_workspace_reload": true,
  "change_event_id": 42
}
```

The payload must not include the target path, target node ID, project ID, or
conversation ID when that information may reveal a hidden node.

V1 delivery rule:

1. Record one change event.
2. Fan it to connected sessions.
3. Check the receiving actor's current visibility at delivery time.
4. For ordinary visible updates, include visible local IDs.
5. For visibility changes, deliver only the redacted invalidation to affected
   actors, or to all authenticated actors for broad visibility changes.
6. On the next read, resolve the actor path again and return current state or
   `not_found`.

This keeps cache refresh fluid without making subscription state part of the
authorization model.

## System-Owned Areas

Top-level organizational areas such as:

```text
Workspace/Users
Workspace/Users/Categories
Agents
```

belong to the system. For now, read/write administration of these areas is
reserved for admin roles while the graph and rights model are being fleshed out.

Users may have full rights to their own canonical home area, such as:

```text
Workspace/Users/Categories/Developers/Bill
```

but that does not imply write access to the system-owned parent areas or sibling
actor homes.

## V1 Invariants

- Paths are user-facing aliases, not durable identity.
- Canonical nodes have stable opaque IDs.
- Mounts point to canonical node IDs.
- Mounts do not grant permissions.
- A mount target is checked against the target's own permissions at access time.
- Bots act through explicit delegated capabilities, not user impersonation.
- Denied access returns `not_found` externally for now.
- Deleted targets leave broken mounts visible to viewers who can see the mount.
- Update events are hints. Reads after an event must re-resolve identity and
  permissions.
- Permission and role changes use redacted visibility invalidations rather than
  leaking hidden node paths or IDs.
- System graph areas are admin-managed until the rights model is expanded.

## Deferred Work

- Define recursive mount traversal semantics.
- Add cycle detection for aliases, mounts, delegated views, and recursive graph
  traversal. This is the biggest hard problem in the model.
- Decide how mounted targets expose children and whether children can include
  further mounts from the target's own actor view.
- Add first-access permission prompts or checkpoints when traversal touches a
  node for the first time through a mount or recursive expansion.
- Add audit logs that record attempted path, resolved target ID, actor ID,
  session/delegation IDs, external result, and internal reason.
- Add support for reduced-permission mounts such as read-only mounts.
- Improve external handling of denied vs missing resources once the security
  model is ready to expose that distinction.
- Define lifecycle UI for moved, deleted, revoked, inaccessible, and archived
  targets.
- Define admin workflows for system-owned graph areas.
- Define the exact opaque ID encoding and migration path from current storage
  identifiers.
