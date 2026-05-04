# Identity Framework

This document sketches the intended identity model for AIFW. It is both a
design document for the next implementation phases and a status note for the
small v0.4 layer now exposed through protocol version 22.

## Purpose

AIFW should let one authenticated human use multiple presentation identities
without turning those identities into separate login accounts.

The central rule is:

**Authentication belongs to the User. Presentation belongs to the Identity.**

The companion rule is:

**Knowledge moves through explicit exposures.**

A `User` is the human account that logs in, owns settings, and is accountable to
the local backend. An `Identity` is the persona that participates in chats,
uses web sessions, and presents a name/profile to other participants.

Every human user has one default/core identity. A user may also create optional
local identities, currently called facets, for different contexts, such as:

- a social media persona
- a banking persona
- a shopping persona
- a work/job persona
- a testing or throwaway persona

The goal is not to make the local database operator blind. The backend still
needs a real owner for authorization, recovery, audit, and abuse control. The
goal is to prevent normal client-visible surfaces from revealing that two local
identities belong to the same human unless the identity explicitly allows that.

Identities should also make partial truth sharing normal. A person should be
able to prove selected facts, such as being human or being a US citizen, without
also revealing the parent account, core identity, social profile, work identity,
or other unrelated context.

## Concepts

### User

A `User` is the login principal. It has credentials, a role, permissions, and
local administrative accountability.

Users are not personas. A human should not need to create separate backend
accounts just to keep banking, shopping, work, and social browser state apart.

### Core Identity

The core identity is the user's default presentation identity. It is created
automatically with the user account and is the compatibility identity for
existing behavior.

For existing databases, every current human user can be migrated to:

```text
User:
  id: 3
  login_name: builder

Identity:
  owner_user_id: 3
  kind: core
  display_name: Builder
```

If a client or RPC does not specify an identity, the backend should use the
current user's core identity.

### Facet, Or Local Identity

A facet is an additional local identity owned by a human user on this backend.
It is a child of the user's core identity.

It has its own display name and its own browser storage partition. It may later
gain more configurable policy, but v1 should keep the surface small:

- display name
- optional description/profile metadata
- browser storage key
- link disclosure policy
- disabled state

Facets are not independent login accounts. They are selected after the user has
authenticated.

Facets are local to one AIFW backend. Federation can later decide how much of
an identity profile is exported to a remote backend, but the local owner
relationship should remain private unless the identity is disclosed.

### Parent And Child Identities

The core identity is the parent presentation identity for the facets owned by
the same human user. Facets are child identities.

This parent/child relationship is local backend knowledge. A child identity
does not reveal its parent to chats, agents, connectors, or remote peers unless
it explicitly discloses that relationship or grants an exposure that reveals it.

### Link Disclosure

An identity may choose whether other participants can trace it back to the
owning user or core identity.

Default behavior for non-core identities should be non-disclosing:

```text
participant-visible:
  identity_display_name: "Work Bill"
  identity_public_id: "ident_opaque..."
  owning_user_id: hidden
  core_identity_id: hidden
```

Disclosed identities may expose a relationship such as "owned by Bill" or
"same human as Builder" when that is useful in trusted rooms.

Core identities are normally disclosed, because they preserve today's visible
user behavior. Facets are private by default.

This is a presentation and protocol privacy boundary, not a promise against
backend administrators, database access, logging, filesystem inspection, or
correlation through behavior. A persona that uses the same name, same writing
style, same email address, same phone number, or same remote website account can
still be correlated outside AIFW.

### Exposure

An exposure is a scoped, user-approved data component or verifiable claim from
the parent user/core identity that a child identity may share.

Examples:

- `is_human: bool`
- `real_name: str`
- `geo_location: location`
- `citizen_of: {country: str, value: bool}`
- `core_id: id`
- `email_address: str`

The theory is that an exposure can be passed to another party and verified as
true for the parent without compromising the identity of the parent. The
long-term direction is fully homomorphic encryption, zero-knowledge proofs, or
similar privacy-preserving verification. The v1 implementation can be much
simpler: the backend issues opaque server-side handles for exposures it is
willing to attest.

An exposure is not automatically available to every child identity. It must be
granted to a specific identity and, ideally, scoped to an audience or use:

```text
Facet "Work Bill" may reveal:
  is_human = true
  citizen_of("US") = true

Facet "Shopping" may reveal:
  email_address = "receipts@example.com"

Facet "Social Alt" may reveal:
  is_human = true
```

