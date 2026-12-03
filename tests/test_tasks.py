"""The Tasks extension (io.modelcontextprotocol/tasks): a tools/call answered
with a task handle, then tasks/get, tasks/cancel, and tasks/update, over both
transports. One suite for the feature, in the order of docs/design/tasks.md:
the API of 3.1 and 3.2, the limits of 4, the wire behavior of 5.1 to 5.7, the
security of 6.2, the explicit store of 7 and 14, and the notes of 11.

Every check that goes through HTTP drives the WSGI `Server` with an environ and
the `ASGIServer` with scope/receive/send on one long-lived event loop (a task
outlives the request that created it, so a per-request `asyncio.run` would kill
it). Result shapes are checked against the vendored ext-tasks v2 schema,
tests/schemas/tasks-v2.schema.json, when jsonschema is installed. Each section
runs on its own: an exception inside one is counted as a FAIL named after it,
and the rest still run."""
import asyncio
import datetime
import io
import json
import logging
import pathlib
import re
import sys
import threading
import time
import traceback
from typing import TypedDict

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (MCP, META_CAPS, META_SUB, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, Context,
                      Error, MemoryTaskStore, Principal, Server, Unauthorized, _Fork)

OK = FAIL = 0
TAG = ""                                  # "[WSGI] " or "[ASGI] " while a section runs


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {TAG}{label}")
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


# ── every log record, to show task IDs never appear above debug ─────────────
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
SEEN_IDS: set = set()

# ── schema ───────────────────────────────────────────────────────────────────
try:
    from jsonschema import Draft202012Validator
    SCHEMA = json.loads((pathlib.Path(__file__).parent / "schemas" / "tasks-v2.schema.json")
                        .read_text())
except ImportError:                       # pragma: no cover - the test group has it
    Draft202012Validator = SCHEMA = None


def valid(shape, result):
    """Schema errors for `result` as the vendored `shape`, or [] when it fits."""
    if SCHEMA is None:
        return []
    v = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{shape}"})
    return sorted(e.message for e in v.iter_errors(result))


ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
SSE = "application/json, text/event-stream"
AUTO = object()                           # "derive the Mcp-Name header from the body"
TERMINAL = ("completed", "failed", "cancelled")
INVALID_PARAMS, INTERNAL_ERROR, HEADER_MISMATCH, MISSING_CAPABILITY = -32602, -32603, -32020, -32021
NOT_FOUND = (400, INVALID_PARAMS, "Task not found")


# ── clients for both transports ──────────────────────────────────────────────
def request(method, params=None, *, declare=True, name=AUTO, legacy=False, rid=1, accept=None):
    """(headers, raw body) for one request. `name` is the Mcp-Name header:
    derived from params.taskId or params.name by default, left out when None,
    or the string given."""
    params = dict(params or {})
    hdrs = {"content-type": "application/json", "accept": accept or "application/json"}
    if legacy:
        hdrs["mcp-protocol-version"] = "2025-11-25"
    else:
        caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
        params["_meta"] = {META_VER: PROTOCOL, META_CAPS: caps, **params.get("_meta", {})}
        hdrs.update({"mcp-protocol-version": PROTOCOL, "mcp-method": method})
        if name is AUTO:
            name = params.get("taskId") or params.get("name")
            name = name if isinstance(name, str) else None
        if name is not None:
            hdrs["mcp-name"] = name
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    return hdrs, json.dumps(body).encode()


def messages(hdrs, data: bytes):
    """Every JSON-RPC message of a response: the frames of an SSE stream, or
    the one JSON body."""
    if hdrs.get("content-type", "").startswith("text/event-stream"):
        return [json.loads(ln[6:]) for ln in data.split(b"\n") if ln.startswith(b"data: ")]
    return [json.loads(data)] if data.strip() else []


class WsgiClient:
    kind = "WSGI"

    def __init__(self, app):
        self.app = app

    def send(self, hdrs, raw):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/", "CONTENT_LENGTH": str(len(raw)),
               "wsgi.input": io.BytesIO(raw)}
        for k, v in hdrs.items():
            key = k.upper().replace("-", "_")
            env[key if key in ("CONTENT_TYPE",) else "HTTP_" + key] = v
        box = {}

        def start(status, headers):
            box["s"], box["h"] = int(status.split()[0]), {k.lower(): v for k, v in headers}
        data = b"".join(self.app(env, start))
        return box["s"], box["h"], data


class AsgiClient:
    """Drives the ASGI app on one long-lived loop in a thread, as uvicorn
    would. After the final body chunk `receive` reports a client disconnect, as
    a client that has its answer and hangs up would: a task must not depend on
    the request that created it."""
    kind = "ASGI"

    def __init__(self, app):
        self.app = app
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def send(self, hdrs, raw):
        async def go():
            scope = {"type": "http", "method": "POST", "path": "/",
                     "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()]}
            given, done = False, asyncio.Event()

            async def receive():
                nonlocal given
                if not given:
                    given = True
                    return {"type": "http.request", "body": raw, "more_body": False}
                await done.wait()
                return {"type": "http.disconnect"}

            msgs = []

            async def send(m):
                msgs.append(m)
                if m["type"] == "http.response.body" and not m.get("more_body"):
                    done.set()
            try:
                await self.app(scope, receive, send)
            finally:
                done.set()
            start = msgs[0]
            return (start["status"],
                    {k.decode(): v.decode() for k, v in start["headers"]},
                    b"".join(m.get("body", b"") for m in msgs[1:]))
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(15)

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(15)


def rpc(client, method, params=None, **k):
    """(status, body, headers): a JSON body, or an SSE stream's last frame."""
    status, hdrs, data = client.send(*request(method, params, **k))
    msgs = messages(hdrs, data)
    body = msgs[-1] if msgs else None
    res = (body or {}).get("result") or {}
    if isinstance(res.get("taskId"), str):
        SEEN_IDS.add(res["taskId"])
    return status, body, hdrs


def result(reply):
    return reply[1].get("result")


def error(reply):
    e = reply[1].get("error") or {}
    return reply[0], e.get("code"), e.get("message")


def start(client, tool, args=None, **k):
    """Call a task tool; the task handle's result."""
    reply = rpc(client, "tools/call", {"name": tool, "arguments": args or {}}, **k)
    return result(reply) or reply[1]


def get(client, tid, **k):
    return rpc(client, "tasks/get", {"taskId": tid}, **k)


def cancel(client, tid, **k):
    return rpc(client, "tasks/cancel", {"taskId": tid}, **k)


def update(client, tid, responses=None, **k):
    return rpc(client, "tasks/update", {"taskId": tid, "inputResponses": responses or {}}, **k)


POLLED_BAD: list = []                     # polls of wait_for that were not a valid GetTaskResult


def wait_for(client, tid, statuses=TERMINAL, limit=60.0):
    """Poll tasks/get until the task reaches one of `statuses`. The limit only
    guards against hanging: a loaded machine can take seconds per task. Every
    reply is checked as it arrives: a GetTaskResult with resultType complete."""
    end = time.monotonic() + limit
    while True:
        reply = get(client, tid)
        r = result(reply)
        if r is None:
            POLLED_BAD.append(("error", reply[0], reply[1].get("error")))
            return {}
        errs = valid("GetTaskResult", r)
        if errs or r.get("resultType") != "complete":
            POLLED_BAD.append((r.get("status"), r.get("resultType"), errs))
        if r.get("status") in statuses or time.monotonic() > end:
            return r
        time.sleep(0.02)


def parse_ts(t):
    return datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))


def run_ms(task):
    """Milliseconds from a Task's createdAt to its lastUpdatedAt: for a finished
    task, how long it ran, as the wire itself says."""
    return (parse_ts(task["lastUpdatedAt"]) - parse_ts(task["createdAt"])) / datetime.timedelta(
        milliseconds=1)


def until(pred, limit=60.0):
    end = time.monotonic() + limit
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def call_result(res):
    """The CallToolResult part of a result: what an inline call and a task's
    inlined `result` share. The per-response envelope fields may differ."""
    return {k: v for k, v in (res or {}).items()
            if k not in ("resultType", "ttlMs", "cacheScope", "_meta")}


def acknowledgment_keys(r):
    """What an empty acknowledgment carries beyond the envelope fields."""
    return sorted(set(r or {"x": 1}) - {"resultType", "_meta", "ttlMs", "cacheScope"})


def requires_tasks(reply):
    """The extension a -32021 error names in data.requiredCapabilities."""
    data = (reply[1].get("error") or {}).get("data") or {}
    return ((data.get("requiredCapabilities") or {}).get("extensions") or {}).get(TASKS_EXT)


# ── the tools ────────────────────────────────────────────────────────────────
RELEASE = threading.Event()        # lets `gated` and `status` tasks finish
DEAF = threading.Event()           # lets `syncdeaf` finish
SEEN: dict = {}                    # what handlers observed


class Out(TypedDict):
    n: int


