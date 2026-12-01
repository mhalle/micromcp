"""Black-box wire conformance for task tools that run as Django Tasks.

Written from docs/design/tasks.md section 12 (12.2 `TaskRunner`, 12.3
`DjangoTasks`), the earlier sections it builds on (3 to 6), the ext-tasks
v0.2.3 specification, and Django's own `django.tasks` source; not from the
implementation. Every MCP check talks to a server over its public transport
surface: the WSGI `Server` called with a WSGI environ, and the `ASGIServer`
called with ASGI scope/receive/send on a long-lived event loop. Result shapes
are validated against the vendored JSON Schema tests/schemas/tasks-v2.schema.json.

Django ships only an immediate and a dummy task backend, so this script
defines its own queue backend (`QueueBackend`, a `DummyBackend` whose results
live in one process-wide dict and can be read back from any thread) and a
helper that plays the worker in three separate steps: queued (as enqueued),
`work_start` (RUNNING), and `work_finish` (SUCCESSFUL or FAILED), mirroring
what `ImmediateBackend._execute_task` does. Each state is then observed over
the wire with `tasks/get`.

Each section runs on its own and, where it applies, against both transports;
an exception inside a section counts as one FAIL named after the section, and
the rest still run. If `DjangoTasks` cannot be imported from `micromcp`, that
is one FAIL and only the sections that do not need it run.

Skips (exit 0) when Django is missing or older than 6.0.

Assumptions where the design leaves room are marked ASSUMPTION.
"""
import asyncio
import copy
import datetime
import io
import json
import pathlib
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid

try:
    import django
except ImportError:
    django = None

if django is None or django.VERSION < (6, 0):
    have = "not installed" if django is None else django.get_version()
    print(f"SKIP  test_django_tasks_wire: needs Django 6.0+ (django.tasks); found {have}")
    sys.exit(0)

from django.conf import settings

SECRET = "micromcp-django-tasks-wire-secret-one"
settings.configure(
    SECRET_KEY=SECRET,
    USE_TZ=True,
    INSTALLED_APPS=[],
    DATABASES={},
    TASKS={
        # The script runs as __main__, so the backend's dotted path names it.
        "default": {"BACKEND": "__main__.QueueBackend"},
        "immediate": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"},
    },
)
django.setup()

from django.tasks import TaskResultStatus, task, task_backends
from django.tasks.backends.dummy import DummyBackend
from django.tasks.base import TaskError
from django.tasks.exceptions import TaskResultDoesNotExist
from django.tasks.signals import task_enqueued
from django.utils import timezone
from django.utils.json import normalize_json
from jsonschema import Draft202012Validator

from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, ASGIServer, Context, Principal,
                      MemoryTaskStore, Server)

try:
    from micromcp import DjangoTasks
except ImportError:
    DjangoTasks = None
try:
    # Section 13.2 supersedes 12.3's django.core.signing token: the task ID is
    # a TaskTokens token over {"j": result ID, "o": owner, "t": tool}, signed
    # with SECRET_KEY under the salt, its issue time inside the token.
    from micromcp import TaskTokens
except ImportError:
    TaskTokens = None
try:
    from micromcp import MAX_URI
except ImportError:
    MAX_URI = 2048

TASKS = "io.modelcontextprotocol/tasks"
EXT = {"extensions": {TASKS: {}}}
INVALID_PARAMS, METHOD_NOT_FOUND = -32602, -32601
HEADER_MISMATCH, MISSING_CAPABILITY = -32020, -32021
LEGACY = "2025-11-25"
AUTO = object()
DEFAULT_SALT = "micromcp.tasks"       # design 12.3: DjangoTasks() defaults
DEFAULT_MAX_AGE = 86400.0
MARKER = "zq-secret-" + uuid.uuid4().hex      # only ever inside an exception message
HERE = pathlib.Path(__file__).resolve()

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


def refused(make):
    """True when `make()` raises (any exception: the design names no type)."""
    try:
        make()
    except Exception:  # noqa: BLE001 - any refusal counts
        return True
    return False


# ── schema validation ────────────────────────────────────────────────────────
SCHEMA = json.loads((HERE.parent / "schemas" / "tasks-v2.schema.json").read_text())
_VALIDATORS = {}


def schema_errors(defname, obj):
    v = _VALIDATORS.get(defname)
    if v is None:
        v = _VALIDATORS[defname] = Draft202012Validator({**SCHEMA, "$ref": f"#/$defs/{defname}"})
    return [e.message[:200] for e in sorted(v.iter_errors(obj), key=lambda e: e.path)][:3]


def check_schema(label, defname, obj):
    return check(f"{label} validates as {defname}", schema_errors(defname, obj), [])


# ── the queue backend and the worker ────────────────────────────────────────
# Django's task_backends handler keeps one backend instance per thread, and
# micromcp calls the runner on its own pool threads, so the queue lives at
# module level, where every instance (and the "worker") sees it.
QUEUE: dict = {}          # result id -> TaskResult
QLOCK = threading.RLock()
ENQUEUED: list = []       # (backend class name, task name, result id) per task_enqueued signal


class QueueBackend(DummyBackend):
    """A queue whose results can be read back by ID from any thread."""
    supports_get_result = True

    def _store_result(self, result):
        object.__setattr__(result, "enqueued_at", timezone.now())
        with QLOCK:
            QUEUE[result.id] = result
        task_enqueued.send(type(self), task_result=result)

    def get_result(self, result_id):
        with QLOCK:
            try:
                return copy.deepcopy(QUEUE[result_id])
            except (KeyError, TypeError):
                raise TaskResultDoesNotExist(result_id) from None

    async def aget_result(self, result_id):
        return self.get_result(result_id)

    def clear(self):
        with QLOCK:
            QUEUE.clear()


def _on_enqueued(sender, task_result, **kw):
    ENQUEUED.append((sender.__name__, task_result.task.name, task_result.id))


task_enqueued.connect(_on_enqueued, weak=False)


