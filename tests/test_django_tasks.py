"""`DjangoTasks` (docs/design/tasks.md, 12.3) end to end, in one process: Django
Tasks as the runner for task tools, rebuilt on `QueueRunner` (13.4). A queue
backend defined here keeps results where every thread can read them, and
`work()` plays the worker. Covers both tables of 12.3, the signed task ID (a
`TaskTokens` token, 13.2), `secret=` and SECRET_KEY_FALLBACKS, owner binding,
the inline fallbacks, refusals at registration, and that no traceback or
exception message ever reaches a client. Skips without Django 6.0+ (no `django.tasks` before it)."""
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
import traceback

try:
    import django
except ImportError:
    print("  SKIP  django is not installed")
    sys.exit(0)
if django.VERSION < (6, 0):
    print(f"  SKIP  django {django.get_version()} has no django.tasks (6.0+)")
    sys.exit(0)

from django.conf import settings
from django.tasks.backends.dummy import DummyBackend
from django.tasks.exceptions import TaskResultDoesNotExist
from django.utils import timezone

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer, Context,
                      DjangoTasks, Principal, QueueRunner, Server, TaskRunner, TaskTokens,
                      django_view)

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


print("importing micromcp does not import Django")
proc = subprocess.run([sys.executable, "-c", "import micromcp, sys; "
                       "print(micromcp.DjangoTasks.__name__, 'django' in sys.modules)"],
                      capture_output=True, text=True, cwd=pathlib.Path(__file__).parent,
                      env={**os.environ})
check("a fresh interpreter: DjangoTasks there, django not imported", proc.stdout.strip(),
      "DjangoTasks False")


# ── a queue backend: results shared across threads, as a database queue's are ─
class QueueBackend(DummyBackend):
    """DummyBackend keeps results per instance, and Django makes one instance
    per thread; a real queue (a database table) is shared. So is this one."""
    supports_get_result = True
    STORE: dict = {}
    LOCK = threading.Lock()

    def _store_result(self, result):
        object.__setattr__(result, "enqueued_at", timezone.now())
        with self.LOCK:
            self.STORE[result.id] = result

    DOWN = False        # set True to make reads fail, as a database outage would

    def get_result(self, result_id):
        if self.DOWN:
            raise ConnectionError("SECRET-OUTAGE-DETAIL database is down")
        with self.LOCK:
            try:
                return self.STORE[result_id]
            except KeyError:
                raise TaskResultDoesNotExist(result_id) from None


def work(rid, *, start_only=False):
    """Play the worker for one queued result, as ImmediateBackend._execute_task does."""
    from django.tasks.base import TaskError, TaskResultStatus
    res = QueueBackend.STORE[rid]
    object.__setattr__(res, "status", TaskResultStatus.RUNNING)
    object.__setattr__(res, "started_at", timezone.now())
    if start_only:
        return res
    time.sleep(0.01)                      # so finished_at differs from started_at
    try:
        value = res.task.call(*res.args, **res.kwargs)
    except Exception as e:
        object.__setattr__(res, "finished_at", timezone.now())
        res.errors.append(TaskError(
            exception_class_path=f"{type(e).__module__}.{type(e).__qualname__}",
            traceback="".join(traceback.format_exception(e))))
        object.__setattr__(res, "status", TaskResultStatus.FAILED)
    else:
        object.__setattr__(res, "_return_value", value)
        object.__setattr__(res, "finished_at", timezone.now())
        object.__setattr__(res, "status", TaskResultStatus.SUCCESSFUL)
    return res


KEY = "test-secret-key-for-django-tasks"
# What DjangoTasks() signs with by default: SECRET_KEY under the default salt.
TOKENS = TaskTokens(KEY, salt="micromcp.tasks")
settings.configure(
    DEBUG=False, SECRET_KEY=KEY, ALLOWED_HOSTS=["*"],
    USE_TZ=True, ROOT_URLCONF=__name__, MIDDLEWARE=[], INSTALLED_APPS=[],
    TASKS={"default": {"BACKEND": "__main__.QueueBackend"},
           "immediate": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}})
django.setup()

