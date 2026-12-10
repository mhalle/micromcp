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
// ui/ requests a scenario cares about (a value, {error}, or a promise), `hostContext` and
// `hostCapabilities` are the host's, and `base` gives the page a <base href>.
function bridge(answer, {route = "django_http", modes = null, host: hostAnswer = null,
                         hostContext = undefined, hostCapabilities = {}, base = null,
                         baseTarget = null, frames = []} = {}) {
  const listeners = [], calls = [], sent = [], scrolled = [], waits = [];
  const dom = {document: [], capture: [], bubble: []};      // click and auxclick listeners
  const host = {
    postMessage(m) {
      if (m.method) sent.push([m.method, m.params]);
      if (m.id === undefined || !m.method) return;                // notifications, replies
      const reply = result => Promise.resolve(result).then(r =>
        listeners.forEach(fn => fn({source: host, data: r && r.error
          ? {jsonrpc: "2.0", id: m.id, error: r.error} : {jsonrpc: "2.0", id: m.id, result: r}})));
      if (m.method === "ui/initialize") return reply({hostCapabilities, hostContext});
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
  const statusEl = {textContent: ""};
  const window = {
    parent: host, innerWidth: 300,
    addEventListener(type, fn, capture) {
      if (type === "message") listeners.push(fn);
      else if (type === "click" || type === "auxclick") dom[capture ? "capture" : "bubble"].push([type, fn]);
    },
    removeEventListener(type, fn) {
      dom.bubble = dom.bubble.filter(l => !(l[0] === type && l[1] === fn));
    },
  };
  const document = {
    readyState: "complete", title: "t", documentElement: el(), body: el(),
    baseURI: base || "http://host.invalid/devhost",       // a srcdoc page inherits its host's
    addEventListener: (type, fn) => { if (type === "click") dom.document.push([type, fn]); },
    querySelectorAll: sel => sel === "iframe[name]"
      ? frames.map(name => ({getAttribute: () => name})) : [],
    getElementById: id => ({scrollIntoView: () => scrolled.push(id)}),
    querySelector: sel => sel.includes("mcp-route") ? {content: route}
      : sel.includes("mcp-display-modes") && modes ? {content: modes}
      : sel === "[data-mcp-status]" ? statusEl
      : sel === "base[href]" && base ? {}
      : sel === "base[target]" && baseTarget ? {getAttribute: () => baseTarget} : null,
  };
  // Timers of a second or more are the bridge's request timeouts: recorded, so a scenario can
  // see how long the bridge would wait.
  const timer = (fn, ms) => { if (ms >= 1000) waits.push(ms); return setTimeout(fn, ms); };
  const context = vm.createContext({
    window, document, console, setTimeout: timer, clearTimeout, Promise, URL, URLSearchParams,
    FormData, Headers, Request, Response, Event, EventTarget, MessageEvent, CloseEvent,
    CustomEvent, DOMException, ResizeObserver: class { observe() {} },
  });
  vm.runInContext(source, context);
  const notifyApp = (method, params) =>
    listeners.forEach(fn => fn({source: host, data: {jsonrpc: "2.0", method, params}}));
  // A click on a link with these attributes, dispatched as a browser does: window on the way
  // down, then `page` (a handler of the page's, wherever it sits), document, and window on the
  // way up. Returns whether the bridge prevented the default action.
  const click = (attrs, {type = "click", button = 0, tag = "a", editable = false, page = null} = {}) => {
    const a = {nodeType: 1, localName: tag, isContentEditable: editable,
               hasAttribute: k => k in attrs, getAttribute: k => k in attrs ? attrs[k] : null,
               hasAttributeNS: () => false, getAttributeNS: () => null};
    let byPage = false;
    const e = {type, button, defaultPrevented: false, target: {closest: () => null},
               composedPath: () => [a, document, window],
               preventDefault() { this.defaultPrevented = true; }};
    for (const [t, fn] of dom.capture.slice()) if (t === type) fn(e);
    if (page) { page(e); byPage = e.defaultPrevented; }
    for (const [t, fn] of dom.document.slice()) if (t === type) fn(e);
    for (const [t, fn] of dom.bubble.slice()) if (t === type) fn(e);
    return e.defaultPrevented && !byPage;
  };
  return {mcp: window.mcp, calls, sent, notifyApp, click, scrolled, statusEl, waits,
          root: document.documentElement};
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
  const b = bridge(() => ({}), {hostCapabilities: {openLinks: {}},
    host: (method, p) => method !== "ui/open-link" ? null
      : p.url.includes("denied") ? {error: {code: -32000, message: "Link opening denied by user"}}
      : p.url.includes("silent") ? new Promise(() => {}) : {}});
  await b.mcp.ready;
  const out = {}, events = [];
  b.mcp.on("mcp:link", e => events.push([e.outcome, e.url]));
  out.ok = [await b.mcp.openLink("https://example.com/a b"), await b.mcp.openLink("http://example.com/plain")];
  out.denied = await b.mcp.openLink("https://example.com/denied");
  out.refused = [];
  for (const url of ["/relative", "//example.com/x", "javascript:alert(1)", "mailto:a@example.com",
                     "ftp://example.com/x", "https://user:pw@example.com/"]) {
    try { await b.mcp.openLink(url); out.refused.push("accepted"); } catch (e) { out.refused.push(e.name); }
  }
  for (let i = 0; i < 3; i++) b.mcp.openLink("https://example.com/silent");   // one request, not three
  out.again = await b.mcp.openLink("https://example.com/a b");   // answered: a new request
  const prevent = e => e.preventDefault();
  out.clicks = {
    https: b.click({href: "https://example.com/c1"}),
    httpUpper: b.click({href: "HTTP://Example.com/c2"}),
    leadingSpace: b.click({href: " https://example.com/c3"}),
    oneSlash: b.click({href: "https:/example.com/c4"}),
    protocolRelative: b.click({href: "//example.com/c5"}),
    hypermediaAttrUnhandled: b.click({href: "https://example.com/c6", "hx-x": ""}),
    download: b.click({href: "https://example.com/c7", download: ""}),
    area: b.click({href: "https://example.com/c8"}, {tag: "area"}),
    middle: b.click({href: "https://example.com/c9"}, {type: "auxclick", button: 1}),
    right: b.click({href: "https://example.com/no1"}, {type: "auxclick", button: 2}),
    pagePrevented: b.click({href: "https://example.com/no2"}, {page: prevent}),
    editable: b.click({href: "https://example.com/no3"}, {editable: true}),
    relative: b.click({href: "/app/x"}),
    mailto: b.click({href: "mailto:a@example.com"}),
    notALink: b.click({href: "https://example.com/no4"}, {tag: "span"}),
    fragment: b.click({href: "#part%201"}),
    malformed: b.click({href: "https://:bad/"}),
  };
  out.malformedStatus = b.statusEl.textContent;
  // A link the frame would follow itself, to a page that is not the widget: stopped.
  out.replacing = {
    relative: b.click({href: "/app/y"}),
    empty: b.click({href: ""}),
    dataPage: b.click({href: "data:text/html,<p>x</p>"}),
    blobPage: b.click({href: "blob:null/1234"}),
    aboutBlank: b.click({href: "about:blank"}),
    targetSelf: b.click({href: "/app/z", target: "_self"}),
  };
  out.replacingStatus = b.statusEl.textContent;
  // ... and left alone where the frame stays: downloads, other windows, middle clicks,
  // and schemes the browser hands elsewhere.
  out.notReplacing = {
    relativeDownload: b.click({href: "/export.csv", download: ""}),
    dataDownload: b.click({href: "data:text/csv,a,b", download: "x.csv"}),
    relativeBlank: b.click({href: "/app/y", target: "_blank"}),
    relativeMiddle: b.click({href: "/app/y"}, {type: "auxclick", button: 1}),
    javascript: b.click({href: "javascript:void 0"}),
    tel: b.click({href: "tel:+15551234"}),
  };
  out.deniedClick = b.click({href: "https://example.com/denied2"});
  for (let i = 0; i < 5; i++) await tick();
  out.deniedStatus = b.statusEl.textContent;
  out.scrolled = b.scrolled;
  out.events = events;
  out.sent = b.sent.filter(m => m[0] === "ui/open-link").map(m => m[1].url);
  // A link aimed at a frame of the page's own goes there, https or not; one aimed at a name
  // nothing in the page carries is a new window. <base target> counts as the link's own.
  const framed = bridge(() => ({}), {frames: ["inner"], baseTarget: "_blank"});
  await framed.mcp.ready;
  out.framed = {httpsIntoFrame: framed.click({href: "https://example.com/f1", target: "inner"}),
                relativeIntoFrame: framed.click({href: "/f2", target: "inner"}),
                httpsUnknownName: framed.click({href: "https://example.com/f3", target: "other"}),
                relativeUnderBaseBlank: framed.click({href: "/f4"})};
  // How long a link waits: two minutes where the host declared openLinks, ten seconds where not.
  const bare = bridge(() => ({}), {host: m => m === "ui/open-link" ? new Promise(() => {}) : null});
  await bare.mcp.ready;
  bare.mcp.openLink("https://example.com/w");
  await tick();
  out.waits = {declared: b.waits.filter(ms => ms === 120000).length > 0,
               undeclared: bare.waits.filter(ms => ms >= 1000).slice(1)};
  // A relative link is the widget's own unless the page has a <base href> that takes it out.
  const based = bridge(() => ({}), {base: "https://cdn.example.com/app/"});
  await based.mcp.ready;
  out.based = [based.click({href: "docs/page"}), based.click({href: "#top"})];
  for (let i = 0; i < 5; i++) await tick();
  out.basedSent = based.sent.filter(m => m[0] === "ui/open-link").map(m => m[1].url);
  return out;
}

async function displayModes() {
  const out = {};
  const grant = (method, p) => method === "ui/request-display-mode" ? {mode: p.mode} : null;
  // A page that declared nothing, in a host that says nothing: inline, and it stays there.
  let b = bridge(() => ({}));
  await b.mcp.ready;
  out.plain = {declared: b.sent[0][1].appCapabilities.availableDisplayModes,
               displayModes: b.mcp.displayModes, frozen: Object.isFrozen(b.mcp.displayModes),
               mode: b.mcp.displayMode, attr: b.root.attrs["data-mcp-display-mode"]};
  try { await b.mcp.requestDisplayMode("fullscreen"); out.undeclared = "accepted"; }
  catch (e) { out.undeclared = e.name; }
  // Declared, and granted by the host. inline is declared whatever the page listed.
  b = bridge(() => ({}), {modes: "pip fullscreen bogus fullscreen", host: grant,
                          hostContext: {displayMode: "inline", containerDimensions: {maxHeight: 300},
                                        availableDisplayModes: ["inline", "fullscreen"]}});
  await b.mcp.ready;
  const seen = [];
  b.mcp.on("ui/notifications/host-context-changed", p => seen.push(p.displayMode));
  out.declared = b.sent[0][1].appCapabilities.availableDisplayModes;
  try { await b.mcp.requestDisplayMode("huge"); out.unknown = "accepted"; }
  catch (e) { out.unknown = e.name + (/^display modes are/.test(e.message) ? " (unknown)" : ""); }
  out.before = [b.mcp.displayMode, b.root.style.maxHeight];
  out.granted = await b.mcp.requestDisplayMode("fullscreen");
  // The inline view's height cap does not follow the widget into fullscreen.
  out.after = [b.mcp.displayMode, b.root.attrs["data-mcp-display-mode"], b.root.style.maxHeight];
  // pip is declared but the host does not offer it: the current mode, and nothing sent.
  out.notOffered = await b.mcp.requestDisplayMode("pip");
  out.requests = b.sent.filter(m => m[0] === "ui/request-display-mode").map(m => m[1].mode);
  // The user leaves fullscreen with the host's own control: merged, applied, and passed on.
  b.notifyApp("ui/notifications/host-context-changed", {displayMode: "inline"});
  out.hostChanged = [b.mcp.displayMode, b.root.attrs["data-mcp-display-mode"], b.root.style.maxHeight,
                     b.mcp.hostContext.availableDisplayModes.length, seen.slice()];
  b.notifyApp("ui/notifications/host-context-changed", {containerDimensions: {width: 400}});
  out.capCleared = b.root.style.maxHeight;
  b.notifyApp("ui/notifications/host-context-changed", {displayMode: "theatre"});
  b.notifyApp("ui/notifications/host-context-changed", "junk");
  out.unknownFromHost = [b.mcp.displayMode, b.root.attrs["data-mcp-display-mode"],
                         Object.keys(b.mcp.hostContext).includes("0")];
  // Hosts that decline, fail, or answer with a mode the page never declared: nothing changes.
  out.unmoved = {};
  for (const [name, reply] of Object.entries({
    declined: {mode: "inline"}, failed: {error: {code: -32601, message: "Method not found"}},
    undeclaredAnswer: {mode: "pip"}, garbage: {mode: 7}})) {
    b = bridge(() => ({}), {modes: "inline fullscreen",
                            host: method => method === "ui/request-display-mode" ? reply : null});
    await b.mcp.ready;
    out.unmoved[name] = [await b.mcp.requestDisplayMode("fullscreen"), b.mcp.displayMode];
  }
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