def work_start(rid, at=None):
    """The worker picks the job up: RUNNING, started_at set."""
    with QLOCK:
        r = QUEUE[rid]
        t = at or timezone.now()
        object.__setattr__(r, "status", TaskResultStatus.RUNNING)
        object.__setattr__(r, "started_at", t)
        object.__setattr__(r, "last_attempted_at", t)
        r.worker_ids.append("test-worker")


def work_finish(rid, at=None):
    """The worker runs the function and records the outcome, as
    ImmediateBackend._execute_task does."""
    with QLOCK:
        r = QUEUE[rid]
    try:
        value = r.task.call(*r.args, **r.kwargs)
        with QLOCK:
            object.__setattr__(r, "_return_value", normalize_json(value))
            object.__setattr__(r, "finished_at", at or timezone.now())
            object.__setattr__(r, "status", TaskResultStatus.SUCCESSFUL)
    except Exception as e:  # noqa: BLE001 - the worker records any failure
        cls = type(e)
        with QLOCK:
            object.__setattr__(r, "finished_at", at or timezone.now())
            r.errors.append(TaskError(exception_class_path=f"{cls.__module__}.{cls.__qualname__}",
                                      traceback="".join(traceback.format_exception(e))))
            object.__setattr__(r, "status", TaskResultStatus.FAILED)


def work(rid):
    work_start(rid)
    work_finish(rid)


def snapshot():
    with QLOCK:
        return set(QUEUE)


def new_jobs(before, name=None):
    """Results enqueued since `before`, optionally only those of task `name`."""
    with QLOCK:
        return [QUEUE[i] for i in QUEUE
                if i not in before and (name is None or QUEUE[i].task.name == name)]


def mint(payload, *, salt=DEFAULT_SALT, key=None, now=None):
    """A token in the format design 13.2/13.3 specifies, signed here."""
    return TaskTokens(key or SECRET, salt=salt).issue(
        payload, time.time() if now is None else now)


def _read(tid, salt):
    # A long max_age: peeking is about the signature, not the expiry.
    try:
        return TaskTokens(SECRET, salt=salt, max_age=1e9).read(tid, time.time())
    except Exception:  # noqa: BLE001 - not a token we can read
        return None


def peek(tid, salt=DEFAULT_SALT):
    """The token's payload (design 13.2: signed, not encrypted), or None."""
    got = _read(tid, salt)
    return None if got is None else got[0]


def peek_issued(tid, salt=DEFAULT_SALT):
    """The token's issue time (design 13.2), or None."""
    got = _read(tid, salt)
    return None if got is None else got[1]


# ── the Django tasks under test (module level: Django requires it) ──────────
CALLS: list = []          # (function, arguments) per run, inline or by the worker


class MarkerError(Exception):
    """Raised by fail_task; its message carries MARKER."""


@task
def add_task(a: int, b: int = 10) -> dict:
    """Adds two numbers in a worker."""
    CALLS.append(("add_task", a, b))
    return {"sum": a + b}


@task
def text_task(s: str) -> str:
    """Shouts its text back."""
    CALLS.append(("text_task", s))
    return s.upper()


@task
def fail_task(n: int = 1) -> dict:
    """Always raises, with a secret in the message."""
    CALLS.append(("fail_task", n))
    raise MarkerError(f"the secret is {MARKER} (n={n})")


@task
def must_task(a: int) -> dict:
    """Only ever a task."""
    CALLS.append(("must_task", a))
    return {"a": a}


@task
def date_task(d: datetime.date) -> dict:
    """Reports the Python type it received."""
    CALLS.append(("date_task", type(d).__name__))
    return {"type": type(d).__name__, "value": d if isinstance(d, str) else d.isoformat()}


@task
def who_task(who: Principal, x: int) -> dict:
    """Echoes the principal it was given."""
    CALLS.append(("who_task", who, x))
    return {"who": who, "x": x}


@task
def other_task(a: int) -> dict:
    """A second, different task."""
    CALLS.append(("other_task", a))
    return {"other": a}


@task(backend="immediate")
def imm_task(a: int) -> dict:
    """On Django's immediate backend, which cannot report results by ID."""
    CALLS.append(("imm_task", a))
    return {"a": a}


@task(takes_context=True)
def ctx_task(context, a: int) -> dict:
    """takes_context=True: refused by jobs.tool."""
    return {"a": a}


@task
def ctx_param_task(a: int, ctx: Context) -> dict:
    """A Context parameter: refused by jobs.tool."""
    return {"a": a}


def calls_of(name):
    return [c for c in CALLS if c[0] == name]


# ── transport drivers ────────────────────────────────────────────────────────
class Reply:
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
        self.app, self.bodies = app, []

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
        self.bodies.append(out)
        return Reply(int(box["s"].split()[0]), {k.lower(): v for k, v in box["h"]}, out)

    def close(self):
        self.app.close()


class AsgiDriver:
    """One event loop for the driver's lifetime, with a lifespan startup."""
    kind = "asgi"

    def __init__(self, app):
        self.app, self.bodies = app, []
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
        out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        self.bodies.append(out)
        return Reply(start["status"],
                     {k.decode().lower(): v.decode("latin-1") for k, v in start["headers"]}, out)

    def post(self, headers, body):
        return self._run(self._call(headers, body))

    def close(self):
        try:
            self._run(self._shutdown_now(), 10)
        finally:
            try:
                self.app.close()
            except Exception:  # noqa: BLE001 - close may be idempotent
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)


def serve(kind, mcp, **opts):
    opts.setdefault("task_poll", 0.25)
    if kind == "wsgi":
        return WsgiDriver(Server(mcp, **opts))
    return AsgiDriver(ASGIServer(mcp, **opts))


_IDS = iter(range(1, 10 ** 9))


def call(drv, method, params=None, *, ext=True, name=AUTO, auth=None,
         accept="application/json"):
    """A modern (2026-07-28) request; `ext` declares the Tasks extension."""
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


