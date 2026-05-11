# Memory And Model Context

This document covers conversation memory: persisted chat state, hidden
conversation summaries, and the context/tools sent to a model invocation. It is
not the repository-memory executor in `executors/repo_memory`.

Summary protocol shapes and RPCs are already documented in
`doc/CLIENT_PROTOCOL.md`. This file is the architectural flow that ties those
pieces together.

## 1. Global State: Chat In SQLite Or MySQL

The backend owns chat state through `backend.data.db.Database`. Runtime config
selects either SQLite or MySQL, and repository code uses the same query shape for
both; `ConnectionWrapper` translates SQLite-style `?` placeholders to MySQL
`%s`. `Database.initialize()` applies the base schema, migrations, and then the
base schema again so new columns and indexes are present.

The core persisted state for a chat is:

- `conversations`: one row per chat room. It links the chat to a project and
  workspace `tree_node`, stores configuration overrides, executor disablement,
  summary automation settings, and legacy remote conversation state.
- `messages`: the durable transcript. Rows store role, markdown content,
  human/identity snapshots, agent snapshots, structured metadata, and status.
  Normal user and assistant/agent turns live here.
- `agents`: global agent definitions: model, instructions, temperature,
  context window, and archive state.
- `agent_instances`: per-conversation agent roster entries. These choose the
  active agent and store per-agent provider state such as OpenAI
  `openai_response_id`.
- `conversation_summaries`: hidden compact state for prompt construction. These
  are not visible transcript messages.
- `tool_requests`: durable executor work queue and audit trail for remote tool
  calls routed to executor clients.

Normal chat append flow:

1. `chat.send` and `chat.append_message` append a user message through
   `ChatSessionService.append_user_message`.
2. The backend broadcasts `conversation.changed` and sends `chat.message` events
   to eligible role-agent connectors.
3. A normal send no longer starts a built-in assistant response. Backend-managed
   responses start through `chat.respond_as_agent`, `chat.summarize_agent`, or
   a role-agent connector response request.

Backend-managed assistant response flow:

1. `chat.respond_as_agent` prepares the selected agent response.
2. The service creates an empty streaming assistant message in `messages`.
3. The backend builds a `ProviderStreamRequest` and starts a worker thread.
4. Provider deltas are appended to the streaming assistant message.
5. On completion, the assistant message is marked `complete`, usage/timing
   metadata is stored, and an OpenAI response id is saved on the relevant
   `agent_instances` row when it can safely continue a remote thread.

The UI and remote clients do not need to infer freshness by reloading
everything. `ConversationService.get_state_token()` includes conversation,
message, summary, and agent-instance counters/timestamps so clients can cheaply
decide whether a full snapshot is stale.

## 2. Summaries

Hidden conversation summaries exist to keep long chats usable as model context
without replaying the entire transcript. A summary is durable compact state for
old turns; the newest raw turns remain visible so the model sees the recent
conversation texture directly.

### Stored Shape

`conversation_summaries` stores:

- `summary_markdown`: generated compact state.
- `manual_append_markdown`: operator-maintained notes that are appended to the
  generated summary during future prompt construction.
- `through_message_id`: the last message id covered by the generated summary.
- `created_by_agent_id` and `created_by_agent_name`: the summarizer identity.
- `status`: `complete` or `error`.
- `error_text`: diagnostic text for failed summary jobs.

`ConversationSummaryRepository.get_latest()` returns the newest complete row by
default. Error rows are persisted for diagnostics but are not active prompt
memory.

### Generation Flow

`chat.generate_summary` starts a hidden background job. It does not create a
visible message.

1. The backend resolves the summarizer agent:
   explicit `agent_id`, then `conversation.summary_agent_id`, then the global
   agent named `summarizer`.
2. `ChatSessionService.prepare_conversation_summary()` builds a summarization
   prompt using only model-visible messages.
3. The service preserves the latest four model-visible messages outside the
   generated summary. The `through_message_id` is the message just before that
   preserved tail.
4. At least five model-visible messages are required; otherwise there is
   nothing safe to summarize while still preserving the latest four.
5. If an existing summary is usable, the summarizer receives that summary plus
   only newer compressible messages. The manual appendix is intentionally not
   sent to the summarizer because it is operator-maintained and should not be
   rewritten by generated refreshes.
6. The backend appends a `[Conversation summary trigger]` user prompt and
   summary-mode instructions telling the model to return only durable summary
   text, not continue the task and not use tools.
7. `_run_conversation_summary_job()` invokes the provider with
   `allow_web_tools=False`, `backend_tools=[]`, and `previous_response_id=None`.
8. On success, a new complete `conversation_summaries` row is inserted. If no
   manual appendix was supplied, the repository preserves the latest complete
   summary's appendix on the new row.
9. On failure, an error summary row is inserted and `summary_failed` is
   broadcast.

The job lock allows only one summary job per conversation at a time. The backend
broadcasts `summary_started`, `summary_updated`, and `summary_failed` through
`conversation.changed`.

### Future Prompt Use

When preparing a normal agent response, `ChatSessionService` checks for the
latest complete summary. If one exists and has non-empty text plus a positive
`through_message_id`, the request context becomes:

1. A synthetic system message:

   ```text
   [Conversation summary through message N]
   <summary_markdown>

   [Manual appended summary]
   <manual_append_markdown>
   ```

