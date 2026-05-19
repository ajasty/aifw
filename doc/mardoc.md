# AI Workspace Architecture Overview

## The Big Idea

AI Workspace is a local-first platform for working with AI across chats, files, tools, external systems, and specialized assistants. It is designed around a simple premise: AI should not be trapped inside one chat window. It should live in a workspace, understand the surrounding context, use approved capabilities, and support multiple interfaces without losing the thread.

At a high level, the platform combines:

- a shared workspace where conversations, projects, files, and settings live;
- a backend that owns the durable state and orchestration;
- multiple user interfaces that can connect to the same workspace;
- model providers that can be swapped or combined;
- connector processes that bring in external systems;
- executor processes that perform approved work on behalf of AI workflows;
- agent identities that let specialized assistants participate in a controlled way.
- user-controlled identities that separate login authority from contextual presentation.

The result is closer to an AI operating layer than a single chatbot. It gives teams one place to organize work, connect context, delegate tasks, and keep a reliable record of what happened.

## Why It Matters

Most AI products start as a chat box. That works for simple questions, but it breaks down when work becomes ongoing, collaborative, tool-driven, or tied to real business systems.

AI Workspace is built for the next layer:

- persistent work instead of disposable prompts;
- shared context instead of isolated sessions;
- user-controlled tools instead of unlimited black-box automation;
- multiple model providers instead of vendor lock-in;
- local and private deployment options instead of mandatory cloud dependency;
- extensible connectors instead of one fixed product surface.

The architecture is meant to make AI useful inside real operating environments: engineering work, research, document handling, email workflows, knowledge management, multi-user collaboration, and eventually customer-specific business processes.

## Product Positioning

AI Workspace can be described as:

> A local-first, extensible AI workspace that connects conversations, tools, data sources, and specialized agents through one shared backend.

For business audiences, the key message is not "we built a chat client." The key message is:

> We built the foundation for controlled, auditable, multi-provider AI work inside a real workspace.

The platform gives users the convenience of conversational AI while preserving the structure businesses care about: permissions, records, context boundaries, tool control, deployment flexibility, and operational visibility.

## The Platform In Plain English

The system has one shared brain for workspace state and many possible faces.

Users may interact through a desktop app, a web app, a command-line client, or future interfaces. All of them connect to the same backend. That backend stores the workspace tree, conversations, messages, settings, connected agents, connected tools, and events.

Around that backend are pluggable processes:

- model providers generate AI responses;
- executors perform controlled tasks like reading files, writing files, or checking email;
- connectors bring outside systems into the workspace;
- agents participate as named AI collaborators.

This means the platform is not limited by any one UI, model provider, or data source.

## Architecture At A Glance

The main layers are:

1. Workspace layer: the durable record of projects, categories, conversations, files, settings, messages, agents, and permissions.
2. Orchestration layer: the backend server that coordinates chat, tools, events, model calls, and connected processes.
3. Interface layer: desktop, web, CLI, and future clients that give users access to the same workspace.
4. Capability layer: executors and connectors that safely extend what AI can see or do.
5. Intelligence layer: model providers and agents that reason over workspace context and produce responses.

Each layer has a clear job. That separation is the core strength of the architecture.

## Shared Backend

The backend is the platform's source of truth. It owns the durable workspace and coordinates the live system.

It manages:

- workspace hierarchy;
- conversations and messages;
- user identities and roles;
- agent definitions and participation;
- tool requests and executor results;
- model-provider routing;
- summaries and conversation state;
- event delivery to connected clients;
- storage through SQLite or MySQL.

Because the backend is shared, users can move between interfaces without losing state. A desktop app, web UI, headless tool, or future mobile client can all speak the same protocol and see the same workspace.

This is important commercially because it turns the product into a platform. New interfaces can be added without rebuilding the core.

## Local-First Storage

The default deployment is local-first. The workspace can run on a local machine with SQLite, while still supporting MySQL for more server-like deployments.

This gives the platform a useful range:

- individual local use;
- team or lab deployments;
- private network deployments;
- future hosted or managed deployments.

Local-first does not mean isolated. It means the user or organization can decide where state lives and what systems are allowed to connect.

## Multiple Interfaces

The desktop app is one interface, not the entire product. The web UI, CLI, and headless clients can connect to the same backend.

This matters because different workflows need different surfaces:

- desktop for rich daily work;
- web for lightweight access and broader distribution;
- CLI for automation and scripting;
- future mobile or embedded clients for specialized environments.

The shared protocol lets each interface become a view into the same workspace rather than a separate silo.

## Model Flexibility

The backend can route AI work through multiple model providers, including OpenAI, Claude, Ollama, vLLM, and external OpenAI-compatible services.

That provides several business advantages:

- customers can choose cloud or local models;
- sensitive workflows can use local inference;
- high-quality workflows can use frontier hosted models;
- cost-sensitive workflows can use smaller or self-hosted models;
- the platform is less dependent on any single vendor.

The model layer is intentionally modular. A model is a capability behind the workspace, not the product itself.

## Connectors

Connectors bring outside systems into the workspace. A connector can expose remote content, remote conversations, directories, documents, or service-specific data through a common workspace shape.

Examples already in the architecture include directory-style connectors and Discord-style browsing. The same pattern can apply to many systems:

- document repositories;
- team chat systems;
- issue trackers;
- email systems;
- internal knowledge bases;
- customer-specific data stores.

The business value is straightforward: the workspace can become the place where AI meets the organization's actual context.

## Executors

Executors are controlled worker processes. They let AI workflows request useful actions without giving the model unrestricted access to the machine or network.

An executor can advertise specific capabilities, such as:

- reading files;
- writing files;
- applying patches;
- searching text;
- reading documents;
- checking email;
- sending email;
- running approved build or git operations.

The backend tracks tool requests, claims, results, failures, and leases. That creates a safer and more auditable workflow than simply letting a model execute arbitrary actions.

For a business audience, executors are the controlled-action layer. They make AI useful while keeping boundaries visible.

## Agents

Agents are specialized AI participants. They can represent roles, workflows, expertise areas, or background assistants.

In the broader architecture, agents are not just prompts. They are named participants with configuration, model choices, instructions, and conversation state. They can be added to conversations, asked to summarize, consulted, or used as focused collaborators.

The emerging direction is to make agents more like managed participants:

- they have identity;
- they can be invited;
- they can be governed by permissions;
- they can use configured models;
- they can operate inside workspace context.

This lets the product support specialized assistants without hard-coding them into the backend.

## Identity Framework

The identity framework adds a second important distinction:

> Authentication is who is allowed into the system. Identity is how a person or agent presents inside a context.

A human user has a core identity and may create local child identities, or facets, for different parts of life and work. One person might use different identities for banking, shopping, work, social media, experimentation, or quasi-anonymous participation.

Those identities are not separate login accounts. They are controlled presentations owned by the same authenticated user. This lets the system preserve accountability locally while avoiding unnecessary linkage in normal participant-facing surfaces.

Each identity can carry its own browser/session boundary. That means cookies, local storage, and similar web state can be separated by persona. A banking identity does not need to share browser state with a social identity. A work identity does not need to leak into a shopping identity.

Agents fit the same model at a shallow level. A role-agent account has an agent identity that can appear in rooms, subscribe to conversations, and author messages. Agents do not get child facets yet, but using the same identity surface for humans and agents keeps the model simple.

The practical value is that a user can choose the right presentation for the situation:

- work without social context bleeding in;
- shop without using a work or social persona;
- interact with sensitive services under stricter identity policy;
- participate in public or semi-public rooms without revealing the core account;
- allow an agent to act as a named participant without pretending it is a human user.

## Identity Servers

An identity server is not a separate product. It is a normal AIFW backend server with an identity query interface.

This is important. It means every backend can be both:

- a workspace/chat server;
- an identity server for the identities it minted;
- a verifier for the exposure handles it is willing to attest.

An identity can be referenced by an opaque stable ID, and later by a server-qualified ID:

```text
server_id_or_addr:ident_7Jm...
```

Another server can query that identity server for safe public information: display name, public identity ID, kind, profile metadata, link policy, and exposure handles. It should not automatically receive the parent user, core identity, browser storage key, private exposure values, or local account graph.

That gives AIFW a clean federated identity shape. Identity knowledge stays with the server that owns it. Other servers can ask questions without needing a copy of the private account database.

## Exposures

Exposures are scoped claims that a child identity may carry from its parent user or core identity.

Examples include:

- `is_human`;
- `real_name`;
- `geo_location`;
- `citizen_of_us`;
- `core_id`;
- `email_address`.

The point is not to reveal everything. The point is to reveal only the fact that matters for the current interaction.

For example, a social identity may need to prove "this is a human" without revealing the human's legal name. A work identity may need to prove US citizenship for a job-related workflow without linking to shopping or social identities. A banking identity may need a stronger chain of trust, but it still does not need to expose unrelated personas.

The early implementation can use opaque server-side handles. Over time, those handles can become signed attestations, zero-knowledge proofs, or fully homomorphic encryption-backed verification. The design is intentionally compatible with stronger privacy technology later, but it does not depend on that complexity to start.

## Credentials

Credentials are third-party grants attached to an identity. A grantor such as Google, an employer, or a payment provider can issue JSON-shaped rights or authentication material to the core identity or to selected facets.

