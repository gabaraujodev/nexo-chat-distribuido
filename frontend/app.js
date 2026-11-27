/* Nexo Chat — cliente sem dependências externas.
 * O servidor confirma a persistência. A interface junta histórico e eventos por
 * ID, preservando a mesma chave de idempotência em toda tentativa de reenvio.
 */
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = "nexo.access_token";
  const MAX_AUTOMATIC_ATTEMPTS = 4;
  const ACK_TIMEOUT_MS = 12000;
  const state = {
    token: sessionStorage.getItem(TOKEN_KEY),
    sessionGeneration: 0,
    user: null,
    authMode: "login",
    conversations: new Map(),
    messages: new Map(),
    loaded: new Set(),
    lastSynced: new Map(),
    olderAvailable: new Map(),
    syncTasks: new Map(),
    unread: new Map(),
    drafts: new Map(),
    pending: new Map(),
    selected: null,
    socket: null,
    socketGeneration: 0,
    ready: false,
    synchronizing: false,
    connection: "connecting",
    reconnectAttempt: 0,
    reconnectTimer: null,
    heartbeat: null,
    lastPong: 0,
    authDeadline: null,
    instance: "",
    stopping: false,
    dialogMode: "direct",
    users: [],
    selectedUsers: new Map(),
    usersRequest: 0,
    listRefreshTimer: null,
  };

  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.classList.add("icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", `#i-${name}`);
    svg.append(use);
    return svg;
  }

  function initials(name) {
    return (name || "?").trim().split(/\s+/).filter(Boolean).slice(0, 2)
      .map((part) => Array.from(part)[0]).join("").toLocaleUpperCase("pt-BR");
  }

  function avatar(name, id, isGroup = false, extra = "") {
    const node = element("div", `avatar ${extra}`);
    node.setAttribute("aria-hidden", "true");
    if (isGroup) {
      node.classList.add("avatar-group");
      node.append(icon("group"));
    } else {
      const tone = Array.from(id || name || "").reduce((acc, char) => acc + char.charCodeAt(0), 0) % 5;
      node.classList.add(`avatar-tone-${tone}`);
      node.textContent = initials(name);
    }
    return node;
  }

  function setError(id, message) {
    $(id).textContent = message || "";
    $(id).hidden = !message;
  }

  function toast(message, isError = false) {
    const node = element("div", `toast${isError ? " error" : ""}`, message);
    $("toast-region").append(node);
    window.setTimeout(() => node.remove(), 5500);
  }

  function describeError(detail, fallback) {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return "Confira os campos informados e tente novamente.";
    }
    return fallback || "Não foi possível concluir. Tente novamente.";
  }

  async function api(path, options = {}) {
    const { auth = true, ...requestOptions } = options;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    const tokenAtStart = auth ? state.token : null;
    const sessionAtStart = state.sessionGeneration;
    try {
      const headers = { Accept: "application/json", ...requestOptions.headers };
      if (requestOptions.body !== undefined) headers["Content-Type"] = "application/json";
      if (tokenAtStart) headers.Authorization = `Bearer ${tokenAtStart}`;
      const response = await fetch(path, {
        ...requestOptions,
        headers,
        body: requestOptions.body === undefined ? undefined : JSON.stringify(requestOptions.body),
        signal: controller.signal,
        cache: "no-store",
      });
      let data;
      try { data = await response.json(); } catch { data = {}; }
      if (sessionAtStart !== state.sessionGeneration || (auth && tokenAtStart !== state.token)) {
        const error = new Error("Solicitação de uma sessão anterior descartada.");
        error.cancelled = true;
        throw error;
      }
      if (!response.ok) {
        const error = new Error(describeError(data.detail, `O serviço retornou o erro ${response.status}.`));
        error.status = response.status;
        if (response.status === 401 && tokenAtStart && state.token === tokenAtStart) {
          expireSession("Sua sessão terminou. Entre novamente para continuar.");
        }
        throw error;
      }
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("A resposta demorou. Verifique sua conexão e tente novamente.");
      if (error instanceof TypeError) throw new Error("Não foi possível alcançar o servidor. Verifique sua conexão.");
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  function conversationName(conversation) {
    if (conversation.kind === "group") return conversation.name || "Grupo";
    const peer = (conversation.members || []).find((member) => member.id !== state.user?.id);
    return peer?.display_name || peer?.username || conversation.name || "Conversa";
  }

  function conversationPeerId(conversation) {
    return conversation.kind === "group" ? conversation.id
      : ((conversation.members || []).find((member) => member.id !== state.user?.id)?.id || conversation.id);
  }

  function readableTime(value) {
    if (!value) return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : new Intl.DateTimeFormat("pt-BR", { hour: "2-digit", minute: "2-digit" }).format(date);
  }

  function shortDate(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    const today = new Date();
    if (date.toDateString() === today.toDateString()) return readableTime(value);
    return new Intl.DateTimeFormat("pt-BR", { day: "2-digit", month: "2-digit" }).format(date);
  }

  function fullDate(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    const today = new Date();
    const yesterday = new Date();
    yesterday.setDate(yesterday.getDate() - 1);
    if (date.toDateString() === today.toDateString()) return "Hoje";
    if (date.toDateString() === yesterday.toDateString()) return "Ontem";
    return new Intl.DateTimeFormat("pt-BR", { day: "numeric", month: "long", year: "numeric" }).format(date);
  }

  function messageMap(conversationId) {
    if (!state.messages.has(conversationId)) state.messages.set(conversationId, new Map());
    return state.messages.get(conversationId);
  }

  function updateDocumentTitle() {
    const count = Array.from(state.unread.values()).reduce((a, b) => a + b, 0);
    document.title = `${count ? `(${count}) ` : ""}Nexo Chat`;
  }

  function renderConversationList() {
    const list = $("conversation-list");
    list.replaceChildren();
    const query = $("conversation-search").value.trim().toLocaleLowerCase("pt-BR");
    const items = Array.from(state.conversations.values())
      .filter((conversation) => conversationName(conversation).toLocaleLowerCase("pt-BR").includes(query))
      .sort((a, b) => (b.last_message?.id || 0) - (a.last_message?.id || 0)
        || String(b.created_at).localeCompare(String(a.created_at)));
    if (!items.length) {
      const empty = element("div", "list-empty");
      empty.append(icon(query ? "search" : "chat"), element("strong", "", query ? "Nenhuma conversa encontrada" : "Sua próxima conversa está aqui"),
        element("span", "", query ? "Tente buscar por outro nome." : "Use o botão + para falar com alguém ou criar um grupo."));
      list.append(empty);
      return;
    }
    for (const conversation of items) {
      const name = conversationName(conversation);
      const button = element("button", `conversation-item${state.selected === conversation.id ? " active" : ""}`);
      button.type = "button";
      button.dataset.conversationId = conversation.id;
      button.setAttribute("aria-label", `Abrir conversa com ${name}`);
      if (state.selected === conversation.id) button.setAttribute("aria-current", "true");
      button.append(avatar(name, conversationPeerId(conversation), conversation.kind === "group"));
      const info = element("div", "conversation-item-info");
      const top = element("div", "conversation-item-top");
      const nameNode = element("strong", "", name);
      nameNode.title = name;
      const time = element("time", "", shortDate(conversation.last_message?.created_at || conversation.created_at));
      time.dateTime = conversation.last_message?.created_at || conversation.created_at || "";
      top.append(nameNode, time);
      const bottom = element("div", "conversation-item-bottom");
      const last = conversation.last_message;
      let preview = conversation.kind === "group" ? "Seu grupo está pronto para conversar." : "Envie a primeira mensagem.";
      if (last) {
        const prefix = last.sender_id === state.user?.id ? "Você: " : conversation.kind === "group" ? `${last.sender?.display_name?.split(" ")[0] || "Pessoa"}: ` : "";
        preview = prefix + last.content;
      }
      bottom.append(element("p", "conversation-preview", preview));
      const count = state.unread.get(conversation.id) || 0;
      if (count) bottom.append(element("span", "unread-badge", count > 99 ? "99+" : String(count)));
      info.append(top, bottom);
      button.append(info);
      button.addEventListener("click", () => selectConversation(conversation.id));
      list.append(button);
    }
  }

  function renderHeader() {
    const conversation = state.conversations.get(state.selected);
    if (!conversation) return;
    const name = conversationName(conversation);
    $("conversation-name").textContent = name;
    $("conversation-name").title = name;
    const newAvatar = avatar(name, conversationPeerId(conversation), conversation.kind === "group");
    newAvatar.id = "conversation-avatar";
    $("conversation-avatar").replaceWith(newAvatar);
    if (conversation.kind === "group") {
      $("conversation-members").textContent = `${conversation.members.length} participantes · Ver grupo`;
    } else {
      const peer = (conversation.members || []).find((member) => member.id !== state.user?.id);
      $("conversation-members").textContent = peer ? `@${peer.username} · Conversa privada` : "Conversa privada";
    }
  }

  function isNearBottom() {
    const scroller = $("message-scroller");
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 100;
  }

  function renderMessage(message, pending = null) {
    const own = message.sender_id === state.user?.id;
    const conversation = state.conversations.get(message.conversation_id);
    const row = element("article", `message-row${own ? " own" : ""}${pending ? ` pending${pending.status === "failed" ? " failed" : ""}` : ""}`);
    if (message.id !== null && message.id !== undefined) row.dataset.messageId = String(message.id);
    if (pending) row.dataset.pendingId = pending.client_message_id;
    const sender = message.sender || state.user;
    if (!own) row.append(avatar(sender?.display_name || "?", message.sender_id, false, "message-avatar"));
    const wrap = element("div", "message-wrap");
    if (!own && conversation?.kind === "group") wrap.append(element("div", "message-sender", sender?.display_name || "Participante"));
    const content = element("div", "message-bubble", message.content);
    wrap.append(content);
    const meta = element("div", "message-meta");
    const time = element("time", "", readableTime(message.created_at));
    time.dateTime = message.created_at;
    meta.append(time);
    if (own) {
      if (pending) {
        meta.append(element("span", "", pending.status === "failed" ? pending.error || "Não confirmada" : pending.status === "queued" ? "Aguardando conexão" : "Enviando..."));
      } else {
        const check = icon("check");
        check.setAttribute("aria-label", "Mensagem salva");
        check.removeAttribute("aria-hidden");
        meta.append(check);
      }
    }
    wrap.append(meta);
    if (pending?.status === "failed") {
      const actions = element("div", "pending-actions");
      const retry = element("button", "", "Tentar novamente");
      retry.type = "button";
      retry.addEventListener("click", () => {
        pending.attempts = 0;
        pending.status = "queued";
        pending.error = "";
        flushPending();
        renderMessages();
      });
      // Uma confirmação ausente pode esconder um COMMIT bem-sucedido. Repetir
      // conserva o UUID; criar um novo envio a partir daqui poderia duplicar.
      actions.append(retry);
      wrap.append(actions);
    }
    row.append(wrap);
    return row;
  }

  function renderMessages(options = {}) {
    if (!state.selected) return;
    const scroller = $("message-scroller");
    const stickToBottom = options.toBottom || isNearBottom();
    const oldHeight = scroller.scrollHeight;
    const oldTop = scroller.scrollTop;
    const list = $("message-list");
    list.replaceChildren();
    const messages = Array.from(messageMap(state.selected).values()).sort((a, b) => a.id - b.id);
    let lastDay = null;
    for (const message of messages) {
      const day = fullDate(message.created_at);
      if (day !== lastDay) {
        list.append(element("div", "day-divider", day));
        lastDay = day;
      }
      list.append(renderMessage(message));
    }
    const pendingMessages = Array.from(state.pending.values()).filter((pending) => pending.conversation_id === state.selected);
    for (const pending of pendingMessages) {
      list.append(renderMessage({ ...pending, id: null, sender_id: state.user.id, sender: state.user }, pending));
    }
    if (!messages.length && !pendingMessages.length) list.append(element("div", "conversation-empty", state.loaded.has(state.selected) ? "Ainda não há mensagens. Que tal dar um olá?" : "Carregando a conversa..."));
    $("load-older").hidden = !state.olderAvailable.get(state.selected);
    $("history-status").textContent = "";
    if (options.preserveOffset) scroller.scrollTop = oldTop + scroller.scrollHeight - oldHeight;
    else if (stickToBottom) scroller.scrollTop = scroller.scrollHeight;
    else scroller.scrollTop = oldTop;
  }

  function clearPending(key) {
    const pending = state.pending.get(key);
    if (!pending) return;
    clearTimeout(pending.timer);
    state.pending.delete(key);
  }

  function mergeMessage(message, fromLive = false) {
    if (!message || !Number.isInteger(message.id) || !message.conversation_id) return false;
    const map = messageMap(message.conversation_id);
    const alreadyKnown = map.has(message.id);
    map.set(message.id, message);
    if (message.sender_id === state.user?.id && message.client_message_id) clearPending(message.client_message_id);
    const conversation = state.conversations.get(message.conversation_id);
    if (conversation && (!conversation.last_message || message.id > conversation.last_message.id)) conversation.last_message = message;
    if (fromLive && !alreadyKnown && message.sender_id !== state.user?.id && (message.conversation_id !== state.selected || document.hidden)) {
      state.unread.set(message.conversation_id, (state.unread.get(message.conversation_id) || 0) + 1);
    }
    return !alreadyKnown;
  }

  async function refreshConversations() {
    const data = await api("/api/chat/conversations");
    const conversations = data.conversations || [];
    const ids = new Set();
    for (const conversation of conversations) {
      ids.add(conversation.id);
      const current = state.conversations.get(conversation.id);
      // Um evento pode chegar enquanto esta resposta HTTP está a caminho.
      if ((current?.last_message?.id || 0) > (conversation.last_message?.id || 0)) conversation.last_message = current.last_message;
      state.conversations.set(conversation.id, conversation);
    }
    for (const id of state.conversations.keys()) if (!ids.has(id)) state.conversations.delete(id);
    if (state.selected && !state.conversations.has(state.selected)) {
      state.selected = null;
      $("active-conversation").hidden = true;
      $("empty-conversation").hidden = false;
      $("chat-screen").classList.remove("show-conversation");
    }
    renderConversationList();
    renderHeader();
    return conversations;
  }

  function queueConversationRefresh() {
    clearTimeout(state.listRefreshTimer);
    state.listRefreshTimer = window.setTimeout(async () => {
      try {
        const conversations = await refreshConversations();
        for (const conversation of conversations) {
          if (!state.loaded.has(conversation.id)) await syncConversation(conversation.id);
        }
      } catch (error) {
        if (state.token && !error.cancelled) toast(error.message, true);
      }
    }, 80);
  }

  async function syncConversation(conversationId, { fresh = false } = {}) {
    const sessionAtStart = state.sessionGeneration;
    const previous = state.syncTasks.get(conversationId);
    if (previous) {
      if (!fresh) return previous;
      try { await previous; } catch (error) {
        if (error.cancelled || !state.token) throw error;
      }
      // Uma consulta anterior ao novo ready pode trazer um snapshot antigo.
      // Depois de aguardá-la, esta recuperação inicia sua própria consulta.
      if (sessionAtStart !== state.sessionGeneration || !state.token) return;
    }
    const task = (async () => {
      const tokenAtStart = state.token;
      if (!state.loaded.has(conversationId)) {
        const data = await api(`/api/chat/conversations/${encodeURIComponent(conversationId)}/messages?limit=100`);
        if (!state.token || state.token !== tokenAtStart) return;
        const messages = data.messages || [];
        messages.forEach((message) => mergeMessage(message));
        state.loaded.add(conversationId);
        state.olderAvailable.set(conversationId, Boolean(data.has_more));
        state.lastSynced.set(conversationId, messages.reduce((max, message) => Math.max(max, message.id), 0));
      } else {
        let cursor = state.lastSynced.get(conversationId) || 0;
        let hasMore = true;
        while (hasMore) {
          const data = await api(`/api/chat/conversations/${encodeURIComponent(conversationId)}/messages?after=${cursor}&limit=100`);
          if (!state.token || state.token !== tokenAtStart) return;
          const messages = data.messages || [];
          messages.forEach((message) => mergeMessage(message));
          const next = messages.reduce((max, message) => Math.max(max, message.id), cursor);
          hasMore = Boolean(data.has_more);
          if (hasMore && next <= cursor) throw new Error("O histórico não avançou. Tente reconectar.");
          cursor = next;
          state.lastSynced.set(conversationId, cursor);
        }
      }
      if (state.selected === conversationId) renderMessages();
      renderConversationList();
    })();
    state.syncTasks.set(conversationId, task);
    try { await task; } finally {
      if (state.syncTasks.get(conversationId) === task) state.syncTasks.delete(conversationId);
    }
  }

  async function selectConversation(id) {
    if (state.selected) state.drafts.set(state.selected, $("composer-input").value);
    state.selected = id;
    state.unread.set(id, 0);
    updateDocumentTitle();
    $("chat-screen").classList.add("show-conversation");
    $("empty-conversation").hidden = true;
    $("active-conversation").hidden = false;
    $("composer-input").value = state.drafts.get(id) || "";
    setError("typing-error", "");
    updateComposer();
    renderHeader();
    renderConversationList();
    renderMessages({ toBottom: true });
    try {
      if (state.ready) await syncConversation(id);
      if (state.selected === id) renderMessages({ toBottom: true });
      if (window.matchMedia("(min-width: 721px)").matches) $("composer-input").focus();
    } catch (error) {
      if (state.token && !error.cancelled) toast(error.message, true);
    }
  }

  function setConnection(status) {
    state.connection = status;
    const labels = { connecting: "Conectando", online: "Conectado", syncing: "Sincronizando", offline: "Reconectando" };
    const online = status === "online";
    $("connection-state").textContent = labels[status] || "Conectando";
    $("empty-status").textContent = online ? "Tudo pronto para conversar" : `${labels[status] || "Conectando"}...`;
    for (const id of ["connection-dot", "empty-status-dot"]) $(id).className = `status-dot${online ? " online" : status === "offline" ? " offline" : ""}`;
    $("server-instance").textContent = online && state.instance ? `Servidor ${state.instance}` : "";
    const showBanner = status === "offline" || status === "syncing";
    $("connection-banner").hidden = !showBanner;
    $("connection-banner-text").textContent = status === "syncing" ? "Atualizando seu histórico..." : "A conexão caiu. Suas mensagens aguardam reconexão.";
    $("reconnect-button").hidden = status === "syncing";
  }

  function scheduleReconnect() {
    if (state.stopping || !state.token || state.reconnectTimer) return;
    const delay = Math.min(15000, 700 * (2 ** state.reconnectAttempt)) * (0.8 + Math.random() * 0.4);
    state.reconnectAttempt += 1;
    state.reconnectTimer = window.setTimeout(() => {
      state.reconnectTimer = null;
      connect();
    }, delay);
  }

  async function recoverAfterReady(generation) {
    state.synchronizing = true;
    setConnection("syncing");
    try {
      const conversations = await refreshConversations();
      // O WebSocket já está aberto: eventos novos podem ser mesclados enquanto
      // o HTTP recupera o intervalo que faltou. O ID elimina as duplicatas.
      for (let i = 0; i < conversations.length; i += 4) {
        await Promise.all(conversations.slice(i, i + 4).map((conversation) => syncConversation(conversation.id, { fresh: true })));
        if (generation !== state.socketGeneration || !state.ready) return;
      }
      if (generation !== state.socketGeneration || !state.ready) return;
      state.synchronizing = false;
      state.reconnectAttempt = 0;
      setConnection("online");
      flushPending();
    } catch (error) {
      if (generation !== state.socketGeneration || !state.token) return;
      state.synchronizing = false;
      toast(`Não foi possível atualizar o histórico: ${error.message}`, true);
      state.socket?.close();
    }
  }

  function connect() {
    if (!state.token || state.stopping) return;
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
    const generation = ++state.socketGeneration;
    if (state.socket) state.socket.close();
    state.ready = false;
    state.synchronizing = false;
    clearInterval(state.heartbeat);
    clearTimeout(state.authDeadline);
    setConnection(state.reconnectAttempt ? "offline" : "connecting");
    const url = new URL("/ws", window.location.href);
    url.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    state.socket = socket;
    socket.addEventListener("open", () => {
      if (generation !== state.socketGeneration) return;
      socket.send(JSON.stringify({ type: "auth", token: state.token }));
      state.authDeadline = window.setTimeout(() => socket.close(), 8000);
    });
    socket.addEventListener("message", (event) => {
      if (generation !== state.socketGeneration) return;
      let data;
      try { data = JSON.parse(event.data); } catch { return; }
      if (data.type === "ready") {
        clearTimeout(state.authDeadline);
        state.ready = true;
        state.instance = data.instance_id || "";
        state.lastPong = Date.now();
        clearInterval(state.heartbeat);
        state.heartbeat = window.setInterval(() => {
          if (socket.readyState !== WebSocket.OPEN) return;
          if (Date.now() - state.lastPong > 60000) { socket.close(); return; }
          socket.send(JSON.stringify({ type: "ping" }));
        }, 20000);
        recoverAfterReady(generation);
      } else if (data.type === "pong") {
        state.lastPong = Date.now();
      } else if (data.type === "message" || data.type === "ack") {
        if (data.type === "ack" && data.client_message_id) clearPending(data.client_message_id);
        mergeMessage(data.message, data.type === "message");
        if (!state.conversations.has(data.message?.conversation_id)) queueConversationRefresh();
        if (data.message?.conversation_id === state.selected) renderMessages();
        renderConversationList();
        updateDocumentTitle();
      } else if (data.type === "conversation") {
        queueConversationRefresh();
      } else if (data.type === "error") {
        handleSocketError(data);
      }
    });
    socket.addEventListener("close", (event) => {
      if (generation !== state.socketGeneration) return;
      clearInterval(state.heartbeat);
      clearTimeout(state.authDeadline);
      state.ready = false;
      state.synchronizing = false;
      if (state.stopping || !state.token) return;
      if ([4001, 4401, 4003, 4403].includes(event.code)) {
        expireSession("Sua sessão terminou. Entre novamente para continuar.");
        return;
      }
      for (const pending of state.pending.values()) {
        clearTimeout(pending.timer);
        if (pending.status !== "failed") pending.status = "queued";
      }
      setConnection("offline");
      if (state.selected) renderMessages();
      scheduleReconnect();
    });
    socket.addEventListener("error", () => {
      if (generation !== state.socketGeneration) return;
      // O evento close agenda uma única tentativa, evitando reconexões paralelas.
      setConnection("offline");
    });
  }

  function handleSocketError(data) {
    const code = String(data.code || "").toLowerCase();
    if (["401", "unauthorized", "token_expired", "invalid_token", "authentication_failed", "auth_required"].includes(code)) {
      expireSession("Sua sessão terminou. Entre novamente para continuar.");
      return;
    }
    const pending = state.pending.get(data.client_message_id);
    const detail = describeError(data.detail, "O envio não foi confirmado.");
    if (!pending) { toast(detail, true); return; }
    clearTimeout(pending.timer);
    const transient = ["500", "502", "503", "504", "unavailable", "service_unavailable", "store_unavailable"].includes(code);
    if (transient && pending.attempts < MAX_AUTOMATIC_ATTEMPTS) {
      pending.status = "queued";
      pending.timer = window.setTimeout(() => sendPending(pending), 1200 + Math.random() * 800);
    } else {
      pending.status = "failed";
      pending.error = detail;
    }
    if (pending.conversation_id === state.selected) renderMessages();
  }

  function sendPending(pending) {
    if (!state.pending.has(pending.client_message_id) || pending.status === "failed") return;
    clearTimeout(pending.timer);
    if (!state.ready || state.synchronizing || state.socket?.readyState !== WebSocket.OPEN) {
      pending.status = "queued";
      return;
    }
    if (pending.attempts >= MAX_AUTOMATIC_ATTEMPTS) {
      pending.status = "failed";
      pending.error = "Sem confirmação. Tente novamente.";
      if (pending.conversation_id === state.selected) renderMessages();
      return;
    }
    pending.attempts += 1;
    pending.status = "sending";
    try {
      state.socket.send(JSON.stringify({ type: "send", conversation_id: pending.conversation_id, content: pending.content, client_message_id: pending.client_message_id }));
    } catch {
      pending.status = "queued";
      state.socket?.close();
      return;
    }
    pending.timer = window.setTimeout(() => sendPending(pending), ACK_TIMEOUT_MS);
  }

  function flushPending() {
    for (const pending of state.pending.values()) if (pending.status !== "failed") sendPending(pending);
    if (state.selected) renderMessages();
  }

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const text = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    return `${text.slice(0, 8)}-${text.slice(8, 12)}-${text.slice(12, 16)}-${text.slice(16, 20)}-${text.slice(20)}`;
  }

  function updateComposer() {
    const input = $("composer-input");
    const length = Array.from(input.value).length;
    $("character-count").textContent = `${length} / 4000`;
    $("send-button").disabled = !input.value.trim() || !state.selected || length > 4000;
    input.style.height = "29px";
    input.style.height = `${Math.min(126, Math.max(29, input.scrollHeight))}px`;
    if (state.selected) state.drafts.set(state.selected, input.value);
  }

  function sendMessage(event) {
    event.preventDefault();
    const input = $("composer-input");
    const content = input.value.trim();
    if (!state.selected || !content) return;
    if (Array.from(content).length > 4000) { setError("typing-error", "Use no máximo 4000 caracteres por mensagem."); return; }
    const pending = { conversation_id: state.selected, content, client_message_id: uuid(), created_at: new Date().toISOString(), status: "queued", attempts: 0, error: "", timer: null };
    state.pending.set(pending.client_message_id, pending);
    input.value = "";
    updateComposer();
    setError("typing-error", "");
    sendPending(pending);
    renderMessages({ toBottom: true });
    input.focus();
  }

  async function loadOlder() {
    const id = state.selected;
    if (!id) return;
    const messages = Array.from(messageMap(id).values());
    const oldest = messages.reduce((min, message) => Math.min(min, message.id), Infinity);
    if (!Number.isFinite(oldest)) return;
    $("load-older").disabled = true;
    $("load-older").textContent = "Carregando...";
    try {
      const data = await api(`/api/chat/conversations/${encodeURIComponent(id)}/messages?before=${oldest}&limit=100`);
      (data.messages || []).forEach((message) => mergeMessage(message));
      state.olderAvailable.set(id, Boolean(data.has_more));
      if (id === state.selected) renderMessages({ preserveOffset: true });
    } catch (error) {
      if (state.token && !error.cancelled) toast(error.message, true);
    } finally {
      $("load-older").disabled = false;
      $("load-older").textContent = "Carregar mensagens anteriores";
    }
  }

  function setAuthMode(mode) {
    state.authMode = mode;
    const register = mode === "register";
    $("login-tab").classList.toggle("active", !register);
    $("register-tab").classList.toggle("active", register);
    $("login-tab").setAttribute("aria-selected", String(!register));
    $("register-tab").setAttribute("aria-selected", String(register));
    $("display-name-field").hidden = !register;
    $("display-name").disabled = !register;
    $("display-name").required = register;
    $("username-hint").hidden = !register;
    $("password-hint").hidden = !register;
    $("password").autocomplete = register ? "new-password" : "current-password";
    $("password").placeholder = register ? "Crie uma senha com pelo menos 8 caracteres" : "Sua senha";
    $("auth-title").textContent = register ? "Seu próximo olá começa aqui." : "Entre na conversa.";
    $("auth-description").textContent = register ? "Crie sua conta para conversar com pessoas e grupos." : "Use seu usuário e sua senha para continuar.";
    $("auth-submit").querySelector("span").textContent = register ? "Criar conta" : "Entrar";
    setError("auth-error", "");
  }

  async function submitAuth(event) {
    event.preventDefault();
    setError("auth-error", "");
    const username = $("username").value.trim().toLowerCase();
    const password = $("password").value;
    const displayName = $("display-name").value.trim();
    if (!/^[a-z0-9_]{3,24}$/.test(username)) { setError("auth-error", "Informe um usuário de 3 a 24 caracteres: letras minúsculas, números e _. "); $("username").focus(); return; }
    if (password.length < 8 || password.length > 128) { setError("auth-error", "A senha precisa ter entre 8 e 128 caracteres."); $("password").focus(); return; }
    if (state.authMode === "register" && (displayName.length < 2 || displayName.length > 80)) { setError("auth-error", "Informe um nome com 2 a 80 caracteres."); $("display-name").focus(); return; }
    const register = state.authMode === "register";
    const body = register ? { username, password, display_name: displayName } : { username, password };
    $("auth-submit").disabled = true;
    $("auth-submit").querySelector("span").textContent = register ? "Criando sua conta..." : "Entrando...";
    $("login-tab").disabled = true;
    $("register-tab").disabled = true;
    try {
      const result = await api(`/api/auth/${register ? "register" : "login"}`, { method: "POST", body, auth: false });
      state.token = result.access_token;
      sessionStorage.setItem(TOKEN_KEY, state.token);
      state.user = result.user;
      $("password").value = "";
      showChat();
    } catch (error) {
      if (!error.cancelled) setError("auth-error", error.message);
    } finally {
      $("auth-submit").disabled = false;
      $("login-tab").disabled = false;
      $("register-tab").disabled = false;
      $("auth-submit").querySelector("span").textContent = register ? "Criar conta" : "Entrar";
    }
  }

  function showChat() {
    state.sessionGeneration += 1;
    state.stopping = false;
    $("auth-screen").hidden = true;
    $("chat-screen").hidden = false;
    $("current-user-name").textContent = state.user.display_name;
    $("current-user-username").textContent = `@${state.user.username}`;
    $("current-user-avatar").textContent = initials(state.user.display_name);
    renderConversationList();
    connect();
  }

  function expireSession(message = "") {
    state.sessionGeneration += 1;
    state.stopping = true;
    state.socketGeneration += 1;
    clearTimeout(state.reconnectTimer);
    clearTimeout(state.authDeadline);
    clearTimeout(state.listRefreshTimer);
    clearInterval(state.heartbeat);
    state.reconnectTimer = null;
    state.socket?.close();
    state.socket = null;
    state.ready = false;
    state.synchronizing = false;
    state.token = null;
    state.user = null;
    state.selected = null;
    state.reconnectAttempt = 0;
    for (const pending of state.pending.values()) clearTimeout(pending.timer);
    for (const collection of [state.conversations, state.messages, state.lastSynced, state.olderAvailable, state.syncTasks, state.unread, state.drafts, state.pending, state.selectedUsers]) collection.clear();
    state.loaded.clear();
    sessionStorage.removeItem(TOKEN_KEY);
    $("new-dialog").close();
    $("members-dialog").close();
    $("chat-screen").hidden = true;
    $("chat-screen").classList.remove("show-conversation");
    $("active-conversation").hidden = true;
    $("empty-conversation").hidden = false;
    $("auth-screen").hidden = false;
    $("composer-input").value = "";
    $("conversation-search").value = "";
    $("password").value = "";
    setAuthMode("login");
    if (message) setError("auth-error", message);
    updateDocumentTitle();
  }

  function setDialogMode(mode) {
    state.dialogMode = mode;
    const group = mode === "group";
    state.selectedUsers.clear();
    $("direct-tab").classList.toggle("active", !group);
    $("group-tab").classList.toggle("active", group);
    $("direct-tab").setAttribute("aria-selected", String(!group));
    $("group-tab").setAttribute("aria-selected", String(group));
    $("group-name-field").hidden = !group;
    $("group-name").disabled = !group;
    $("group-name").required = group;
    $("new-dialog-title").textContent = group ? "Um grupo para suas ideias." : "Com quem vamos conversar?";
    $("create-conversation").textContent = group ? "Criar grupo" : "Iniciar conversa";
    setError("new-dialog-error", "");
    renderUserList();
    updateSelection();
  }

  function updateSelection() {
    const count = state.selectedUsers.size;
    const group = state.dialogMode === "group";
    $("selection-count").textContent = group ? `${count} pessoa${count === 1 ? "" : "s"} selecionada${count === 1 ? "" : "s"}. Você também fará parte do grupo.` : count ? "Pessoa selecionada. Tudo pronto para conversar." : "Selecione uma pessoa.";
    $("create-conversation").disabled = !count || (group && $("group-name").value.trim().length < 2);
  }

  function renderUserList() {
    const list = $("user-list");
    list.replaceChildren();
    if (!state.users.length) {
      const empty = element("div", "list-empty");
      empty.append(element("strong", "", "Nenhuma pessoa encontrada"), element("span", "", "Tente outro nome ou peça que a pessoa crie uma conta."));
      list.append(empty);
      return;
    }
    for (const user of state.users) {
      const label = element("label", `user-option${state.selectedUsers.has(user.id) ? " selected" : ""}`);
      label.append(avatar(user.display_name, user.id));
      const info = element("span", "user-option-info");
      info.append(element("strong", "", user.display_name), element("span", "", `@${user.username}`));
      const input = element("input");
      input.type = state.dialogMode === "group" ? "checkbox" : "radio";
      input.name = "conversation-member";
      input.value = user.id;
      input.checked = state.selectedUsers.has(user.id);
      input.setAttribute("aria-label", `Selecionar ${user.display_name}`);
      input.addEventListener("change", () => {
        if (state.dialogMode === "direct") state.selectedUsers.clear();
        if (input.checked) {
          if (state.selectedUsers.size >= 99) { input.checked = false; toast("Um grupo pode ter até 100 pessoas, contando com você."); return; }
          state.selectedUsers.set(user.id, user);
        } else state.selectedUsers.delete(user.id);
        for (const row of list.querySelectorAll(".user-option")) {
          const radio = row.querySelector("input");
          radio.checked = state.selectedUsers.has(radio.value);
          row.classList.toggle("selected", radio.checked);
        }
        updateSelection();
      });
      label.append(info, input);
      list.append(label);
    }
  }

  async function searchUsers() {
    const request = ++state.usersRequest;
    const query = $("user-search").value.trim();
    try {
      const data = await api(`/api/auth/users?q=${encodeURIComponent(query)}`);
      if (request !== state.usersRequest || !$("new-dialog").open) return;
      state.users = (data.users || []).filter((user) => user.id !== state.user?.id);
      renderUserList();
    } catch (error) {
      if (request === state.usersRequest && state.token && !error.cancelled) setError("new-dialog-error", error.message);
    }
  }

  async function openNewDialog() {
    $("user-search").value = "";
    $("group-name").value = "";
    state.users = [];
    setDialogMode("direct");
    $("user-list").replaceChildren(element("div", "list-empty", "Buscando pessoas..."));
    $("new-dialog").showModal();
    $("user-search").focus();
    await searchUsers();
  }

  async function createConversation(event) {
    event.preventDefault();
    if (!state.selectedUsers.size) return;
    const group = state.dialogMode === "group";
    const name = $("group-name").value.trim();
    if (group && (name.length < 2 || name.length > 80)) { setError("new-dialog-error", "O nome do grupo precisa ter entre 2 e 80 caracteres."); return; }
    const button = $("create-conversation");
    button.disabled = true;
    button.textContent = "Criando...";
    setError("new-dialog-error", "");
    try {
      const body = group ? { name, member_ids: Array.from(state.selectedUsers.keys()) } : { peer_id: state.selectedUsers.keys().next().value };
      const data = await api(`/api/chat/conversations/${group ? "group" : "direct"}`, { method: "POST", body });
      state.conversations.set(data.conversation.id, data.conversation);
      $("new-dialog").close();
      renderConversationList();
      await selectConversation(data.conversation.id);
    } catch (error) {
      if (state.token && !error.cancelled) setError("new-dialog-error", error.message);
    } finally {
      button.textContent = group ? "Criar grupo" : "Iniciar conversa";
      updateSelection();
    }
  }

  function openMembers() {
    const conversation = state.conversations.get(state.selected);
    if (!conversation) return;
    $("members-title").textContent = conversationName(conversation);
    const list = $("members-list");
    list.replaceChildren();
    for (const member of conversation.members || []) {
      const row = element("div", "member-row");
      const info = element("div", "member-info");
      info.append(element("strong", "", member.display_name), element("span", "", `@${member.username}`));
      row.append(avatar(member.display_name, member.id), info);
      if (member.id === state.user.id) row.append(element("span", "member-tag", "Você"));
      else if (conversation.kind === "group" && member.id === conversation.created_by) row.append(element("span", "member-tag", "Criou o grupo"));
      list.append(row);
    }
    $("members-dialog").showModal();
  }

  $("login-tab").addEventListener("click", () => setAuthMode("login"));
  $("register-tab").addEventListener("click", () => setAuthMode("register"));
  $("login-form").addEventListener("submit", submitAuth);
  $("toggle-password").addEventListener("click", () => {
    const visible = $("password").type === "password";
    $("password").type = visible ? "text" : "password";
    $("toggle-password").textContent = visible ? "Ocultar" : "Mostrar";
    $("toggle-password").setAttribute("aria-label", visible ? "Ocultar senha" : "Mostrar senha");
  });
  $("logout-button").addEventListener("click", () => expireSession());
  $("new-conversation").addEventListener("click", openNewDialog);
  $("empty-new-conversation").addEventListener("click", openNewDialog);
  $("conversation-search").addEventListener("input", renderConversationList);
  $("back-to-list").addEventListener("click", () => {
    if (state.selected) state.drafts.set(state.selected, $("composer-input").value);
    $("chat-screen").classList.remove("show-conversation");
    $("conversation-search").focus();
  });
  $("message-form").addEventListener("submit", sendMessage);
  $("composer-input").addEventListener("input", updateComposer);
  $("composer-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!$("send-button").disabled) $("message-form").requestSubmit();
    }
  });
  $("load-older").addEventListener("click", loadOlder);
  $("reconnect-button").addEventListener("click", () => {
    state.reconnectAttempt = 0;
    connect();
  });
  $("direct-tab").addEventListener("click", () => setDialogMode("direct"));
  $("group-tab").addEventListener("click", () => setDialogMode("group"));
  $("group-name").addEventListener("input", updateSelection);
  $("new-conversation-form").addEventListener("submit", createConversation);
  let userSearchTimer;
  $("user-search").addEventListener("input", () => {
    clearTimeout(userSearchTimer);
    userSearchTimer = window.setTimeout(searchUsers, 180);
  });
  for (const id of ["close-new-dialog", "cancel-new-dialog"]) $(id).addEventListener("click", () => $("new-dialog").close());
  $("conversation-members").addEventListener("click", openMembers);
  $("close-members-dialog").addEventListener("click", () => $("members-dialog").close());
  for (const dialog of [$("new-dialog"), $("members-dialog")]) dialog.addEventListener("click", (event) => { if (event.target === dialog) { const bounds = dialog.getBoundingClientRect(); if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close(); } });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.selected) { state.unread.set(state.selected, 0); renderConversationList(); updateDocumentTitle(); }
    if (!document.hidden && state.token && !state.ready) connect();
  });
  window.addEventListener("online", () => { if (state.token && !state.ready) connect(); });
  window.addEventListener("beforeunload", (event) => {
    if (state.pending.size || Array.from(state.drafts.values()).some((draft) => draft.trim())) { event.preventDefault(); event.returnValue = ""; }
  });

  async function boot() {
    if (!state.token) return;
    $("auth-submit").disabled = true;
    $("auth-submit").querySelector("span").textContent = "Restaurando sua sessão...";
    try {
      const data = await api("/api/auth/me");
      state.user = data.user;
      showChat();
    } catch (error) {
      if (state.token) {
        // Falha transitória de rede não apaga a sessão válida: o usuário pode
        // recarregar a página quando os serviços voltarem a responder.
        setError("auth-error", `${error.message} Recarregue para restaurar a sessão ou entre novamente.`);
      }
    } finally {
      $("auth-submit").disabled = false;
      $("auth-submit").querySelector("span").textContent = "Entrar";
    }
  }

  boot();
})();