def started(drv, tname, args=None, **kw):
    """Call a task tool: (reply, taskId or None)."""
    r = tool(drv, tname, args, **kw)
    res = r.result or {}
    return r, (res.get("taskId") if res.get("resultType") == "task" else None)


def iso(s):
    if not isinstance(s, str):
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def near(s, when, slack=1.0):
    """ISO string `s` names an instant within `slack` seconds of datetime `when`."""
    t = iso(s)
    if t is None or t.tzinfo is None or when is None:
        return False
    return abs((t - when).total_seconds()) <= slack


def tool_part(res):
    """The parts of a CallToolResult an inline call and a task result share."""
    res = res or {}
    return {k: res.get(k) for k in ("content", "structuredContent", "isError")}


def not_found_shape(r, tid):
    """What a client can see of a refusal: HTTP status, code, message (with the
    ID itself taken out, should a server echo it)."""
    msg = r.error.get("message")
    if isinstance(msg, str) and tid:
        msg = msg.replace(tid, "<id>")
    return (r.status, r.code, msg, r.result is None)


UNKNOWN = "C" * 43        # a random-looking ID nobody issued


def texts(res):
    return [c.get("text") for c in (res or {}).get("content") or [] if c.get("type") == "text"]


# ── servers ──────────────────────────────────────────────────────────────────
PRINCIPALS = {
    "alice": {"sub": "alice", "client_id": "c1", "scopes": [], "claims": {"iss": "https://idp.one"}},
    "alice2": {"sub": "alice", "client_id": "c2", "scopes": [], "claims": {"iss": "https://idp.one"}},
    "bob": {"sub": "bob", "claims": {"iss": "https://idp.one"}},
    "nosub": {"name": "carol"},
}


def authenticate(headers):
    token = (headers.get("authorization") or "").removeprefix("Bearer ")
    return PRINCIPALS.get(token)


def build(*, local=False, **jobs_opts):
    """An MCP with every Django task registered through one DjangoTasks;
    `local=True` adds ordinary in-process task tools next to them."""
    mcp = MCP("django-tasks-wire", "1")
    jobs = DjangoTasks(**jobs_opts)
    for t in (add_task, text_task, fail_task, date_task, who_task, other_task, imm_task):
        jobs.tool(mcp)(t)
    jobs.tool(mcp, required=True)(must_task)
    if local:
        @mcp.tool(task=True)
        def local_add(a: int, b: int) -> dict:
            """In-process task tool."""
            return {"local_sum": a + b}

        @mcp.tool(task=True)
        async def local_slow(secs: float = 5.0) -> dict:
            """In-process; runs until cancelled."""
            end = time.monotonic() + secs
            while time.monotonic() < end:
                await asyncio.sleep(0.01)
            return {"slept": secs}
    return mcp, jobs


# ── section machinery ────────────────────────────────────────────────────────
SECTIONS = []


def section(title, kinds=("wsgi", "asgi"), needs_impl=True):
    def deco(fn):
        SECTIONS.append((title, fn, kinds, needs_impl))
        return fn
    return deco


# 0 ─ the harness, with plain Django and no micromcp ──────────────────────────
@section("harness: queue backend, worker steps, signing, schema", kinds=("-",),
         needs_impl=False)
def s_harness(kind):
    backend = task_backends["default"]
    check("the default backend is this script's QueueBackend", type(backend).__name__,
          "QueueBackend")
    check("... and it reports results", backend.supports_get_result, True)
    check("the immediate backend does not", task_backends["immediate"].supports_get_result,
          False)

    before = snapshot()
    r = add_task.enqueue(a=2, b=3)
    check("enqueue stores exactly one job", len(new_jobs(before)), 1)
    check("... READY", add_task.get_result(r.id).status, TaskResultStatus.READY)
    check("... with enqueued_at set", add_task.get_result(r.id).enqueued_at is not None, True)
    check("... and the kwargs as given", add_task.get_result(r.id).kwargs, {"a": 2, "b": 3})
    check("nothing ran yet", ("add_task", 2, 3) in CALLS, False)
    work_start(r.id)
    check("work_start: RUNNING", add_task.get_result(r.id).status, TaskResultStatus.RUNNING)
    check("... started_at set", add_task.get_result(r.id).started_at is not None, True)
    work_finish(r.id)
    res = add_task.get_result(r.id)
    check("work_finish: SUCCESSFUL", res.status, TaskResultStatus.SUCCESSFUL)
    check("... with the return value", res.return_value, {"sum": 5})
    check("... finished_at set", res.finished_at is not None, True)

    box = {}
    th = threading.Thread(target=lambda: box.setdefault("s", add_task.get_result(r.id).status))
    th.start()
    th.join()
    check("another thread reads the same result", box.get("s"), TaskResultStatus.SUCCESSFUL)

    r2 = fail_task.enqueue(n=7)
    work(r2.id)
    res = fail_task.get_result(r2.id)
    check("a raising task ends FAILED", res.status, TaskResultStatus.FAILED)
    check("... with the class path", res.errors[0].exception_class_path, "__main__.MarkerError")
    check("... and a traceback that holds the message", MARKER in res.errors[0].traceback, True)

    check("an unknown result ID: TaskResultDoesNotExist",
          refused(lambda: add_task.get_result("no-such-result")), True)
    check("another task's result: refused (TaskResultMismatch)",
          refused(lambda: other_task.get_result(r.id)), True)

    n = len(ENQUEUED)
    ir = imm_task.enqueue(a=4)
    check("the immediate backend runs at once", ir.status, TaskResultStatus.SUCCESSFUL)
    check("... and the enqueue signal is counted",
          [e[:2] for e in ENQUEUED[n:]], [("ImmediateBackend", "imm_task")])

    tok = mint({"j": "x", "o": None, "t": "t"}, now=time.time() - 1.0)
    check("a minted token reads back", peek(tok), {"j": "x", "o": None, "t": "t"})
    check("... with its issue time", round(peek_issued(tok) - (time.time() - 1.0)), 0)
    check("... not with another salt", peek(tok, salt="other"), None)

    check_schema("a sample handle", "CreateTaskResult",
              {"resultType": "task", "taskId": "x", "status": "working",
               "createdAt": "2026-11-30T00:00:00Z", "lastUpdatedAt": "2026-11-30T00:00:00Z",
               "ttlMs": 1000, "pollIntervalMs": 250})
    check("the validator rejects a malformed handle",
          bool(schema_errors("CreateTaskResult", {"resultType": "task", "status": "working"})),
          True)