The important property is scope. A shopping facet can hold a shopping credential without giving that credential to social media. A work facet can hold an employer credential without linking it to banking. A core identity can keep a broader grant when that is intentional.

For now, credentials are private server-side JSON objects named from the grantor, such as `google`. Public identity queries do not expose them. Later, credentials can become exposure-backed claims or proof-bearing attestations.

There is also a practical account-level credential path for administration and agent management. A backend user row can carry private credential objects that are not included in ordinary session payloads. Admin-capable tools and selected connector agents can ask the backend for those credentials through a controlled lookup path, then decide whether an operation such as creating or modifying an agent should be allowed.

The current credential shape is intentionally simple, but it should not be the long-term authority model. At federated scale, plain names such as `google` or `agent-admin` are too weak as global identifiers. The stronger direction is domain-scoped opaque credential IDs, for example:

```text
admin.321.com:credential:<type>:sha3-256:<base64url-hash>
```

Longer term, credentials should be signed by the issuer over canonical payload bytes so they can be handed between servers and verified without a live backend lookup on every decision. That design needs issuer domains, subject, audience, expiry, key IDs, key rotation, revocation, and a migration path from today's server-side JSON credentials.

This can be bypassed for small local deployments and early admin flows. It becomes important when multiple organizations, identity servers, workspace servers, and agent systems need to trust claims across boundaries.

## Private Commands

The chat command `!@<name> <message>` sends a private inline message to a named participant without adding it to the public transcript.

For a present role-agent, the backend creates a private response request. The agent receives only the private command, effectively without the current transcript, and its answer comes back to the requester as a private inline response. For a connected human member, the backend sends a transient private message event only to that member.

This gives the user a quick way to ask a security or management agent to grant, revoke, or inspect identity-related state without polluting the current room or leaking the instruction to everyone present.

## Security Value

The identity framework improves security because it reduces unnecessary knowledge sharing.

Traditional account systems tend to collapse everything into one visible user identity. That is convenient, but it creates accidental linkage. A name, email address, cookie jar, location, writing context, shopping account, and work account all become easy to correlate.

AIFW's identity model gives the user and the backend more control:

- presentation identity is separated from login authority;
- child identities are private by default;
- browser storage can be isolated per identity;
- messages can show persona authorship without revealing the owner user;
- exposures make individual facts shareable without exposing the whole parent identity;
- credentials can be scoped to the identity that actually needs the grant;
- private commands let identity-management work happen without turning it into
  room-visible chat context;
- agents and tools can receive the active persona instead of the core account unless owner-level authority is required;
- a security assistant can review whether a bundle of exposed facts becomes identifying.

This is useful for individuals and for organizations. Individuals get practical privacy boundaries. Organizations get a clearer audit model: the backend can still know the accountable local user, while normal participant surfaces only see what the identity chose to reveal.

The security story is not magic anonymity. Behavioral correlation, reused names, reused emails, and external websites can still link identities. The value is that the platform stops leaking linkage by default and gives policy layers a place to intervene.

## Workspace Tree

The workspace is organized as a tree. Users can structure work into categories, conversations, aliases, mounted external sources, and related context.

This is more powerful than a flat chat list because it gives AI work a home:

- research can live under a research area;
- projects can have conversations, files, summaries, and tools nearby;
- external systems can be mounted where they make sense;
- defaults can be inherited through the tree;
- users can organize AI work the way they organize actual work.

The tree is also a foundation for future permission, delegation, and collaboration models.

## Federated Namespace DAG

The local workspace begins as a tree because trees are understandable to users. The broader architecture should grow into a graph of servers, namespaces, actors, mounts, and aliases.

In that model, human-facing paths are navigation labels. Stable object identity is authoritative. A path such as `Me/Agents/Researcher` should resolve through the current actor's view to a stable target node, identity, conversation, connector, or remote namespace. Renames and moves should update display paths without changing the object being referenced.

This matters once different servers and namespaces merge. A local workspace may mount:

- another workspace server;
- a remote identity server;
- a connector-backed document tree;
- an agent's home namespace;
- a project namespace owned by another organization.

The result is not one global tree. It is a directed graph of authority domains. Mounts and aliases place reachable objects into an actor's view, but they do not grant access by themselves. Every traversal still has to check the target's permissions, active delegation, or capability.

The hard design work is in traversal and invalidation:

- recursive traversal must have clear depth and boundary rules;
- cycle detection must prevent aliases and mounts from looping forever;
- first access to a remote namespace may need an explicit permission prompt;
- graph events need stable cross-shard identity;
- audit logs need to record which actor crossed which boundary and why;
- clients need safe invalidation when a mount appears, disappears, or becomes inaccessible.

This is the scaling shape behind the platform. AIFW can become a DAG of different servers and namespaces while still presenting each user with a coherent workspace.

## Event-Driven Collaboration

