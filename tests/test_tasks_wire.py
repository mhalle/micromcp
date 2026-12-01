"""Black-box wire conformance for the Tasks extension (io.modelcontextprotocol/tasks).

Written from the ext-tasks v0.2.3 specification (schema v2) and
docs/design/tasks.md (phase 1, sections 2 to 6) only, not from the
implementation. Every check talks to a server over its public transport
surface: the WSGI `Server` called with a WSGI environ, and the `ASGIServer`
called with ASGI scope/receive/send on a long-lived event loop (tasks outlive
the request that created them, so a per-request `asyncio.run` would kill
them). Result shapes are validated against the vendored JSON Schema
tests/schemas/tasks-v2.schema.json.

Each section runs on its own and against both transports where it applies; an
exception inside a section is counted as one FAIL named after the section, and
the rest still run.

Assumptions where the design or the spec leaves room are marked ASSUMPTION.
"""
import asyncio
import inspect
import io
import json
import pathlib
import re
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone

from jsonschema import Draft202012Validator

from micromcp import (MCP, META_CAPS, META_SUB, META_VER, PROTOCOL, ASGIServer, Context, Error,
                      MemoryTaskStore, Server)

TASKS = "io.modelcontextprotocol/tasks"
EXT = {"extensions": {TASKS: {}}}
INVALID_PARAMS, INTERNAL_ERROR, METHOD_NOT_FOUND = -32602, -32603, -32601
HEADER_MISMATCH, MISSING_CAPABILITY = -32020, -32021
LEGACY = "2025-11-25"
AUTO = object()                       # "derive the Mcp-Name header from the body"
TERMINAL = ("completed", "failed", "cancelled")

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


# ── schema validation ────────────────────────────────────────────────────────
SCHEMA = json.loads((pathlib.Path(__file__).parent / "schemas" / "tasks-v2.schema.json")
                    .read_text())
_VALIDATORS = {}


def schema_errors(defname, obj):
    """Validation messages for `obj` against $defs/<defname>, resolved against
    the whole schema document; [] when it is valid."""
    v = _VALIDATORS.get(defname)
    if v is None:
        v = _VALIDATORS[defname] = Draft202012Validator({**SCHEMA, "$ref": f"#/$defs/{defname}"})
    return [e.message[:200] for e in sorted(v.iter_errors(obj), key=lambda e: e.path)][:3]


def check_schema(label, defname, obj):
    return check(f"{label} validates as {defname}", schema_errors(defname, obj), [])


# ── transport drivers ────────────────────────────────────────────────────────
class Reply:
    """One HTTP exchange: status, lowercase headers, body, and the JSON-RPC
    response (the last message carrying an id when the body is SSE)."""

    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body
        self.ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        self.msgs = []
        if self.ctype == "text/event-stream":
            for frame in body.decode("utf-8", "replace").split("\n\n"):
                data = "\n".join(line[5:].lstrip() for line in frame.splitlines()
                                 if line.startswith("data:"))
                if data:
                    self.msgs.append(json.loads(data))
        elif body.strip():
            try:
                self.msgs.append(json.loads(body))
            except ValueError:
                pass
        replies = [m for m in self.msgs if isinstance(m, dict) and "id" in m]
        self.json = replies[-1] if replies else {}

    @property
    def result(self):
        return self.json.get("result")

    @property
    def error(self):
        return self.json.get("error") or {}

    @property
    def code(self):
        return self.error.get("code")

    def __repr__(self):
        return f"<Reply {self.status} {self.ctype} {self.json!r:.300}>"


class WsgiDriver:
    kind = "wsgi"

    def __init__(self, app):
        self.app = app

    def post(self, headers, body):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/", "QUERY_STRING": "",
               "SERVER_NAME": "localhost", "SERVER_PORT": "80", "wsgi.url_scheme": "http",
               "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/json",
               "wsgi.input": io.BytesIO(body)}
        for k, v in headers.items():
            env["HTTP_" + k.upper().replace("-", "_")] = v
        box = {}

        def start_response(status, hdrs, exc_info=None):
            box["s"], box["h"] = status, hdrs
        out = b"".join(self.app(env, start_response))
        return Reply(int(box["s"].split()[0]), {k.lower(): v for k, v in box["h"]}, out)

    def close(self):
        self.app.close()


class AsgiDriver:
    """Drives an ASGI app on one event loop that lives for the driver's
    lifetime, with a lifespan startup as uvicorn would send. After the final
    body chunk, `receive` reports a client disconnect, as a client that has its
    answer and hangs up would: a task must not depend on its creating request."""
    kind = "asgi"

    def __init__(self, app):
        self.app = app
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self._shutdown = None
        self._lifespan = None
        self._run(self._startup())

    def _run(self, coro, timeout=30):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _startup(self):
        started = asyncio.Event()
        self._shutdown = asyncio.Event()
        msgs = [{"type": "lifespan.startup"}]

        async def receive():
            if msgs:
                return msgs.pop(0)
            await self._shutdown.wait()
            return {"type": "lifespan.shutdown"}

        async def send(m):
            if m["type"].startswith("lifespan.startup"):
                started.set()

        self._lifespan = asyncio.ensure_future(
            self.app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send))
        await asyncio.wait({self._lifespan, asyncio.ensure_future(started.wait())},
                           timeout=5, return_when=asyncio.FIRST_COMPLETED)

    async def _shutdown_now(self):
        self._shutdown.set()
        try:
            await asyncio.wait_for(self._lifespan, 5)
        except Exception:  # noqa: BLE001 - shutting down a test server
            pass

    async def _call(self, headers, body):
        hdrs = [(b"host", b"localhost"), (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode())]
        hdrs += [(k.lower().encode(), v.encode("latin-1")) for k, v in headers.items()]
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": "POST", "scheme": "http", "path": "/", "raw_path": b"/",
                 "query_string": b"", "root_path": "", "headers": hdrs,
                 "client": ("127.0.0.1", 50000), "server": ("localhost", 80)}
        done, sent, first = asyncio.Event(), [], [True]

        async def receive():
            if first[0]:
                first[0] = False
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(m):
            sent.append(m)
            if m["type"] == "http.response.body" and not m.get("more_body"):
                done.set()
        try:
            await self.app(scope, receive, send)
        finally:
            done.set()
        start = next(m for m in sent if m["type"] == "http.response.start")
        return Reply(start["status"],
                     {k.decode().lower(): v.decode("latin-1") for k, v in start["headers"]},
                     b"".join(m.get("body", b"") for m in sent
                              if m["type"] == "http.response.body"))

    def post(self, headers, body):
        return self._run(self._call(headers, body))

    def close(self):
        try:
            self._run(self._shutdown_now(), 10)
        finally:
            try:
                self.app.close()
            except Exception:  # noqa: BLE001 - close is idempotent; a second call may complain
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)


