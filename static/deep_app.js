(function () {
  'use strict';

  const $ = (selector) => document.querySelector(selector);
  const authOverlay = $('#auth-overlay');
  const authKey = $('#auth-key');
  const authSubmit = $('#auth-submit');
  const statusPill = $('#status-pill');
  const modelSelect = $('#model-select');
  const sessionList = $('#session-list');
  const btnSessionNew = $('#session-new');
  const btnReset = $('#btn-reset');
  const messages = $('#messages');
  const chatInput = $('#chat-input');
  const sendBtn = $('#send-btn');
  const autoScrollToggle = $('#auto-scroll-toggle');
  const statusBarText = $('#status-bar-text');

  function updateScrollState() {
    if (autoScrollToggle.checked) {
      messages.classList.add('hide-scroll');
      messages.scrollTop = messages.scrollHeight;
    } else {
      messages.classList.remove('hide-scroll');
    }
  }

  let apiKey = localStorage.getItem('vm-agent-deep-key') || localStorage.getItem('vm-agent-key') || '';
  let currentSessionId = localStorage.getItem('vm-agent-deep-session-id') || '';
  let deepWs = null;
  let streaming = false;
  let currentTurn = null;

  function httpUrl(path) {
    return `${location.origin}${path}?key=${encodeURIComponent(apiKey)}`;
  }

  function wsUrl(path) {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const qs = currentSessionId ? `?key=${encodeURIComponent(apiKey)}&session_id=${encodeURIComponent(currentSessionId)}` : `?key=${encodeURIComponent(apiKey)}`;
    return `${proto}//${location.host}${path}${qs}`;
  }

  function setStatus(mode, text) {
    statusPill.className = `status-pill is-${mode}`;
    statusPill.textContent = text;
  }

  function showAuth() {
    authOverlay.style.display = 'flex';
    authKey.focus();
  }

  function hideAuth() {
    authOverlay.style.display = 'none';
  }

  function connect() {
    if (!apiKey) {
      showAuth();
      return;
    }
    hideAuth();
    connectWs();
    fetchModels();
    fetchSessions();
  }

  function disconnectWs() {
    if (!deepWs) return;
    const ws = deepWs;
    deepWs = null;
    try {
      ws.onclose = null;
      ws.close();
    } catch (_) {}
  }

  function connectWs() {
    disconnectWs();
    deepWs = new WebSocket(wsUrl('/deep/ws'));
    deepWs.onopen = () => setStatus('on', 'Online');
    deepWs.onclose = () => setStatus('off', 'Offline');
    deepWs.onmessage = (event) => {
      let msg;
      try { msg = JSON.parse(event.data); } catch (_) { return; }
      if (msg.type === 'auth_error') {
        localStorage.removeItem('vm-agent-deep-key');
        apiKey = '';
        showAuth();
        return;
      }
      if (msg.type === 'start') {
        streaming = true;
        setStatus('busy', 'Thinking');
        statusBarText.textContent = 'Thinking...';
        sendBtn.disabled = true;
        return;
      }
      if (msg.type === 'chunk' && currentTurn) {
        currentTurn.agentEl.textContent += msg.text || '';
        currentTurn.agentEl.innerHTML = marked.parse(currentTurn.agentEl.textContent, { breaks: true });
        if (autoScrollToggle.checked) {
          messages.scrollTop = messages.scrollHeight;
        }
        return;
      }
      if (msg.type === 'deep_memory' && currentTurn && Array.isArray(msg.items)) {
        renderMemoryStrip(currentTurn.memoryEl, msg.items);
        return;
      }
      if (msg.type === 'done') {
        streaming = false;
        setStatus('on', 'Online');
        statusBarText.textContent = 'Ready';
        sendBtn.disabled = false;
        currentTurn = null;
        fetchSessions();
        return;
      }
      if (msg.type === 'error') {
        appendSystemMessage(msg.text || 'Unknown error');
        streaming = false;
        setStatus('off', 'Error');
        sendBtn.disabled = false;
        return;
      }
      if (msg.type === 'reset_ok') {
        messages.innerHTML = '';
      }
    };
  }

  async function fetchModels() {
    const res = await fetch(httpUrl('/deep/models'));
    const data = await res.json();
    modelSelect.innerHTML = '';
    (data.models || []).forEach((model) => {
      const opt = document.createElement('option');
      opt.value = model.id;
      opt.textContent = model.name || model.id;
      modelSelect.appendChild(opt);
    });
  }

  async function fetchSessions() {
    const res = await fetch(httpUrl('/deep/chat/sessions'));
    const data = await res.json();
    renderSessionList(data.sessions || []);
    const sessions = data.sessions || [];
    if (currentSessionId && sessions.some((item) => item.id === currentSessionId)) {
      await loadSession(currentSessionId);
      return;
    }
    if (!currentSessionId && sessions.length) {
      currentSessionId = sessions[0].id;
      localStorage.setItem('vm-agent-deep-session-id', currentSessionId);
      await loadSession(currentSessionId);
      connectWs();
    }
  }

  function renderSessionList(items) {
    sessionList.innerHTML = '';
    items.forEach((item) => {
      const el = document.createElement('button');
      el.type = 'button';
      el.className = 'session-item' + (item.id === currentSessionId ? ' is-active' : '');
      el.innerHTML = `<div class="session-title">${escapeHtml(item.title || 'New deep session')}</div><div class="session-meta">${item.turnCount || 0} turns</div>`;
      el.addEventListener('click', async () => {
        currentSessionId = item.id;
        localStorage.setItem('vm-agent-deep-session-id', currentSessionId);
        await loadSession(currentSessionId);
        connectWs();
        renderSessionList(items);
      });
      sessionList.appendChild(el);
    });
  }

  async function createSession() {
    const res = await fetch(httpUrl('/deep/chat/sessions'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: 'New deep session' }),
    });
    const data = await res.json();
    currentSessionId = data.session.id;
    localStorage.setItem('vm-agent-deep-session-id', currentSessionId);
    messages.innerHTML = '';
    await fetchSessions();
    connectWs();
  }

  async function loadSession(sessionId) {
    const res = await fetch(httpUrl(`/deep/chat/sessions/${sessionId}`));
    const data = await res.json();
    messages.innerHTML = '';
    ((data.session && data.session.turns) || []).forEach((turn) => {
      const card = createTurnCard(turn.userText || '', turn.model || 'Deep Agent');
      messages.appendChild(card.root);
      card.agentEl.textContent = turn.assistantText || '';
      card.agentEl.innerHTML = marked.parse(card.agentEl.textContent, { breaks: true });
      if (Array.isArray(turn.memoryItems) && turn.memoryItems.length) {
        renderMemoryStrip(card.memoryEl, turn.memoryItems);
      }
    });
    if (autoScrollToggle.checked) messages.scrollTop = messages.scrollHeight;
  }

  function createTurnCard(userText, modelName) {
    const root = document.createElement('article');
    root.className = 'turn-card';
    const userHead = document.createElement('div');
    userHead.className = 'turn-head';
    userHead.innerHTML = `<span class="turn-role user">You</span><span class="turn-meta">${new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}</span>`;
    const userBody = document.createElement('div');
    userBody.className = 'turn-text';
    userBody.textContent = userText;
    const agentHead = document.createElement('div');
    agentHead.className = 'turn-head';
    agentHead.innerHTML = `<span class="turn-role agent">Deep Agent</span><span class="turn-meta">${escapeHtml(modelName)}</span>`;
    const agentBody = document.createElement('div');
    agentBody.className = 'turn-text';
    const memoryEl = document.createElement('div');
    memoryEl.className = 'memory-strip';
    memoryEl.style.display = 'none';
    root.appendChild(userHead);
    root.appendChild(userBody);
    root.appendChild(agentHead);
    root.appendChild(agentBody);
    root.appendChild(memoryEl);
    return { root, agentEl: agentBody, memoryEl };
  }

  function renderMemoryStrip(container, items) {
    container.innerHTML = '';
    container.style.display = 'block';
    items.forEach((item) => {
      const pill = document.createElement('span');
      pill.className = 'memory-pill';
      pill.textContent = item.memory || '';
      container.appendChild(pill);
    });
  }

  function appendSystemMessage(text) {
    const card = document.createElement('article');
    card.className = 'turn-card';
    card.innerHTML = `<div class="turn-head"><span class="turn-role agent">System</span></div><div class="turn-text"></div>`;
    card.querySelector('.turn-text').textContent = text;
    messages.appendChild(card);
    if (autoScrollToggle.checked) messages.scrollTop = messages.scrollHeight;
  }

  function sendMessage() {
    const text = chatInput.value.trim();
    if (!text || streaming || !deepWs || deepWs.readyState !== 1) return;
    if (!currentSessionId) return;
    currentTurn = createTurnCard(text, modelSelect.value || 'Deep Agent');
    messages.appendChild(currentTurn.root);
    if (autoScrollToggle.checked) messages.scrollTop = messages.scrollHeight;
    deepWs.send(JSON.stringify({
      type: 'chat',
      session_id: currentSessionId,
      text,
      model: modelSelect.value || undefined,
    }));
    chatInput.value = '';
    autoResize();
  }

  function autoResize() {
    chatInput.style.height = 'auto';
    chatInput.style.height = Math.min(chatInput.scrollHeight, 180) + 'px';
  }

  function escapeHtml(text) {
    return String(text)
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#39;');
  }

  authSubmit.addEventListener('click', () => {
    apiKey = authKey.value.trim();
    if (!apiKey) return;
    localStorage.setItem('vm-agent-deep-key', apiKey);
    connect();
  });
  authKey.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') authSubmit.click();
  });
  btnSessionNew.addEventListener('click', createSession);
  btnReset.addEventListener('click', async () => {
    if (!currentSessionId || !deepWs || deepWs.readyState !== 1) return;
    deepWs.send(JSON.stringify({ type: 'reset', session_id: currentSessionId }));
  });
  autoScrollToggle.addEventListener('change', updateScrollState);
  sendBtn.addEventListener('click', sendMessage);
  chatInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      sendMessage();
    }
  });
  chatInput.addEventListener('input', autoResize);
  setInterval(() => {
    if (deepWs && deepWs.readyState === 1) deepWs.send(JSON.stringify({ type: 'ping' }));
  }, 30000);

  updateScrollState();
  connect();
})();