@section("import isolation: importing micromcp does not import Django", kinds=("-",),
         needs_impl=False)
def s_isolation(kind):
    def probe(code):
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           timeout=60, cwd=str(HERE.parent))
        return (p.stdout.strip().splitlines() or [p.stderr.strip()[-300:]])[-1]
    check("import micromcp leaves django out of sys.modules",
          probe("import micromcp, sys; print('django' in sys.modules)"), "False")
    # ASSUMPTION (design 12.3, "Django is imported lazily"): naming the class
    # does not import Django either; only using it does.
    check("from micromcp import DjangoTasks leaves it out too",
          probe("import sys\nfrom micromcp import DjangoTasks\nprint('django' in sys.modules)"),
          "False")


# 1 ─ registration ──────────────────────────────────────────────────────────
@section("1. registration", kinds=("wsgi", "asgi"))
def s_registration(kind):
    mcp = MCP("reg", "1")
    jobs = DjangoTasks()
    back = jobs.tool(mcp)(add_task)
    check("jobs.tool(mcp) returns the Django Task unchanged", back is add_task, True)
    jobs.tool(mcp)(text_task)

    control = MCP("control", "1")
    control.tool(add_task.func)
    control.tool(text_task.func)

    drv, cdrv = serve(kind, mcp), serve(kind, control)
    try:
        listed = {t["name"]: t for t in (call(drv, "tools/list").result or {}).get("tools", [])}
        clisted = {t["name"]: t for t in (call(cdrv, "tools/list").result or {}).get("tools", [])}
        check("tools/list shows the Django task tools by function name",
              sorted(listed), ["add_task", "text_task"])
        for n in ("add_task", "text_task"):
            got = {k: listed.get(n, {}).get(k) for k in ("name", "description", "inputSchema")}
            want = {k: clisted.get(n, {}).get(k) for k in ("name", "description", "inputSchema")}
            check(f"{n}: name, description, inputSchema as mcp.tool(fn) gives them", got, want)
        check("the description is the docstring",
              listed.get("add_task", {}).get("description"), "Adds two numbers in a worker.")

        before = snapshot()
        r = add_task.enqueue(a=1, b=1)
        check("add_task.enqueue still works directly", [j.id for j in new_jobs(before)], [r.id])
        g = get(drv, r.id)
        check("a directly enqueued job's result ID is not an MCP task ID",
              not_found_shape(g, r.id), not_found_shape(get(drv, UNKNOWN), UNKNOWN))
    finally:
        drv.close()
        cdrv.close()

    m = MCP("refusals", "1")
    j = DjangoTasks()
    check("a task with takes_context=True is refused", refused(lambda: j.tool(m)(ctx_task)), True)
    check("a task with a Context parameter is refused",
          refused(lambda: j.tool(m)(ctx_param_task)), True)
    j.tool(m, name="shared")(add_task)
    check("two different tasks under one tool name are refused",
          refused(lambda: j.tool(m, name="shared")(other_task)), True)

    # ASSUMPTION: max_age must be a positive number and salt a non-empty
    # string; the design names the defaults but not the valid range. The
    # refusal may come from the constructor or from jobs.tool().
    for bad in (0, -1, "60", None):
        check(f"max_age={bad!r} is refused",
              refused(lambda bad=bad: DjangoTasks(max_age=bad).tool(MCP("x", "1"))(add_task)),
              True)
    for bad in ("", 5, b"bytes"):
        check(f"salt={bad!r} is refused",
              refused(lambda bad=bad: DjangoTasks(salt=bad).tool(MCP("x", "1"))(add_task)), True)
    check("control: max_age=60, salt='s' is accepted",
          refused(lambda: DjangoTasks(max_age=60, salt="s").tool(MCP("x", "1"))(add_task)),
          False)


# 2 ─ discovery ─────────────────────────────────────────────────────────────
@section("2. discovery")
def s_discovery(kind):
    mcp = MCP("disc", "1")
    DjangoTasks().tool(mcp)(add_task)
    drv = serve(kind, mcp)
    try:
        r = call(drv, "server/discover")
        caps = (r.result or {}).get("capabilities", {})
        check("discover advertises the Tasks extension with only a Django task tool",
              (caps.get("extensions") or {}).get(TASKS), {})
    finally:
        drv.close()