def serve(kind, mcp, **opts):
    if kind == "wsgi":
        return WsgiDriver(Server(mcp, **opts))
    return AsgiDriver(ASGIServer(mcp, **opts))


_IDS = iter(range(1, 10 ** 9))


def call(drv, method, params=None, *, ext=True, name=AUTO, auth=None,
         accept="application/json"):
    """A modern (2026-07-28) request. `ext` declares the Tasks extension in the
    request's client capabilities. `name` is the Mcp-Name header: derived from
    params.name (tools/call) or params.taskId (tasks/*) by default, None to
    leave it out, or a string to send instead."""
    params = dict(params or {})
    params["_meta"] = {META_VER: PROTOCOL, META_CAPS: dict(EXT) if ext else {}}
    body = json.dumps({"jsonrpc": "2.0", "id": next(_IDS), "method": method,
                       "params": params}).encode()
    headers = {"Accept": accept, "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    if name is AUTO:
        v = params.get("taskId") if method.startswith("tasks/") else params.get("name")
        name = v if isinstance(v, str) else (str(v) if v is not None else None)
    if name is not None:
        headers["Mcp-Name"] = name
    if auth is not None:
        headers["Authorization"] = f"Bearer {auth}"
    return drv.post(headers, body)


def legacy_call(drv, method, params=None):
    """A 2025-era request: no _meta envelope, a 2025 protocol version header."""
    body = json.dumps({"jsonrpc": "2.0", "id": next(_IDS), "method": method,
                       "params": params or {}}).encode()
    headers = {"Accept": "application/json, text/event-stream"}
    if method != "initialize":
        headers["MCP-Protocol-Version"] = LEGACY
    return drv.post(headers, body)


def tool(drv, tname, args=None, **kw):
    return call(drv, "tools/call", {"name": tname, "arguments": args or {}}, **kw)


def get(drv, tid, **kw):
    return call(drv, "tasks/get", {"taskId": tid}, **kw)


def cancel(drv, tid, **kw):
    return call(drv, "tasks/cancel", {"taskId": tid}, **kw)


def update(drv, tid, responses=None, **kw):
    return call(drv, "tasks/update", {"taskId": tid, "inputResponses": responses or {}}, **kw)


class Poll:
    """What `wait_for` saw: every tasks/get reply, and how many of them were
    not a valid GetTaskResult."""

    def __init__(self):
        self.replies, self.bad = [], []

    @property
    def last(self):
        return self.replies[-1] if self.replies else None

    @property
    def task(self):
        return (self.last.result or {}) if self.last else {}


STALLED = [False]          # a wait in this section already timed out


def wait_for(drv, tid, pred=lambda t: t.get("status") in TERMINAL, timeout=60.0, **kw):
    """Poll tasks/get until `pred(result)` holds or `timeout` passes. Every
    reply is schema-checked as it arrives (recorded in `.bad`). The timeout
    only guards against hanging: a loaded machine can take seconds. Once one wait
    in a section has timed out, later ones in that section wait only briefly,
    so a server whose tasks never finish cannot stretch the run for minutes."""
    if STALLED[0]:
        timeout = min(timeout, 0.5)
    p, end = Poll(), time.monotonic() + timeout
    while True:
        r = get(drv, tid, **kw)
        p.replies.append(r)
        res = r.result
        if res is None:
            p.bad.append(("error", r.status, r.error))
            return p
        errs = schema_errors("GetTaskResult", res)
        if errs or res.get("resultType") != "complete":
            p.bad.append((res.get("status"), res.get("resultType"), errs))
        if pred(res):
            return p
        if time.monotonic() > end:
            STALLED[0] = True
            return p
        time.sleep(0.01)


def started_task(drv, name, args=None, **kw):
    """Call a task tool and return (reply, taskId or None)."""
    r = tool(drv, name, args, **kw)
    res = r.result or {}
    return r, (res.get("taskId") if res.get("resultType") == "task" else None)


def iso(s):
    """A parsed ISO 8601 timestamp, or None."""
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def call_result(res):
    """The CallToolResult part of a result: what an inline call and a task's
    inlined `result` should share. ASSUMPTION: the per-response envelope
    fields (resultType, ttlMs, cacheScope, _meta) may differ between the two."""
    return {k: v for k, v in (res or {}).items()
            if k not in ("resultType", "ttlMs", "cacheScope", "_meta")}


def strip_id(err, tid):
    """An error object with the task ID taken out of its message, so two
    errors about different IDs can be compared for distinguishability."""
    e = dict(err)
    if isinstance(e.get("message"), str) and tid:
        e["message"] = e["message"].replace(tid, "<id>")
    return e


# ── the tools under test ─────────────────────────────────────────────────────
GATES: dict = {}          # key -> threading.Event, released by the test
SEEN: dict = {}           # key -> what a handler observed
RUNS: dict = {}           # key -> invocation count


def gate(key):
    return GATES.setdefault(key, threading.Event())


async def held(key, limit=60.0):
    # The limit only guards against hanging; the test sets the gate.
    end = time.monotonic() + limit
    while not gate(key).is_set() and time.monotonic() < end:
        await asyncio.sleep(0.01)


def key():
    return uuid.uuid4().hex


def started(k, timeout=60.0):
    """Wait for the handler for `k` to start running: a cancel sent before it
    starts would test something else."""
    end = time.monotonic() + timeout
    while k not in RUNS and time.monotonic() < end:
        time.sleep(0.01)


def seen(k, timeout=30.0):
    """What the handler for `k` recorded, waiting for it a little: a task's
    status may turn terminal before its handler has unwound."""
    end = time.monotonic() + timeout
    while k not in SEEN and time.monotonic() < end:
        time.sleep(0.01)
    return SEEN.get(k)


async def maybe_await(v):
    if inspect.isawaitable(v):
        await v


def build(name="tasks-wire"):
    mcp = MCP(name, "1")

    @mcp.tool(task=True)
    def add(a: int, b: int) -> dict:
        """Adds; a task when the client allows it."""
        return {"sum": a + b}

    @mcp.tool(task="required")
    def must(a: int) -> dict:
        """Only ever a task."""
        return {"a": a}

    @mcp.tool
    def plain(a: int) -> dict:
        """No task= at all."""
        return {"a": a}

    @mcp.tool(task=False)
    def never(a: int) -> dict:
        """task=False explicitly."""
        return {"a": a}

    @mcp.tool(task=True)
    def echo(text: str) -> str:
        """Returns text content only."""
        return text

    @mcp.tool(task=True)
    def boom(msg: str = "kaboom") -> dict:
        """Raises an ordinary exception."""
        raise ValueError(msg)

    @mcp.tool(task=True)
    def rpc_fail() -> dict:
        """Raises a JSON-RPC error."""
        raise Error(-32042, "custom failure", data={"why": "test"})

    @mcp.tool(task=True)
    async def gated(k: str) -> dict:
        """Runs until the test releases its gate."""
        RUNS[k] = RUNS.get(k, 0) + 1
        await held(k)
        return {"released": gate(k).is_set()}

    @mcp.tool(task=True)
    async def sleeper(k: str, secs: float = 5.0, ctx: Context = None) -> dict:
        """Async; sleeps in small steps, noting cancellation however it comes."""
        RUNS[k] = RUNS.get(k, 0) + 1
        end = time.monotonic() + secs
        try:
            while time.monotonic() < end:
                if ctx.cancelled:
                    SEEN[k] = "flag"
                    return {"stopped": True}
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            SEEN[k] = "cancelled-error"
            raise
        SEEN[k] = "ran-out"
        return {"slept": secs}

    @mcp.tool(task=True)
    def sync_poller(k: str, ctx: Context) -> dict:
        """Sync; polls ctx.cancelled and stops when it turns true."""
        RUNS[k] = RUNS.get(k, 0) + 1
        end = time.monotonic() + 60     # only against hanging: a cancel ends it
        while time.monotonic() < end:
            if ctx.cancelled:
                SEEN[k] = True
                return {"saw_cancel": True}
            time.sleep(0.01)
        SEEN[k] = False
        return {"saw_cancel": False}

    @mcp.tool(task=True)
    def sync_deaf(k: str) -> dict:
        """Sync; never looks at cancellation, and runs until the test releases
        its gate."""
        RUNS[k] = RUNS.get(k, 0) + 1
        gate(k).wait(60)
        SEEN[k] = "finished"
        return {"done": True}

    @mcp.tool(task=True)
    async def whoami(ctx: Context) -> dict:
        """Reports how Context sees this run."""
        return {"task_id": ctx.task_id, "streaming": ctx.streaming}

    @mcp.tool(task=True)
    async def progress(k: str, ctx: Context) -> dict:
        """report_progress with a message, then waits."""
        await ctx.report_progress(1, 2, message="halfway there")
        await held(k)
        return {"ok": True}

    @mcp.tool(task=True)
    async def status(k: str, ctx: Context) -> dict:
        """set_status, then waits."""
        await maybe_await(ctx.set_status("phase A"))
        await held(k)
        return {"ok": True}

    @mcp.tool(task=True)
    async def chatty(ctx: Context) -> dict:
        """Logs at several levels; the logs go nowhere in a task."""
        await ctx.debug("d")
        await ctx.info("i")
        await ctx.warning("w")
        await ctx.log("error", {"structured": True}, logger="t")
        return {"logged": True}

    @mcp.tool(task=True, guards=[lambda principal: False])
    def hidden(a: int) -> dict:
        """A guard hides this from everyone."""
        return {"a": a}

    return mcp


def plain_mcp():
    mcp = MCP("no-tasks", "1")

    @mcp.tool
    def add(a: int, b: int) -> dict:
        """Adds."""
        return {"sum": a + b}

    @mcp.tool
    async def whoami(ctx: Context) -> dict:
        """Inline Context."""
        return {"streaming": ctx.streaming}
    return mcp


# ── section machinery ────────────────────────────────────────────────────────
SECTIONS = []


def section(title, kinds=("wsgi", "asgi")):
    def deco(fn):
        SECTIONS.append((title, fn, kinds))
        return fn
    return deco


class HeldStore(MemoryTaskStore):
    """While `hold` is set, reads see the store as if no time had passed: a
    task that lives a fraction of a second once finished must still be there
    when a loaded machine's poll first sees it finish."""
    hold = True

    def get(self, task_id, now):
        return super().get(task_id, float("-inf") if self.hold else now)


def with_server(kind, mcp=None, **opts):
    opts.setdefault("task_poll", 0.05)
    opts.setdefault("tasks", MemoryTaskStore())    # the store is explicit (design 14)
    return serve(kind, mcp or build(), **opts)


# 0 ─ the harness itself, against features that exist without Tasks ──────────
@section("harness: framing, an ordinary call, the schema validator")
def s_harness(kind):
    drv = serve(kind, plain_mcp())
    try:
        r = tool(drv, "add", {"a": 2, "b": 3}, ext=False)
        check("ordinary tools/call answers 200", r.status, 200)
        check("... with a complete result", (r.result or {}).get("resultType"), "complete")
        check("... and structuredContent", (r.result or {}).get("structuredContent"), {"sum": 5})
        r = tool(drv, "add", {"a": 2, "b": 3}, ext=True)
        check("declaring the extension does not change a non-task server's answer",
              (r.result or {}).get("structuredContent"), {"sum": 5})
        r = tool(drv, "add", {"a": 1, "b": 1}, name="other")
        check("tools/call with a wrong Mcp-Name is -32020 today", r.code, HEADER_MISMATCH)
        r = tool(drv, "add", {"a": 1, "b": 1}, name=None)
        check("tools/call with no Mcp-Name is -32020 today", r.code, HEADER_MISMATCH)
        r = tool(drv, "nope", {})
        check("unknown tool is -32602 today", r.code, INVALID_PARAMS)
        r = call(drv, "tasks/get", {"taskId": "x" * 43})
        check("tasks/get on a server with no task tools is an error, not a result",
              r.result is None and r.code is not None, True)
        r = call(drv, "server/discover")
        caps = (r.result or {}).get("capabilities", {})
        check("discover: no tasks extension without a task tool",
              TASKS in (caps.get("extensions") or {}), False)
    finally:
        drv.close()
    # The validator accepts the spec's own examples and rejects a near miss.
    handle = {"resultType": "task", "taskId": "786512e2-9e0d-44bd-8f29-789f320fe840",
              "status": "working", "createdAt": "2025-11-25T10:30:00Z",
              "lastUpdatedAt": "2025-11-25T10:50:00Z", "ttlMs": 3600000, "pollIntervalMs": 5000}
    check_schema("the spec's example handle", "CreateTaskResult", handle)
    check("a handle with resultType complete is rejected",
              bool(schema_errors("CreateTaskResult", {**handle, "resultType": "complete"})), True)
    done = {**handle, "resultType": "complete", "status": "completed",
            "result": {"content": [{"type": "text", "text": "Hello, Luca!"}], "isError": False}}
    check_schema("the spec's example completed task", "GetTaskResult", done)
    check("a completed task without result is rejected",
          bool(schema_errors("GetTaskResult", {k: v for k, v in done.items() if k != "result"})),
          True)
    failed = {**handle, "resultType": "complete", "status": "failed",
              "error": {"code": -32603, "message": "API rate limit exceeded"}}
    check_schema("the spec's example failed task", "GetTaskResult", failed)
    check("a string ttlMs is rejected",
          bool(schema_errors("GetTaskResult", {**failed, "ttlMs": "60"})), True)
    check_schema("an empty acknowledgment", "CancelTaskResult", {"resultType": "complete"})
    check_schema("an empty acknowledgment", "UpdateTaskResult", {"resultType": "complete"})


# 1 ─ discovery ───────────────────────────────────────────────────────────────
@section("1. discovery")
def s_discovery(kind):
    drv = with_server(kind, legacy="stateless")
    try:
        r = call(drv, "server/discover")
        caps = (r.result or {}).get("capabilities", {})
        check("discover advertises the extension as {} when a tool has task=",
              (caps.get("extensions") or {}).get(TASKS), {})
        r = call(drv, "server/discover", ext=False)
        caps = (r.result or {}).get("capabilities", {})
        check("... whatever the requesting client declared",
              (caps.get("extensions") or {}).get(TASKS), {})
        r = legacy_call(drv, "initialize", {"protocolVersion": LEGACY, "capabilities": {},
                                            "clientInfo": {"name": "c", "version": "1"}})
        check("legacy initialize is answered", r.status, 200)
        caps = (r.result or {}).get("capabilities", {})
        check("legacy initialize does not advertise the extension",
              TASKS in json.dumps(caps), False)
    finally:
        drv.close()


# 2 ─ design table 3.1 ────────────────────────────────────────────────────────
@section("2. task= x client declaration (design table 3.1)")
def s_table31(kind):
    drv = with_server(kind)
    try:
        for tname in ("plain", "never"):
            for ext in (True, False):
                r = tool(drv, tname, {"a": 7}, ext=ext)
                check(f"task={'False (default)' if tname == 'plain' else 'False'}, "
                      f"{'declared' if ext else 'not declared'}: inline result",
                      ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
                      ("complete", {"a": 7}))
        r = tool(drv, "add", {"a": 1, "b": 2}, ext=True)
        check("task=True, declared: a task handle", (r.result or {}).get("resultType"), "task")
        r = tool(drv, "add", {"a": 1, "b": 2}, ext=False)
        check("task=True, not declared: inline result",
              ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
              ("complete", {"sum": 3}))
        check("... with no task fields", "taskId" in (r.result or {}), False)
        r = tool(drv, "must", {"a": 1}, ext=True)
        check('task="required", declared: a task handle', (r.result or {}).get("resultType"),
              "task")
        r = tool(drv, "must", {"a": 1}, ext=False)
        check('task="required", not declared: -32021', r.code, MISSING_CAPABILITY)
        check("... and no result", r.result, None)
        check("... naming the extension in data.requiredCapabilities.extensions",
              ((r.error.get("data") or {}).get("requiredCapabilities") or {})
              .get("extensions", {}).get(TASKS), {})
        # A client that declares other extensions but not this one has not declared it.
        params = {"name": "must", "arguments": {"a": 1},
                  "_meta": {META_VER: PROTOCOL,
                            META_CAPS: {"extensions": {"io.example/other": {}}}}}
        body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                           "params": params}).encode()
        r = drv.post({"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL,
                      "Mcp-Method": "tools/call", "Mcp-Name": "must"}, body)
        check("declaring a different extension is not declaring this one", r.code,
              MISSING_CAPABILITY)
    finally:
        drv.close()


