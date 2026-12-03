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
function bridge(answer, {route = "django_http"} = {}) {
  const listeners = [], calls = [];
  const host = {
    postMessage(m) {
      if (m.id === undefined || !m.method) return;                // notifications, replies
      const reply = result => Promise.resolve(result).then(r =>
        listeners.forEach(fn => fn({source: host, data: {jsonrpc: "2.0", id: m.id, result: r}})));
      if (m.method === "ui/initialize") return reply({hostCapabilities: {}});
      if (m.method === "tools/call") {
        calls.push([m.params.name, m.params.arguments]);
        return reply(answer(m.params.name, m.params.arguments));
      }
      reply({});
    },
  };
  const el = () => ({style: {setProperty() {}}, getBoundingClientRect: () => ({height: 10}),
                     dispatchEvent() {}});
  const window = {
    parent: host, innerWidth: 300,
    addEventListener: (type, fn) => { if (type === "message") listeners.push(fn); },
  };
  const document = {
    readyState: "complete", title: "t", documentElement: el(), body: el(),
    addEventListener() {}, querySelectorAll: () => [],
    querySelector: sel => sel.includes("mcp-route") ? {content: route} : null,
  };
  const context = vm.createContext({
    window, document, console, setTimeout, clearTimeout, Promise, URL, URLSearchParams,
    FormData, Headers, Request, Response, Event, EventTarget, MessageEvent, CloseEvent,
    CustomEvent, DOMException, ResizeObserver: class { observe() {} },
  });
  vm.runInContext(source, context);
  return {mcp: window.mcp, calls};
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

(async () => {
  const out = {};
  for (const [name, fn] of Object.entries({closedWhileConnecting, fetchForms})) {
    try { out[name] = await fn(); } catch (e) { out[name] = "crashed: " + (e && e.stack || e); }
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
