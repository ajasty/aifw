(function () {
  const state = {
    bridge: null,
    messageNodes: new Map(),
    minimapTrack: null,
    minimapContent: null,
    minimapViewport: null,
    minimapFrame: 0,
    showToolMessages: false,
  };

  function escapeHtml(text) {
    return text
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function decodeHtmlEntities(text) {
    const textarea = document.createElement("textarea");
    let previous = String(text);
    for (let index = 0; index < 3; index += 1) {
      textarea.innerHTML = previous;
      const current = textarea.value;
      if (current === previous) {
        return current;
      }
      previous = current;
    }
    return previous;
  }

  function nearBottom() {
    const remaining = document.documentElement.scrollHeight -
      window.innerHeight - window.scrollY;
    return remaining < 120;
  }

  function scrollToBottom() {
    window.scrollTo({
      top: document.documentElement.scrollHeight,
      behavior: "smooth",
    });
  }

  function formatRole(role) {
    return (role || "message").replace(/^\w/, (char) => char.toUpperCase());
  }

  function formatTimestamp(timestamp) {
    if (!timestamp) {
      return "";
    }
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) {
      return timestamp;
    }
    return date.toLocaleString();
  }

  function formatMetaLine(message) {
    const timestamp = formatTimestamp(message.updated_at || message.created_at);
    const metaText = (message.meta_text || "").trim();
    if (timestamp && metaText) {
      return `${timestamp} · ${metaText}`;
    }
    return timestamp || metaText || "";
  }

  function clamp(value, min, max) {
    return Math.min(Math.max(value, min), max);
  }

  function ensureMinimapElements() {
    if (!state.minimapTrack) {
      state.minimapTrack = document.getElementById("chat-minimap-track");
      state.minimapContent = document.getElementById("chat-minimap-content");
      state.minimapViewport = document.getElementById("chat-minimap-viewport");
      if (state.minimapTrack && !state.minimapTrack.dataset.bound) {
        state.minimapTrack.addEventListener("click", onMinimapClick);
        state.minimapTrack.dataset.bound = "true";
      }
    }
  }

  function scheduleMinimapUpdate() {
    if (state.minimapFrame) {
      return;
    }
    state.minimapFrame = window.requestAnimationFrame(() => {
      state.minimapFrame = 0;
      updateMinimap();
    });
  }

  function minimapClassForArticle(article) {
    if (!article) {
      return "other";
    }
    if (article.classList.contains("error")) {
      return "error";
    }
    if (article.classList.contains("user")) {
      return "user";
    }
    if (article.classList.contains("assistant")) {
      return "assistant";
    }
    return "other";
  }

  function onMinimapClick(event) {
    ensureMinimapElements();
    if (!state.minimapTrack) {
      return;
    }
    const rect = state.minimapTrack.getBoundingClientRect();
    const ratio = clamp((event.clientY - rect.top) / rect.height, 0, 1);
    const docHeight = Math.max(
      document.documentElement.scrollHeight,
      document.body.scrollHeight,
    );
    const maxScroll = Math.max(0, docHeight - window.innerHeight);
    window.scrollTo({ top: ratio * maxScroll, behavior: "smooth" });
  }

  function updateMinimap() {
    ensureMinimapElements();
    if (
      !state.minimapTrack || !state.minimapContent || !state.minimapViewport
    ) {
      return;
    }

    const messages = Array.from(state.messageNodes.values()).filter((article) =>
      article.offsetParent !== null
    );
    const docHeight = Math.max(
      document.documentElement.scrollHeight,
      document.body.scrollHeight,
      document.documentElement.clientHeight,
    );
    const viewHeight = window.innerHeight;
    const contentHeight = state.minimapContent.clientHeight;
    const trackHeight = state.minimapTrack.clientHeight;

    state.minimapContent.innerHTML = "";

    messages.forEach((article) => {
      const rect = article.getBoundingClientRect();
      const top = rect.top + window.scrollY;
      const height = rect.height;
      const block = document.createElement("div");
      block.className = `minimap-block ${minimapClassForArticle(article)}`;
      const blockTop = clamp(
        (top / docHeight) * contentHeight,
        0,
        Math.max(0, contentHeight - 3),
      );
      const blockHeight = clamp(
        (height / docHeight) * contentHeight,
        3,
        Math.max(3, contentHeight - blockTop),
      );
      block.style.top = `${blockTop}px`;
      block.style.height = `${blockHeight}px`;
      state.minimapContent.appendChild(block);
    });

    const rawViewportHeight = (viewHeight / docHeight) *
      Math.max(0, trackHeight - 4);
    const viewportHeight = Math.min(
      Math.max(24, rawViewportHeight),
      Math.max(24, trackHeight - 4),
    );
    const maxScroll = Math.max(0, docHeight - viewHeight);
    const availableTrack = Math.max(0, trackHeight - 4 - viewportHeight);
    const viewportTop = maxScroll > 0
      ? 2 + (window.scrollY / maxScroll) * availableTrack
      : 2;
    state.minimapViewport.style.top = `${viewportTop}px`;
    state.minimapViewport.style.height = `${viewportHeight}px`;
    state.minimapTrack.style.opacity = messages.length ? "1" : "0.45";
  }

  function ensureMessageElement(message) {
    const transcript = document.getElementById("transcript");
    let article = state.messageNodes.get(message.id);
    if (article) {
      return article;
    }

    article = document.createElement("article");
    article.className = "message";
    article.dataset.messageId = String(message.id);

    const header = document.createElement("header");
    header.className = "message-header";

    const role = document.createElement("div");
    role.className = "message-role";
    header.appendChild(role);

    const meta = document.createElement("div");
    meta.className = "message-meta";
    const status = document.createElement("span");
    status.className = "message-status";
    const timestamp = document.createElement("span");
    timestamp.className = "message-timestamp";
    meta.appendChild(status);
    meta.appendChild(timestamp);

    const copyButton = document.createElement("button");
    copyButton.className = "copy-message-button";
    copyButton.type = "button";
    copyButton.textContent = "Copy";
    copyButton.title = "Copy response text";
    copyButton.setAttribute("aria-label", "Copy response text");
    copyButton.hidden = true;
    copyButton.addEventListener("click", (event) => {
      event.stopPropagation();
      const text = copyButton.dataset.copyText || "";
      if (!text) {
        return;
      }
      copyPlainText(text)
        .then(() => showTemporaryButtonLabel(copyButton, "Copied"))
        .catch(() => showTemporaryButtonLabel(copyButton, "Failed"));
    });
    meta.appendChild(copyButton);
    header.appendChild(meta);

    const body = document.createElement("div");
    body.className = "message-body";

    article.appendChild(header);
    article.appendChild(body);
    transcript.appendChild(article);
    state.messageNodes.set(message.id, article);
    return article;
  }

  function stash(html, className, values) {
    let working = html;
    values.forEach(([pattern, tokenClass]) => {
      working = working.replace(pattern, (match) => {
        const index =
          state._tokens.push(`<span class="${tokenClass}">${match}</span>`) - 1;
        return `@@TOKEN${index}@@`;
      });
    });
    return working;
  }

  function simpleHighlight(text, language) {
    const lang = (language || "").toLowerCase();
    let html = escapeHtml(text);
    state._tokens = [];

    if (lang === "python" || lang === "py") {
      html = stash(html, "python", [
        [/(#[^\n]*)/g, "tok-comment"],
        [/(&quot;.*?&quot;|&#39;.*?&#39;)/g, "tok-string"],
        [/\b(\d+(?:\.\d+)?)\b/g, "tok-number"],
      ]);
      html = html.replace(
        /\b(def|class|return|if|elif|else|try|except|raise|for|while|with|import|from|as|pass|yield|async|await|None|True|False)\b/g,
        '<span class="tok-keyword">$1</span>',
      );
    } else if (
      lang === "json" || lang === "javascript" || lang === "js" ||
      lang === "typescript" || lang === "ts"
    ) {
      html = stash(html, "js", [
        [/(&quot;.*?&quot;)/g, "tok-string"],
        [/\b(\d+(?:\.\d+)?)\b/g, "tok-number"],
      ]);
      html = html.replace(
        /\b(const|let|var|function|return|if|else|true|false|null|undefined)\b/g,
        '<span class="tok-keyword">$1</span>',
      );
    } else if (lang === "bash" || lang === "sh" || lang === "shell") {
      html = stash(html, "bash", [
        [/(#[^\n]*)/g, "tok-comment"],
        [/(&quot;.*?&quot;|&#39;.*?&#39;)/g, "tok-string"],
      ]);
      html = html.replace(
        /\b(if|then|else|fi|for|do|done|case|esac|export|function)\b/g,
        '<span class="tok-keyword">$1</span>',
      );
      html = html.replace(
        /\b(cat|grep|rg|sed|awk|curl|python3|git|npm|pip|make)\b/g,
        '<span class="tok-builtin">$1</span>',
      );
    } else {
      html = stash(html, "generic", [[/\b(\d+(?:\.\d+)?)\b/g, "tok-number"]]);
    }

    state._tokens.forEach((token, index) => {
      html = html.replace(`@@TOKEN${index}@@`, token);
    });
    delete state._tokens;
    return html;
  }

  function decorateCodeBlocks(container) {
    container.querySelectorAll(".code-block").forEach((block) => {
      const button = block.querySelector(".copy-code-button");
      const code = block.querySelector("code");
      const pre = block.querySelector("pre");
      const language = (block.dataset.language || pre?.dataset.language || "")
        .toLowerCase();

      if (code && !code.dataset.highlighted) {
        code.innerHTML = simpleHighlight(
          decodeHtmlEntities(code.textContent || ""),
          language,
        );
        code.dataset.highlighted = "true";
      }

      if (button && !button.dataset.bound) {
        button.addEventListener("click", () => {
          const text = code ? decodeHtmlEntities(code.textContent || "") : "";
          if (state.bridge && typeof state.bridge.copyCode === "function") {
            state.bridge.copyCode(text);
          } else if (navigator.clipboard) {
            navigator.clipboard.writeText(text);
          }
          const original = button.textContent;
          button.textContent = "Copied";
          setTimeout(() => {
            button.textContent = original;
          }, 1200);
        });
        button.dataset.bound = "true";
      }
    });
  }

  function isResponseMessage(message) {
    const visualRole = String(message.visual_role || message.visualRole || "")
      .trim()
      .toLowerCase();
    const role = String(message.role || "").trim().toLowerCase();
    return visualRole === "assistant" || role === "assistant" ||
      role === "agent";
  }

  function messageCopyText(message) {
    if (typeof message.copy_text === "string") {
      return message.copy_text;
    }
    if (typeof message.copyText === "string") {
      return message.copyText;
    }
    return "";
  }

  function copyPlainText(text) {
    try {
      if (state.bridge && typeof state.bridge.copyText === "function") {
        state.bridge.copyText(text);
        return Promise.resolve();
      }
      if (
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === "function"
      ) {
        return navigator.clipboard.writeText(text).catch(() => {
          fallbackCopyPlainText(text);
        });
      }
      fallbackCopyPlainText(text);
      return Promise.resolve();
    } catch (error) {
      return Promise.reject(error);
    }
  }

  function fallbackCopyPlainText(text) {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand("copy");
    document.body.removeChild(textarea);
  }

  function showTemporaryButtonLabel(button, label) {
    const original = button.dataset.originalLabel || button.textContent || "Copy";
    button.dataset.originalLabel = original;
    button.textContent = label;
    setTimeout(() => {
      button.textContent = original;
    }, 1200);
  }

  function isDirectMediaUrl(source) {
    try {
      const url = new URL(source, window.location.href);
      return /^https?:$/i.test(url.protocol) &&
        /\.(?:gif|jpe?g|png|webp|avif)$/i.test(url.pathname);
    } catch (_error) {
      return false;
    }
  }

  function decorateImages(container) {
    container.querySelectorAll("img").forEach((image) => {
      if (image.dataset.imageDebugBound === "true") {
        return;
      }
      const originalSrc = image.getAttribute("src") || "";
      const shell = document.createElement("span");
      shell.className = "message-image-shell image-loading";
      const placeholder = document.createElement("span");
      placeholder.className = "message-image-placeholder";
      placeholder.textContent = `Loading image: ${originalSrc}`;
      image.parentNode.insertBefore(shell, image);
      shell.appendChild(image);
      shell.appendChild(placeholder);

      const setPlaceholder = (message, url) => {
        placeholder.textContent = "";
        placeholder.appendChild(document.createTextNode(message));
        if (url) {
          const link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noreferrer";
          link.textContent = "Open URL";
          placeholder.appendChild(document.createTextNode(" "));
          placeholder.appendChild(link);
        }
      };
      const markLoaded = () => {
        shell.classList.remove("image-loading", "image-error");
        shell.classList.add("image-loaded");
        placeholder.textContent = "Image loaded";
        scheduleMinimapUpdate();
      };
      const markError = (message) => {
        shell.classList.remove("image-loading", "image-loaded");
        shell.classList.add("image-error");
        const url = image.currentSrc || image.src || originalSrc;
        setPlaceholder(message || `Image could not be displayed inline: ${url}`, url);
        scheduleMinimapUpdate();
      };
      image.addEventListener("load", markLoaded);
      image.addEventListener("error", () => markError());
      image.addEventListener("click", () => {
        if (!shell.classList.contains("image-loaded")) {
          return;
        }
        shell.classList.toggle("image-expanded");
        const expanded = shell.classList.contains("image-expanded");
        image.title = expanded
          ? "Click to collapse image"
          : "Click to expand image";
        image.setAttribute("aria-expanded", expanded ? "true" : "false");
        scheduleMinimapUpdate();
      });
      image.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") {
          return;
        }
        event.preventDefault();
        image.click();
      });
      image.dataset.imageDebugBound = "true";
      image.tabIndex = 0;
      image.setAttribute("role", "button");
      image.setAttribute("aria-label", "Expand image");
      image.setAttribute("aria-expanded", "false");
      image.title = "Click to expand image";
      if (!isDirectMediaUrl(originalSrc)) {
        markError(`Image URL is not direct media: ${originalSrc}`);
        return;
      }
      setTimeout(() => {
        if (!image.dataset.imageDebugBound || shell.classList.contains("image-loaded") || shell.classList.contains("image-error")) {
          return;
        }
        if (!image.complete) {
          return;
        }
        if (image.naturalWidth > 0 || image.naturalHeight > 0) {
          markLoaded();
        } else {
          markError();
        }
      }, 250);
    });
  }

  function applyMessage(message) {
    const stickToBottom = nearBottom();
    const article = ensureMessageElement(message);
    const visualRole = message.visual_role || message.role || "";
    article.className = `message ${visualRole} ${message.status || ""}`.trim();
    if ((message.role || "") === "tool") {
      article.classList.add("tool-message");
      article.classList.toggle("tool-hidden", !state.showToolMessages);
    }

    const role = article.querySelector(".message-role");
    const status = article.querySelector(".message-status");
    const timestamp = article.querySelector(".message-timestamp");
    const copyButton = article.querySelector(".copy-message-button");
    const body = article.querySelector(".message-body");
    const copyText = messageCopyText(message);
    const canCopy = isResponseMessage(message) && copyText.trim().length > 0;

    role.textContent = (message.display_role || "").trim() ||
      formatRole(message.role);
    status.textContent = message.status || "complete";
    timestamp.textContent = formatMetaLine(message);
    copyButton.hidden = !canCopy;
    copyButton.disabled = !canCopy;
    copyButton.dataset.copyText = canCopy ? copyText : "";
    body.innerHTML = message.html || "";
    decodeVisibleTextEntities(body);
    decorateImages(body);
    decorateCodeBlocks(body);
    scheduleMinimapUpdate();

    if (stickToBottom) {
      scrollToBottom();
    }
  }

  function decodeVisibleTextEntities(container) {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    while (walker.nextNode()) {
      textNodes.push(walker.currentNode);
    }
    textNodes.forEach((node) => {
      node.nodeValue = decodeHtmlEntities(node.nodeValue || "");
    });
  }

  function markMessage(messageId, status) {
    const article = state.messageNodes.get(Number(messageId));
    if (!article) {
      return;
    }
    article.classList.remove("complete", "streaming", "error");
    article.classList.add(status);
    const statusNode = article.querySelector(".message-status");
    if (statusNode) {
      statusNode.textContent = status;
    }
    scheduleMinimapUpdate();
  }

  function setTheme(theme) {
    document.body.dataset.theme = theme === "light" ? "light" : "dark";
  }

  function setToolMessagesVisible(visible) {
    state.showToolMessages = Boolean(visible);
    state.messageNodes.forEach((article) => {
      if (
        article.classList.contains("tool") ||
        article.classList.contains("tool-message")
      ) {
        article.classList.toggle("tool-hidden", !state.showToolMessages);
      }
    });
    scheduleMinimapUpdate();
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link) {
      return;
    }
    event.preventDefault();
    const url = link.getAttribute("href");
    if (
      state.bridge && typeof state.bridge.openExternalLink === "function" && url
    ) {
      state.bridge.openExternalLink(url);
    } else if (url) {
      window.open(url, "_blank");
    }
  });

  window.chatTranscript = {
    setTheme,
    setToolMessagesVisible,
    setInitialTranscript(messages) {
      const transcript = document.getElementById("transcript");
      transcript.innerHTML = "";
      state.messageNodes.clear();
      (messages || []).forEach((message) => applyMessage(message));
      scrollToBottom();
    },
    appendMessage(message) {
      applyMessage(message);
    },
    updateMessage(messageId, message) {
      applyMessage({ ...(message || {}), id: Number(messageId) });
    },
    markMessage,
  };

  window.addEventListener("scroll", scheduleMinimapUpdate, { passive: true });
  window.addEventListener("resize", scheduleMinimapUpdate);

  window.addEventListener("DOMContentLoaded", () => {
    ensureMinimapElements();
    scheduleMinimapUpdate();
    if (!window.qt || !window.qt.webChannelTransport) {
      return;
    }
    new QWebChannel(window.qt.webChannelTransport, (channel) => {
      state.bridge = channel.objects.bridge;
      if (state.bridge && typeof state.bridge.pageReady === "function") {
        state.bridge.pageReady();
      }
    });
  });
})();