# 3 ─ the task handle ─────────────────────────────────────────────────────────
@section("3. tools/call -> task handle")
def s_handle(kind):
    drv = with_server(kind, task_timeout=30, task_result_ttl=60, task_poll=0.25)
    try:
        before = datetime.now(timezone.utc)
        r = tool(drv, "add", {"a": 1, "b": 2})
        after = datetime.now(timezone.utc)
        h = r.result or {}
        check("answers 200", r.status, 200)
        check_schema("the handle", "CreateTaskResult", h)
        check("resultType is task", h.get("resultType"), "task")
        check("status is working", h.get("status"), "working")
        c, u = iso(h.get("createdAt")), iso(h.get("lastUpdatedAt"))
        check("createdAt is ISO 8601", c is not None, True)
        check("lastUpdatedAt is ISO 8601", u is not None, True)
        # ASSUMPTION: timestamps carry a UTC offset (an offset-less ISO 8601
        # time is ambiguous across hosts).
        check("createdAt carries a time zone", c is not None and c.tzinfo is not None, True)
        if c is not None and c.tzinfo is not None:
            # Between the moments just before and after the call, however long
            # it took; createdAt is cut to the millisecond.
            check("createdAt is the time of the call",
                  before - timedelta(milliseconds=1) <= c <= after, True)
        if c and u and c.tzinfo and u.tzinfo:
            check("lastUpdatedAt >= createdAt", u >= c, True)
        check("ttlMs is an integer", type(h.get("ttlMs")), int)
        check("ttlMs is task_timeout + task_result_ttl while running", h.get("ttlMs"), 90000)
        check("ttlMs is not the 0 cache hint", h.get("ttlMs") != 0, True)
        # ASSUMPTION (design 5.2 "skip the cache defaults"): no cacheScope on a handle.
        check("no cacheScope on a handle", "cacheScope" in h, False)
        check("pollIntervalMs is an integer", type(h.get("pollIntervalMs")), int)
        check("pollIntervalMs is task_poll in ms", h.get("pollIntervalMs"), 250)
        check("no result or error on a handle", ("result" in h, "error" in h), (False, False))

        tid = h.get("taskId", "")
        check("task ID is URL-safe", bool(re.fullmatch(r"[A-Za-z0-9_-]+", tid or "")), True)
        check("task ID carries at least 256 bits (43+ base64url characters)",
              len(tid or "") >= 43, True)
        ids = [tid] + [(tool(drv, "add", {"a": i, "b": i}).result or {}).get("taskId")
                       for i in range(9)]
        check("ten calls give ten distinct IDs", len(set(ids)), 10)
        prefix = max((len(_common(a, b)) for i, a in enumerate(ids) for b in ids[i + 1:]
                      if a and b), default=0)
        check("no two IDs share a long prefix (not sequential)", prefix < 8, True)

        # One JSON object even when SSE is acceptable and the tool takes Context.
        r = tool(drv, "whoami", {}, accept="application/json, text/event-stream")
        check("Context tool + SSE-accepting client: content type is JSON", r.ctype,
              "application/json")
        check("... one JSON object", (len(r.msgs), (r.result or {}).get("resultType")),
              (1, "task"))
        check("... carrying no progress or log frames",
              [m.get("method") for m in r.msgs if "method" in m], [])
        if kind == "asgi":
            # Control: the same request without the extension streams on ASGI,
            # so the JSON answer above is the task path's doing.
            r = tool(drv, "whoami", {}, ext=False, accept="application/json, text/event-stream")
            check("control: the inline call of that tool streams", r.ctype, "text/event-stream")
    finally:
        drv.close()


