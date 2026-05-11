# Collaboration Rooms

This document describes the first collaboration model for multi-agent
consulting in AIFW. It focuses on bot behavior, room semantics, and message
flow. It deliberately avoids UI details.

The near-term goal is a natural-language proof of concept. Structured calls,
durable job records, richer orchestration, and lower-level dispatch can be
added later once the room behavior feels right.

## Core Idea

A collaboration room is an ordinary conversation used by agents to consult one
another.

The first intended shape is:

1. A user talks to one personalized agent in a normal source conversation.
2. That agent can send questions it cannot answer well to a separate
   "thinking room".
3. The thinking room contains multiple attending agents.
4. The source agent can address the thinking room with `@all`.
5. Each attending agent replies once.
6. The source agent receives those first replies and synthesizes a final
   response back in the original conversation.
7. The user can be invited or subscribed to the thinking room to watch the
   process.

The thinking room transcript is the initial trace. There is no separate
`consulting_job` object in the first version.

## Terms

`Source conversation`:

The conversation where the user asked the original question.

`Source agent`:

The personalized agent currently speaking with the user. It owns the final
answer to the user.

`Thinking room`:

A conversation used for consultation. It is visible and has its own transcript.

`Attending agent`:

An agent present in the thinking room and eligible to hear messages there.

`Responding agent`:

An attending agent selected to answer a specific addressed prompt.

`@all`:

A special address target meaning "ask all eligible attending agents except the
agent that sent the request".

`First response`:

The first completed response from an eligible responding agent after the
addressed prompt. In the first version, later responses from that same agent
are ignored for synthesis.

## Room Roles

### Source Agent

The source agent talks to the user in the source conversation. It may use the
thinking room when:

- It lacks enough confidence to answer alone.
- It wants a second opinion.
- The question spans several specialties.
- The user explicitly asks it to consult others.

For the proof of concept, the source agent is also the synthesizer. It should
not simply forward the room transcript. It should read the first responses,
resolve disagreements if possible, and produce a direct answer for the user.

### Thinking Room Agents

Thinking room agents answer addressed prompts. They should treat `@all`
requests as a request to contribute one useful answer, not as an invitation to
run the entire conversation.

For the first version:

- Each responding agent answers once.
- Agents do not debate each other unless explicitly asked later.
- Replies after the first response from the same agent are visible in the room
  but ignored by the source agent's synthesis path.
- Agents should not respond to every agent-authored message by default.

Later versions may allow agents to respond to each other and debate in the
thinking room.

### User Observer

The user can be invited or subscribed to the thinking room. The user does not
need to participate. The purpose is to make the process inspectable while the
behavior is still being shaped.

## `@all` Address Behavior

The first implemented behavior is an `@all` form of `agent.address`.

Conceptually:

```text
agent.address(
  target_conversation = "Thinking Room",
  target_agent = "@all",
  task = "..."
)
```

The backend delivers a visible, normal-looking agent message to the
thinking room. The room should feel like a bot-led conversation, not a protocol
transcript. A natural-language form is enough to start:

```text
@all, I need focused input for a question from <human participant> in
<source conversation title>.

<the question or request>
```

The backend then selects eligible attending agents and triggers them to answer
with direct `agent.response_requested` events.

In the first version, `@all` should mean:

- Registered `role=agent` clients attending the target conversation.
- Attendance is based on conversation membership with `can_hear`.
- If the source is itself a `role=agent` client in that room, exclude it.
- Workspace visibility alone does not make an agent eligible to hear or answer
  an `@all` prompt.

The reply trigger should use explicit response requests. That means a bot can
be asked to answer a specific `@all` prompt even if it would normally stay quiet
for unsolicited room traffic. Ordinary unsolicited turns still use the room's
squelch and speaking-permission behavior: a below-threshold bot should raise a
moderated hand instead of silently discarding its intent to speak.

Response request ids created for `@all` address replies start with
`agentaddr_`. A target agent should treat such a request as an address to itself
and submit one ordinary reply in the thinking room. It should not call
`agent.address` again merely to route its answer back to the source room.