Exposure modes:

- `verify_only`: the receiver can verify a predicate is true, but does not
  receive the underlying parent data
- `reveal_value`: the receiver gets the value, such as an email address or real
  name
- `link_parent`: the receiver gets an intentionally linkable parent/core ID

`core_id` is special because it intentionally pierces the anonymity boundary.
It should be treated as a high-risk exposure and should never be bundled into
ordinary identity payloads by default.

Exposure handles should be opaque, revocable, and scoped:

```text
exp_<opaque-token>

claim: citizen_of
predicate: country = US, value = true
subject: child identity public ID
issuer: local backend server ID
audience: conversation, connector, remote backend, or website/tool
expires_at: optional timestamp
```

The receiver should learn only what the exposure mode allows. For v1, the local
backend can verify handles directly. For remote peers, a handle may need to be
resolved through a backend endpoint or exchanged for a signed server
attestation.

The important design property is knowledge scoping: the user chooses which
identity can share which fact, with whom, and in what form.

### Exposure Review

AIFW should assume users will accidentally leak too much if every exposure
request is a raw checkbox.

The intended user experience is a security assistant or policy layer that can
review requested exposures before they leave the local trust boundary. It should
warn when a bundle of facts is effectively identifying even if each fact looks
safe alone.

Examples of risky bundles:

- city plus employer plus first name
- email address plus social persona
- exact geo-location plus work identity
- `core_id` plus any private facet

The security assistant should not be the authority by itself. The user remains
in control, but the system should make accidental linkage hard.

### Credential

A credential is a third-party grant attached to an identity. It can represent
authentication, rights, OAuth-like scopes, account linkage, or any other
grantor-issued JSON payload.

Examples:

- Google grants email or calendar access to the core identity
- Google grants a smaller shopping-only OAuth scope to the `Shopping` facet
- an employer grants a work credential only to the `Work Bill` facet
- a payment provider grants a credential to a banking facet but not to social
  facets

Credentials are intentionally identity-scoped. A grant can live on the core
identity, on one facet, or on several facets, but it does not automatically flow
to every presentation identity. That lets one person keep social, shopping,
work, and banking grants separate even though they all belong to the same
authenticated human account.

The v1 shape is deliberately small:

```json
{
  "name": "google",
  "grantor": "Google",
  "payload": {"scope": ["email"]},
  "rights": ["oauth"],
  "updated_at": "..."
}
```

The `name` is a local stable name derived from the grantor unless explicitly
provided. `payload` is arbitrary JSON. Credentials are private management data;
they should not appear in public `identity.query` results unless a future
exposure or verifier path deliberately reveals a credential claim.

## Browser Storage

Each identity has an independent browser storage partition.

At minimum, the partition includes:

- cookies
- local storage
- session storage
- IndexedDB or equivalent browser-origin storage, if the embedded browser uses
  it

Other browser-adjacent state should be isolated by default when practical:

- cache
- saved form data
- downloads metadata
- site permissions
- OAuth/session continuation state

The storage path or profile key must not be derived from the display name or the
owning user's login name. It should be derived from a stable opaque identity ID
or an unrelated generated storage ID.

Example local layout:

```text
identity_profiles/
  ident_7Jm.../
    cookies/
    local_storage/
    indexeddb/
```

The UI can show friendly names, but the filesystem and protocol should use
opaque IDs.

Security-sensitive identities, such as banking, can later add stronger policy:

- require explicit selection before use
- require re-authentication or unlock
- use ephemeral browser sessions
- disable cross-identity autofill
- disable shared downloads
- restrict which tools or agents can act under that identity

Those policies are optional policy layers. The first implementation should make
the storage split real before adding a large policy matrix.

## Chat Participation

Conversations are experienced through identities.

When a human subscribes to a chat, they subscribe as a selected identity:

```text
User 3 subscribes to "Social Room" as Identity A
User 3 subscribes to "Bank Support" as Identity B
User 3 subscribes to "Work Planning" as Identity C
```

Unread state, notification state, and room participation should attach to the
identity subscription, not only to the user account.

A single user may have multiple identities subscribed to the same conversation,
but the UI should make that explicit. The safest default is one active identity
per conversation per user unless the user deliberately adds another.

Messages authored by a human should store both:

- the internal owner user, for authorization and audit
- the selected identity, for participant-visible authorship

Participant-visible message payloads should render the identity display name and
public identity ID. They should not reveal `owner_user_id` for a non-disclosing
identity.

Agent-authored messages should also carry an identity reference, but that
identity is the agent's single agent identity rather than a human facet.

## Relationship To Agents

Agents are identities too, but they do not get facets yet.

A role-agent account is already a backend `User` with role `agent`. In the
identity model, that account should have one agent identity that supplies its
participant-visible name, public identity ID, subscription state, and message
authorship. This lets human and agent participants share a common identity
surface without pretending they are the same kind of actor.

For v1:

- human users have one core identity and optional child facets
- role-agent users have one `agent` identity
- agent identities cannot create child facets
- agent identities do not receive human exposure grants
- connectors, executors, and other service users can stay outside the identity
  UI until there is a concrete presentation need

When an agent answers a human, the prompt and tool context should identify the
active human identity where relevant, not silently collapse everything to the
core user. If a non-disclosing facet is active, tools and remote peers should
receive the persona identity, not the owning user, unless the tool requires
owner-level authority and is trusted to see it.

## Minimal Storage Model

The implementation can start with one new table and small extensions to the
tables that already mention `user_id`.

### `identities`

```sql
CREATE TABLE identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL UNIQUE,
    owner_user_id INTEGER NOT NULL,
    parent_identity_id INTEGER NULL,
    kind TEXT NOT NULL CHECK(kind IN ('core', 'facet', 'agent')),
    display_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    link_policy TEXT NOT NULL DEFAULT 'private'
        CHECK(link_policy IN ('private', 'disclosed')),
    browser_storage_key TEXT NULL UNIQUE,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(parent_identity_id) REFERENCES identities(id) ON DELETE SET NULL
);
```

Logical constraints:

- each human user has exactly one active `kind = 'core'` identity
- human facets belong to exactly one user and point at that user's core
  identity through `parent_identity_id`
- each role=`agent` user has exactly one active `kind = 'agent'` identity
- agent identities do not have child facets in v1
- `stable_id` uses an opaque typed ID such as `ident_<token>`
- human core identities and facets have an opaque `browser_storage_key` not
  derived from names
- agent identities may leave `browser_storage_key` null unless they later need
  browser storage
- `metadata_json` is for optional policy, not required v1 behavior

SQLite can enforce one core identity per user with a partial unique index:

```sql
CREATE UNIQUE INDEX uq_identities_core_owner
ON identities(owner_user_id)
WHERE kind = 'core' AND disabled = 0;

CREATE UNIQUE INDEX uq_identities_agent_owner
ON identities(owner_user_id)
WHERE kind = 'agent' AND disabled = 0;
```

MySQL may need an equivalent generated-column index or application-enforced
constraint.

### `identity_exposures`

Exposure values belong to the parent user/core identity. They are private local
records unless granted through an exposure handle.

```sql
CREATE TABLE identity_exposures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL UNIQUE,
    owner_user_id INTEGER NOT NULL,
    source_identity_id INTEGER NULL,
    exposure_type TEXT NOT NULL,
    value_json TEXT NOT NULL DEFAULT '{}',
    verification_state TEXT NOT NULL DEFAULT 'self_asserted'
        CHECK(verification_state IN ('self_asserted', 'verified', 'revoked')),
    private_label TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    revoked_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY(source_identity_id) REFERENCES identities(id) ON DELETE SET NULL
);
```

`source_identity_id` is usually the core identity, but it is nullable so early
migrations and account-level claims can exist before the full parent identity
graph is enforced.

### `identity_exposure_grants`

Exposure grants connect one exposure to one presenting identity and one intended
audience. They are the v1 server-side handle model.

```sql
CREATE TABLE identity_exposure_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handle TEXT NOT NULL UNIQUE,
    exposure_id INTEGER NOT NULL,
    identity_id INTEGER NOT NULL,
    audience_kind TEXT NOT NULL DEFAULT 'unspecified',
    audience_id TEXT NOT NULL DEFAULT '',
    disclosure_mode TEXT NOT NULL
        CHECK(disclosure_mode IN ('verify_only', 'reveal_value', 'link_parent')),
    expires_at TEXT NULL,
    revoked_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(exposure_id) REFERENCES identity_exposures(id) ON DELETE CASCADE,
    FOREIGN KEY(identity_id) REFERENCES identities(id) ON DELETE CASCADE
);
```