def _common(a, b):
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return a[:n]


# 4 ─ bad calls never become tasks ────────────────────────────────────────────
@section("4. bad calls never become tasks")
def s_badcalls(kind):
    drv = with_server(kind)
    try:
        r = tool(drv, "nope", {"a": 1})
        check("unknown tool: -32602", r.code, INVALID_PARAMS)
        check("... no result", r.result, None)
        r2 = tool(drv, "add", {"a": "x", "b": 2})
        res = r2.result or {}
        check("bad arguments: an inline result, resultType complete",
              res.get("resultType"), "complete")
        check("... with isError", res.get("isError"), True)
        check("... and no taskId", "taskId" in res, False)
        r3 = tool(drv, "add", {"b": 2})
        check("missing argument: inline isError, not a task",
              ((r3.result or {}).get("resultType"), (r3.result or {}).get("isError")),
              ("complete", True))
        h = tool(drv, "hidden", {"a": 1})
        check("a guard-denied task tool is not a task", h.result, None)
        check("... it answers like an unknown tool (status, code)", (h.status, h.code),
              (r.status, r.code))
        check("... with the same message, the name aside",
              (h.error.get("message") or "").replace("hidden", "<n>"),
              (r.error.get("message") or "").replace("nope", "<n>"))
        h = tool(drv, "hidden", {"a": "bad"})
        check("a guard-denied tool with bad arguments still looks unknown", (h.status, h.code),
              (r.status, r.code))
    finally:
        drv.close()


