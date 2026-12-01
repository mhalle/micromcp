"""The TaskRunner seam (docs/design/tasks.md, 12.2), with no Django: a tool
whose tasks run elsewhere, beside in-process tasks on one server. A small
in-memory runner, defined here, plays the queue. Covers registration,
start -> handle, a runner that declines (inline), get/cancel/update routing,
owner binding, raw JSON arguments in both modes, `tool_result`/`tool_error`,
runners that raise or misbehave, over WSGI `Server` and `ASGIServer`."""
import asyncio
import dataclasses
import datetime
import io
import json
import logging
import pathlib
import secrets
import sys
import threading
import time
from typing import TypedDict

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, Context, Error,
                      MemoryTaskStore, Principal, Server, TaskRecord, TaskRunner)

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


def logged(since, text, level=logging.ERROR):
    return any(text in r.getMessage() and r.levelno >= level for r in CAPTURE.records[since:])


try:
    from jsonschema import Draft202012Validator
    SCHEMA = json.loads((pathlib.Path(__file__).parent / "schemas" / "tasks-v2.schema.json")
                        .read_text())
except ImportError:                       # pragma: no cover - the test group has it
    Draft202012Validator = SCHEMA = None


def valid(shape, result):
    if SCHEMA is None:
        return []
    v = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{shape}"})
    return sorted(e.message for e in v.iter_errors(result))


# ── clients for both transports (as in test_tasks.py) ────────────────────────
def request(method, params=None, *, declare=True, name=None, legacy=False, token=None):
    params = dict(params or {})
    hdrs = {"content-type": "application/json", "accept": "application/json"}
    if legacy:
        hdrs["mcp-protocol-version"] = "2025-11-25"
    else:
        caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
        params["_meta"] = {META_VER: PROTOCOL, META_CAPS: caps}
        hdrs.update({"mcp-protocol-version": PROTOCOL, "mcp-method": method})
        name = name if name is not None else params.get("taskId") or params.get("name")
        if name is not None:
            hdrs["mcp-name"] = name
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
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
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(15)


def rpc(client, method, params=None, **k):
    status, hdrs, data = client.send(*request(method, params, **k))
    return status, (json.loads(data) if data else None), hdrs


def result(reply):
    return reply[1].get("result")


def error(reply):
    e = reply[1].get("error") or {}
    return reply[0], e.get("code"), e.get("message")


def call(client, tool, args=None, **k):
    reply = rpc(client, "tools/call", {"name": tool, "arguments": args or {}}, **k)
    return result(reply) or reply[1]


def get(client, tid, **k):
    return rpc(client, "tasks/get", {"taskId": tid}, **k)


def wait_for(client, tid, limit=60.0):
    # The limit only guards against hanging: a loaded machine can take seconds.
    end = time.monotonic() + limit
    while True:
        r = result(get(client, tid)) or {}
        if r.get("status") in ("completed", "failed", "cancelled") or time.monotonic() > end:
            return r
        time.sleep(0.02)


