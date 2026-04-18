const extensionApi = globalThis.browser;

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

const elements = {};
let activeTabId = null;
let latestState = null;
let refreshTimer = null;
let pendingAction = false;
let transientError = "";

document.addEventListener("DOMContentLoaded", () => {
  void initializePopup();
});

window.addEventListener("unload", () => {
  if (refreshTimer !== null) {
    clearInterval(refreshTimer);
  }
});

async function initializePopup() {
  cacheElements();
  elements.connectForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void handleLoadTree();
  });
  elements.disconnectButton.addEventListener("click", () => {
    void handleDisconnect();
  });

  const tabs = await extensionApi.tabs.query({ active: true, currentWindow: true });
  if (!tabs.length || typeof tabs[0].id !== "number") {
    transientError = "No active tab is available.";
    renderState(
      {
        status: STATUS.DISCONNECTED,
        hostInput: "",
        treeHost: null,
        connectedHost: null,
        conversationId: null,
        conversationPath: "",
        tree: [],
        lastError: "",
      },
      { preserveHost: false },
    );
    return;
  }

  activeTabId = tabs[0].id;
  await refreshState({ preserveHost: false });
  refreshTimer = setInterval(() => {
    if (!pendingAction) {
      void refreshState({ preserveHost: true, silent: true });
    }
  }, 3_000);
}

function cacheElements() {
  elements.connectForm = document.getElementById("connect-form");
  elements.connectButton = document.getElementById("connect-button");
  elements.disconnectButton = document.getElementById("disconnect-button");
  elements.hostInput = document.getElementById("host-input");
  elements.statusChip = document.getElementById("status-chip");
  elements.statusCopy = document.getElementById("status-copy");
  elements.channelCopy = document.getElementById("channel-copy");
  elements.errorCopy = document.getElementById("error-copy");
  elements.treeRoot = document.getElementById("tree-root");
}

async function refreshState(options = {}) {
  if (activeTabId === null) {
    return;
  }
  try {
    const state = await extensionApi.runtime.sendMessage({
      type: "workspace.getPopupState",
      tabId: activeTabId,
    });
    renderState(state, { preserveHost: options.preserveHost !== false });
  } catch (error) {
    if (!options.silent) {
      transientError = errorMessage(error);
      renderState(
        latestState || {
          status: STATUS.DISCONNECTED,
          hostInput: "",
          treeHost: null,
          connectedHost: null,
          conversationId: null,
          conversationPath: "",
          tree: [],
          lastError: "",
        },
        { preserveHost: true },
      );
    }
  }
}

async function handleLoadTree() {
  if (activeTabId === null) {
    return;
  }
  setBusy(true, "Connecting...");
  transientError = "";
  try {
    const state = await extensionApi.runtime.sendMessage({
      type: "workspace.loadTree",
      tabId: activeTabId,
      host: elements.hostInput.value,
    });
    renderState(state, { preserveHost: false });
  } catch (error) {
    transientError = errorMessage(error);
    await refreshState({ preserveHost: true, silent: true });
    renderState(latestState || buildEmptyState(), { preserveHost: true });
  } finally {
    setBusy(false);
  }
}

async function handleDisconnect() {
  if (activeTabId === null) {
    return;
  }
  setBusy(true, "Disconnecting...");
  transientError = "";
  try {
    const state = await extensionApi.runtime.sendMessage({
      type: "workspace.disconnectTab",
      tabId: activeTabId,
    });
    renderState(state, { preserveHost: true });
  } catch (error) {
    transientError = errorMessage(error);
    await refreshState({ preserveHost: true, silent: true });
    renderState(latestState || buildEmptyState(), { preserveHost: true });
  } finally {
    setBusy(false);
  }
}

async function handleConnectConversation(node) {
  if (activeTabId === null) {
    return;
  }
  const host = latestState?.treeHost || latestState?.connectedHost || elements.hostInput.value;
  setBusy(true, "Attaching...");
  transientError = "";
  try {
    const state = await extensionApi.runtime.sendMessage({
      type: "workspace.connectTab",
      tabId: activeTabId,
      host,
      conversationId: node.conversationId,
      conversationPath: node.path,
      conversationTitle: node.title,
    });
    renderState(state, { preserveHost: false });
  } catch (error) {
    transientError = errorMessage(error);
    await refreshState({ preserveHost: true, silent: true });
    renderState(latestState || buildEmptyState(), { preserveHost: true });
  } finally {
    setBusy(false);
  }
}

