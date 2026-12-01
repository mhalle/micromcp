"""The Tasks extension (io.modelcontextprotocol/tasks), phase 1: a tools/call
answered with a task handle, then tasks/get, tasks/cancel, and tasks/update,
over both transports. Covers the tables of docs/design/tasks.md (3.1, 3.2,
5.3), sections 5.2 to 5.7 and 6.2, and checks every result shape against the
vendored ext-tasks v2 schema."""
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
from typing import TypedDict

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, Context, Error,
                      MemoryTaskStore, Principal, Server, Unauthorized, _Fork)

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


# ── clients for both transports ──────────────────────────────────────────────
def request(method, params=None, *, declare=True, name=None, legacy=False, rid=1):
    """(headers, raw body) for one request."""
    params = dict(params or {})
    hdrs = {"content-type": "application/json", "accept": "application/json"}
    if legacy:
        hdrs["mcp-protocol-version"] = "2025-11-25"
    else:
        caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
        params["_meta"] = {META_VER: PROTOCOL, META_CAPS: caps, **params.get("_meta", {})}
        hdrs.update({"mcp-protocol-version": PROTOCOL, "mcp-method": method})
        if name is None:
            name = params.get("taskId") or params.get("name")
        if name is not None:
            hdrs["mcp-name"] = name
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    return hdrs, json.dumps(body).encode()