# ── a runner: an in-memory "queue" whose jobs the test finishes by hand ──────
class FakeRunner:
    def __init__(self, prefix):
        self.prefix, self.jobs, self.calls = prefix, {}, []
        self.lock = threading.Lock()
        self.decline = self.raise_start = self.raise_get = False
        self.bad_record = None           # a function (rec) -> what start returns instead

    def start(self, core, tool, kwargs, owner, now):
        self.calls.append(("start", tool, kwargs, owner, threading.current_thread().name))
        if self.raise_start:
            raise RuntimeError("secret detail from the queue")
        if self.decline:
            return None
        rec = TaskRecord(task_id=f"{self.prefix}-{secrets.token_urlsafe(24)}", owner=owner,
                         tool=tool, status="working", created=now, updated=now,
                         deadline=now + 60, expires=now + 60, message="queued")
        with self.lock:
            self.jobs[rec.task_id] = {"rec": rec, "kwargs": kwargs}
        return rec if self.bad_record is None else self.bad_record(rec)

    def get(self, core, task_id, now):
        self.calls.append(("get", task_id, threading.current_thread().name))
        if self.raise_get:
            raise RuntimeError("queue is down")
        with self.lock:
            job = self.jobs.get(task_id)
            return None if job is None else dataclasses.replace(job["rec"])

    def cancel(self, core, rec, now):
        self.calls.append(("cancel", rec.task_id))
        with self.lock:
            r = self.jobs[rec.task_id]["rec"]
            r.status, r.message, r.updated = "cancelled", "Cancelled", now

    def finish(self, core, tid, value):
        """Play the worker: run elsewhere, report the result through the core."""
        with self.lock:
            r = self.jobs[tid]["rec"]
            r.status, r.result, r.message, r.updated = (
                "completed", core.tool_result(r.tool, value), None, time.time())

    def rewrite(self, tid, **fields):
        with self.lock:
            r = self.jobs[tid]["rec"]
            for k, v in fields.items():
                setattr(r, k, v)

    def gets(self):
        return [c for c in self.calls if c[0] == "get"]


class Shape(TypedDict):
    n: int


SEEN: dict = {}
GATE = threading.Event()


def build(r1, r2) -> MCP:
    mcp = MCP("runner-test", "1")

    @mcp.tool(task=True, runner=r1)
    def job(day: datetime.date, who: Principal, n: int = 1) -> dict:
        """Runs on r1's queue; reports the types it received."""
        return {"day": type(day).__name__, "n": n, "who": (who or {}).get("sub")}

    @mcp.tool(task="required", runner=r1)
    def must(x: int) -> dict:
        """Only as a task."""
        return {"x": x}

    @mcp.tool(task=True, runner=r2)
    def other(x: int) -> dict:
        """Runs on r2's queue."""
        return {"x": x}

    @mcp.tool(task=True, runner=r1)
    def shaped(n: int) -> Shape:
        """Has an outputSchema."""
        return {"n": n}

    @mcp.tool(task=True)
    def local(x: int) -> dict:
        """An in-process task."""
        return {"x": x}

    @mcp.tool(task=True)
    def localdate(day: datetime.date) -> str:
        """In-process: arguments are still converted."""
        return type(day).__name__

    @mcp.tool(task=True)
    async def gated(ctx: Context) -> str:
        """An in-process task that runs until cancelled or released."""
        while not GATE.is_set():
            await asyncio.sleep(0.01)
        return "released"

    return mcp


# ── registration ─────────────────────────────────────────────────────────────
print("registration: runner= is checked")
r = FakeRunner("reg")
m = MCP("reg", "1")
check("a FakeRunner is a TaskRunner", isinstance(r, TaskRunner), True)
check("runner= without task= refused",
      raises(lambda: m.tool(runner=r)(lambda x=1: x), ValueError), "ValueError")
check("runner= with task=False refused",
      raises(lambda: m.tool(task=False, runner=r)(lambda: 1), ValueError), "ValueError")


class NoCancel:
    def start(self, *a):
        return None

    def get(self, *a):
        return None


class BadGet(NoCancel):
    get = None

    def cancel(self, *a):
        return None


check("a runner without cancel refused",
      raises(lambda: m.tool(task=True, runner=NoCancel())(lambda: 1), TypeError), "TypeError")
check("a runner whose get is not callable refused",
      raises(lambda: m.tool(task=True, runner=BadGet())(lambda: 1), TypeError), "TypeError")
check("a string is not a runner",
      raises(lambda: m.tool(task=True, runner="queue")(lambda: 1), TypeError), "TypeError")


def with_ctx(ctx: Context) -> str:
    return "x"


check("a Context parameter refused",
      raises(lambda: m.tool(task=True, runner=r)(with_ctx), ValueError), "ValueError")
check("  and nothing was registered", "with_ctx" in m.tools, False)
for ok in (True, "required"):
    check(f"task={ok!r} with a runner accepted",
          raises(lambda o=ok: m.tool(name=f"ok{o}", task=o, runner=r)(lambda: 1), Exception),
          None)
