"""The core seams adapters build on (docs/design/django.md, section 10),
checked from the specification, on both transports where a seam applies:

- 10.1 a supplied principal: `prepare`/`handle` take `principal=`, used
  exactly as if `authenticate` had returned it, and `authenticate` is then
  not called;
- 10.2 `thread_scope=`: a context manager entered and exited on the worker
  thread around every callable the server offloads;
- 10.3 `QueueRunner(wait=)`: a client that cannot take a task gets the
  queued job's result, polled for without holding a worker thread.
- 10.4 `input_schema=` on a tool: the schema is the one given, and the
  arguments reach the handler as the JSON the client sent.

A small in-memory queue, `FakeQueue`, subclasses `QueueRunner`; the test
plays its worker by setting each job's `JobState`. No Django, no Celery
(their two constructor checks skip without them)."""
import asyncio
import concurrent.futures
import contextlib
import functools
import io
import json
import logging
import math
import sys
import threading
import time
from typing import TypedDict

# Root names only: the suite also runs against the one-file bundle.
import micromcp
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, Error, JobState,
                      MemoryTaskStore, Principal, QueueRunner, Server, TaskRecord, TaskRunner,
                      Unauthorized)

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")


def raises(fn, exc):
    try:
        fn()
    except exc as e:
        return type(e).__name__
    except Exception as e:  # noqa: BLE001 - the test reports the wrong type
        return f"wrong: {type(e).__name__}: {e}"
    return None


def skip(label, why):
    print(f"  SKIP  {label} ({why})")


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


CAPTURE = Capture()
logging.getLogger("micromcp").addHandler(CAPTURE)
logging.getLogger("micromcp").setLevel(logging.DEBUG)
logging.getLogger("micromcp").propagate = False


def errors_logged(since):
    """How many ERROR (or worse) lines were logged since `since`."""
    return sum(r.levelno >= logging.ERROR for r in CAPTURE.records[since:])


def until(pred, limit=30.0):
    """Poll `pred` until it is true or `limit` seconds pass; its last value.
    The limit only guards against hanging: a slow machine may need seconds."""
    end = time.monotonic() + limit
    while True:
        v = pred()
        if v or time.monotonic() > end:
            return v
        time.sleep(0.005)


SECRET = "a-test-secret-of-plenty-of-bytes-for-hmac"
LEGACY = "2025-11-25"


# ── requests in the 2026-07-28 envelope, or of the 2025 era ─────────────────
def request(method, params=None, *, declare=False, legacy=False, token=None, rid=1):
    params = dict(params or {})
    hdrs = {"content-type": "application/json", "accept": "application/json"}
    if legacy:
        hdrs["mcp-protocol-version"] = LEGACY
    else:
        caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
        params["_meta"] = {META_VER: PROTOCOL, META_CAPS: caps}
        hdrs.update({"mcp-protocol-version": PROTOCOL, "mcp-method": method})
        name = params.get("taskId") or params.get("name") or params.get("uri")
        if name is not None:
            hdrs["mcp-name"] = name
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    return hdrs, json.dumps(body).encode()


class WsgiClient:
    def __init__(self, app):
        self.app = app

    def send(self, hdrs, raw):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/", "CONTENT_LENGTH": str(len(raw)),
               "wsgi.input": io.BytesIO(raw)}
        for k, v in hdrs.items():
            key = k.upper().replace("-", "_")
            env[key if key == "CONTENT_TYPE" else "HTTP_" + key] = v
        box = {}

        def start(status, headers):
            box["s"], box["h"] = int(status.split()[0]), {k.lower(): v for k, v in headers}
        data = b"".join(self.app(env, start))
        return box["s"], box["h"], data


