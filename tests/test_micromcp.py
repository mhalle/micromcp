"""Exercise micromcp through a real WSGI stack (wsgiref), asserting spec behavior."""
import json, threading, urllib.request, urllib.error
from wsgiref.simple_server import make_server, WSGIRequestHandler
from micromcp import MCP, Server, PROTOCOL, META_VER, META_CAPS
from _helpers import free_port

mcp = MCP("demo", "0.1.0")

@mcp.tool
def severity_breakdown(street: str | None = None, limit: int = 20) -> dict:
    """Count crashes by severity, optionally for one street."""
    return {"street": street or "all", "counts": {"pdo": 7, "injury": 3}, "limit": limit}

@mcp.tool(guards=[lambda p: p is not None])
def protected(x: int) -> dict:
    """Requires a principal."""
    return {"x": x}

@mcp.tool
def boom() -> dict:
    """Always raises."""
    raise ValueError("Crash matching query does not exist.")

@mcp.resource("schema://crash", mime_type="application/json")
def crash_schema() -> str:
    return json.dumps({"fields": ["street", "severity"]})

@mcp.prompt
def summarize(topic: str) -> str:
    """Summarize a topic."""
    return f"Please summarize: {topic}"

def auth(headers):
    tok = headers.get("authorization", "")
    return {"sub": "42"} if tok == "Bearer good" else None

app = Server(mcp, allowed_origins={"https://ok.example"}, authenticate=auth)


class Quiet(WSGIRequestHandler):
    def log_message(self, *a): pass

PORT = free_port()
srv = make_server("127.0.0.1", PORT, app, handler_class=Quiet)
threading.Thread(target=srv.serve_forever, daemon=True).start()


def post(method, params=None, *, hdrs=None, meta=True, name=None, caps=True):
    params = dict(params or {})
    if meta:
        params["_meta"] = {META_VER: PROTOCOL}
        if caps:
            params["_meta"][META_CAPS] = {}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream",
         "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    nm = name if name is not None else (params.get("name") or params.get("uri"))
    if nm: h["Mcp-Name"] = nm
    h.update(hdrs or {})
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/mcp",
                                 data=json.dumps(body).encode(), headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


ok = fail = 0
def check(label, got, want):
    global ok, fail
    good = got == want
    ok, fail = ok + good, fail + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")

print("— happy path —")
s, r = post("tools/list")
names = sorted(t["name"] for t in r["result"]["tools"])
check("tools/list hides guarded tools from anonymous callers", names, ["boom", "severity_breakdown"])
s2, r2 = post("tools/list", hdrs={"Authorization": "Bearer good"})
check("tools/list shows guarded tools to a principal",
      sorted(t["name"] for t in r2["result"]["tools"]), ["boom", "protected", "severity_breakdown"])
sch = [t for t in r["result"]["tools"] if t["name"] == "severity_breakdown"][0]["inputSchema"]
check("schema: str|None -> anyOf", sch["properties"]["street"],
      {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None})
check("schema: int default", sch["properties"]["limit"], {"type": "integer", "default": 20})
check("schema: no required", "required" not in sch, True)
check("docstring -> description",
      [t for t in r["result"]["tools"] if t["name"] == "severity_breakdown"][0]["description"],
      "Count crashes by severity, optionally for one street.")

s, r = post("tools/call", {"name": "severity_breakdown", "arguments": {"street": "Washington"}})
check("tools/call structuredContent", r["result"]["structuredContent"]["street"], "Washington")
check("tools/call text content", json.loads(r["result"]["content"][0]["text"])["counts"]["pdo"], 7)

s, r = post("resources/list")
check("resources/list", r["result"]["resources"][0]["uri"], "schema://crash")
s, r = post("resources/read", {"uri": "schema://crash"})
check("resources/read", json.loads(r["result"]["contents"][0]["text"])["fields"], ["street", "severity"])
s, r = post("prompts/get", {"name": "summarize", "arguments": {"topic": "traffic"}})
check("prompts/get", r["result"]["messages"][0]["content"]["text"], "Please summarize: traffic")

print("— errors are in-band, not transport errors —")
s, r = post("tools/call", {"name": "boom", "arguments": {}})
check("raising tool -> isError", (s, r["result"]["isError"]), (200, True))
check("raising tool -> message", r["result"]["content"][0]["text"],
      "Crash matching query does not exist.")

print("— auth guard —")
s, r = post("tools/call", {"name": "protected", "arguments": {"x": 1}})
check("guard hides the tool from an anonymous call (400/-32602, as if unknown)",
      (s, r["error"]["code"], r["error"]["message"]), (400, -32602, "Unknown tool: protected"))
s, r = post("tools/call", {"name": "protected", "arguments": {"x": 1}},
            hdrs={"Authorization": "Bearer good"})