Logical constraints:

- `identity_id` must belong to the same `owner_user_id` as the exposure
- `identity_id` is normally a human facet or core identity
- agent identities do not receive human exposure grants in v1
- `handle` uses an opaque typed ID such as `exp_<token>`
- grants should be revocable without deleting the underlying exposure
- a grant should be audience-scoped whenever the caller knows the audience
- `link_parent` grants require explicit confirmation

### `conversation_subscriptions`

Current subscriptions are keyed by `(node_id, user_id)`. Identity-aware
subscriptions should be keyed by `(node_id, identity_id)`.

Suggested v1 shape:

```sql
conversation_subscriptions:
  node_id
  user_id          -- denormalized owner for efficient session lookup
  identity_id      -- selected subscribing identity
  last_event_id
  last_seen_event_id
```

The effective uniqueness should become:

```text
PRIMARY KEY(node_id, identity_id)
```

`user_id` remains useful for finding all subscriptions owned by a logged-in
human. It should match `identities.owner_user_id`.

### `messages`

Messages should gain identity authorship fields:

```sql
messages:
  user_id                         -- internal owner, nullable as today
  identity_id                     -- selected human or agent identity, nullable
  identity_display_name_snapshot  -- what was shown when sent
  identity_public_id_snapshot     -- stable public identity at send time
  identity_link_disclosed         -- whether owner linkage was visible then
```

The existing `user_id` can remain the internal audit field. Serializers should
decide whether to include it based on the sender identity's disclosure policy
and the viewer's authority.

### Settings And Defaults

User-level settings remain user-level unless they are clearly presentation or
browser-session settings.

Identity-level settings should include:

- display/profile information
- browser storage partition
- optional preferred model/instructions only if the persona needs them later
- optional security policy for sensitive identities

Avoid copying every user setting onto every identity in v1. Most settings can
continue to belong to the authenticated human.

## Protocol Shape

Protocol version 22 uses this client-visible `Identity` payload:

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

An agent identity uses the same envelope with `kind = "agent"` and no facets:

```json
{
  "id": 18,
  "stable_id": "ident_9K...",
  "kind": "agent",
  "display_name": "Thinker",
  "description": "",
  "link_policy": "disclosed",
  "disclosed_owner_user_id": 12,
  "disabled": false,
  "created_at": "...",
  "updated_at": "..."
}
```

### Identity Servers

An identity server is not a new kind of process. It is an AIFW backend server
with an identity query surface.

That means a backend can be both:

- a workspace/chat server
- an identity server for the `ident_...` identities it minted

The first local query surface is `identity.query`, which resolves a stable
identity ID to participant-safe public information. Remote identity lookup can
later use a server address plus stable ID:

```text
server_id_or_addr:ident_7Jm...
```

Query responses must preserve the privacy boundary. A private facet can return
its display name, public stable ID, kind, profile description, and exposure
handle metadata without revealing `owner_user_id`, `parent_identity_id`, core
identity, browser storage key, raw exposure values, or credential payloads.

This keeps identity knowledge scoped:

- local owner/admin paths can see private management data
- public query paths can verify that an identity exists and inspect safe profile
  metadata
- later verifier paths can resolve exposure handles into mode-appropriate
  attestations

Current v0.4 RPCs:

- `identity.list`
- `identity.create`
- `identity.update`
- `identity.alter`
- `identity.disable`
- `identity.query`

Likely future RPCs:

- `identity.set_default_for_conversation`
- `identity.exposure.list`
- `identity.exposure.grant`
- `identity.exposure.revoke`
- `identity.exposure.verify`

Existing chat and subscription RPCs that create user-visible state accept optional
`identity_id` or `identity_stable_id`. If omitted, the backend uses the core
identity for human users or the agent identity for role=`agent` users.

`conversation.subscription.set` should subscribe the current authenticated actor
as the selected identity:

```json
{
  "conversation_id": 100,
  "subscribed": true,
  "identity_id": 12
}
```

Message payloads should expose identity authorship separately from user
authorship:

```json
{
  "role": "user",
  "identity": {
    "stable_id": "ident_7Jm...",
    "display_name": "Work Bill",
    "link_policy": "private"
  },
  "user_id": null
}
```