import django.db  # noqa: E402
from django.tasks import Task, task  # noqa: E402
from django.tasks.base import TaskResultStatus  # noqa: E402

# Count close_old_connections() calls, and on which threads (DjangoTasks
# imports it from django.db at call time, so this wrapper is what it gets).
CLOSES: list = []
_real_close = django.db.close_old_connections


def counting_close(**kw):
    CLOSES.append(threading.current_thread().name)
    return _real_close(**kw)


django.db.close_old_connections = counting_close


# ── the tasks (module level, as Django requires) ─────────────────────────────
SECRET = "s3cr3t-detail-only-the-server-knows"


@task
def build_report(account: int, fmt: str = "pdf") -> dict:
    """Build a report for an account."""
    return {"account": account, "fmt": fmt, "pid": os.getpid()}


@task
def explode(x: int) -> dict:
    """Always fails, with a message that must stay on the server."""
    raise ValueError(f"{SECRET}: account {x}")


@task
def when(day: datetime.date) -> str:
    """Reports the type it received."""
    return type(day).__name__


@task
def must(x: int) -> dict:
    """Only as a task."""
    return {"x": x}


@task
def whoami(p: Principal, n: int = 0) -> dict:
    """Echoes the principal it was given."""
    return {"p": p, "n": n}


@task(backend="immediate")
def instant(x: int) -> dict:
    """On Django's immediate backend, which cannot report results."""
    return {"x": x, "ran": "here"}


@task(takes_context=True)
def needs_context(context, x: int) -> int:
    return x


def plain_function(x: int) -> int:
    return x


@task
def wants_ctx(x: int, ctx: Context) -> int:
    return x


@task
def build_report_2(account: int) -> dict:
    return {}


# ── settings, and registration ───────────────────────────────────────────────
print("DjangoTasks() options are checked")
for bad in (0, -1, float("inf"), float("nan"), True, "60", None):
    check(f"max_age={bad!r} refused", raises(lambda b=bad: DjangoTasks(max_age=b), ValueError),
          "ValueError")
for bad in ("", 3, None, b"salt"):
    check(f"salt={bad!r} refused", raises(lambda b=bad: DjangoTasks(salt=b), ValueError),
          "ValueError")
check("defaults", (DjangoTasks().max_age, DjangoTasks().salt), (86400.0, "micromcp.tasks"))
check("a DjangoTasks is a TaskRunner", isinstance(DjangoTasks(), TaskRunner), True)
check("  and a QueueRunner (13.4)", isinstance(DjangoTasks(), QueueRunner), True)
for bad in ("short", b"", [], ["x" * 32, "short"], 1234567890123456789, "x" * 31):
    check(f"secret={bad!r} refused", raises(lambda b=bad: DjangoTasks(secret=b), ValueError),
          "ValueError")
check("secret= of 32 bytes, or a list of them, is fine",
      [type(DjangoTasks(secret=s)).__name__ for s in ("x" * 32, b"y" * 32, ["x" * 32, "y" * 40])],
      ["DjangoTasks"] * 3)


def build(jobs=None):
    mcp, jobs = MCP("reports", "1"), jobs or DjangoTasks()
    for t in (build_report, explode, when, whoami, instant):
        check(f"jobs.tool(mcp) returns the Task itself ({t.name})", jobs.tool(mcp)(t) is t, True)
    jobs.tool(mcp, required=True)(must)
    return mcp, jobs


print("registration")
mcp, jobs = build()
e = mcp.tools["build_report"]
check("registered with task=True and runner=jobs", (e["_task"], e["_runner"] is jobs), (True, True))
check("name, schema, and description from the function",
      (sorted(e["inputSchema"]["properties"]), e["inputSchema"].get("required"),
       e["description"]), (["account", "fmt"], ["account"], "Build a report for an account."))
check("required=True registers task='required'", mcp.tools["must"]["_task"], "required")
check("the Principal parameter is not in the schema",
      sorted(mcp.tools["whoami"]["inputSchema"]["properties"]), ["n"])
