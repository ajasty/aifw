# AIFW VS Code POC

This is a no-build proof-of-concept VS Code extension for the AIFW backend.

It opens a single webview with:

- backend host/port connection controls
- WebSocket-first transport with HTTP long-poll fallback
- workspace tree navigation from `workspace.load`, shown as root categories,
  child categories, and conversations
- conversation snapshots from `conversation.get_snapshot`
- chat send/stop through `chat.send` and `chat.stop`
- live `chat.delta`, `chat.progress`, `workspace.changed`, and `conversation.changed` handling
- a conversation-scoped build executor for the first open VS Code workspace folder

## Run It

1. Start the AIFW backend, usually on `127.0.0.1:8765`.
2. Open this `vscode/` folder in VS Code.
3. Press `F5` to launch an Extension Development Host.
4. Run `AIFW: Open Chat` from the command palette.

The extension is plain JavaScript, so there is no install or build step for the
POC itself.

## Settings

- `aifw.backendHost`, default `127.0.0.1`
- `aifw.backendPort`, default `8765`
- `aifw.preferWebSocket`, default `true`
- `aifw.autoStartBuildExecutor`, default `true`
- `aifw.executorRoot`, optional override for the executor safe root
- `aifw.pythonPath`, default `python3`
- `aifw.executorLogin`, optional executor login
- `aifw.executorPassword`, optional executor password stored in settings for this POC

## Build Executor

After you open a conversation, the extension starts a second backend connection
by launching:

```text
python3 executors/file_executor.py --conversation-id <id> --root <workspace-folder> --enable build
```

The executor is safe-mode restricted to the workspace folder and advertises the
normal file/repo-memory tools plus `run_build`. It is attached only to the joined
conversation. If you navigate to another conversation while the executor is still
attached elsewhere, the transcript shows a local yes/no prompt asking whether to
move it to the current chat.

## Current Limits

- It connects to an already-running backend; it does not auto-start `serve_json.py`.
- It is a single webview, not a native VS Code tree view plus separate chat view.
- Markdown rendering is intentionally minimal and sanitized.
- Executor authentication is separate from the chat webview session. Use `--noauth`,
  SQLite allow-all logins, or the POC executor login settings.
