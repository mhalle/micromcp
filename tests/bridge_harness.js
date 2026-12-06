// Runs the MCP Apps bridge (argv[2], the bridge's source) against a fake host in
// Node, and prints what each scenario observed as one JSON object. Driven by
// test_apps.py, which holds the expectations. Each scenario gets a fresh bridge.
"use strict";
const fs = require("fs");
const vm = require("vm");
const source = fs.readFileSync(process.argv[2], "utf8");

if (typeof CloseEvent === "undefined") {        // Node before 23
  globalThis.CloseEvent = class extends Event {
    constructor(type, init = {}) {
      super(type);
      Object.assign(this, {code: init.code, reason: init.reason, wasClean: init.wasClean});
    }
  };
}

// A bridge in its own window, talking to a host whose answer to each tools/call
// is `answer(name, args)`: a value, or a promise the scenario resolves later.
// `modes` is the page's <meta name="mcp-display-modes">; `host(method, params)` answers the
// ui/ requests a scenario cares about (a value, or {error}), and `hostContext` is the host's.
function bridge(answer, {route = "django_http", modes = null, host: hostAnswer = null,
                         hostContext = undefined} = {}) {
  const listeners = [], calls = [], sent = [], clicks = [];
  const host = {
    postMessage(m) {
      if (m.method) sent.push([m.method, m.params]);
      if (m.id === undefined || !m.method) return;                // notifications, replies
      const reply = result => Promise.resolve(result).then(r =>
        listeners.forEach(fn => fn({source: host, data: r && r.error
          ? {jsonrpc: "2.0", id: m.id, error: r.error} : {jsonrpc: "2.0", id: m.id, result: r}})));
      if (m.method === "ui/initialize") return reply({hostCapabilities: {}, hostContext});
      const own = hostAnswer && hostAnswer(m.method, m.params);
      if (own !== undefined && own !== null) return reply(own);
      if (m.method === "tools/call") {
        calls.push([m.params.name, m.params.arguments]);
        return reply(answer(m.params.name, m.params.arguments));
      }
      reply({});
    },
  };
  const el = () => ({style: {setProperty() {}}, getBoundingClientRect: () => ({height: 10}),
                     dispatchEvent() {}, attrs: {},
                     setAttribute(k, v) { this.attrs[k] = v; }});
  const window = {
    parent: host, innerWidth: 300,
    addEventListener: (type, fn) => { if (type === "message") listeners.push(fn); },
  };
  const document = {
    readyState: "complete", title: "t", documentElement: el(), body: el(),
    addEventListener: (type, fn) => { if (type === "click") clicks.push(fn); },
    querySelectorAll: () => [],
    querySelector: sel => sel.includes("mcp-route") ? {content: route}
      : sel.includes("mcp-display-modes") && modes ? {content: modes} : null,
  };
  const context = vm.createContext({
    window, document, console, setTimeout, clearTimeout, Promise, URL, URLSearchParams,
    FormData, Headers, Request, Response, Event, EventTarget, MessageEvent, CloseEvent,
    CustomEvent, DOMException, ResizeObserver: class { observe() {} },
  });
  vm.runInContext(source, context);
  const notifyApp = (method, params) =>
    listeners.forEach(fn => fn({source: host, data: {jsonrpc: "2.0", method, params}}));
  // A click on <a ...attrs>; returns whether the bridge took it (preventDefault).
  const click = (attrs, {prevented = false} = {}) => {
    const a = {attributes: Object.keys(attrs).map(name => ({name})),
               hasAttribute: k => k in attrs, getAttribute: k => attrs[k]};
    const e = {defaultPrevented: prevented, button: 0,
               target: {closest: sel => sel === "a[href]" && "href" in attrs ? a : null},
               preventDefault() { this.defaultPrevented = true; }};
    clicks.forEach(fn => fn(e));
    return e.defaultPrevented && !prevented;
  };
  return {mcp: window.mcp, calls, sent, notifyApp, click, root: document.documentElement};
}

const tick = () => new Promise(r => setTimeout(r, 0));

async function closedWhileConnecting() {
  let open;
  // channel_recv is a long poll the host holds open, as a quiet channel's is.
  const b = bridge(name => name === "channel_open" ? new Promise(r => { open = r; })
    : name === "channel_recv" ? new Promise(() => {}) : {structuredContent: {closed: false}});
  await b.mcp.ready;
  const ws = b.mcp.channel("room"), events = [];
  for (const t of ["open", "close", "error"]) ws.addEventListener(t, () => events.push(t));
  await tick();
  ws.close();
  await tick();
  open({structuredContent: {conn: "c1", frames: [], closed: false}});
  for (let i = 0; i < 5; i++) await tick();
  return {events, readyState: ws.readyState, calls: b.calls.map(c => c[0])};
}