function renderState(state, options = {}) {
  latestState = state;
  const preserveHost = options.preserveHost !== false;
  if (!preserveHost || document.activeElement !== elements.hostInput) {
    elements.hostInput.value = state.hostInput || "";
  }

  elements.statusChip.textContent = STATUS_LABELS[state.status] || STATUS_LABELS[STATUS.DISCONNECTED];
  elements.statusChip.className = `status-chip status-${state.status || STATUS.DISCONNECTED}`;
  elements.statusCopy.textContent = buildStatusCopy(state);
  elements.channelCopy.textContent = buildChannelCopy(state);

  const combinedError = transientError || state.lastError || "";
  if (combinedError) {
    elements.errorCopy.hidden = false;
    elements.errorCopy.textContent = combinedError;
  } else {
    elements.errorCopy.hidden = true;
    elements.errorCopy.textContent = "";
  }

  elements.connectButton.textContent = pendingAction ? elements.connectButton.textContent : state.tree?.length ? "Refresh" : "Connect";
  elements.disconnectButton.disabled = pendingAction || state.status !== STATUS.CONNECTED;
  renderTree(state.tree || []);
}

function renderTree(tree) {
  elements.treeRoot.textContent = "";
  if (!Array.isArray(tree) || tree.length === 0) {
    const empty = document.createElement("p");
    empty.className = "tree-empty";
    empty.textContent = "Load channels from a backend host to pick a conversation.";
    elements.treeRoot.appendChild(empty);
    return;
  }

  for (const node of tree) {
    elements.treeRoot.appendChild(renderTreeNode(node));
  }
}

function renderTreeNode(node) {
  if (node.nodeType === "conversation") {
    const button = document.createElement("button");
    const isSelected = latestState?.status === STATUS.CONNECTED && latestState.conversationId === node.conversationId;
    button.type = "button";
    button.className = `tree-leaf${isSelected ? " selected" : ""}`;
    button.disabled = pendingAction;
    if (isSelected) {
      button.setAttribute("aria-current", "true");
    }

    const title = document.createElement("span");
    title.className = "leaf-title";
    title.textContent = node.title;
    button.appendChild(title);

    const path = document.createElement("span");
    path.className = "leaf-path";
    path.textContent = node.path;
    button.appendChild(path);

    button.addEventListener("click", () => {
      void handleConnectConversation(node);
    });
    return button;
  }

  const wrapper = document.createElement("div");
  wrapper.className = "tree-branch";

  const details = document.createElement("details");
  details.open = true;

  const summary = document.createElement("summary");
  summary.textContent = node.title;
  details.appendChild(summary);

  const children = document.createElement("div");
  children.className = "tree-children";
  for (const child of node.children || []) {
    children.appendChild(renderTreeNode(child));
  }
  details.appendChild(children);
  wrapper.appendChild(details);
  return wrapper;
}

function buildStatusCopy(state) {
  if (state.status === STATUS.CONNECTED && state.connectedHost) {
    return `Connected to ${state.connectedHost}.`;
  }
  if (state.status === STATUS.CONNECTING) {
    return `Connecting to ${state.hostInput || "the backend"}...`;
  }
  if (state.treeHost) {
    return `Channels loaded from ${state.treeHost}.`;
  }
  return "Disconnected.";
}

function buildChannelCopy(state) {
  if (state.status === STATUS.CONNECTED && state.conversationPath) {
    return `This tab is attached to ${state.conversationPath}.`;
  }
  return "This tab is not attached to a conversation.";
}

function setBusy(isBusy, buttonLabel) {
  pendingAction = Boolean(isBusy);
  elements.connectButton.disabled = pendingAction;
  elements.disconnectButton.disabled = pendingAction || latestState?.status !== STATUS.CONNECTED;
  if (pendingAction && buttonLabel) {
    elements.connectButton.textContent = buttonLabel;
  } else if (latestState) {
    elements.connectButton.textContent = latestState.tree?.length ? "Refresh" : "Connect";
  }
  renderTree(latestState?.tree || []);
}

function errorMessage(error) {
  if (error instanceof Error) {
    return error.message;
  }
  return String(error || "Unknown error");
}

function buildEmptyState() {
  return {
    status: STATUS.DISCONNECTED,
    hostInput: elements.hostInput?.value || "",
    treeHost: null,
    connectedHost: null,
    conversationId: null,
    conversationPath: "",
    tree: [],
    lastError: "",
  };
}
