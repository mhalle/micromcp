"""`CeleryTasks` (docs/design/tasks.md, 13.5) end to end, in one process: Celery
as the runner for task tools, with a real Celery worker running in this
process (memory broker, in-memory cache result backend), so the states are
Celery's own. States a worker cannot be made to produce on cue (RECEIVED,
RETRY, a custom one, odd FAILURE payloads) are written to the backend
directly. Covers the registration refusals, the call table, every row of the
state table, cancellation by revoke, the signed task ID, owner binding, a
backend outage, and that no exception message or traceback reaches a client.
Skips without Celery."""
import asyncio
import datetime
import io
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time

try:
    import celery  # noqa: F401
except ImportError:
    print("  SKIP  celery is not installed")
    sys.exit(0)

from celery import Celery
from celery.contrib.testing.worker import start_worker
from celery.worker import state as _celery_worker_state
from celery.signals import before_task_publish

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, CeleryTasks,
                      Context, Principal, Server, TaskRunner, TaskTokens)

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


def refused(fn):
    return raises(fn, (ValueError, TypeError)) in ("ValueError", "TypeError")


HERE = pathlib.Path(__file__).parent

print("importing micromcp does not import Celery")
proc = subprocess.run([sys.executable, "-c", "import micromcp, sys; "
                       "print(micromcp.CeleryTasks.__name__, 'celery' in sys.modules)"],
                      capture_output=True, text=True, cwd=HERE, env={**os.environ})
check("a fresh interpreter: CeleryTasks there, celery not imported", proc.stdout.strip(),
      "CeleryTasks False")
proc = subprocess.run([sys.executable, "-c", "import sys; sys.modules['celery'] = None; "
                       "from micromcp import CeleryTasks; "
                       "print(CeleryTasks(secret='x' * 32).terminate)"],
                      capture_output=True, text=True, cwd=HERE, env={**os.environ})
check("with Celery unimportable: CeleryTasks imports and constructs", proc.stdout.strip(),
      "False")


# ── the app, the tasks, and a record of what is published ────────────────────
app = Celery("mcptest", broker="memory://", backend="cache+memory://")
app.conf.task_track_started = True          # so a running job reads STARTED
app.conf.broker_transport_options = {"polling_interval": 0.02}   # memory broker: poll fast
nobackend = Celery("nobackend", broker="memory://")

SECRET_KEY = "a-test-secret-that-is-long-enough-for-hmac"
SECRET = "s3cr3t-detail-only-the-server-knows"
GATE = threading.Event()                    # replaced per suite; hold() waits on it

PUBLISHED: list = []                        # (task name, job ID, kwargs), from the broker side


@before_task_publish.connect
def _published(sender=None, headers=None, body=None, **kw):
    PUBLISHED.append((sender, headers.get("id"), body[1]))


@app.task
def build_report(account: int, fmt: str = "pdf") -> dict:
    """Build a report for an account."""
    return {"account": account, "fmt": fmt, "pid": os.getpid()}


@app.task
def explode(x: int) -> dict:
    """Always fails, with a message that must stay on the server."""
    raise ValueError(f"{SECRET}: account {x}")


@app.task
def when(day: datetime.date) -> str:
    """Reports the type it received."""
    return type(day).__name__


@app.task
def must(x: int) -> dict:
    """Only as a task."""
    return {"x": x}


@app.task
def whoami(p: Principal, n: int = 0) -> dict:
    """Echoes the principal it was given."""
    return {"p": p, "n": n}


@app.task
def hold(x: int) -> dict:
    """Runs until the gate opens: holds the worker's one thread."""
    GATE.wait(30)
    return {"x": x}


@app.task(queue="parked")
def parked(x: int) -> dict:
    """Routed to a queue no worker consumes, so it stays PENDING."""
    return {"x": x}


@app.task(queue="later")
def later(x: int) -> dict:
    """On a queue the worker joins only when the cancel test tells it to, so
    a revoke is certain to reach the worker before the job does."""
    LATER_RAN.append(x)
    return {"x": x}


@app.task(ignore_result=True)
def fire(x: int) -> dict:
    """Its result is never stored."""
    return {"x": x, "ran": "here"}


@nobackend.task
def nob(x: int) -> dict:
    """On an app with no result backend."""
    return {"x": x, "ran": "here"}