m2 = MCP("r2", "1")
j2 = DjangoTasks()
check("takes_context=True refused", raises(lambda: j2.tool(m2)(needs_context), ValueError),
      "ValueError")
check("a plain function refused", raises(lambda: j2.tool(m2)(plain_function), TypeError),
      "TypeError")
check("task= refused (DjangoTasks sets it)",
      raises(lambda: j2.tool(m2, task=False), TypeError), "TypeError")
check("runner= refused (DjangoTasks sets it)",
      raises(lambda: j2.tool(m2, runner=None), TypeError), "TypeError")
check("required must be a bool", raises(lambda: j2.tool(m2, required="yes"), TypeError),
      "TypeError")
check("a Context parameter refused (by mcp.tool)",
      raises(lambda: j2.tool(m2)(wants_ctx), ValueError), "ValueError")
j2.tool(m2, name="report")(build_report)
check("another task under the same name refused, even with replace=True",
      raises(lambda: j2.tool(m2, name="report", replace=True)(build_report_2), ValueError),
      "ValueError")
check("  the first registration stands", m2.tools["report"]["_fn"] is build_report.func, True)
check("the same task again with replace=True is fine",
      j2.tool(m2, name="report", replace=True)(build_report) is build_report, True)
check("one DjangoTasks serves one MCP",
      raises(lambda: j2.tool(MCP("r3", "1"))(build_report), ValueError), "ValueError")
r = build_report.enqueue(account=7)
check("build_report.enqueue() still works directly",
      (r.status, QueueBackend.STORE[r.id].kwargs), (TaskResultStatus.READY, {"account": 7}))
check("  and the registered Task is still a Task", isinstance(build_report, Task), True)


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


def result_id(tid):
    return TOKENS.read(tid, time.time())[0]["j"]


def payload(tid):
    got = TOKENS.read(tid, time.time())
    return None if got is None else got[0]


try:
    from jsonschema import Draft202012Validator
    SCHEMA = json.loads((pathlib.Path(__file__).parent / "schemas" / "tasks-v2.schema.json")
                        .read_text())
except ImportError:                       # pragma: no cover - the test group has it
    Draft202012Validator = SCHEMA = None


def valid(shape, res):
    if SCHEMA is None:
        return []
    v = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{shape}"})
    return sorted(e.message for e in v.iter_errors(res))


NOT_FOUND = (400, -32602, "Task not found")