class AsgiClient:
    """One long-lived loop in a thread, as uvicorn runs: tasks outlive requests."""

    def __init__(self, app):
        self.app = app
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def send(self, hdrs, raw):
        async def go():
            scope = {"type": "http", "method": "POST", "path": "/",
                     "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()]}
            given = False

            async def receive():
                nonlocal given
                if not given:
                    given = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                await asyncio.sleep(3600)
            msgs = []

            async def send(m):
                msgs.append(m)
            await self.app(scope, receive, send)
            return (msgs[0]["status"], {k.decode(): v.decode() for k, v in msgs[0]["headers"]},
                    b"".join(m.get("body", b"") for m in msgs[1:]))
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(120)


def rpc(client, method, params=None, **k):
    status, hdrs, data = client.send(*request(method, params, **k))
    return status, (json.loads(data) if data else None), hdrs


def result(reply):
    return (reply[1] or {}).get("result")


def error(reply):
    e = (reply[1] or {}).get("error") or {}
    return reply[0], e.get("code"), e.get("message")


def call(client, tool, args=None, **k):
    reply = rpc(client, "tools/call", {"name": tool, "arguments": args or {}}, **k)
    return result(reply) or reply[1]


def wait_task(client, tid, limit=30.0):
    end = time.monotonic() + limit
    while True:
        r = result(rpc(client, "tasks/get", {"taskId": tid}, declare=True)) or {}
        if r.get("status") in ("completed", "failed", "cancelled") or time.monotonic() > end:
            return r
        time.sleep(0.01)


# A loop of our own for calling `prepare` and `handle` directly.
LOOP = asyncio.new_event_loop()
threading.Thread(target=LOOP.run_forever, daemon=True).start()


def run(coro):
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(120)


def answer(reply):
    """(status, payload, lowercase headers) of what `handle` returned."""
    status, payload = reply
    return status, payload, {k.lower(): v for k, v in getattr(reply, "headers", ())}


def handle(app, hdrs, raw, http_method="POST", **k):
    return answer(run(app.handle(http_method, hdrs, raw, **k)))


def handle_call(app, tool, args=None, *, rk=None, **k):
    return handle(app, *request("tools/call", {"name": tool, "arguments": args or {}},
                                **(rk or {})), **k)


def structured(reply):
    return ((reply[1] or {}).get("result") or {}).get("structuredContent")


# ═════════════════════════════════════════════════════════════════════════════
# 10.1 A supplied principal
# ═════════════════════════════════════════════════════════════════════════════
class Who(dict):
    """A principal an adapter builds: JSON, with its framework's user beside it."""

    user = None


AUTH_CALLS: list = []
GUARD_SAW: list = []


def counting_authenticate(headers):
    AUTH_CALLS.append(1)
    return {"sub": "from-authenticate"}


def returning(value):
    """An authenticate that returns `value`, as the supplied one is to be used."""
    def authenticate(headers):
        return value
    return authenticate


def seams_mcp():
    mcp = MCP("seams", "1")

    @mcp.tool()
    def whoami(who: Principal) -> dict:
        """The principal, as the handler receives it."""
        return {"who": who}

    def record(who):
        GUARD_SAW.append(who)
        return who is not None

    @mcp.tool(guards=[record])
    def members(who: Principal) -> dict:
        """Only for a caller with a principal."""
        return {"ok": True}

    return mcp


MCP_10_1 = seams_mcp()
NO_TOOL = ("tools/call", {"name": "whoami", "arguments": {}})


def section_10_1(Srv):
    T = f"[{Srv.__name__}] "
    authed = Srv(MCP_10_1, authenticate=counting_authenticate)
    bare = Srv(MCP_10_1)

    print(f"{T}10.1: a supplied principal reaches the handler and the guards")
    AUTH_CALLS[:] = []
    r = handle_call(authed, "whoami", principal={"sub": "alice"})
    check(T + "a supplied principal reaches a Principal parameter",
          (r[0], structured(r)), (200, {"who": {"sub": "alice"}}))
    check(T + "  and authenticate= was not called", len(AUTH_CALLS), 0)
    r = handle_call(authed, "whoami")
    check(T + "without principal=, authenticate= is called and its value used",
          (structured(r), len(AUTH_CALLS)), ({"who": {"sub": "from-authenticate"}}, 1))
    AUTH_CALLS[:] = []
    who = Who(sub="bob")
    GUARD_SAW[:] = []
    r = handle_call(authed, "members", principal=who)
    check(T + "a guard receives the very object supplied",
          (r[0], len(GUARD_SAW) >= 1 and all(x is who for x in GUARD_SAW)), (200, True))
    check(T + "  authenticate= still not called", len(AUTH_CALLS), 0)
    r = handle_call(authed, "whoami", principal=None)
    check(T + "principal=None is an anonymous caller (the handler sees None)",
          (r[0], structured(r)), (200, {"who": None}))
    check(T + "  and authenticate= was not called for it", len(AUTH_CALLS), 0)
    GUARD_SAW[:] = []
    anon = handle_call(authed, "members", principal=None)
    check(T + "principal=None: a guard sees None and denies, as for an anonymous caller",
          (anon[0], GUARD_SAW[:1]), (handle_call(bare, "members")[0], [None]))
    check(T + "  (a denied tool is not 200)", anon[0] != 200, True)
    r = handle_call(authed, "whoami", principal="carol")
    check(T + "anything else is the principal (a str here)", structured(r), {"who": "carol"})
    check(T + "  authenticate= not called for any of them", len(AUTH_CALLS), 0)

    print(f"{T}10.1: it works on a server built without authenticate=")
    r = handle_call(bare, "whoami", principal={"sub": "dave"})
    check(T + "the principal reaches the handler", structured(r), {"who": {"sub": "dave"}})
    r = handle_call(bare, "whoami")
    check(T + "  control: without one the caller is anonymous", structured(r), {"who": None})
    r = handle_call(bare, "whoami", principal=Unauthorized(scope="read"))
    check(T + "  a supplied Unauthorized is a 401 there too", r[0], 401)

    print(f"{T}10.1: an Unauthorized is answered as if authenticate had returned it")
    for label, make in (("Unauthorized()", lambda: Unauthorized(scope="read")),
                        ("Unauthorized.invalid()", lambda: Unauthorized.invalid()),
                        ("Unauthorized.insufficient_scope()",
                         lambda: Unauthorized.insufficient_scope("a:write")),
                        ("another Error", lambda: Error(-32050, "go away", 418))):
        e = make()
        AUTH_CALLS[:] = []
        got = handle_call(authed, "whoami", principal=e)
        want = handle_call(Srv(MCP_10_1, authenticate=returning(e)), "whoami")
        check(T + f"{label}: the same status, body, and challenge as authenticate's",
              got, want)
        check(T + f"  {label}: authenticate= not called", len(AUTH_CALLS), 0)
    r = handle_call(authed, "whoami", principal=Unauthorized(scope="read"))
    check(T + "Unauthorized: 401 with a Bearer challenge naming the scope",
          (r[0], r[1]["error"]["code"], r[2].get("www-authenticate", "").startswith("Bearer"),
           'scope="read"' in r[2].get("www-authenticate", "")), (401, 401, True, True))
    r = handle_call(authed, "whoami", principal=Unauthorized.insufficient_scope("a:write"))
    check(T + "insufficient_scope: 403 with an insufficient_scope challenge",
          (r[0], r[1]["error"]["code"],
           'error="insufficient_scope"' in r[2].get("www-authenticate", "")), (403, 403, True))
    rm = Srv(MCP_10_1, resource_metadata={"resource": "https://seams.example/mcp"})
    r = handle_call(rm, "whoami", principal=Unauthorized())
    check(T + "the challenge names the server's metadata document",
          "https://seams.example/.well-known/oauth-protected-resource/mcp"
          in r[2].get("www-authenticate", ""), True)

    print(f"{T}10.1: an exception that is not an Error is the logged 500")
    for label, value in (("a RuntimeError instance", RuntimeError("secret detail")),
                         ("the class ValueError", ValueError),
                         ("a KeyboardInterrupt instance", KeyboardInterrupt())):
        since = len(CAPTURE.records)
        got = handle_call(bare, "whoami", principal=value)
        check(T + f"{label}: 500 Internal error",
              (got[0], (got[1].get("error") or {}).get("code")), (500, -32603))
        check(T + f"  {label}: logged", errors_logged(since) >= 1, True)
        check(T + f"  {label}: the same answer as authenticate returning it",
              got, handle_call(Srv(MCP_10_1, authenticate=returning(value)), "whoami"))
        check(T + f"  {label}: nothing of it in the response",
              "secret detail" in json.dumps(got[1]), False)

    print(f"{T}10.1: the refusal happens where the server would authenticate")
    bad = Unauthorized(scope="read")
    hdrs, _ = request(*NO_TOOL)
    for label, raw in (("a body that is not JSON", b"{not json"),
                       ("a JSON array", b"[1]"),
                       ("no jsonrpc member", json.dumps({"id": 1, "method": "ping"}).encode()),
                       ("a bad id", json.dumps({"jsonrpc": "2.0", "id": [1],
                                                "method": "ping"}).encode())):
        got = handle(authed, hdrs, raw, principal=bad)
        check(T + f"{label}: still answered as malformed",
              got[:2], handle(bare, hdrs, raw)[:2])
        check(T + f"  {label}: (a 400, not 401)", got[0], 400)
    note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
    check(T + "a notification: still 202", handle(authed, hdrs, note, principal=bad)[0], 202)
    check(T + "an OPTIONS preflight: still 204",
          handle(authed, {}, b"", http_method="OPTIONS", principal=bad)[0], 204)
    check(T + "a GET: still 405", handle(authed, {}, b"", http_method="GET", principal=bad)[0],
          405)

    print(f"{T}10.1: a refused protocol version answers 401 first, as authenticate does")
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": LEGACY, "capabilities": {},
                                  "clientInfo": {"name": "sdk", "version": "2"}}}).encode()
    ih = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    check(T + "control: refused with 400 -32022 when nothing is supplied",
          (lambda r: (r[0], r[1]["error"]["code"]))(handle(bare, ih, init)), (400, -32022))
    got = handle(bare, ih, init, principal=Unauthorized(scope="read"))
    check(T + "a supplied Unauthorized: 401, with the challenge",
          (got[0], "www-authenticate" in got[2]), (401, True))
    check(T + "  the same answer as authenticate raising it",
          got, handle(Srv(MCP_10_1, authenticate=returning(Unauthorized(scope="read"))),
                      ih, init))
    check(T + "a supplied Error (503): 503 first, as authenticate's would be",
          handle(bare, ih, init, principal=Error(-32603, "down", 503))[0], 503)
    check(T + "a supplied principal: still the 400 refusal",
          handle(bare, ih, init, principal={"sub": "x"})[0], 400)
    AUTH_CALLS[:] = []
    handle(authed, ih, init, principal={"sub": "x"})
    check(T + "  and authenticate= was not called on that path", len(AUTH_CALLS), 0)

    print(f"{T}10.1: a 2025-era call on legacy='stateless'")
    lsrv = Srv(MCP_10_1, legacy="stateless", authenticate=counting_authenticate)
    lh, lraw = request(*NO_TOOL, legacy=True)
    AUTH_CALLS[:] = []
    r = handle(lsrv, lh, lraw, principal={"sub": "erin"})
    check(T + "the principal reaches the handler",
          (r[0], structured(r), len(AUTH_CALLS)), (200, {"who": {"sub": "erin"}}, 0))
    e = Unauthorized(scope="read")
    check(T + "a supplied Unauthorized: as authenticate's (401)",
          handle(lsrv, lh, lraw, principal=e),
          handle(Srv(MCP_10_1, legacy="stateless", authenticate=returning(e)), lh, lraw))

    print(f"{T}10.1: prepare takes principal= too")
    AUTH_CALLS[:] = []
    who = Who(sub="frank")
    early, req = run(authed.prepare("POST", *request(*NO_TOOL), principal=who))
    check(T + "no early answer; the prepared request carries the very object",
          (early, req is not None and req[2] is who), (None, True))
    check(T + "  authenticate= not called", len(AUTH_CALLS), 0)
    early, req = run(authed.prepare("POST", *request(*NO_TOOL), principal=None))
    check(T + "principal=None: prepared, anonymous", (early, req and req[2]), (None, None))
    early, req = run(authed.prepare("POST", *request(*NO_TOOL), principal=Unauthorized()))
    check(T + "Unauthorized: an early 401 with the challenge",
          (early and early[0], req, "www-authenticate" in answer(early)[2] if early else None),
          (401, None, True))
    early, req = run(authed.prepare("POST", *request(*NO_TOOL)))
    check(T + "without principal=: authenticate= supplies it",
          (req and req[2], len(AUTH_CALLS)), ({"sub": "from-authenticate"}, 1))


