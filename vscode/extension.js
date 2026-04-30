const childProcess = require("child_process");
const fs = require("fs");
const path = require("path");
const vscode = require("vscode");

function activate(context) {
  let panel;
  const output = vscode.window.createOutputChannel("AIFW Build Executor");
  const buildExecutor = new BuildExecutorManager(context, output, (status) => {
    panel?.webview.postMessage({ type: "executor.status", status });
  });

  const openChat = vscode.commands.registerCommand("aifw.openChat", () => {
    if (panel) {
      panel.reveal(panel.viewColumn || vscode.ViewColumn.Beside);
      panel.webview.postMessage({ type: "executor.status", status: buildExecutor.statusSnapshot() });
      return;
    }

    panel = vscode.window.createWebviewPanel(
      "aifwChat",
      "AIFW Chat",
      vscode.ViewColumn.Beside,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
      },
    );

    panel.webview.html = getWebviewHtml(panel.webview, readConfig(), buildExecutor.statusSnapshot());
    panel.webview.onDidReceiveMessage((message) => {
      if (!message || typeof message !== "object") {
        return;
      }
      if (message.type === "executor.restart") {
        buildExecutor.restart();
      }
      if (message.type === "executor.stop") {
        buildExecutor.stop();
      }
      if (message.type === "executor.join") {
        buildExecutor.ensureForConversation(message.conversation);
      }
      if (message.type === "executor.move") {
        buildExecutor.moveToConversation(message.conversation);
      }
    }, null, context.subscriptions);
    panel.onDidDispose(() => {
      panel = undefined;
    }, null, context.subscriptions);
  });

  const restartExecutor = vscode.commands.registerCommand("aifw.restartBuildExecutor", () => {
    buildExecutor.restart();
  });
  const stopExecutor = vscode.commands.registerCommand("aifw.stopBuildExecutor", () => {
    buildExecutor.stop();
  });

  context.subscriptions.push(openChat);
  context.subscriptions.push(restartExecutor);
  context.subscriptions.push(stopExecutor);
  context.subscriptions.push(output);
  context.subscriptions.push({ dispose: () => buildExecutor.stop() });
}

function deactivate() {}

function readConfig() {
  const config = vscode.workspace.getConfiguration("aifw");
  return {
    host: config.get("backendHost", "127.0.0.1"),
    port: config.get("backendPort", 8765),
    preferWebSocket: config.get("preferWebSocket", true),
  };
}