2. Model-visible transcript messages newer than `through_message_id`.
3. The latest four model-visible messages, even if the summary claims to cover
   them.

Covered older messages are omitted from the model request. Model-visible means:
not `system`, not `tool`, not `error`, and not empty. Human and agent turns are
formatted with participant labels before being sent to the provider, so the
model can distinguish human input from prior agent-authored turns.

When a summary-backed prompt is used, OpenAI remote thread continuation is
disabled for that turn and the relevant `agent_instances.openai_response_id` is
cleared. The compacted prompt becomes the authoritative context.

### Manual Appendix

`chat.update_summary` edits both `summary_markdown` and
`manual_append_markdown` on an existing summary row while preserving
`through_message_id`.

`chat.update_summary_append` updates `manual_append_markdown` on an existing
summary row. It preserves `summary_markdown` and `through_message_id`. Future
generated summary refreshes carry the latest complete manual appendix forward
unless an explicit appendix is supplied.

### Auto-Compress

`conversations.auto_compress_enabled`,
`auto_compress_threshold_chars`, and `summary_agent_id` configure automatic
hidden summary refreshes. The current desktop chat window watches snapshots,
counts unsummarized compressible characters beyond the current summary, and
calls `chat.generate_summary` once the threshold is reached and no response is
running.

## 3. Context And Tool Inclusion For Model Invocation

Model invocation starts from a prepared session object. The important data sent
to providers is `ProviderStreamRequest`:

- `messages`: transcript context, either full model-visible transcript or
  summary plus unsummarized tail.
- `latest_user_text`: the current trigger text, used by providers that continue
  remote threads or need a final user turn appended.
- `instructions`: resolved agent/system instructions plus identity and tool
  guidance.
- `temperature`, `reasoning_effort`, and `context_window`: effective model
  settings.
- `previous_response_id`: OpenAI continuation state, only used when no summary
  compaction is active and the previous assistant turn is safe to continue.
- `backend_tools` and callbacks: backend-executed function tools for this turn.
- `allow_web_tools`: provider-local web search/fetch eligibility.

### Context Construction

`ConversationService` resolves the effective config from global settings,
project defaults, category settings, conversation overrides, the selected
agent's overlay, and optional global agent instructions.

`ChatSessionService` then builds model messages:

- persisted `system` and `tool` messages are not replayed as ordinary model
  context;
- error messages and empty messages are skipped;
- user/human turns become provider `user` messages;
- agent/assistant turns become provider `assistant` messages;
- content is wrapped with participant labels such as `[Human participant: ...]`
  and `[Agent participant: ...]`.

Provider adapters place that context differently:

- OpenAI Responses receives `instructions` separately and either the full
  `messages` list or, when continuing a remote thread, only `latest_user_text`
  plus `previous_response_id`.
- Ollama and vLLM prepend `instructions` as a system message and use chat-style
  `messages`.
- Claude sends instructions and persisted system messages through its system
  field, with non-system transcript messages as chat messages.
- External providers receive a structured payload containing messages,
  instructions, latest user text, metadata, and any tool outputs.

### Tool Inclusion

Summary-mode invocations do not expose backend tools:

- `chat.generate_summary` uses no backend tools and no provider web tools.
- `chat.summarize_agent` creates a visible assistant summary response, but its
  `response_mode="summary"` path also omits backend tools.

Normal backend-managed agent responses may include tools. The backend builds the
tool list per conversation and selected agent:

- `agent.consult` and `agent.instruct` when other participating agents are
  available in the same conversation.
- `agent.address` when cross-conversation handoff is permitted.
- identity tools based on the current authenticated user role.
- `web_image_search` when the instructions, agent name, or latest user text
  indicate a direct image/media request.
- executor-backed tools from registered executors that target the conversation,
  are enabled for it, and advertise the relevant capability.

When backend tools are exposed, `_augment_instructions_with_backend_tools()`
adds turn-specific guidance and model-appropriate tool-call formatting. Provider
adapters convert `ProviderFunctionTool` definitions into the transport shape
for OpenAI, Ollama, vLLM, Claude, or the external provider.

Tool results flow back into the active provider loop, not into future transcript
context:

1. The model emits a tool call.
2. The provider adapter calls the backend callback.
3. Inline backend tools such as identity changes, agent consultation, and image
   search execute immediately and persist an audit `role="tool"` message.
4. Executor-backed tools create or route a `tool_request`, wait for a matching
   executor result, and return the result text to the provider loop.
5. The provider continues with the tool result in its active in-memory loop and
   eventually emits final assistant text.

Persisted `role="tool"` messages are hidden from later prompt construction, so
they are audit and UI trace data rather than durable model memory. Ollama and
vLLM also run a narrow active-loop compaction step that drops older repeated
read/list tool call pairs for the same target; this is separate from hidden
conversation summaries and does not write a summary row.

### Role-Agent Connector Turns

Role-agent connectors receive `chat.message` and `agent.response_requested`
events with `backend_tools` payloads. The connector combines those backend
tools with its local web tools for that turn, adds a tool-context prompt, and
routes backend tool calls back through the workspace backend. Private direct
commands deliberately omit transcript context and tell the connector to rely
only on the private command text plus tools advertised for that turn.
