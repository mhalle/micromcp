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
// is `answer(name, args)`: a value, or a promise the scenario resolves later. Every
// other request is answered by `host(method, params)`, a result or {error}, and
// recorded in `requests`; `modes` is what the page's display-modes meta says.
function bridge(answer, {route = "django_http", hostContext = null, modes = null,
                         initError = null, host: hostAnswer = () => ({})} = {}) {
  const listeners = [], calls = [], requests = [], winListeners = {};
  const deliver = data => listeners.forEach(fn => fn({source: host, data}));
  const host = {
    postMessage(m) {
      if (m.id === undefined || !m.method) return;                // notifications, replies
      const reply = result => Promise.resolve(result).then(r => deliver(r && r.error
        ? {jsonrpc: "2.0", id: m.id, error: r.error} : {jsonrpc: "2.0", id: m.id, result: r}));
      requests.push([m.method, m.params]);
      if (m.method === "ui/initialize")
        return reply(initError ? {error: initError} : {hostCapabilities: {}, hostContext});
      if (m.method === "tools/call") {
        calls.push([m.params.name, m.params.arguments]);
        return reply(answer(m.params.name, m.params.arguments));
      }
      reply(hostAnswer(m.method, m.params));
    },
  };
  const el = () => ({style: {setProperty() {}}, getBoundingClientRect: () => ({height: 10}),
                     dispatchEvent() {}});
  const window = {
    parent: host, innerWidth: 300,
    addEventListener: (type, fn) => {
      if (type === "message") listeners.push(fn);
      else (winListeners[type] ||= []).push(fn);
    },
  };
  const document = {
    readyState: "complete", title: "t", documentElement: el(), body: el(),
    addEventListener() {}, querySelectorAll: () => [],
    querySelector: sel => sel.includes("mcp-route") ? {content: route}
      : sel.includes("mcp-display-modes") && modes ? {content: modes} : null,
  };
  const context = vm.createContext({
    window, document, console, setTimeout, clearTimeout, Promise, URL, URLSearchParams,
    FormData, Headers, Request, Response, Event, EventTarget, MessageEvent, CloseEvent,
    CustomEvent, DOMException, ResizeObserver: class { observe() {} },
  });
  vm.runInContext(source, context);
  // A click that reaches window, on an element inside an <a> whose href attribute is
  // `href` (null: no link), as a page left it: prevented or not. Its resolved .href is
  // what a srcdoc frame gives, against the host page's URL.
  const click = (href, {button = 0, prevented = false} = {}) => {
    const link = href === null ? null : {getAttribute: n => n === "href" ? href : null,
                                         href: new URL(href, "http://host.example/chat").href};
    const e = {type: "click", button, defaultPrevented: prevented,
               target: {closest: sel => sel === "a[href]" ? link : null},
               preventDefault() { this.defaultPrevented = true; }};
    for (const fn of winListeners.click || []) fn(e);
    return e.defaultPrevented;
  };
  const notify = (method, params) => deliver({jsonrpc: "2.0", method, params});
  return {mcp: window.mcp, calls, requests, click, notify, root: document.documentElement};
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
  const b = bridge(() => ({}), {host: (method, p) => method !== "ui/open-link" ? {}
    : p.url.includes("denied") ? {error: {code: -32000, message: "denied by user"}} : {}});
  await b.mcp.ready;
  const events = [];
  b.mcp.on("mcp:link", e => events.push([e.outcome, e.url]));
  const out = {
    direct: await b.mcp.openLink(new URL("https://example.com/a b")),
    denied: await b.mcp.openLink("https://example.com/denied"),
    clicks: {
      https: b.click("https://example.com/c"),
      http: b.click("HTTP://example.com/d"),
      prevented: b.click("https://example.com/e", {prevented: true}),
      rightButton: b.click("https://example.com/f", {button: 2}),
      otherScheme: b.click("mailto:x@example.com"),
      fragment: b.click("#top"),
      bareHash: b.click("#"),
      relative: b.click("page2"),
      notALink: b.click(null),
    },
  };
  for (let i = 0; i < 5; i++) await tick();
  out.sent = b.requests.filter(r => r[0] === "ui/open-link").map(r => r[1].url);
  out.events = events;
  // A failed handshake: the link resolves to its error, and nothing is left unhandled.
  const failed = bridge(() => ({}), {initError: {code: -32000, message: "no"}});
  const stray = [];
  const onStray = r => stray.push(String(r));
  process.on("unhandledRejection", onStray);
  const clicked = failed.click("https://example.com/x");
  out.afterFailedHandshake = [clicked, await failed.mcp.openLink("https://example.com/y"),
                              await failed.mcp.say("hello")];
  for (let i = 0; i < 5; i++) await tick();
  process.off("unhandledRejection", onStray);
  out.stray = stray;
  return out;
}

async function displayModes() {
  const out = {};
  const plain = bridge(() => ({}));
  await plain.mcp.ready;
  out.plainDeclared = plain.requests[0][1].appCapabilities.availableDisplayModes;
  const b = bridge(() => ({}), {modes: "fullscreen pip",
    hostContext: {displayMode: "inline", theme: "dark", containerDimensions: {maxHeight: 300}},
    host: (method, p) => method === "ui/request-display-mode"
      ? (p.mode === "pip" ? {error: {code: -32000, message: "no"}}
         : p.mode === "inline" ? {mode: b.mcp.hostContext.displayMode} : {mode: p.mode}) : {}});
  await b.mcp.ready;
  out.declared = b.requests[0][1].appCapabilities.availableDisplayModes;
  out.before = [b.mcp.hostContext.displayMode, b.root.style.maxHeight];
  out.granted = await b.mcp.requestDisplayMode("fullscreen");
  out.after = [b.mcp.hostContext.displayMode, b.root.style.maxHeight, b.mcp.hostContext.theme];
  out.declined = await b.mcp.requestDisplayMode("inline");     // this host declines inline
  try { await b.mcp.requestDisplayMode("pip"); out.refused = "resolved"; }
  catch (e) { out.refused = "rejected"; }
  out.afterRefusal = b.mcp.hostContext.displayMode;
  return out;
}

async function hostContextUpdates() {
  const b = bridge(() => ({}), {hostContext: {theme: "light", displayMode: "inline",
                                              containerDimensions: {maxHeight: 300}}});
  await b.mcp.ready;
  const heard = [];
  b.mcp.on("ui/notifications/host-context-changed", p => heard.push(Object.keys(p)));
  b.notify("ui/notifications/host-context-changed", {theme: "dark"});
  const merged = {...b.mcp.hostContext};
  b.notify("ui/notifications/host-context-changed", {displayMode: "fullscreen"});
  const full = [b.mcp.hostContext.displayMode, b.root.style.maxHeight];
  b.notify("ui/notifications/host-context-changed", {displayMode: "inline"});
  const back = b.root.style.maxHeight;
  return {merged, full, back, heard};
}

(async () => {
  const out = {};
  for (const [name, fn] of Object.entries({closedWhileConnecting, fetchForms, links,
                                           displayModes, hostContextUpdates})) {
    try { out[name] = await fn(); } catch (e) { out[name] = "crashed: " + (e && e.stack || e); }
  }
  console.log(JSON.stringify(out));
  process.exit(0);
})();
