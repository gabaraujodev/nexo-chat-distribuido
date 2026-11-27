#!/usr/bin/env node
/**
 * Integração do app.js real com HTTP e WebSocket reais.
 * Node fornece os transportes e um DOM mínimo substitui a renderização.
 * Este teste não usa um navegador e não verifica layout/CSS.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { webcrypto } from "node:crypto";

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const args = process.argv.slice(2);
const arg = (name, fallback) => {
  const position = args.indexOf(name);
  return position === -1 ? fallback : args[position + 1];
};
const baseUrl = new URL(arg("--base-url", "http://127.0.0.1:8080"));
const outputDir = path.resolve(arg("--output-dir", path.join(root, "results/frontend_network")));
assert.equal(typeof fetch, "function", "Este teste exige Node com fetch nativo.");
assert.equal(typeof WebSocket, "function", "Este teste exige Node com WebSocket nativo (Node 22 ou posterior).");
fs.mkdirSync(outputDir, { recursive: true });

const source = fs.readFileSync(path.join(root, "frontend/app.js"), "utf8");
const ending = "  boot();\n})();";
assert.ok(source.trimEnd().endsWith(ending), "O ponto de instrumentação do cliente mudou.");
// Só a cópia na VM expõe funções. O app.js entregue ao navegador permanece intacto.
const instrumented = source.trimEnd().slice(0, -ending.length)
  + "  globalThis.__NEXO_TEST = {state, api, setAuthMode, submitAuth, connect, createConversation, selectConversation, sendMessage, loadOlder, expireSession};\n})();";

const nativeFetch = globalThis.fetch;
const NativeWebSocket = globalThis.WebSocket;
const clients = [];
const result = {
  started_at: new Date().toISOString(),
  node: process.version,
  base_url: baseUrl.origin,
  scope: "Integração do JavaScript real do frontend com serviços HTTP/WebSocket reais; DOM mínimo em VM Node, sem navegador, sem renderização e sem avaliação visual.",
  passed: false,
  checks: [],
};

const pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
async function waitFor(predicate, label, timeout = 20000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await pause(20);
  }
  throw new Error(`Tempo excedido: ${label}`);
}

function createClient(label) {
  const ids = new Map();
  const session = new Map();
  const timers = new Set();
  const intervals = new Set();
  const network = { requests: [], connections: [], blockWs: false };

  function makeNode(tag = "div") {
    const attributes = new Map();
    const classes = new Set();
    let nodeText = "";
    let nodeId = "";
    const item = {
      tagName: tag.toUpperCase(), value: "", hidden: false, disabled: false,
      children: [], dataset: {}, style: {}, open: false, parent: null,
      scrollHeight: 1000, clientHeight: 600, scrollTop: 400,
      classList: {
        add: (...names) => names.forEach((name) => classes.add(name)),
        remove: (...names) => names.forEach((name) => classes.delete(name)),
        toggle(name, active) {
          const enable = active ?? !classes.has(name);
          if (enable) classes.add(name); else classes.delete(name);
          return enable;
        },
      },
      append(...nodes) { for (const child of nodes) { child.parent = this; this.children.push(child); } },
      replaceChildren(...nodes) { this.children = []; nodeText = ""; this.append(...nodes); },
      replaceWith(replacement) {
        if (this.parent) {
          const index = this.parent.children.indexOf(this);
          if (index >= 0) this.parent.children[index] = replacement;
          replacement.parent = this.parent;
        }
      },
      addEventListener() {},
      setAttribute(name, value) { attributes.set(name, value); },
      removeAttribute(name) { attributes.delete(name); },
      getAttribute(name) { return attributes.get(name); },
      querySelectorAll(selector) {
        const matches = (candidate) => selector.startsWith(".")
          ? candidate.className.split(/\s+/).includes(selector.slice(1))
          : candidate.tagName.toLowerCase() === selector.toLowerCase();
        const found = [];
        const visit = (candidate) => { for (const child of candidate.children) { if (matches(child)) found.push(child); visit(child); } };
        visit(this);
        return found;
      },
      querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
      remove() { if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this); },
      close() { this.open = false; }, showModal() { this.open = true; }, focus() {},
    };
    Object.defineProperties(item, {
      id: { get: () => nodeId, set: (value) => { nodeId = value; ids.set(value, item); } },
      className: { get: () => Array.from(classes).join(" "), set: (value) => { classes.clear(); String(value).split(/\s+/).filter(Boolean).forEach((name) => classes.add(name)); } },
      textContent: { get: () => nodeText + item.children.map((child) => child.textContent).join(""), set: (value) => { nodeText = String(value); item.children = []; } },
    });
    return item;
  }

  const document = {
    hidden: false, title: "Nexo Chat",
    getElementById(id) { if (!ids.has(id)) { const item = makeNode(); item.id = id; } return ids.get(id); },
    createElement: makeNode,
    createElementNS: (_namespace, tag) => makeNode(tag),
    addEventListener() {},
  };
  const authSubmit = document.getElementById("auth-submit");
  authSubmit.append(makeNode("span"));
  document.getElementById("password").type = "password";
  const setTrackedTimeout = (callback, delay, ...parameters) => {
    const handle = setTimeout(() => { timers.delete(handle); callback(...parameters); }, delay);
    timers.add(handle);
    return handle;
  };
  const clearTrackedTimeout = (handle) => { timers.delete(handle); clearTimeout(handle); };
  const setTrackedInterval = (callback, delay) => { const handle = setInterval(callback, delay); intervals.add(handle); return handle; };
  const clearTrackedInterval = (handle) => { intervals.delete(handle); clearInterval(handle); };
  const window = {
    location: { href: new URL("/", baseUrl).href, protocol: baseUrl.protocol },
    setTimeout: setTrackedTimeout, clearTimeout: clearTrackedTimeout,
    setInterval: setTrackedInterval, clearInterval: clearTrackedInterval,
    addEventListener() {}, matchMedia: () => ({ matches: true }),
  };

  class RecordedWebSocket extends NativeWebSocket {
    constructor(url, protocols) {
      const actual = new URL(url);
      if (network.blockWs) actual.pathname = "/ws-offline-for-test";
      super(actual.href, protocols);
      this.record = { url: actual.href, frames: [], opened: false };
      network.connections.push(this.record);
      this.addEventListener("open", () => { this.record.opened = true; });
    }
    send(data) {
      const payload = JSON.parse(data);
      this.record.frames.push({ type: payload.type, token_present: typeof payload.token === "string" });
      return super.send(data);
    }
  }

  const sandbox = {
    document, window, console, URL, AbortController, crypto: webcrypto,
    setTimeout: setTrackedTimeout, clearTimeout: clearTrackedTimeout,
    setInterval: setTrackedInterval, clearInterval: clearTrackedInterval,
    sessionStorage: { getItem: (key) => session.get(key) || null, setItem: (key, value) => session.set(key, value), removeItem: (key) => session.delete(key) },
    fetch: async (url, options) => {
      const target = new URL(url, baseUrl);
      const response = await nativeFetch(target, options);
      network.requests.push({ method: options.method || "GET", path: target.pathname, status: response.status, bearer_present: Boolean(options.headers?.Authorization) });
      return response;
    },
    WebSocket: RecordedWebSocket,
  };
  vm.runInNewContext(instrumented, sandbox, { filename: "frontend/app.js" });
  const hooks = sandbox.__NEXO_TEST;
  const client = {
    label, ...hooks, document, session, network,
    field(id, value) { const field = document.getElementById(id); if (value !== undefined) field.value = value; return field; },
    async stop() {
      const socket = hooks.state.socket;
      hooks.expireSession();
      for (const timer of timers) clearTimeout(timer);
      for (const interval of intervals) clearInterval(interval);
      if (socket && socket.readyState !== NativeWebSocket.CLOSED) await waitFor(() => socket.readyState === NativeWebSocket.CLOSED, "encerramento do WebSocket", 3000).catch(() => {});
    },
  };
  clients.push(client);
  return client;
}

async function check(name, action) {
  const detail = await action();
  result.checks.push({ name, passed: true, ...detail });
  console.log(`OK ${name}`);
}

async function signIn(client, mode, username, password, displayName) {
  client.setAuthMode(mode);
  client.field("username", username);
  client.field("password", password);
  if (displayName) client.field("display-name", displayName);
  await client.submitAuth({ preventDefault() {} });
  assert.ok(client.state.user && client.state.token, client.field("auth-error").textContent || "Autenticação não estabeleceu a sessão.");
  await waitFor(() => client.state.connection === "online", `${client.label}: ready e sincronização inicial`);
}

async function sendThroughApp(client, content) {
  client.field("composer-input", content);
  const oldKeys = new Set(client.state.pending.keys());
  client.sendMessage({ preventDefault() {} });
  const key = Array.from(client.state.pending.keys()).find((value) => !oldKeys.has(value));
  assert.ok(key, "O cliente não criou uma mensagem pendente.");
  await waitFor(() => !client.state.pending.has(key), `${client.label}: ACK e UUID ${key}`);
  const message = Array.from(client.state.messages.get(client.state.selected)?.values() || []).find((item) => item.client_message_id === key);
  assert.ok(message, "O envio confirmado não apareceu no estado do cliente.");
  return message;
}

const suffix = webcrypto.randomUUID().slice(0, 8);
const names = ["Gabriel Araujo", "Luisa Reis", "Maria Vitória"];
const usernames = ["gabriel", "luisa", "maria"].map((name) => `net_${name}_${suffix}`);
const password = `NexoRede!${suffix}`;
const users = names.map(createClient);
let directId;
let groupId;

try {
  await check("cadastro pelo manipulador real do frontend, com três sessões e WebSockets reais", async () => {
    for (let index = 0; index < users.length; index += 1) await signIn(users[index], "register", usernames[index], password, names[index]);
    assert.equal(new Set(users.map((client) => client.state.user.id)).size, 3);
    return { users: 3, live_websockets: 3 };
  });

  await check("token em sessionStorage e /me autenticado para cada conta", async () => {
    for (const client of users) {
      assert.equal(client.session.get("nexo.access_token"), client.state.token);
      assert.equal(client.session.size, 1);
      assert.equal(client.field("password").value, "");
      const data = await client.api("/api/auth/me");
      assert.equal(data.user.id, client.state.user.id);
    }
  });

  await check("logout e login reais renovam a sessão do cliente", async () => {
    const previous = users[2].state.token;
    users[2].expireSession();
    assert.equal(users[2].session.size, 0);
    await signIn(users[2], "login", usernames[2], password);
    assert.notEqual(users[2].state.token, previous);
  });

  await check("criação privada pelo frontend e entrega WebSocket nos dois sentidos", async () => {
    users[0].state.dialogMode = "direct";
    users[0].state.selectedUsers.set(users[1].state.user.id, users[1].state.user);
    await users[0].createConversation({ preventDefault() {} });
    directId = users[0].state.selected;
    assert.ok(directId, users[0].field("new-dialog-error").textContent);
    await waitFor(() => users[1].state.conversations.has(directId), "evento de nova conversa no destinatário");
    await users[1].selectConversation(directId);
    const first = await sendThroughApp(users[0], "Mensagem privada enviada pelo JavaScript real do frontend.");
    await waitFor(() => users[1].state.messages.get(directId)?.has(first.id), "entrega privada no destinatário");
    const reply = await sendThroughApp(users[1], "Resposta privada recebida pelo WebSocket real.");
    await waitFor(() => users[0].state.messages.get(directId)?.has(reply.id), "resposta privada no primeiro cliente");
    assert.equal(users[2].state.conversations.has(directId), false);
    assert.equal(users[2].state.messages.has(directId), false);
    return { persisted_messages: 2 };
  });

  await check("histórico privado negado para terceiro usuário", async () => {
    await assert.rejects(users[2].api(`/api/chat/conversations/${directId}/messages`), (error) => error.status === 403);
    assert.ok(users[2].state.token, "Uma proibição de acesso não deve encerrar a sessão inteira.");
  });

  await check("grupo criado pelo manipulador do frontend e recebido pelos três membros", async () => {
    users[0].state.dialogMode = "group";
    users[0].state.selectedUsers.clear();
    users[0].state.selectedUsers.set(users[1].state.user.id, users[1].state.user);
    users[0].state.selectedUsers.set(users[2].state.user.id, users[2].state.user);
    users[0].field("group-name", "Integração do cliente Nexo");
    await users[0].createConversation({ preventDefault() {} });
    groupId = users[0].state.selected;
    assert.ok(groupId && groupId !== directId, users[0].field("new-dialog-error").textContent);
    for (const client of users) {
      await waitFor(() => client.state.conversations.has(groupId), "evento de novo grupo");
      await client.selectConversation(groupId);
      assert.equal(client.state.conversations.get(groupId).members.length, 3);
    }
    return { members: 3 };
  });

  await check("envio do app.js real e fan-out real para todos os membros do grupo", async () => {
    for (let index = 0; index < users.length; index += 1) {
      const message = await sendThroughApp(users[index], `Mensagem do participante ${index + 1}, com acentuação: comunicação.`);
      for (const client of users) await waitFor(() => client.state.messages.get(groupId)?.has(message.id), "entrega em todos os clientes");
    }
    for (const client of users) assert.equal(client.state.messages.get(groupId).size, 3);
    return { messages: 3, received_copies: 9 };
  });

  await check("consulta de histórico pelo cliente coincide com mensagens recebidas ao vivo", async () => {
    const history = await users[2].api(`/api/chat/conversations/${groupId}/messages?after=0&limit=100`);
    assert.equal(history.messages.length, 3);
    for (const message of history.messages) for (const client of users) {
      assert.equal(client.state.messages.get(groupId).get(message.id).content, message.content);
    }
  });

  await check("reconexão real recupera 105 mensagens paginadas e confirma pendente uma vez", async () => {
    const offline = users[0];
    offline.network.blockWs = true;
    offline.state.socket.close();
    await waitFor(() => !offline.state.ready && offline.state.connection === "offline", "desconexão do primeiro cliente");
    offline.field("composer-input", "Mensagem pendente criada sem conexão.");
    offline.sendMessage({ preventDefault() {} });
    const pendingId = Array.from(offline.state.pending.keys())[0];
    assert.ok(pendingId);
    assert.equal(offline.state.pending.get(pendingId).status, "queued");
    for (let index = 1; index <= 105; index += 1) {
      await users[1].api(`/api/chat/conversations/${groupId}/messages`, {
        method: "POST", body: { content: `Intervalo offline ${String(index).padStart(3, "0")}`, client_message_id: webcrypto.randomUUID() },
      });
    }
    offline.network.blockWs = false;
    offline.connect();
    await waitFor(() => offline.state.connection === "online" && !offline.state.pending.has(pendingId), "sincronização e confirmação da mensagem pendente", 30000);
    const recovered = Array.from(offline.state.messages.get(groupId).values()).filter((message) => message.content.startsWith("Intervalo offline "));
    assert.equal(recovered.length, 105);
    assert.equal(new Set(recovered.map((message) => message.id)).size, 105);
    const history = await users[1].api(`/api/chat/conversations/${groupId}/messages?after=0&limit=200`);
    assert.equal(history.messages.filter((message) => message.client_message_id === pendingId).length, 1);
    assert.equal(history.messages.length, 109);
    return { offline_messages_recovered: 105, persisted_pending_copies: 1, total_group_messages: 109 };
  });

  await check("nova sessão carrega 100 recentes e recupera mensagens anteriores pelo frontend", async () => {
    users[2].expireSession();
    await signIn(users[2], "login", usernames[2], password);
    await users[2].selectConversation(groupId);
    assert.equal(users[2].state.messages.get(groupId).size, 100);
    assert.equal(users[2].state.olderAvailable.get(groupId), true);
    await users[2].loadOlder();
    assert.equal(users[2].state.messages.get(groupId).size, 109);
    assert.equal(users[2].state.olderAvailable.get(groupId), false);
    return { initial_messages: 100, messages_after_previous_page: 109 };
  });

  await check("WebSockets autenticam no primeiro frame e não incluem token na URL", async () => {
    const opened = users.flatMap((client) => client.network.connections).filter((connection) => connection.opened);
    assert.ok(opened.length >= 3);
    for (const connection of opened) {
      assert.equal(new URL(connection.url).search, "");
      assert.equal(connection.frames[0]?.type, "auth");
      assert.equal(connection.frames[0]?.token_present, true);
    }
    return { inspected_open_connections: opened.length };
  });

  result.passed = true;
  result.chat_instances_observed = Array.from(new Set(users.map((client) => client.state.instance)));
  result.http_requests = users.reduce((sum, client) => sum + client.network.requests.length, 0);
  result.websocket_connections_opened = users.flatMap((client) => client.network.connections).filter((connection) => connection.opened).length;
  console.log(`${result.checks.length} verificações de integração cliente/rede aprovadas.`);
} catch (error) {
  result.error = { name: error.name, message: error.message, stack: error.stack };
  result.client_states = users.map((client) => ({ label: client.label, connection: client.state.connection, ready: client.state.ready, conversations: client.state.conversations.size, auth_error: client.field("auth-error").textContent, dialog_error: client.field("new-dialog-error").textContent }));
  process.exitCode = 1;
  console.error(error.stack);
} finally {
  await Promise.all(clients.map((client) => client.stop()));
  result.finished_at = new Date().toISOString();
  fs.writeFileSync(path.join(outputDir, "summary.json"), JSON.stringify(result, null, 2));
}
