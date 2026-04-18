const extensionApi = globalThis.browser;

const DEFAULT_BACKEND_HOST = "http://127.0.0.1:8765";
const CLIENT_ID_HEADER = "X-Workspace-Client-ID";
const REQUEST_TIMEOUT_MS = 10_000;
const EVENT_POLL_SECONDS = 25;
const HEARTBEAT_INTERVAL_MS = 10_000;
const TOOL_LEASE_SECONDS = 30;
const SUPPORTED_TOOLS = ["browser.get_url", "browser.set_url"];

const STATUS = {
  CONNECTED: "connected",
  CONNECTING: "connecting",
  DISCONNECTED: "disconnected",
};

const STATUS_LABELS = {
  [STATUS.CONNECTED]: "Connected",
  [STATUS.CONNECTING]: "Connecting",
  [STATUS.DISCONNECTED]: "Disconnected",
};

const ICON_PATHS = {
  [STATUS.CONNECTED]: {
    16: "icons/status-green.svg",
    32: "icons/status-green.svg",
  },
  [STATUS.CONNECTING]: {
    16: "icons/status-yellow.svg",
    32: "icons/status-yellow.svg",
  },
  [STATUS.DISCONNECTED]: {
    16: "icons/status-red.svg",
    32: "icons/status-red.svg",
  },
};

const tabStates = new Map();
const tabConnections = new Map();
let cachedDefaultHost = DEFAULT_BACKEND_HOST;

class BackendHTTPClient {
  constructor(baseUrl) {
    this.baseUrl = baseUrl;
    this.clientId = null;
    this.abortControllers = new Set();
    this.openPromise = null;
  }

  async openSession() {
    if (this.clientId) {
      return this.clientId;
    }
    if (this.openPromise) {
      return this.openPromise;
    }
    this.openPromise = (async () => {
      const payload = await this.fetchJson("/session/open", {
        method: "POST",
        body: {},
      });
      const result = isPlainObject(payload.result) ? payload.result : null;
      const clientId = String(result?.client_id || "").trim();
      if (!clientId) {
        throw new Error("Backend did not return a client_id.");
      }
      this.clientId = clientId;
      return clientId;
    })();
    try {
      return await this.openPromise;
    } finally {
      this.openPromise = null;
    }
  }

  async request(method, params = {}, options = {}) {
    const clientId = await this.openSession();
    const payload = await this.fetchJson("/rpc", {
      method: "POST",
      headers: {
        [CLIENT_ID_HEADER]: clientId,
      },
      body: {
        id: makeRequestId(),
        method,
        params,
      },
      timeoutMs: options.timeoutMs ?? REQUEST_TIMEOUT_MS,
    });
    if (!payload.ok) {
      throw new Error(extractPayloadError(payload) || `Backend request failed: ${method}`);
    }
    return isPlainObject(payload.result) ? payload.result : {};
  }

  async pollEvents(timeoutSeconds = EVENT_POLL_SECONDS) {
    const clientId = await this.openSession();
    const query = new URLSearchParams({
      client_id: clientId,
      timeout: String(timeoutSeconds),
    });
    const payload = await this.fetchJson(`/events?${query.toString()}`, {
      timeoutMs: timeoutSeconds * 1000 + REQUEST_TIMEOUT_MS + 1_000,
    });
    if (!Array.isArray(payload.events)) {
      return [];
    }
    return payload.events.filter((item) => isPlainObject(item));
  }

  async closeSession() {
    const clientId = this.clientId;
    this.clientId = null;
    this.abortPendingRequests();
    if (!clientId) {
      return;
    }
    try {
      await this.fetchJson("/session/close", {
        method: "POST",
        headers: {
          [CLIENT_ID_HEADER]: clientId,
        },
        body: {},
        timeoutMs: 5_000,
      });
    } catch (error) {
      console.debug("closeSession failed", error);
    } finally {
      this.abortPendingRequests();
    }
  }

  abortPendingRequests() {
    for (const controller of this.abortControllers) {
      controller.abort();
    }
    this.abortControllers.clear();
  }