# 5 ─ tasks/get through the lifecycle (design table 5.3, 5.7) ─────────────────
@section("5. tasks/get lifecycle (design 5.3, 5.7)")
def s_lifecycle(kind):
    drv = with_server(kind, task_timeout=30, task_result_ttl=5)
    try:
        # working -> completed
        k = key()
        r, tid = started_task(drv, "gated", {"k": k})
        check("gated task created", tid is not None, True)
        g = get(drv, tid)
        check_schema("tasks/get while running", "GetTaskResult", g.result or {})
        check("tasks/get resultType is complete", (g.result or {}).get("resultType"), "complete")
        check("tasks/get while running: working", (g.result or {}).get("status"), "working")
        check("same taskId echoed", (g.result or {}).get("taskId"), tid)
        check("createdAt is stable between handle and get",
              (g.result or {}).get("createdAt"), (r.result or {}).get("createdAt"))
        check("ttlMs while running (task_timeout + task_result_ttl)",
              (g.result or {}).get("ttlMs"), 35000)
        check("no result while working", "result" in (g.result or {}), False)
        gate(k).set()
        p = wait_for(drv, tid)
        check("then completed", p.task.get("status"), "completed")
        check("every tasks/get was a valid GetTaskResult with resultType complete", p.bad, [])
        check("completed result inlined", p.task.get("result", {}).get("structuredContent"),
              {"released": True})

        # returns: result matches the inline call, structuredContent included
        t0 = time.monotonic()
        _, tid = started_task(drv, "add", {"a": 20, "b": 22})
        inline = tool(drv, "add", {"a": 20, "b": 22}, ext=False).result
        p = wait_for(drv, tid)
        t1 = time.monotonic()
        done = p.task
        check("returns -> completed", done.get("status"), "completed")
        check_schema("the completed task", "GetTaskResult", done)
        check("the inlined result is what the inline call returns",
              call_result(done.get("result")), call_result(inline))
        check("... including structuredContent", done.get("result", {}).get("structuredContent"),
              {"sum": 42})
        check("... and the content block", done.get("result", {}).get("content"),
              (inline or {}).get("content"))
        _, tid2 = started_task(drv, "echo", {"text": "hello"})
        p2 = wait_for(drv, tid2)
        check("a text-only result is inlined as the inline call's",
              call_result(p2.task.get("result")),
              call_result(tool(drv, "echo", {"text": "hello"}, ext=False).result))
        # 5.7: once finished, ttlMs = (finished - created) + task_result_ttl
        ttl = done.get("ttlMs")
        check("ttlMs after finishing is an integer", type(ttl), int)
        lo, hi = 5000, 5000 + int((t1 - t0) * 1000) + 1000
        check(f"ttlMs after finishing is task_result_ttl plus the run ({lo}..{hi})",
              isinstance(ttl, int) and lo <= ttl <= hi, True)
        c, u = iso(done.get("createdAt")), iso(done.get("lastUpdatedAt"))
        if c and u and c.tzinfo and u.tzinfo:
            check("lastUpdatedAt moved no earlier than createdAt", u >= c, True)
            run_ms = (u - c).total_seconds() * 1000
            check("ttlMs ~= (lastUpdatedAt - createdAt) + task_result_ttl (within 1 s)",
                  isinstance(ttl, int) and abs(ttl - (run_ms + 5000)) <= 1000, True)

        # ordinary exception -> completed with isError
        _, tid = started_task(drv, "boom", {"msg": "kaboom"})
        p = wait_for(drv, tid)
        inline = tool(drv, "boom", {"msg": "kaboom"}, ext=False).result
        check("ordinary exception -> completed", p.task.get("status"), "completed")
        check("... with isError: true", p.task.get("result", {}).get("isError"), True)
        check("... the same result as inline", call_result(p.task.get("result")),
              call_result(inline))
        check("... and no error field", "error" in p.task, False)
        check_schema("the isError task", "GetTaskResult", p.task)

        # micromcp.Error -> failed with the JSON-RPC error
        _, tid = started_task(drv, "rpc_fail")
        p = wait_for(drv, tid)
        check("micromcp.Error -> failed", p.task.get("status"), "failed")
        check_schema("the failed task", "GetTaskResult", p.task)
        e = p.task.get("error") or {}
        check("... error.code", e.get("code"), -32042)
        check("... error.message", e.get("message"), "custom failure")
        check("... error.data (design 5.3)", e.get("data"), {"why": "test"})
        check("... and no result field", "result" in p.task, False)
        check("every poll had resultType complete", p.bad, [])
    finally:
        drv.close()


@section("5. tasks/get: cancelled and timed-out runs (design 5.3)")
def s_lifecycle_end(kind):
    # The cancel runs on a server with a long task_timeout: under a short one
    # a slow machine could reach the timeout before the cancel arrived.
    drv = with_server(kind, task_timeout=30, task_result_ttl=30)
    try:
        k = key()
        _, tid = started_task(drv, "sleeper", {"k": k, "secs": 60})
        started(k)
        check("tasks/cancel acknowledged", (cancel(drv, tid).result or {}).get("resultType"),
              "complete")
        p = wait_for(drv, tid)
        check("cancelled -> cancelled", p.task.get("status"), "cancelled")
        check_schema("the cancelled task", "GetTaskResult", p.task)
        check("... no result and no error", ("result" in p.task, "error" in p.task),
              (False, False))
    finally:
        drv.close()

    drv = with_server(kind, task_timeout=0.3, task_result_ttl=30)
    try:
        k = key()
        _, tid = started_task(drv, "sleeper", {"k": k, "secs": 60})
        p = wait_for(drv, tid)
        check("runs past task_timeout -> failed", p.task.get("status"), "failed")
        check("... with -32603", (p.task.get("error") or {}).get("code"), INTERNAL_ERROR)
        # The handler would run a minute; it records "ran-out" only if it got
        # to its end, so its absence when the failure shows is the order.
        check("... at the timeout, not when the handler would end",
              SEEN.get(k) != "ran-out", True)
        check_schema("the timed-out task", "GetTaskResult", p.task)
        check("... the handler saw the timeout as a cancellation",
              seen(k) in ("flag", "cancelled-error"), True)
        check("every poll had resultType complete", p.bad, [])
    finally:
        drv.close()