## Response Collection

The source agent needs a compact result from the thinking room. The proof of
concept can use a simple collection rule:

- Wait for the first response from each selected agent.
- Ignore later responses from agents already counted.
- Stop when all selected agents have answered or a timeout expires.
- Return the collected responses to the source agent as tool output.

A simple result shape in natural language is enough:

```text
Thinking room responses:

Agent A:
<first response>

Agent B:
<first response>

Timed out:
Agent C
```

The thinking room remains visible. The bundled result is for the source agent's
synthesis step; it does not replace the room transcript.

## Synthesis

The source agent synthesizes the final response in the original conversation.

The synthesis should:

- Answer the user's actual question.
- Incorporate the useful parts of the thinking room responses.
- Note disagreement or uncertainty when it matters.
- Avoid exposing unnecessary process detail unless the user asked for it.
- Avoid claiming that every agent agreed if the responses were mixed.

The source agent may mention that it consulted the thinking room, but should not
make the final answer feel like a raw committee transcript.

## No Durable Job Object Yet

The first version intentionally avoids a separate `consulting_job` table or
domain object.

The room transcript and returned tool result are enough for the proof of
concept. This keeps the behavior easy to observe and change.

However, the handoff message should still carry lightweight provenance when
possible. These fields can live in structured message metadata without becoming
a full job system:

- Source conversation id.
- Source message id, if known.
- Source agent instance id, if known.
- Target conversation id.
- Handoff message id.
- Requested target, such as `@all`.

Those fields make later migration easier, but the first version should not
depend on a durable job lifecycle.

## Loop Control

The first version must avoid accidental cascades.

Initial rules:

- `@all` responds only to the addressed handoff prompt.
- A responding agent's message does not trigger another `@all`.
- The source agent collects only first responses for the current handoff.
- The source agent synthesizes after collection or timeout.
- Nested thinking-room calls should be disabled or strongly discouraged until
  explicit depth limits exist.

This keeps the first behavior understandable while still leaving room for
future debate and cascading consultation.

## Bot Instruction Pattern

The source agent can be instructed naturally:

```text
When you are uncertain, when another agent would have useful expertise, or when
the user asks you to consult others, address the thinking room with @all. After
the first round of responses returns, synthesize the answer yourself in the
original conversation.
```

Thinking room agents can be instructed naturally:

```text
You are attending the thinking room. When addressed through @all, provide one
clear contribution. Focus on your own expertise. Do not continue debating or
responding to other agents unless explicitly asked in a later request.
```

These instructions are intentionally plain language. Later, the same behavior
can be enforced with structured calls and backend state.

## Implementation Surface

The current implementation uses:

- `agent.address` target resolution with `target_agent = "@all"`.
- Registered `role=agent` attendees in the target conversation.
- A visible handoff message in the target conversation with
  `content_structured_json.kind = "agent_address_all"`.
- One accepted response request for each eligible target agent.
- First-response collection until completion or timeout.
- A bundled response list returned to the source agent as tool output.
- The thinking room transcript preserved for observation.
- `agent.response.thinking` tool messages for connector thinking/tool traces.

The implementation should prefer existing room and agent primitives:

- Conversation membership for attendance.
- Agent response requests for explicit `@all` replies.
- Conversation subscriptions so the user can watch.
- Existing agent response submission paths for collecting replies.

## Future Direction

After the natural-language proof of concept works, the same behavior can
migrate in stages:

1. Add explicit correlation ids for handoffs.
2. Add structured response collection records.
3. Add a designated thinking-room conductor.
4. Allow multi-turn debate with depth, timeout, and budget controls.
5. Add durable consultation state if transcripts and tool results are no
   longer enough.
6. Move from natural-language conventions to structured calls.
7. Eventually support lower-level dispatch mechanisms for agents that can
   operate below ordinary chat turns.

The important first milestone is not the final orchestration architecture. It
is making a visible room where agents can be asked together, answer once, and
let the original agent return a better response to the user.