  async fetchJson(path, options = {}) {
    const controller = new AbortController();
    const timeoutMs = options.timeoutMs ?? REQUEST_TIMEOUT_MS;
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);
    this.abortControllers.add(controller);
    try {
      const response = await fetch(`${this.baseUrl}${path}`, {
        method: options.method ?? "GET",
        headers: {
          Accept: "application/json",
          ...(options.body === undefined ? {} : { "Content-Type": "application/json" }),
          ...(options.headers || {}),
        },
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: controller.signal,
      });
      const text = await response.text();
      let payload;
      try {
        payload = text ? JSON.parse(text) : {};
      } catch (error) {
        throw new Error("Backend returned invalid JSON.");
      }
      if (!response.ok) {
        throw new Error(extractPayloadError(payload) || response.statusText || `HTTP ${response.status}`);
      }
      if (!isPlainObject(payload)) {
        throw new Error("Backend returned an unexpected response shape.");
      }
      return payload;
    } catch (error) {
      if (error?.name === "AbortError") {
        throw new Error(`Request timed out while calling ${path}.`);
      }
      throw normalizeError(error);
    } finally {
      clearTimeout(timeoutId);
      this.abortControllers.delete(controller);
    }
  }
}

class TabExecutorConnection {
  constructor({ tabId, windowId, baseUrl, conversationId, conversationPath, conversationTitle, onFatalError }) {
    this.tabId = tabId;
    this.windowId = windowId;
    this.baseUrl = baseUrl;
    this.conversationId = conversationId;
    this.conversationPath = conversationPath;
    this.conversationTitle = conversationTitle;
    this.onFatalError = onFatalError;
    this.client = new BackendHTTPClient(baseUrl);
    this.closed = false;
    this.registered = false;
    this.heartbeatHandle = null;
    this.toolQueue = Promise.resolve();
  }

  async start() {
    await this.client.openSession();
    const response = await this.client.request(
      "executor.register",
      {
        name: `firefox-tab-${this.tabId}`,
        conversation_ids: [this.conversationId],
        allowed_roots: [],
        unsafe_full_access: false,
        supported_tools: SUPPORTED_TOOLS,
      },
      { timeoutMs: REQUEST_TIMEOUT_MS },
    );
    this.registered = true;
    this.startHeartbeatLoop();
    void this.runEventLoop();
    const initialRequests = Array.isArray(response.tool_requests) ? response.tool_requests : [];
    for (const request of initialRequests) {
      if (isPlainObject(request)) {
        this.enqueueToolRequest(request);
      }
    }
  }

  startHeartbeatLoop() {
    if (this.heartbeatHandle !== null) {
      clearInterval(this.heartbeatHandle);
    }
    this.heartbeatHandle = setInterval(() => {
      void this.sendHeartbeat();
    }, HEARTBEAT_INTERVAL_MS);
  }

  async sendHeartbeat() {
    if (this.closed) {
      return;
    }
    try {
      await this.client.request(
        "executor.heartbeat",
        { lease_seconds: TOOL_LEASE_SECONDS },
        { timeoutMs: REQUEST_TIMEOUT_MS },
      );
    } catch (error) {
      this.fail(error);
    }
  }

  async runEventLoop() {
    try {
      while (!this.closed) {
        const events = await this.client.pollEvents(EVENT_POLL_SECONDS);
        for (const event of events) {
          if (this.closed) {
            return;
          }
          const eventName = String(event.event || "");
          if (eventName !== "tool.requested") {
            continue;
          }
          const data = isPlainObject(event.data) ? event.data : {};
          const toolRequest = isPlainObject(data.tool_request) ? data.tool_request : null;
          if (toolRequest) {
            this.enqueueToolRequest(toolRequest);
          }
        }
      }
    } catch (error) {
      if (!this.closed) {
        this.fail(error);
      }
    }
  }

  enqueueToolRequest(toolRequest) {
    this.toolQueue = this.toolQueue
      .catch(() => undefined)
      .then(() => this.handleToolRequest(toolRequest));
  }