# 3 ─ the call table ────────────────────────────────────────────────────────
@section("3. tools/call (design 12.3 call table)")
def s_calls(kind):
    mcp, _ = build(max_age=600)
    drv = serve(kind, mcp, legacy="stateless")
    try:
        before = snapshot()
        r = tool(drv, "add_task", {"a": 4, "b": 5})
        h = r.result or {}
        check("declared client: 200", r.status, 200)
        check_schema("the handle", "CreateTaskResult", h)
        check("... resultType task", h.get("resultType"), "task")
        check("... status working", h.get("status"), "working")
        check("... ttlMs is max_age in ms", h.get("ttlMs"), 600000)
        check("... pollIntervalMs is an integer", type(h.get("pollIntervalMs")), int)
        check("... pollIntervalMs is task_poll in ms", h.get("pollIntervalMs"), 250)
        jobs = new_jobs(before)
        check("exactly one job enqueued", len(jobs), 1)
        if jobs:
            check("... of that task", jobs[0].task.name, "add_task")
            check("... with the JSON arguments as keyword arguments",
                  (jobs[0].args, jobs[0].kwargs), ([], {"a": 4, "b": 5}))
            check("... still queued (the web process runs nothing)",
                  jobs[0].status, TaskResultStatus.READY)
        check("the function did not run in the web process", ("add_task", 4, 5) in CALLS, False)

        tid = h.get("taskId")
        p = peek(tid) if tid else None
        check("the task ID is a token signed with the default salt", isinstance(p, dict), True)
        if isinstance(p, dict):
            check("... carrying exactly j, o, t", sorted(p), ["j", "o", "t"])
            check("... j is the enqueued result's ID", p.get("j"), jobs[0].id if jobs else None)
            check("... t is the tool name", p.get("t"), "add_task")
            check("... o is None without authenticate=", p.get("o"), None)
            c = peek_issued(tid)
            if isinstance(c, (int, float)):
                check("... c matches createdAt",
                      near(h.get("createdAt"), datetime.datetime.fromtimestamp(
                          c, datetime.timezone.utc)), True)

        # ASSUMPTION: "task.enqueue(**arguments)" means only what the client
        # sent; defaults are left to the function.
        before = snapshot()
        started(drv, "add_task", {"a": 1})
        check("an omitted defaulted argument is not filled in",
              [j.kwargs for j in new_jobs(before)], [{"a": 1}])

        before, n = snapshot(), len(calls_of("add_task"))
        r = tool(drv, "add_task", {"a": 2, "b": 3}, ext=False)
        check("undeclared client: inline result",
              ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
              ("complete", {"sum": 5}))
        check("... nothing enqueued", new_jobs(before), [])
        check("... the function ran once, in the web process",
              len(calls_of("add_task")) - n, 1)

        before = snapshot()
        r = tool(drv, "must_task", {"a": 1}, ext=False)
        check("required=True, undeclared: -32021", r.code, MISSING_CAPABILITY)
        check("... naming the extension",
              ((r.error.get("data") or {}).get("requiredCapabilities") or {})
              .get("extensions", {}).get(TASKS), {})
        check("... nothing enqueued", new_jobs(before), [])
        _, tid = started(drv, "must_task", {"a": 1})
        check("required=True, declared: a task", tid is not None, True)

        before = snapshot()
        r = legacy_call(drv, "tools/call", {"name": "add_task", "arguments": {"a": 3, "b": 3}})
        check("2025-era call: inline result", (r.result or {}).get("structuredContent"),
              {"sum": 6})
        check("... not a task", "taskId" in (r.result or {}), False)
        r = legacy_call(drv, "tools/call", {"name": "must_task", "arguments": {"a": 9}})
        check("2025-era call of a required=True tool: inline too",
              (r.result or {}).get("structuredContent"), {"a": 9})
        check("... nothing enqueued", new_jobs(before), [])

        n, m = len(ENQUEUED), len(calls_of("imm_task"))
        r = tool(drv, "imm_task", {"a": 8})
        check("immediate backend (no get_result), declared client: inline result",
              ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
              ("complete", {"a": 8}))
        check("... nothing enqueued on any backend", ENQUEUED[n:], [])
        check("... the function ran once", len(calls_of("imm_task")) - m, 1)
    finally:
        drv.close()

    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        r = tool(drv, "add_task", {"a": 1, "b": 1})
        check("default DjangoTasks(): ttlMs is 86400 s in ms", (r.result or {}).get("ttlMs"),
              int(DEFAULT_MAX_AGE * 1000))
    finally:
        drv.close()