def iso(dt):
    return dt.astimezone(datetime.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ── the bulk, once per transport ─────────────────────────────────────────────
def suite(kind, make):
    T = f"[{kind}] "
    mcp, jobs = build()
    app = (Server if kind == "WSGI" else ASGIServer)(mcp, task_poll=1.0)
    c = make(app)

    print(f"{T}table 1: the client declared the extension -> enqueued, a handle")
    n, CLOSES[:] = len(QueueBackend.STORE), []
    h = call(c, "build_report", {"account": 42})
    check(T + "a task handle", (h.get("resultType"), h.get("status")), ("task", "working"))
    check(T + "one result enqueued", len(QueueBackend.STORE), n + 1)
    tid = h["taskId"]
    res = QueueBackend.STORE[result_id(tid)]
    check(T + "enqueued with the client's arguments", (res.args, res.kwargs),
          ([], {"account": 42}))
    check(T + "statusMessage 'queued'", h.get("statusMessage"), "queued")
    check(T + "ttlMs is max_age for the task's whole life", h.get("ttlMs"), 86400 * 1000)
    check(T + "CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    check(T + "start: close_old_connections() before and after, on a pool thread",
          (len(CLOSES), all(t.startswith("micromcp-worker") for t in CLOSES)), (2, True))
    check(T + "the ID fits the Mcp-Name header", (len(tid) <= 2048, " " not in tid), (True, True))

    print(f"{T}table 2: TaskResult -> MCP task")
    CLOSES[:] = []
    g = result(get(c, tid))
    check(T + "READY: working, 'queued'", (g.get("status"), g.get("statusMessage")),
          ("working", "queued"))
    check(T + "get: close_old_connections() before and after", len(CLOSES), 2)
    check(T + "lastUpdatedAt is enqueued_at", g["lastUpdatedAt"], iso(res.enqueued_at))
    check(T + "createdAt stays the token's", g["createdAt"], h["createdAt"])
    work(res.id, start_only=True)
    g = result(get(c, tid))
    check(T + "RUNNING: working, 'running'", (g.get("status"), g.get("statusMessage")),
          ("working", "running"))
    check(T + "lastUpdatedAt is started_at", g["lastUpdatedAt"], iso(res.started_at))
    check(T + "GetTaskResult (working) fits the schema", valid("GetTaskResult", g), [])
    work(res.id)
    g = result(get(c, tid))
    check(T + "SUCCESSFUL: completed", g.get("status"), "completed")
    check(T + "  result is core.tool_result(tool, return_value)",
          g.get("result"), app.tool_result("build_report", res.return_value))
    check(T + "  structuredContent from the worker",
          g["result"]["structuredContent"]["account"], 42)
    check(T + "  lastUpdatedAt is finished_at", g["lastUpdatedAt"], iso(res.finished_at))
    check(T + "  ttlMs still max_age", g["ttlMs"], 86400 * 1000)
    check(T + "  no statusMessage left over", "statusMessage" in g, False)
    check(T + "GetTaskResult (completed) fits the schema", valid("GetTaskResult", g), [])
    hb = call(c, "explode", {"x": 3})
    work(result_id(hb["taskId"]))
    g = result(get(c, hb["taskId"]))
    check(T + "FAILED: completed with isError, the class name only",
          (g.get("status"), g["result"].get("isError"), g["result"]["content"]),
          ("completed", True, [{"type": "text", "text": "explode failed: ValueError"}]))
    check(T + "  the result is core.tool_error's", g["result"],
          app.tool_error("explode failed: ValueError"))
    CLOSES[:] = []
    for label, forged in (
            ("a result that does not exist", {"j": "0" * 32, "o": None, "t": "build_report"}),
            ("a result of another task", {"j": result_id(hb["taskId"]), "o": None,
                                          "t": "build_report"}),
            ("a tool this DjangoTasks does not hold", {"j": res.id, "o": None, "t": "ghost"}),
            ("a payload of the wrong shape", {"j": 5, "o": None, "t": "build_report"}),
            ("a payload with an extra key", {"j": res.id, "o": None, "t": "build_report",
                                             "c": 1.0}),
            ("a payload missing a key", {"j": res.id, "t": "build_report"})):
        tok = TOKENS.issue(forged, time.time())
        check(T + f"validly signed, {label}: not found", error(get(c, tok)), NOT_FOUND)
    check(T + "  (control: the same token with the real result reads)",
          result(get(c, TOKENS.issue({"j": res.id, "o": None, "t": "build_report"},
                                     time.time()))).get("status"), "completed")

    print(f"{T}the signed task ID")
    check(T + "readable by its holder: result ID, owner, tool (j, o, t)",
          sorted(payload(tid)), ["j", "o", "t"])
    check(T + "  j is the enqueued result's ID", payload(tid)["j"], res.id)
    check(T + "  issued at the handle's createdAt",
          iso(datetime.datetime.fromtimestamp(TOKENS.read(tid, time.time())[1], datetime.UTC)),
          h["createdAt"])
    i = len(tid) // 2
    tampered = tid[:i] + ("A" if tid[i] != "A" else "B") + tid[i + 1:]
    CLOSES[:] = []
    check(T + "tampered: not found", error(get(c, tampered)), NOT_FOUND)
    check(T + "  without touching the database", CLOSES, [])
    check(T + "garbage: not found", error(get(c, "x" * 43)), NOT_FOUND)
    other_salt = TaskTokens(KEY, salt="another.salt").issue(
        {"j": res.id, "o": None, "t": "build_report"}, time.time())
    check(T + "signed with another salt: not found", error(get(c, other_salt)), NOT_FOUND)
    m3, j3 = MCP("salted", "1"), DjangoTasks(salt="another.salt")
    j3.tool(m3)(build_report)
    c3 = make((Server if kind == "WSGI" else ASGIServer)(m3))
    check(T + "a token from a server with another salt: not found there",
          error(get(c3, tid)), NOT_FOUND)
    check(T + "  while that server reads its own", result(get(c3, call(c3, "build_report",
                                                                     {"account": 1})["taskId"]))
          .get("status"), "working")
    m6, j6 = MCP("narrow", "1"), DjangoTasks()     # same salt; holds build_report only
    j6.tool(m6)(build_report)
    c6 = make((Server if kind == "WSGI" else ASGIServer)(m6))
    check(T + "same salt, a token for a tool that server does not hold (explode): not found",
          error(get(c6, hb["taskId"])), NOT_FOUND)
    check(T + "  while a build_report token from the first server reads there (shared queue)",
          result(get(c6, tid)).get("status"), "completed")

    print(f"{T}table 1: no extension, required, and a backend that cannot report results")
    n = len(QueueBackend.STORE)
    r = call(c, "build_report", {"account": 5, "fmt": "csv"}, declare=False)
    check(T + "not declared: runs inline in the web process",
          (r.get("resultType"), r["structuredContent"]),
          ("complete", {"account": 5, "fmt": "csv", "pid": os.getpid()}))
    check(T + "  nothing enqueued", len(QueueBackend.STORE), n)
    check(T + "required, not declared: -32021",
          error(rpc(c, "tools/call", {"name": "must", "arguments": {"x": 1}}, declare=False))[:2],
          (400, -32021))
    check(T + "required, declared: a task", call(c, "must", {"x": 1}).get("resultType"), "task")
    n = len(QueueBackend.STORE)
    r = call(c, "instant", {"x": 2})
    check(T + "immediate backend, declared: inline, nothing enqueued",
          (r.get("resultType"), r.get("structuredContent"), len(QueueBackend.STORE)),
          ("complete", {"x": 2, "ran": "here"}, n))
    r = call(c, "explode", {"x": 1}, declare=False)
    # Inline, the tool is an ordinary micromcp tool: an exception's text is the
    # isError result, as for every inline call (design 5.3). The class-only
    # rule is for failures read back from Django. Left out of the leak scan.
    BODIES.pop()
    check(T + "inline failure: isError with the exception text, as for any inline tool",
          (r.get("isError"), r["content"][0]["text"].startswith(SECRET)), (True, True))

    print(f"{T}arguments are the client's JSON values, in both modes")
    hw = call(c, "when", {"day": "2026-03-04"})
    check(T + "enqueued as the string", QueueBackend.STORE[result_id(hw["taskId"])].kwargs,
          {"day": "2026-03-04"})
    work(result_id(hw["taskId"]))
    check(T + "the worker's function got a str",
          result(get(c, hw["taskId"]))["result"]["content"][0]["text"], "str")
    check(T + "inline it gets a str too",
          call(c, "when", {"day": "2026-03-04"}, declare=False)["content"][0]["text"], "str")
    r = call(c, "when", {"day": "not a date"})
    check(T + "bad arguments: inline isError, nothing enqueued",
          (r.get("resultType"), r.get("isError")), ("complete", True))

    print(f"{T}tasks/cancel and tasks/update are acknowledged; the work goes on")
    hc = call(c, "build_report", {"account": 9})
    reply = rpc(c, "tasks/cancel", {"taskId": hc["taskId"]})
    check(T + "cancel: 200 with an empty result", (reply[0], "error" in reply[1]), (200, False))
    check(T + "  the task is still queued", result(get(c, hc["taskId"])).get("status"), "working")
    check(T + "update: acknowledged",
          rpc(c, "tasks/update", {"taskId": hc["taskId"], "inputResponses": {}})[0], 200)
    check(T + "cancel of a forged ID: not found",
          error(rpc(c, "tasks/cancel", {"taskId": "x" * 43})), NOT_FOUND)

    print(f"{T}expiry")
    m4, short = MCP("short", "1"), DjangoTasks(max_age=0.5)
    short.tool(m4)(build_report)
    app4 = (Server if kind == "WSGI" else ASGIServer)(m4)
    c4 = make(app4)
    he = call(c4, "build_report", {"account": 1})
    check(T + "ttlMs is the short max_age", he.get("ttlMs"), 500)
    created = TOKENS.read(he["taskId"], time.time())[1]
    # TaskTokens takes the clock as given (13.2), so the boundary is exact.
    check(T + "the runner reads it just before max_age",
          getattr(short.get(app4, he["taskId"], created + 0.499), "status", None), "working")
    check(T + "  and not at max_age (the clock passed in decides)",
          short.get(app4, he["taskId"], created + 0.5), None)
    time.sleep(0.6)
    check(T + "past max_age: not found", error(get(c4, he["taskId"])), NOT_FOUND)

    print(f"{T}owner binding (authenticate=)")

    def authenticate(headers):
        tok = headers.get("authorization", "").removeprefix("Bearer ")
        return {"alice": {"sub": "alice"}, "bob": {"sub": "bob"}}.get(tok)
    m5, j5 = MCP("owned", "1"), DjangoTasks()
    j5.tool(m5)(build_report)
    j5.tool(m5)(whoami)
    c5 = make((Server if kind == "WSGI" else ASGIServer)(m5, authenticate=authenticate))
    ho = call(c5, "build_report", {"account": 1}, token="alice")
    check(T + "the token carries alice's key",
          payload(ho["taskId"])["o"], json.dumps([None, "alice"]))
    check(T + "alice reads it", result(get(c5, ho["taskId"], token="alice")).get("taskId"),
          ho["taskId"])
    theirs = get(c5, ho["taskId"], token="bob")
    check(T + "bob: Task not found", error(theirs), NOT_FOUND)
    check(T + "  indistinguishable from a forged ID", theirs[1]["error"],
          get(c5, "x" * 43, token="bob")[1]["error"])
    check(T + "anonymous: not found", error(get(c5, ho["taskId"])), NOT_FOUND)
    check(T + "bob cannot cancel it",
          error(rpc(c5, "tasks/cancel", {"taskId": ho["taskId"]}, token="bob")), NOT_FOUND)
    hp = call(c5, "whoami", {"n": 2}, token="alice")
    check(T + "a Principal parameter is enqueued as is",
          QueueBackend.STORE[result_id(hp["taskId"])].kwargs, {"n": 2, "p": {"sub": "alice"}})

    print(f"{T}nothing the server knows about a failure leaks")
    leaked = [b for b in BODIES if SECRET in b or "Traceback" in b or "account 3" in b]
    check(T + f"no traceback or exception message in {len(BODIES)} responses", leaked, [])
    check(T + "(the stored error does hold them: the check can see one)",
          any(SECRET in e.traceback for r in QueueBackend.STORE.values() for e in r.errors), True)


suite("WSGI", WsgiClient)
suite("ASGI", AsgiClient)

print("through django_view, on Django's own request handling")
from django.test import Client  # noqa: E402
from django.urls import path as route  # noqa: E402

dmcp, _djobs = build()
urlpatterns = [route("mcp", django_view(Server(dmcp)))]


def dj(method, params, **k):
    hdrs, raw = request(method, params, **k)
    extra = {"HTTP_" + key.upper().replace("-", "_"): v for key, v in hdrs.items()
             if key != "content-type"}
    resp = Client().post("/mcp", data=raw, content_type="application/json", **extra)
    BODIES.append(resp.content.decode())
    return resp.status_code, json.loads(resp.content)


h = dj("tools/call", {"name": "build_report", "arguments": {"account": 11}})[1]["result"]
check("a task handle through the Django view", h.get("resultType"), "task")
work(result_id(h["taskId"]))
g = dj("tasks/get", {"taskId": h["taskId"]})[1]["result"]
check("tasks/get through the view: completed", (g["status"], g["result"]["structuredContent"]
                                                ["account"]), ("completed", 11))

print("a backend that cannot be read: the task reads as still working, not as gone")
h = dj("tools/call", {"name": "build_report", "arguments": {"account": 12}})[1]["result"]
QueueBackend.DOWN = True
try:
    st, body = dj("tasks/get", {"taskId": h["taskId"]})
    g = body.get("result", {})
    check("tasks/get during an outage: 200, working, 'status unavailable'",
          (st, g.get("status"), g.get("statusMessage")), (200, "working", "status unavailable"))
    check("it is a valid GetTaskResult", valid("GetTaskResult", g), [])
    check("createdAt and ttlMs are the task's own", (g.get("createdAt"), g.get("ttlMs")),
          (h["createdAt"], h["ttlMs"]))
    check("the outage detail is not in the response", "SECRET-OUTAGE-DETAIL" in json.dumps(body),
          False)
    forged = h["taskId"][:-2] + ("AA" if not h["taskId"].endswith("AA") else "BB")
    check("a forged ID is still not found during the outage",
          dj("tasks/get", {"taskId": forged})[1].get("error", {}).get("message"),
          "Task not found")
finally:
    QueueBackend.DOWN = False
work(result_id(h["taskId"]))
g = dj("tasks/get", {"taskId": h["taskId"]})[1]["result"]
check("once the backend is back the same ID completes", (g["status"], g.get("statusMessage")),
      ("completed", None))

print("secret=: tokens signed with the given secret, not SECRET_KEY")
SECRET2 = "another-secret-given-explicitly-here"
sm, sj = MCP("explicit", "1"), DjangoTasks(secret=SECRET2)
sj.tool(sm)(build_report)
sc = WsgiClient(Server(sm))
ht = call(sc, "build_report", {"account": 21})["taskId"]
check("the ID reads under the given secret", sorted(TaskTokens(SECRET2).read(ht, time.time())[0]),
      ["j", "o", "t"])
check("  and not under SECRET_KEY", TOKENS.read(ht, time.time()), None)
check("that server reads its own", result(get(sc, ht)).get("status"), "working")
check("a SECRET_KEY-signed ID (the default server's) is not found there",
      error(get(sc, h["taskId"])), NOT_FOUND)
listed = DjangoTasks(secret=["the-new-secret-now-thirty-two-bytes", SECRET2])
lm = MCP("listed", "1")
listed.tool(lm)(build_report)
lc = WsgiClient(Server(lm))
check("secret=[new, old]: an ID signed with the old one still reads",
      result(get(lc, ht)).get("status"), "working")
hn = call(lc, "build_report", {"account": 22})["taskId"]
check("  a new one is signed with the first",
      (TaskTokens("the-new-secret-now-thirty-two-bytes").read(hn, time.time()) is not None,
       TaskTokens(SECRET2).read(hn, time.time())), (True, None))

print("secret=None: SECRET_KEY signs, SECRET_KEY_FALLBACKS verify, read on first use")
from django.test import override_settings  # noqa: E402

NEW_KEY = "a-rotated-secret-key-for-django-tasks"
lazy = DjangoTasks()             # made under the old key; reads settings only when used
zm = MCP("rotated", "1")
lazy.tool(zm)(build_report)
old_tid = TOKENS.issue({"j": result_id(h["taskId"]), "o": None, "t": "build_report"},
                       time.time())
with override_settings(SECRET_KEY=NEW_KEY, SECRET_KEY_FALLBACKS=[KEY]):
    zc = WsgiClient(Server(zm))
    g = result(get(zc, old_tid))
    check("a token signed under the old key (now a fallback) still reads",
          (g or {}).get("status"), "completed")
    hz = call(zc, "build_report", {"account": 23})["taskId"]
    check("a new token is signed with the current SECRET_KEY",
          TaskTokens(NEW_KEY).read(hz, time.time()) is not None, True)
    check("  and not with the old one", TOKENS.read(hz, time.time()), None)
    check("  and reads back", result(get(zc, hz)).get("status"), "working")
gone = DjangoTasks()
gm = MCP("no-fallback", "1")
gone.tool(gm)(build_report)
with override_settings(SECRET_KEY=NEW_KEY, SECRET_KEY_FALLBACKS=[]):
    gc = WsgiClient(Server(gm))
    check("without the fallback the old token is not found", error(get(gc, old_tid)),
          NOT_FOUND)

logging.getLogger("micromcp").handlers.clear()
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