def build(max_result=None) -> MCP:
    mcp = MCP("tasks-test", "1")

    @mcp.tool(task=True)
    def quick(x: int) -> dict:
        """Returns at once."""
        return {"x": x}

    @mcp.tool(task=True)
    def echo(text: str) -> str:
        """Returns text content only."""
        return text

    @mcp.tool(task="required")
    def need(x: int) -> dict:
        """Only as a task."""
        return {"x": x}

    @mcp.tool
    def plain() -> str:
        """Never a task: no task= at all."""
        return "inline"

    @mcp.tool(task=False)
    def never() -> str:
        """Never a task: task=False explicitly."""
        return "inline"

    @mcp.tool(task=True)
    def boom(msg: str = "kaboom") -> str:
        """An ordinary exception."""
        raise ValueError(msg)

    @mcp.tool(task=True)
    def rpcfail() -> str:
        """A JSON-RPC error."""
        raise Error(-32050, "custom failure", data={"k": 1})

    @mcp.tool(task=True)
    def unauth() -> str:
        """Unauthorized inside a running task."""
        raise Unauthorized()

    @mcp.tool(task=True)
    def typed() -> Out:
        """Breaks its outputSchema."""
        return {"n": "not an int"}

    @mcp.tool(task=True)
    async def gated(ctx: Context) -> dict:
        """Waits for RELEASE; stops when cancelled."""
        SEEN["gated_runs"] = SEEN.get("gated_runs", 0) + 1
        SEEN["gated_task_id"] = ctx.task_id
        SEEN["gated_streaming"] = ctx.streaming
        await ctx.report_progress(1, 2, "halfway")
        await ctx.info("a log line, dropped for a task")
        while not RELEASE.is_set():
            await asyncio.sleep(0.01)
        return {"released": True}

    @mcp.tool(task=True)
    async def stubborn(ctx: Context) -> str:
        """Runs until cancelled; records what it saw."""
        SEEN["stubborn_started"] = True
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            SEEN["stubborn_cancelled"] = ctx.cancelled
            raise

    @mcp.tool(task=True)
    async def sleeper(ctx: Context) -> dict:
        """Runs until cancelled or timed out, noting how that reached it."""
        end = time.monotonic() + 60     # only against hanging: a cancel or timeout ends it
        try:
            while time.monotonic() < end:
                if ctx.cancelled:
                    SEEN["sleeper"] = "flag"
                    return {"stopped": True}
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            SEEN["sleeper"] = "cancelled-error"
            raise
        SEEN["sleeper"] = "ran-out"
        return {"slept": True}

    @mcp.tool(task=True)
    def syncpoll(ctx: Context) -> str:
        """A sync handler that polls ctx.cancelled."""
        SEEN["syncpoll_thread"] = threading.current_thread().name
        end = time.monotonic() + 60     # only against hanging: a cancel ends it
        while not ctx.cancelled and time.monotonic() < end:
            time.sleep(0.01)
        SEEN["syncpoll_saw_cancel"] = ctx.cancelled
        return "stopped"

    @mcp.tool(task=True)
    def syncdeaf() -> str:
        """A sync handler that never polls: it runs until the test lets it go."""
        SEEN["syncdeaf_started"] = True
        DEAF.wait(60)
        SEEN["syncdeaf_finished"] = True
        return "done anyway"

    @mcp.tool(task=True)
    def chatty(ctx: Context) -> str:
        """Floods set_status from a pool thread, then waits."""
        began = time.monotonic()
        for i in range(50):
            ctx.set_status(f"m{i}")
            time.sleep(0.005)
        SEEN["chatty_took"] = time.monotonic() - began
        while not RELEASE.is_set():
            time.sleep(0.01)
        return "quiet now"

    @mcp.tool(task=True)
    async def status(ctx: Context) -> dict:
        """set_status from an async handler, then waits."""
        ctx.set_status("phase A")
        while not RELEASE.is_set():
            await asyncio.sleep(0.01)
        return {"ok": True}

    @mcp.tool(task=True)
    async def loud(ctx: Context) -> dict:
        """Logs at several levels; the logs go nowhere in a task."""
        await ctx.debug("d")
        await ctx.info("i")
        await ctx.warning("w")
        await ctx.log("error", {"structured": True}, logger="t")
        return {"logged": True}

    @mcp.tool(task=True)
    async def ctxinfo(ctx: Context) -> dict:
        """Reports how Context sees this run."""
        return {"task_id": ctx.task_id, "streaming": ctx.streaming}

    @mcp.tool(task=True)
    def big() -> str:
        """A result over the size cap."""
        return "x" * (max_result or 10) * 2

    @mcp.tool(task=True, guards=[lambda p: False])
    def hidden() -> str:
        """Denied to everyone."""
        return "secret"

    def scope(principal):
        raise Unauthorized.insufficient_scope("admin")

    @mcp.tool(task=True, guards=[scope])
    def scoped() -> str:
        """Needs a scope nobody has."""
        return "ok"

    @mcp.tool(task=True)
    def who(p: Principal) -> str:
        """The caller's sub."""
        return (p or {}).get("sub", "nobody")

    return mcp


# A server with no task tool at all.
bare = MCP("bare", "1")


@bare.tool
def one() -> dict:
    """An ordinary tool."""
    return {"v": 1}


def serve(kind, mcp=None, **opts):
    """A client for a server of this transport. The task store is explicit
    (design 14): a MemoryTaskStore unless the section passes its own."""
    opts.setdefault("tasks", MemoryTaskStore())
    if kind == "WSGI":
        return WsgiClient(Server(mcp or build(), **opts))
    return AsgiClient(ASGIServer(mcp or build(), **opts))


class SlowTail(MemoryTaskStore):
    """Writes a task's end, then waits for the test before it returns: holds
    open the gap a slow machine leaves between the record reading ended and
    whatever the server does next."""
    blocking = True                    # called off the event loop

    def __init__(self):
        super().__init__()
        self.tail, self.gate = threading.Event(), threading.Event()

    def transition(self, task_id, now, **kw):
        done = super().transition(task_id, now, **kw)
        if kw.get("status") in TERMINAL:
            self.tail.set()
            self.gate.wait(60)         # only against hanging: the test opens it
        return done


class HeldStore(MemoryTaskStore):
    """While `hold` is set, reads see the store as if no time had passed: a
    finished task here lives a fraction of a second, less than a loaded machine
    can take between two polls, and the test must read it before it expires."""
    hold = True

    def get(self, task_id, now):
        return super().get(task_id, float("-inf") if self.hold else now)


class NoTasks:
    """A runner that never makes a task: each call runs inline."""
    def start(self, server, tool, arguments, owner, now):
        return None

    def get(self, server, task_id, now):
        return None

    def cancel(self, server, record, now):
        pass


# ── section machinery ────────────────────────────────────────────────────────
SECTIONS = []
ONCE = (None,)                            # a section that does not depend on the transport


def section(title, kinds=("WSGI", "ASGI")):
    def deco(fn):
        SECTIONS.append((title, fn, kinds))
        return fn
    return deco


# 0 ─ the harness: the schema validator can fail ─────────────────────────────
@section("harness: the schema validator accepts the spec's examples and rejects near misses",
         ONCE)
def s_harness(kind):
    if SCHEMA is None:
        print("  SKIP  jsonschema is not installed")
        return
    handle = {"resultType": "task", "taskId": "786512e2-9e0d-44bd-8f29-789f320fe840",
              "status": "working", "createdAt": "2025-11-25T10:30:00Z",
              "lastUpdatedAt": "2025-11-25T10:50:00Z", "ttlMs": 3600000, "pollIntervalMs": 5000}
    check("the spec's example handle fits CreateTaskResult", valid("CreateTaskResult", handle), [])
    check("a handle with resultType complete is rejected",
          bool(valid("CreateTaskResult", {**handle, "resultType": "complete"})), True)
    done = {**handle, "resultType": "complete", "status": "completed",
            "result": {"content": [{"type": "text", "text": "Hello, Luca!"}], "isError": False}}
    check("the spec's example completed task fits GetTaskResult", valid("GetTaskResult", done), [])
    check("a completed task without result is rejected",
          bool(valid("GetTaskResult", {k: v for k, v in done.items() if k != "result"})), True)
    failed = {**handle, "resultType": "complete", "status": "failed",
              "error": {"code": -32603, "message": "API rate limit exceeded"}}
    check("the spec's example failed task fits GetTaskResult", valid("GetTaskResult", failed), [])
    check("a string ttlMs is rejected", bool(valid("GetTaskResult", {**failed, "ttlMs": "60"})),
          True)
    check("an empty acknowledgment fits CancelTaskResult",
          valid("CancelTaskResult", {"resultType": "complete"}), [])
    check("an empty acknowledgment fits UpdateTaskResult",
          valid("UpdateTaskResult", {"resultType": "complete"}), [])


