(function () {
  "use strict";

  // ── DOM refs ───────────────────────────────────────────────────────────
  const $ = (s) => document.querySelector(s);
  const authOverlay = $("#auth-overlay");
  const authKey = $("#auth-key");
  const authSubmit = $("#auth-submit");
  const statusDot = $("#status-dot");
  const modelSelect = $("#model-select");
  const messages = $("#messages");
  const chatInput = $("#chat-input");
  const sendBtn = $("#send-btn");
  const btnReset = $("#btn-reset");
  const btnChat = $("#btn-chat");
  const btnTerm = $("#btn-term");
  const divider = $("#divider");
  const btnTheme = $("#btn-theme");
  const themePanel = $("#theme-panel");
  const themeClose = $("#theme-close");
  const themeContrast = $("#theme-contrast");
  const themeContrastValue = $("#theme-contrast-value");
  const themeGlow = $("#theme-glow");
  const themeGlowValue = $("#theme-glow-value");
  const themeMotion = $("#theme-motion");
  const themeMotionToggle = $("#theme-motion-toggle");
  const themeReflection = $("#theme-reflection");
  const themeReflectionValue = $("#theme-reflection-value");
  const themeGrain = $("#theme-grain");
  const themeGrainValue = $("#theme-grain-value");
  const THEME_SETTINGS_KEY = "vm-agent-theme-settings-v1";
  const THEME_DEFAULTS = {
    contrast: 62,
    glow: 32,
    motion: 28,
    reflection: 18,
    grain: 24,
    typeWeight: 260,
    cursorGlow: 35,
    motionEnabled: true,
    cursorGlowEnabled: true,
  };
  const themeTypeWeight = $("#theme-type-weight");
  const themeTypeWeightValue = $("#theme-type-weight-value");
  const themeCursorGlow = $("#theme-cursor-glow");
  const themeCursorGlowValue = $("#theme-cursor-glow-value");
  const themeCursorGlowToggle = $("#theme-cursor-glow-toggle");
  const themeReset = $("#theme-reset");
  const mainEl = $("#main");
  const termEl = $("#terminal");
  const sessionList = $("#session-list");
  const btnSessionNew = $("#session-new");
  const btnSettings = $("#btn-settings");
  const btnMemory = $("#btn-memory");
  const memoryPanel = $("#memory-panel");
  const memoryList = $("#memory-list");
  const memoryRefresh = $("#memory-refresh");
  const memoryClearAll = $("#memory-clear-all");

  // ── State ──────────────────────────────────────────────────────────────
  let apiKey = "";
  let chatWs = null;
  let termWs = null;
  let term = null;
  let fitAddon = null;
  let streaming = false;
  let currentTurn = null;
  let reconnectTimer = null;
  let turnCounter = 0;
  let currentSessionId = localStorage.getItem("vm-agent-session-id") || "";

  // ── Init ───────────────────────────────────────────────────────────────
  function init() {
    // Try key from URL hash first, then localStorage
    const hashKey = extractHashKey();
    const storedKey = localStorage.getItem("vm-agent-key");
    apiKey = hashKey || storedKey || "";

    if (apiKey) {
      localStorage.setItem("vm-agent-key", apiKey);
      connect();
    } else {
      showAuth();
    }

    setupUI();
    initTerminal();
    fetchSessions(); // Load the side-bar
  }

  function extractHashKey() {
    const h = window.location.hash;
    if (!h) return "";
    const m = h.match(/key=([^&]+)/);
    if (m) {
      // Clear hash so key isn't visible in URL bar
      history.replaceState(null, "", window.location.pathname);
      return m[1];
    }
    return "";
  }

  // ── Auth ───────────────────────────────────────────────────────────────
  function showAuth() {
    authOverlay.style.display = "flex";
    authKey.value = "";
    authKey.focus();
  }

  function hideAuth() {
    authOverlay.style.display = "none";
  }

  function handleAuthSubmit() {
    const k = authKey.value.trim();
    if (!k) return;
    apiKey = k;
    localStorage.setItem("vm-agent-key", apiKey);
    hideAuth();
    connect();
  }

  function handleAuthError() {
    apiKey = "";
    localStorage.removeItem("vm-agent-key");
    if (chatWs) { try { chatWs.close(); } catch (_) {} chatWs = null; }
    if (termWs) { try { termWs.close(); } catch (_) {} termWs = null; }
    setStatus("off");
    showAuth();
  }

  authSubmit.addEventListener("click", handleAuthSubmit);
  authKey.addEventListener("keydown", (e) => {
    if (e.key === "Enter") handleAuthSubmit();
  });

  // ── Connection ─────────────────────────────────────────────────────────
  function wsUrl(path) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let url = `${proto}//${location.host}${path}?key=${encodeURIComponent(apiKey)}`;
    if (currentSessionId) {
      url += `&session_id=${encodeURIComponent(currentSessionId)}`;
    }
    return url;
  }

  function httpUrl(path) {
    return `${location.origin}${path}?key=${encodeURIComponent(apiKey)}`;
  }

  function connect() {
    connectChat();
    connectTerminal();
    fetchModels();
  }

  function disconnectChat() {
    if (!chatWs) return;
    const ws = chatWs;
    chatWs = null;
    try {
      ws.onclose = null;
      ws.close();
    } catch (_) {}
  }

  function reconnectChat() {
    disconnectChat();
    connectChat();
  }

  // ── Chat WebSocket ─────────────────────────────────────────────────────
  function connectChat() {
    if (chatWs && chatWs.readyState <= 1) return;

    chatWs = new WebSocket(wsUrl("/ws"));

    chatWs.onopen = () => {
      setStatus("on");
      clearReconnect();
    };

    chatWs.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }

      switch (msg.type) {
        case "auth_error":
          handleAuthError();
          break;
        case "start":
          streaming = true;
          sendBtn.disabled = true;
          setStatus("busy");
          if (currentTurn) {
            currentTurn = null;
          }
          break;
        case "assistant.reasoning_delta":
          if (currentTurn && msg.text) {
            streamThought(currentTurn, msg.text);
          }
          break;
        case "chunk":
          if (currentTurn && currentTurn.agentEl && msg.text) {
            appendChunk(currentTurn, msg.text);
          }
          break;
        case "event":
          if (msg.event === "assistant.reasoning_delta") {
            if (currentTurn && msg.delta) {
              streamThought(currentTurn, msg.delta);
            }
          }
          break;
        case "done":
          streaming = false;
          sendBtn.disabled = false;
          if (currentTurn && currentTurn.agentEl) {
            renderMarkdown(currentTurn.agentEl);
          }
          collapseThoughts(currentTurn);
          currentTurn = null;
          setStatus("on");
          break;
        case "error":
          appendError(msg.text || "Unknown error");
          streaming = false;
          sendBtn.disabled = false;
          setStatus("on");
          break;
        case "reset_ok":
          appendMsg("agent", "_Conversation reset._");
          if (currentTurn && currentTurn.agentEl) renderMarkdown(currentTurn.agentEl);
          break;
        case "pong":
          break;
      }
    };

    chatWs.onclose = (ev) => {
      setStatus("off");
      if (ev.code === 4401) {
        handleAuthError();
        return;
      }
      scheduleReconnect();
    };

    chatWs.onerror = () => {};
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (apiKey) connect();
    }, 3000);
  }

  function clearReconnect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  // ── Send message ──────────────────────────────────────────────────────
  function sendMessage() {
    const text = chatInput.value.trim();
    if (!text || streaming) return;
    if (!chatWs || chatWs.readyState !== 1) return;

    currentTurn = createTurnCard(text);
    messages.appendChild(currentTurn.root);
    messages.scrollTop = messages.scrollHeight;

    chatWs.send(JSON.stringify({
      type: "chat",
      session_id: currentSessionId || undefined,
      text: text,
      model: modelSelect.value || undefined,
    }));
    chatInput.value = "";
    autoResize();
  }

  // ── Messages ──────────────────────────────────────────────────────────
  function appendMsg(role, text) {
    const div = document.createElement("div");
    div.className = `msg msg-${role}`;
    div.textContent = text;
    messages.appendChild(div);
    messages.scrollTop = messages.scrollHeight;
    return div;
  }

  function createTurnCard(userText) {
    const turn = ++turnCounter;
    const root = document.createElement("article");
    root.className = "turn-card";

    const userSection = document.createElement("section");
    userSection.className = "turn-section";

    const userHeader = document.createElement("div");
    userHeader.className = "turn-section-header";
    const userRole = document.createElement("div");
    userRole.className = "turn-role turn-role-user";
    userRole.textContent = "You";
    const userMeta = document.createElement("div");
    userMeta.className = "turn-section-meta";
    const userTime = document.createElement("span");
    userTime.className = "turn-time";
    userTime.textContent = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    userMeta.appendChild(userTime);
    userHeader.appendChild(userRole);
    userHeader.appendChild(userMeta);

    const userMsg = document.createElement("div");
    userMsg.className = "msg msg-user";
    userMsg.textContent = userText;

    userSection.appendChild(userHeader);
    userSection.appendChild(userMsg);

    const agentSection = document.createElement("section");
    agentSection.className = "turn-section";

    const agentHeader = document.createElement("div");
    agentHeader.className = "turn-section-header";

    const agentIdentity = document.createElement("div");
    agentIdentity.className = "turn-agent-identity";

    const agentRole = document.createElement("div");
    agentRole.className = "turn-role turn-role-agent";
    agentRole.textContent = "VM Agent";

    const thoughtToggle = document.createElement("button");
    thoughtToggle.type = "button";
    thoughtToggle.className = "turn-thought-toggle is-hidden";
    thoughtToggle.innerHTML = '<span class="turn-thought-toggle-label">Thoughts</span><span class="turn-thought-toggle-caret">▾</span>';
    thoughtToggle.setAttribute("aria-expanded", "false");

    const agentMeta = document.createElement("div");
    agentMeta.className = "turn-section-meta";

    const modelEl = document.createElement("span");
    modelEl.className = "turn-model";
    modelEl.textContent = modelSelect.value || "Default";

    const stateEl = document.createElement("span");
    stateEl.className = "turn-state turn-state-waiting";
    stateEl.textContent = "Waiting";

    agentIdentity.appendChild(agentRole);
    agentIdentity.appendChild(thoughtToggle);
    agentMeta.appendChild(modelEl);
    agentMeta.appendChild(stateEl);
    agentHeader.appendChild(agentIdentity);
    agentHeader.appendChild(agentMeta);

    const thoughtsWrap = document.createElement("div");
    thoughtsWrap.className = "agent-thoughts is-hidden";
    const thoughtsBody = document.createElement("div");
    thoughtsBody.className = "agent-thoughts-body";
    thoughtsWrap.appendChild(thoughtsBody);

    const agentMsg = document.createElement("div");
    agentMsg.className = "msg msg-agent turn-agent-msg is-pending";
    agentMsg.textContent = "";

    thoughtToggle.addEventListener("click", () => {
      if (thoughtToggle.classList.contains("is-hidden")) return;
      const expand = thoughtsWrap.classList.contains("collapsed");
      thoughtsWrap.classList.toggle("collapsed", !expand);
      thoughtToggle.classList.toggle("is-open", expand);
      thoughtToggle.setAttribute("aria-expanded", expand ? "true" : "false");
    });

    agentSection.appendChild(agentHeader);
    agentSection.appendChild(thoughtsWrap);
    agentSection.appendChild(agentMsg);

    root.appendChild(userSection);
    root.appendChild(agentSection);

    return {
      turnId: turn,
      root,
      thoughtWrap: thoughtsWrap,
      thoughtBody: thoughtsBody,
      thoughtToggle,
      agentEl: agentMsg,
      stateEl,
      replyStarted: false,
    };
  }

  function streamThought(turn, text) {
    if (!turn || !turn.thoughtWrap || !turn.thoughtBody || !text) return;
    turn.thoughtWrap.classList.remove("is-hidden", "collapsed");
    turn.thoughtToggle.classList.remove("is-hidden");
    const label = turn.thoughtToggle.querySelector(".turn-thought-toggle-label");
    if (label) label.textContent = "Thoughts (streaming)";
    turn.thoughtBody.textContent += text;
    turn.thoughtToggle.classList.add("is-open");
    turn.thoughtToggle.setAttribute("aria-expanded", "true");
    if (turn.stateEl) {
      turn.stateEl.className = "turn-state turn-state-responding";
      turn.stateEl.textContent = "Thinking";
    }
  }

  function collapseThoughts(turn) {
    if (!turn || !turn.thoughtWrap) return;
    if (!turn.thoughtBody || !turn.thoughtBody.textContent.trim()) {
      turn.thoughtWrap.classList.add("is-hidden");
      turn.thoughtToggle.classList.add("is-hidden");
      return;
    }
    turn.thoughtWrap.classList.add("collapsed");
    turn.thoughtWrap.classList.remove("is-hidden");
    turn.thoughtToggle.classList.remove("is-hidden");
    turn.thoughtToggle.classList.remove("is-open");
    turn.thoughtToggle.setAttribute("aria-expanded", "false");
    const label = turn.thoughtToggle.querySelector(".turn-thought-toggle-label");
    if (label) label.textContent = "Thoughts";
  }

  function appendChunk(turn, text) {
    if (!turn || !turn.agentEl) return;
    if (!turn.replyStarted) {
      collapseThoughts(turn);
      turn.replyStarted = true;
      if (turn.stateEl) {
        turn.stateEl.className = "turn-state turn-state-complete";
        turn.stateEl.textContent = "Responding";
      }
    }
    turn.agentEl.classList.remove("is-pending");
    turn.agentEl.textContent += text;
    messages.scrollTop = messages.scrollHeight;
  }

  function appendError(message) {
    appendMsg("error", message);
  }

  function renderMarkdown(el) {
    try {
      const raw = el.textContent;
      el.innerHTML = marked.parse(raw, { breaks: true });
    } catch (_) {}
  }

  // ── Models ─────────────────────────────────────────────────────────────
  async function fetchModels() {
    try {
      const res = await fetch(httpUrl("/models"));
      if (res.status === 401) { handleAuthError(); return; }
      const data = await res.json();
      modelSelect.innerHTML = "";
      if (data.models && data.models.length) {
        data.models.forEach((m) => {
          const opt = document.createElement("option");
          opt.value = m.id;
          opt.textContent = m.name || m.id;
          modelSelect.appendChild(opt);
        });
        // Default to claude-sonnet-4 if available, else first
        const preferred = ["claude-sonnet-4", "gpt-4o", "gpt-4.1"];
        for (const p of preferred) {
          const found = data.models.find((m) => m.id === p);
          if (found) { modelSelect.value = found.id; break; }
        }
      } else {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = data.error ? `Error: ${data.error}` : "No models available";
        modelSelect.appendChild(opt);
      }
    } catch (e) {
      modelSelect.innerHTML = '<option value="">Offline</option>';
    }
  }
  
  // ── Sessions ───────────────────────────────────────────────────────────
  async function fetchSessions() {
    try {
      const res = await fetch(httpUrl("/chat/sessions"));
      if (res.status === 401) { handleAuthError(); return; }
      const data = await res.json();
      renderSessionList(data.sessions || []);
      
      // If we have a saved session, load it once
      if (currentSessionId && data.sessions && data.sessions.find(s => s.id === currentSessionId)) {
        loadSession(currentSessionId);
      } else if (data.sessions && data.sessions.length > 0) {
        // Otherwise pick the most recent
        switchSession(data.sessions[0].id);
      }
    } catch (e) {
      console.error("Failed to fetch sessions", e);
    }
  }

  function renderSessionList(sessions) {
    sessionList.innerHTML = "";
    sessions.forEach(s => {
      const el = document.createElement("div");
      el.className = "session-item" + (s.id === currentSessionId ? " active" : "");
      el.dataset.id = s.id;
      
      const title = document.createElement("div");
      title.className = "session-item-title";
      title.textContent = s.title || "Untitled Session";
      
      const meta = document.createElement("div");
      meta.className = "session-item-meta";
      meta.textContent = `${s.turnCount || 0} turns • ${new Date(s.updatedAt).toLocaleDateString()}`;
      
      el.appendChild(title);
      el.appendChild(meta);
      el.addEventListener("click", () => switchSession(s.id));
      sessionList.appendChild(el);
    });
  }

  async function createSession() {
    try {
      const res = await fetch(httpUrl("/chat/sessions"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: "New session" })
      });
      const data = await res.json();
      if (data.session) {
        currentSessionId = data.session.id;
        localStorage.setItem("vm-agent-session-id", currentSessionId);
        await fetchSessions();
        messages.innerHTML = "";
        reconnectChat();
      }
    } catch (e) {
      console.error("Failed to create session", e);
    }
  }

  function switchSession(id) {
    if (id === currentSessionId) return;
    currentSessionId = id;
    localStorage.setItem("vm-agent-session-id", id);
    
    // Update UI state
    document.querySelectorAll(".session-item").forEach(el => {
      el.classList.toggle("active", el.dataset.id === id);
    });
    
    messages.innerHTML = ""; // Clear current view
    loadSession(id);
    reconnectChat();
  }

  async function loadSession(id) {
    try {
      const res = await fetch(httpUrl(`/chat/sessions/${id}`));
      const data = await res.json();
      if (data.session && data.session.turns) {
        messages.innerHTML = "";
        data.session.turns.forEach(turn => {
          const card = createTurnCard(turn.userText);
          messages.appendChild(card.root);
          if (turn.agentHtml) {
            card.agentEl.innerHTML = turn.agentHtml;
            card.agentEl.classList.remove("is-pending");
          }
          if (turn.thoughtText) {
            turn.thoughtText.split("\n").forEach(t => streamThought(card, t + "\n"));
          }
          collapseThoughts(card);
        });
        messages.scrollTop = messages.scrollHeight;
      }
    } catch (e) {
      console.error("Failed to load session", e);
    }
  }

  // ── Terminal ───────────────────────────────────────────────────────────
  function initTerminal() {
    term = new Terminal({
      cursorBlink: true,
      fontSize: 14,
      fontFamily: '"Fira Code", "Cascadia Code", "Menlo", monospace',
      theme: {
        background: "#0d1117",
        foreground: "#e6edf3",
        cursor: "#58a6ff",
        selectionBackground: "#264f78",
      },
    });
    fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(termEl);
    fitAddon.fit();

    term.onData((data) => {
      if (termWs && termWs.readyState === 1) {
        termWs.send(JSON.stringify({ type: "input", data: data }));
      }
    });

    window.addEventListener("resize", () => {
      if (fitAddon) {
        fitAddon.fit();
        sendTermResize();
      }
    });
  }

  function connectTerminal() {
    if (termWs && termWs.readyState <= 1) return;

    termWs = new WebSocket(wsUrl("/terminal"));

    termWs.onopen = () => {
      sendTermResize();
    };

    termWs.onmessage = (ev) => {
      // Could be a JSON auth error or raw terminal data
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "auth_error") {
          handleAuthError();
          return;
        }
        // If JSON parsed but not an error, it's still terminal text
        if (typeof msg.data === "string") {
          term.write(msg.data);
        } else if (msg.data !== undefined) {
          term.write(String(msg.data));
        } else if (typeof msg === "string") {
          term.write(msg);
        } else {
          term.write(JSON.stringify(msg));
        }
      } catch (_) {
        // Not JSON — raw terminal output
        if (term) term.write(ev.data);
      }
    };

    termWs.onclose = (ev) => {
      if (ev.code !== 4401) {
        setTimeout(() => {
          if (apiKey) connectTerminal();
        }, 3000);
      }
    };

    termWs.onerror = () => {};
  }

  function sendTermResize() {
    if (term && termWs && termWs.readyState === 1) {
      termWs.send(JSON.stringify({
        type: "resize",
        rows: term.rows,
        cols: term.cols,
      }));
    }
  }

  // ── Status dot ─────────────────────────────────────────────────────────
  function setStatus(s) {
    statusDot.className = "dot dot-" + s;
    statusDot.title = s === "on" ? "Connected" : s === "busy" ? "Thinking…" : "Disconnected";
  }

  // ── UI setup ───────────────────────────────────────────────────────────
  function setupUI() {
    // Send button
    sendBtn.addEventListener("click", sendMessage);
    chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });

    // Auto-resize textarea
    chatInput.addEventListener("input", autoResize);

    // Reset button
    btnReset.addEventListener("click", () => {
      if (chatWs && chatWs.readyState === 1) {
        chatWs.send(JSON.stringify({
          type: "reset",
          session_id: currentSessionId || undefined,
        }));
        messages.innerHTML = "";
      }
    });

    // Mobile tabs
    btnChat.addEventListener("click", () => {
      mainEl.classList.remove("show-term");
      btnChat.classList.add("active");
      btnTerm.classList.remove("active");
    });
    btnTerm.addEventListener("click", () => {
      mainEl.classList.add("show-term");
      btnTerm.classList.add("active");
      btnChat.classList.remove("active");
      setTimeout(() => { if (fitAddon) fitAddon.fit(); }, 50);
    });

    // New session button
    btnSessionNew.addEventListener("click", createSession);

    // Divider drag
    setupDivider();

    // Keepalive ping
    setInterval(() => {
      if (chatWs && chatWs.readyState === 1) {
        chatWs.send(JSON.stringify({ type: "ping" }));
      }
    }, 30000);
  }

  function autoResize() {
    chatInput.style.height = "auto";
    chatInput.style.height = Math.min(chatInput.scrollHeight, 160) + "px";
  }

  // ── Divider drag ──────────────────────────────────────────────────────
  function setupDivider() {
    let dragging = false;

    divider.addEventListener("mousedown", (e) => {
      dragging = true;
      divider.classList.add("dragging");
      e.preventDefault();
    });

    document.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const rect = mainEl.getBoundingClientRect();
      const pct = ((e.clientX - rect.left) / rect.width) * 100;
      const clamped = Math.max(25, Math.min(75, pct));
      const chatPanel = $("#chat-panel");
      const termPanel = $("#term-panel");
      chatPanel.style.flex = `0 0 ${clamped}%`;
      termPanel.style.flex = `0 0 ${100 - clamped}%`;
      if (fitAddon) fitAddon.fit();
    });

    document.addEventListener("mouseup", () => {
      if (dragging) {
        dragging = false;
        divider.classList.remove("dragging");
        if (fitAddon) fitAddon.fit();
        sendTermResize();
      }
    });
  }

  // ── Boot ───────────────────────────────────────────────────────────────
  init();
})();