The backend sends events when workspace state changes. Clients use those events to refresh views, track conversation updates, and stay aligned.

This matters because the product is designed for more than one connected process:

- multiple user interfaces;
- executor clients;
- connector backends;
- agent connectors;
- headless automation.

The event model keeps the system live without requiring every component to own the full state.

Events should be treated as invalidation hints, not authority. A delivered event can tell a client that something may have changed, but the follow-up read must still go through normal resolution and permission checks.

The near-term backend already uses fanout with delivery-time visibility checks. Future work should make this more precise: branch-level invalidation, cross-shard event identity, event retention, persisted cursors for reconnecting clients, and redacted visibility invalidations when an access change could reveal a hidden node.

## Security And Control Philosophy

The architecture is built around controlled capability rather than unlimited autonomy.

Important principles:

- the backend owns canonical state;
- users and roles are explicit;
- tools are advertised by executors, not assumed by models;
- tool requests are tracked;
- connectors expose bounded views of external systems;
- model providers are configurable;
- local-first deployment is possible;
- future permission layers can be added without replacing the core.

This is the right direction for business use because trust matters. Users need AI to be capable, but organizations need to know what the AI could access, what it did, and where the records live.

Authentication should also become more formal. The current system can run locally and resume backend client sessions, but broader web and federated deployments need an OpenAuth-backed session model with real tokens, refresh behavior, logout semantics, and clear persistence rules. That keeps login authority separate from contextual identity while giving web clients a normal security boundary.

## Why This Architecture Scales

The system scales by adding processes and providers, not by stuffing everything into one application.

New model provider? Add or configure a provider backend.

New UI? Speak the shared protocol.

New data source? Build a connector.

New action capability? Build an executor.

New specialized assistant? Configure an agent.

New identity domain? Run or connect another identity-capable backend.

This is where identity servers become strategically powerful. Users and identities can be aliased across servers without forcing every backend to share one database. A workspace server can say, "this participant is `server_a:ident_123`," and query `server_a` when it needs safe public identity information or exposure verification.

That makes sharding straightforward:

- users can live on different backend servers;
- identity records can stay with the server that minted them;
- workspaces can reference remote identities by stable aliases;
- high-traffic communities can split identity, chat, connector, and tool load across backends;
- organizations can keep their own identity server while participating in shared or federated workspaces.

In practice, this makes the scaling ceiling extremely high. AIFW does not need one global user table or one monolithic workspace server. It can grow as a graph of backend servers, each authoritative for its own users, identities, workspaces, and connectors, while still allowing those objects to be referenced and queried across boundaries.

That modularity is what makes the architecture commercially interesting. It can grow into different markets, privacy models, federation models, and deployment scales without losing the central workspace concept.

## Example Customer Stories

An engineering team could use the workspace to discuss code, connect a repository executor, run controlled search and patch operations, and keep the conversation history tied to project context.

A research team could organize topics into workspace categories, connect document sources, summarize findings, and use different agents for synthesis, critique, or follow-up questions.

An operations team could connect email, internal documents, and workflow-specific executors so AI can help triage, draft, and coordinate without gaining unbounded system access.

A privacy-sensitive organization could run the workspace locally, use local models through Ollama or vLLM, and selectively connect only approved tools and data sources.

## Competitive Advantage

The architecture has several differentiators:

- local-first by default, but not limited to local use;
- multi-provider model support;
- shared backend for multiple clients;
- extensible connectors for external context;
- controlled executors for real work;
- persistent workspace organization;
- identity facets, exposure handles, and identity-server federation;
- path toward governed multi-agent collaboration.

Together, these make the platform more durable than a single chat UI and more adaptable than a single-provider AI assistant.

## The Near-Term Product Story

The near-term story is:

1. Give users a persistent AI workspace.
2. Let that workspace connect to different models.
3. Let it connect to real files, documents, and external systems.
4. Let AI request controlled actions through executors.
5. Let specialized agents participate where useful.
6. Let users choose contextual identities without multiplying login accounts.
7. Keep the records, permissions, and state in one backend.

That is a strong foundation for both individual productivity and business workflows.

## The Long-Term Vision

The long-term vision is an AI workspace where people, agents, tools, and external systems can collaborate through one governed environment.

The user should not have to choose between a smart chat experience and an operationally serious system. The architecture is designed to support both:

- approachable conversational interaction;
- structured workspace context;
- controlled automation;
- provider choice;
- private deployment;
- extensible integrations;
- user-controlled identities and exposure-scoped trust;
- auditable state.

In short: AI Workspace is a platform for doing real work with AI, not just talking to it.

## One-Sentence Version

AI Workspace is a local-first, extensible platform that connects conversations, models, tools, agents, identities, and business context through one shared workspace backend.