# 3.1 ─ the API ──────────────────────────────────────────────────────────────
@section("3.1: task= and the server options are validated at registration", ONCE)
def s_registration(kind):
    m = MCP("reg", "1")
    for bad in (1, 0, "yes", "Required", None):
        check(f"task={bad!r} refused",
              raises(lambda b=bad: m.tool(task=b)(lambda: None), ValueError), "ValueError")
    for ok in (False, True, "required"):
        check(f"task={ok!r} accepted",
              raises(lambda o=ok: m.tool(name=f"t{o}", task=o)(lambda: 1), Exception), None)
    check("the extension cannot be declared by hand",
          raises(lambda: MCP("x", extensions={TASKS_EXT: {}}), ValueError), "ValueError")
    for kw in ({"task_timeout": 0}, {"task_timeout": float("inf")}, {"task_poll": -1},
               {"task_result_ttl": -1}, {"task_workers": 0}, {"max_tasks": True},
               {"task_owner": "sub"}, {"tasks": object()}):
        check(f"server option {kw} refused",
              raises(lambda k=kw: Server(build(), **{"tasks": MemoryTaskStore(), **k}),
                     (ValueError, TypeError)) in ("ValueError", "TypeError"), True)


@section("3.1: task= against what the client declared (table 3.1)")
def s_table31(kind):
    c = serve(kind)
    r = start(c, "quick", {"x": 1})
    check("task=True, declared: a task", r.get("resultType"), "task")
    r = start(c, "quick", {"x": 2}, declare=False)
    check("task=True, not declared: inline result",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"x": 2}))
    r = start(c, "need", {"x": 3})
    check("task='required', declared: a task", r.get("resultType"), "task")
    reply = rpc(c, "tools/call", {"name": "need", "arguments": {"x": 3}}, declare=False)
    check("task='required', not declared: -32021 under 400", error(reply)[:2],
          (400, MISSING_CAPABILITY))
    check("  data names the extension", reply[1]["error"].get("data"),
          {"requiredCapabilities": {"extensions": {TASKS_EXT: {}}}})
    for tool in ("plain", "never"):
        for declare in (True, False):
            r = start(c, tool, declare=declare)
            check(f"task={'False (default)' if tool == 'plain' else 'False'}, "
                  f"declared={declare}: inline", r.get("resultType"), "complete")
    # A client that declares other extensions but not this one has not declared it.
    other = {"extensions": {"io.example/other": {}}}
    reply = rpc(c, "tools/call", {"name": "need", "arguments": {"x": 1},
                                  "_meta": {META_CAPS: other}})
    check("declaring a different extension is not declaring this one", error(reply)[:2],
          (400, MISSING_CAPABILITY))


# 3.2 ─ Context in task mode ─────────────────────────────────────────────────
@section("3.2: the handler's Context in a task (table 3.2)")
def s_context(kind):
    c = serve(kind)
    h = start(c, "gated")
    tid = h["taskId"]
    until(lambda: (result(get(c, tid)) or {}).get("statusMessage") == "halfway")
    r = result(get(c, tid))
    check("report_progress message becomes statusMessage", r.get("statusMessage"), "halfway")
    check("  while the task is still working", r.get("status"), "working")
    check("ctx.task_id is the task's ID", SEEN.get("gated_task_id"), tid)
    check("ctx.streaming is False", SEEN.get("gated_streaming"), False)
    RELEASE.set()
    r = wait_for(c, tid)
    check("log lines were dropped without error; completed", r.get("status"), "completed")
    check("  the last status message stays", r.get("statusMessage"), "halfway")
    RELEASE.clear()

    h = start(c, "status")
    tid = h["taskId"]
    until(lambda: (result(get(c, tid)) or {}).get("statusMessage") == "phase A")
    check("ctx.set_status sets statusMessage", result(get(c, tid)).get("statusMessage"), "phase A")
    RELEASE.set()
    check("  and the task then completes", wait_for(c, tid).get("status"), "completed")
    RELEASE.clear()

    r = wait_for(c, start(c, "loud")["taskId"])
    check("log calls at every level do not break a task", r.get("status"), "completed")
    check("  and the result is intact", r.get("result", {}).get("structuredContent"),
          {"logged": True})

    r = start(c, "ctxinfo", declare=False)
    check("ctx.task_id is None in an inline call",
          (r.get("structuredContent") or {}).get("task_id", "missing"), None)

    print("  3.2: set_status from a pool thread is spaced a second apart")
    store = c.app._task_store()
    calls = []
    real = store.set_message

    def spy(task_id, message, now):
        calls.append(message)
        return real(task_id, message, now)
    store.set_message = spy
    h = start(c, "chatty")
    tid = h["taskId"]
    until(lambda: (result(get(c, tid)) or {}).get("statusMessage") == "m49", 30.0)
    check("the latest message lands", result(get(c, tid)).get("statusMessage"), "m49")
    # The handler records how long its loop took just after its last message,
    # and on a slow machine that message can land first: wait for the record.
    until(lambda: "chatty_took" in SEEN, 30.0)
    # The first message is written at once and the latest waiting one each
    # second after: two writes for a loop that takes a quarter second, and
    # one more for each whole second a slow machine stretches it to.
    allowed = 2 + int(SEEN["chatty_took"])
    check(f"50 messages in {SEEN['chatty_took']:.2f}s, at most {allowed} store writes",
          len(calls) <= allowed, True)
    RELEASE.set()
    check("completed", wait_for(c, tid).get("status"), "completed")
    RELEASE.clear()
    del store.set_message


@section("3.2: a Context outside a task", ONCE)
def s_context_outside(kind):
    ctx = Context()
    check("task_id is None", ctx.task_id, None)
    check("set_status is a no-op", ctx.set_status("ignored"), None)
    check("set_status wants a str", raises(lambda: ctx.set_status(3), TypeError), "TypeError")


# 4 ─ where the work runs: limits ────────────────────────────────────────────
@section("4: max_tasks")
def s_max_tasks(kind):
    c = serve(kind, max_tasks=1)
    first = start(c, "gated")
    until(lambda: SEEN.get("gated_runs"))
    reply = rpc(c, "tools/call", {"name": "gated", "arguments": {}})
    check("max_tasks reached: 503 server busy", error(reply), (503, INTERNAL_ERROR, "server busy"))
    check("  a non-task call still runs", start(c, "plain").get("resultType"), "complete")
    RELEASE.set()
    wait_for(c, first["taskId"])
    after = start(c, "quick", {"x": 1})
    check("  a slot frees when a task ends", after.get("resultType"), "task")
    # The refused call and this one reached the server in that order, so a
    # refused handler that had started would have started before this task's
    # end: only the first call ever ran `gated`.
    wait_for(c, after["taskId"])
    check("  and the refused call's handler never ran", SEEN.get("gated_runs"), 1)
    RELEASE.clear()


@section("4: a task's slot is free once its end can be read")
def s_slot_free(kind):
    tail = SlowTail()
    c = serve(kind, tasks=tail, max_tasks=1)
    for tool, args, want in (("quick", {"x": 1}, "completed"), ("rpcfail", None, "failed"),
                             ("stubborn", None, "cancelled")):
        tail.tail.clear()
        tail.gate.clear()
        SEEN.pop("stubborn_started", None)
        tid = start(c, tool, args)["taskId"]
        if want == "cancelled":
            until(lambda: SEEN.get("stubborn_started"))
            cancel(c, tid)
        until(tail.tail.is_set)
        check(f"held just after its end is written, the task reads {want}",
              result(get(c, tid)).get("status"), want)
        nxt = start(c, "quick", {"x": 2})
        check("  and the next task starts at once, not 503 server busy",
              nxt.get("resultType"), "task")
        tail.gate.set()
        # That task's own end passes the open gate; wait for it so the next
        # round's hold point is its own.
        wait_for(c, nxt.get("taskId") or tid)


@section("4: a task cancelled before its first step", ONCE)
def s_cancel_before_start(kind):
    # Found by review after 0.6.0: a tasks/cancel that reached the loop before
    # the task's first step cancelled a coroutine that never ran its body, so
    # its cleanup never ran: the record stayed "working" and the slot was
    # never given back (503 server busy for good with max_tasks=1). Two
    # handle() calls with nothing between them leave the loop no step to take.
    srv = ASGIServer(build(), tasks=MemoryTaskStore(), max_tasks=1)

    async def go():
        async def ask(method, params):
            return (await srv.handle("POST", *request(method, params)))[1]
        tid = (await ask("tools/call", {"name": "stubborn", "arguments": {}}))["result"]["taskId"]
        await ask("tasks/cancel", {"taskId": tid})
        for _ in range(3000):           # its end is being recorded; the bound only guards a hang
            ended = await ask("tasks/get", {"taskId": tid})
            if ended["result"]["status"] != "working":
                break
            await asyncio.sleep(0.01)
        nxt = await ask("tools/call", {"name": "quick", "arguments": {"x": 1}})
        return ended["result"]["status"], (nxt.get("result") or nxt.get("error"))
    status, nxt = asyncio.run(go())
    check("the cancel ends it: cancelled", status, "cancelled")
    check("  and its slot is free: the next task starts", nxt.get("resultType"), "task")

    # Found by review after 0.6.0: a close() already scheduled when the task
    # was created cancels it before its first step, which the yield above
    # cannot prevent. The store's create() schedules it there.
    class Closing(MemoryTaskStore):
        armed = True

        def create(self, rec):
            out = super().create(rec)
            if Closing.armed:                    # the first task only
                Closing.armed = False
                asyncio.get_running_loop().call_soon(srv.close)
            return out
    srv = ASGIServer(build(), tasks=Closing(), max_tasks=1)

    async def shut():
        async def ask(method, params):
            return (await srv.handle("POST", *request(method, params)))[1]
        tid = (await ask("tools/call", {"name": "stubborn", "arguments": {}}))["result"]["taskId"]
        ended = (await ask("tasks/get", {"taskId": tid}))["result"]["status"]
        for _ in range(100):            # the slot comes back once the cancel lands
            nxt = await ask("tools/call", {"name": "quick", "arguments": {"x": 1}})
            if "result" in nxt:
                break
            await asyncio.sleep(0.01)
        return ended, (nxt.get("result") or nxt.get("error"))
    ended, nxt = asyncio.run(shut())
    check("closed before its first step: failed", ended, "failed")
    check("  and its slot is free all the same", nxt.get("resultType"), "task")


