# AI Workspace Client

A local-first desktop chat client and workspace manager built with PyQt6.

The project now also includes a reusable backend library and a JSON server so
multiple UIs can share the same SQLite-backed workspace state.

The codebase is now split into clearer internal pieces:

- `lib/workspace_protocol/`: shared data contracts and JSON codec helpers
- `lib/workspace_transport/`: shared Qt/headless HTTP transport clients
- `backend/`: backend server and orchestration
- `backend/data/`, `backend/models/`, `backend/llm_backends/`: backend persistence,
  data aliases, and model provider integrations
- `ui/`: desktop GUI, app bootstrap, rendering helpers, browser extension assets,
  and UI-side services
- `executors/file_executor.py`: headless file/repo executor client
- `executors/document_executor.py`: headless structured document executor client
- `executors/email_executor.py`: headless IMAP/SMTP email executor client
- `cli/chat_once.py`: headless one-shot chat CLI
- `cli/tui_client.py`: IRC-style terminal client for the shared backend

The backend LLM connector is now modular. It can speak to either:

- OpenAI Responses
- Claude Messages
- Ollama `/api/chat`
- vLLM `/v1/chat/completions`

The desktop app now talks to that backend server by default. On launch it will:

1. try to connect to the local backend server on `127.0.0.1:8765`
2. auto-start it if needed
3. use the HTTP JSON transport for workspace/chat operations

## Requirements

- Python 3.11+
- `PyQt6`
- `PyQt6-WebEngine`
- `openai`
- `anthropic`

## Run

From this directory:

```bash
python3 -m ui.app.main
```

The desktop client uses the backend server under the hood; it is no longer the
primary owner of workspace logic.

The shared protocol/transport layers are designed so additional clients can
reuse the same wire contract without importing the whole GUI.

## Run The Terminal Client

The TUI client connects to a running backend and lets you browse and join
conversations from a terminal:

```bash
python3 -m cli.tui_client 127.0.0.1:8765 bill
```

Inside the client:

```text
!list
!list Me / Research
!join Me / Research / Daily
```

Normal text is sent to the joined conversation. Use `!request` to trigger the
conversation's active backend-managed agent when needed.

For script-style use, `--channel` selects a conversation without opening the
interactive picker. Combine it with `--send-message` to post once, `-` to read
stdin until EOF, or `--follow` to print new channel activity to stdout:

```bash
python3 -m cli.tui_client 127.0.0.1:8765 bill --channel "Me / Research / Daily" --send-message "hello"
printf 'multi\nline\n' | python3 -m cli.tui_client 127.0.0.1:8765 bill \
  --channel "Me / Research / Daily" --send-message -
python3 -m cli.tui_client 127.0.0.1:8765 bill --channel "Me / Research / Daily" --follow
```

Backend runtime settings now live in a YAML file under the app data directory.
On Linux the default path is typically:

```bash
~/.local/share/BaseUtils/OpenAI Workspace Client/backend-config.yaml
```

That file controls things like:

- backend host and port
- SQLite vs MySQL
- default provider selection
- enabling one or more providers at the same time
- provider-specific URLs and limits
- optional backend log path

Example:

```yaml
server:
  host: "127.0.0.1"
  port: 8765

database:
  backend: "sqlite"
  sqlite_path: "/home/you/.local/share/BaseUtils/OpenAI Workspace Client/workspace.sqlite3"

provider:
  kind: "openai"
  enabled:
    openai: true
    ollama: true
    external: false
    llm_run: false
    vllm: false
    claude: false
  ollama:
    base_url: "http://127.0.0.1:11434"
  external:
    base_url: "http://127.0.0.1:8080"
    tool_format: "auto"
  llm_run:
    base_url: "http://127.0.0.1:9596"
  vllm:
    base_url: "http://127.0.0.1:8000"
    tool_format: "auto"
    extra_body_json: "{\"top_k\": 40}"
  claude:
    api_key: ""
    max_tokens: 8192
```