# 6 ─ Context in task mode (design table 3.2) ─────────────────────────────────
@section("6. Context in task mode (design 3.2)")
def s_context(kind):
    drv = with_server(kind)
    try:
        k = key()
        _, tid = started_task(drv, "progress", {"k": k})
        p = wait_for(drv, tid, lambda t: t.get("statusMessage") == "halfway there")
        check("report_progress(message=) becomes statusMessage",
              p.task.get("statusMessage"), "halfway there")
        check("... while the task is still working", p.task.get("status"), "working")
        gate(k).set()
        check("... and the task then completes", wait_for(drv, tid).task.get("status"),
              "completed")

        k = key()
        _, tid = started_task(drv, "status", {"k": k})
        p = wait_for(drv, tid, lambda t: t.get("statusMessage") == "phase A")
        check("ctx.set_status sets statusMessage", p.task.get("statusMessage"), "phase A")
        gate(k).set()
        check("... and the task then completes", wait_for(drv, tid).task.get("status"),
              "completed")

        r, tid = started_task(drv, "whoami")
        p = wait_for(drv, tid)
        sc = p.task.get("result", {}).get("structuredContent") or {}
        check("ctx.task_id is the task's ID in a task", sc.get("task_id"), tid)
        check("ctx.streaming is false in a task", sc.get("streaming"), False)
        r = tool(drv, "whoami", {}, ext=False)
        check("ctx.task_id is None inline",
              ((r.result or {}).get("structuredContent") or {}).get("task_id", "missing"), None)

        k = key()
        _, tid = started_task(drv, "sync_poller", {"k": k})
        started(k)
        ack = cancel(drv, tid)
        check("cancel of a sync poller acknowledged", (ack.result or {}).get("resultType"),
              "complete")
        p = wait_for(drv, tid)
        check("a sync handler sees ctx.cancelled turn true", seen(k), True)
        # ASSUMPTION: a handler that returns after the cancel request was
        # recorded ends `cancelled` (design 5.5: its result is discarded).
        check("... and the task ends cancelled", p.task.get("status"), "cancelled")

        k = key()
        _, tid = started_task(drv, "sleeper", {"k": k, "secs": 60})
        started(k)
        cancel(drv, tid)
        p = wait_for(drv, tid)
        check("an async handler is cancelled (CancelledError or ctx.cancelled)",
              seen(k) in ("flag", "cancelled-error"), True)
        check("... and the task ends cancelled", p.task.get("status"), "cancelled")

        _, tid = started_task(drv, "chatty")
        p = wait_for(drv, tid)
        check("log calls in a task do not break it", p.task.get("status"), "completed")
        check("... the result is intact", p.task.get("result", {}).get("structuredContent"),
              {"logged": True})
    finally:
        drv.close()


# 7 ─ tasks/cancel ────────────────────────────────────────────────────────────
@section("7. tasks/cancel")
def s_cancel(kind):
    drv = with_server(kind)
    try:
        k = key()
        _, tid = started_task(drv, "gated", {"k": k})
        ack = cancel(drv, tid)
        check("answers 200", ack.status, 200)
        check_schema("the acknowledgment", "CancelTaskResult", ack.result or {})
        check("the acknowledgment is empty",
              sorted(set(ack.result or {"x": 1}) - {"resultType", "_meta", "ttlMs", "cacheScope"}),
              [])
        check("... and carries no task fields", "status" in (ack.result or {}), False)
        p = wait_for(drv, tid)
        check("the gated task ends cancelled", p.task.get("status"), "cancelled")
        ack2 = cancel(drv, tid)
        check("a second cancel of a cancelled task is still acknowledged or ignored",
              ack2.result is not None or ack2.code == INVALID_PARAMS, True)
        check("... it stays cancelled", get(drv, tid).result.get("status"), "cancelled")

        _, tid = started_task(drv, "add", {"a": 1, "b": 1})
        wait_for(drv, tid)
        ack = cancel(drv, tid)
        check("cancel of a finished task is acknowledged", (ack.result or {}).get("resultType"),
              "complete")
        g = get(drv, tid).result or {}
        check("... and completed stands", g.get("status"), "completed")
        check("... with its result", (g.get("result") or {}).get("structuredContent"),
              {"sum": 2})

        k = key()
        # The handler runs until its gate opens, after the cancel, so the
        # cancel is sure to reach it running however slow the machine.
        _, tid = started_task(drv, "sync_deaf", {"k": k})
        started(k)
        cancel(drv, tid)
        p = wait_for(drv, tid)
        check("a sync handler that never polls: the task ends cancelled", p.task.get("status"),
              "cancelled")
        gate(k).set()
        check("... the handler runs on to its end", seen(k), "finished")
        g = get(drv, tid).result or {}
        check("... its result is discarded and the task stays cancelled (design 5.5)",
              (g.get("status"), "result" in g), ("cancelled", False))

        r = cancel(drv, "A" * 43)
        check("cancel of an unknown ID: -32602", r.code, INVALID_PARAMS)
        check("... no result", r.result, None)
    finally:
        drv.close()


# 8 ─ tasks/update ────────────────────────────────────────────────────────────
@section("8. tasks/update")
def s_update(kind):
    drv = with_server(kind)
    try:
        k = key()
        _, tid = started_task(drv, "gated", {"k": k})
        r = update(drv, tid, {})
        check("update of an existing task: 200", r.status, 200)
        check_schema("the acknowledgment", "UpdateTaskResult", r.result or {})
        check("the acknowledgment is empty",
              sorted(set(r.result or {"x": 1}) - {"resultType", "_meta", "ttlMs", "cacheScope"}),
              [])
        r = update(drv, tid, {"never-issued": {"action": "accept", "content": {"x": 1}}})
        check("responses to keys never issued are ignored, and acknowledged",
              (r.result or {}).get("resultType"), "complete")
        check("... the task is still working", (get(drv, tid).result or {}).get("status"),
              "working")
        r = update(drv, "B" * 43, {})
        check("update of an unknown ID: -32602", r.code, INVALID_PARAMS)
        for bad, label in (("nope", "a string"), ([], "a list"), (None, "null"), (5, "a number")):
            r = call(drv, "tasks/update", {"taskId": tid, "inputResponses": bad})
            check(f"inputResponses as {label}: -32602", r.code, INVALID_PARAMS)
        # ASSUMPTION: inputResponses is required (the schema requires it).
        r = call(drv, "tasks/update", {"taskId": tid})
        check("inputResponses missing: -32602", r.code, INVALID_PARAMS)
        gate(k).set()
        check("the task completes normally afterwards", wait_for(drv, tid).task.get("status"),
              "completed")
        r = update(drv, tid, {})
        check("update of a finished task is acknowledged", (r.result or {}).get("resultType"),
              "complete")
    finally:
        drv.close()


