#!/usr/bin/env node
/**
 * Testes determinísticos das corridas de estado do cliente real.
 * Usa um DOM mínimo e respostas HTTP controladas; não substitui Playwright,
 * não verifica layout e não representa um teste de rede ponta a ponta.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { webcrypto } from "node:crypto";

const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const source = fs.readFileSync(path.join(root, "frontend/app.js"), "utf8");
const originalEnding = "  boot();\n})();";
assert.ok(source.trimEnd().endsWith(originalEnding), "O ponto de instrumentação do cliente mudou.");
// A exposição existe apenas nesta cópia em memória usada pelo teste.
const instrumented = source.trimEnd().slice(0, -originalEnding.length)
  + "  globalThis.__NEXO_TEST = {state, api, syncConversation, mergeMessage};\n})();";

function node(tag = "div") {
  const attributes = new Map();
  const classes = new Set();
  const value = {
    tagName: tag.toUpperCase(), value: "", textContent: "", hidden: false,
    children: [], dataset: {}, style: {}, open: false,
    classList: {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      toggle: (name, active) => active ? classes.add(name) : classes.delete(name),
    },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener() {},
    setAttribute(name, text) { attributes.set(name, text); },
    removeAttribute(name) { attributes.delete(name); },
    getAttribute(name) { return attributes.get(name); },
    querySelector() { return node(); },
    querySelectorAll() { return []; },
    remove() {}, close() { this.open = false; }, showModal() { this.open = true; }, focus() {},
  };
  return value;
}

function fixture() {
  const ids = new Map();
  const requests = [];
  const session = new Map();
  const document = {
    hidden: false, title: "Nexo Chat",
    getElementById(id) { if (!ids.has(id)) ids.set(id, node()); return ids.get(id); },
    createElement: node,
    createElementNS: (_namespace, tag) => node(tag),
    addEventListener() {},
  };
  const window = {
    location: { href: "http://localhost:8080/", protocol: "http:" },
    setTimeout, clearTimeout, setInterval, clearInterval,
    addEventListener() {}, matchMedia: () => ({ matches: true }),
  };
  const sandbox = {
    document, window, setTimeout, clearTimeout, setInterval, clearInterval,
    console, URL, AbortController, crypto: webcrypto,
    sessionStorage: { getItem: (key) => session.get(key) || null, setItem: (key, value) => session.set(key, value), removeItem: (key) => session.delete(key) },
    fetch(url, options) {
      let resolve;
      const promise = new Promise((done) => { resolve = done; });
      requests.push({ url, options, respond(data, status = 200) {
        resolve({ ok: status >= 200 && status < 300, status, json: async () => data });
      } });
      return promise;
    },
    WebSocket: class { static OPEN = 1; },
  };
  vm.runInNewContext(instrumented, sandbox, { filename: "frontend/app.js" });
  const hooks = sandbox.__NEXO_TEST;
  hooks.state.token = "session-A";
  hooks.state.sessionGeneration = 1;
  hooks.state.user = { id: "A", username: "alice", display_name: "Alice" };
  return { ...hooks, requests, ids };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));
const message = (id) => ({ id, conversation_id: "conversation", sender_id: "B", sender: { id: "B", display_name: "Bob" }, content: `Mensagem ${id}`, client_message_id: `uuid-${id}`, created_at: "2026-11-27T12:00:00Z" });
const results = [];

async function test(name, action) {
  await action();
  results.push({ name, passed: true });
  console.log(`OK ${name}`);
}

await test("HTTP de usuário anterior é descartado após troca de sessão", async () => {
  const f = fixture();
  const pending = f.api("/api/chat/conversations");
  f.state.token = "session-B";
  f.state.sessionGeneration += 1;
  f.requests[0].respond({ conversations: [{ id: "conversa-privada-de-A" }] });
  await assert.rejects(pending, (error) => error.cancelled === true);
  assert.equal(f.state.conversations.size, 0);
});

await test("Geração impede resposta antiga mesmo se token tiver o mesmo valor", async () => {
  const f = fixture();
  const pending = f.api("/api/chat/conversations");
  f.state.sessionGeneration += 1;
  f.requests[0].respond({ conversations: [{ id: "privada" }] });
  await assert.rejects(pending, (error) => error.cancelled === true);
});

await test("Login não transmite Bearer da sessão anterior", async () => {
  const f = fixture();
  const pending = f.api("/api/auth/login", { method: "POST", body: { username: "bob", password: "senha-sintetica" }, auth: false });
  assert.equal(f.requests[0].options.headers.Authorization, undefined);
  f.requests[0].respond({ access_token: "session-B" });
  assert.equal((await pending).access_token, "session-B");
});

await test("Novo ready recupera 150 mensagens após resposta HTTP antiga em voo", async () => {
  const f = fixture();
  f.state.loaded.add("conversation");
  f.state.lastSynced.set("conversation", 10);
  const oldRequest = f.syncConversation("conversation");
  assert.match(f.requests[0].url, /after=10/);
  const recovery = f.syncConversation("conversation", { fresh: true });
  assert.equal(f.requests.length, 1, "A recuperação deve aguardar o snapshot anterior.");
  // Enquanto o HTTP velho atrasa, o novo WebSocket já recebe a mensagem 161.
  f.mergeMessage(message(161), true);
  assert.equal(f.state.lastSynced.get("conversation"), 10, "Evento ao vivo não pode pular a lacuna do histórico.");
  f.requests[0].respond({ messages: [message(11)], has_more: false });
  await oldRequest;
  await settle();
  assert.equal(f.requests.length, 2, "Novo ready precisa de nova consulta, mesmo depois de aguardar a antiga.");
  assert.match(f.requests[1].url, /after=11/);
  f.requests[1].respond({ messages: Array.from({ length: 100 }, (_, i) => message(12 + i)), has_more: true });
  await settle();
  assert.equal(f.requests.length, 3);
  assert.match(f.requests[2].url, /after=111/);
  f.requests[2].respond({ messages: Array.from({ length: 50 }, (_, i) => message(112 + i)), has_more: false });
  await recovery;
  const map = f.state.messages.get("conversation");
  assert.equal(map.size, 151, "151 IDs únicos incluem 1 mensagem antiga e 150 recuperadas.");
  for (let id = 11; id <= 161; id += 1) assert.ok(map.has(id), `Mensagem ${id} ausente`);
  assert.equal(f.state.lastSynced.get("conversation"), 161);
  assert.equal(f.state.syncTasks.size, 0);
});

await test("Conclusão antiga não apaga tarefa da sessão nova", async () => {
  const f = fixture();
  f.state.loaded.add("conversation");
  f.state.lastSynced.set("conversation", 0);
  const old = f.syncConversation("conversation");
  const expectedRejection = assert.rejects(old, (error) => error.cancelled === true);
  f.state.token = "session-B";
  f.state.sessionGeneration += 1;
  f.state.syncTasks.clear();
  const current = f.syncConversation("conversation");
  const taskOfNewSession = f.state.syncTasks.get("conversation");
  f.requests[0].respond({ messages: [message(1)], has_more: false });
  await expectedRejection;
  assert.equal(f.state.syncTasks.get("conversation"), taskOfNewSession);
  assert.equal(f.state.messages.size, 0);
  f.requests[1].respond({ messages: [message(2)], has_more: false });
  await current;
  assert.equal(f.state.messages.get("conversation").has(1), false);
  assert.equal(f.state.messages.get("conversation").has(2), true);
});

await test("Confirmação e evento repetidos exibem um único ID", async () => {
  const f = fixture();
  f.mergeMessage(message(5), true);
  f.mergeMessage(message(5), false);
  f.mergeMessage(message(5), true);
  assert.equal(f.state.messages.get("conversation").size, 1);
  assert.equal(f.state.unread.get("conversation"), 1);
});

const outputFlag = process.argv.indexOf("--output");
if (outputFlag !== -1) {
  const target = path.resolve(process.argv[outputFlag + 1]);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, JSON.stringify({
    executed_at: new Date().toISOString(), passed: true,
    scope: "Lógica real de frontend em VM Node, DOM mínimo e HTTP controlado; sem validação visual ou navegador.",
    checks: results,
  }, null, 2));
}
console.log(`${results.length} testes de estado do cliente aprovados.`);