class CancelHeld(MemoryTaskStore):
    """Holds a tasks/cancel in its store call, on an aux thread, until the
    test opens `gate`."""
    blocking = True

    def __init__(self):
        super().__init__()
        self.cancelling, self.gate = threading.Event(), threading.Event()

    def request_cancel(self, task_id, now):
        out = super().request_cancel(task_id, now)
        self.cancelling.set()
        self.gate.wait(60)                 # only against hanging: the test opens it
        return out


@section("4: a cancel as the task ends cancels no write", ONCE)
def s_cancel_at_end(kind):
    # Found by review after 0.6.0 (and in 0.5.2): a tasks/cancel that landed
    # while a finished task's end waited for a store thread cancelled the
    # write itself. The record said "working" until it expired, its result
    # lost, and a client could only run the work again. Held open here: the
    # cancel holds one aux thread, a job the other, and a second job queues
    # ahead of the end, for the cancel's thread to take when it returns.
    def held_end(shut):
        m, gate = MCP("end", "1"), {}

        @m.tool(task=True)
        async def tail() -> dict:
            await gate["go"].wait()
            return {"v": 42}
        store, busy = CancelHeld(), threading.Event()
        srv = ASGIServer(m, tasks=store, workers=4)

        async def go():
            gate["go"] = asyncio.Event()

            async def ask(method, params):
                return (await srv.handle("POST", *request(method, params)))[1]

            async def until_(pred):             # the bound only guards a hang
                for _ in range(6000):
                    if pred():
                        return True
                    await asyncio.sleep(0.01)
                return False
            tid = (await ask("tools/call", {"name": "tail", "arguments": {}}))["result"]["taskId"]
            run = srv._runs[tid]
            cancelling = asyncio.create_task(ask("tasks/cancel", {"taskId": tid}))
            held = await until_(store.cancelling.is_set)
            srv._aux.submit(busy.wait, 60)
            srv._aux.submit(busy.wait, 60)
            gate["go"].set()
            held = held and await until_(lambda: srv._aux.size == 2 and srv._aux.inflight == 4)
            store.gate.set()
            await cancelling                    # the cancel has reached the run
            if shut:
                # Once the run's own task has ended: close(), then what a
                # loop's shutdown does to what is left.
                held = held and await until_(run.handle.done)
                await asyncio.sleep(0)          # its done-callbacks, already queued, run
                srv.close()
                rest = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                for t in rest:
                    t.cancel()
                await asyncio.gather(*rest, return_exceptions=True)
            busy.set()
            held = held and await until_(lambda: srv._aux.inflight == 0)
            return held, store.get(tid, time.time())
        try:
            return asyncio.run(go())
        finally:
            store.gate.set()
            busy.set()
            srv.close()
    held, rec = held_end(shut=False)
    check("held: the end queued behind the cancel and two jobs", held, True)
    check("the end is recorded all the same: completed, with its result",
          (rec.status, (rec.result or {}).get("structuredContent")), ("completed", {"v": 42}))
    # Found by the review of that fix: a cancelled run left `_runs` while its
    # end was still being written, so a close() then could not find it, and
    # the loop's shutdown cancelled the write: "working" again, for good.
    held, rec = held_end(shut=True)
    check("closed while its end waits, then the loop shut down: held", held, True)
    check("  the record ends all the same: failed, server shut down",
          (rec.status, rec.message), ("failed", "server shut down"))


@section("4: task_timeout, and a result over max_body")
def s_timeout(kind):
    c = serve(kind, task_timeout=0.2)
    h = start(c, "sleeper")
    check("ttlMs follows task_timeout", h["ttlMs"], int((0.2 + 3600) * 1000))
    r = wait_for(c, h["taskId"])
    check("past task_timeout: failed -32603 task timed out", (r.get("status"), r.get("error")),
          ("failed", {"code": INTERNAL_ERROR, "message": "task timed out"}))
    check("  the failure is not the handler's own end", SEEN.get("sleeper") != "ran-out", True)
    check("  GetTaskResult (timed out) fits the schema", valid("GetTaskResult", r), [])
    until(lambda: "sleeper" in SEEN)
    check("  the handler saw the timeout as a cancellation",
          SEEN.get("sleeper") in ("flag", "cancelled-error"), True)

    c = serve(kind, build(max_result=5000), max_body=5000)
    r = wait_for(c, start(c, "big")["taskId"])
    check("6.3: a result over max_body: failed -32603",
          (r.get("status"), r.get("error", {}).get("code")), ("failed", INTERNAL_ERROR))


@section("4: close() fails running tasks")
def s_close(kind):
    c = serve(kind)
    h = start(c, "stubborn")
    c.app.close()
    r = wait_for(c, h["taskId"])
    check("after close(): failed, not working", (r.get("status"), r.get("error")),
          ("failed", {"code": INTERNAL_ERROR, "message": "server shut down"}))


@section("4: ASGI lifespan shutdown fails running tasks", kinds=("ASGI",))
def s_lifespan(kind):
    c = serve(kind)
    h = start(c, "stubborn")

    async def lifespan(app):
        msgs = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
        out = []

        async def receive():
            return msgs.pop(0)

        async def send(m):
            out.append(m["type"])
        await app({"type": "lifespan"}, receive, send)
        return out
    c.run(lifespan(c.app))
    check("failed with server shut down", wait_for(c, h["taskId"]).get("error", {}).get("message"),
          "server shut down")


@section("4: WSGI: timeout= does not apply to a task", kinds=("WSGI",))
def s_wsgi_timeout(kind):
    c = serve(kind, timeout=0.2)
    h = start(c, "gated")
    time.sleep(0.4)                       # past timeout=0.2: a lower bound, which is sound
    check("still working past the request timeout", result(get(c, h["taskId"])).get("status"),
          "working")
    RELEASE.set()
    check("and completes", wait_for(c, h["taskId"]).get("status"), "completed")
    RELEASE.clear()
    # The handler runs until the test opens its gate, so "past timeout=" is
    # an order the test sets, not a duration a slow machine could stretch.
    h = start(c, "syncdeaf")
    until(lambda: SEEN.get("syncdeaf_started"))
    time.sleep(0.4)
    DEAF.set()
    check("a sync task outlives timeout= too", wait_for(c, h["taskId"]).get("status"),
          "completed")
    DEAF.clear()


# 5.1 ─ discovery ────────────────────────────────────────────────────────────
@section("5.1: discovery advertises the extension only with a task tool")
def s_discovery(kind):
    c = serve(kind)
    caps = result(rpc(c, "server/discover"))["capabilities"]
    check("discover lists io.modelcontextprotocol/tasks", caps.get("extensions", {}).get(TASKS_EXT),
          {})
    caps = result(rpc(c, "server/discover", declare=False))["capabilities"]
    check("  whatever the requesting client declared", caps.get("extensions", {}).get(TASKS_EXT), {})
    b = serve(kind, bare, tasks=None)
    caps = result(rpc(b, "server/discover"))["capabilities"]
    check("no task tool: not advertised", TASKS_EXT in (caps.get("extensions") or {}), False)
    s, body, _ = rpc(b, "tasks/get", {"taskId": "x"})
    check("no task tool: tasks/get is an unknown method", (s, body["error"]["code"]), (404, -32601))
    answers = [result(rpc(b, "tools/call", {"name": "one", "arguments": {}}, declare=d))
               for d in (True, False)]
    check("declaring the extension does not change a non-task server's answer",
          [(a.get("resultType"), a.get("structuredContent")) for a in answers],
          [("complete", {"v": 1})] * 2)
    check("tools/call with a wrong Mcp-Name is -32020",
          error(rpc(b, "tools/call", {"name": "one", "arguments": {}}, name="other"))[:2],
          (400, HEADER_MISMATCH))
    check("tools/call with no Mcp-Name is -32020",
          error(rpc(b, "tools/call", {"name": "one", "arguments": {}}, name=None))[:2],
          (400, HEADER_MISMATCH))