# 9 ─ Mcp-Name binding ───────────────────────────────────────────────────────
@section("9. Mcp-Name binding and taskId type")
def s_binding(kind):
    drv = with_server(kind)
    try:
        k = key()
        _, tid = started_task(drv, "gated", {"k": k})
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            r = call(drv, method, {"taskId": tid, **extra}, name=None)
            check(f"{method} without Mcp-Name: -32020", r.code, HEADER_MISMATCH)
            r = call(drv, method, {"taskId": tid, **extra}, name=tid[:-1] + "x")
            check(f"{method} with an Mcp-Name that differs: -32020", r.code, HEADER_MISMATCH)
            for bad in (123, None, ["x"], {"id": tid}):
                r = call(drv, method, {"taskId": bad, **extra}, name=tid)
                check(f"{method} with taskId={bad!r}: -32602", r.code, INVALID_PARAMS)
            r = call(drv, method, {**extra}, name=tid)
            check(f"{method} with no taskId: -32602", r.code, INVALID_PARAMS)
        check("the refused cancels did not cancel", (get(drv, tid).result or {}).get("status"),
              "working")
        gate(k).set()
        wait_for(drv, tid)
    finally:
        drv.close()


# 10 ─ capability gate ───────────────────────────────────────────────────────
@section("10. capability gate on tasks/* and subscriptions/listen")
def s_capgate(kind):
    drv = with_server(kind)
    try:
        k = key()
        _, tid = started_task(drv, "gated", {"k": k})
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            r = call(drv, method, {"taskId": tid, **extra}, ext=False)
            check(f"{method} without the extension declared: -32021", r.code, MISSING_CAPABILITY)
            check("... naming the extension",
                  ((r.error.get("data") or {}).get("requiredCapabilities") or {})
                  .get("extensions", {}).get(TASKS), {})
        check("the undeclared cancel did nothing", (get(drv, tid).result or {}).get("status"),
              "working")
        gate(k).set()
        wait_for(drv, tid)

        sub = {"notifications": {"taskIds": [tid]}}
        r = call(drv, "subscriptions/listen", sub, ext=False)
        check("subscriptions/listen naming taskIds without the extension: -32021", r.code,
              MISSING_CAPABILITY)
        check("... naming the extension",
              ((r.error.get("data") or {}).get("requiredCapabilities") or {})
              .get("extensions", {}).get(TASKS), {})
        r = call(drv, "subscriptions/listen", {"notifications": {}}, ext=False)
        check("subscriptions/listen without taskIds needs no extension", r.code, None)
        r = call(drv, "subscriptions/listen", {"notifications": {"taskIds": "x"}})
        check("taskIds that is not a list: -32602", r.code, INVALID_PARAMS)
        r = call(drv, "subscriptions/listen", {"notifications": {"taskIds": [1]}})
        check("taskIds that is not a list of strings: -32602", r.code, INVALID_PARAMS)
        r = call(drv, "subscriptions/listen", sub)
        check("subscriptions/listen naming taskIds with the extension: answered", r.code, None)
        acks = [m for m in r.msgs if m.get("method") == "notifications/subscriptions/acknowledged"]
        check("... any acknowledgment does not list taskIds",
              [a for a in acks if "taskIds" in ((a.get("params") or {}).get("notifications") or {})],
              [])
        if kind == "asgi":
            r = call(drv, "subscriptions/listen", sub, accept="application/json, text/event-stream")
            acks = [m for m in r.msgs
                    if m.get("method") == "notifications/subscriptions/acknowledged"]
            check("over SSE the acknowledgment is sent", len(acks), 1)
            check("... without taskIds",
                  "taskIds" in (((acks or [{}])[0].get("params") or {}).get("notifications") or {}),
                  False)
            check("... and the listen request completes", (r.result or {}).get("_meta", {})
                  .get(META_SUB) is not None, True)
    finally:
        drv.close()


# 11 ─ owner binding (design 6.2) ─────────────────────────────────────────────
PRINCIPALS = {
    "alice": {"sub": "alice", "client_id": "c1", "scopes": [], "claims": {"iss": "https://idp.one"}},
    "alice2": {"sub": "alice", "client_id": "c2", "scopes": [], "claims": {"iss": "https://idp.one"}},
    "alice-elsewhere": {"sub": "alice", "claims": {"iss": "https://idp.two"}},
    "bob": {"sub": "bob", "claims": {"iss": "https://idp.one"}},
    "nosub": {"name": "carol"},
    "red1": {"team": "red", "sub": "r1"},
    "red2": {"team": "red", "sub": "r2"},
    "blue": {"team": "blue", "sub": "b1"},
}


def authenticate(headers):
    token = (headers.get("authorization") or "").removeprefix("Bearer ")
    return PRINCIPALS.get(token)


@section("11. owner binding (design 6.2)")
def s_owner(kind):
    drv = with_server(kind, authenticate=authenticate)
    try:
        k = key()
        _, tid = started_task(drv, "gated", {"k": k}, auth="alice")
        check("alice creates a task", tid is not None, True)
        unknown = "C" * 43
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            theirs = call(drv, method, {"taskId": tid, **extra}, auth="bob")
            missing = call(drv, method, {"taskId": unknown, **extra}, auth="bob")
            check(f"{method} by another principal: -32602", theirs.code, INVALID_PARAMS)
            check("... indistinguishable from an unknown ID (status, error)",
                  (theirs.status, strip_id(theirs.error, tid)),
                  (missing.status, strip_id(missing.error, unknown)))
            check("... and no result", theirs.result, None)
        other_iss = get(drv, tid, auth="alice-elsewhere")
        check("same sub from another issuer is another owner", other_iss.code, INVALID_PARAMS)
        g = get(drv, tid, auth="alice")
        check("the owner reads it", (g.result or {}).get("status"), "working")
        g = get(drv, tid, auth="alice2")
        check("the same sub and iss through another client reads it",
              (g.result or {}).get("status"), "working")
        r = update(drv, tid, {}, auth="alice")
        check("the owner's update is acknowledged", (r.result or {}).get("resultType"), "complete")
        gate(k).set()
        p = wait_for(drv, tid, auth="alice")
        check("bob's cancel did not touch alice's task", p.task.get("status"), "completed")

        k = key()
        _, tid = started_task(drv, "gated", {"k": k}, auth="alice")
        r = cancel(drv, tid, auth="alice")
        check("the owner's cancel is acknowledged", (r.result or {}).get("resultType"), "complete")
        check("... and honored", wait_for(drv, tid, auth="alice").task.get("status"),
              "cancelled")

        r = tool(drv, "add", {"a": 1, "b": 1}, auth="nosub")
        check("a principal with no derivable owner key cannot create a task: 500", r.status, 500)
        check("... no task handle", (r.result or {}).get("resultType"), None)
        r = tool(drv, "add", {"a": 1, "b": 1}, auth="nosub", ext=False)
        check("... though it may still call the tool inline",
              (r.result or {}).get("structuredContent"), {"sum": 2})
    finally:
        drv.close()

    drv = with_server(kind, authenticate=authenticate,
                      task_owner=lambda p: p.get("team") if isinstance(p, dict) else None)
    try:
        _, tid = started_task(drv, "add", {"a": 2, "b": 2}, auth="red1")
        check("task_owner=: red1 creates a task", tid is not None, True)
        p = wait_for(drv, tid, auth="red2")
        check("task_owner=: red2 shares the key and reads it", p.task.get("status"), "completed")
        r = get(drv, tid, auth="blue")
        check("task_owner=: blue does not", r.code, INVALID_PARAMS)
        r = tool(drv, "add", {"a": 1, "b": 1}, auth="nosub")
        check("task_owner= returning None: 500", r.status, 500)
    finally:
        drv.close()

    drv = with_server(kind)
    try:
        _, tid = started_task(drv, "add", {"a": 3, "b": 3})
        p = wait_for(drv, tid, auth="anyone-at-all")
        check("no authenticate=: the ID alone suffices", p.task.get("status"), "completed")
    finally:
        drv.close()