check("the entry keeps its runner", m.tools["okTrue"]["_runner"] is r, True)

print("discovery: a runner tool advertises the extension")
only = MCP("only", "1")
only.tool(lambda x=1: x, name="q", task=True, runner=FakeRunner("o"))
c = WsgiClient(Server(only))
caps = result(rpc(c, "server/discover"))["capabilities"]
check("io.modelcontextprotocol/tasks listed", caps.get("extensions", {}).get(TASKS_EXT), {})
osrv = Server(only)
made, real_init = [], MemoryTaskStore.__init__
MemoryTaskStore.__init__ = lambda self, *a, **k: (made.append(self), real_init(self, *a, **k))[1]
try:
    check("tasks/get of an unknown ID on a runner-only server: Task not found",
          error(get(WsgiClient(osrv), "nope")), (400, -32602, "Task not found"))
finally:
    MemoryTaskStore.__init__ = real_init
check("  and no in-process store was made for it", made, [])


# ── the bulk, once per transport ─────────────────────────────────────────────
def suite(kind, make):
    T = f"[{kind}] "
    Srv = Server if kind == "WSGI" else ASGIServer
    r1, r2 = FakeRunner("one"), FakeRunner("two")
    app = Srv(build(r1, r2), tasks=MemoryTaskStore(), task_poll=0.5, max_tasks=1)
    c = make(app)

    print(f"{T}tools/call: start -> handle")
    h = call(c, "job", {"day": "2026-01-02"})
    check(T + "a task handle", (h.get("resultType"), h.get("status")), ("task", "working"))
    check(T + "the runner's ID", h.get("taskId", "").startswith("one-"), True)
    check(T + "statusMessage from the record", h.get("statusMessage"), "queued")
    check(T + "ttlMs from expires - created", h.get("ttlMs"), 60000)
    check(T + "pollIntervalMs from task_poll", h.get("pollIntervalMs"), 500)
    check(T + "no cacheScope on a task", "cacheScope" in h, False)
    check(T + "CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    st = [x for x in r1.calls if x[0] == "start"][-1]
    check(T + "start got the raw JSON values, Principal passed as is (None)",
          st[2], {"day": "2026-01-02", "who": None})
    check(T + "start got no owner (no authenticate=)", st[3], None)
    check(T + "start ran off the loop, on the request pool",
          st[4].startswith("micromcp-worker"), True)
    tid = h["taskId"]

    print(f"{T}tasks/get routes to the runner")
    g = result(get(c, tid))
    check(T + "working, queued", (g.get("status"), g.get("statusMessage")), ("working", "queued"))
    check(T + "GetTaskResult (working) fits the schema", valid("GetTaskResult", g), [])
    check(T + "get ran off the loop", r1.gets()[-1][2].startswith("micromcp-worker"), True)
    r1.finish(app, tid, {"day": "str", "n": 1, "who": None})
    g = result(get(c, tid))
    check(T + "completed, with the runner's result inlined",
          (g.get("status"), g["result"].get("structuredContent")),
          ("completed", {"day": "str", "n": 1, "who": None}))
    check(T + "GetTaskResult (completed) fits the schema", valid("GetTaskResult", g), [])

    print(f"{T}max_tasks is not consumed by runner tasks")
    hs = [call(c, "job", {"day": "2026-01-03"}) for _ in range(3)]
    check(T + "three runner tasks with max_tasks=1", [x.get("resultType") for x in hs],
          ["task"] * 3)
    lh = call(c, "local", {"x": 4})
    check(T + "an in-process task still starts", lh.get("resultType"), "task")
    ldone = wait_for(c, lh["taskId"])
    check(T + "in-process task completes beside them",
          (ldone.get("status"), ldone["result"]["structuredContent"]), ("completed", {"x": 4}))

    print(f"{T}tool_result is exactly what an in-process task stores")
    check(T + "tool_result('local', value) == the in-process result",
          app.tool_result("local", {"x": 4}), ldone["result"])
    check(T + "the envelope is there",
          {k: app.tool_result("local", 1)[k] for k in ("resultType", "ttlMs", "cacheScope")},
          {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"})
    bad = app.tool_result("shaped", {"n": "nope"})
    check(T + "an outputSchema mismatch is isError",
          (bad.get("isError"), "outputSchema" in bad["content"][0]["text"]), (True, True))
    check(T + "an unregistered tool: LookupError",
          raises(lambda: app.tool_result("ghost", 1), LookupError), "LookupError")
    raw = app.tool_result("local", b"\x00")
    check(T + "content conversion problems are isError too", raw.get("isError"), True)
    e = app.tool_error("job failed: ValueError")
    check(T + "tool_error: an enveloped isError result",
          ({k: v for k, v in e.items() if k != "_meta"},
           "io.modelcontextprotocol/serverInfo" in e["_meta"]),
          ({"content": [{"type": "text", "text": "job failed: ValueError"}], "isError": True,
            "resultType": "complete", "ttlMs": 0, "cacheScope": "private"}, True))
    check(T + "tool_error wants a str", raises(lambda: app.tool_error(3), TypeError), "TypeError")

    print(f"{T}raw JSON arguments in both modes; conversion stays for other tools")
    r = call(c, "job", {"day": "2026-01-02", "n": 3}, declare=False)
    check(T + "inline: the function sees the string, not a date",
          (r.get("resultType"), r.get("structuredContent")),
          ("complete", {"day": "str", "n": 3, "who": None}))
    check(T + "an in-process task still gets a date",
          wait_for(c, call(c, "localdate", {"day": "2026-01-02"})["taskId"])
          ["result"]["content"][0]["text"], "date")
    r = call(c, "job", {"day": 5})
    check(T + "schema validation still runs: bad arguments are an inline isError",
          (r.get("resultType"), r.get("isError")), ("complete", True))

    print(f"{T}required, and a runner that declines")
    check(T + "task='required' without the extension: -32021",
          error(rpc(c, "tools/call", {"name": "must", "arguments": {"x": 1}}, declare=False))[:2],
          (400, -32021))
    check(T + "task='required' declared: a task",
          call(c, "must", {"x": 1}).get("resultType"), "task")
    r1.decline = True
    n = len(r1.calls)
    r = call(c, "must", {"x": 9})
    r1.decline = False
    check(T + "start returned None: runs inline",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"x": 9}))
    check(T + "  after asking the runner", r1.calls[n][0], "start")

    print(f"{T}routing with two runners and the in-process store")
    h2 = call(c, "other", {"x": 2})
    check(T + "the second runner's ID", h2["taskId"].startswith("two-"), True)
    n1 = len(r1.gets())
    g = result(get(c, h2["taskId"]))
    check(T + "found through the second runner", g.get("taskId"), h2["taskId"])
    check(T + "  after the first was asked", len(r1.gets()), n1 + 1)
    gh = call(c, "gated")
    n1, n2 = len(r1.gets()), len(r2.gets())
    check(T + "an in-process task is found after both runners said no",
          result(get(c, gh["taskId"])).get("status"), "working")
    check(T + "  both runners were asked once", (len(r1.gets()) - n1, len(r2.gets()) - n2),
          (1, 1))
    unknown = get(c, "x" * 43)
    check(T + "an ID nobody issued: Task not found", error(unknown), (400, -32602, "Task not found"))

    print(f"{T}tasks/cancel and tasks/update")
    hc = call(c, "job", {"day": "2026-01-04"})
    reply = rpc(c, "tasks/cancel", {"taskId": hc["taskId"]})
    check(T + "cancel of a runner task: acknowledged with {}",
          {k: v for k, v in result(reply).items() if k != "_meta"},
          {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"})
    check(T + "  runner.cancel was called", ("cancel", hc["taskId"]) in r1.calls, True)
    check(T + "  and the runner's status shows", result(get(c, hc["taskId"])).get("status"),
          "cancelled")
    n = len([x for x in r1.calls if x[0] == "cancel"])
    rpc(c, "tasks/cancel", {"taskId": hc["taskId"]})
    check(T + "cancel of a finished runner task: acknowledged, runner not asked again",
          len([x for x in r1.calls if x[0] == "cancel"]), n)
    reply = rpc(c, "tasks/cancel", {"taskId": gh["taskId"]})
    check(T + "cancel of an in-process task beside it still works",
          (reply[0], wait_for(c, gh["taskId"]).get("status")), (200, "cancelled"))
    hu = call(c, "job", {"day": "2026-01-05"})
    reply = rpc(c, "tasks/update", {"taskId": hu["taskId"], "inputResponses": {}})
    check(T + "update of a runner task: acknowledged", reply[0], 200)
    check(T + "update of an unknown task: Task not found",
          error(rpc(c, "tasks/update", {"taskId": "nope", "inputResponses": {}})),
          (400, -32602, "Task not found"))
    check(T + "tasks/get without declaring the extension: -32021",
          error(get(c, hu["taskId"], declare=False))[:2], (400, -32021))
    check(T + "tasks/get with a mismatched Mcp-Name: -32020",
          error(get(c, hu["taskId"], name="other"))[:2], (400, -32020))

    print(f"{T}records a runner must not be trusted with")
    hx = call(c, "job", {"day": "2026-01-06"})
    r1.rewrite(hx["taskId"], expires=time.time() - 1)
    check(T + "an expired record: Task not found", error(get(c, hx["taskId"])), error(unknown))
    hy = call(c, "job", {"day": "2026-01-06"})
    r1.rewrite(hy["taskId"], task_id="someone-else")
    since = len(CAPTURE.records)
    check(T + "a record for another ID: Task not found", error(get(c, hy["taskId"])),
          error(unknown))
    check(T + "  logged", logged(since, "not the record for the ID asked"), True)

    print(f"{T}a runner that raises")
    since = len(CAPTURE.records)
    r1.raise_get = True
    try:
        check(T + "get raises: its own tasks read as not found",
              error(get(c, tid)), (400, -32602, "Task not found"))
        check(T + "  logged with the exception", logged(since, "raised in get"), True)
        check(T + "  the other runner's tasks are still found",
              result(get(c, h2["taskId"])).get("taskId"), h2["taskId"])
        check(T + "  and in-process tasks too", result(get(c, lh["taskId"])).get("status"),
              "completed")
        check(T + "  an unknown ID answers as before", error(get(c, "x" * 43)), error(unknown))
    finally:
        r1.raise_get = False
    since = len(CAPTURE.records)
    r1.raise_start = True
    try:
        reply = rpc(c, "tools/call", {"name": "job", "arguments": {"day": "2026-01-07"}})
    finally:
        r1.raise_start = False
    check(T + "start raises: 500, Internal error", error(reply), (500, -32603, "Internal error"))
    check(T + "  the runner's message is not in the response",
          "secret detail" in json.dumps(reply[1]), False)
    check(T + "  logged with the exception", any(
        "failed to start" in x.getMessage() and x.exc_info for x in CAPTURE.records[since:]),
        True)
    for label, fn in (("not a TaskRecord", lambda rec: {"taskId": "x"}),
                      ("an ID with a space", lambda rec: dataclasses.replace(rec, task_id="a b")),
                      ("an ID over MAX_URI", lambda rec: dataclasses.replace(rec,
                                                                             task_id="a" * 2049)),
                      ("another owner", lambda rec: dataclasses.replace(rec, owner="mallory")),
                      ("an unknown status", lambda rec: dataclasses.replace(rec, status="done"))):
        r1.bad_record = fn
        since = len(CAPTURE.records)
        try:
            reply = rpc(c, "tools/call", {"name": "job", "arguments": {"day": "2026-01-08"}})
        finally:
            r1.bad_record = None
        check(T + f"start returns {label}: logged 500",
              (error(reply), logged(since, "bad record")), ((500, -32603, "Internal error"), True))

    print(f"{T}owner binding")

    def authenticate(headers):
        token = headers.get("authorization", "").removeprefix("Bearer ")
        return {"alice": {"sub": "alice"}, "bob": {"sub": "bob"},
                "nosub": {"name": "carol"}}.get(token)
    a1, a2 = FakeRunner("one"), FakeRunner("two")
    authed = Srv(build(a1, a2), tasks=MemoryTaskStore(), authenticate=authenticate)
    ac = make(authed)
    h = call(ac, "job", {"day": "2026-01-02"}, token="alice")
    st = [x for x in a1.calls if x[0] == "start"][-1]
    check(T + "start got the owner key derived as for in-process tasks",
          st[3], json.dumps([None, "alice"]))
    check(T + "  and the Principal, as is", st[2]["who"], {"sub": "alice"})
    check(T + "the owner reads it", result(get(ac, h["taskId"], token="alice")).get("taskId"),
          h["taskId"])
    theirs = get(ac, h["taskId"], token="bob")
    check(T + "another principal: Task not found", error(theirs),
          (400, -32602, "Task not found"))
    check(T + "  indistinguishable from an unknown ID", theirs[1]["error"],
          get(ac, "y" * 43, token="bob")[1]["error"])
    check(T + "anonymous: not found", error(get(ac, h["taskId"]))[1], -32602)
    n = len(a1.calls)
    check(T + "another principal cannot cancel it",
          error(rpc(ac, "tasks/cancel", {"taskId": h["taskId"]}, token="bob"))[1], -32602)
    check(T + "  runner.cancel was not called", [x for x in a1.calls[n:] if x[0] == "cancel"], [])
    check(T + "another principal cannot update it",
          error(rpc(ac, "tasks/update", {"taskId": h["taskId"], "inputResponses": {}},
                    token="bob"))[1], -32602)
    since, n = len(CAPTURE.records), len(a1.calls)
    reply = rpc(ac, "tools/call", {"name": "job", "arguments": {"day": "2026-01-02"}},
                token="nosub")
    check(T + "a principal with no owner key: 500", error(reply)[:2], (500, -32603))
    check(T + "  logged, naming task_owner=", logged(since, "task_owner="), True)
    check(T + "  and the runner was never asked", [x for x in a1.calls[n:] if x[0] == "start"],
          [])
    r = call(ac, "job", {"day": "2026-01-02"}, declare=False, token="nosub")
    check(T + "inline, the same principal is fine (no task to bind)",
          r.get("structuredContent"), {"day": "str", "n": 1, "who": None})


suite("WSGI", WsgiClient)
suite("ASGI", AsgiClient)

print("2025-era client: a runner tool runs inline, with raw arguments")
lr1, lr2 = FakeRunner("one"), FakeRunner("two")
lg = WsgiClient(Server(build(lr1, lr2), tasks=MemoryTaskStore(), legacy="stateless"))
r = result(rpc(lg, "tools/call", {"name": "must", "arguments": {"x": 4}}, legacy=True))
check("task='required' runs inline", (r.get("structuredContent"), "resultType" in r),
      ({"x": 4}, False))
r = result(rpc(lg, "tools/call", {"name": "job", "arguments": {"day": "2026-01-02"}},
               legacy=True))
check("the function sees the string", r.get("structuredContent", {}).get("day"), "str")
check("no runner was asked", [x for x in lr1.calls if x[0] == "start"], [])

print("an Error a runner raises does not choose the answer")


class Picky(FakeRunner):
    def start(self, core, tool, kwargs, owner, now):
        raise Error(-32050, "leaky runner text", status=418)


pm = MCP("picky", "1")
pm.tool(lambda: 1, name="p", task=True, runner=Picky("p"))
reply = rpc(WsgiClient(Server(pm)), "tools/call", {"name": "p", "arguments": {}})
check("still a 500 Internal error", error(reply), (500, -32603, "Internal error"))

print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