# 4 ─ the status table ──────────────────────────────────────────────────────
@section("4. tasks/get (design 12.3 status table)")
def s_status(kind):
    mcp, _ = build(max_age=600)
    drv = serve(kind, mcp)
    try:
        before = snapshot()
        r, tid = started(drv, "add_task", {"a": 20, "b": 22})
        created = (r.result or {}).get("createdAt")
        jobs = new_jobs(before)
        check("a task was created and enqueued", (tid is not None, len(jobs)), (True, 1))
        rid = jobs[0].id
        enq = jobs[0].enqueued_at

        g = get(drv, tid).result or {}
        check_schema("READY", "GetTaskResult", g)
        check("READY -> working", g.get("status"), "working")
        check("... statusMessage 'queued'", g.get("statusMessage"), "queued")
        check("... resultType complete", g.get("resultType"), "complete")
        check("... taskId echoed", g.get("taskId"), tid)
        check("... createdAt as in the handle", g.get("createdAt"), created)
        check("... lastUpdatedAt is enqueued_at", near(g.get("lastUpdatedAt"), enq), True)
        check("... ttlMs is max_age in ms", g.get("ttlMs"), 600000)
        check("... no result yet", "result" in g, False)

        t_run = enq + datetime.timedelta(seconds=3)
        work_start(rid, at=t_run)
        g = get(drv, tid).result or {}
        check_schema("RUNNING", "GetTaskResult", g)
        check("RUNNING -> working", g.get("status"), "working")
        check("... statusMessage 'running'", g.get("statusMessage"), "running")
        check("... lastUpdatedAt is started_at", near(g.get("lastUpdatedAt"), t_run), True)
        check("... ttlMs unchanged", g.get("ttlMs"), 600000)

        t_end = enq + datetime.timedelta(seconds=6)
        work_finish(rid, at=t_end)
        g = get(drv, tid).result or {}
        check_schema("SUCCESSFUL", "GetTaskResult", g)
        check("SUCCESSFUL -> completed", g.get("status"), "completed")
        check("... lastUpdatedAt is finished_at", near(g.get("lastUpdatedAt"), t_end), True)
        check("... ttlMs still max_age in ms", g.get("ttlMs"), 600000)
        inline = tool(drv, "add_task", {"a": 20, "b": 22}, ext=False).result
        check("... result equals the inline call's (content, structuredContent, isError)",
              tool_part(g.get("result")), tool_part(inline))
        check("... structuredContent is the return value",
              (g.get("result") or {}).get("structuredContent"), {"sum": 42})
        g2 = get(drv, tid).result or {}
        check("a second read gives the same answer", g2, g)

        # A text-returning tool, to compare content without structuredContent.
        before = snapshot()
        _, tid = started(drv, "text_task", {"s": "hello"})
        for j in new_jobs(before, "text_task"):
            work(j.id)
        g = get(drv, tid).result or {}
        inline = tool(drv, "text_task", {"s": "hello"}, ext=False).result
        check("text tool: completed", g.get("status"), "completed")
        check("... result equals the inline call's", tool_part(g.get("result")),
              tool_part(inline))
        check("... which is the shouted text", texts(g.get("result")), ["HELLO"])

        # FAILED: class name only, and no secret anywhere on the wire.
        drv.bodies.clear()
        before = snapshot()
        _, tid = started(drv, "fail_task", {"n": 3})
        g = get(drv, tid).result or {}
        check("failing task, still queued: working", g.get("status"), "working")
        for j in new_jobs(before, "fail_task"):
            work_start(j.id)
            get(drv, tid)
            work_finish(j.id)
            check("harness: the worker recorded FAILED", QUEUE[j.id].status,
                  TaskResultStatus.FAILED)
        g = get(drv, tid).result or {}
        check_schema("FAILED", "GetTaskResult", g)
        check("FAILED -> completed (not failed)", g.get("status"), "completed")
        res = g.get("result") or {}
        check("... with isError true", res.get("isError"), True)
        check("... and exactly the text '<tool> failed: <ExceptionClass>'", texts(res),
              ["fail_task failed: MarkerError"])
        check("... and no error member", "error" in g, False)
        cancel(drv, tid)
        update(drv, tid, {})
        get(drv, tid)
        blob = b"\n".join(drv.bodies).decode("utf-8", "replace")
        check("control: the captured bodies hold the failure text",
              "fail_task failed: MarkerError" in blob, True)
        check("no response carries the exception message", MARKER in blob, False)
        check("no response carries a traceback",
              any(s in blob for s in ("Traceback (most recent call last)", HERE.name,
                                      "__main__.MarkerError")), False)

        # A result that belongs to another task, under a token naming this tool.
        before = snapshot()
        _, real = started(drv, "add_task", {"a": 1, "b": 2})
        mine = new_jobs(before, "add_task")
        o = other_task.enqueue(a=5)
        c = time.time()
        ctl = mint({"j": mine[0].id if mine else "x", "o": None, "t": "add_task"}, now=c)
        check("control: a token minted here in the specified format is found",
              (get(drv, ctl).result or {}).get("status"), "working")
        forged = mint({"j": o.id, "o": None, "t": "add_task"}, now=c)
        check("a result belonging to another task: not found",
              not_found_shape(get(drv, forged), forged),
              not_found_shape(get(drv, UNKNOWN), UNKNOWN))
    finally:
        drv.close()


# 5 ─ arguments are raw JSON ────────────────────────────────────────────────
@section("5. arguments stay JSON (a date parameter receives a str)")
def s_raw_args(kind):
    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        before = snapshot()
        r, tid = started(drv, "date_task", {"d": "2026-11-30"})
        jobs = new_jobs(before, "date_task")
        check("enqueued with the string as sent",
              [j.kwargs for j in jobs], [{"d": "2026-11-30"}])
        for j in jobs:
            work(j.id)
        g = get(drv, tid).result or {}
        check("run by the worker: the function received a str",
              (g.get("result") or {}).get("structuredContent"),
              {"type": "str", "value": "2026-11-30"})
        r = tool(drv, "date_task", {"d": "2026-11-30"}, ext=False)
        check("run inline: the function received a str too",
              (r.result or {}).get("structuredContent"), {"type": "str", "value": "2026-11-30"})
        r = tool(drv, "date_task", {"d": "not a date"}, ext=False)
        # ASSUMPTION: "validated against the schema" includes a date format check,
        # as the ordinary tools/call path does (bad arguments: inline isError).
        check("a malformed date is still refused as bad arguments (isError, nothing run)",
              (r.result or {}).get("isError"), True)
    finally:
        drv.close()


# 6 ─ the task ID ───────────────────────────────────────────────────────────
def _tamper(tid):
    """Variants of `tid`, each changed in one place."""
    out = {}
    positions = {"first char": 0, "second char": 1, "middle": len(tid) // 2,
                 "last char": len(tid) - 1}
    parts, at = tid.split("."), 0     # <body>.<signature> (design 13.2)
    for i, part in enumerate(parts):
        if part:
            positions[f"segment {i} middle"] = at + len(part) // 2
        at += len(part) + 1
    for label, i in positions.items():
        ch = "A" if tid[i] != "A" else "B"
        out[label] = tid[:i] + ch + tid[i + 1:]
    out["truncated"] = tid[:-1]
    out["extended"] = tid + "A"
    out["segment dropped"] = ".".join(parts[:-1])
    return out


