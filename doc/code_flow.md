# Software Development Through File Executors

This document explains how software development work flows through the
file-executor path. It is based on `agent.log` plus the implementation in the
backend, agent connector, and executor modules.

In this repository the runnable file executor is `executors/file_executor.py`.
The log and UI often talk about "file executors" as a capability class: a
headless executor process that advertises file, repository-search, patch, and
optional command tools to conversations.

## What the Log Shows

The logged development session has three important actors:

- A role-agent connector running `linux-dev`, displayed as "Linux Development
  Agent". Its local instruction is to write code and directly make changes
  using the provided tools.
- A conversation-scoped executor named `raspberrypi`.
- The workspace backend, which brokers agent turns and executor tool requests.

The conversation snapshot in `agent.log` shows the `raspberrypi` executor
attached to the `rpi` conversation with:

- `allowed_roots`: `/home/bill/src/aifw`
- `scope`: `conversation`
- `unsafe_full_access`: `false`
- tools such as `apply_patch`, `write_file`, `list_files`,
  `search_code_lexical`, `read_span`, `read_file`, `repo_map`, and
  `symbol_lookup`

The same log then shows the connector placing those backend-advertised tools in
the Linux Development Agent system prompt. The model calls tools such as
`list_files`, `search_code_lexical`, `read_file`, and `apply_patch`. Tool calls
and results are persisted back into the conversation as tool trace messages.

One useful example in the log is a failed `apply_patch` call. The executor did
not just return "patch failed"; it returned structured recovery data containing
failed anchors, matching lines, nearby excerpts, the target file hash, and a
recommended next step. That lets the agent continue iterating instead of asking
the user to apply a patch manually.

## High-Level Flow

Software development through file executors is a controlled remote-tool loop:

```text
human request
  -> role-agent connector receives or raises a response request
  -> backend advertises tools from matching executor registrations
  -> model emits a tool call
  -> connector asks backend to create a durable tool_request
  -> backend routes the request to a matching executor
  -> executor claims, validates, executes, and submits result or error
  -> connector feeds result back into the model's tool loop
  -> agent continues inspect/edit/verify until final reply
```

The backend does not edit files directly. It owns registration, routing, leases,
auditing, and persistence. The executor process owns actual filesystem access.

## Main Components

### `executors/file_executor.py`

`FileExecutorToolRunner` implements the development-facing tools. It canonicalizes
tool names and dispatches to:

- file reads, writes, directory creation, moves, listing, stat, classification,
  text search, and patches
- repository-memory tools such as `repo_map`, `symbol_lookup`,
  `search_code_lexical`, `read_span`, `read_file`, `get_file_hash`,
  `reindex_file`, and `reindex_repo`
- optional `run_git` and `run_build` when started with `--enable git` or
  `--enable build`
- optional `exec_command` only when the executor is started with
  `--unsafe-full-access`

The logged executor advertised file and repository-memory tools, but did not
advertise `run_git`, `run_build`, or `exec_command`. That means the Linux
Development Agent could inspect and edit files, but build/test commands were
not available through that executor in the logged session.

### `executors/executor.py`

`BaseExecutorApp` is the shared headless executor runtime. It:

1. Parses target, root, auth, safe/unsafe, and prompt options.
2. Connects to the backend through `ExecutorJSONConnection`.
3. Authenticates as an executor-capable account.
4. Resolves the workspace target.
5. Calls `executor.register` with `allowed_roots`, `scope`,
   `target_node_id`, `unsafe_full_access`, and `supported_tools`.
6. Starts heartbeats to keep the registration and active tool leases alive.
7. Listens for `tool.requested` events.
8. Claims matching requests with `tool.claim`.
9. Calls the runner's `execute`.
10. Submits either `tool.submit_result` or `tool.submit_error`.

It can optionally prompt the local operator before running each request with
`--prompt`.

### `executors/tool_support.py`

This module defines canonical tool schemas and GPT-style aliases. For example:

- `file.write` is exposed as `write_file`
- `file.patch` is exposed as `apply_patch`
- `file.list` is exposed as `list_files`
- `git.exec` is exposed as `run_git`
- `build.exec` is exposed as `run_build`
- `shell.exec` is exposed as `exec_command`

`canonical_executor_tool_name` maps model-facing aliases back to canonical tool
names before dispatch.

The repository-memory tools are already model-facing names, so the logged agent
uses `search_code_lexical`, `read_span`, and `read_file` directly.

### `executors/repo_memory/`

The file executor embeds `RepositoryMemoryToolbox` for codebase-oriented
navigation. It gives the agent a development workflow that does not require
full-file reads up front:

- `repo_map` for fuzzy orientation
- `symbol_lookup` for declarations and definitions
- `search_code_lexical` for ripgrep-style literal searches
- `expand_neighbors` for nearby symbol graph traversal
- `read_span` for tight source ranges
- `read_file` as a fallback when the whole file matters

The backend intentionally suppresses the older `read_text_file` exposure when a
matching executor already advertises repository-memory `read_file`, so agents
prefer the repo-aware read path.

### `executors/agent_connector.py`

The agent connector hosts role agents such as `linux-dev`. For a response turn
it:

1. Receives `agent.response_requested` or raises its hand after a relevant chat
   message.
2. Loads the conversation snapshot.
3. Merges backend-advertised tools with agent-specific extra tools.
4. Adds tool-use guidance to the model prompt.
5. Runs the model in a tool loop.
6. Routes local connector tools, such as web search, inside the connector.
7. Routes backend tools by calling `tool.create_request` and polling
   `tool.get_request` until the executor completes, fails, or times out.
8. Submits the final agent response.

The log line that says "Backend-advertised tools" is produced from the same
backend tool payload that the connector passes to the model.

### `backend/json_server.py`

The backend exposes executor tools to agents and normal assistant streams based
on live registrations.

For role agents, `_backend_tools_payload_for_role_agent` adds:

- cross-conversation and identity tools when allowed
- known executor tools from `_list_known_executor_tools_for_conversation`

`_list_known_executor_tools_for_conversation` only exposes a tool when at least
one currently registered executor for that conversation advertises it. Tool
exposure is therefore capability-driven, not hardcoded into the agent.

When a connector calls `tool.create_request`, the backend stores a durable
`ToolRequest`, sends `tool.requested` to matching executors, and broadcasts tool
state changes. The backend also records final tool results as conversation tool
messages.

### `backend/services/tool_request_service.py`

`ToolRequestService` is the policy and routing layer. It checks:

- whether an executor targets the conversation
- whether it is enabled for that conversation
- whether it advertises the requested tool or an equivalent alias
- whether safe-mode path-like arguments stay under `allowed_roots`
- whether the tool is allowed for safe executors

Safe executors can handle standard file tools, repository-memory tools,
document-safe tools, and explicitly safe command classes such as `git.exec` and
`build.exec` when advertised. Unsafe executors bypass root and whitelist
enforcement and may expose shell execution.

## Detailed Request Lifecycle

### 1. Executor Startup

A file executor is started against a workspace target:

```bash
python3 executors/file_executor.py --root /home/bill/src/aifw --conversation-id 87
```

Safe mode is the default. If no `--root` is provided, the current working
directory becomes the allowed root. The executor can attach at conversation,
category, project, or global scope.

On startup the executor registers a payload like:

```json
{
  "name": "raspberrypi",
  "scope": "conversation",
  "target_node_id": 150,
  "allowed_roots": ["/home/bill/src/aifw"],
  "unsafe_full_access": false,
  "supported_tools": ["apply_patch", "read_file", "search_code_lexical"]
}
```

The backend stores this as an `ExecutorRegistration` and includes it in
conversation snapshots and the conversation `state_token`.

### 2. Tool Exposure To The Agent

When a user asks the Linux Development Agent to do code work, the backend sends
an agent response event containing tool schemas for the matching executor. The
connector turns that into prompt text like:

```text
Tools available to this connector turn: web_search, web_fetch, agent.address,
identity.alter, write_file, create_directory, move_file, apply_patch, ...

Backend-advertised tools: agent.address, identity.alter, write_file, ...
```