for _srv in (Server, ASGIServer):
    section_10_1(_srv)


# ═════════════════════════════════════════════════════════════════════════════
# 10.2 thread_scope=
# ═════════════════════════════════════════════════════════════════════════════
LOCAL = threading.local()
SCOPES: list = []                 # every scope entered, in order
BODIES: list = []                 # (label, thread ident, scope depth, innermost scope)
FAULT = {"enter": None, "exit": None}


class Scope:
    def __enter__(self):
        if FAULT["enter"] is not None:
            raise FAULT["enter"]
        rec = {"enter": threading.get_ident(), "exit": None}
        stack = getattr(LOCAL, "stack", None)
        if stack is None:
            stack = LOCAL.stack = []
        stack.append(rec)
        SCOPES.append(rec)
        return rec

    def __exit__(self, *exc):
        rec = LOCAL.stack.pop()
        rec["exit"] = threading.get_ident()
        if FAULT["exit"] is not None:
            raise FAULT["exit"]
        return False


def body(label):
    stack = getattr(LOCAL, "stack", None) or []
    BODIES.append((label, threading.get_ident(), len(stack), stack[-1] if stack else None))


def scoped(label):
    """Every run of `label`: inside exactly one scope, entered and exited on
    the thread it ran on; and how many distinct scopes those runs had."""
    runs = [b for b in BODIES if b[0] == label]
    good = bool(runs) and all(depth == 1 and rec["enter"] == ident and rec["exit"] == ident
                              for _, ident, depth, rec in runs)
    return good, len({id(b[3]) for b in runs if b[3] is not None})


class ScopeRunner:
    """A TaskRunner whose jobs finish at once; it records where it was called."""

    def __init__(self):
        self.jobs = {}

    def start(self, core, tool, kwargs, owner, now):
        body("runner.start")
        rec = TaskRecord(task_id=f"scope-{len(self.jobs)}-{time.monotonic_ns()}", owner=owner,
                         tool=tool, status="completed", created=now, updated=now,
                         deadline=now + 60, expires=now + 60,
                         result=core.tool_result(tool, {"ran": "elsewhere"}))
        self.jobs[rec.task_id] = rec
        return rec

    def get(self, core, task_id, now):
        body("runner.get")
        return self.jobs.get(task_id)

    def cancel(self, core, rec, now):
        body("runner.cancel")


class BlockingStore(MemoryTaskStore):
    blocking = True

    def create(self, *a, **k):
        body("store.create")
        return super().create(*a, **k)


def scope_mcp():
    mcp = MCP("scope", "1")

    @mcp.tool()
    def plain(x: int = 1) -> dict:
        """A sync tool."""
        body("plain")
        return {"x": x}

    @mcp.tool()
    def counted() -> str:
        """A sync generator tool."""
        body("gen")
        yield "a"
        body("gen")
        yield "b"

    @mcp.tool()
    def raiser() -> str:
        """A sync tool that raises."""
        body("raiser")
        raise ValueError("handler failed")

    @mcp.tool()
    def same_failure() -> str:
        """Raises what the faulty scope raises."""
        raise RuntimeError("scope failed")

    @mcp.resource("scope://r")
    def res() -> str:
        """A sync resource."""
        body("resource")
        return "r"

    @mcp.prompt()
    def greet(name: str = "x") -> str:
        """A sync prompt."""
        body("prompt")
        return f"hello {name}"

    @mcp.tool(task=True)
    def background(n: int = 1) -> dict:
        """An in-process task with a sync handler."""
        body("task")
        return {"n": n}

    @mcp.tool(task=True, runner=ScopeRunner())
    def queued(n: int = 1) -> dict:
        """A runner tool."""
        return {"n": n}

    return mcp


def scope_authenticate(headers):
    body("authenticate")
    return {"sub": "s"}


print("10.2: thread_scope= is checked at construction")
for Srv in (Server, ASGIServer):
    for bad in (5, "scope", Scope()):
        check(f"[{Srv.__name__}] thread_scope={bad!r:.20} (not callable): TypeError",
              raises(lambda b=bad, S=Srv: S(MCP("c", "1"), thread_scope=b), TypeError),
              "TypeError")
    check(f"[{Srv.__name__}] thread_scope=None accepted",
          raises(lambda S=Srv: S(MCP("c", "1"), thread_scope=None), Exception), None)
    check(f"[{Srv.__name__}] a callable accepted",
          raises(lambda S=Srv: S(MCP("c", "1"), thread_scope=Scope), Exception), None)
    check(f"[{Srv.__name__}] contextlib.nullcontext accepted",
          raises(lambda S=Srv: S(MCP("c", "1"), thread_scope=contextlib.nullcontext), Exception),
          None)


def section_10_2(kind, make):
    T = f"[{kind}] "
    Srv = Server if kind == "WSGI" else ASGIServer
    mcp = scope_mcp()
    store = BlockingStore()
    app = Srv(mcp, thread_scope=Scope, authenticate=scope_authenticate, tasks=store)
    c = make(app)
    BODIES[:] = []
    SCOPES[:] = []

    print(f"{T}10.2: entered and exited once per offloaded callable, on its thread")
    check(T + "a sync tool answers", call(c, "plain", {"x": 2}).get("structuredContent"),
          {"x": 2})
    check(T + "  it ran inside one scope, entered and exited on its thread", scoped("plain"),
          (True, 1))
    check(T + "a sync authenticate: inside one scope on its thread",
          scoped("authenticate")[0], True)
    check(T + "  one scope per call of it",
          scoped("authenticate")[1], len([b for b in BODIES if b[0] == "authenticate"]))
    r = call(c, "counted")
    check(T + "a sync generator tool answers with everything it yielded",
          (r.get("isError"), "a" in json.dumps(r.get("content")),
           "b" in json.dumps(r.get("content"))), (None, True, True))
    check(T + "  its consumption ran inside one scope", scoped("gen"), (True, 1))
    r = result(rpc(c, "resources/read", {"uri": "scope://r"}))
    check(T + "a sync resource answers", (r or {}).get("contents", [{}])[0].get("text"), "r")
    check(T + "  inside one scope on its thread", scoped("resource"), (True, 1))
    r = result(rpc(c, "prompts/get", {"name": "greet", "arguments": {"name": "y"}}))
    check(T + "a sync prompt answers", bool(r and r.get("messages")), True)
    check(T + "  inside one scope on its thread", scoped("prompt"), (True, 1))

    h = call(c, "queued", {"n": 3}, declare=True)
    check(T + "a runner tool gives a handle", h.get("resultType"), "task")
    check(T + "  runner.start ran inside one scope on its thread", scoped("runner.start"),
          (True, 1))
    g = result(rpc(c, "tasks/get", {"taskId": h["taskId"]}, declare=True))
    check(T + "tasks/get reads the runner's task", (g or {}).get("status"), "completed")
    check(T + "  runner.get ran inside a scope on its thread", scoped("runner.get")[0], True)

    h = call(c, "background", {"n": 4}, declare=True)
    done = wait_task(c, h.get("taskId", ""))
    check(T + "an in-process task completes",
          (done.get("status"), (done.get("result") or {}).get("structuredContent")),
          ("completed", {"n": 4}))
    check(T + "  its sync handler ran inside one scope on its thread", scoped("task"),
          (True, 1))
    check(T + "  a blocking store's create ran inside one scope on its thread",
          scoped("store.create")[0], True)
    check(T + "every scope entered was exited, on the same thread",
          [s for s in SCOPES if s["exit"] != s["enter"]], [])

    print(f"{T}10.2: exit runs when the handler raises")
    BODIES[:] = []
    r = call(c, "raiser")
    check(T + "the tool's failure is answered as usual",
          (r.get("isError"), r.get("content", [{}])[0].get("text")), (True, "handler failed"))
    check(T + "  the scope was exited on the same thread", scoped("raiser"), (True, 1))

    print(f"{T}10.2: a scope that fails is the callable's failure")
    plain = make(Srv(mcp, thread_scope=Scope, tasks=MemoryTaskStore()))
    want = call(plain, "same_failure")
    check(T + "control: the handler raising RuntimeError is an isError result",
          (want.get("isError"), want.get("content", [{}])[0].get("text")), (True, "scope failed"))
    BODIES[:] = []
    FAULT["enter"] = RuntimeError("scope failed")
    try:
        got = call(plain, "plain")
    finally:
        FAULT["enter"] = None
    check(T + "entering raises: the same answer as the handler raising", got, want)
    check(T + "  and the handler did not run", [b for b in BODIES if b[0] == "plain"], [])
    FAULT["exit"] = RuntimeError("scope failed")
    try:
        got = call(plain, "plain")
    finally:
        FAULT["exit"] = None
    check(T + "exiting raises: the same answer as the handler raising", got, want)
    check(T + "control: with the scope healthy again, the tool answers",
          call(plain, "plain", {"x": 5}).get("structuredContent"), {"x": 5})

    def failing_authenticate(headers):
        raise RuntimeError("scope failed")
    want = rpc(make(Srv(mcp, tasks=MemoryTaskStore(), authenticate=failing_authenticate)),
               "tools/call", {"name": "plain", "arguments": {}})
    ac = make(Srv(mcp, thread_scope=Scope, tasks=MemoryTaskStore(),
                  authenticate=scope_authenticate))
    FAULT["enter"] = RuntimeError("scope failed")
    try:
        got = rpc(ac, "tools/call", {"name": "plain", "arguments": {}})
    finally:
        FAULT["enter"] = None
    check(T + "entering raises around a sync authenticate: as authenticate raising",
          got[:2], want[:2])
    check(T + "  (a 500)", got[0], 500)