@section("6. the task ID: shape, tampering, foreign keys, expiry")
def s_ids(kind):
    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        unknown = not_found_shape(get(drv, UNKNOWN), UNKNOWN)
        check("an unknown ID: code -32602, 'Task not found'",
              unknown[1:3], (INVALID_PARAMS, "Task not found"))
        ids = [started(drv, "add_task", {"a": i, "b": i})[1] for i in range(5)]
        check("five calls give five distinct IDs", len(set(ids)), 5)
        tid = ids[0] or ""
        check("the ID is visible ASCII without spaces (header-safe)",
              bool(tid) and all(33 <= ord(c) <= 126 for c in tid), True)
        check("... and has no characters a URL would need to escape",
              bool(re.fullmatch(r"[A-Za-z0-9._~:-]+", tid)), True)
        check(f"... at most MAX_URI ({MAX_URI}) characters, under 2048",
              0 < len(tid) <= min(MAX_URI, 2047), True)
        check("control: the genuine ID is found", (get(drv, tid).result or {}).get("status"),
              "working")
        for label, bad in _tamper(tid).items():
            check(f"tampered ({label}): indistinguishable from unknown",
                  not_found_shape(get(drv, bad), bad), unknown)
            r = cancel(drv, bad)
            check(f"... cancel too ({label})", not_found_shape(r, bad),
                  not_found_shape(cancel(drv, UNKNOWN), UNKNOWN))

        p = peek(tid) or {}
        other_key = mint(p, key="a-different-secret-key-entirely-32b")
        check("same payload signed with another SECRET_KEY: not found",
              not_found_shape(get(drv, other_key), other_key), unknown)
        resigned = mint(p)
        check("control: same payload re-signed with the real key and salt is found",
              (get(drv, resigned).result or {}).get("status"), "working")
        ghost = mint({**p, "j": "no-such-result-" + uuid.uuid4().hex})
        check("valid signature, result ID not in the backend: not found",
              not_found_shape(get(drv, ghost), ghost), unknown)
        stranger = mint({**p, "t": "no_such_tool"})
        check("valid signature, a tool this DjangoTasks does not hold: not found",
              not_found_shape(get(drv, stranger), stranger), unknown)
    finally:
        drv.close()

    # Another salt: a second server, otherwise identical.
    mcp_b, _ = build(salt="another.salt")
    drv_b = serve(kind, mcp_b)
    mcp_a, _ = build()
    drv_a = serve(kind, mcp_a)
    try:
        _, tid_b = started(drv_b, "add_task", {"a": 1, "b": 1})
        check("a server with salt='another.salt' issues IDs", tid_b is not None, True)
        check("... which it reads itself", (get(drv_b, tid_b).result or {}).get("status"),
              "working")
        check("... signed with that salt", isinstance(peek(tid_b, "another.salt"), dict), True)
        check("another salt's ID on a default server: not found",
              not_found_shape(get(drv_a, tid_b), tid_b),
              not_found_shape(get(drv_a, UNKNOWN), UNKNOWN))
    finally:
        drv_a.close()
        drv_b.close()

    # Expiry (the token's issue time plus max_age, design 13.2).
    mcp, _ = build(max_age=1)
    drv = serve(kind, mcp)
    try:
        r, tid = started(drv, "add_task", {"a": 1, "b": 1})
        check("max_age=1: ttlMs 1000", (r.result or {}).get("ttlMs"), 1000)
        check("... found at once", (get(drv, tid).result or {}).get("status"), "working")
        time.sleep(2.5)
        check("after max_age: not found", not_found_shape(get(drv, tid), tid),
              not_found_shape(get(drv, UNKNOWN), UNKNOWN))
        check("... cancel too", cancel(drv, tid).code, INVALID_PARAMS)
        check("... update too", update(drv, tid, {}).code, INVALID_PARAMS)
    finally:
        drv.close()


# 7 ─ owner binding ─────────────────────────────────────────────────────────
@section("7. owner binding")
def s_owner(kind):
    mcp, _ = build()
    drv = serve(kind, mcp, authenticate=authenticate)
    try:
        _, tid = started(drv, "add_task", {"a": 1, "b": 2}, auth="alice")
        check("alice creates a task", tid is not None, True)
        p = peek(tid) if tid else None
        check("the token carries an owner key", (p or {}).get("o") is not None, True)
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            theirs = call(drv, method, {"taskId": tid, **extra}, auth="bob")
            missing = call(drv, method, {"taskId": UNKNOWN, **extra}, auth="bob")
            check(f"{method} by bob: indistinguishable from an unknown ID",
                  not_found_shape(theirs, tid), not_found_shape(missing, UNKNOWN))
            check(f"... and is -32602 ({method})", theirs.code, INVALID_PARAMS)
        g = get(drv, tid, auth="alice")
        check("alice reads it", (g.result or {}).get("status"), "working")
        g = get(drv, tid, auth="alice2")
        check("the same sub and iss through another client reads it",
              (g.result or {}).get("status"), "working")
        check("alice's cancel is acknowledged",
              (cancel(drv, tid, auth="alice").result or {}).get("resultType"), "complete")
        check("alice's update is acknowledged",
              (update(drv, tid, {}, auth="alice").result or {}).get("resultType"), "complete")

        before = snapshot()
        r = tool(drv, "add_task", {"a": 1, "b": 1}, auth="nosub")
        check("a principal with no derivable owner key cannot create a task: 500",
              r.status, 500)
        check("... no handle", (r.result or {}).get("resultType"), None)
        check("... and nothing enqueued", new_jobs(before), [])
        r = tool(drv, "add_task", {"a": 1, "b": 1}, auth="nosub", ext=False)
        check("... though it may call the tool inline",
              (r.result or {}).get("structuredContent"), {"sum": 2})
    finally:
        drv.close()

    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        _, tid = started(drv, "add_task", {"a": 3, "b": 3})
        check("no authenticate=: the ID alone suffices",
              (get(drv, tid, auth="anyone").result or {}).get("status"), "working")
    finally:
        drv.close()


# 8 ─ cancel and update ─────────────────────────────────────────────────────
@section("8. tasks/cancel and tasks/update")
def s_cancel(kind):
    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        before = snapshot()
        _, tid = started(drv, "add_task", {"a": 6, "b": 7})
        jobs = new_jobs(before, "add_task")
        r = cancel(drv, tid)
        check("cancel answers 200", r.status, 200)
        check_schema("the cancel acknowledgment", "CancelTaskResult", r.result or {})
        check("... resultType complete", (r.result or {}).get("resultType"), "complete")
        check("the job is still in the queue, READY",
              [QUEUE[j.id].status for j in jobs], [TaskResultStatus.READY])
        check("the task still reads as working",
              (get(drv, tid).result or {}).get("status"), "working")
        r = update(drv, tid, {})
        check_schema("the update acknowledgment", "UpdateTaskResult", r.result or {})
        check("... resultType complete", (r.result or {}).get("resultType"), "complete")
        for j in jobs:
            work(j.id)
        g = get(drv, tid).result or {}
        check("the cancelled job still completes", g.get("status"), "completed")
        check("... with its result", (g.get("result") or {}).get("structuredContent"),
              {"sum": 13})
        check("cancel after completion is acknowledged",
              (cancel(drv, tid).result or {}).get("resultType"), "complete")
        check("... and changes nothing", (get(drv, tid).result or {}).get("status"),
              "completed")
    finally:
        drv.close()