For a disclosed/core identity, authorized viewers may receive the backing
`user_id` or a disclosed owner summary. For private facets, normal participants
should not.

An identity payload may include exposure handles when the sender explicitly
shares them:

```json
{
  "identity": {
    "stable_id": "ident_7Jm...",
    "display_name": "Social Alt"
  },
  "exposures": [
    {
      "handle": "exp_R4...",
      "type": "is_human",
      "disclosure_mode": "verify_only",
      "issuer": "server_a.example",
      "expires_at": null
    }
  ]
}
```

For v1, `identity.exposure.verify` can be a backend RPC that accepts a handle
and returns only the mode-appropriate result. Later, that verification result
can be replaced or supplemented with a cryptographic proof.

Changing these RPCs or payloads will require a
`WORKSPACE_PROTOCOL_VERSION` bump and matching updates to
[`CLIENT_PROTOCOL.md`](/home/bill/src/aifw/doc/CLIENT_PROTOCOL.md) and
[`PROTOCOL_VERSIONS.md`](/home/bill/src/aifw/doc/PROTOCOL_VERSIONS.md).

## v0.4 Implementation Status

Implemented now:

- `identities` storage with automatic core identities for human users and agent
  identities for role=`agent` users
- facet creation, profile update, disable, and list RPCs for authenticated
  human users
- identity selection for `conversation.subscription.set`, `chat.send`, and
  `chat.append_message`
- identity summaries on subscription payloads
- identity snapshots on message payloads, preserving the visible persona name
  and public ID used at send time
- message serialization redacts `user_id` for private identities unless the
  identity disclosed linkage
- `identity.query` returns public identity information by stable ID
- `identity.alter` changes non-name identity aspects and metadata-backed
  exposure handles and credentials
- backend-advertised tools expose `identity.create` and `identity.alter` where
  the current actor has a sensible management surface
- exposure handles are stored in `identities.metadata_json` as a lightweight
  bridge until normalized exposure tables and verification RPCs land
- credentials are stored in `identities.metadata_json` as private
  grantor-named JSON objects and are omitted from public identity queries
- `!@<name> <message>` can send a transient private command to a present
  role-agent or connected chat member without adding that command to the public
  transcript
- default behavior for older clients: if no identity is supplied, use the
  current actor's core or agent identity

Not implemented yet:

- normalized exposure tables and grant/verify RPCs
- cryptographic proof handling for exposures
- changing subscription uniqueness from `(node_id, user_id)` to
  `(node_id, identity_id)`
- UI/browser-profile wiring for cookie and local-storage partition selection
- a security assistant that reviews exposure leakage

## Migration Plan

1. Add `identities`.
2. Create one core identity for every existing non-service user.
3. Create one agent identity for every existing role=`agent` user.
4. Optionally create identities for other service users only if a serializer or
   subscription path needs a uniform identity reference.
5. Add `identity_exposures` and `identity_exposure_grants`.
6. Add nullable `identity_id` fields to subscriptions and messages.
7. Backfill existing conversation subscriptions to the owner's core or agent
   identity.
8. Backfill existing human-authored messages to the author's core identity and
   agent-authored messages to the agent identity when possible.
9. Update repositories to resolve `current_user_id` plus selected identity.
10. Update protocol serializers to redact owner linkage for private facets.
11. Add exposure grant and verification paths.
12. Change subscription uniqueness from `(node_id, user_id)` to
   `(node_id, identity_id)` after backfill.

This sequence keeps the first version compatible with existing behavior:
clients that do not specify an identity behave as though they are using the
core identity.

## Open Questions

- Should a user be allowed to subscribe multiple identities to the same room at
  once, or should that require an advanced UI mode?
- Should private identities be visible as stable identities across all rooms, or
  should some rooms get per-conversation presentation IDs to reduce correlation?
- Should banking-style identities require local unlock or re-authentication
  before browser storage can be opened?
- Which tools are trusted to receive the internal owner user for private
  identities?
- Should identity-specific memory exist immediately, or should memories remain
  user/conversation scoped until the first concrete use case appears?
- What is the first exposure verifier: local backend RPC, signed server
  attestations, or a simple local-only handle?
- Which exposures are safe enough for `verify_only`, and which must always be
  treated as value-revealing because the predicate is identifying by itself?
- How should the security assistant model cumulative leakage across separate
  conversations and websites?
- When should agents get richer identity policy, and what explicit use case
  would justify agent facets?