function getWebviewHtml(webview, initialConfig, initialExecutorStatus) {
  const nonce = makeNonce();
  const csp = [
    "default-src 'none'",
    "img-src " + webview.cspSource + " data:",
    "style-src 'nonce-" + nonce + "'",
    "script-src 'nonce-" + nonce + "'",
    "connect-src http://127.0.0.1:* http://localhost:* http://*:* ws://127.0.0.1:* ws://localhost:* ws://*:*",
  ].join("; ");
  const initialJson = JSON.stringify(initialConfig).replace(/</g, "\\u003c");
  const executorJson = JSON.stringify(initialExecutorStatus).replace(/</g, "\\u003c");

  return String.raw`<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8">
    <meta http-equiv="Content-Security-Policy" content="__CSP__">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AIFW Chat</title>
    <style nonce="__NONCE__">
      :root {
        color-scheme: dark;
        --bg: var(--vscode-editor-background);
        --fg: var(--vscode-editor-foreground);
        --muted: var(--vscode-descriptionForeground);
        --border: var(--vscode-panel-border);
        --panel: var(--vscode-sideBar-background);
        --panel-alt: var(--vscode-input-background);
        --button: var(--vscode-button-background);
        --button-fg: var(--vscode-button-foreground);
        --button-hover: var(--vscode-button-hoverBackground);
        --focus: var(--vscode-focusBorder);
        --accent: var(--vscode-textLink-foreground);
        --danger: var(--vscode-errorForeground);
        --warning: var(--vscode-editorWarning-foreground);
        --input: var(--vscode-input-background);
        --input-border: var(--vscode-input-border);
        --code: var(--vscode-textCodeBlock-background);
        font-family: var(--vscode-font-family);
      }

      * {
        box-sizing: border-box;
      }

      html,
      body,
      #app {
        width: 100%;
        height: 100%;
        margin: 0;
      }

      body {
        overflow: hidden;
        background: var(--bg);
        color: var(--fg);
        font-size: var(--vscode-font-size);
      }

      button,
      input,
      textarea {
        font: inherit;
      }

      button {
        border: 0;
        border-radius: 4px;
        padding: 6px 10px;
        color: var(--button-fg);
        background: var(--button);
        cursor: pointer;
      }

      button:hover:not(:disabled) {
        background: var(--button-hover);
      }

      button:disabled {
        cursor: default;
        opacity: 0.45;
      }

      .secondary {
        color: var(--fg);
        background: var(--vscode-button-secondaryBackground);
      }

      .secondary:hover:not(:disabled) {
        background: var(--vscode-button-secondaryHoverBackground);
      }

      input,
      textarea {
        width: 100%;
        color: var(--fg);
        background: var(--input);
        border: 1px solid var(--input-border, transparent);
        border-radius: 4px;
        outline: 0;
      }

      input:focus,
      textarea:focus,
      button:focus-visible {
        outline: 1px solid var(--focus);
        outline-offset: 1px;
      }

      .shell {
        display: grid;
        grid-template-rows: auto 1fr;
        height: 100%;
        min-width: 0;
        min-height: 0;
      }

      .topbar {
        display: grid;
        grid-template-columns: minmax(220px, 1fr) auto auto;
        gap: 10px;
        align-items: center;
        min-height: 46px;
        padding: 8px 10px;
        border-bottom: 1px solid var(--border);
        background: var(--panel);
      }

      .target-form {
        display: grid;
        grid-template-columns: minmax(130px, 1fr) 72px auto auto;
        gap: 6px;
        align-items: center;
        min-width: 0;
      }

      .target-form input {
        height: 28px;
        padding: 4px 7px;
      }

      .checkline {
        display: inline-flex;
        gap: 5px;
        align-items: center;
        white-space: nowrap;
        color: var(--muted);
      }

      .checkline input {
        width: auto;
      }

      .status-strip {
        display: flex;
        gap: 7px;
        align-items: center;
        min-width: 0;
        color: var(--muted);
        white-space: nowrap;
      }

      .executor-actions {
        display: flex;
        gap: 5px;
        align-items: center;
      }

      .mini-button {
        padding: 3px 7px;
        font-size: 11px;
      }

      .status-dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background: var(--danger);
      }

      .status-dot.connected {
        background: var(--accent);
      }

      .status-dot.busy {
        background: var(--warning);
      }

      .login-box {
        display: none;
        grid-template-columns: 120px 120px auto;
        gap: 6px;
        align-items: center;
      }

      .login-box.visible {
        display: grid;
      }

      .main {
        display: grid;
        grid-template-columns: minmax(230px, 31%) minmax(0, 1fr);
        min-height: 0;
      }

      .tree-pane {
        display: grid;
        grid-template-rows: auto 1fr;
        min-width: 0;
        min-height: 0;
        border-right: 1px solid var(--border);
        background: var(--panel);
      }

      .pane-title,
      .chat-header {
        display: flex;
        gap: 8px;
        align-items: center;
        justify-content: space-between;
        min-height: 44px;
        padding: 8px 10px;
        border-bottom: 1px solid var(--border);
      }

      .pane-title h2,
      .chat-header h1 {
        overflow: hidden;
        margin: 0;
        font-size: 13px;
        font-weight: 650;
        text-overflow: ellipsis;
        white-space: nowrap;
      }

      .tree {
        min-height: 0;
        overflow: auto;
        padding: 6px;
      }

      .tree-empty,
      .empty-state {
        padding: 14px;
        color: var(--muted);
      }

      .tree-item {
        display: grid;
        grid-template-columns: 18px minmax(0, 1fr) auto;
        gap: 6px;
        align-items: center;
        width: 100%;
        margin: 1px 0;
        color: var(--fg);
        background: transparent;
        text-align: left;
      }

      .tree-item:hover {
        background: var(--vscode-list-hoverBackground);
      }

      .tree-item[aria-disabled="true"] {
        cursor: default;
      }

      .tree-item.selected {
        background: var(--vscode-list-activeSelectionBackground);
        color: var(--vscode-list-activeSelectionForeground);
      }

      .tree-glyph,
      .tree-count {
        color: var(--muted);
        font-size: 11px;
      }

      .tree-title {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }

      .chat-pane {
        display: grid;
        grid-template-rows: auto 1fr auto;
        min-width: 0;
        min-height: 0;
      }

      .chat-title {
        min-width: 0;
      }

      .chat-title p {
        overflow: hidden;
        margin: 3px 0 0;
        color: var(--muted);
        font-size: 11px;
        text-overflow: ellipsis;
        white-space: nowrap;
      }

      .chips {
        display: flex;
        gap: 6px;
        align-items: center;
        min-width: 0;
        white-space: nowrap;
      }

      .chip {
        max-width: 160px;
        overflow: hidden;
        border: 1px solid var(--border);
        border-radius: 999px;
        padding: 2px 7px;
        color: var(--muted);
        font-size: 11px;
        text-overflow: ellipsis;
      }

      .transcript {
        min-height: 0;
        overflow: auto;
        padding: 14px;
      }

      .message {
        margin: 0 0 12px;
        border: 1px solid var(--border);
        border-left: 3px solid var(--muted);
        border-radius: 6px;
        background: var(--panel-alt);
      }

      .message.user {
        border-left-color: var(--vscode-charts-green);
      }

      .message.assistant {
        border-left-color: var(--accent);
      }

      .message.tool {
        border-left-color: var(--vscode-charts-yellow);
      }

      .message.executor-prompt {
        border-left-color: var(--warning);
      }

      .message.error {
        border-left-color: var(--danger);
      }

      .message.hidden {
        display: none;
      }

      .message-head {
        display: flex;
        gap: 8px;
        align-items: center;
        justify-content: space-between;
        padding: 7px 9px;
        border-bottom: 1px solid var(--border);
        color: var(--muted);
        font-size: 11px;
      }

      .message-role {
        color: var(--fg);
        font-weight: 650;
      }

      .message-body {
        padding: 10px 11px;
        line-height: 1.55;
      }

      .message-body p {
        margin: 0 0 10px;
      }

      .message-body p:last-child {
        margin-bottom: 0;
      }

      .message-actions {
        display: flex;
        gap: 7px;
        margin-top: 10px;
      }

      .message-body pre {
        overflow: auto;
        margin: 9px 0;
        padding: 10px;
        border-radius: 5px;
        background: var(--code);
      }

      .message-body code {
        font-family: var(--vscode-editor-font-family);
        font-size: var(--vscode-editor-font-size);
      }

      .message-body :not(pre) > code {
        border-radius: 3px;
        padding: 1px 4px;
        background: var(--code);
      }

      .composer {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        gap: 8px;
        padding: 9px 10px;
        border-top: 1px solid var(--border);
        background: var(--panel);
      }

      .composer textarea {
        min-height: 38px;
        max-height: 140px;
        resize: vertical;
        padding: 8px 9px;
      }

      .composer-actions {
        display: flex;
        gap: 6px;
        align-items: flex-end;
      }

      .error {
        color: var(--danger);
      }

      @media (max-width: 820px) {
        .topbar {
          grid-template-columns: 1fr;
        }

        .main {
          grid-template-columns: 1fr;
          grid-template-rows: minmax(150px, 32%) minmax(0, 1fr);
        }

        .tree-pane {
          border-right: 0;
          border-bottom: 1px solid var(--border);
        }
      }
    </style>
  </head>
  <body>
    <div id="app" class="shell">
      <header class="topbar">
        <form id="targetForm" class="target-form">
          <input id="hostInput" aria-label="Backend host" autocomplete="off">
          <input id="portInput" aria-label="Backend port" inputmode="numeric">
          <label class="checkline">
            <input id="wsInput" type="checkbox">
            WS
          </label>
          <button id="connectButton" type="submit">Connect</button>
        </form>

        <form id="loginBox" class="login-box">
          <input id="loginInput" aria-label="Login name" autocomplete="username" placeholder="login">
          <input id="passwordInput" aria-label="Password" type="password" autocomplete="current-password" placeholder="password">
          <button id="loginButton" type="submit">Log in</button>
        </form>

        <div class="status-strip">
          <span id="statusDot" class="status-dot"></span>
          <span id="statusText">Disconnected</span>
          <span id="executorText">Executor: idle</span>
          <span class="executor-actions">
            <button id="executorRestartButton" class="secondary mini-button" type="button">Restart Exec</button>
            <button id="executorStopButton" class="secondary mini-button" type="button">Stop Exec</button>
          </span>
        </div>
      </header>

      <main class="main">
        <aside class="tree-pane">
          <div class="pane-title">
            <h2>Workspace</h2>
            <button id="refreshButton" class="secondary" type="button">Refresh</button>
          </div>
          <div id="tree" class="tree">
            <div class="tree-empty">Not connected.</div>
          </div>
        </aside>

        <section class="chat-pane">
          <header class="chat-header">
            <div class="chat-title">
              <h1 id="chatTitle">AIFW Chat</h1>
              <p id="chatPath"></p>
            </div>
            <div class="chips">
              <span id="modelChip" class="chip"></span>
              <span id="agentChip" class="chip"></span>
              <button id="toolsButton" class="secondary" type="button">Tools</button>
            </div>
          </header>

          <div id="transcript" class="transcript">
            <div class="empty-state">Choose a conversation.</div>
          </div>

          <footer class="composer">
            <textarea id="composer" aria-label="Message" placeholder="Write a message"></textarea>
            <div class="composer-actions">
              <button id="sendButton" type="button">Send</button>
              <button id="stopButton" class="secondary" type="button">Stop</button>
            </div>
          </footer>
        </section>
      </main>
    </div>

    <script nonce="__NONCE__">
      const vscode = acquireVsCodeApi();
      const INITIAL_CONFIG = __INITIAL_CONFIG__;
      const INITIAL_EXECUTOR_STATUS = __INITIAL_EXECUTOR_STATUS__;
      const PROTOCOL_VERSION = 9;
      const CLIENT_ID_HEADER = "X-Workspace-Client-ID";
      const PROTOCOL_VERSION_FIELD = "protocol_version";
      const PROTOCOL_VERSION_HEADER = "X-Workspace-Protocol-Version";
      const AUTH_METHODS = new Set(["auth.status", "auth.login", "auth.logout"]);

      const dom = {
        targetForm: document.getElementById("targetForm"),
        hostInput: document.getElementById("hostInput"),
        portInput: document.getElementById("portInput"),
        wsInput: document.getElementById("wsInput"),
        connectButton: document.getElementById("connectButton"),
        loginBox: document.getElementById("loginBox"),
        loginInput: document.getElementById("loginInput"),
        passwordInput: document.getElementById("passwordInput"),
        loginButton: document.getElementById("loginButton"),
        statusDot: document.getElementById("statusDot"),
        statusText: document.getElementById("statusText"),
        executorText: document.getElementById("executorText"),
        executorRestartButton: document.getElementById("executorRestartButton"),
        executorStopButton: document.getElementById("executorStopButton"),
        refreshButton: document.getElementById("refreshButton"),
        tree: document.getElementById("tree"),
        chatTitle: document.getElementById("chatTitle"),
        chatPath: document.getElementById("chatPath"),
        modelChip: document.getElementById("modelChip"),
        agentChip: document.getElementById("agentChip"),
        toolsButton: document.getElementById("toolsButton"),
        transcript: document.getElementById("transcript"),
        composer: document.getElementById("composer"),
        sendButton: document.getElementById("sendButton"),
        stopButton: document.getElementById("stopButton"),
      };

      const saved = vscode.getState() || {};
      const app = {
        target: saved.target || INITIAL_CONFIG,
        auth: null,
        clientId: "",
        transport: "",
        connected: false,
        connecting: false,
        busy: false,
        activeStreamId: null,
        workspace: saved.workspace || null,
        selectedConversationId: saved.selectedConversationId || null,
        snapshot: saved.snapshot || null,
        executor: saved.executor || INITIAL_EXECUTOR_STATUS,
        dismissedExecutorPromptFor: saved.dismissedExecutorPromptFor || null,
        showTools: Boolean(saved.showTools),
        status: "Disconnected",
        error: "",
      };

      let socket = null;
      let pending = new Map();
      let pollAbort = null;
      let closed = false;
      let snapshotTimer = 0;

      dom.hostInput.value = app.target.host || "127.0.0.1";
      dom.portInput.value = String(app.target.port || 8765);
      dom.wsInput.checked = app.target.preferWebSocket !== false;

      dom.targetForm.addEventListener("submit", (event) => {
        event.preventDefault();
        connect();
      });

      dom.loginBox.addEventListener("submit", (event) => {
        event.preventDefault();
        login();
      });

      dom.refreshButton.addEventListener("click", () => {
        loadWorkspace();
      });

      dom.toolsButton.addEventListener("click", () => {
        app.showTools = !app.showTools;
        saveState();
        render();
      });

      dom.executorRestartButton.addEventListener("click", () => {
        vscode.postMessage({ type: "executor.restart" });
      });

      dom.executorStopButton.addEventListener("click", () => {
        vscode.postMessage({ type: "executor.stop" });
      });

      dom.sendButton.addEventListener("click", () => {
        sendMessage();
      });

      dom.stopButton.addEventListener("click", () => {
        stopMessage();
      });

      dom.composer.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
          event.preventDefault();
          sendMessage();
        }
      });

      dom.composer.addEventListener("input", () => {
        render();
      });

      window.addEventListener("beforeunload", () => {
        closeTransport(false);
      });

      window.addEventListener("message", (event) => {
        const message = event.data || {};
        if (message.type === "executor.status") {
          app.executor = message.status || {};
          if (Number(app.executor.conversationId || 0) === Number(app.selectedConversationId || 0)) {
            app.dismissedExecutorPromptFor = null;
          }
          saveState();
          render();
        }
      });

      render();
      connect();

      async function connect() {
        const target = readTarget();
        app.target = target;
        app.connecting = true;
        app.connected = false;
        app.error = "";
        app.status = "Connecting";
        app.clientId = "";
        app.auth = null;
        saveState();
        render();
        closeTransport(false);
        closed = false;

        try {
          if (target.preferWebSocket) {
            try {
              await connectWebSocket(target);
            } catch (error) {
              closeSocket();
              await connectHttp(target);
            }
          } else {
            await connectHttp(target);
          }

          app.connected = true;
          app.connecting = false;
          app.status = "Connected via " + app.transport;
          await refreshAuth();
          saveState();
          render();

          if (canUseWorkspace()) {
            await loadWorkspace();
          }
        } catch (error) {
          app.connecting = false;
          app.connected = false;
          app.status = "Disconnected";
          app.error = formatError(error);
          render();
        }
      }

      function readTarget() {
        const port = Number(dom.portInput.value || 8765);
        return {
          host: (dom.hostInput.value || "127.0.0.1").trim(),
          port: Number.isFinite(port) ? port : 8765,
          preferWebSocket: dom.wsInput.checked,
        };
      }

      function baseUrl() {
        return "http://" + app.target.host + ":" + app.target.port;
      }

      function wsUrl() {
        return "ws://" + app.target.host + ":" + app.target.port + "/ws?protocol_version=" + PROTOCOL_VERSION;
      }

      function connectWebSocket() {
        return new Promise((resolve, reject) => {
          const nextSocket = new WebSocket(wsUrl());
          socket = nextSocket;
          app.transport = "websocket";
          const timer = setTimeout(() => {
            reject(new Error("Timed out waiting for server.ready."));
          }, 5000);

          nextSocket.addEventListener("message", (event) => {
            const payload = parseJson(event.data);
            if (!payload) {
              return;
            }
            if (payload.type === "response" && typeof payload.id === "string") {
              resolvePending(payload);
              return;
            }
            if (payload.type === "event" && typeof payload.event === "string") {
              if (payload.event === "server.ready") {
                clearTimeout(timer);
                app.clientId = String((payload.data && payload.data.client_id) || "");
                resolve(payload.data || {});
              }
              handleEvent(payload);
            }
          });

          nextSocket.addEventListener("error", () => {
            clearTimeout(timer);
            reject(new Error("Unable to connect to backend WebSocket."));
          });

          nextSocket.addEventListener("close", () => {
            if (!closed && app.transport === "websocket") {
              app.connected = false;
              app.status = "Connection closed";
              render();
            }
          });
        });
      }

      async function connectHttp() {
        const response = await postJson(
          "/session/open",
          { protocol_version: PROTOCOL_VERSION },
          {},
          5000,
        );
        const result = response.result || {};
        app.clientId = String(result.client_id || "");
        if (!app.clientId) {
          throw new Error("Backend did not return a client id.");
        }
        app.transport = "http";
        pollAbort = new AbortController();
        pollEvents();
      }

      async function refreshAuth() {
        try {
          app.auth = await request("auth.status", {}, 10000);
        } catch (error) {
          app.auth = null;
          throw error;
        }
      }

      async function login() {
        if (!app.connected) {
          return;
        }
        app.error = "";
        render();
        try {
          app.auth = await request("auth.login", {
            login_name: dom.loginInput.value.trim(),
            password: dom.passwordInput.value,
          }, 10000);
          dom.passwordInput.value = "";
          saveState();
          render();
          if (canUseWorkspace()) {
            await loadWorkspace();
          }
        } catch (error) {
          app.error = formatError(error);
          render();
        }
      }

      function canUseWorkspace() {
        if (!app.auth) {
          return true;
        }
        if (!app.auth.auth_required) {
          return true;
        }
        return Boolean(app.auth.authenticated || app.auth.guest);
      }

      async function loadWorkspace() {
        if (!app.connected || !canUseWorkspace()) {
          return;
        }
        app.error = "";
        render();
        try {
          app.workspace = await request("workspace.load", {}, 30000);
          saveState();
          render();
          if (app.selectedConversationId) {
            await loadSnapshot(app.selectedConversationId);
          }
        } catch (error) {
          app.error = formatError(error);
          render();
        }
      }

      async function openConversation(conversationId) {
        app.selectedConversationId = conversationId;
        app.snapshot = null;
        app.status = "Loading conversation";
        saveState();
        render();
        await loadSnapshot(conversationId);
      }

      async function loadSnapshot(conversationId) {
        if (!app.connected || !conversationId || !canUseWorkspace()) {
          return;
        }
        try {
          app.snapshot = await request("conversation.get_snapshot", {
            conversation_id: conversationId,
          }, 30000);
          if (!app.activeStreamId && !app.busy) {
            app.status = "Connected via " + app.transport;
          }
          syncExecutorForJoinedConversation();
          saveState();
          render();
          scrollTranscriptToBottom();
        } catch (error) {
          app.error = formatError(error);
          render();
        }
      }

      function syncExecutorForJoinedConversation() {
        const conversation = currentConversationDescriptor();
        if (!conversation) {
          return;
        }
        const executor = app.executor || {};
        const attachedConversationId = Number(executor.conversationId || 0);
        const activeConversationId = activeExecutorConversationId();
        if (!attachedConversationId) {
          vscode.postMessage({ type: "executor.join", conversation });
          return;
        }
        if (activeConversationId === conversation.id) {
          vscode.postMessage({ type: "executor.join", conversation });
          return;
        }
        if (!activeConversationId && attachedConversationId !== conversation.id) {
          vscode.postMessage({ type: "executor.join", conversation });
        }
      }

      function currentConversationDescriptor() {
        if (!app.snapshot || !app.snapshot.conversation) {
          return null;
        }
        const conversation = app.snapshot.conversation;
        return {
          id: Number(conversation.id),
          title: String(conversation.title || "Conversation"),
        };
      }

      async function sendMessage() {
        const text = dom.composer.value.trim();
        if (!app.selectedConversationId || !text || app.busy) {
          return;
        }
        app.busy = true;
        app.error = "";
        app.status = "Starting";
        render();

        try {
          const payload = await request("chat.send", {
            conversation_id: app.selectedConversationId,
            text,
          }, 120000);
          dom.composer.value = "";
          app.activeStreamId = typeof payload.stream_id === "string" ? payload.stream_id : null;
          mergeReturnedMessages(payload);
          saveState();
          render();
          scrollTranscriptToBottom();
        } catch (error) {
          app.busy = false;
          app.activeStreamId = null;
          app.error = formatError(error);
          render();
        }
      }

      async function stopMessage() {
        if (!app.selectedConversationId || !app.activeStreamId) {
          return;
        }
        app.status = "Stopping";
        render();
        try {
          await request("chat.stop", {
            conversation_id: app.selectedConversationId,
            stream_id: app.activeStreamId,
          }, 15000);
        } catch (error) {
          app.error = formatError(error);
          render();
        }
      }

      function mergeReturnedMessages(payload) {
        if (!app.snapshot || !Array.isArray(app.snapshot.messages)) {
          return;
        }
        const messages = app.snapshot.messages.slice();
        for (const key of ["user_message", "assistant_message", "message"]) {
          if (payload && payload[key] && typeof payload[key] === "object") {
            upsertMessage(messages, payload[key]);
          }
        }
        app.snapshot = Object.assign({}, app.snapshot, { messages });
      }

      function request(method, params, timeoutMs) {
        const requestParams = Object.assign({}, params || {});
        if (AUTH_METHODS.has(method)) {
          requestParams[PROTOCOL_VERSION_FIELD] = PROTOCOL_VERSION;
        }

        if (app.transport === "websocket" && socket && socket.readyState === WebSocket.OPEN) {
          return requestWebSocket(method, requestParams, timeoutMs || 60000);
        }
        return requestHttp(method, requestParams, timeoutMs || 60000);
      }

      function requestWebSocket(method, params, timeoutMs) {
        const id = makeRequestId();
        const payload = { id, method, params };
        return new Promise((resolve, reject) => {
          const timer = setTimeout(() => {
            pending.delete(id);
            reject(new Error("Backend request timed out: " + method));
          }, timeoutMs);
          pending.set(id, { resolve, reject, timer });
          socket.send(JSON.stringify(payload));
        });
      }

      async function requestHttp(method, params, timeoutMs) {
        if (!app.clientId) {
          throw new Error("Backend session is not open.");
        }
        const payload = await postJson(
          "/rpc",
          { id: makeRequestId(), method, params },
          { [CLIENT_ID_HEADER]: app.clientId },
          timeoutMs,
        );
        if (!payload.ok) {
          throw new Error((payload.error && payload.error.message) || "Backend request failed: " + method);
        }
        return payload.result || {};
      }

      async function postJson(path, body, headers, timeoutMs) {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
          const response = await fetch(baseUrl() + path, {
            method: "POST",
            headers: Object.assign({
              Accept: "application/json",
              "Content-Type": "application/json",
              [PROTOCOL_VERSION_HEADER]: String(PROTOCOL_VERSION),
            }, headers || {}),
            body: JSON.stringify(body || {}),
            signal: controller.signal,
          });
          const payload = await response.json().catch(() => ({}));
          if (!response.ok) {
            const message = (payload.error && payload.error.message) || payload.message || response.statusText;
            throw new Error(String(message));
          }
          return payload;
        } finally {
          clearTimeout(timer);
        }
      }

      async function pollEvents() {
        while (!closed && app.transport === "http" && app.clientId && pollAbort) {
          try {
            const timeout = 20;
            const response = await fetch(
              baseUrl() + "/events?client_id=" + encodeURIComponent(app.clientId) + "&timeout=" + timeout,
              {
                headers: { Accept: "application/json" },
                signal: pollAbort.signal,
              },
            );
            if (!response.ok) {
              throw new Error(response.statusText);
            }
            const payload = await response.json();
            for (const event of payload.events || []) {
              if (event && event.type === "event") {
                handleEvent(event);
              }
            }
          } catch (error) {
            if (closed || !pollAbort || pollAbort.signal.aborted) {
              return;
            }
            await delay(1200);
          }
        }
      }

      function handleEvent(event) {
        const data = event.data || {};
        if (event.event === "server.ready") {
          return;
        }
        if (event.event === "workspace.changed" || event.event === "workspace.visibility_changed") {
          loadWorkspace();
          return;
        }
        if (!app.selectedConversationId) {
          return;
        }
        const eventConversationId = Number(data.conversation_id || 0);
        if (eventConversationId && eventConversationId !== app.selectedConversationId) {
          return;
        }
        if (event.event === "chat.delta" && data.message && typeof data.message === "object") {
          replaceSnapshotMessage(data.message);
          render();
          scrollTranscriptToBottom();
          return;
        }
        if (event.event === "chat.progress") {
          const phase = String(data.phase || "working");
          app.status = formatPhase(phase, data);
          if (phase === "completed" || phase === "cancelled" || phase === "failed") {
            app.busy = false;
            app.activeStreamId = null;
            debounceSnapshot();
          }
          render();
          return;
        }
        if (event.event === "chat.completed" || event.event === "chat.cancelled" || event.event === "chat.failed") {
          app.busy = false;
          app.activeStreamId = null;
          app.status = event.event.replace("chat.", "");
          debounceSnapshot();
          render();
          return;
        }
        if (event.event === "conversation.changed") {
          debounceSnapshot();
        }
      }

      function debounceSnapshot() {
        clearTimeout(snapshotTimer);
        snapshotTimer = setTimeout(() => {
          loadSnapshot(app.selectedConversationId);
        }, 350);
      }

      function replaceSnapshotMessage(message) {
        if (!app.snapshot || !Array.isArray(app.snapshot.messages)) {
          return;
        }
        const messages = app.snapshot.messages.slice();
        upsertMessage(messages, message);
        app.snapshot = Object.assign({}, app.snapshot, { messages });
        saveState();
      }

      function upsertMessage(messages, message) {
        const index = messages.findIndex((item) => Number(item.id) === Number(message.id));
        if (index >= 0) {
          messages[index] = message;
        } else {
          messages.push(message);
        }
      }

      function render() {
        dom.connectButton.disabled = app.connecting;
        dom.refreshButton.disabled = !app.connected || !canUseWorkspace();
        dom.sendButton.disabled = app.busy || !app.selectedConversationId || !dom.composer.value.trim();
        dom.stopButton.disabled = !app.activeStreamId;
        dom.statusDot.className = "status-dot" + (app.connected ? " connected" : "") + (app.busy ? " busy" : "");
        dom.statusText.textContent = app.error ? app.error : app.status;
        dom.statusText.className = app.error ? "error" : "";
        renderExecutorStatus();
        dom.loginBox.className = "login-box" + (needsLogin() ? " visible" : "");
        dom.toolsButton.textContent = app.showTools ? "Hide Tools" : "Tools";

        renderTree();
        renderHeader();
        renderTranscript();
      }

      function renderExecutorStatus() {
        const executor = app.executor || {};
        const state = executor.state || "idle";
        const conversation = executor.conversationTitle ? " · " + executor.conversationTitle : "";
        const root = executor.root ? " · " + executor.root : "";
        const pid = executor.pid ? " · pid " + executor.pid : "";
        dom.executorText.textContent = "Executor: " + state + conversation + root + pid;
        dom.executorText.title = executor.message || "";
      }

      function needsLogin() {
        return Boolean(app.connected && app.auth && app.auth.auth_required && !app.auth.authenticated && !app.auth.guest);
      }

      function renderTree() {
        if (!app.connected) {
          dom.tree.innerHTML = "<div class='tree-empty'>Not connected.</div>";
          return;
        }
        if (needsLogin()) {
          dom.tree.innerHTML = "<div class='tree-empty'>Login required.</div>";
          return;
        }
        if (!app.workspace || !Array.isArray(app.workspace.tree_nodes)) {
          dom.tree.innerHTML = "<div class='tree-empty'>No workspace loaded.</div>";
          return;
        }
        const roots = buildTree(app.workspace);
        if (!roots.length) {
          dom.tree.innerHTML = "<div class='tree-empty'>No projects yet.</div>";
          return;
        }
        const parts = [];
        for (const item of roots) {
          renderTreeItem(parts, item, 0);
        }
        dom.tree.innerHTML = parts.join("");
        for (const button of dom.tree.querySelectorAll("[data-conversation-id]")) {
          button.addEventListener("click", () => {
            openConversation(Number(button.getAttribute("data-conversation-id")));
          });
        }
      }

      function buildTree(workspace) {
        const nodes = workspace.tree_nodes.slice().sort((left, right) => {
          if (left.sort_order !== right.sort_order) {
            return left.sort_order - right.sort_order;
          }
          return String(left.title || "").localeCompare(String(right.title || ""));
        });
        const byId = new Map();
        for (const node of nodes) {
          byId.set(String(node.id || ""), {
            node,
            conversation: (workspace.conversations_by_tree_node || {})[String(node.id)] || null,
            children: [],
          });
        }
        const roots = [];
        for (const item of byId.values()) {
          const parentId = item.node.parent_id == null ? "" : String(item.node.parent_id);
          if (parentId && byId.has(parentId)) {
            byId.get(parentId).children.push(item);
          } else {
            roots.push(item);
          }
        }
        return roots;
      }

      function renderTreeItem(parts, item, depth) {
        const node = item.node;
        const conversationId = item.conversation ? Number(item.conversation.id) : 0;
        const selected = conversationId && conversationId === app.selectedConversationId;
        const title = node.title || (item.conversation && item.conversation.title) || "Untitled";
        const glyph = node.node_type === "project" ? "P" : node.node_type === "category" ? "/" : "C";
        const count = node.node_type === "conversation" ? "" : String(item.children.length);
        const attrs = conversationId ? " data-conversation-id='" + conversationId + "'" : " aria-disabled='true'";
        parts.push(
          "<button type='button' class='tree-item " + escapeAttr(node.node_type || "") + (selected ? " selected" : "") + "'" +
          attrs +
          " style='padding-left:" + String(8 + depth * 15) + "px'>" +
          "<span class='tree-glyph'>" + escapeHtml(glyph) + "</span>" +
          "<span class='tree-title'>" + escapeHtml(title) + "</span>" +
          "<span class='tree-count'>" + escapeHtml(count) + "</span>" +
          "</button>",
        );
        for (const child of item.children) {
          renderTreeItem(parts, child, depth + 1);
        }
      }

      function renderHeader() {
        const snapshot = app.snapshot;
        if (!snapshot) {
          dom.chatTitle.textContent = app.selectedConversationId ? "Loading conversation" : "AIFW Chat";
          dom.chatPath.textContent = "";
          dom.modelChip.textContent = "";
          dom.agentChip.textContent = "";
          return;
        }
        dom.chatTitle.textContent = (snapshot.conversation && snapshot.conversation.title) || "Conversation";
        dom.chatPath.textContent = Array.isArray(snapshot.path)
          ? snapshot.path.map((node) => node.title).join(" / ")
          : "";
        dom.modelChip.textContent = (snapshot.effective_config && snapshot.effective_config.model) || "";
        dom.agentChip.textContent = (snapshot.effective_config && snapshot.effective_config.active_agent_name) || "";
      }

      function renderTranscript() {
        if (needsLogin()) {
          dom.transcript.innerHTML = "<div class='empty-state'>Login required.</div>";
          return;
        }
        if (!app.selectedConversationId) {
          dom.transcript.innerHTML = "<div class='empty-state'>Choose a conversation.</div>";
          return;
        }
        if (!app.snapshot || !Array.isArray(app.snapshot.messages)) {
          dom.transcript.innerHTML = "<div class='empty-state'>Loading conversation...</div>";
          return;
        }
        const parts = [];
        if (!app.snapshot.messages.length) {
          parts.push("<div class='empty-state'>No messages yet.</div>");
        } else {
          parts.push(app.snapshot.messages.map(renderMessage).join(""));
        }
        const movePrompt = renderExecutorMovePrompt();
        if (movePrompt) {
          parts.push(movePrompt);
        }
        dom.transcript.innerHTML = parts.join("");
        bindTranscriptActions();
      }

      function renderExecutorMovePrompt() {
        if (!shouldShowExecutorMovePrompt()) {
          return "";
        }
        const current = currentConversationDescriptor();
        const executor = app.executor || {};
        const attachedTitle = executor.conversationTitle || ("conversation " + executor.conversationId);
        const currentTitle = current ? current.title : "this conversation";
        return [
          "<article class='message executor-prompt'>",
          "<div class='message-head'>",
          "<span class='message-role'>VS Code build executor</span>",
          "<span>local prompt</span>",
          "</div>",
          "<div class='message-body'>",
          "<p>The build executor is attached to <strong>" + escapeHtml(attachedTitle) + "</strong>. Move it to <strong>" + escapeHtml(currentTitle) + "</strong>?</p>",
          "<div class='message-actions'>",
          "<button type='button' data-executor-move='yes'>Yes</button>",
          "<button type='button' class='secondary' data-executor-move='no'>No</button>",
          "</div>",
          "</div>",
          "</article>",
        ].join("");
      }

      function shouldShowExecutorMovePrompt() {
        const currentId = Number(app.selectedConversationId || 0);
        const attachedId = activeExecutorConversationId();
        if (!currentId || !attachedId || currentId === attachedId) {
          return false;
        }
        if (Number(app.dismissedExecutorPromptFor || 0) === currentId) {
          return false;
        }
        return Boolean(app.snapshot && app.snapshot.conversation);
      }

      function activeExecutorConversationId() {
        const executor = app.executor || {};
        const activeStates = new Set(["starting", "running", "warning", "stopping"]);
        if (!activeStates.has(String(executor.state || ""))) {
          return 0;
        }
        return Number(executor.conversationId || 0);
      }

      function bindTranscriptActions() {
        const yes = dom.transcript.querySelector("[data-executor-move='yes']");
        const no = dom.transcript.querySelector("[data-executor-move='no']");
        if (yes) {
          yes.addEventListener("click", () => {
            const conversation = currentConversationDescriptor();
            if (!conversation) {
              return;
            }
            app.dismissedExecutorPromptFor = app.selectedConversationId;
            vscode.postMessage({ type: "executor.move", conversation });
            saveState();
            render();
          });
        }
        if (no) {
          no.addEventListener("click", () => {
            app.dismissedExecutorPromptFor = app.selectedConversationId;
            saveState();
            render();
          });
        }
      }

      function renderMessage(message) {
        const role = String(message.role || "assistant");
        const structured = message.content_structured_json || {};
        const participant = structured.participant_name || message.agent_name_snapshot || role;
        const hidden = role === "tool" && !app.showTools;
        const statusClass = message.status === "error" ? " error" : "";
        const meta = [message.status, formatTime(message.created_at)].filter(Boolean).join(" · ");
        return [
          "<article class='message " + escapeAttr(role) + statusClass + (hidden ? " hidden" : "") + "'>",
          "<div class='message-head'>",
          "<span class='message-role'>" + escapeHtml(String(participant)) + "</span>",
          "<span>" + escapeHtml(meta) + "</span>",
          "</div>",
          "<div class='message-body'>" + renderMarkdown(String(message.content_markdown || "")) + "</div>",
          "</article>",
        ].join("");
      }

      function renderMarkdown(markdown) {
        if (!markdown.trim()) {
          return "<p></p>";
        }
        const blocks = [];
        const tick = String.fromCharCode(96);
        const fence = new RegExp(
          tick + tick + tick + "([^\\n" + tick + "]*)\\n([\\s\\S]*?)" + tick + tick + tick,
          "g",
        );
        let last = 0;
        let match;
        while ((match = fence.exec(markdown))) {
          if (match.index > last) {
            blocks.push(renderText(markdown.slice(last, match.index)));
          }
          blocks.push("<pre><code>" + escapeHtml(decodeHtmlEntities(match[2])) + "</code></pre>");
          last = fence.lastIndex;
        }
        if (last < markdown.length) {
          blocks.push(renderText(markdown.slice(last)));
        }
        return blocks.join("");
      }

      function renderText(text) {
        const paragraphs = text
          .split(/\n{2,}/)
          .map((part) => part.trim())
          .filter(Boolean);
        return paragraphs.map((part) => {
          const safe = escapeHtml(decodeHtmlEntities(part)).replace(/\n/g, "<br>");
          return "<p>" + renderInlineCode(safe) + "</p>";
        }).join("");
      }

      function renderInlineCode(safeHtml) {
        const tick = String.fromCharCode(96);
        const inlineCode = new RegExp(tick + "([^" + tick + "]+)" + tick, "g");
        return safeHtml.replace(inlineCode, "<code>$1</code>");
      }

      function decodeHtmlEntities(text) {
        let previous = String(text);
        for (let index = 0; index < 3; index += 1) {
          const current = previous
            .replace(/&nbsp;/g, " ")
            .replace(/&amp;/g, "&")
            .replace(/&lt;/g, "<")
            .replace(/&gt;/g, ">")
            .replace(/&quot;/g, '"')
            .replace(/&apos;/g, "'")
            .replace(/&#x27;/gi, "'")
            .replace(/&#39;/g, "'");
          if (current === previous) {
            return current;
          }
          previous = current;
        }
        return previous;
      }

      function closeTransport(closeRemoteSession) {
        closed = true;
        if (pollAbort) {
          pollAbort.abort();
          pollAbort = null;
        }
        closeSocket();
        if (closeRemoteSession && app.transport === "http" && app.clientId) {
          fetch(baseUrl() + "/session/close", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              [CLIENT_ID_HEADER]: app.clientId,
            },
            body: "{}",
          }).catch(() => undefined);
        }
        for (const request of pending.values()) {
          clearTimeout(request.timer);
          request.reject(new Error("Connection closed."));
        }
        pending.clear();
      }

      function closeSocket() {
        const current = socket;
        socket = null;
        if (current) {
          try {
            current.close();
          } catch (error) {
            // Ignore close failures during teardown.
          }
        }
      }

      function resolvePending(payload) {
        const request = pending.get(payload.id);
        if (!request) {
          return;
        }
        pending.delete(payload.id);
        clearTimeout(request.timer);
        if (payload.ok) {
          request.resolve(payload.result || {});
        } else {
          request.reject(new Error((payload.error && payload.error.message) || "Backend request failed."));
        }
      }

      function formatPhase(phase, data) {
        const seconds = typeof data.total_seconds === "number" ? " " + Math.round(data.total_seconds) + "s" : "";
        if (phase === "running_tools") {
          return "Running tools" + seconds;
        }
        if (phase === "consulting_agent") {
          return "Consulting agent" + seconds;
        }
        if (phase === "searching_web") {
          return "Searching web" + seconds;
        }
        if (phase === "finalizing") {
          return "Finalizing" + seconds;
        }
        return phase.charAt(0).toUpperCase() + phase.slice(1).replace(/_/g, " ") + seconds;
      }

      function formatTime(value) {
        if (!value) {
          return "";
        }
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) {
          return "";
        }
        return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      }

      function scrollTranscriptToBottom() {
        requestAnimationFrame(() => {
          dom.transcript.scrollTop = dom.transcript.scrollHeight;
        });
      }

      function saveState() {
        vscode.setState({
          target: app.target,
          workspace: app.workspace,
          selectedConversationId: app.selectedConversationId,
          snapshot: app.snapshot,
          executor: app.executor,
          dismissedExecutorPromptFor: app.dismissedExecutorPromptFor,
          showTools: app.showTools,
        });
      }

      function parseJson(value) {
        try {
          return JSON.parse(String(value));
        } catch (error) {
          return null;
        }
      }

      function formatError(error) {
        if (error && error.name === "AbortError") {
          return "Request timed out.";
        }
        return error && error.message ? error.message : String(error);
      }

      function delay(ms) {
        return new Promise((resolve) => setTimeout(resolve, ms));
      }

      function makeRequestId() {
        if (crypto && typeof crypto.randomUUID === "function") {
          return crypto.randomUUID();
        }
        return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
      }

      function escapeHtml(value) {
        return String(value)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }

      function escapeAttr(value) {
        return escapeHtml(value).replace(/\s+/g, "-");
      }
    </script>
  </body>
</html>`
    .replace(/__CSP__/g, escapeHtml(csp))
    .replace(/__NONCE__/g, nonce)
    .replace("__INITIAL_CONFIG__", initialJson)
    .replace("__INITIAL_EXECUTOR_STATUS__", executorJson);
}