# 9 ─ capability gate and header binding ────────────────────────────────────
@section("9. capability gate and Mcp-Name binding")
def s_gate(kind):
    mcp, _ = build()
    drv = serve(kind, mcp)
    try:
        _, tid = started(drv, "add_task", {"a": 1, "b": 1})
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            extra = {"inputResponses": {}} if method == "tasks/update" else {}
            r = call(drv, method, {"taskId": tid, **extra}, ext=False)
            check(f"{method} without the extension: -32021", r.code, MISSING_CAPABILITY)
            r = call(drv, method, {"taskId": tid, **extra}, name=None)
            check(f"{method} without Mcp-Name: -32020", r.code, HEADER_MISMATCH)
            r = call(drv, method, {"taskId": tid, **extra}, name=tid[:-1] + "x")
            check(f"{method} with a different Mcp-Name: -32020", r.code, HEADER_MISMATCH)
        check("the task is untouched", (get(drv, tid).result or {}).get("status"), "working")
    finally:
        drv.close()


# 10 ─ coexistence with in-process tasks ────────────────────────────────────
@section("10. a Django task tool next to an in-process task tool")
def s_coexist(kind):
    mcp, _ = build(local=True)
    drv = serve(kind, mcp, task_poll=0.05, tasks=MemoryTaskStore())
    try:
        before = snapshot()
        _, dj = started(drv, "add_task", {"a": 2, "b": 2})
        _, lo = started(drv, "local_add", {"a": 2, "b": 2})
        _, slow = started(drv, "local_slow", {"secs": 5.0})
        check("both kinds create tasks", (dj is not None, lo is not None, slow is not None),
              (True, True, True))
        check("only the Django tool enqueued a job",
              sorted(j.task.name for j in new_jobs(before)), ["add_task"])
        check("the in-process ID is not a Django token", peek(lo) if lo else None, None)

        end, g = time.monotonic() + 60, {}      # only against hanging
        while time.monotonic() < end:
            g = get(drv, lo).result or {}
            if g.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.02)
        check_schema("the in-process task", "GetTaskResult", g)
        check("the in-process ID resolves to the in-process task",
              (g.get("status"), (g.get("result") or {}).get("structuredContent")),
              ("completed", {"local_sum": 4}))
        d = get(drv, dj).result or {}
        check("the Django ID resolves to the Django task",
              (d.get("status"), d.get("statusMessage")), ("working", "queued"))

        r = cancel(drv, slow)
        check("cancelling the in-process task is acknowledged",
              (r.result or {}).get("resultType"), "complete")
        end, g = time.monotonic() + 60, {}      # only against hanging
        while time.monotonic() < end:
            g = get(drv, slow).result or {}
            if g.get("status") != "working":
                break
            time.sleep(0.02)
        check("... and honored", g.get("status"), "cancelled")
        check("the Django task is unaffected",
              (get(drv, dj).result or {}).get("statusMessage"), "queued")

        p = peek(dj) or {}
        posing = mint({**p, "t": "local_add"})
        check("a valid token naming the in-process tool: not found",
              not_found_shape(get(drv, posing), posing),
              not_found_shape(get(drv, UNKNOWN), UNKNOWN))
        check("the in-process ID with a character changed: not found",
              get(drv, ("A" if lo[0] != "A" else "B") + lo[1:]).code, INVALID_PARAMS)
    finally:
        drv.close()


# 11 ─ Principal pass-through ───────────────────────────────────────────────
@section("11. a Principal parameter is passed through")
def s_principal(kind):
    mcp, _ = build()
    drv = serve(kind, mcp, authenticate=authenticate)
    try:
        listed = {t["name"]: t for t in (call(drv, "tools/list", auth="alice").result or {})
                  .get("tools", [])}
        props = ((listed.get("who_task") or {}).get("inputSchema") or {}).get("properties") or {}
        check("the Principal parameter is not in the input schema",
              (sorted(props), "who" in props), (["x"], False))
        before = snapshot()
        _, tid = started(drv, "who_task", {"x": 1}, auth="alice")
        jobs = new_jobs(before, "who_task")
        check("enqueued with the principal as the 'who' argument",
              [j.kwargs for j in jobs], [{"who": PRINCIPALS["alice"], "x": 1}])
        for j in jobs:
            work(j.id)
        g = get(drv, tid, auth="alice").result or {}
        check("run by the worker: the function saw the principal",
              (g.get("result") or {}).get("structuredContent"),
              {"who": PRINCIPALS["alice"], "x": 1})
        r = tool(drv, "who_task", {"x": 2}, auth="alice", ext=False)
        check("run inline: the same",
              (r.result or {}).get("structuredContent"), {"who": PRINCIPALS["alice"], "x": 2})
    finally:
        drv.close()


# ── run ──────────────────────────────────────────────────────────────────────
def main():
    global FAIL
    t0 = time.monotonic()
    have = check("DjangoTasks is importable from the root micromcp package",
                 DjangoTasks is not None, True)
    for title, fn, kinds, needs_impl in SECTIONS:
        for kind in kinds:
            print(f"\n[{kind}] {title}", flush=True)
            if needs_impl and not have:
                print("  (not run: DjangoTasks is missing)")
                continue
            try:
                fn(kind)
            except Exception:  # noqa: BLE001 - one broken section must not stop the rest
                FAIL += 1
                print(f"  FAIL  section raised: [{kind}] {title}")
                print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