@app.task(bind=True)
def bound(self, x: int) -> int:
    return x


@app.task
def wants_ctx(x: int, ctx: Context) -> int:
    return x


@app.task
def build_report_2(account: int) -> dict:
    return {}


def plain_function(x: int) -> int:
    return x


# Count revokes, and their options, as the control API is asked for them.
REVOKES: list = []
LATER_RAN: list = []                        # arguments of every `later` job that actually ran
_real_revoke = app.control.revoke


def counting_revoke(task_id, **kw):
    REVOKES.append((task_id, kw))
    return _real_revoke(task_id, **kw)


app.control.revoke = counting_revoke

# A backend outage: every read of a job's state raises while DOWN is set. The
# backend object is per thread in Celery, so the class is patched.
DOWN = False
_backend_cls = type(app.backend)
_real_meta = _backend_cls.get_task_meta


def flaky_meta(self, task_id, *a, **k):
    if DOWN:
        raise ConnectionError("SECRET-OUTAGE-DETAIL backend is down")
    return _real_meta(self, task_id, *a, **k)


_backend_cls.get_task_meta = flaky_meta


# ── settings, and registration ───────────────────────────────────────────────
print("CeleryTasks() options are checked")
check("secret= is required", raises(lambda: CeleryTasks(), TypeError), "TypeError")
check("secret=None refused", raises(lambda: CeleryTasks(secret=None), ValueError), "ValueError")
for bad in ("short", b"", "", 12345, "x" * 31):
    check(f"secret={bad!r} refused", refused(lambda b=bad: CeleryTasks(secret=b)), True)
check("secret as bytes, and a list of secrets, accepted",
      (refused(lambda: CeleryTasks(secret=b"b" * 32)),
       refused(lambda: CeleryTasks(secret=["n" * 32, "o" * 32]))), (False, False))
check("terminate must be a bool", raises(lambda: CeleryTasks(secret=SECRET_KEY, terminate=1),
                                         TypeError), "TypeError")
check("terminate defaults to False", CeleryTasks(secret=SECRET_KEY).terminate, False)
check("a CeleryTasks is a TaskRunner", isinstance(CeleryTasks(secret=SECRET_KEY), TaskRunner),
      True)


def build(jobs=None, **kw):
    mcp, jobs = MCP("reports", "1"), jobs or CeleryTasks(secret=SECRET_KEY, **kw)
    for t in (build_report, explode, when, whoami, hold, parked, later, fire, nob):
        check(f"jobs.tool(mcp) returns the task itself ({t.name})", jobs.tool(mcp)(t) is t, True)
    jobs.tool(mcp, required=True)(must)
    return mcp, jobs


print("registration")
mcp, jobs = build()
e = mcp.tools["build_report"]
check("registered with task=True and runner=jobs", (e["_task"], e["_runner"] is jobs), (True, True))
check("the plain function is registered", e["_fn"] is build_report.__wrapped__, True)
check("name, schema, and description from the function",
      (sorted(e["inputSchema"]["properties"]), e["inputSchema"].get("required"),
       e["description"]), (["account", "fmt"], ["account"], "Build a report for an account."))
check("required=True registers task='required'", mcp.tools["must"]["_task"], "required")
check("the Principal parameter is not in the schema",
      sorted(mcp.tools["whoami"]["inputSchema"]["properties"]), ["n"])
m2 = MCP("r2", "1")
j2 = CeleryTasks(secret=SECRET_KEY)
check("bind=True refused", raises(lambda: j2.tool(m2)(bound), ValueError), "ValueError")
check("a plain function refused", raises(lambda: j2.tool(m2)(plain_function), TypeError),
      "TypeError")
check("  nothing registered by either refusal", sorted(m2.tools), [])
check("task= refused (CeleryTasks sets it)", refused(lambda: j2.tool(m2, task=False)(must)), True)
check("runner= refused (CeleryTasks sets it)", refused(lambda: j2.tool(m2, runner=None)(must)),
      True)
check("required must be a bool", refused(lambda: j2.tool(m2, required="yes")(must)), True)
check("a Context parameter refused (by mcp.tool)", refused(lambda: j2.tool(m2)(wants_ctx)), True)
check("  nothing registered by these refusals", sorted(m2.tools), [])
j2.tool(m2, name="report")(build_report)
check("another task under the same name refused, even with replace=True",
      refused(lambda: j2.tool(m2, name="report", replace=True)(build_report_2)), True)