async function fetchForms() {
  const b = bridge(() => ({content: [{type: "text", text: "ok"}]}));
  await b.mcp.ready;
  const out = {};
  await b.mcp.fetch("/app/x", {method: "POST", body: '{"a":1}',
                               headers: [["Content-Type", "application/json"], ["HX-Target", "t"]]});
  out.pairs = b.calls.at(-1)[1];
  await b.mcp.fetch("/app/x", {method: "POST", body: "a=1",
                               headers: new Headers({"fx-request": "true"})});
  out.headers = b.calls.at(-1)[1];
  try {
    await b.mcp.fetch(new Request("http://localhost/app/x", {method: "POST", body: "{}"}));
    out.request = "accepted";
  } catch (e) {
    out.request = e.name;
  }
  return out;
}

async function links() {
  const b = bridge(() => ({}), {host: (method, p) => method !== "ui/open-link" ? null
    : p.url.includes("denied") ? {error: {code: -32000, message: "Link opening denied by user"}} : {}});
  await b.mcp.ready;
  const out = {}, events = [];
  b.mcp.on("mcp:link", e => events.push(e));
  out.ok = await b.mcp.openLink("https://example.com/a b");
  out.denied = await b.mcp.openLink("https://example.com/denied");
  out.refused = [];
  for (const url of ["/relative", "javascript:alert(1)", "mailto:a@example.com", "ftp://example.com/x"]) {
    try { await b.mcp.openLink(url); out.refused.push("accepted"); } catch (e) { out.refused.push(e.name); }
  }
  out.clicks = [b.click({href: "https://example.com/c"}),                 // taken
                b.click({href: "/app/x"}),                                // a relative link: left
                b.click({href: "https://example.com/d", "hx-get": "/x"}), // the library's
                b.click({href: "https://example.com/e", download: ""}),
                b.click({href: "https://example.com/f"}, {prevented: true})];
  for (let i = 0; i < 5; i++) await tick();
  out.events = events;
  out.sent = b.sent.filter(m => m[0] === "ui/open-link").map(m => m[1].url);
  return out;
}

async function displayModes() {
  const out = {};
  // A page that declared nothing: inline only, and asking for more is refused before the host.
  let b = bridge(() => ({}));
  await b.mcp.ready;
  out.defaultDeclared = b.sent[0][1].appCapabilities.availableDisplayModes;
  try { await b.mcp.requestDisplayMode("fullscreen"); out.undeclared = "accepted"; }
  catch (e) { out.undeclared = e.name; }
  try { await b.mcp.requestDisplayMode("huge"); out.unknown = "accepted"; }
  catch (e) { out.unknown = e.name; }
  // Declared, and granted by the host.
  b = bridge(() => ({}), {modes: "inline fullscreen pip bogus",
                          hostContext: {displayMode: "inline", availableDisplayModes: ["inline", "fullscreen"]},
                          host: (method, p) => method === "ui/request-display-mode" ? {mode: p.mode} : null});
  await b.mcp.ready;
  out.declared = b.sent[0][1].appCapabilities.availableDisplayModes;
  out.before = b.mcp.displayMode;
  out.granted = await b.mcp.requestDisplayMode("fullscreen");
  out.after = [b.mcp.displayMode, b.root.attrs["data-mcp-display-mode"]];
  // pip is declared but the host does not offer it: the current mode, and nothing sent.
  out.notOffered = await b.mcp.requestDisplayMode("pip");
  out.requests = b.sent.filter(m => m[0] === "ui/request-display-mode").map(m => m[1].mode);
  // The user leaves fullscreen with the host's own control.
  b.notifyApp("ui/notifications/host-context-changed", {displayMode: "inline"});
  out.hostChanged = [b.mcp.displayMode, b.mcp.hostContext.availableDisplayModes.length];
  // A host that declines answers with the mode still in effect.
  b = bridge(() => ({}), {modes: "inline fullscreen", hostContext: {displayMode: "inline"},
                          host: method => method === "ui/request-display-mode" ? {mode: "inline"} : null});
  await b.mcp.ready;
  out.declined = [await b.mcp.requestDisplayMode("fullscreen"), b.mcp.displayMode];
  return out;
}

(async () => {
  const out = {};
  for (const [name, fn] of Object.entries({closedWhileConnecting, fetchForms, links, displayModes})) {
    try { out[name] = await fn(); } catch (e) { out[name] = "crashed: " + (e && e.stack || e); }
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