When multiple providers are enabled, use explicit model names such as
`openai:gpt-5`, `ollama:qwen3:8b`, or
`llm_run:example`, `vllm:meta-llama/Llama-3.1-8B-Instruct`, or
`claude:claude-sonnet-4-6` for agents or defaults that should target a
specific backend. Unqualified model names continue to use the configured
default provider.

For external providers, `provider.external.tool_format` can be set to
`openai_harmony` to enable Harmony-style tool calling for `gpt-oss`-style
models. The default `auto` mode keeps native structured tools when the external
provider advertises them and otherwise auto-enables Harmony tool parsing for
`gpt-oss*` model names.

For llm-run, set `provider.llm_run.base_url` or `--llm-run-base-url`. The
backend talks to llm-run's `/v1/responses` and `/v1/responses/stream` protocol
directly, including native `requires_tool_outputs` continuations.

For vLLM, `provider.vllm.tool_format` accepts `auto`, `native`,
`openai_harmony`, and `xml`. The default `auto` mode prefers Harmony for
`gpt-oss*`, XML for `nemotron*`, and native chat-completions tools otherwise.
`provider.vllm.extra_body_json` is merged into each `/v1/chat/completions`
request so you can pass vLLM-specific options such as guided decoding or
sampling parameters.

For Claude, set `ANTHROPIC_API_KEY` or `provider.claude.api_key`. The Claude
provider uses the Messages API, Anthropic's native tool-use blocks for backend
executor tools, and adaptive/extended thinking for non-tool-loop requests.

## Run The Backend JSON Server

From the project directory:

```bash
python3 -m backend.json_server
```

Useful flags:

```bash
python3 -m backend.json_server --host 127.0.0.1 --port 8765 --db /path/to/workspace.sqlite3
```

Or point the server at a specific YAML config file:

```bash
python3 -m backend.json_server --config /path/to/backend-config.yaml
```

Select the LLM backend provider at startup:

```bash
python3 -m backend.json_server --llm-provider openai
python3 -m backend.json_server --llm-provider ollama --ollama-base-url http://127.0.0.1:11434
python3 -m backend.json_server --llm-provider ollama --ollama-api-key YOUR_OLLAMA_API_KEY
python3 -m backend.json_server --llm-provider external --external-base-url http://127.0.0.1:8080
python3 -m backend.json_server --llm-provider llm_run --llm-run-base-url http://127.0.0.1:9596
python3 -m backend.json_server --llm-provider vllm --vllm-base-url http://127.0.0.1:8000
```

MySQL is also supported for the backend server. SQLite remains the default.

```bash
python3 -m backend.json_server \
  --backend mysql \
  --mysql-host 127.0.0.1 \
  --mysql-port 3306 \
  --mysql-user workspace_user \
  --mysql-password secret \
  --mysql-database openai_workspace
```

The MySQL path uses the optional `pymysql` package:

```bash
pip install pymysql
```

Protocol notes:

- transports: HTTP JSON long-poll and WebSocket
- HTTP session open: `POST /session/open`
- HTTP RPC shape: `POST /rpc` with `X-Workspace-Client-ID` and body `{"id": "...", "method": "...", "params": {...}}`
- response shape: `{"type": "response", "id": "...", "ok": true, "result": {...}}`
- HTTP event poll: `GET /events?client_id=...&timeout=...`
- WebSocket endpoint: `ws://127.0.0.1:8765/ws`
- WebSocket request shape: send the same JSON request envelope as a text frame after `server.ready`
- hierarchical browse call: `workspace.list` with `{"path": "/"}` or `{"path": "Work / Research"}`
- event shape: `{"type": "event", "event": "...", "data": {...}}`

## Workspace Tree Model

The visible workspace is a tree of root categories, child categories, remote
aliases, conversations, and files. The database still has a `projects` table and
the protocol still has project-shaped payloads for compatibility, but ordinary
clients should treat the single hidden `top` project as the workspace root.