check("  the first registration stands", m2.tools["report"]["_fn"] is build_report.__wrapped__,
      True)
check("the same task again with replace=True is fine",
      j2.tool(m2, name="report", replace=True)(build_report) is build_report, True)
check("one CeleryTasks serves one MCP", refused(lambda: j2.tool(MCP("r3", "1"))(must)), True)
check("the registered task still behaves as a Celery task",
      (build_report.name, build_report(3, "csv")["fmt"]), (f"{app.main}.build_report", "csv"))


# ── clients ──────────────────────────────────────────────────────────────────
BODIES: list = []          # every response body, to search for leaks


def request(method, params=None, *, declare=True, name=None, token=None):
    params = dict(params or {})
    caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
    params["_meta"] = {META_VER: PROTOCOL, META_CAPS: caps}
    hdrs = {"content-type": "application/json", "accept": "application/json",
            "mcp-protocol-version": PROTOCOL, "mcp-method": method}
    name = name if name is not None else params.get("taskId") or params.get("name")
    if name is not None:
        hdrs["mcp-name"] = name
    if token:
        hdrs["authorization"] = f"Bearer {token}"
    return hdrs, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                             "params": params}).encode()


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
            box["s"] = int(status.split()[0])
        data = b"".join(self.app(env, start))
        return box["s"], data


class AsgiClient:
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
            return msgs[0]["status"], b"".join(m.get("body", b"") for m in msgs[1:])
        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(15)


def rpc(client, method, params=None, **k):
    status, data = client.send(*request(method, params, **k))
    BODIES.append(data.decode())
    return status, json.loads(data) if data else None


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


TOKENS = TaskTokens(SECRET_KEY)


def payload(tid):
    got = TOKENS.read(tid, time.time())
    return got[0] if got else None


def job_id(tid):
    return payload(tid)["j"]


def wait_for(client, tid, done, timeout=60.0, **k):
    """Poll tasks/get until `done(task)`; the last task read either way."""
    end = time.monotonic() + timeout
    while True:
        g = result(get(client, tid, **k)) or {}
        if done(g) or time.monotonic() > end:
            return g
        time.sleep(0.02)


def wait_state(jid, state, timeout=60.0):
    end = time.monotonic() + timeout
    while app.AsyncResult(jid).state != state and time.monotonic() < end:
        time.sleep(0.02)
    return app.AsyncResult(jid).state


def published_since(n):
    return PUBLISHED[n:]


try:
    from jsonschema import Draft202012Validator
    SCHEMA = json.loads((HERE / "schemas" / "tasks-v2.schema.json").read_text())
except ImportError:                       # pragma: no cover - the test group has it
    Draft202012Validator = SCHEMA = None


def valid(shape, res):
    if SCHEMA is None:
        return []
    v = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{shape}"})
    return sorted(e.message for e in v.iter_errors(res))


NOT_FOUND = (400, -32602, "Task not found")


def finished(g):
    return g.get("status") != "working"


def strip(res):
    """A CallToolResult without its envelope, to compare task and inline answers."""
    return {k: v for k, v in res.items() if k not in ("resultType",)}