  async handleToolRequest(toolRequest) {
    if (this.closed) {
      return;
    }
    const toolRequestId = Number(toolRequest.id);
    const toolName = String(toolRequest.tool_name || "").trim();
    const argumentsJson = isPlainObject(toolRequest.arguments_json) ? toolRequest.arguments_json : {};
    try {
      await this.client.request(
        "tool.claim",
        { tool_request_id: toolRequestId, lease_seconds: TOOL_LEASE_SECONDS },
        { timeoutMs: 15_000 },
      );
    } catch (error) {
      if (!this.closed) {
        console.debug(`Could not claim tool request ${toolRequestId}`, error);
      }
      return;
    }

    try {
      const result = await this.executeTool(toolName, argumentsJson);
      if (this.closed) {
        return;
      }
      await this.client.request(
        "tool.submit_result",
        { tool_request_id: toolRequestId, result },
        { timeoutMs: 60_000 },
      );
    } catch (error) {
      if (this.closed) {
        return;
      }
      try {
        await this.client.request(
          "tool.submit_error",
          { tool_request_id: toolRequestId, error_text: errorMessage(error) },
          { timeoutMs: 60_000 },
        );
      } catch (submitError) {
        this.fail(submitError);
      }
    }
  }

  async executeTool(toolName, argumentsJson) {
    if (toolName === "browser.get_url") {
      const tab = await extensionApi.tabs.get(this.tabId);
      return {
        url: String(tab.url || ""),
        title: String(tab.title || ""),
        tab_id: tab.id ?? this.tabId,
        window_id: tab.windowId ?? this.windowId,
      };
    }
    if (toolName === "browser.set_url") {
      const rawUrl = String(argumentsJson.url || "").trim();
      const targetUrl = normalizeNavigationTarget(rawUrl);
      await extensionApi.tabs.update(this.tabId, { url: targetUrl });
      const tab = await waitForTabLoad(this.tabId, 15_000);
      return {
        requested_url: targetUrl,
        url: String(tab.url || targetUrl),
        title: String(tab.title || ""),
        status: String(tab.status || ""),
        tab_id: tab.id ?? this.tabId,
        window_id: tab.windowId ?? this.windowId,
      };
    }
    throw new Error(`Unsupported tool: ${toolName}`);
  }

  fail(error) {
    if (this.closed) {
      return;
    }
    void this.close({ skipUnregister: true }).finally(() => {
      this.onFatalError(normalizeError(error));
    });
  }

  async close(options = {}) {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.heartbeatHandle !== null) {
      clearInterval(this.heartbeatHandle);
      this.heartbeatHandle = null;
    }
    this.client.abortPendingRequests();
    if (!options.skipUnregister && this.registered) {
      try {
        await this.client.request("executor.unregister", {}, { timeoutMs: 5_000 });
      } catch (error) {
        console.debug("executor.unregister failed", error);
      }
    }
    this.registered = false;
    await this.client.closeSession();
  }
}

void initializeExtension();

extensionApi.runtime.onMessage.addListener((message) => {
  return handleMessage(message);
});

extensionApi.tabs.onRemoved.addListener((tabId) => {
  void disconnectTabConnection(tabId, { errorMessage: "" });
  tabStates.delete(tabId);
});

extensionApi.tabs.onCreated.addListener((tab) => {
  if (typeof tab.id !== "number") {
    return;
  }
  const state = ensureTabState(tab.id);
  void applyActionState(tab.id, state);
});

async function initializeExtension() {
  await loadStoredDefaultHost();
  const tabs = await extensionApi.tabs.query({});
  for (const tab of tabs) {
    if (typeof tab.id !== "number") {
      continue;
    }
    const state = ensureTabState(tab.id);
    await applyActionState(tab.id, state);
  }
}

async function handleMessage(message) {
  if (!isPlainObject(message)) {
    throw new Error("Invalid extension message.");
  }
  const type = String(message.type || "").trim();
  if (type === "workspace.getPopupState") {
    return getPopupState(requireTabId(message.tabId));
  }
  if (type === "workspace.loadTree") {
    return loadTreeForTab(requireTabId(message.tabId), String(message.host || ""));
  }
  if (type === "workspace.connectTab") {
    return connectTabToConversation({
      tabId: requireTabId(message.tabId),
      host: String(message.host || ""),
      conversationId: requireConversationId(message.conversationId),
      conversationPath: String(message.conversationPath || ""),
      conversationTitle: String(message.conversationTitle || ""),
    });
  }
  if (type === "workspace.disconnectTab") {
    return disconnectTabConnection(requireTabId(message.tabId), { errorMessage: "" });
  }
  throw new Error(`Unsupported extension message: ${type}`);
}