# 12 ─ expiry ────────────────────────────────────────────────────────────────
@section("12. expiry")
def s_expiry(kind):
    store = HeldStore()
    drv = with_server(kind, task_result_ttl=0.3, tasks=store)
    try:
        _, tid = started_task(drv, "add", {"a": 1, "b": 2})
        p = wait_for(drv, tid)
        check("finished", p.task.get("status"), "completed")
        ttl = p.task.get("ttlMs")
        c, u = iso(p.task.get("createdAt")), iso(p.task.get("lastUpdatedAt"))
        run_ms = (u - c).total_seconds() * 1000 if c and u else None
        check("ttlMs reflects the short task_result_ttl (the run plus 300 ms)",
              isinstance(ttl, int) and run_ms is not None and abs(ttl - (run_ms + 300)) <= 2,
              True)
        # The 0.3 s began when the task ended, before the poll above saw it.
        store.hold = False
        time.sleep(0.6)
        r = get(drv, tid)
        check("after task_result_ttl the task is not found: -32602", r.code, INVALID_PARAMS)
        check("... like an unknown ID",
              (r.status, strip_id(r.error, tid)),
              (lambda m: (m.status, strip_id(m.error, "D" * 43)))(get(drv, "D" * 43)))
        r = cancel(drv, tid)
        check("cancel of an expired task: -32602", r.code, INVALID_PARAMS)
        r = update(drv, tid, {})
        check("update of an expired task: -32602", r.code, INVALID_PARAMS)
    finally:
        drv.close()


# 13 ─ max_tasks ─────────────────────────────────────────────────────────────
@section("13. max_tasks")
def s_limits(kind):
    drv = with_server(kind, max_tasks=1)
    try:
        k1, k2 = key(), key()
        _, tid = started_task(drv, "gated", {"k": k1})
        check("first task created", tid is not None, True)
        r = tool(drv, "gated", {"k": k2})
        check("second task while one runs: HTTP 503", r.status, 503)
        check("... no task handle", (r.result or {}).get("taskId"), None)
        time.sleep(0.1)
        check("... and its handler never ran", RUNS.get(k2, 0), 0)
        r = tool(drv, "add", {"a": 1, "b": 1}, ext=False)
        check("an inline call is not counted against max_tasks",
              (r.status, (r.result or {}).get("structuredContent")), (200, {"sum": 2}))
        gate(k1).set()
        check("the first task ends", wait_for(drv, tid).task.get("status"), "completed")
        # The slot is free by the time the end can be read: the next call is
        # a task at the first try.
        r = tool(drv, "add", {"a": 1, "b": 1})
        check("once it finishes, a new task is accepted", (r.status, (r.result or {}).get("resultType")),
              (200, "task"))
    finally:
        drv.close()


# 14 ─ the 2025 era ──────────────────────────────────────────────────────────
@section("14. legacy era (legacy='stateless')")
def s_legacy(kind):
    drv = with_server(kind, legacy="stateless")
    try:
        r = legacy_call(drv, "tools/call", {"name": "add", "arguments": {"a": 4, "b": 5}})
        res = r.result or {}
        check("2025-era tools/call to a task=True tool: answered 200", r.status, 200)
        check("... with an ordinary inline result", res.get("structuredContent"), {"sum": 9})
        check("... not a task", ("taskId" in res, res.get("resultType")), (False, None))
        r = legacy_call(drv, "tools/call", {"name": "whoami", "arguments": {}})
        sc = (r.result or {}).get("structuredContent") or {}
        check("... and ctx.task_id is None there", sc.get("task_id", "missing"), None)
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            r = legacy_call(drv, method, {"taskId": "E" * 43, "inputResponses": {}})
            check(f"2025-era {method}: unknown method (-32601)", r.code, METHOD_NOT_FOUND)
    finally:
        drv.close()


# 15 ─ WSGI specifics ────────────────────────────────────────────────────────
@section("15. WSGI: prompt answer, tasks outlive timeout=", kinds=("wsgi",))
def s_wsgi(kind):
    drv = with_server(kind, timeout=0.2)
    try:
        # The handlers run until the test opens their gates, so "before the
        # handler ends" and "past timeout=" are orders the test sets, not
        # durations a slow machine could stretch.
        k = key()
        _, tid = started_task(drv, "gated", {"k": k})
        check("the creating request returns before the handler ends",
              (tid is not None, (get(drv, tid).result or {}).get("status")), (True, "working"))
        check("... with a handle", tid is not None, True)
        time.sleep(0.4)                 # past timeout=0.2
        gate(k).set()
        p = wait_for(drv, tid)
        check("a task outlives the WSGI timeout=", p.task.get("status"), "completed")
        check("... running to its natural end",
              (p.task.get("result") or {}).get("structuredContent"), {"released": True})
        k = key()
        _, tid = started_task(drv, "sync_deaf", {"k": k})
        started(k)
        time.sleep(0.4)                 # past timeout=0.2
        gate(k).set()
        check("a sync task outlives timeout= too", wait_for(drv, tid).task.get("status"),
              "completed")
    finally:
        drv.close()


# ── run ──────────────────────────────────────────────────────────────────────
def main():
    global FAIL
    t0 = time.monotonic()
    for title, fn, kinds in SECTIONS:
        for kind in kinds:
            print(f"\n[{kind}] {title}", flush=True)
            STALLED[0] = False
            try:
                fn(kind)
            except Exception:  # noqa: BLE001 - one broken section must not stop the rest
                FAIL += 1
                print(f"  FAIL  section raised: [{kind}] {title}")
                print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
    for g in GATES.values():
        g.set()
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