# 5.2 ─ the task handle ──────────────────────────────────────────────────────
@section("5.2: the task handle")
def s_handle(kind):
    c = serve(kind, task_poll=0.5)
    before = datetime.datetime.now(datetime.timezone.utc)
    reply = rpc(c, "tools/call", {"name": "quick", "arguments": {"x": 7}})
    after = datetime.datetime.now(datetime.timezone.utc)
    h = result(reply)
    check("answers 200", reply[0], 200)
    check("CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    check("status is working", h.get("status"), "working")
    check("no cacheScope on a task", "cacheScope" in h, False)
    check("no result or error on a handle", ("result" in h, "error" in h), (False, False))
    check("ttlMs while running = task_timeout + task_result_ttl",
          h.get("ttlMs"), int((3600 + 3600) * 1000))
    check("  and is an integer", type(h.get("ttlMs")), int)
    check("pollIntervalMs from task_poll", h.get("pollIntervalMs"), 500)
    check("  and is an integer", type(h.get("pollIntervalMs")), int)
    check("timestamps are ISO 8601 UTC",
          bool(ISO.match(h["createdAt"]) and ISO.match(h["lastUpdatedAt"])), True)
    # Between the moments just before and after the call, however long it
    # took; createdAt is cut to the millisecond.
    check("createdAt is the time of the call",
          before - datetime.timedelta(milliseconds=1) <= parse_ts(h["createdAt"]) <= after, True)
    check("lastUpdatedAt >= createdAt", parse_ts(h["lastUpdatedAt"]) >= parse_ts(h["createdAt"]),
          True)
    check("task ID is token_urlsafe(32)", len(h["taskId"]), 43)
    check("  and URL-safe", bool(re.fullmatch(r"[A-Za-z0-9_-]+", h["taskId"])), True)
    ids = [h["taskId"]] + [start(c, "quick", {"x": i})["taskId"] for i in range(9)]
    check("ten calls give ten distinct IDs", len(set(ids)), 10)
    common = max(next((n for n in range(len(a) + 1) if a[n:n + 1] != b[n:n + 1]), 0)
                 for i, a in enumerate(ids) for b in ids[i + 1:])
    check("no two IDs share a long prefix (not sequential)", common < 8, True)
    check("server identity in _meta", "io.modelcontextprotocol/serverInfo" in h["_meta"], True)

    done = wait_for(c, h["taskId"])
    check("returns: completed", done.get("status"), "completed")
    check("  with the CallToolResult inlined", done.get("result", {}).get("structuredContent"),
          {"x": 7})
    check("  as the inline call would answer it", done["result"].get("resultType"), "complete")
    check("GetTaskResult (completed) fits the schema", valid("GetTaskResult", done), [])
    check("GetTaskResult says resultType complete", done.get("resultType"), "complete")
    inline = start(c, "quick", {"x": 7}, declare=False)
    check("the inlined result is what the inline call returns",
          call_result(done.get("result")), call_result(inline))
    # The run time is read from the task's own timestamps (millisecond ISO
    # strings, so within rounding), not assumed short: a loaded machine can
    # take seconds to run even this tool.
    check("ttlMs once finished = run time + task_result_ttl",
          abs(done["ttlMs"] - 3600 * 1000 - run_ms(done)) <= 2, True)
    check("  and is an integer", type(done["ttlMs"]), int)
    check("lastUpdatedAt >= createdAt once finished",
          parse_ts(done["lastUpdatedAt"]) >= parse_ts(done["createdAt"]), True)
    texty = wait_for(c, start(c, "echo", {"text": "hello"})["taskId"])
    check("a text-only result is inlined as the inline call's",
          call_result(texty.get("result")),
          call_result(start(c, "echo", {"text": "hello"}, declare=False)))


@section("5.2: a Context tool gets one JSON object even from a client that accepts SSE")
def s_handle_json(kind):
    c = serve(kind)
    status, rh, data = c.send(*request("tools/call", {"name": "ctxinfo", "arguments": {}},
                                       accept=SSE))
    msgs = messages(rh, data)
    check("content type is JSON", (status, rh.get("content-type", "").split(";")[0]),
          (200, "application/json"))
    check("  one JSON object, a task handle", (len(msgs), msgs[0]["result"]["resultType"]),
          (1, "task"))
    check("  carrying no progress or log frames", [m.get("method") for m in msgs if "method" in m],
          [])
    tid = msgs[0]["result"]["taskId"]
    SEEN_IDS.add(tid)
    check("  its task completes", wait_for(c, tid).get("status"), "completed")
    if kind == "ASGI":
        # Control: the same request undeclared streams on ASGI, so the JSON
        # answer above is the task path's doing.
        status, rh, data = c.send(*request("tools/call", {"name": "ctxinfo", "arguments": {}},
                                           declare=False, accept=SSE))
        check("control: undeclared, the same tool streams", rh.get("content-type"),
              "text/event-stream")
    status, rh, data = c.send(*request("tools/call", {"name": "need", "arguments": {"x": 1}},
                                       declare=False, accept=SSE))
    check("a required tool, undeclared: no stream (its -32021 keeps the 400)",
          (status, rh.get("content-type", "").split(";")[0]), (400, "application/json"))
    status, rh, data = c.send(*request("subscriptions/listen",
                                       {"notifications": {"taskIds": []}}, declare=False,
                                       accept=SSE))
    check("listen naming taskIds undeclared: no stream",
          (status, rh.get("content-type", "").split(";")[0]), (400, "application/json"))


@section("5.2: the store write completes before the handle is returned")
def s_handle_store(kind):
    class SlowStore(MemoryTaskStore):
        blocking = True

        def create(self, rec):
            time.sleep(0.2)
            super().create(rec)
    c = serve(kind, tasks=SlowStore())
    h = start(c, "quick", {"x": 4})
    check("tasks/get finds the handle at once", error(get(c, h["taskId"]))[0], 200)


@section("5.2: bad calls are answered at once, never as tasks")
def s_bad_calls(kind):
    c = serve(kind)
    reply = rpc(c, "tools/call", {"name": "nope", "arguments": {}})
    check("unknown tool -32602", error(reply)[:2], (400, INVALID_PARAMS))
    reply = rpc(c, "tools/call", {"name": "hidden", "arguments": {}})
    check("hidden tool answers like an unknown one", error(reply),
          (400, INVALID_PARAMS, "Unknown tool: hidden"))
    reply = rpc(c, "tools/call", {"name": "hidden", "arguments": {"x": "bad"}})
    check("a guard-denied tool with bad arguments still looks unknown", error(reply),
          (400, INVALID_PARAMS, "Unknown tool: hidden"))
    r = start(c, "quick", {"x": "seven"})
    check("bad arguments: inline isError", (r.get("resultType"), r.get("isError")),
          ("complete", True))
    r = start(c, "quick", {})
    check("a missing argument: inline isError, not a task",
          (r.get("resultType"), r.get("isError")), ("complete", True))
    reply = rpc(c, "tools/call", {"name": "scoped", "arguments": {}})
    check("guard's insufficient_scope: 403 with its challenge",
          (reply[0], "insufficient_scope" in reply[2].get("www-authenticate", "")), (403, True))


# 5.3 ─ how a run ends ───────────────────────────────────────────────────────
@section("5.3: how a run ends (table 5.3)")
def s_ends(kind):
    c = serve(kind)
    tid = start(c, "boom")["taskId"]
    r = wait_for(c, tid)
    check("ordinary exception: completed", r.get("status"), "completed")
    check("  with an isError result", (r["result"].get("isError"),
          r["result"]["content"][0]["text"]), (True, "kaboom"))
    check("  the same result as inline", call_result(r["result"]),
          call_result(start(c, "boom", declare=False)))
    check("  and no error field", "error" in r, False)
    check("GetTaskResult (isError) fits the schema", valid("GetTaskResult", r), [])
    r = wait_for(c, start(c, "typed")["taskId"])
    check("outputSchema mismatch: completed isError, as inline",
          (r.get("status"), r["result"].get("isError")), ("completed", True))
    r = wait_for(c, start(c, "rpcfail")["taskId"])
    check("micromcp.Error: failed", r.get("status"), "failed")
    check("  with {code, message, data}", r.get("error"),
          {"code": -32050, "message": "custom failure", "data": {"k": 1}})
    check("  statusMessage says why", r.get("statusMessage"), "custom failure")
    check("  and no result field", "result" in r, False)
    check("GetTaskResult (failed) fits the schema", valid("GetTaskResult", r), [])
    r = wait_for(c, start(c, "unauth")["taskId"])
    check("Unauthorized in a task: failed, with 401 as the error code, not an HTTP 401",
          (r.get("status"), r.get("error", {}).get("code")), ("failed", 401))

    SEEN.pop("stubborn_started", None)
    tid = start(c, "stubborn")["taskId"]
    until(lambda: SEEN.get("stubborn_started"))     # a cancel sent before it runs tests another thing
    r = result(get(c, tid))
    check("GetTaskResult (working) fits the schema", valid("GetTaskResult", r), [])
    cancel(c, tid)
    r = wait_for(c, tid)
    check("cancelled and unwound: cancelled", r.get("status"), "cancelled")
    check("  ctx.cancelled was true as it unwound", SEEN.get("stubborn_cancelled"), True)
    check("  no result and no error", ("result" in r, "error" in r), (False, False))
    check("GetTaskResult (cancelled) fits the schema", valid("GetTaskResult", r), [])


# 5.4 ─ the checks every task method makes ───────────────────────────────────
@section("5.4: tasks/get on a running task")
def s_get(kind):
    c = serve(kind)
    h = start(c, "gated")
    tid = h["taskId"]
    r = result(get(c, tid))
    check("GetTaskResult (working) fits the schema", valid("GetTaskResult", r), [])
    check("while running: working", r.get("status"), "working")
    check("  the same taskId echoed", r.get("taskId"), tid)
    check("  createdAt is stable between handle and get", r.get("createdAt"), h["createdAt"])
    check("  ttlMs is task_timeout + task_result_ttl", r.get("ttlMs"), 7200000)
    check("  no result while working", "result" in r, False)
    unknown = error(get(c, "A" * 43))
    check("unknown task: -32602 Task not found", unknown, NOT_FOUND)
    RELEASE.set()
    wait_for(c, tid)
    RELEASE.clear()


@section("5.4: every task method checks the extension, Mcp-Name, and taskId")
def s_checks(kind):
    c = serve(kind)
    tid = start(c, "gated")["taskId"]
    methods = (("tasks/get", {}), ("tasks/cancel", {}), ("tasks/update", {"inputResponses": {}}))
    for meth, extra in methods:
        reply = rpc(c, meth, {"taskId": tid, **extra}, declare=False)
        check(f"{meth} not declared: -32021 under 400", error(reply)[:2], (400, MISSING_CAPABILITY))
        check("  naming the extension", requires_tasks(reply), {})
    check("the undeclared cancel did nothing", result(get(c, tid)).get("status"), "working")
    for meth, extra in methods:
        reply = rpc(c, meth, {"taskId": tid, **extra}, name=None)
        check(f"{meth} without Mcp-Name: -32020", error(reply)[:2], (400, HEADER_MISMATCH))
        reply = rpc(c, meth, {"taskId": tid, **extra}, name="other")
        check(f"{meth} with an Mcp-Name that differs: -32020", error(reply)[:2],
              (400, HEADER_MISMATCH))
        for bad in (123, None, ["x"], {"id": tid}):
            reply = rpc(c, meth, {"taskId": bad, **extra}, name=tid)
            check(f"{meth} with taskId={bad!r}: -32602", error(reply)[:2], (400, INVALID_PARAMS))
        reply = rpc(c, meth, {**extra}, name=tid)
        check(f"{meth} with no taskId: -32602", error(reply)[:2], (400, INVALID_PARAMS))
    check("taskId must be a string",
          error(rpc(c, "tasks/get", {"taskId": 5}, name="5"))[:2], (400, INVALID_PARAMS))
    check("taskId is required", error(rpc(c, "tasks/get", {}, name=""))[:2],
          (400, INVALID_PARAMS))
    check("the refused cancels did not cancel", result(get(c, tid)).get("status"), "working")
    RELEASE.set()
    wait_for(c, tid)
    RELEASE.clear()


# 5.5 ─ cancel and update ────────────────────────────────────────────────────
@section("5.5: tasks/cancel")
def s_cancel(kind):
    c = serve(kind)
    tid = start(c, "gated")["taskId"]
    ack = cancel(c, tid)
    check("answers 200", ack[0], 200)
    check("the acknowledgment fits CancelTaskResult", valid("CancelTaskResult", result(ack)), [])
    check("  is an empty result", result(ack).get("resultType"), "complete")
    check("  with nothing beyond the envelope", acknowledgment_keys(result(ack)), [])
    check("  and carries no task fields", "status" in result(ack), False)
    check("the task ends cancelled", wait_for(c, tid).get("status"), "cancelled")
    again = cancel(c, tid)
    check("a second cancel of a cancelled task is acknowledged or ignored",
          result(again) is not None or error(again)[1] == INVALID_PARAMS, True)
    check("  it stays cancelled", result(get(c, tid)).get("status"), "cancelled")

    tid = start(c, "quick", {"x": 1})["taskId"]
    wait_for(c, tid)
    r = result(cancel(c, tid))
    check("cancel after the end: acknowledged", r.get("resultType"), "complete")
    check("CancelTaskResult fits the schema", valid("CancelTaskResult", r), [])
    g = result(get(c, tid))
    check("  and completed stands", g.get("status"), "completed")
    check("  with its result", (g.get("result") or {}).get("structuredContent"), {"x": 1})
    check("cancel of an unknown task: Task not found",
          error(cancel(c, "nope")), NOT_FOUND)

    tid = start(c, "syncpoll")["taskId"]
    until(lambda: "syncpoll_thread" in SEEN)
    check("sync task handlers run on the task pool",
          SEEN.get("syncpoll_thread", "").startswith("micromcp-task"), True)
    cancel(c, tid)
    until(lambda: "syncpoll_saw_cancel" in SEEN)
    check("tasks/cancel: a sync handler sees ctx.cancelled", SEEN.get("syncpoll_saw_cancel"), True)
    check("  and the task ends cancelled", wait_for(c, tid).get("status"), "cancelled")

    # The handler runs until the test lets it go, so the cancel is sure to
    # reach it while it runs, however slow the machine.
    # One task thread: the task started after the deaf handler is let go can
    # only run once that handler's thread has returned and handed back its
    # value. So when the second task has completed, the late result has had
    # its chance to be recorded, and the read below is not a matter of timing.
    c1 = serve(kind, task_workers=1)
    tid = start(c1, "syncdeaf")["taskId"]
    until(lambda: SEEN.get("syncdeaf_started"))
    cancel(c1, tid)
    check("a sync handler that never polls: cancelled", wait_for(c1, tid).get("status"),
          "cancelled")
    behind = start(c1, "quick", {"x": 1})["taskId"]
    DEAF.set()
    until(lambda: SEEN.get("syncdeaf_finished"))
    check("  the handler runs on to its end", SEEN.get("syncdeaf_finished"), True)
    check("  and the task behind it on the one thread then runs",
          wait_for(c1, behind).get("status"), "completed")
    g = result(get(c1, tid))
    check("  its late result is discarded (design 5.5)", (g.get("status"), "result" in g),
          ("cancelled", False))
    DEAF.clear()


@section("5.5: tasks/update")
def s_update(kind):
    c = serve(kind)
    tid = start(c, "gated")["taskId"]
    reply = update(c, tid, {})
    check("update of an existing task: 200", reply[0], 200)
    check("UpdateTaskResult fits the schema", valid("UpdateTaskResult", result(reply)), [])
    check("  and the acknowledgment is empty", acknowledgment_keys(result(reply)), [])
    r = result(update(c, tid, {"never-issued": {"action": "accept", "content": {"x": 1}}}))
    check("responses to keys never issued are ignored, and acknowledged", r.get("resultType"),
          "complete")
    check("  the task is still working", result(get(c, tid)).get("status"), "working")
    for bad, label in (("nope", "a string"), ([], "a list"), (None, "null"), (5, "a number")):
        reply = rpc(c, "tasks/update", {"taskId": tid, "inputResponses": bad})
        check(f"inputResponses as {label}: -32602", error(reply)[:2], (400, INVALID_PARAMS))
    check("tasks/update needs inputResponses",
          error(rpc(c, "tasks/update", {"taskId": tid}))[:2], (400, INVALID_PARAMS))
    check("tasks/update of an unknown task: Task not found",
          error(update(c, "nope", {})), NOT_FOUND)
    RELEASE.set()
    check("the task completes normally afterwards", wait_for(c, tid).get("status"), "completed")
    RELEASE.clear()
    r = result(update(c, tid, {"k": {"action": "x"}}))
    check("update of a finished task: empty acknowledgment", r.get("resultType"), "complete")


# 5.6 ─ subscriptions/listen ─────────────────────────────────────────────────
@section("5.6: subscriptions/listen and taskIds")
def s_listen(kind):
    c = serve(kind)
    tid = start(c, "quick", {"x": 1})["taskId"]
    wait_for(c, tid)
    sub = {"notifications": {"taskIds": [tid]}}
    reply = rpc(c, "subscriptions/listen", sub, declare=False)
    check("taskIds without the extension: -32021 under 400", error(reply)[:2],
          (400, MISSING_CAPABILITY))
    check("  naming the extension", requires_tasks(reply), {})
    reply = rpc(c, "subscriptions/listen", sub)
    check("taskIds with the extension: acknowledged", reply[0], 200)
    check("taskIds must be a list",
          error(rpc(c, "subscriptions/listen", {"notifications": {"taskIds": "x"}}))[:2],
          (400, INVALID_PARAMS))
    check("taskIds must be strings",
          error(rpc(c, "subscriptions/listen", {"notifications": {"taskIds": [1]}}))[:2],
          (400, INVALID_PARAMS))
    check("listen without taskIds needs no extension",
          rpc(c, "subscriptions/listen", {"notifications": {}}, declare=False)[0], 200)
    if kind == "ASGI":
        status, rh, data = c.send(*request("subscriptions/listen",
                                           {"notifications": {"taskIds": ["t"]}}, accept=SSE))
        msgs = messages(rh, data)
        acks = [m for m in msgs if m.get("method") == "notifications/subscriptions/acknowledged"]
        check("over SSE the acknowledgment is sent, once", len(acks), 1)
        check("  and lists no taskIds", (acks[0]["method"], acks[0]["params"]["notifications"]),
              ("notifications/subscriptions/acknowledged", {}))
        check("  and the listen request completes",
              (msgs[-1].get("result") or {}).get("_meta", {}).get(META_SUB) is not None, True)

        # The method's own contract, which the wire cannot show: the 400 above
        # is answered before the stream decision is ever asked for.
        async def streams(hdrs, raw):
            early, req = await c.app.prepare("POST", hdrs, raw)
            return c.app.wants_stream(req, hdrs)
        hdrs, raw = request("subscriptions/listen", {"notifications": {"taskIds": []}},
                            declare=False, accept=SSE)
        check("wants_stream: listen naming taskIds, undeclared, does not stream",
              c.run(streams(hdrs, raw)), False)


# 5.7 ─ expiry and purge ─────────────────────────────────────────────────────
@section("5.7: expiry and purge")
def s_expiry(kind):
    store = HeldStore()
    counts = {"purge": 0}
    real_purge = store.purge

    def purge(now):
        counts["purge"] += 1
        return real_purge(now)
    store.purge = purge
    c = serve(kind, tasks=store, task_result_ttl=0.2)
    h = start(c, "quick", {"x": 1})
    check("task creation purges", counts["purge"], 1)
    r = wait_for(c, h["taskId"])
    check("finished ttlMs is run time + task_result_ttl",
          (r.get("status"), abs(r.get("ttlMs", 0) - 200 - run_ms(r)) <= 2), ("completed", True))
    for _ in range(3):
        get(c, h["taskId"])
    check("other task requests do not purge within 30 s", counts["purge"], 1)
    # The 0.2 s began when the task ended, before the poll above saw it.
    store.hold = False
    time.sleep(0.3)
    check("expired: Task not found", error(get(c, h["taskId"])), NOT_FOUND)
    check("  like an unknown ID", error(get(c, h["taskId"])), error(get(c, "D" * 43)))
    check("  but the read did not delete it", h["taskId"] in store._recs, True)
    check("cancel of an expired task: Task not found", error(cancel(c, h["taskId"])), NOT_FOUND)
    check("update of an expired task: Task not found", error(update(c, h["taskId"])), NOT_FOUND)
    c.app._purged_at -= 31
    get(c, h["taskId"])
    check("after 30 s a task request purges", (counts["purge"], h["taskId"] in store._recs),
          (2, False))


# 6.2 ─ owner binding ────────────────────────────────────────────────────────
PRINCIPALS = {
    "alice": {"sub": "alice"},
    "bob": {"sub": "bob"},
    "alice-iss": {"sub": "alice", "claims": {"iss": "https://a.example"}},
    "idp1": {"sub": "dave", "client_id": "c1", "claims": {"iss": "https://idp.one"}},
    "idp1-other-client": {"sub": "dave", "client_id": "c2", "claims": {"iss": "https://idp.one"}},
    "idp2": {"sub": "dave", "claims": {"iss": "https://idp.two"}},
    "nosub": {"name": "carol"},
    "red1": {"team": "red", "sub": "r1"},
    "red2": {"team": "red", "sub": "r2"},
    "blue": {"team": "blue", "sub": "b1"},
}


def authenticate(headers):
    token = headers.get("authorization", "").removeprefix("Bearer ")
    return PRINCIPALS.get(token)


def as_(c, token, method, params, **k):
    hdrs, raw = request(method, params, **k)
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    status, rh, data = c.send(hdrs, raw)
    return status, json.loads(data), rh


@section("6.2: owner binding")
def s_owner(kind):
    c = serve(kind, authenticate=authenticate)
    h = result(as_(c, "alice", "tools/call", {"name": "who", "arguments": {}}))
    tid = h["taskId"]
    SEEN_IDS.add(tid)
    until(lambda: result(as_(c, "alice", "tasks/get", {"taskId": tid})).get("status") == "completed")
    check("the owner reads its task", result(as_(c, "alice", "tasks/get", {"taskId": tid}))
          ["result"]["content"][0]["text"], "alice")
    check("same sub, another issuer: not the owner",
          error(as_(c, "alice-iss", "tasks/get", {"taskId": tid}))[1], INVALID_PARAMS)
    check("anonymous: not the owner", error(as_(c, None, "tasks/get", {"taskId": tid}))[1],
          INVALID_PARAMS)

    # A task that is still running, to show nothing is changed by the others.
    tid = result(as_(c, "alice", "tools/call", {"name": "gated", "arguments": {}}))["taskId"]
    SEEN_IDS.add(tid)
    unknown = "x" * 43
    for method, extra in (("tasks/get", {}), ("tasks/cancel", {}),
                          ("tasks/update", {"inputResponses": {}})):
        theirs = as_(c, "bob", method, {"taskId": tid, **extra})
        missing = as_(c, "bob", method, {"taskId": unknown, **extra})
        check(f"{method} by another principal: Task not found", error(theirs), NOT_FOUND)
        check("  indistinguishable from an unknown task", (theirs[0], theirs[1]["error"]),
              (missing[0], missing[1]["error"]))
        check("  and no result", "result" in theirs[1], False)
    r = result(as_(c, "alice", "tasks/update", {"taskId": tid, "inputResponses": {}}))
    check("the owner's update is acknowledged", r.get("resultType"), "complete")
    RELEASE.set()
    until(lambda: result(as_(c, "alice", "tasks/get", {"taskId": tid})).get("status") == "completed")
    check("bob's cancel did not touch alice's task",
          result(as_(c, "alice", "tasks/get", {"taskId": tid})).get("status"), "completed")
    RELEASE.clear()
    tid = result(as_(c, "alice", "tools/call", {"name": "gated", "arguments": {}}))["taskId"]
    SEEN_IDS.add(tid)
    r = result(as_(c, "alice", "tasks/cancel", {"taskId": tid}))
    check("the owner's cancel is acknowledged", r.get("resultType"), "complete")
    until(lambda: result(as_(c, "alice", "tasks/get", {"taskId": tid})).get("status")
          == "cancelled")
    check("  and honored", result(as_(c, "alice", "tasks/get", {"taskId": tid})).get("status"),
          "cancelled")

    tid = result(as_(c, "idp1", "tools/call", {"name": "quick", "arguments": {"x": 1}}))["taskId"]
    SEEN_IDS.add(tid)
    check("the same sub and iss through another client reads it",
          error(as_(c, "idp1-other-client", "tasks/get", {"taskId": tid}))[0], 200)
    check("the same sub from another issuer does not",
          error(as_(c, "idp2", "tasks/get", {"taskId": tid}))[1], INVALID_PARAMS)

    before = len(CAPTURE.records)
    reply = as_(c, "nosub", "tools/call", {"name": "who", "arguments": {}})
    check("a principal with no key: 500", error(reply)[:2], (500, INTERNAL_ERROR))
    check("  logged, naming task_owner=", any(
        "task_owner=" in r.getMessage() and r.levelno >= logging.ERROR
        for r in CAPTURE.records[before:]), True)
    r = result(as_(c, "nosub", "tools/call", {"name": "quick", "arguments": {"x": 2}},
                   declare=False))
    check("  though it may still call the tool inline", r.get("structuredContent"), {"x": 2})
    anon = result(as_(c, None, "tools/call", {"name": "who", "arguments": {}}))
    check("no principal: the task has no owner",
          result(as_(c, "bob", "tasks/get", {"taskId": anon["taskId"]})).get("taskId"),
          anon["taskId"])

    c = serve(kind, authenticate=authenticate, task_owner=lambda p: p.get("name") or p.get("sub"))
    h = result(as_(c, "nosub", "tools/call", {"name": "quick", "arguments": {"x": 1}}))
    check("task_owner= derives the key", h.get("resultType"), "task")
    check("  and binds the task to it",
          (error(as_(c, "nosub", "tasks/get", {"taskId": h["taskId"]}))[0],
           error(as_(c, "alice", "tasks/get", {"taskId": h["taskId"]}))[1]), (200, INVALID_PARAMS))

    c = serve(kind, authenticate=authenticate,
              task_owner=lambda p: p.get("team") if isinstance(p, dict) else None)
    tid = result(as_(c, "red1", "tools/call", {"name": "quick", "arguments": {"x": 2}}))["taskId"]
    until(lambda: result(as_(c, "red2", "tasks/get", {"taskId": tid})).get("status") == "completed")
    check("task_owner=: red2 shares red1's key and reads the task",
          result(as_(c, "red2", "tasks/get", {"taskId": tid})).get("status"), "completed")
    check("  blue does not", error(as_(c, "blue", "tasks/get", {"taskId": tid}))[1],
          INVALID_PARAMS)
    check("task_owner= returning None: 500",
          error(as_(c, "nosub", "tools/call", {"name": "quick", "arguments": {"x": 1}}))[0], 500)

    c = serve(kind)
    tid = start(c, "quick", {"x": 3})["taskId"]
    check("no authenticate=: the ID alone suffices", wait_for(c, tid).get("status"), "completed")


# 7, 14 ─ the store is explicit ──────────────────────────────────────────────
def discover(app):
    return TASKS_EXT in result(rpc(WsgiClient(app), "server/discover"))["capabilities"].get(
        "extensions", {})


def ctor_error(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    return None


@section("14: the task store is explicit (design 14, 2026-11-30)", ONCE)
def s_explicit(kind):
    for cls in (Server, ASGIServer):
        msg = ctor_error(lambda c=cls: c(build()))
        check(f"{cls.__name__}: tasks=None over an in-process task tool raises ValueError",
              msg is not None, True)
        check("  naming the tool, tasks=, and MemoryTaskStore()",
              msg is not None and all(w in msg for w in ("'quick'", "tasks=", "MemoryTaskStore()")),
              True)
    one = MCP("required-only", "1")
    one.tool(lambda: 1, name="only", task="required")
    msg = ctor_error(lambda: Server(one))
    check("a task='required' tool alone raises too, naming it",
          msg is not None and "'only'" in msg, True)
    rmcp = MCP("runner-only", "1")
    rmcp.tool(lambda: "ran", name="queued", task=True, runner=NoTasks())
    check("only runner tools: no store needed", ctor_error(lambda: Server(rmcp)), None)
    check("  ASGI too", ctor_error(lambda: ASGIServer(rmcp)), None)
    check("tasks= given: no error", ctor_error(lambda: Server(build(), tasks=MemoryTaskStore())),
          None)

    print("  discovery lists the extension only when a task can be made")
    check("in-process task tool + store: advertised",
          discover(Server(build(), tasks=MemoryTaskStore())), True)
    check("runner tool, no store: advertised", discover(Server(rmcp)), True)
    check("store, no task tool: not advertised", discover(Server(bare, tasks=MemoryTaskStore())),
          False)
    check("no task tool, no store: not advertised", discover(Server(bare)), False)
    stored = WsgiClient(Server(bare, tasks=MemoryTaskStore()))
    check("store, no task tool: tasks/* still served", error(get(stored, "nope"))[1:],
          (INVALID_PARAMS, "Task not found"))
    rc = WsgiClient(Server(rmcp))
    check("a runner-only server answers tasks/get", error(get(rc, "nope"))[1:],
          (INVALID_PARAMS, "Task not found"))

    print("  a task tool registered after the server was built, with no store")
    MADE = []
    real_init = MemoryTaskStore.__init__

    def counting_init(self, *a, **k):
        MADE.append(self)
        real_init(self, *a, **k)
    MemoryTaskStore.__init__ = counting_init
    try:
        late = MCP("late", "1")
        late.tool(lambda: 1, name="plain")
        lsrv = Server(late)
        la = ASGIServer(late)             # built before the task tools, as lsrv

        @late.tool(task=True)
        def latetool(x: int) -> dict:
            """Registered too late for the constructor to see."""
            return {"x": x}

        @late.tool(task="required")
        def lateneed(x: int) -> dict:
            """Required, registered late."""
            return {"x": x}

        @late.tool(task=True)
        async def latectx(ctx: Context) -> str:
            """A Context tool, registered late."""
            return "ctx"
        lc = WsgiClient(lsrv)
        MADE.clear()
        before = len(CAPTURE.records)
        outs = [result(rpc(lc, "tools/call", {"name": "latetool", "arguments": {"x": i}},
                           declare=d)) for i, d in ((1, True), (2, True), (3, False), (4, True))]
        check("task=True runs inline, declared or not",
              [(o.get("structuredContent"), o.get("resultType")) for o in outs],
              [({"x": i}, "complete") for i in (1, 2, 3, 4)])
        logged = [r for r in CAPTURE.records[before:]
                  if r.levelno >= logging.ERROR and "'latetool'" in r.getMessage()]
        check("  exactly one error logged across four calls", len(logged), 1)
        check("  and it says to pass tasks=",
              "tasks=" in logged[0].getMessage() if logged else None, True)
        before = len(CAPTURE.records)
        check("task='required', declared: 500 Internal error",
              error(rpc(lc, "tools/call", {"name": "lateneed", "arguments": {"x": 1}})),
              (500, INTERNAL_ERROR, "Internal error"))
        check("  and the 500 is logged", any(
            r.levelno >= logging.ERROR and "'lateneed'" in r.getMessage()
            for r in CAPTURE.records[before:]), True)
        check("task='required', undeclared: still -32021",
              error(rpc(lc, "tools/call", {"name": "lateneed", "arguments": {"x": 1}},
                        declare=False))[:2], (400, MISSING_CAPABILITY))
        check("not advertised: no task can be made", discover(lsrv), False)
        check("tasks/get: unknown method, as with no task tool",
              error(get(lc, "nope"))[:2], (404, -32601))
        lac = AsgiClient(la)
        status, rh, data = lac.send(*request("tools/call", {"name": "latectx", "arguments": {}},
                                             accept=SSE))
        check("a late task=True Context tool, declared: may stream (it runs inline)",
              rh.get("content-type"), "text/event-stream")
        status, rh, data = lac.send(*request("tools/call", {"name": "lateneed",
                                                            "arguments": {"x": 1}}, accept=SSE))
        check("a late task='required' tool, declared: no stream (its 500 keeps its status)",
              (status, rh.get("content-type", "").split(";")[0]), (500, "application/json"))
        late.tool(lambda: "q", name="latequeued", task=True, runner=NoTasks())
        check("a runner tool added later: advertised again", discover(lsrv), True)
        check("  and tasks/* served: Task not found", error(get(lc, "nope"))[1:],
              (INVALID_PARAMS, "Task not found"))
        check("  the store-less task=True tool still runs inline", result(rpc(
            lc, "tools/call", {"name": "latetool", "arguments": {"x": 9}})).get(
            "structuredContent"), {"x": 9})
        check("no MemoryTaskStore was ever made implicitly", len(MADE), 0)
    finally:
        MemoryTaskStore.__init__ = real_init


# 11 ─ notes: the 2025 era, a forked worker ──────────────────────────────────
@section("11: legacy (2025-era) requests never get tasks")
def s_legacy(kind):
    c = serve(kind, legacy="stateless")
    # A 2025-era client accepts SSE, as the SDKs of that era do.
    init = rpc(c, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                 "clientInfo": {"name": "old", "version": "1"}}, legacy=True, accept=SSE)
    check("initialize does not advertise the extension",
          TASKS_EXT in result(init)["capabilities"].get("extensions", {}), False)
    r = result(rpc(c, "tools/call", {"name": "need", "arguments": {"x": 5}}, legacy=True, accept=SSE))
    check("a task='required' tool runs inline", (r.get("structuredContent"), "resultType" in r),
          ({"x": 5}, False))
    r = result(rpc(c, "tools/call", {"name": "quick", "arguments": {"x": 6}}, legacy=True, accept=SSE))
    check("a task=True tool runs inline, not a task", ("taskId" in r, r.get("structuredContent")),
          (False, {"x": 6}))
    r = result(rpc(c, "tools/call", {"name": "ctxinfo", "arguments": {}}, legacy=True, accept=SSE))
    check("  and ctx.task_id is None there",
          (r.get("structuredContent") or {}).get("task_id", "missing"), None)
    for method in ("tasks/get", "tasks/cancel", "tasks/update"):
        s, b, _ = rpc(c, method, {"taskId": "E" * 43, "inputResponses": {}}, legacy=True, accept=SSE)
        check(f"{method} is an unknown method in that era", b["error"]["code"], -32601)


@section("11: a forked worker warns once that tasks live in its memory", ONCE)
def s_fork(kind):
    before = len(CAPTURE.records)
    _Fork.gen += 1
    try:
        fc = WsgiClient(Server(build(), tasks=MemoryTaskStore()))
        start(fc, "quick", {"x": 1})
        start(fc, "quick", {"x": 2})
    finally:
        _Fork.gen -= 1
    warned = [r for r in CAPTURE.records[before:] if "forked worker" in r.getMessage()]
    check("one warning", len(warned), 1)


# ── run ──────────────────────────────────────────────────────────────────────
def main():
    global FAIL, TAG
    t0 = time.monotonic()
    for title, fn, kinds in SECTIONS:
        for kind in kinds:
            TAG = f"[{kind}] " if kind else ""
            print(f"\n{TAG}{title}", flush=True)
            RELEASE.clear()
            DEAF.clear()
            SEEN.clear()
            try:
                fn(kind)
            except Exception:  # noqa: BLE001 - one broken section must not stop the rest
                FAIL += 1
                print(f"  FAIL  {TAG}section raised: {title}")
                print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
            RELEASE.set()                 # let any handler a section left running end
            DEAF.set()
    TAG = ""
    print("\nacross the suite")
    check("every tasks/get that wait_for polled was a valid GetTaskResult, resultType complete",
          POLLED_BAD, [])
    print("task IDs never appear in logs above debug")
    leaked = [r.getMessage() for r in CAPTURE.records if r.levelno > logging.DEBUG
              and any(t in r.getMessage() for t in SEEN_IDS)]
    check(f"none of {len(SEEN_IDS)} task IDs in a log line", leaked, [])
    check("debug lines do carry them (the check can see one)", any(
        t in r.getMessage() for r in CAPTURE.records for t in SEEN_IDS), True)
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