check("guard allows principal", r["result"]["structuredContent"], {"x": 1})

print("— spec-mandated validation —")
s, r = post("tools/call", {"name": "severity_breakdown"}, hdrs={"Mcp-Method": "tools/list"})
check("Mcp-Method mismatch -> 400/-32020", (s, r["error"]["code"]), (400, -32020))
s, r = post("tools/call", {"name": "severity_breakdown"}, name="wrong")
check("Mcp-Name mismatch -> 400/-32020", (s, r["error"]["code"]), (400, -32020))
s, r = post("tools/list", hdrs={"MCP-Protocol-Version": "2025-06-18"})
check("version header/body mismatch -> 400", (s, r["error"]["code"]), (400, -32020))
s, r = post("tools/list", meta=False)
check("missing _meta entirely -> -32602 (envelope before headers)", (s, r["error"]["code"]), (400, -32602))
s, r = post("tools/list", caps=False)
check("missing clientCapabilities -> -32602", (s, r["error"]["code"]), (400, -32602))
s, r = post("nope/nope")
check("unknown method -> 404/-32601", (s, r["error"]["code"]), (404, -32601))
s, r = post("tools/call", {"name": "ghost"})
check("unknown tool -> 400/-32602 (404/-32601 is for unknown methods)",
      (s, r["error"]["code"], r["error"]["message"]), (400, -32602, "Unknown tool: ghost"))
s, r = post("tools/list", hdrs={"Origin": "https://evil.example"})
check("bad Origin -> 403", s, 403)
s, r = post("tools/list", hdrs={"Origin": "https://ok.example"})
check("good Origin -> 200", s, 200)

# A handshake-era client must be refused with -32022 and our version list,
# not a header complaint: -32022 is what a dual-era client reads as
# "modern peer", so it reports a real incompatibility instead of guessing.
OLD = {"MCP-Protocol-Version": "2025-11-25"}
for legacy in ("initialize", "ping", "notifications/initialized"):
    s, r = post(legacy, meta=False, hdrs=OLD)
    check(f"{legacy} without the envelope -> -32022", (s, r["error"]["code"]), (400, -32022))
check("refusal advertises our version and names the one asked for",
      post("initialize", meta=False, hdrs=OLD)[1]["error"]["data"],
      {"supported": ["2026-07-28"], "requested": "2025-11-25"})
# Inside a well-formed modern envelope the same names are simply methods this
# revision does not have: 404/-32601, as the transport requires of any
# unimplemented method (and the official conformance suite checks).
for gone in ("initialize", "ping"):
    s, r = post(gone)
    check(f"{gone} in a modern envelope -> 404/-32601", (s, r["error"]["code"]), (404, -32601))
# A missing required envelope field is a malformed request, -32602, not a
# header mismatch: with no body value there is nothing to disagree with.
s, r = post("tools/list", {"_meta": {META_CAPS: {}}}, meta=False)
check("_meta without the protocol version -> 400/-32602", (s, r["error"]["code"]), (400, -32602))

# JSON has no NaN or Infinity, but Python's parser accepts them; a handler must
# never see them (a NaN timeout never expires, a NaN comparison is always false).
for label, v in [("NaN", float("nan")), ("Infinity", float("inf")), ("-Infinity", float("-inf"))]:
    s, r = post("tools/call", {"name": "severity_breakdown", "arguments": {"limit": v}})
    check(f"{label} in a request -> 400/-32700", (s, r["error"]["code"]), (400, -32700))
raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "severity_breakdown", "arguments": {"limit": 7},
                             "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}}).replace(": 7", ": 1e400")
req = urllib.request.Request(f"http://127.0.0.1:{PORT}/mcp", data=raw.encode(), method="POST",
                             headers={"Content-Type": "application/json",
                                      "Accept": "application/json, text/event-stream",
                                      "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/call",
                                      "Mcp-Name": "severity_breakdown"})
try:
    urllib.request.urlopen(req); code = 200
except urllib.error.HTTPError as e:
    code = (e.code, json.loads(e.read())["error"]["code"])
check("a number that overflows to infinity -> 400/-32700", code, (400, -32700))
s, r = post("tools/call", {"name": "severity_breakdown", "arguments": {"limit": 3}})
check("finite numbers are unaffected", s, 200)

req = urllib.request.Request(f"http://127.0.0.1:{PORT}/mcp", method="GET")
try:
    urllib.request.urlopen(req); code = 200
except urllib.error.HTTPError as e:
    code = e.code
check("GET -> 405 (no legacy stream)", code, 405)

print(f"\n{ok} passed, {fail} failed")
srv.shutdown()
raise SystemExit(1 if fail else 0)