# ── the bulk, once per transport ─────────────────────────────────────────────
def suite(kind, make):
    global GATE, DOWN
    T = f"[{kind}] "
    mcp, jobs = build()
    srv = Server if kind == "WSGI" else ASGIServer
    app_ = srv(mcp, task_poll=1.0)
    c = make(app_)

    print(f"{T}discovery")
    r = result(rpc(c, "server/discover"))
    check(T + "discover advertises the Tasks extension",
          ((r or {}).get("capabilities", {}).get("extensions") or {}).get(TASKS_EXT), {})
    listed = {t["name"]: t for t in result(rpc(c, "tools/list"))["tools"]}
    check(T + "tools/list has the Celery tools, schema from the function",
          (sorted(listed["build_report"]["inputSchema"]["properties"]),
           listed["build_report"].get("description")),
          (["account", "fmt"], "Build a report for an account."))

    print(f"{T}call table: declared -> one job enqueued, a handle")
    n = len(PUBLISHED)
    h = call(c, "build_report", {"account": 42, "fmt": "csv"})
    check(T + "a task handle", (h.get("resultType"), h.get("status")), ("task", "working"))
    check(T + "statusMessage 'queued' (start does not look the job up)",
          h.get("statusMessage"), "queued")
    tid = h["taskId"]
    pub = published_since(n)
    check(T + "exactly one job published, with the client's JSON arguments",
          pub, [(build_report.name, job_id(tid), {"account": 42, "fmt": "csv"})])
    check(T + "ttlMs is max_age", h.get("ttlMs"), 86400 * 1000)
    check(T + "CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    check(T + "the ID fits the Mcp-Name header",
          (len(tid) <= 2048, " " not in tid, tid.isascii()), (True, True, True))
    check(T + "the job ID is Celery's (a UUID)", len(job_id(tid)), 36)

    print(f"{T}state table, with a real worker")
    g = wait_for(c, tid, finished)
    check(T + "SUCCESS: completed", g.get("status"), "completed")
    value = app.AsyncResult(job_id(tid)).result
    check(T + "  result is core.tool_result(tool, value)",
          g.get("result"), app_.tool_result("build_report", value))
    inline = call(c, "build_report", {"account": 42, "fmt": "csv"}, declare=False)
    check(T + "  and equals the inline call's result", strip(g["result"]), strip(inline))
    done_at = app.AsyncResult(job_id(tid)).date_done
    check(T + "  lastUpdatedAt is date_done",
          g.get("lastUpdatedAt"), done_at.astimezone(datetime.UTC)
          .isoformat(timespec="milliseconds").replace("+00:00", "Z"))
    check(T + "  createdAt is the handle's", g.get("createdAt"), h.get("createdAt"))
    check(T + "  no statusMessage left over", "statusMessage" in g, False)
    check(T + "GetTaskResult (completed) fits the schema", valid("GetTaskResult", g), [])

    GATE = threading.Event()
    hh = call(c, "hold", {"x": 1})
    check(T + "the held job reaches STARTED", wait_state(job_id(hh["taskId"]), "STARTED"),
          "STARTED")
    g = result(get(c, hh["taskId"]))
    check(T + "STARTED: working, 'running'", (g.get("status"), g.get("statusMessage")),
          ("working", "running"))
    check(T + "GetTaskResult (working) fits the schema", valid("GetTaskResult", g), [])
    hq = call(c, "build_report", {"account": 7})
    g = result(get(c, hq["taskId"]))
    check(T + "PENDING (behind the held job): working, 'queued'",
          (app.AsyncResult(job_id(hq["taskId"])).state, g.get("status"), g.get("statusMessage")),
          ("PENDING", "working", "queued"))
    GATE.set()
    check(T + "the held job then completes",
          wait_for(c, hh["taskId"], finished)["result"]["structuredContent"], {"x": 1})
    check(T + "  and the one behind it", wait_for(c, hq["taskId"], finished).get("status"),
          "completed")

    hb = call(c, "explode", {"x": 3})
    g = wait_for(c, hb["taskId"], finished)
    check(T + "FAILURE: completed with isError, the class name only",
          (g.get("status"), g["result"].get("isError"), g["result"]["content"]),
          ("completed", True, [{"type": "text", "text": "explode failed: ValueError"}]))
    check(T + "  the result is core.tool_error's", g["result"],
          app_.tool_error("explode failed: ValueError"))

    # States a worker will not produce on cue, written to the backend over a
    # job that stays PENDING on a queue no worker reads.
    print(f"{T}state table, the rest written to the backend directly")
    hp = call(c, "parked", {"x": 1})
    pj = job_id(hp["taskId"])
    rows = [
        ("PENDING", None, ("working", "queued")),
        ("RECEIVED", None, ("working", "queued")),
        ("RETRY", ValueError(SECRET), ("working", "retrying")),
        ("PROGRESS", None, ("working", "PROGRESS")),
    ]
    for state, val, want in rows:
        if state != "PENDING":
            app.backend.store_result(pj, val, state)
        g = result(get(c, hp["taskId"]))
        check(T + f"{state}: {want}", (g.get("status"), g.get("statusMessage")), want)
    app.backend.store_result(pj, {"x": 99}, "SUCCESS")
    g = result(get(c, hp["taskId"]))
    check(T + "SUCCESS written directly: completed with that value",
          (g.get("status"), g["result"]["structuredContent"]), ("completed", {"x": 99}))
    hp2 = call(c, "parked", {"x": 2})
    app.backend.store_result(job_id(hp2["taskId"]), None, "FAILURE")
    g = result(get(c, hp2["taskId"]))
    check(T + "FAILURE holding no exception: '<tool> failed'", g["result"]["content"],
          [{"type": "text", "text": "parked failed"}])
    hp3 = call(c, "parked", {"x": 3})
    app.backend.store_result(job_id(hp3["taskId"]),
                             {"exc_type": "Boom", "exc_message": [SECRET],
                              "exc_module": "not.a.module"}, "FAILURE")
    g = result(get(c, hp3["taskId"]))
    check(T + "FAILURE of a class the web process cannot import: its name",
          g["result"]["content"], [{"type": "text", "text": "parked failed: Boom"}])
    hp4 = call(c, "parked", {"x": 4})
    app.backend.store_result(job_id(hp4["taskId"]), None, "REVOKED")
    g = result(get(c, hp4["taskId"]))
    check(T + "REVOKED: cancelled, 'Cancelled'", (g.get("status"), g.get("statusMessage")),
          ("cancelled", "Cancelled"))
    check(T + "GetTaskResult (cancelled) fits the schema", valid("GetTaskResult", g), [])
    ghost = TOKENS.issue({"j": "0" * 36, "o": None, "t": "build_report"}, time.time())
    g = result(get(c, ghost))
    check(T + "a job Celery never heard of (validly signed): working, 'queued', never not found",
          (g or {}).get("status"), "working")

    print(f"{T}call table: undeclared, required, no backend, ignore_result")
    n = len(PUBLISHED)
    r = call(c, "build_report", {"account": 5, "fmt": "csv"}, declare=False)
    check(T + "not declared: runs inline in the web process",
          (r.get("resultType"), r["structuredContent"]),
          ("complete", {"account": 5, "fmt": "csv", "pid": os.getpid()}))
    check(T + "  nothing published", published_since(n), [])
    check(T + "required, not declared: -32021",
          error(rpc(c, "tools/call", {"name": "must", "arguments": {"x": 1}}, declare=False))[:2],
          (400, -32021))
    check(T + "required, declared: a task", call(c, "must", {"x": 1}).get("resultType"), "task")
    n = len(PUBLISHED)
    r = call(c, "nob", {"x": 2})
    check(T + "an app with no result backend, declared: inline",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"x": 2, "ran": "here"}))
    r = call(c, "fire", {"x": 3})
    check(T + "ignore_result, declared: inline",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"x": 3, "ran": "here"}))
    check(T + "  nothing published for either", published_since(n), [])
    r = call(c, "explode", {"x": 1}, declare=False)
    # Inline, the tool is an ordinary micromcp tool: the exception's text is
    # the isError result, as for every inline call (design 5.3). The class-only
    # rule is for failures read back from Celery. Left out of the leak scan.
    BODIES.pop()
    check(T + "inline failure: isError with the exception text, as for any inline tool",
          (r.get("isError"), r["content"][0]["text"].startswith(SECRET)), (True, True))

    print(f"{T}arguments are the client's JSON values, in both modes")
    n = len(PUBLISHED)
    hw = call(c, "when", {"day": "2026-03-04"})
    check(T + "published as the string", published_since(n)[0][2], {"day": "2026-03-04"})
    check(T + "the worker's function got a str",
          wait_for(c, hw["taskId"], finished)["result"]["content"][0]["text"], "str")
    check(T + "inline it gets a str too",
          call(c, "when", {"day": "2026-03-04"}, declare=False)["content"][0]["text"], "str")
    n = len(PUBLISHED)
    r = call(c, "when", {"day": "not a date"})
    check(T + "bad arguments: inline isError, nothing published",
          (r.get("resultType"), r.get("isError"), published_since(n)), ("complete", True, []))

    print(f"{T}tasks/cancel revokes")
    # The job waits on a queue no worker reads yet. Celery delivers a revoke
    # asynchronously, and a job a worker has already handed to its pool can
    # no longer be stopped by one, so the test makes the order certain: the
    # worker learns of the revoke first, and only then joins the queue.
    del LATER_RAN[:]
    hc = call(c, "later", {"x": 9})
    REVOKES[:] = []
    reply = rpc(c, "tasks/cancel", {"taskId": hc["taskId"]})
    check(T + "cancel: 200 with an empty result", (reply[0], "error" in reply[1]), (200, False))
    check(T + "  revoke(job ID, terminate=False) was sent", REVOKES,
          [(job_id(hc["taskId"]), {"terminate": False})])
    # A worker that handles the revoke marks a job it has not started as
    # REVOKED at once (Celery 5.7; older ones only when the job arrives), so
    # right after the cancel either reading is right.
    g = result(get(c, hc["taskId"]))
    check(T + "  working or already cancelled right after",
          g.get("status") in ("working", "cancelled"), True)
    end = time.monotonic() + 10.0
    while job_id(hc["taskId"]) not in _celery_worker_state.revoked and time.monotonic() < end:
        time.sleep(0.02)
    check(T + "  the worker received the revoke",
          job_id(hc["taskId"]) in _celery_worker_state.revoked, True)
    app.control.add_consumer("later", reply=True)
    try:
        g = wait_for(c, hc["taskId"], finished)
    finally:
        app.control.cancel_consumer("later", reply=True)
    check(T + "once the worker meets it: REVOKED, cancelled",
          (app.AsyncResult(job_id(hc["taskId"])).state, g.get("status")), ("REVOKED", "cancelled"))
    check(T + "  and the job never ran", LATER_RAN, [])
    REVOKES[:] = []
    rpc(c, "tasks/cancel", {"taskId": hc["taskId"]})
    check(T + "cancel of a finished task sends no revoke", REVOKES, [])
    check(T + "update: acknowledged",
          rpc(c, "tasks/update", {"taskId": hq["taskId"], "inputResponses": {}})[0], 200)
    check(T + "cancel of a forged ID: not found",
          error(rpc(c, "tasks/cancel", {"taskId": "x" * 43})), NOT_FOUND)
    mt, jt = MCP("term", "1"), CeleryTasks(secret=SECRET_KEY, terminate=True)
    jt.tool(mt)(parked)
    ct = make(srv(mt))
    ht = call(ct, "parked", {"x": 5})
    REVOKES[:] = []
    rpc(ct, "tasks/cancel", {"taskId": ht["taskId"]})
    check(T + "terminate=True: revoke(job ID, terminate=True)", REVOKES,
          [(job_id(ht["taskId"]), {"terminate": True})])

    print(f"{T}the signed task ID")
    check(T + "readable by its holder with the secret: job, owner, tool",
          sorted(payload(tid)), ["j", "o", "t"])
    i = len(tid) // 2
    tampered = tid[:i] + ("A" if tid[i] != "A" else "B") + tid[i + 1:]
    check(T + "tampered: not found", error(get(c, tampered)), NOT_FOUND)
    check(T + "garbage: not found", error(get(c, "x" * 43)), NOT_FOUND)
    other = TaskTokens("another-secret-long-enough-for-hmac-use").issue(payload(tid), time.time())
    check(T + "signed with another secret: not found", error(get(c, other)), NOT_FOUND)
    salted = TaskTokens(SECRET_KEY, salt="another.salt").issue(payload(tid), time.time())
    check(T + "signed under another salt: not found", error(get(c, salted)), NOT_FOUND)
    ghost = TOKENS.issue({"j": job_id(tid), "o": None, "t": "ghost"}, time.time())
    check(T + "validly signed, a tool this CeleryTasks does not hold: not found",
          error(get(c, ghost)), NOT_FOUND)
    m6, j6 = MCP("narrow", "1"), CeleryTasks(secret=SECRET_KEY)
    j6.tool(m6)(build_report)
    c6 = make(srv(m6))
    check(T + "same secret, a token for a tool that server does not hold: not found",
          error(get(c6, hb["taskId"])), NOT_FOUND)
    check(T + "  while a build_report token from the first server reads there (shared backend)",
          result(get(c6, tid)).get("status"), "completed")

    print(f"{T}expiry")
    m4, short = MCP("short", "1"), CeleryTasks(secret=SECRET_KEY, max_age=0.5)
    short.tool(m4)(parked)
    c4 = make(srv(m4))
    he = call(c4, "parked", {"x": 1})
    check(T + "ttlMs is the short max_age", he.get("ttlMs"), 500)
    time.sleep(0.8)
    check(T + "past max_age: not found", error(get(c4, he["taskId"])), NOT_FOUND)

    print(f"{T}owner binding (authenticate=)")

    def authenticate(headers):
        tok = headers.get("authorization", "").removeprefix("Bearer ")
        return {"alice": {"sub": "alice"}, "bob": {"sub": "bob"}}.get(tok)
    m5, j5 = MCP("owned", "1"), CeleryTasks(secret=SECRET_KEY)
    j5.tool(m5)(parked)
    j5.tool(m5)(whoami)
    c5 = make(srv(m5, authenticate=authenticate))
    ho = call(c5, "parked", {"x": 1}, token="alice")
    check(T + "the token carries alice's key", "alice" in (payload(ho["taskId"])["o"] or ""),
          True)
    check(T + "alice reads it", result(get(c5, ho["taskId"], token="alice")).get("taskId"),
          ho["taskId"])
    theirs = get(c5, ho["taskId"], token="bob")
    check(T + "bob: Task not found", error(theirs), NOT_FOUND)
    check(T + "  indistinguishable from a forged ID", theirs[1]["error"],
          get(c5, "x" * 43, token="bob")[1]["error"])
    check(T + "anonymous: not found", error(get(c5, ho["taskId"])), NOT_FOUND)
    REVOKES[:] = []
    check(T + "bob cannot cancel it",
          error(rpc(c5, "tasks/cancel", {"taskId": ho["taskId"]}, token="bob")), NOT_FOUND)
    check(T + "  and no revoke was sent", REVOKES, [])
    n = len(PUBLISHED)
    hp = call(c5, "whoami", {"n": 2}, token="alice")
    check(T + "a Principal parameter is published as is", published_since(n)[0][2],
          {"n": 2, "p": {"sub": "alice"}})
    check(T + "  and comes back from the worker",
          wait_for(c5, hp["taskId"], finished, token="alice")["result"]["structuredContent"],
          {"p": {"sub": "alice"}, "n": 2})

    print(f"{T}a backend that cannot be read: still working, not gone")
    hd = call(c, "parked", {"x": 8})
    DOWN = True
    try:
        st, body = get(c, hd["taskId"])
        g = body.get("result", {})
        check(T + "tasks/get during an outage: 200, working, 'status unavailable'",
              (st, g.get("status"), g.get("statusMessage")),
              (200, "working", "status unavailable"))
        check(T + "  a valid GetTaskResult", valid("GetTaskResult", g), [])
        check(T + "  createdAt and ttlMs are the task's own", (g.get("createdAt"), g.get("ttlMs")),
              (hd["createdAt"], hd["ttlMs"]))
        check(T + "  the outage detail is not in the response",
              "SECRET-OUTAGE-DETAIL" in json.dumps(body), False)
        check(T + "  a tampered ID is still not found",
              error(get(c, hd["taskId"][:-2] + ("AA" if not hd["taskId"].endswith("AA")
                                                 else "BB"))), NOT_FOUND)
    finally:
        DOWN = False
    app.backend.store_result(job_id(hd["taskId"]), {"x": 8}, "SUCCESS")
    check(T + "once the backend is back the same ID completes",
          result(get(c, hd["taskId"])).get("status"), "completed")

    print(f"{T}nothing the server knows about a failure leaks")
    leaked = [b for b in BODIES if SECRET in b or "Traceback" in b or "account 3" in b]
    check(T + f"no traceback or exception message in {len(BODIES)} responses", leaked, [])
    check(T + "(the backend does hold the message: the check can see one)",
          SECRET in str(app.AsyncResult(job_id(hb["taskId"])).result), True)


# One worker for both transports: a thread pool of one, so a held job keeps
# the next one queued, and the consumer stays free to take a revoke meanwhile.
# The worker logs each failed job with its traceback; explode() is meant to fail.
logging.getLogger("celery.app.trace").disabled = True
with start_worker(app, perform_ping_check=False, loglevel="ERROR", pool="threads",
                  concurrency=1, shutdown_timeout=10):
    suite("WSGI", WsgiClient)
    suite("ASGI", AsgiClient)
    GATE.set()

logging.getLogger("micromcp").handlers.clear()
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