def last_frame(data: bytes):
    frames = [ln[6:] for ln in data.split(b"\n") if ln.startswith(b"data: ")]
    return json.loads(frames[-1]) if frames else None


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
    would: a task must outlive the request that created it."""
    kind = "ASGI"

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
    body = (last_frame(data) if hdrs.get("content-type", "").startswith("text/event-stream")
            else json.loads(data) if data else None)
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


def wait_for(client, tid, statuses=("completed", "failed", "cancelled"), limit=60.0):
    """Poll tasks/get until the task reaches one of `statuses`. The limit only
    guards against hanging: a loaded machine can take seconds per task."""
    end = time.monotonic() + limit
    while True:
        r = result(get(client, tid)) or {}
        if r.get("status") in statuses or time.monotonic() > end:
            return r
        time.sleep(0.02)


def run_ms(task):
    """Milliseconds from a Task's createdAt to its lastUpdatedAt: for a finished
    task, how long it ran, as the wire itself says."""
    def at(t):
        return datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
    return (at(task["lastUpdatedAt"]) - at(task["createdAt"])) / datetime.timedelta(milliseconds=1)


def until(pred, limit=60.0):
    end = time.monotonic() + limit
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


# ── the tools ────────────────────────────────────────────────────────────────
RELEASE = threading.Event()        # lets `gated` tasks finish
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

    @mcp.tool(task="required")
    def need(x: int) -> dict:
        """Only as a task."""
        return {"x": x}

    @mcp.tool
    def plain() -> str:
        """Never a task."""
        return "inline"

    @mcp.tool(task=True)
    def boom() -> str:
        """An ordinary exception."""
        raise ValueError("kaboom")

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
        try:
            while True:
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            SEEN["stubborn_cancelled"] = ctx.cancelled
            raise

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


# ── registration and discovery (transport-independent) ──────────────────────
print("registration: task= is validated")
m = MCP("reg", "1")
for bad in (1, 0, "yes", "Required", None):
    check(f"task={bad!r} refused",
          raises(lambda b=bad: m.tool(task=b)(lambda: None), ValueError), "ValueError")
for ok in (False, True, "required"):
    check(f"task={ok!r} accepted", raises(lambda o=ok: m.tool(name=f"t{o}", task=o)(lambda: 1),
                                          Exception), None)
check("the extension cannot be declared by hand",
      raises(lambda: MCP("x", extensions={TASKS_EXT: {}}), ValueError), "ValueError")
for kw in ({"task_timeout": 0}, {"task_timeout": float("inf")}, {"task_poll": -1},
           {"task_result_ttl": -1}, {"task_workers": 0}, {"max_tasks": True},
           {"task_owner": "sub"}, {"tasks": object()}):
    check(f"server option {kw} refused",
          raises(lambda k=kw: Server(build(), **{"tasks": MemoryTaskStore(), **k}), (ValueError, TypeError)) in
          ("ValueError", "TypeError"), True)

print("discovery advertises the extension only with a task tool (5.1)")
c = WsgiClient(Server(build(), tasks=MemoryTaskStore()))
caps = result(rpc(c, "server/discover"))["capabilities"]
check("discover lists io.modelcontextprotocol/tasks", caps.get("extensions", {}).get(TASKS_EXT), {})
bare = MCP("bare", "1")
bare.tool(lambda: 1, name="one")
caps = result(rpc(WsgiClient(Server(bare)), "server/discover"))["capabilities"]
check("no task tool: not advertised", TASKS_EXT in caps.get("extensions", {}), False)
s, b, _ = rpc(WsgiClient(Server(bare)), "tasks/get", {"taskId": "x"})
check("no task tool: tasks/get is an unknown method", (s, b["error"]["code"]), (404, -32601))


# ── the bulk, once per transport ─────────────────────────────────────────────
def suite(kind, make):
    RELEASE.clear()
    SEEN.clear()
    app = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=MemoryTaskStore(), task_poll=0.5)
    c = make(app)
    T = f"[{kind}] "

    print(f"{T}table 3.1: task= against what the client declared")
    r = start(c, "quick", {"x": 1})
    check(T + "task=True, declared: a task", r.get("resultType"), "task")
    r = start(c, "quick", {"x": 2}, declare=False)
    check(T + "task=True, not declared: inline result", (r.get("resultType"),
          r.get("structuredContent")), ("complete", {"x": 2}))
    r = start(c, "need", {"x": 3})
    check(T + "task='required', declared: a task", r.get("resultType"), "task")
    reply = rpc(c, "tools/call", {"name": "need", "arguments": {"x": 3}}, declare=False)
    check(T + "task='required', not declared: -32021 under 400", error(reply)[:2], (400, -32021))
    check(T + "  data names the extension", reply[1]["error"].get("data"),
          {"requiredCapabilities": {"extensions": {TASKS_EXT: {}}}})
    for declare in (True, False):
        r = start(c, "plain", declare=declare)
        check(T + f"task=False, declared={declare}: inline", r.get("resultType"), "complete")

    print(f"{T}5.2: the task handle")
    h = start(c, "quick", {"x": 7})
    check(T + "CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    check(T + "no cacheScope on a task", "cacheScope" in h, False)
    check(T + "ttlMs while running = task_timeout + task_result_ttl",
          h.get("ttlMs"), int((3600 + 3600) * 1000))
    check(T + "pollIntervalMs from task_poll", h.get("pollIntervalMs"), 500)
    check(T + "timestamps are ISO 8601 UTC",
          bool(ISO.match(h["createdAt"]) and ISO.match(h["lastUpdatedAt"])), True)
    check(T + "task ID is token_urlsafe(32)", len(h["taskId"]), 43)
    check(T + "server identity in _meta", "io.modelcontextprotocol/serverInfo" in h["_meta"],
          True)
    done = wait_for(c, h["taskId"])
    check(T + "returns: completed", done.get("status"), "completed")
    check(T + "  with the CallToolResult inlined", done.get("result", {}).get("structuredContent"),
          {"x": 7})
    check(T + "  as the inline call would answer it", done["result"].get("resultType"),
          "complete")
    check(T + "GetTaskResult (completed) fits the schema", valid("GetTaskResult", done), [])
    check(T + "GetTaskResult says resultType complete", done.get("resultType"), "complete")
    # The run time is read from the task's own timestamps (millisecond ISO
    # strings, so within rounding), not assumed short: a loaded machine can
    # take seconds to run even this tool.
    check(T + "ttlMs once finished = run time + task_result_ttl",
          abs(done["ttlMs"] - 3600 * 1000 - run_ms(done)) <= 2, True)

    print(f"{T}5.2: bad calls are answered at once, never as tasks")
    reply = rpc(c, "tools/call", {"name": "nope", "arguments": {}})
    check(T + "unknown tool -32602", error(reply)[:2], (400, -32602))
    reply = rpc(c, "tools/call", {"name": "hidden", "arguments": {}})
    check(T + "hidden tool answers like an unknown one", error(reply),
          (400, -32602, "Unknown tool: hidden"))
    r = start(c, "quick", {"x": "seven"})
    check(T + "bad arguments: inline isError", (r.get("resultType"), r.get("isError")),
          ("complete", True))
    reply = rpc(c, "tools/call", {"name": "scoped", "arguments": {}})
    check(T + "guard's insufficient_scope: 403 with its challenge",
          (reply[0], "insufficient_scope" in reply[2].get("www-authenticate", "")), (403, True))

    print(f"{T}table 5.3: how a run ends")
    r = wait_for(c, start(c, "boom")["taskId"])
    check(T + "ordinary exception: completed", r.get("status"), "completed")
    check(T + "  with an isError result", (r["result"].get("isError"),
          r["result"]["content"][0]["text"]), (True, "kaboom"))
    r = wait_for(c, start(c, "typed")["taskId"])
    check(T + "outputSchema mismatch: completed isError, as inline",
          (r.get("status"), r["result"].get("isError")), ("completed", True))
    r = wait_for(c, start(c, "rpcfail")["taskId"])
    check(T + "micromcp.Error: failed", r.get("status"), "failed")
    check(T + "  with {code, message, data}", r.get("error"),
          {"code": -32050, "message": "custom failure", "data": {"k": 1}})
    check(T + "  statusMessage says why", r.get("statusMessage"), "custom failure")
    check(T + "GetTaskResult (failed) fits the schema", valid("GetTaskResult", r), [])
    r = wait_for(c, start(c, "unauth")["taskId"])
    check(T + "Unauthorized in a task: failed, with 401 as the error code, not an HTTP 401",
          (r.get("status"), r.get("error", {}).get("code")), ("failed", 401))
    h = start(c, "stubborn")
    tid = h["taskId"]
    r = result(get(c, tid))
    check(T + "GetTaskResult (working) fits the schema", valid("GetTaskResult", r), [])
    check(T + "cancel: empty result", result(rpc(c, "tasks/cancel", {"taskId": tid})).get(
          "resultType"), "complete")
    r = wait_for(c, tid)
    check(T + "cancelled and unwound: cancelled", r.get("status"), "cancelled")
    check(T + "  ctx.cancelled was true as it unwound", SEEN.get("stubborn_cancelled"), True)
    check(T + "GetTaskResult (cancelled) fits the schema", valid("GetTaskResult", r), [])

    print(f"{T}table 3.2: the handler's Context")
    h = start(c, "gated")
    tid = h["taskId"]
    until(lambda: (result(get(c, tid)) or {}).get("statusMessage") == "halfway")
    r = result(get(c, tid))
    check(T + "report_progress message becomes statusMessage", r.get("statusMessage"), "halfway")
    check(T + "ctx.task_id is the task's ID", SEEN.get("gated_task_id"), tid)
    check(T + "ctx.streaming is False", SEEN.get("gated_streaming"), False)
    RELEASE.set()
    r = wait_for(c, tid)
    check(T + "log lines were dropped without error; completed", r.get("status"), "completed")
    check(T + "  the last status message stays", r.get("statusMessage"), "halfway")
    RELEASE.clear()

    h = start(c, "syncpoll")
    tid = h["taskId"]
    until(lambda: "syncpoll_thread" in SEEN)
    check(T + "sync task handlers run on the task pool",
          SEEN.get("syncpoll_thread", "").startswith("micromcp-task"), True)
    rpc(c, "tasks/cancel", {"taskId": tid})
    until(lambda: "syncpoll_saw_cancel" in SEEN)
    check(T + "tasks/cancel: a sync handler sees ctx.cancelled", SEEN.get("syncpoll_saw_cancel"),
          True)
    check(T + "  and the task ends cancelled", wait_for(c, tid).get("status"), "cancelled")

    # The handler runs until the test lets it go, so the cancel is sure to
    # reach it while it runs, however slow the machine.
    DEAF.clear()
    h = start(c, "syncdeaf")
    tid = h["taskId"]
    until(lambda: SEEN.get("syncdeaf_started"))
    rpc(c, "tasks/cancel", {"taskId": tid})
    r = wait_for(c, tid)
    check(T + "a sync handler that never polls: cancelled", r.get("status"), "cancelled")
    DEAF.set()
    until(lambda: SEEN.get("syncdeaf_finished"))
    time.sleep(0.05)
    check(T + "  its late result is discarded", result(get(c, tid)).get("status"), "cancelled")

    print(f"{T}3.2: set_status from a pool thread is spaced a second apart")
    store = app._task_store()
    calls = []
    real = store.set_message

    def spy(task_id, message, now):
        calls.append(message)
        return real(task_id, message, now)
    store.set_message = spy
    SEEN.pop("chatty_took", None)      # the other transport's run left one
    h = start(c, "chatty")
    tid = h["taskId"]
    until(lambda: (result(get(c, tid)) or {}).get("statusMessage") == "m49", 30.0)
    check(T + "the latest message lands", result(get(c, tid)).get("statusMessage"), "m49")
    # The handler records how long its loop took just after its last message,
    # and on a slow machine that message can land first: wait for the record.
    until(lambda: "chatty_took" in SEEN, 30.0)
    # The first message is written at once and the latest waiting one each
    # second after: two writes for a loop that takes a quarter second, and
    # one more for each whole second a slow machine stretches it to.
    allowed = 2 + int(SEEN["chatty_took"])
    check(T + f"50 messages in {SEEN['chatty_took']:.2f}s, at most {allowed} store writes",
          len(calls) <= allowed, True)
    RELEASE.set()
    check(T + "completed", wait_for(c, tid).get("status"), "completed")
    RELEASE.clear()
    del store.set_message

    print(f"{T}5.4 and 5.5: the task methods' checks")
    h = start(c, "quick", {"x": 1})
    tid = h["taskId"]
    wait_for(c, tid)
    reply = get(c, tid, declare=False)
    check(T + "tasks/get not declared: -32021 under 400", error(reply)[:2], (400, -32021))
    for meth in ("tasks/cancel", "tasks/update"):
        p = {"taskId": tid, "inputResponses": {}}
        check(T + f"{meth} not declared: -32021", error(rpc(c, meth, p, declare=False))[:2],
              (400, -32021))
    check(T + "taskId must be a string",
          error(rpc(c, "tasks/get", {"taskId": 5}, name="5"))[:2], (400, -32602))
    check(T + "taskId is required", error(rpc(c, "tasks/get", {}, name=""))[:2], (400, -32602))
    check(T + "Mcp-Name must equal taskId",
          error(rpc(c, "tasks/get", {"taskId": tid}, name="other"))[:2], (400, -32020))
    unknown = error(get(c, "A" * 43))
    check(T + "unknown task: -32602 Task not found", unknown, (400, -32602, "Task not found"))
    r = result(rpc(c, "tasks/update", {"taskId": tid, "inputResponses": {"k": {"action": "x"}}}))
    check(T + "tasks/update: empty acknowledgment", r.get("resultType"), "complete")
    check(T + "UpdateTaskResult fits the schema", valid("UpdateTaskResult", r), [])
    check(T + "tasks/update needs inputResponses",
          error(rpc(c, "tasks/update", {"taskId": tid}))[:2], (400, -32602))
    check(T + "tasks/update of an unknown task: Task not found",
          error(rpc(c, "tasks/update", {"taskId": "nope", "inputResponses": {}})),
          (400, -32602, "Task not found"))
    r = result(rpc(c, "tasks/cancel", {"taskId": tid}))
    check(T + "cancel after the end: acknowledged", r.get("resultType"), "complete")
    check(T + "CancelTaskResult fits the schema", valid("CancelTaskResult", r), [])
    check(T + "  and completed stands", result(get(c, tid)).get("status"), "completed")
    check(T + "cancel of an unknown task: Task not found",
          error(rpc(c, "tasks/cancel", {"taskId": "nope"})), (400, -32602, "Task not found"))

    print(f"{T}5.6: subscriptions/listen and taskIds")
    reply = rpc(c, "subscriptions/listen", {"notifications": {"taskIds": [tid]}}, declare=False)
    check(T + "taskIds without the extension: -32021 under 400", error(reply)[:2], (400, -32021))
    reply = rpc(c, "subscriptions/listen", {"notifications": {"taskIds": [tid]}})
    check(T + "taskIds with the extension: acknowledged", reply[0], 200)
    check(T + "taskIds must be strings",
          error(rpc(c, "subscriptions/listen", {"notifications": {"taskIds": [1]}}))[:2],
          (400, -32602))
    check(T + "listen without taskIds needs no extension",
          rpc(c, "subscriptions/listen", {"notifications": {}}, declare=False)[0], 200)

    print(f"{T}4: limits")
    small = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=MemoryTaskStore(), max_tasks=1)
    sc = make(small)
    first = start(sc, "gated")
    reply = rpc(sc, "tools/call", {"name": "quick", "arguments": {"x": 1}})
    check(T + "max_tasks reached: 503 server busy", error(reply), (503, -32603, "server busy"))
    check(T + "  a non-task call still runs", start(sc, "plain").get("resultType"), "complete")
    RELEASE.set()
    wait_for(sc, first["taskId"])
    RELEASE.clear()
    check(T + "  a slot frees when a task ends", start(sc, "quick", {"x": 1}).get("resultType"),
          "task")

    print(f"{T}4: a task's slot is free once its end can be read")

    class SlowTail(MemoryTaskStore):
        """Writes a task's end, then waits for the test before it returns:
        holds open the gap a slow machine leaves between the record reading
        ended and whatever the server does next."""
        blocking = True                    # called off the event loop

        def __init__(self):
            super().__init__()
            self.tail, self.gate = threading.Event(), threading.Event()

        def transition(self, task_id, now, **kw):
            done = super().transition(task_id, now, **kw)
            if kw.get("status") in ("completed", "failed", "cancelled"):
                self.tail.set()
                self.gate.wait(60)         # only against hanging: the test opens it
            return done
    tail = SlowTail()
    tl = make((Server if kind == "WSGI" else ASGIServer)(build(), tasks=tail, max_tasks=1))
    for tool, args, want in (("quick", {"x": 1}, "completed"), ("rpcfail", None, "failed"),
                             ("stubborn", None, "cancelled")):
        tail.tail.clear()
        tail.gate.clear()
        tid = start(tl, tool, args)["taskId"]
        if want == "cancelled":
            rpc(tl, "tasks/cancel", {"taskId": tid})
        until(tail.tail.is_set)
        check(T + f"held just after its end is written, the task reads {want}",
              result(get(tl, tid)).get("status"), want)
        nxt = start(tl, "quick", {"x": 2})
        check(T + "  and the next task starts at once, not 503 server busy",
              nxt.get("resultType"), "task")
        tail.gate.set()
        # That task's own end passes the open gate; wait for it so the next
        # round's hold point is its own.
        wait_for(tl, nxt.get("taskId") or tid)

    timed = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=MemoryTaskStore(), task_timeout=0.2)
    tc = make(timed)
    h = start(tc, "stubborn")
    check(T + "ttlMs follows task_timeout", h["ttlMs"], int((0.2 + 3600) * 1000))
    r = wait_for(tc, h["taskId"])
    check(T + "past task_timeout: failed -32603 task timed out",
          (r.get("status"), r.get("error")),
          ("failed", {"code": -32603, "message": "task timed out"}))

    capped = (Server if kind == "WSGI" else ASGIServer)(build(max_result=5000), tasks=MemoryTaskStore(), max_body=5000)
    r = wait_for(make(capped), start(make(capped), "big")["taskId"])
    check(T + "6.3: a result over max_body: failed -32603", (r.get("status"),
          r.get("error", {}).get("code")), ("failed", -32603))

    print(f"{T}4: close() fails running tasks")
    closing = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=MemoryTaskStore())
    cc = make(closing)
    h = start(cc, "stubborn")
    closing.close()
    r = wait_for(cc, h["taskId"])
    check(T + "after close(): failed, not working", (r.get("status"), r.get("error")),
          ("failed", {"code": -32603, "message": "server shut down"}))

    print(f"{T}5.7: expiry and purge")
    class HeldStore(MemoryTaskStore):
        """While `hold` is set, reads see the store as if no time had passed:
        a finished task here lives 0.2 s, less than a loaded machine can take
        between two polls, and the test must read it before it expires."""
        hold = True

        def get(self, task_id, now):
            return super().get(task_id, float("-inf") if self.hold else now)
    store = HeldStore()
    counts = {"purge": 0}
    real_purge = store.purge

    def purge(now):
        counts["purge"] += 1
        return real_purge(now)
    store.purge = purge
    short = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=store, task_result_ttl=0.2)
    shc = make(short)
    h = start(shc, "quick", {"x": 1})
    check(T + "task creation purges", counts["purge"], 1)
    r = wait_for(shc, h["taskId"])
    check(T + "finished ttlMs is run time + task_result_ttl",
          (r.get("status"), abs(r.get("ttlMs", 0) - 200 - run_ms(r)) <= 2), ("completed", True))
    for _ in range(3):
        get(shc, h["taskId"])
    check(T + "other task requests do not purge within 30 s", counts["purge"], 1)
    # The 0.2 s began when the task ended, before the poll above saw it.
    store.hold = False
    time.sleep(0.3)
    check(T + "expired: Task not found", error(get(shc, h["taskId"])),
          (400, -32602, "Task not found"))
    check(T + "  but the read did not delete it", h["taskId"] in store._recs, True)
    short._purged_at -= 31
    get(shc, h["taskId"])
    check(T + "after 30 s a task request purges", (counts["purge"], h["taskId"] in store._recs),
          (2, False))

    print(f"{T}5.2: the store write completes before the handle is returned")

    class SlowStore(MemoryTaskStore):
        blocking = True

        def create(self, rec):
            time.sleep(0.2)
            super().create(rec)
    slow = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=SlowStore())
    slc = make(slow)
    h = start(slc, "quick", {"x": 4})
    check(T + "tasks/get finds the handle at once", error(get(slc, h["taskId"]))[0], 200)

    print(f"{T}6.2: owner binding")

    def authenticate(headers):
        token = headers.get("authorization", "").removeprefix("Bearer ")
        return {"alice": {"sub": "alice"}, "bob": {"sub": "bob"},
                "alice-iss": {"sub": "alice", "claims": {"iss": "https://a.example"}},
                "nosub": {"name": "carol"}}.get(token)
    authed = (Server if kind == "WSGI" else ASGIServer)(build(), tasks=MemoryTaskStore(), authenticate=authenticate)
    ac = make(authed)

    def as_(token, method, params):
        hdrs, raw = request(method, params)
        if token:
            hdrs["authorization"] = f"Bearer {token}"
        status, rh, data = ac.send(hdrs, raw)
        return status, json.loads(data), rh
    h = result(as_("alice", "tools/call", {"name": "who", "arguments": {}}))
    tid = h["taskId"]
    SEEN_IDS.add(tid)
    r = result(as_("alice", "tasks/get", {"taskId": tid}))
    until(lambda: result(as_("alice", "tasks/get", {"taskId": tid})).get("status") == "completed")
    check(T + "the owner reads its task", result(as_("alice", "tasks/get", {"taskId": tid}))
          ["result"]["content"][0]["text"], "alice")
    theirs = error(as_("bob", "tasks/get", {"taskId": tid}))
    check(T + "another principal: Task not found", theirs, (400, -32602, "Task not found"))
    check(T + "  indistinguishable from an unknown task",
          as_("bob", "tasks/get", {"taskId": tid})[1]["error"],
          as_("bob", "tasks/get", {"taskId": "x" * 43})[1]["error"])
    check(T + "same sub, another issuer: not the owner",
          error(as_("alice-iss", "tasks/get", {"taskId": tid}))[1], -32602)
    check(T + "anonymous: not the owner", error(as_(None, "tasks/get", {"taskId": tid}))[1],
          -32602)
    check(T + "another principal cannot cancel it",
          error(as_("bob", "tasks/cancel", {"taskId": tid}))[1], -32602)
    before = len(CAPTURE.records)
    reply = as_("nosub", "tools/call", {"name": "who", "arguments": {}})
    check(T + "a principal with no key: 500", error(reply)[:2], (500, -32603))
    check(T + "  logged, naming task_owner=", any(
        "task_owner=" in r.getMessage() and r.levelno >= logging.ERROR
        for r in CAPTURE.records[before:]), True)
    anon = result(as_(None, "tools/call", {"name": "who", "arguments": {}}))
    check(T + "no principal: the task has no owner",
          result(as_("bob", "tasks/get", {"taskId": anon["taskId"]})).get("taskId"),
          anon["taskId"])

    custom = (Server if kind == "WSGI" else ASGIServer)(
        build(), tasks=MemoryTaskStore(), authenticate=authenticate, task_owner=lambda p: p.get("name") or p.get("sub"))
    ac = make(custom)
    h = result(as_("nosub", "tools/call", {"name": "quick", "arguments": {"x": 1}}))
    check(T + "task_owner= derives the key", h.get("resultType"), "task")
    check(T + "  and binds the task to it",
          (error(as_("nosub", "tasks/get", {"taskId": h["taskId"]}))[0],
           error(as_("alice", "tasks/get", {"taskId": h["taskId"]}))[1]), (200, -32602))


suite("WSGI", WsgiClient)
suite("ASGI", AsgiClient)


# ── transport-specific ───────────────────────────────────────────────────────
print("WSGI: timeout= does not apply to a task")
RELEASE.clear()
w = Server(build(), tasks=MemoryTaskStore(), timeout=0.2)
wc = WsgiClient(w)
h = start(wc, "gated")
time.sleep(0.4)
check("still working past the request timeout", result(get(wc, h["taskId"])).get("status"),
      "working")
RELEASE.set()
check("and completes", wait_for(wc, h["taskId"]).get("status"), "completed")
RELEASE.clear()

print("ASGI: a Context task tool answers JSON even to an SSE client")
a = ASGIServer(build(), tasks=MemoryTaskStore())
ac = AsgiClient(a)
hdrs, raw = request("tools/call", {"name": "gated", "arguments": {}})
hdrs["accept"] = "application/json, text/event-stream"
status, rh, data = ac.send(hdrs, raw)
check("one JSON object", (status, rh.get("content-type")), (200, "application/json"))
tid = json.loads(data)["result"]["taskId"]
SEEN_IDS.add(tid)
RELEASE.set()
check("its task completes", wait_for(ac, tid).get("status"), "completed")
RELEASE.clear()
hdrs, raw = request("tools/call", {"name": "gated", "arguments": {}}, declare=False)
hdrs["accept"] = "application/json, text/event-stream"


async def wants(app, hdrs, raw):
    early, req = await app.prepare("POST", hdrs, raw)
    return app.wants_stream(req, hdrs)
check("undeclared, the same tool still streams", ac.run(wants(a, hdrs, raw)), True)
hdrs, raw = request("tools/call", {"name": "need", "arguments": {"x": 1}}, declare=False)
hdrs["accept"] = "application/json, text/event-stream"
check("a required tool, undeclared: no stream (its -32021 keeps the 400)",
      ac.run(wants(a, hdrs, raw)), False)
hdrs, raw = request("subscriptions/listen", {"notifications": {"taskIds": []}}, declare=False)
hdrs["accept"] = "application/json, text/event-stream"
check("listen naming taskIds undeclared: no stream", ac.run(wants(a, hdrs, raw)), False)
hdrs, raw = request("subscriptions/listen", {"notifications": {"taskIds": ["t"]}})
hdrs["accept"] = "application/json, text/event-stream"
status, rh, data = ac.send(hdrs, raw)
ack = json.loads(data.split(b"\n")[0][6:])
check("declared: the acknowledgment lists no taskIds",
      (ack["method"], ack["params"]["notifications"]),
      ("notifications/subscriptions/acknowledged", {}))

print("ASGI lifespan shutdown fails running tasks")
a = ASGIServer(build(), tasks=MemoryTaskStore())
ac = AsgiClient(a)
h = start(ac, "stubborn")


async def lifespan(app):
    msgs = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    out = []

    async def receive():
        return msgs.pop(0)

    async def send(m):
        out.append(m["type"])
    await app({"type": "lifespan"}, receive, send)
    return out
ac.run(lifespan(a))
check("failed with server shut down", wait_for(ac, h["taskId"]).get("error", {}).get("message"),
      "server shut down")

print("legacy (2025-era) requests never get tasks")
lg = WsgiClient(Server(build(), tasks=MemoryTaskStore(), legacy="stateless"))
init = rpc(lg, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                              "clientInfo": {"name": "old", "version": "1"}}, legacy=True)
check("initialize does not advertise the extension",
      TASKS_EXT in result(init)["capabilities"].get("extensions", {}), False)
r = result(rpc(lg, "tools/call", {"name": "need", "arguments": {"x": 5}}, legacy=True))
check("a task='required' tool runs inline", (r.get("structuredContent"), "resultType" in r),
      ({"x": 5}, False))
r = result(rpc(lg, "tools/call", {"name": "quick", "arguments": {"x": 6}}, legacy=True))
check("a task=True tool runs inline", r.get("structuredContent"), {"x": 6})
s, b, _ = rpc(lg, "tasks/get", {"taskId": "x"}, legacy=True)
check("tasks/get is an unknown method in that era", b["error"]["code"], -32601)

print("Context outside a task")
ctx = Context()
check("task_id is None", ctx.task_id, None)
check("set_status is a no-op", ctx.set_status("ignored"), None)
check("set_status wants a str", raises(lambda: ctx.set_status(3), TypeError), "TypeError")

print("a forked worker warns once that tasks live in its memory (an explicit MemoryTaskStore)")
before = len(CAPTURE.records)
_Fork.gen += 1
try:
    fk = Server(build(), tasks=MemoryTaskStore())
    fc = WsgiClient(fk)
    start(fc, "quick", {"x": 1})
    start(fc, "quick", {"x": 2})
finally:
    _Fork.gen -= 1
warned = [r for r in CAPTURE.records[before:] if "forked worker" in r.getMessage()]
check("one warning", len(warned), 1)

print("the task store is explicit (design 14, 2026-11-30)")
MADE = []
_real_init = MemoryTaskStore.__init__


def _counting_init(self, *a, **k):
    MADE.append(self)
    _real_init(self, *a, **k)
MemoryTaskStore.__init__ = _counting_init


class NoTasks:
    """A runner that never makes a task: each call runs inline."""
    def start(self, server, tool, arguments, owner, now):
        return None

    def get(self, server, task_id, now):
        return None

    def cancel(self, server, record, now):
        pass


def discover(app):
    return TASKS_EXT in result(rpc(WsgiClient(app), "server/discover"))["capabilities"].get(
        "extensions", {})


def ctor_error(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    return None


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
check("a task='required' tool alone raises too, naming it", msg is not None and "'only'" in msg,
      True)
rmcp = MCP("runner-only", "1")
rmcp.tool(lambda: "ran", name="queued", task=True, runner=NoTasks())
check("only runner tools: no store needed", ctor_error(lambda: Server(rmcp)), None)
check("  ASGI too", ctor_error(lambda: ASGIServer(rmcp)), None)
check("tasks= given: no error", ctor_error(lambda: Server(build(), tasks=MemoryTaskStore())),
      None)

print("  discovery lists the extension only when a task can be made")
check("in-process task tool + store: advertised", discover(Server(build(), tasks=MemoryTaskStore())),
      True)
check("runner tool, no store: advertised", discover(Server(rmcp)), True)
check("store, no task tool: not advertised", discover(Server(bare, tasks=MemoryTaskStore())),
      False)
check("no task tool, no store: not advertised", discover(Server(bare)), False)
stored = WsgiClient(Server(bare, tasks=MemoryTaskStore()))
check("store, no task tool: tasks/* still served", error(get(stored, "nope"))[1:],
      (-32602, "Task not found"))

print("  a task tool registered after the server was built, with no store")
late = MCP("late", "1")
late.tool(lambda: 1, name="plain")
lsrv = Server(late)
la = ASGIServer(late)                  # built before the task tools, as lsrv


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
outs = [result(rpc(lc, "tools/call", {"name": "latetool", "arguments": {"x": i}}, declare=d))
        for i, d in ((1, True), (2, True), (3, False), (4, True))]
check("task=True runs inline, declared or not",
      [(o.get("structuredContent"), o.get("resultType")) for o in outs],
      [({"x": i}, "complete") for i in (1, 2, 3, 4)])
logged = [r for r in CAPTURE.records[before:]
          if r.levelno >= logging.ERROR and "'latetool'" in r.getMessage()]
check("  exactly one error logged across four calls", len(logged), 1)
check("  and it says to pass tasks=", "tasks=" in logged[0].getMessage() if logged else None,
      True)
before = len(CAPTURE.records)
check("task='required', declared: 500 Internal error",
      error(rpc(lc, "tools/call", {"name": "lateneed", "arguments": {"x": 1}})),
      (500, -32603, "Internal error"))
check("  and the 500 is logged", any(
    r.levelno >= logging.ERROR and "'lateneed'" in r.getMessage()
    for r in CAPTURE.records[before:]), True)
check("task='required', undeclared: still -32021",
      error(rpc(lc, "tools/call", {"name": "lateneed", "arguments": {"x": 1}}, declare=False))[:2],
      (400, -32021))
check("not advertised: no task can be made", discover(lsrv), False)
check("tasks/get: unknown method, as with no task tool",
      error(get(lc, "nope"))[:2], (404, -32601))
lac = AsgiClient(la)
hdrs, raw = request("tools/call", {"name": "latectx", "arguments": {}})
hdrs["accept"] = "application/json, text/event-stream"
check("a late task=True Context tool, declared: may stream (it runs inline)",
      lac.run(wants(la, hdrs, raw)), True)
hdrs, raw = request("tools/call", {"name": "lateneed", "arguments": {"x": 1}})
hdrs["accept"] = "application/json, text/event-stream"
check("a late task='required' tool, declared: no stream (its 500 keeps its status)",
      lac.run(wants(la, hdrs, raw)), False)
late.tool(lambda: "q", name="latequeued", task=True, runner=NoTasks())
check("a runner tool added later: advertised again", discover(lsrv), True)
check("  and tasks/* served: Task not found",
      error(get(lc, "nope"))[1:], (-32602, "Task not found"))
check("  the store-less task=True tool still runs inline", result(rpc(
    lc, "tools/call", {"name": "latetool", "arguments": {"x": 9}})).get("structuredContent"),
    {"x": 9})
rc = WsgiClient(Server(rmcp))
check("a runner-only server answers tasks/get", error(get(rc, "nope"))[1:],
      (-32602, "Task not found"))
check("no MemoryTaskStore was ever made implicitly", len(MADE), 0)
MemoryTaskStore.__init__ = _real_init

print("task IDs never appear in logs above debug")
leaked = [r.getMessage() for r in CAPTURE.records if r.levelno > logging.DEBUG
          and any(t in r.getMessage() for t in SEEN_IDS)]
check(f"none of {len(SEEN_IDS)} task IDs in a log line", leaked, [])
check("debug lines do carry them (the check can see one)", any(
    t in r.getMessage() for r in CAPTURE.records for t in SEEN_IDS), True)

print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