function makeNonce() {
  let text = "";
  const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  for (let index = 0; index < 32; index += 1) {
    text += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  return text;
}

class BuildExecutorManager {
  constructor(context, output, notify) {
    this.context = context;
    this.output = output;
    this.notify = notify;
    this.child = null;
    this.pendingConversation = null;
    this.status = {
      state: "idle",
      root: "",
      pid: null,
      conversationId: null,
      conversationTitle: "",
      message: "Build executor has not been started.",
    };
  }

  statusSnapshot() {
    return { ...this.status };
  }

  ensureForConversation(conversation) {
    const normalized = normalizeConversation(conversation);
    if (!normalized) {
      this.updateStatus({
        ...this.status,
        message: "Open a conversation before starting the build executor.",
      });
      return;
    }
    const attachedId = Number(this.status.conversationId || 0);
    if (this.child && attachedId && attachedId !== normalized.id) {
      this.updateStatus({
        ...this.status,
        message: "Build executor is attached to " + (this.status.conversationTitle || "another conversation") + ".",
      });
      return;
    }
    this.startForConversation(normalized);
  }

  moveToConversation(conversation) {
    const normalized = normalizeConversation(conversation);
    if (!normalized) {
      this.updateStatus({
        ...this.status,
        message: "Open a conversation before moving the build executor.",
      });
      return;
    }
    if (this.child) {
      this.pendingConversation = normalized;
      this.stop();
      return;
    }
    this.startForConversation(normalized, { force: true });
  }

  startForConversation(conversation, options = {}) {
    const normalized = normalizeConversation(conversation);
    if (!normalized) {
      this.updateStatus({
        ...this.status,
        message: "Open a conversation before starting the build executor.",
      });
      return;
    }
    const config = vscode.workspace.getConfiguration("aifw");
    const autoStart = config.get("autoStartBuildExecutor", true);
    if (!options.force && !autoStart) {
      this.updateStatus({
        state: "disabled",
        root: "",
        pid: null,
        conversationId: normalized.id,
        conversationTitle: normalized.title,
        message: "Build executor auto-start is disabled.",
      });
      return;
    }
    if (this.child) {
      this.updateStatus({
        ...this.status,
        message: "Build executor is already running for " + (this.status.conversationTitle || "this conversation") + ".",
      });
      return;
    }

    const root = resolveExecutorRoot(this.context, config);
    if (!root) {
      this.updateStatus({
        state: "stopped",
        root: "",
        pid: null,
        conversationId: normalized.id,
        conversationTitle: normalized.title,
        message: "Open a workspace folder or set aifw.executorRoot to start the build executor.",
      });
      return;
    }

    const scriptPath = path.resolve(this.context.extensionPath, "..", "executors", "file_executor.py");
    if (!fs.existsSync(scriptPath)) {
      this.updateStatus({
        state: "error",
        root,
        pid: null,
        conversationId: normalized.id,
        conversationTitle: normalized.title,
        message: "Missing bundled executor script: " + scriptPath,
      });
      return;
    }

    const backend = readConfig();
    const pythonPath = String(config.get("pythonPath", "python3") || "python3");
    const login = String(config.get("executorLogin", "") || "").trim();
    const password = String(config.get("executorPassword", "") || "");
    const name = "VS Code build executor: " + path.basename(root) + " -> " + normalized.title;
    const args = [
      scriptPath,
      "--host",
      backend.host,
      "--port",
      String(backend.port),
      "--conversation-id",
      String(normalized.id),
      "--root",
      root,
      "--enable",
      "build",
      "--name",
      name,
    ];
    if (login) {
      args.push("--login", login);
      if (password) {
        args.push("--password", password);
      }
    }

    this.output.appendLine("Starting build executor:");
    this.output.appendLine("  cwd: " + root);
    this.output.appendLine("  conversation: " + normalized.title + " (" + normalized.id + ")");
    this.output.appendLine("  command: " + pythonPath + " " + args.map(shellQuoteForLog).join(" "));

    const child = childProcess.spawn(pythonPath, args, {
      cwd: root,
      env: process.env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    this.child = child;
    this.updateStatus({
      state: "starting",
      root,
      pid: child.pid || null,
      conversationId: normalized.id,
      conversationTitle: normalized.title,
      message: "Starting build-enabled executor for " + normalized.title + ".",
    });

    child.stdout.on("data", (chunk) => {
      const text = chunk.toString();
      this.output.append(text);
      if (this.child === child) {
        this.updateStatus({
          state: "running",
          root,
          pid: child.pid || null,
          conversationId: normalized.id,
          conversationTitle: normalized.title,
          message: lastLine(text) || "Build executor is running.",
        });
      }
    });

    child.stderr.on("data", (chunk) => {
      const text = chunk.toString();
      this.output.append(text);
      if (this.child === child) {
        this.updateStatus({
          state: "warning",
          root,
          pid: child.pid || null,
          conversationId: normalized.id,
          conversationTitle: normalized.title,
          message: lastLine(text) || "Build executor wrote to stderr.",
        });
      }
    });

    child.on("error", (error) => {
      if (this.child === child) {
        this.child = null;
      }
      this.output.appendLine("Executor spawn failed: " + error.message);
      this.updateStatus({
        state: "error",
        root,
        pid: null,
        conversationId: normalized.id,
        conversationTitle: normalized.title,
        message: error.message,
      });
    });

    child.on("exit", (code, signal) => {
      if (this.child === child) {
        this.child = null;
      }
      const clean = code === 0 || signal === "SIGTERM";
      const message = signal
        ? "Build executor stopped by signal " + signal + "."
        : "Build executor exited with code " + String(code) + ".";
      this.output.appendLine(message);
      const pending = this.pendingConversation;
      this.pendingConversation = null;
      this.updateStatus({
        state: clean ? "stopped" : "error",
        root,
        pid: null,
        conversationId: normalized.id,
        conversationTitle: normalized.title,
        message,
      });
      if (pending) {
        setTimeout(() => this.startForConversation(pending, { force: true }), 80);
      }
    });
  }

  restart() {
    const conversation = normalizeConversation({
      id: this.status.conversationId,
      title: this.status.conversationTitle,
    });
    if (!conversation) {
      this.updateStatus({
        ...this.status,
        message: "Join a conversation before restarting the build executor.",
      });
      return;
    }
    this.moveToConversation(conversation);
  }

  stop() {
    const child = this.child;
    if (!child) {
      this.updateStatus({
        ...this.status,
        state: this.status.state === "disabled" ? "disabled" : "stopped",
        pid: null,
        message: "Build executor is not running.",
      });
      return;
    }
    this.output.appendLine("Stopping build executor.");
    this.updateStatus({
      ...this.status,
      state: "stopping",
      message: "Stopping build executor.",
    });
    child.kill("SIGTERM");
  }

  updateStatus(status) {
    this.status = { ...status };
    this.notify(this.statusSnapshot());
  }
}

function normalizeConversation(value) {
  if (!value || typeof value !== "object") {
    return null;
  }
  const id = Number(value.id);
  if (!Number.isFinite(id) || id <= 0) {
    return null;
  }
  return {
    id,
    title: String(value.title || "Conversation " + id),
  };
}

function resolveExecutorRoot(context, config) {
  const configured = String(config.get("executorRoot", "") || "").trim();
  if (configured) {
    return path.resolve(expandHome(configured));
  }
  const folders = vscode.workspace.workspaceFolders || [];
  const folder = folders.find((item) => item.uri && item.uri.scheme === "file");
  if (folder) {
    return folder.uri.fsPath;
  }
  return path.resolve(context.extensionPath, "..");
}

function expandHome(value) {
  if (value === "~") {
    return process.env.HOME || value;
  }
  if (value.startsWith("~/")) {
    return path.join(process.env.HOME || "~", value.slice(2));
  }
  return value;
}

function shellQuoteForLog(value) {
  const text = String(value);
  if (/^[A-Za-z0-9_./:=@+-]+$/.test(text)) {
    return text;
  }
  return "'" + text.replace(/'/g, "'\\''") + "'";
}

function lastLine(value) {
  return String(value || "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
    .pop() || "";
}

module.exports = {
  activate,
  deactivate,
};