async function getPopupState(tabId) {
  const state = ensureTabState(tabId);
  if (!state.hostInput) {
    state.hostInput = cachedDefaultHost;
  }
  return serializeState(state);
}

async function loadTreeForTab(tabId, rawHostInput) {
  const state = ensureTabState(tabId);
  const nextHostInput = String(rawHostInput || state.hostInput || cachedDefaultHost).trim() || cachedDefaultHost;
  updateTabState(tabId, {
    hostInput: nextHostInput,
    lastError: "",
  });
  try {
    const normalizedHost = normalizeBackendHost(nextHostInput);
    const workspace = await fetchWorkspaceSnapshot(normalizedHost);
    updateTabState(tabId, {
      hostInput: normalizedHost,
      treeHost: normalizedHost,
      tree: buildWorkspaceTree(workspace),
      lastError: "",
    });
    await rememberDefaultHost(normalizedHost);
    return serializeState(ensureTabState(tabId));
  } catch (error) {
    updateTabState(tabId, {
      lastError: errorMessage(error),
    });
    throw normalizeError(error);
  }
}

async function connectTabToConversation({ tabId, host, conversationId, conversationPath, conversationTitle }) {
  const state = ensureTabState(tabId);
  const normalizedHost = normalizeBackendHost(host || state.treeHost || state.hostInput || cachedDefaultHost);
  if (
    state.status === STATUS.CONNECTED &&
    state.connectedHost === normalizedHost &&
    state.conversationId === conversationId
  ) {
    return serializeState(state);
  }

  await rememberDefaultHost(normalizedHost);
  await disconnectTabConnection(tabId, { errorMessage: "" });

  updateTabState(tabId, {
    status: STATUS.CONNECTING,
    hostInput: normalizedHost,
    treeHost: normalizedHost,
    connectedHost: null,
    lastError: "",
  });

  const tab = await extensionApi.tabs.get(tabId);
  const connection = new TabExecutorConnection({
    tabId,
    windowId: tab.windowId,
    baseUrl: normalizedHost,
    conversationId,
    conversationPath,
    conversationTitle,
    onFatalError: (error) => {
      void handleConnectionFailure(tabId, connection, error);
    },
  });
  tabConnections.set(tabId, connection);

  try {
    await connection.start();
    updateTabState(tabId, {
      status: STATUS.CONNECTED,
      hostInput: normalizedHost,
      treeHost: normalizedHost,
      connectedHost: normalizedHost,
      conversationId,
      conversationPath,
      conversationTitle,
      lastError: "",
    });
    return serializeState(ensureTabState(tabId));
  } catch (error) {
    if (tabConnections.get(tabId) === connection) {
      tabConnections.delete(tabId);
    }
    await connection.close({ skipUnregister: true });
    updateTabState(tabId, {
      status: STATUS.DISCONNECTED,
      connectedHost: null,
      conversationId: null,
      conversationPath: "",
      conversationTitle: "",
      lastError: errorMessage(error),
    });
    throw normalizeError(error);
  }
}

async function disconnectTabConnection(tabId, options = {}) {
  const connection = tabConnections.get(tabId);
  if (connection) {
    tabConnections.delete(tabId);
    await connection.close();
  }
  updateTabState(tabId, {
    status: STATUS.DISCONNECTED,
    connectedHost: null,
    conversationId: null,
    conversationPath: "",
    conversationTitle: "",
    lastError: String(options.errorMessage || ""),
  });
  return serializeState(ensureTabState(tabId));
}

async function handleConnectionFailure(tabId, connection, error) {
  if (tabConnections.get(tabId) !== connection) {
    return;
  }
  tabConnections.delete(tabId);
  updateTabState(tabId, {
    status: STATUS.DISCONNECTED,
    connectedHost: null,
    conversationId: null,
    conversationPath: "",
    conversationTitle: "",
    lastError: errorMessage(error),
  });
}