section_10_2("WSGI", WsgiClient)
section_10_2("ASGI", AsgiClient)


# ═════════════════════════════════════════════════════════════════════════════
# 10.3 QueueRunner(wait=)
# ═════════════════════════════════════════════════════════════════════════════
class FakeQueue(QueueRunner):
    """A queue whose jobs live in a dict; the test plays the worker."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.jobs = {}
        self.calls = []                   # ("enqueue", tool, kwargs, job_id, t) / ("lookup", ...)
        self.owners = []
        self.lock = threading.Lock()
        self.decline = self.lookup_raises = self.enqueue_raises = False

    def start(self, core, tool, kwargs, owner, now):
        self.owners.append(owner)
        return super().start(core, tool, kwargs, owner, now)

    def enqueue(self, tool, job, kwargs):
        if self.enqueue_raises:
            self.calls.append(("enqueue", tool, kwargs, None, time.monotonic()))
            raise RuntimeError("SECRET-QUEUE-DETAIL enqueue failed")
        if self.decline:
            self.calls.append(("enqueue", tool, kwargs, None, time.monotonic()))
            return None
        with self.lock:
            jid = f"job-{len(self.jobs)}-{time.monotonic_ns()}"
            self.jobs[jid] = {"tool": tool, "job": job, "kwargs": kwargs,
                              "state": JobState("queued")}
        self.calls.append(("enqueue", tool, kwargs, jid, time.monotonic()))
        return jid

    def lookup(self, tool, job, job_id):
        self.calls.append(("lookup", tool, None, job_id, time.monotonic()))
        if self.lookup_raises:
            raise ConnectionError("SECRET-QUEUE-DETAIL the queue is down")
        with self.lock:
            j = self.jobs.get(job_id)
        return None if j is None else j["state"]

    def stop(self, tool, job, job_id):
        self.calls.append(("stop", tool, None, job_id, time.monotonic()))
        with self.lock:
            self.jobs[job_id]["state"] = JobState("cancelled")

    # -- the test's side -------------------------------------------------
    def enqueued(self):
        return [x for x in self.calls if x[0] == "enqueue"]

    def lookups(self, jid=None):
        return [x for x in self.calls if x[0] == "lookup" and (jid is None or x[3] == jid)]

    def stops(self):
        return [x for x in self.calls if x[0] == "stop"]

    def set(self, jid, state):
        with self.lock:
            self.jobs[jid]["state"] = state

    def work(self, jid):
        """Run the job here, in the test (the 'worker'), and record it done."""
        with self.lock:
            j = self.jobs[jid]
        fn = FUNCS[j["tool"]]
        self.set(jid, JobState("done", value=fn(**j["kwargs"])))

    def lose(self, jid):
        with self.lock:
            del self.jobs[jid]


RAN: list = []                    # (tool, thread name) for every run of a queued function


class Sum(TypedDict):
    sum: int


def add(a: int, b: int = 0) -> Sum:
    """Add two numbers."""
    RAN.append(("add", threading.current_thread().name))
    return {"sum": a + b}


def shout(text: str) -> str:
    """Upper-case a text."""
    RAN.append(("shout", threading.current_thread().name))
    return text.upper()


def boom(x: int = 0) -> dict:
    """Always fails."""
    RAN.append(("boom", threading.current_thread().name))
    raise KeyError("nope")


def must(x: int = 0) -> dict:
    """Only as a task."""
    RAN.append(("must", threading.current_thread().name))
    return {"x": x}


FUNCS = {"add": add, "shout": shout, "boom": boom, "must": must}


class Job:
    def __init__(self, name):
        self.name = name


def queue_server(Srv, wait, *, runner=None, **kw):
    mcp, q = MCP("queue", "1"), runner or FakeQueue(secret=SECRET, wait=wait)
    for fn in (add, shout, boom):
        q.add(mcp, fn, Job(fn.__name__))
    q.add(mcp, must, Job("must"), required=True)

    @mcp.tool()
    def ping() -> str:
        """A plain sync tool, not on the queue."""
        return "pong"
    return mcp, q, Srv(mcp, **kw)


def in_web(since=0):
    return [r for r in RAN[since:] if r[1].startswith("micromcp")]


def wait_of(**kw):
    try:
        return FakeQueue(secret=SECRET, **kw).wait
    except Exception as e:  # noqa: BLE001 - the test reports it
        return f"refused: {type(e).__name__}: {e}"


print("10.3: wait= is checked at construction")
for ok in (None, 0.5, 3):
    check(f"wait={ok!r} accepted, and exposed as .wait", wait_of(wait=ok), ok)
check("wait defaults to None", FakeQueue(secret=SECRET).wait, None)
check("  with secret=None too", FakeQueue(wait=2).wait, 2)
for bad in (True, False, "1", 0, 0.0, -1, -0.5, math.nan, math.inf, -math.inf, [1]):
    check(f"wait={bad!r} refused (ValueError or TypeError)",
          raises(lambda b=bad: FakeQueue(secret=SECRET, wait=b), (ValueError, TypeError))
          in ("ValueError", "TypeError"), True)

for cls_name, module, kw in (("DjangoTasks", "django", {}),
                             ("CeleryTasks", "celery", {"secret": SECRET})):
    cls = getattr(micromcp, cls_name, None)
    try:
        __import__(module)
        have = cls is not None
    except ImportError:
        have = False
    if not have:
        skip(f"{cls_name}(wait=) accepted and exposed", f"{module} or {cls_name} not importable")
        skip(f"{cls_name}(wait=) checked", f"{module} or {cls_name} not importable")
        continue
    try:
        exposed = cls(wait=2, **kw).wait
    except Exception as e:  # noqa: BLE001 - the test reports it
        exposed = f"refused: {type(e).__name__}: {e}"
    check(f"{cls_name}(wait=2) accepted and exposed as .wait", exposed, 2)
    check(f"{cls_name}(wait=None) accepted",
          raises(lambda: cls(wait=None, **kw), Exception), None)
    check(f"{cls_name}(wait=0) refused (it passes wait on)",
          raises(lambda: cls(wait=0, **kw), (ValueError, TypeError)) in ("ValueError",
                                                                         "TypeError"), True)
    check(f"{cls_name}(wait=True) refused",
          raises(lambda: cls(wait=True, **kw), (ValueError, TypeError)) in ("ValueError",
                                                                            "TypeError"), True)

POOL = concurrent.futures.ThreadPoolExecutor(16)

# The delays the server asks to sleep between polls, as the polls' own
# timestamps cannot show them on a loaded machine (a 50 ms sleep there can
# last seconds). Passed through unchanged; the server's only asyncio.sleep is
# the waited call's pause between polls, and nothing else in this suite
# sleeps on a loop while a call is being measured.
SLEEPS: list = []
_real_sleep = asyncio.sleep


async def _recording_sleep(delay, *a, **k):
    SLEEPS.append(delay)
    return await _real_sleep(delay, *a, **k)


asyncio.sleep = _recording_sleep

# Long enough for any machine to enqueue, poll, and finish a job: a waited
# call answers at the first poll after its job ends, so a long wait costs
# nothing unless the job never ends, and a short one would turn a slow
# machine's result into the timeout. Only the timeout checks use a short one.
LONG = 60.0


def later(client, tool, args=None, **k):
    """A tools/call sent from another thread: (future, monotonic start)."""
    t0 = time.monotonic()
    return POOL.submit(rpc, client, "tools/call", {"name": tool, "arguments": args or {}},
                       **k), t0


def answered(fut):
    """The reply of a call sent with `later`; the timeout guards against hanging."""
    return fut.result(120)


def text_of(r):
    return ((r or {}).get("content") or [{}])[0].get("text")


def still_running(tool, wait):
    return (f"{tool} is still running after {wait} seconds; it was not stopped, and this "
            f"client cannot collect its result later")


def section_10_3(kind, make):
    T = f"[{kind}] "
    Srv = Server if kind == "WSGI" else ASGIServer
    _, qi, inline_app = queue_server(Srv, None)
    ci = make(inline_app)
    _, q, app = queue_server(Srv, LONG)
    c = make(app)

    print(f"{T}10.3: wait=None changes nothing")
    since, n = len(RAN), len(qi.calls)
    r = call(ci, "add", {"a": 2, "b": 3})
    check(T + "a client without the extension: the inline result",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"sum": 5}))
    check(T + "  run in the web process, nothing enqueued",
          (len(in_web(since)), qi.calls[n:]), (1, []))

    print(f"{T}10.3: the job's result, as an inline call would have answered")
    since, slept = len(RAN), len(SLEEPS)
    fut, t0 = later(c, "add", {"a": 2, "b": 3})
    check(T + "the job is enqueued", bool(until(lambda: q.enqueued())), True)
    jid = q.enqueued()[-1][3]
    check(T + "  with the client's arguments", q.enqueued()[-1][2], {"a": 2, "b": 3})
    until(lambda: len(q.lookups(jid)) >= 2)
    check(T + "the call is still waiting while the job is queued",
          (fut.done(), len(q.lookups(jid)) >= 2), (False, True))
    q.work(jid)
    got = answered(fut)
    first_sleep = SLEEPS[slept] if len(SLEEPS) > slept else None
    ran = RAN[since:]
    want = rpc(ci, "tools/call", {"name": "add", "arguments": {"a": 2, "b": 3}})
    check(T + "the answer equals the inline answer (structuredContent included)",
          (got[0], result(got)), (want[0], result(want)))
    check(T + "  it is a complete result", result(got).get("resultType"), "complete")
    check(T + "the function did not run in the web process",
          ([r for r in ran if r[1].startswith("micromcp")], len(ran)), ([], 1))
    check(T + "the job was not stopped", q.stops(), [])

    fut, _ = later(c, "shout", {"text": "hi"})
    until(lambda: len(q.enqueued()) >= 2)
    q.work(q.enqueued()[-1][3])
    got = result(answered(fut))
    check(T + "a str-returning tool: the inline answer too",
          got, result(rpc(ci, "tools/call", {"name": "shout", "arguments": {"text": "hi"}})))

    print(f"{T}10.3: the poll cadence")
    # Wall-clock times give only lower bounds here (a poll cannot come before
    # its pause ends, but on a loaded machine it can come long after); the
    # pauses themselves are read from what the server asked to sleep.
    lk = q.lookups(jid)
    enq_t = [x for x in q.enqueued() if x[3] == jid][0][4]
    gaps = [b[4] - a[4] for a, b in zip(lk, lk[1:])]
    check(T + "the first poll is not before ~50 ms after enqueueing",
          lk[0][4] - enq_t >= 0.04, True)
    check(T + "  the pause before it is 50 ms", first_sleep, 0.05)
    check(T + "  the next interval is longer than the first",
          len(gaps) >= 1 and gaps[0] > 0.05, True)
    q2 = FakeQueue(secret=SECRET, wait=1.6)
    _, _, capp = queue_server(Srv, None, runner=q2)
    cc = make(capp)
    slept = len(SLEEPS)
    fut, _ = later(cc, "add", {"a": 1})
    r = answered(fut)
    lk, pauses = q2.lookups(), SLEEPS[slept:]
    gaps = [b[4] - a[4] for a, b in zip(lk, lk[1:])]
    # Each pause is half again the one before, capped at a second; only the
    # last may be cut short, to what was left of the wait.
    grown = [min(0.05 * 1.5 ** i, 1.0) for i in range(len(pauses))]
    check(T + "over 1.6 s: pauses of 50 ms growing by half, at most a second, one poll "
              "after each",
          (len(pauses) >= 1, all(abs(p - g) < 1e-9 for p, g in zip(pauses[:-1], grown)),
           0 < pauses[-1] <= grown[-1] + 1e-9 if pauses else False, len(lk) == len(pauses)),
          (True, True, True, True))
    check(T + "  so no more than 8 polls in 1.6 s", len(lk) <= 8, True)
    check(T + "  no poll comes before its pause has passed (give or take 10 ms)",
          all(g >= p - 0.01 for g, p in zip(gaps, pauses[1:])), True)
    check(T + "  and that call timed out", text_of(result(r)), still_running("add", 1.6))

    print(f"{T}10.3: a failed, a cancelled, and a lost job")
    fut, _ = later(c, "boom", {"x": 1})
    until(lambda: q.enqueued()[-1][1] == "boom")
    jb = q.enqueued()[-1][3]
    q.set(jb, JobState("failed", error="KeyError"))
    r = result(answered(fut))
    check(T + "failed: isError 'boom failed: KeyError'", (r.get("isError"), text_of(r)),
          (True, "boom failed: KeyError"))
    check(T + "  the same as the core's tool_error",
          {k: r[k] for k in ("content", "isError")},
          {k: app.tool_error("boom failed: KeyError")[k] for k in ("content", "isError")})
    n = len(q.enqueued())
    fut, _ = later(c, "add", {"a": 1})
    until(lambda: len(q.enqueued()) > n)
    q.set(q.enqueued()[-1][3], JobState("cancelled"))
    r = result(answered(fut))
    check(T + "cancelled: isError 'add was cancelled'", (r.get("isError"), text_of(r)),
          (True, "add was cancelled"))
    n, since = len(q.enqueued()), len(CAPTURE.records)
    fut, _ = later(c, "add", {"a": 1})
    until(lambda: len(q.enqueued()) > n)
    jl = q.enqueued()[-1][3]
    until(lambda: q.lookups(jl))
    q.lose(jl)
    r = result(answered(fut))
    check(T + "lost (lookup returns None): isError 'add failed'", (r.get("isError"), text_of(r)),
          (True, "add failed"))
    check(T + "  and an error is logged", errors_logged(since) >= 1, True)

    print(f"{T}10.3: 'status unavailable' is not an answer")
    n = len(q.enqueued())
    q.lookup_raises = True
    try:
        fut, _ = later(c, "add", {"a": 7})
        until(lambda: len(q.enqueued()) > n)
        ju = q.enqueued()[-1][3]
        until(lambda: len(q.lookups(ju)) >= 2)
        check(T + "the call keeps waiting while lookup raises",
              (fut.done(), len(q.lookups(ju)) >= 2), (False, True))
    finally:
        q.lookup_raises = False
    q.work(ju)
    r = result(answered(fut))
    check(T + "a later result is returned", r.get("structuredContent"), {"sum": 7})

    print(f"{T}10.3: the timeout")
    _, qt, tapp = queue_server(Srv, None, runner=FakeQueue(secret=SECRET, wait=0.5))
    ct = make(tapp)
    since = len(RAN)
    fut, t0 = later(ct, "add", {"a": 1})
    r = result(answered(fut))
    took = time.monotonic() - t0
    check(T + "isError with the spec's text", (r.get("isError"), text_of(r)),
          (True, still_running("add", 0.5)))
    # Not before the wait ran out. (No upper bound: the text above names the
    # half second, and a loaded machine may answer much later.)
    check(T + "  no sooner than wait seconds", took >= 0.5, True)
    check(T + "  the job was not stopped", (qt.stops(), qt.jobs[qt.enqueued()[-1][3]]["state"]
                                             .state), ([], "queued"))
    check(T + "  nothing ran in the web process", in_web(since), [])

    print(f"{T}10.3: when the job is not waited for")
    n, since = len(q.calls), len(RAN)
    q.decline = True
    try:
        r = call(c, "add", {"a": 4, "b": 4})
    finally:
        q.decline = False
    check(T + "enqueue returns None: runs inline",
          (r.get("structuredContent"), [x[0] for x in q.calls[n:]], len(in_web(since))),
          ({"sum": 8}, ["enqueue"], 1))
    check(T + "a required tool, client without the extension: -32021",
          error(rpc(c, "tools/call", {"name": "must", "arguments": {"x": 1}}))[:2],
          (400, -32021))
    n = len(q.enqueued())
    h = call(c, "add", {"a": 1}, declare=True)
    jd = q.enqueued()[-1][3] if len(q.enqueued()) > n else None
    # "At once": the handle came back while the job was still queued, and
    # without a single poll of it (a waited call polls before it answers).
    check(T + "a client that declares the extension: a task handle at once",
          (h.get("resultType"), h.get("status"), q.lookups(jd),
           jd and q.jobs[jd]["state"].state), ("task", "working", [], "queued"))
    check(T + "  (enqueued once)", len(q.enqueued()) - n, 1)
    n, since = len(q.calls), len(CAPTURE.records)
    q.enqueue_raises = True
    try:
        reply = rpc(c, "tools/call", {"name": "add", "arguments": {"a": 1}})
    finally:
        q.enqueue_raises = False
    check(T + "start raises: the logged 500", (error(reply), errors_logged(since) >= 1),
          ((500, -32603, "Internal error"), True))
    check(T + "  nothing of the queue's detail in the response",
          "SECRET-QUEUE-DETAIL" in json.dumps(reply[1]), False)

    print(f"{T}10.3: the task is bound to no owner")

    def authenticate(headers):
        return {"sub": "alice"}
    _, qo, oapp = queue_server(Srv, None, runner=FakeQueue(secret=SECRET, wait=LONG),
                               authenticate=authenticate)
    co = make(oapp)
    fut, _ = later(co, "add", {"a": 1}, token="alice")
    until(lambda: qo.enqueued())
    qo.work(qo.enqueued()[-1][3])
    r = result(answered(fut))
    check(T + "an authenticated caller still gets the result", r.get("structuredContent"),
          {"sum": 1})
    check(T + "  start got owner None", qo.owners, [None])

    print(f"{T}10.3: max_tasks is not consumed")
    _, qm, mapp = queue_server(Srv, None, runner=FakeQueue(secret=SECRET, wait=LONG),
                               max_tasks=1)
    cm = make(mapp)
    f1, _ = later(cm, "add", {"a": 1})
    f2, _ = later(cm, "add", {"a": 2})
    until(lambda: len(qm.enqueued()) >= 2)
    for x in qm.enqueued():
        qm.work(x[3])
    check(T + "two waited calls at once with max_tasks=1 both answer",
          sorted([(answered(f)[0], (result(answered(f)) or {}).get("structuredContent",
                                                                   {}).get("sum"))
                  for f in (f1, f2)]), [(200, 1), (200, 2)])

    print(f"{T}10.3: the waiting holds no worker thread")
    _, qw, wapp = queue_server(Srv, None, runner=FakeQueue(secret=SECRET, wait=LONG),
                               workers=1)
    cw = make(wapp)
    fut, _ = later(cw, "add", {"a": 9})
    until(lambda: qw.enqueued())
    jw = qw.enqueued()[-1][3]
    until(lambda: len(qw.lookups(jw)) >= 1)
    pings = []
    for _ in range(3):
        reply = rpc(cw, "tools/call", {"name": "ping", "arguments": {}})
        # A 503 is a ping that landed on a poll's own moment on the one
        # thread (a loaded machine can stretch that moment). A waiting call
        # that held the thread would refuse every one of these tries.
        for _ in range(20):
            if reply[0] != 503:
                break
            time.sleep(0.01)
            reply = rpc(cw, "tools/call", {"name": "ping", "arguments": {}})
        pings.append((reply[0], text_of(result(reply))))
    check(T + "workers=1: a plain sync call answers while a waited call is pending",
          (pings, fut.done()), ([(200, "pong")] * 3, False))
    qw.work(jw)
    check(T + "  and the waited call then gets its result",
          (result(answered(fut)) or {}).get("structuredContent"), {"sum": 9})

    print(f"{T}10.3: a TaskRunner without a wait attribute behaves as wait=None")

    class Plain:
        def __init__(self):
            self.started = 0

        def start(self, core, tool, kwargs, owner, now):
            self.started += 1
            return None

        def get(self, core, task_id, now):
            return None

        def cancel(self, core, rec, now):
            return None
    pr = Plain()
    check(T + "(it is a TaskRunner)", isinstance(pr, TaskRunner), True)
    pm = MCP("plain-runner", "1")

    @pm.tool(task=True, runner=pr)
    def direct(n: int = 0) -> dict:
        """Runs inline for a client that cannot take a task."""
        return {"n": n, "thread": threading.current_thread().name.startswith("micromcp")}
    r = call(make(Srv(pm)), "direct", {"n": 3})
    check(T + "runs inline in the web process, start not asked",
          (r.get("structuredContent"), pr.started), ({"n": 3, "thread": True}, 0))


section_10_3("WSGI", WsgiClient)
section_10_3("ASGI", AsgiClient)


print("10.3: a 2025-era call (legacy='stateless') waits too")
for Srv, make in ((Server, WsgiClient), (ASGIServer, AsgiClient)):
    T = f"[{Srv.__name__}] "
    _, ql, lapp = queue_server(Srv, None, runner=FakeQueue(secret=SECRET, wait=LONG),
                               legacy="stateless")
    cl = make(lapp)
    since = len(RAN)
    fut, _ = later(cl, "add", {"a": 5, "b": 6}, legacy=True)
    check(T + "the job is enqueued", bool(until(lambda: ql.enqueued())), True)
    ql.work(ql.enqueued()[-1][3])
    reply = answered(fut)
    r = result(reply) or {}
    check(T + "the job's result, as a 2025-era result",
          (reply[0], r.get("structuredContent"), "resultType" in r), (200, {"sum": 11}, False))
    check(T + "  the function did not run in the web process", in_web(since), [])
    n = len(ql.enqueued())
    fut, _ = later(cl, "must", {"x": 2}, legacy=True)
    check(T + "a required tool (inline for this era today) is enqueued and waited for too",
          bool(until(lambda: len(ql.enqueued()) > n)), True)
    if len(ql.enqueued()) > n:
        ql.work(ql.enqueued()[-1][3])
    check(T + "  and answers with its result",
          (result(answered(fut)) or {}).get("structuredContent"), {"x": 2})


# ════════════════════════════════════════════════════════════════════════════
# 10.4 input_schema=
# ════════════════════════════════════════════════════════════════════════════
GIVEN = {"type": "object", "additionalProperties": False, "required": ["n"],
         "properties": {"n": {"type": "integer", "minimum": 1},
                        "when": {"type": "string", "format": "date"},
                        "item": {"$ref": "#/$defs/Item"}},
         "$defs": {"Item": {"type": "object", "properties": {"x": {"type": "number"}}}}}


def given_mcp():
    m = MCP("given", "1")

    @m.tool(input_schema=GIVEN)
    def raw(who: Principal, **arguments) -> dict:
        """Takes what the schema says."""
        return {"got": arguments, "kinds": {k: type(v).__name__ for k, v in arguments.items()}}

    @m.tool(input_schema={"type": "object", "properties": {"a": {"type": "string"}}})
    def named(a: str = "none") -> dict:
        return {"a": a}

    @m.tool(input_schema=LOOSE)
    def loose(**arguments) -> dict:
        return arguments

    # Found by the review of dev (after 0.5.2): an open schema for a handler
    # without **kwargs passed an unlisted name through, so a client set a
    # keyword the schema left out on purpose.
    @m.tool(input_schema={"type": "object", "properties": {"q": {"type": "string"}}})
    def search(q: str, debug: bool = False) -> dict:
        return {"debug": debug}

    # Found by the review of that fix (after 0.5.2): the names were read from the root's
    # `properties` only, so a schema composed with allOf (as OpenAPI writes
    # parameters) refused every call.
    @m.tool(input_schema={"type": "object",
                          "allOf": [{"properties": {"a": {"type": "integer"}}},
                                    {"$ref": "#/$defs/B"}],
                          "$defs": {"B": {"properties": {"b": {"type": "string"}}}}})
    def composed(a: int = 1, b: str = "x") -> dict:
        return {"a": a, "b": b}

    # Found by the review of that repair (after 0.5.2): names beside a root `$ref`, under
    # then/else or dependentSchemas, matched by patternProperties, or
    # given only in `required`, were refused, and a name whose schema is
    # `false` (no value may carry it) had to be a parameter.
    @m.tool(input_schema={"type": "object", "$ref": "#/$defs/Base", "required": ["need"],
                          "properties": {"extra": {"type": "integer"}, "legacy": False,
                                         "shape": {}},
                          "if": {"properties": {"shape": {"const": "c"}}},
                          "then": {"properties": {"radius": {}}},
                          "dependentSchemas": {"cc": {"properties": {"addr": {}}}},
                          "else": {"properties": {"side": {}}},
                          "anyOf": [{"properties": {"any1": {}}}, {}],
                          "oneOf": [{"properties": {"one1": {}}}],
                          "patternProperties": {"^opt_": {}},
                          "not": {"required": ["hidden"]},
                          "$defs": {"Base": {"type": "object", "properties": {"a": {}}}}})
    def wide(need, a=0, extra=0, shape="", radius=0, addr="", opt_x=0, hidden=0,
             side=0, any1=0, one1=0) -> dict:
        return {"need": need, "extra": extra, "radius": radius, "addr": addr,
                "opt_x": opt_x, "hidden": hidden}

    # Found by the review of that (after 0.5.2): a name under `if` was listed,
    # so `if: {required: [debug]}, then: false` let a client set `debug`;
    # dependentRequired and draft-07 dependencies were not read, so a call
    # the schema requires was refused.
    @m.tool(input_schema={"type": "object", "properties": {"q": {}, "card": {}, "a": {}},
                          "if": {"required": ["debug"]}, "then": False,
                          "dependentRequired": {"card": ["billing"]},
                          "dependencies": {"a": {"properties": {"b": {}}, "required": ["b"]}}})
    def deps(q="", card="", billing="", a="", b="", debug=False) -> dict:
        return {"billing": billing, "b": b, "debug": debug}

    # A handler with no parameters lists no names: an empty set still refuses.
    @m.tool(input_schema={"type": "object"})
    def bare() -> dict:
        return {}

    # A root `$ref` to an object schema (what pydantic publishes for a
    # recursive model), with the "type": "object" MCP requires beside it.
    @m.tool(input_schema={"type": "object", "$ref": "#/$defs/Args", "$defs": {"Args": {
        "type": "object", "required": ["n"], "additionalProperties": False,
        "properties": {"n": {"type": "integer"}, "next": {"$ref": "#/$defs/Args"}}}}})
    def by_ref(**arguments) -> dict:
        return arguments

    # Found by review of the fix that made the root's "type": "object" the
    # rule (after 0.6.0): it wanted the type repeated in the $ref's target
    # too, and refused this valid schema. The root's type is the one rule.
    @m.tool(input_schema={"type": "object", "$ref": "#/$defs/A", "$defs": {"A": {
        "properties": {"x": {"type": "integer"}}, "required": ["x"]}}})
    def untyped_ref(**arguments) -> dict:
        return arguments
    return m


# Valid JSON Schema that registered and then failed every call, or let a
# forbidden value through, before fixes found by adversarial review after
# 0.5.2: a type list, a draft-07 `#/definitions/` reference, a reference to
# the root, boolean subschemas, a nested `$defs` (hoisting it once replaced
# the root's entry of the same name), and patterns in another regex dialect
# or that backtrack (an `input_schema=`'s patterns are not enforced).
LOOSE = {"type": "object", "additionalProperties": False,
         "properties": {"opt": {"type": ["string", "null"]},
                        "d7": {"$ref": "#/definitions/D"},
                        "tree": {"type": "object", "properties": {"tree": {"$ref": "#/properties/tree"}}},
                        "root": {"$ref": "#"},
                        "any": True, "never": False,
                        "none": {"type": "array", "items": False},
                        "word": {"type": "string", "pattern": "^\\p{L}+$"},
                        "slow": {"type": "string", "pattern": "^(a+)+$"},
                        "top": {"$ref": "#/$defs/Q"},
                        "p": {"type": "object", "$defs": {"Q": {"type": "string"}},
                              "properties": {"q": {"$ref": "#/$defs/Q"}}},
                        "pp": {"type": "object", "additionalProperties": False,
                               "patternProperties": {"^x-": {"type": "string"}}}},
         "definitions": {"D": {"type": "integer"}},
         "$defs": {"Q": {"type": "integer"}}}


print("10.4: input_schema= is the schema, and is checked at registration")
gm = given_mcp()
check("the given schema is published as it is", gm.tools["raw"]["inputSchema"], GIVEN)
check("the docstring is still the description", gm.tools["raw"]["description"],
      "Takes what the schema says.")
check("a handler that takes only **kwargs is accepted",
      raises(lambda: MCP("c", "1").tool(lambda **kw: {}, name="k",
                                        input_schema={"type": "object"}), Exception), None)
for bad, label in (([], "a list"), ({"type": "array"}, "not an object schema"),
                   ({"type": ["object", "null"]}, "a type list that allows null"),
                   ({"$ref": "#/$defs/A", "$defs": {"A": {"type": "string"}}},
                    "a root $ref to a string schema"),
                   ({"type": "object", "properties": []}, "properties not a dict"),
                   ({"type": "object", "x": {1, 2}}, "not JSON"),
                   ({"type": "object", "properties": {"a": {"x-mcp-header": "A"}}},
                    "an x-mcp-header annotation")):
    check(f"input_schema= {label}: TypeError",
          raises(lambda b=bad: MCP("c", "1").tool(lambda **kw: {}, name="k", input_schema=b),
                 TypeError), "TypeError")



def takes_who(who: Principal, **arguments):
    return {}


def takes_q(q: str, limit: int = 10):
    return {}


# Found by review after 0.6.0: a root typed ["object"], or a root $ref with no
# type, registered, and made tools/list invalid (MCP requires the literal
# "type": "object" there). Refused, as a root of any other type is.
for root in ({"type": ["object"]}, {"$ref": "#/$defs/A", "$defs": {"A": {"type": "object"}}}):
    check(f"input_schema= root {root}: TypeError",
          raises(lambda root=root: MCP("c", "1").tool(lambda **kw: kw, name="t", input_schema=root),
                 TypeError), "TypeError")
check("input_schema= listing a name the handler (no **kwargs) does not take: TypeError",
      raises(lambda: MCP("c", "1").tool(takes_q, input_schema={
          "type": "object", "properties": {"q": {}, "page": {}}}), TypeError), "TypeError")
# Found by review after 0.5.2: subschemas of the wrong shape under keywords
# the checker does not vet, and patterns Python cannot compile, crashed
# registration with AttributeError, TypeError, OverflowError, RecursionError.
def takes_a(a: int = 0, opt_x: int = 0):
    return {}


for extra, label in (({"then": {"properties": ["a"]}}, "then.properties a list"),
                     ({"then": {"anyOf": 5}}, "then.anyOf an int"),
                     ({"patternProperties": {"(": {}}}, "a pattern that is not a regex"),
                     ({"patternProperties": {"a{4294967296}": {}}}, "a pattern too big"),
                     ({"patternProperties": {"(" * 1500 + "a" + ")" * 1500: {}}},
                      "a pattern too deep")):
    check(f"input_schema= with {label}: registers",
          raises(lambda e=extra: MCP("c", "1").tool(takes_a, input_schema={
              "type": "object", "properties": {"a": {}}, **e}), Exception), None)
check("  and leaving out a parameter with no default: TypeError",
      raises(lambda: MCP("c", "1").tool(takes_q, input_schema={
          "type": "object", "properties": {"limit": {}}}), TypeError), "TypeError")


# Found by adversarial review after 0.5.2: the injected value silently
# replaced the argument the client sent under that name; and a client's
# value replaced a keyword bound with functools.partial, also behind
# functools.wraps.
# Found by review after 0.5.2: inside allOf, the name got "the handler does
# not take".
for where, schema in (("a property", {"properties": {"who": {"type": "string"}}}),
                      ("inside allOf", {"allOf": [{"properties": {"who": {}}}]})):
    try:
        MCP("c", "1").tool(takes_who, input_schema={"type": "object", **schema})
        got = None
    except TypeError as e:
        got = "by injection" in str(e)
    check(f"input_schema= naming the injected parameter ({where}): TypeError saying so",
          got, True)
_bound = functools.partial(lambda street="", db="": {}, db="prod")


@functools.wraps(_bound)
def _wrapped_bound(**kw):
    return _bound(**kw)


check("  and with a property named as a partial's keyword, behind functools.wraps: TypeError",
      raises(lambda: MCP("c", "1").tool(_wrapped_bound, name="w", input_schema={
          "type": "object", "properties": {"db": {"type": "string"}}}), TypeError),
      "TypeError")

# Found by adversarial review after 0.5.2: the published schema shared nested
# dicts with the caller's, and registration popped the caller's nested $defs.
mine = {"type": "object", "properties": {"n": {"type": "integer", "maximum": 10},
                                         "p": {"$defs": {"Q": {}}, "$ref": "#/$defs/Q"}},
        "$defs": {"Q": {"type": "object"}}}
before = json.dumps(mine)
gm2 = MCP("c", "1")
gm2.tool(lambda **kw: {}, name="k", input_schema=mine)
check("registration leaves the caller's dict as it was", json.dumps(mine), before)
mine["properties"]["n"]["maximum"] = 100
check("  and a later change to it changes nothing published",
      gm2.tools["k"]["inputSchema"]["properties"]["n"], {"type": "integer", "maximum": 10})
check("a schema with a type list, refs, booleans, nested $defs and foreign patterns registers",
      gm.tools["loose"]["inputSchema"], LOOSE)
# Each of these registered and then failed every call (or answered a 500):
# a schema `_check` cannot apply is now refused when the tool is registered.
for bad, says in (({"$ref": "#/components/schemas/X"}, "properties.x.$ref"),
                  ({"type": "strin"}, "properties.x.type"),
                  ({"type": ["string", 5]}, "properties.x.type"),
                  ({"multipleOf": 0}, "properties.x.multipleOf"),
                  ({"minLength": "3"}, "properties.x.minLength"),
                  ({"exclusiveMinimum": True}, "properties.x.exclusiveMinimum"),
                  ({"format": {}}, "properties.x.format"),
                  ({"anyOf": []}, "properties.x.anyOf"),
                  ({"items": 5}, "properties.x.items"),
                  ({"$id": "urn:x"}, "properties.x: '$id'"),
                  ({"anyOf": [{"type": "null"}, {"$ref": "#/properties/x"}]}, "refers to itself"),
                  ):
    try:
        MCP("c", "1").tool(lambda **kw: {}, name="k",
                           input_schema={"type": "object", "properties": {"x": bad}})
        got = "registered"
    except TypeError as e:
        got = says in str(e) or str(e)
    check(f"input_schema= with {json.dumps(bad)}: TypeError naming {says!r}", got, True)

for Srv, make in ((Server, WsgiClient), (ASGIServer, AsgiClient)):
    T = f"[{Srv.__name__}] "
    cl = make(Srv(given_mcp()))
    r = call(cl, "raw", {"n": 2, "when": "2026-01-02", "item": {"x": 1.5}})
    check(T + "arguments arrive by name as the JSON sent, not converted",
          r.get("structuredContent"),
          {"got": {"n": 2, "when": "2026-01-02", "item": {"x": 1.5}},
           "kinds": {"n": "int", "when": "str", "item": "dict"}})
    r = call(cl, "raw", {"n": 0})
    check(T + "an argument the given schema refuses is an isError result",
          (r.get("isError"), r["content"][0]["text"]),
          (True, "Invalid arguments for tool raw: n must be >= 1"))
    check(T + "an argument the given schema does not name is refused too",
          call(cl, "raw", {"n": 1, "who": "me"}).get("isError"), True)
    # A handler without **kwargs gets only the names its schema lists, by
    # each way a schema lists one (the fixtures in given_mcp say which
    # review found each); others are refused, even when the schema is open.
    wide = {"need": 1, "extra": 2, "shape": "c", "radius": 3, "addr": "x", "opt_x": 4,
            "side": 5, "any1": 6, "one1": 7}
    got, wanted = [], []
    for tool, args, want in (
            ("search", {"q": "x"}, (None, {"debug": False})),
            ("search", {"q": "x", "debug": True}, (True, "unexpected ['debug']")),
            ("composed", {"a": 5, "b": "y"}, (None, {"a": 5, "b": "y"})),
            ("composed", {"a": 5, "c": 1}, (True, "unexpected ['c']")),
            ("wide", wide, (None, {"need": 1, "extra": 2, "radius": 3, "addr": "x",
                                   "opt_x": 4, "hidden": 0})),
            ("wide", {"need": 1, "hidden": 1}, (True, "unexpected ['hidden']")),
            ("deps", {"card": "c", "billing": "x", "a": "y", "b": "z"},
             (None, {"billing": "x", "b": "z", "debug": False})),
            ("deps", {"q": "", "debug": True}, (True, "unexpected ['debug']")),
            ("bare", {"x": 1}, (True, "unexpected ['x']"))):
        r = call(cl, tool, args)
        got.append((tool, r.get("isError"), r.get("structuredContent") or r["content"][0]["text"]))
        wanted.append((tool, want[0], f"Invalid arguments for tool {tool}: {want[1]}"
                       if want[0] else want[1]))
    check(T + "a handler without **kwargs gets the names its schema lists, each way, "
          "and no other", got, wanted)
    # Found by the same review (after 0.5.2): the message listed every unknown name (3 MB
    # for 250,000 of them), as one fixed in the checker before.
    many = {"q": "x", **{f"k{i:04d}": 1 for i in range(1000)}}
    check(T + "  an unexpected-name message names five and counts the rest",
          call(cl, "search", many)["content"][0]["text"],
          "Invalid arguments for tool search: unexpected ['k0000', 'k0001', 'k0002', "
          "'k0003', 'k0004', and 995 more]")
    check(T + "a handler with named parameters gets them, defaults included",
          [call(cl, "named", a).get("structuredContent") for a in ({"a": "x"}, {})],
          [{"a": "x"}, {"a": "none"}])
    good = {"opt": None, "d7": 3, "tree": {"tree": {"tree": {}}}, "root": {"opt": "s"},
            "any": [1, {"x": None}], "none": [], "top": 1, "p": {"q": 2},
            "word": "123", "slow": "a" * 40 + "!",
            # patternProperties is not enforced, so its properties are not
            # refused as "additional" either: the handler judges them.
            "pp": {"x-a": "1"}}
    check(T + "every keyword of the loose schema accepts what it allows (patterns unchecked)",
          call(cl, "loose", good).get("structuredContent"), good)
    check(T + "a root $ref to a schema with no type of its own: checked from there",
          [call(cl, "untyped_ref", {"x": 1}).get("structuredContent"),
           call(cl, "untyped_ref", {})["content"][0]["text"]],
          [{"x": 1}, "Invalid arguments for tool untyped_ref: missing required x"])
    check(T + "a root $ref to an object schema: checked from there",
          [call(cl, "by_ref", {"n": 1, "next": {"n": 2}}).get("structuredContent"),
           call(cl, "by_ref", {"n": 1, "next": {"m": 2}})["content"][0]["text"]],
          [{"n": 1, "next": {"n": 2}},
           "Invalid arguments for tool by_ref: missing required next.n"])
    check(T + "  and refuses what it forbids",
          [call(cl, "loose", a)["content"][0]["text"].split(": ", 1)[1]
           for a in ({"opt": 1}, {"d7": "x"}, {"tree": {"tree": 5}}, {"root": {"d7": "x"}},
                     {"never": 1}, {"none": [1]}, {"top": "x"}, {"p": {"q": "x"}})],
          ["opt must be string or null", "d7 must be integer", "tree.tree must be object",
           "root.d7 must be integer", "never is not allowed", "none[0] is not allowed",
           "top must be integer", "p.q must be integer"])

POOL.shutdown(wait=False)
logging.getLogger("micromcp").handlers.clear()
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