Use `workspace.create_category` with `parent`, `parent_node_id`, or
`selected_node_id` set to `0` to create a root category under `top`. The
legacy-named `workspace.create_project` RPC remains as a compatibility shim.
Workspace-wide defaults, formerly described as global defaults, are stored on
the hidden `top` project and inherited by categories and conversations unless
they override them.

Remote aliases graft another backend tree into the workspace. A trivial
directory connector is available for testing, read-only by default:

```bash
python3 -m connectors.directory_connector /path/to/folder --port 9100
```

Start it with `--writable` to allow UTF-8 file saves, directory creation,
moves, and deletes inside the exposed root.

Create a remote alias node in the UI, or call `workspace.create_remote_alias`
with host `127.0.0.1`, port `9100`, and remote node `/`. Mounted directories
load their direct children first; clients can lazily call
`workspace.list_node_children` as folders are expanded, and `workspace.read_file`
returns connector file contents for previews. Writable directory connectors also
support `workspace.write_file`. Qt and web expose a folder refresh action for
mounted remote folders.

A read-only Discord connector can browse a bot account's visible servers,
channels, and recent channel messages:

```bash
export DISCORD_BOT_TOKEN="..."
export DISCORD_GUILD_IDS="123456789012345678"  # optional comma-separated allowlist
python3 -m connectors.discord_connector --port 9101 --message-limit 50
```

Create a remote alias node with host `127.0.0.1`, port `9101`, and remote node
`/`. The connector exposes `contacts/bot.md` plus
`conversations/guilds/<guild>/#channel` transcript previews. The bot must be
invited to the server with permission to view channels and read message history;
normal guild message text also depends on Discord's Message Content Intent.

## Run The Web UI

The React browser client lives in the `web` submodule and talks directly to the
same backend JSON server used by Qt and other clients.

```bash
cd web
npm install
npm run dev
```

Open the Vite URL and connect to the backend host and port, usually
`127.0.0.1:8765`.

## Run A Managed Local Stack

For a local stack with the backend and agent connector under one supervisor:

```bash
python3 -m cli.server_manager config/server-manager.yaml
```

Preview the exact commands without starting anything:

```bash
python3 -m cli.server_manager --dry-run config/server-manager.yaml
```

The manager supports built-in service types for `json_server`,
`agent_connector`, `directory_connector`, `discord_connector`, and `web`.
Any service can also provide an explicit `command`. Child output is prefixed by
service name, and Ctrl-C gracefully stops the whole stack.

Provider notes:

- OpenAI supports remote response threading, response retrieval, web search, and
  org usage metrics.
- Claude uses the Anthropic Messages API. It supports streaming text, usage
  metrics, native tool-use calls for backend executor tools, and extended
  or adaptive thinking, but not OpenAI-style response retrieval.
- Ollama currently uses full local transcript replay on each send and does not
  support remote response threading or org usage metrics.
- When `OLLAMA_API_KEY` or `--ollama-api-key` is configured, the Ollama backend
  exposes `web_search` and `web_fetch` tools to tool-capable models using
  Ollama's tool-calling flow.

The SQLite database remains the shared source of truth. Backend-owned settings
such as API keys and default model/instruction values are now stored in SQLite
so multiple UIs can share them. UI-only state such as theme, geometry, and open
window restore still uses `QSettings`.

When multiple backend processes point at the same database, they now coordinate
through a small DB-backed change log. Workspace and conversation updates are
rebroadcast to connected clients across backend instances, so another client can
see shared-state changes without waiting for a manual refresh.

## Run A Headless Executor

The repo now includes a simple headless executor client for remote executor tools:

```bash
cd utils/openai_workspace_client
python3 executors/file_executor.py --secure "Work / Research / Conversation"
```

Executors can also attach higher in the workspace hierarchy so they are
available to all descendant conversations:

```bash
python3 executors/file_executor.py "Work / Research"
python3 executors/file_executor.py "Work"
python3 executors/file_executor.py --global
```

You can target a specific conversation by conversation ID, or any root
category, child category, or conversation by node ID:

```bash
python3 executors/file_executor.py --conversation-id 123
python3 executors/file_executor.py --node-id 45
```

Safe mode is the default. If you do not pass any `--root` values, the executor
uses the current working directory as its allowed root. Repeat `--root` to allow
multiple directory trees:

```bash
python3 executors/file_executor.py --root /workspace/project-a --root /workspace/shared 123
```

Unsafe mode removes root restrictions and enables `shell.exec`:

```bash
python3 executors/file_executor.py --unsafe-full-access --global
```

To make the executor use a specific backend config file for host/port defaults:

```bash
python3 executors/file_executor.py --config /path/to/backend-config.yaml --node-id 45
```

You can selectively enable extra command tools without turning on full shell
access:

```bash
python3 executors/file_executor.py --enable git "Work / Research / Conversation"
python3 executors/file_executor.py --enable build "Work / Research"
python3 executors/file_executor.py --enable git,build --global
```

For PDF and Office document navigation with structured `document.read` results
plus simple `file.write` upload support:

```bash
python3 executors/document_executor.py --root /workspace/docs --conversation-id 123
```

For mailbox access over IMAP/SMTP using a separate YAML config:

```bash
python3 executors/email_executor.py \
  --email-config executors/examples/email_executor.example.yaml \
  --conversation-id 123
```

For workspace Python module loading and function dispatch on top of the file
executor:

```bash
python3 executors/python_executor.py --root /workspace/project --conversation-id 123
```

Notes:

- executor tools are exposed automatically when an eligible executor is
  currently registered for the conversation
- the built-in auto-exposed executor tools are the file tools plus
  `document.read`, `browser.get_url`, and `browser.set_url` when the matching
  executor advertises them
- `file.write` now accepts plain UTF-8 text or `encoding: "base64"` for binary
  uploads such as PDFs or Office files
- `conversation.upload_file` can now use `filename` alone, which places the
  uploaded file in the executor's current directory/root by default
- `file.mkdir` and `file.move` let the model create folders and rename/move
  uploaded files after they land
- `file.classify` gives file(1)-style type detection before deciding how to
  read a path
- `document.read` now also supports common image formats such as PNG, JPEG,
  GIF, BMP, WebP, and TIFF
- `email_executor.py` exposes mailbox listing, message reads, attachment reads,
  message sends, and basic mailbox create/rename/delete operations
- `python_executor.py` exposes `python_load_module`, `python_list_packages`,
  `python_package_add`, `python_call`, `python_restart_worker`, and
  `python_retire_worker`; package installs use the virtualenv interpreter
  running the executor, and module unload is handled by retiring/restarting the
  worker process
- `--enable git` advertises `git.exec` for direct argv-based git commands
- `--enable build` advertises `build.exec` for whitelisted build tools such as
  `make`, `cmake`, `mvn`, `gradle`, `bazel`, and `pants`
- enabling build commands prints a startup warning because build systems may
  execute untrusted repository code
- `file.patch` accepts either the app's `*** Begin Patch` format or a standard
  text patch; standard patches still rely on the system `patch` command being
  available on the executor machine

## Run The Headless Chat CLI

Send one message to an existing conversation and print the active agent reply:

```bash
cd utils/openai_workspace_client
python3 -m cli.chat_once "Work / Research / Conversation" --message "hello"
```

Or read the message from stdin:

```bash
echo "hello" | python3 -m cli.chat_once --conversation-id 123
```

To keep monitoring the conversation until interrupted:

```bash
python3 -m cli.chat_once --conversation-id 123 --message "hello" --follow
```

Or load host/port defaults from a YAML config file:

```bash
python3 -m cli.chat_once --config /path/to/backend-config.yaml --conversation-id 123 --message "hello"
```