function ensureTabState(tabId) {
  if (!tabStates.has(tabId)) {
    tabStates.set(tabId, {
      tabId,
      status: STATUS.DISCONNECTED,
      hostInput: cachedDefaultHost,
      treeHost: null,
      connectedHost: null,
      conversationId: null,
      conversationPath: "",
      conversationTitle: "",
      tree: [],
      lastError: "",
      updatedAt: Date.now(),
    });
  }
  return tabStates.get(tabId);
}

function updateTabState(tabId, partial) {
  const state = ensureTabState(tabId);
  Object.assign(state, partial, { updatedAt: Date.now() });
  void applyActionState(tabId, state);
  return state;
}

async function applyActionState(tabId, state) {
  try {
    await extensionApi.browserAction.setIcon({
      tabId,
      path: ICON_PATHS[state.status] || ICON_PATHS[STATUS.DISCONNECTED],
    });
    await extensionApi.browserAction.setTitle({
      tabId,
      title: buildActionTitle(state),
    });
  } catch (error) {
    console.debug(`Could not update browser action for tab ${tabId}`, error);
  }
}

function buildActionTitle(state) {
  if (state.status === STATUS.CONNECTED && state.conversationPath) {
    return `OpenAI Workspace Client\n${STATUS_LABELS[state.status]}: ${state.conversationPath}`;
  }
  if (state.status === STATUS.CONNECTING) {
    return `OpenAI Workspace Client\n${STATUS_LABELS[state.status]} to ${state.hostInput}`;
  }
  return `OpenAI Workspace Client\n${STATUS_LABELS[state.status]}`;
}

function serializeState(state) {
  return {
    tabId: state.tabId,
    status: state.status,
    hostInput: state.hostInput,
    treeHost: state.treeHost,
    connectedHost: state.connectedHost,
    conversationId: state.conversationId,
    conversationPath: state.conversationPath,
    conversationTitle: state.conversationTitle,
    tree: state.tree,
    lastError: state.lastError,
    updatedAt: state.updatedAt,
  };
}

async function fetchWorkspaceSnapshot(baseUrl) {
  const client = new BackendHTTPClient(baseUrl);
  try {
    return await client.request("workspace.load", {}, { timeoutMs: REQUEST_TIMEOUT_MS });
  } finally {
    await client.closeSession();
  }
}

function buildWorkspaceTree(workspace) {
  const treeNodes = Array.isArray(workspace.tree_nodes) ? workspace.tree_nodes : [];
  const conversationsByTreeNode = isPlainObject(workspace.conversations_by_tree_node)
    ? workspace.conversations_by_tree_node
    : {};
  const byId = new Map();
  const roots = [];

  for (const node of treeNodes) {
    if (!isPlainObject(node)) {
      continue;
    }
    const nodeId = Number(node.id);
    if (!Number.isInteger(nodeId)) {
      continue;
    }
    const conversation = isPlainObject(conversationsByTreeNode[String(nodeId)])
      ? conversationsByTreeNode[String(nodeId)]
      : null;
    byId.set(nodeId, {
      nodeId,
      parentId: node.parent_id == null ? null : Number(node.parent_id),
      projectId: Number(node.project_id || 0),
      nodeType: String(node.node_type || ""),
      title: String(node.title || ""),
      sortOrder: Number(node.sort_order || 0),
      conversationId: conversation ? Number(conversation.id || 0) : null,
      children: [],
      path: "",
    });
  }

  for (const node of byId.values()) {
    if (node.parentId !== null && byId.has(node.parentId)) {
      byId.get(node.parentId).children.push(node);
      continue;
    }
    if (node.nodeType === "project") {
      roots.push(node);
    }
  }

  sortTreeNodes(roots);
  populatePaths(roots, "");
  return roots;
}

function sortTreeNodes(nodes) {
  nodes.sort((left, right) => {
    const sortDelta = Number(left.sortOrder || 0) - Number(right.sortOrder || 0);
    if (sortDelta !== 0) {
      return sortDelta;
    }
    const idDelta = Number(left.nodeId || 0) - Number(right.nodeId || 0);
    if (idDelta !== 0) {
      return idDelta;
    }
    return String(left.title || "").localeCompare(String(right.title || ""), undefined, {
      sensitivity: "base",
    });
  });
  for (const node of nodes) {
    sortTreeNodes(node.children);
  }
}