This is why the model can call `apply_patch` natively even though the actual
implementation lives in the external executor process.

### 3. Agent Tool Call

The model emits a tool call. For example:

```json
{
  "tool_name": "apply_patch",
  "arguments": {
    "patch": "*** Begin Patch\n*** Update File: voice/listen.py\n...\n*** End Patch"
  }
}
```

The connector sees that `apply_patch` is a backend tool, so it calls:

```text
tool.create_request(conversation_id, tool_name, arguments)
```

The backend creates a pending `ToolRequest` row with request metadata,
including the conversation, requested tool name, arguments, requester, and
message IDs.

### 4. Backend Matching And Claim

The backend sends `tool.requested` only to executors that match the request.
For the logged session, the `raspberrypi` executor matches because it is
attached to the conversation, advertises `apply_patch`, and the patch target is
inside `/home/bill/src/aifw`.

The executor receives the event, calls `tool.claim`, and the backend validates
again before marking the request claimed. Claims have leases renewed by
executor heartbeats. If an executor disconnects, claimed work can be requeued or
timed out instead of silently disappearing.

### 5. Local Execution

After claiming, the executor runs the tool locally.

For `apply_patch`, the base file runner:

1. Resolves all paths against the allowed roots.
2. Detects the app's `*** Begin Patch` format or standard patch format.
3. Snapshots target file text before changing it.
4. Applies the patch.
5. Returns changed paths, before and after hashes, line counts, and changed
   range previews.

For patch failure, it returns a structured diagnostic payload with recovery
anchors and excerpts. This behavior is visible in `agent.log` and is important
for autonomous code work: the agent can read the corrected span and retry.

For `write_file`, the executor writes full UTF-8 or base64 content and returns
the same changed-file summary style. For repo-memory reads, it resolves the path
under the repo root and returns indexed/search-oriented results.

### 6. Result Back To The Model

The executor submits either:

```text
tool.submit_result(tool_request_id, result)
```

or:

```text
tool.submit_error(tool_request_id, error_text)
```

The connector polls `tool.get_request` until it sees `complete`, `error`,
`timed_out`, or `cancelled`. On success, it serializes the result JSON and
feeds it back to the model as a tool result. The model can then decide to read
more files, patch again, write a new file, or produce a final response.

## Development Pattern In Practice

The logged Linux Development Agent follows the normal code-work loop:

1. Orient with `list_files`, `repo_map`, `symbol_lookup`, or
   `search_code_lexical`.
2. Read focused source using `read_span` or `read_file`.
3. Edit with `apply_patch` for focused changes, or `write_file` for new files
   and full replacements.
4. Use structured tool results to detect what changed.
5. Recover from patch failures using returned anchors and excerpts.
6. Continue until the code change is complete, then write a concise final
   message to the user.

Build and test execution is intentionally separate. It only appears when the
file executor advertises `run_build`, or when an unsafe executor advertises
`exec_command`. To let an agent run tests without full shell access, start the
executor with:

```bash
python3 executors/file_executor.py --enable build --root /home/bill/src/aifw --conversation-id 87
```

To let it inspect git state without a shell:

```bash
python3 executors/file_executor.py --enable git --root /home/bill/src/aifw --conversation-id 87
```

## Safety And Audit Properties

The file-executor design gives the agent real development capability while
keeping boundaries visible:

- Filesystem access is held by the executor process, not by the model.
- Safe executors must declare roots, and both backend and executor validate
  paths.
- Tool availability is advertised from live executor registrations, so a model
  cannot assume tools that are not currently connected.
- Every remote action becomes a durable `ToolRequest` with status, claimant,
  result, error, timestamps, and conversation metadata.
- Tool traces are visible in the conversation, which creates an audit trail for
  inspect and edit operations.
- Git, build, and shell access are opt-in capabilities rather than part of the
  default file editor surface.

The result is a software-development loop where agents can make actual changes
through controlled file tools, while the backend remains the broker and audit
system and the executor remains the only process with local filesystem power.
