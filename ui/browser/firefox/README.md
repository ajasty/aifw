# Firefox Extension

This directory contains a Firefox-only WebExtension that registers the browser
as a conversation-scoped executor against the OpenAI Workspace Client backend.

## Current Behavior

- tabs start disconnected by default
- clicking the toolbar icon opens a popup with backend host settings
- loading a host refreshes a workspace tree so you can pick one conversation for
  the current tab
- the toolbar icon turns:
  - red when disconnected
  - yellow while connecting
  - green when connected
- the extension currently advertises:
  - `browser.get_url`
  - `browser.set_url`

The selected conversation is tab-scoped. Each connected tab gets its own
backend session and executor registration.

## Files

- `manifest.json`: Firefox manifest and permissions
- `background.js`: long-lived tab executor/session manager
- `popup/`: popup UI for host selection and channel binding
- `icons/`: status-colored toolbar icons

## Load in Firefox

1. Open `about:debugging#/runtime/this-firefox`
2. Click **Load Temporary Add-on...**
3. Select `manifest.json` from this directory

## Backend Expectations

The extension talks to the backend described in:

- `utils/openai_workspace_client/CLIENT_PROTOCOL.md`
- `utils/openai_workspace_client/codex.context`

It uses the HTTP session transport:

- `POST /session/open`
- `POST /rpc`
- `GET /events`
- `POST /session/close`

## Next Steps

- add more browser-oriented executor tools
- optionally expose window/tab metadata in the popup
- add richer connection diagnostics and reconnect behavior