function populatePaths(nodes, parentPath) {
  for (const node of nodes) {
    node.path = parentPath ? `${parentPath} / ${node.title}` : node.title;
    populatePaths(node.children, node.path);
  }
}

async function loadStoredDefaultHost() {
  try {
    const stored = await extensionApi.storage.local.get("defaultHost");
    const defaultHost = String(stored.defaultHost || "").trim();
    if (defaultHost) {
      cachedDefaultHost = normalizeBackendHost(defaultHost);
    }
  } catch (error) {
    console.debug("Could not load default host", error);
  }
}

async function rememberDefaultHost(host) {
  cachedDefaultHost = host;
  try {
    await extensionApi.storage.local.set({ defaultHost: host });
  } catch (error) {
    console.debug("Could not persist default host", error);
  }
}

function normalizeBackendHost(input) {
  const raw = String(input || "").trim() || cachedDefaultHost || DEFAULT_BACKEND_HOST;
  const candidate = /^[a-z][a-z\d+\-.]*:\/\//i.test(raw) ? raw : `http://${raw}`;
  let url;
  try {
    url = new URL(candidate);
  } catch (error) {
    throw new Error(`Invalid backend host: ${raw}`);
  }
  if (!["http:", "https:"].includes(url.protocol)) {
    throw new Error("Backend host must use http:// or https://.");
  }
  if (!url.hostname) {
    throw new Error("Backend host is missing a hostname.");
  }
  if (!url.port) {
    url.port = "8765";
  }
  url.username = "";
  url.password = "";
  url.pathname = "/";
  url.search = "";
  url.hash = "";
  return url.origin;
}

function normalizeNavigationTarget(rawUrl) {
  const text = String(rawUrl || "").trim();
  if (!text) {
    throw new Error("browser.set_url requires a non-empty url.");
  }
  const candidate = /^[a-z][a-z\d+\-.]*:/i.test(text) ? text : `https://${text}`;
  try {
    return new URL(candidate).toString();
  } catch (error) {
    throw new Error(`Invalid navigation target: ${text}`);
  }
}

function requireTabId(value) {
  const tabId = Number(value);
  if (!Number.isInteger(tabId)) {
    throw new Error("A numeric tabId is required.");
  }
  return tabId;
}

function requireConversationId(value) {
  const conversationId = Number(value);
  if (!Number.isInteger(conversationId) || conversationId <= 0) {
    throw new Error("A numeric conversationId is required.");
  }
  return conversationId;
}

function makeRequestId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID();
  }
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function extractPayloadError(payload) {
  if (!isPlainObject(payload)) {
    return "";
  }
  if (isPlainObject(payload.error)) {
    const message = String(payload.error.message || "").trim();
    if (message) {
      return message;
    }
  }
  return String(payload.message || "").trim();
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function normalizeError(error) {
  if (error instanceof Error) {
    return error;
  }
  return new Error(String(error || "Unknown error"));
}

function errorMessage(error) {
  return normalizeError(error).message;
}

async function waitForTabLoad(tabId, timeoutMs) {
  return new Promise((resolve, reject) => {
    let settled = false;

    const cleanup = () => {
      clearTimeout(timeoutId);
      extensionApi.tabs.onUpdated.removeListener(onUpdated);
      extensionApi.tabs.onRemoved.removeListener(onRemoved);
    };

    const settle = (fn, value) => {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      fn(value);
    };

    const onUpdated = (updatedTabId, changeInfo, tab) => {
      if (updatedTabId !== tabId) {
        return;
      }
      if (changeInfo.status === "complete" || tab.status === "complete") {
        settle(resolve, tab);
      }
    };

    const onRemoved = (removedTabId) => {
      if (removedTabId === tabId) {
        settle(reject, new Error("Controlled tab was closed."));
      }
    };

    const timeoutId = setTimeout(async () => {
      try {
        const tab = await extensionApi.tabs.get(tabId);
        settle(resolve, tab);
      } catch (error) {
        settle(reject, normalizeError(error));
      }
    }, timeoutMs);

    extensionApi.tabs.onUpdated.addListener(onUpdated);
    extensionApi.tabs.onRemoved.addListener(onRemoved);
  });
}
