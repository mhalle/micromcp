"""Queue runners: `TaskRunner`'s seam, `TaskTokens`, `QueueRunner`, `CeleryTasks`,
and `QueueRunner(wait=)` (docs/design/tasks.md 12.2 and 13, django.md 10.3).

The generic part has no Django and no Celery: a small in-memory queue,
`FakeQueue`, subclasses `QueueRunner` here and the test plays its worker by
setting each job's `JobState`. It covers the token (format, expiry, clock
skew, rotation, salts, tampering, inputs that must never raise), every row of
13.3's table over the wire through both `Server` (WSGI) and `ASGIServer`,
registration (over the wire and refused), the inline fallback, `stop`, owner
binding, tokens for a tool the runner does not hold, `secret=None` with and
without `secrets()`, a `lookup` that raises, an unknown state, and `wait=`.

`CeleryTasks` (13.5) is driven through the same runner by a real Celery worker
inside this process (memory broker, in-memory cache backend), on both
transports. That part is skipped when Celery is not installed. It is the only
adapter here: `DjangoTasks` has its own suites."""
import asyncio
import base64
import contextlib
import datetime
import hmac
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
import uuid

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (JOB_STATES, MCP, META_CAPS, META_VER, PROTOCOL, TASKS_EXT, ASGIServer,
                      CeleryTasks, Context, JobState, MemoryTaskStore, Principal, QueueRunner,
                      Server, TaskRecord, TaskRunner, TaskTokens)

try:
    import celery  # noqa: F401
    HAVE_CELERY = True
except ImportError:
    HAVE_CELERY = False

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
FMT = logging.Formatter()


def logged(since, text, level=logging.ERROR):
    return any(text in r.getMessage() and r.levelno >= level for r in CAPTURE.records[since:])


def log_text(since=0):
    """Every captured line, with tracebacks: what an operator's log would hold."""
    return "\n".join(FMT.format(r) for r in CAPTURE.records[since:])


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


def b64d(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


SECRET = "a-test-secret-of-plenty-of-bytes-for-hmac"
OLD = "the-old-secret-being-rotated-out"
NOW = 1_764_500_000.1234
ISSUED = 1_764_500_000.123            # NOW, truncated to the millisecond as a token holds it


# ── a queue whose jobs live in a dict; the test plays the worker ─────────────
class FakeQueue(QueueRunner):
    def __init__(self, jobs=None, **kw):
        super().__init__(**kw)
        self.jobs = {} if jobs is None else jobs     # job ID -> {"tool", "job", "kwargs", "state"}
        self.calls = []
        self.lock = threading.Lock()
        self.decline = self.lookup_raises = self.enqueue_raises = self.stop_raises = False
        self.override = None          # what lookup returns instead, when set

    def enqueue(self, tool, job, kwargs):
        self.calls.append(("enqueue", tool, job, kwargs, threading.current_thread().name))
        if self.enqueue_raises:
            raise RuntimeError("SECRET-QUEUE-DETAIL enqueue failed")
        if self.decline:
            return None
        with self.lock:
            jid = f"job-{len(self.jobs)}-{time.monotonic_ns()}"
            self.jobs[jid] = {"tool": tool, "job": job, "kwargs": kwargs,
                              "state": JobState("queued")}
        return jid

    def lookup(self, tool, job, job_id):
        self.calls.append(("lookup", tool, job, job_id, threading.current_thread().name))
        if self.lookup_raises:
            raise ConnectionError("SECRET-QUEUE-DETAIL the queue is down")
        if self.override is not None:
            return self.override
        with self.lock:
            j = self.jobs.get(job_id)
        return None if j is None else j["state"]

    def stop(self, tool, job, job_id):
        self.calls.append(("stop", tool, job, job_id))
        if self.stop_raises:
            raise RuntimeError("SECRET-QUEUE-DETAIL cannot stop")
        with self.lock:
            self.jobs[job_id]["state"] = JobState("cancelled")

    def set(self, tid, state, tokens=None):
        """Play the worker for the job behind task ID `tid`."""
        jid = (tokens or self._tokens()).read(tid, time.time())[0]["j"]
        with self.lock:
            self.jobs[jid]["state"] = state

    def kinds(self):
        return [c[0] for c in self.calls]


class NoStop(FakeQueue):
    stop = QueueRunner.stop                 # the default: does nothing


class Job:
    """What an adapter would enqueue (a Django Task, a Celery task)."""

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"Job({self.name})"


def add(a: int, b: int = 0) -> dict:
    """Add two numbers."""
    return {"sum": a + b}


def boom(x: int) -> dict:
    raise KeyError("SECRET-INLINE-DETAIL")


def must(x: int) -> dict:
    return {"x": x}


def when(day: datetime.date) -> str:
    return type(day).__name__


def whoami(p: Principal, n: int = 0) -> dict:
    return {"p": p, "n": n}


def word(w: str) -> str:
    return w.upper()


def stamp(d: datetime.date, n: int, tags: list[str]) -> dict:
    """Says what types arrived."""
    return {"types": [type(d).__name__, type(n).__name__, type(tags).__name__]}


def plain(a: int) -> dict:
    """An ordinary tool: no runner holds it."""
    return {"a": a}


def local(a: int) -> dict:
    """An in-process task tool: the MCP holds it, no runner does."""
    return {"a": a}


def with_ctx(x: int, ctx: Context) -> int:
    return x


JOBS = {n: Job(n) for n in ("add", "boom", "must", "when", "whoami", "word", "stamp")}


def build(runner=None, *, mcp=None, others=False):
    """An MCP with the runner's tools; `others` adds the two tools no runner
    holds (the in-process task tool then needs a store on the server)."""
    mcp, runner = mcp or MCP("queue", "1"), runner or FakeQueue(secret=SECRET)
    for fn in (add, boom, when, whoami, word, stamp):
        runner.add(mcp, fn, JOBS[fn.__name__])
    runner.add(mcp, must, JOBS["must"], required=True)
    if others:
        mcp.tool(plain)
        mcp.tool(local, task=True)
    return mcp, runner


# ── clients for both transports ──────────────────────────────────────────────
BODIES: list = []
SCHEMA_SEEN = [0]                 # tasks/get and tasks/cancel results, and those that failed
SCHEMA_BAD: list = []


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

    def close(self):
        self.app.close()


class AsgiClient:
    """One long-lived event loop, with the lifespan started and, on `close`,
    shut down: the lifespan is how a real ASGI server closes the app."""

    def __init__(self, app):
        self.app = app
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self._run(self._startup())

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(60)

    async def _startup(self):
        self._inbox, self._started, self._ended = asyncio.Queue(), asyncio.Event(), asyncio.Event()

        async def send(m):
            {"lifespan.startup.complete": self._started,
             "lifespan.shutdown.complete": self._ended}[m["type"]].set()
        self._lifespan = asyncio.ensure_future(
            self.app({"type": "lifespan", "asgi": {"version": "3.0"}}, self._inbox.get, send))
        await self._inbox.put({"type": "lifespan.startup"})
        await self._started.wait()

    async def _shutdown(self):
        await self._inbox.put({"type": "lifespan.shutdown"})
        await self._ended.wait()
        await self._lifespan

    def close(self):
        self._run(self._shutdown())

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
    body = json.loads(data) if data else None
    res = (body or {}).get("result")
    if method in ("tasks/get", "tasks/cancel") and res is not None and SCHEMA is not None:
        SCHEMA_SEEN[0] += 1
        errs = valid("GetTaskResult" if method == "tasks/get" else "CancelTaskResult", res)
        if errs:
            SCHEMA_BAD.append((method, res.get("status"), errs[:3]))
    return status, body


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


def cancel(client, tid, **k):
    return rpc(client, "tasks/cancel", {"taskId": tid}, **k)


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.UTC).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


NOT_FOUND = (400, -32602, "Task not found")
INTERNAL = (500, -32603, "Internal error")

# ═════════════════════════════════════════════════════════════════════════════
print("12.2 the seam: QueueRunner is a TaskRunner; start returns the record")
check("a QueueRunner is a TaskRunner", isinstance(FakeQueue(secret=SECRET), TaskRunner), True)
mcp, q = build()
app = Server(mcp)
rec = q.start(app, "add", {"a": 1}, "owner-key", NOW)
check("start returns a TaskRecord", isinstance(rec, TaskRecord), True)
check("  working, 'queued', the owner as given",
      (rec.status, rec.message, rec.owner, rec.tool), ("working", "queued", "owner-key", "add"))
check("  created is the issue time; updated = created; expires = deadline = created + max_age",
      (rec.created, rec.updated, rec.expires, rec.deadline),
      (ISSUED, ISSUED, ISSUED + 86400, ISSUED + 86400))
check("start for a tool the runner does not hold: None (inline)",
      q.start(app, "ghost", {}, None, NOW), None)
check("get of a non-str ID: None", [q.get(app, x, NOW) for x in (None, 5, b"x")], [None] * 3)

# ═════════════════════════════════════════════════════════════════════════════
print("TaskTokens: arguments are checked")
for bad in ("short", b"fifteen-bytes!!", "x" * 31, b"y" * 31, "é" * 15, "", [], (),
            ["x" * 32, "short"], 12345678901234567890, None, ["x" * 32, None], "\udcff" * 40,
            [12345678901234567890]):
    check(f"secret={bad!r:.40} refused", raises(lambda b=bad: TaskTokens(b), ValueError),
          "ValueError")
for bad in ("", 3, 5, None, b"salt", "\udcff"):
    check(f"salt={bad!r} refused", raises(lambda b=bad: TaskTokens(SECRET, salt=b), ValueError),
          "ValueError")
for bad in (0, -1, float("inf"), float("nan"), True, "60", None):
    check(f"max_age={bad!r} refused",
          raises(lambda b=bad: TaskTokens(SECRET, max_age=b), ValueError), "ValueError")
check("32 bytes, bytes, a list, a tuple, and a 32-byte multibyte str are fine",
      [type(TaskTokens(s)).__name__ for s in
       ("x" * 32, b"y" * 32, ["x" * 32, b"z" * 40], ("x" * 32,), "é" * 16)], ["TaskTokens"] * 5)
t = TaskTokens(SECRET)
check("defaults", (t.salt, t.max_age), ("micromcp.tasks", 86400.0))
check("issue refuses a payload that is not a dict", raises(lambda: t.issue([1], 1.0), TypeError),
      "TypeError")
check("issue refuses a payload that is not JSON",
      raises(lambda: t.issue({"x": float("nan")}, 1.0), ValueError), "ValueError")
check("issue refuses a clock that is not a finite number",
      [raises(lambda n=n: t.issue({}, n), ValueError) for n in (float("inf"), "1", True)],
      ["ValueError"] * 3)

print("TaskTokens: issue and read")
P = {"j": "job-0123456789", "o": json.dumps([None, "alice"]), "t": "build_report"}
tok = t.issue(P, NOW)
check("read gives back the payload and the issue time (truncated to the millisecond)",
      t.read(tok, NOW + 1), (P, ISSUED))
body, sig = tok.split(".")
check("<body>.<signature>, both base64url without padding",
      (tok.count("."), all(c.isalnum() or c in "-_" for c in body + sig), "=" in tok),
      (1, True, False))
check("the body is compact JSON [issued_ms, payload]: readable, not encrypted",
      json.loads(b64d(body)), [1_764_500_000_123, P])
check("the signature is HMAC-SHA256 (32 bytes)", len(b64d(sig)), 32)
check("compact: a typical ID is under 200 characters", len(tok) < 200, True)
uni = {"j": "ジョブ-é-😀", "o": None, "t": "t"}
check("non-ASCII payloads round-trip", t.read(t.issue(uni, NOW), NOW)[0], uni)
nested = {"j": "é-ü-漢字", "o": None, "t": "x", "n": [1, 2.5, True, None], "d": {"k": "v"}}
check("nested JSON values round-trip", t.read(t.issue(nested, NOW), NOW)[0], nested)
check("two secrets in a list sign with the first",
      TaskTokens([SECRET, OLD]).issue(P, NOW), tok)
check("a str secret is its UTF-8 bytes: the str and bytes forms interoperate",
      TaskTokens(b"k" * 32).read(TaskTokens("k" * 32).issue(P, NOW), NOW), (P, ISSUED))
check("the defaults at work: readable a second before 86400 s, not at 86400 s",
      (TaskTokens(SECRET, salt="micromcp.tasks", max_age=86400).read(tok, NOW + 86399),
       t.read(TaskTokens(SECRET, salt="micromcp.tasks", max_age=86400).issue(P, NOW),
              NOW + 86400)), ((P, ISSUED), None))

print("TaskTokens: expiry and clock skew (the clock is passed in)")
short = TaskTokens(SECRET, max_age=10)
st = short.issue(P, NOW)
check("just under max_age: reads", short.read(st, ISSUED + 9.999) is not None, True)
check("at max_age: None", short.read(st, ISSUED + 10), None)
check("past max_age: None", short.read(st, ISSUED + 1000), None)
check("max_age belongs to the reader: a longer one still reads it",
      TaskTokens(SECRET, max_age=1000).read(st, ISSUED + 150), (P, ISSUED))
check("issued 60 s in the future: still reads (skew)", short.read(st, ISSUED - 60) is not None,
      True)
check("more than 60 s in the future: None", short.read(st, ISSUED - 60.01), None)

print("TaskTokens: rotation and salts")
old, new, both = TaskTokens(OLD), TaskTokens(SECRET), TaskTokens([SECRET, OLD])
ot = old.issue(P, NOW)
check("[new, old] reads a token the old secret issued", both.read(ot, NOW), (P, ISSUED))
check("[new, old] issues with the new one", new.read(both.issue(P, NOW), NOW), (P, ISSUED))
check("  which the old one alone does not read", old.read(both.issue(P, NOW), NOW), None)
check("the new one alone does not read the old token", new.read(ot, NOW), None)
check("bytes and str mixed in one list both verify",
      TaskTokens([SECRET.encode(), OLD]).read(ot, NOW), (P, ISSUED))
salted = TaskTokens(SECRET, salt="another.salt")
check("another salt does not read it", salted.read(tok, NOW), None)
check("  nor it another salt's", t.read(salted.issue(P, NOW), NOW), None)
check("  and the payloads differ only in signature",
      salted.issue(P, NOW).split(".")[0], body)

print("TaskTokens: anything altered or malformed is None, never an exception")
flips = []
for i, ch in enumerate(tok):
    if ch == ".":
        continue
    alt = "A" if ch != "A" else "B"
    flips.append(t.read(tok[:i] + alt + tok[i + 1:], NOW))
check(f"each of {len(flips)} one-character changes: None", set(flips), {None})
check(f"each of {len(tok)} truncations: None", {t.read(tok[:k], NOW) for k in range(len(tok))},
      {None})
P2 = {"j": "job-78", "o": json.dumps([None, "bob"]), "t": "build_report"}
body2, sig2 = t.issue(P2, NOW).split(".")
check("the body of one token with the signature of another: None",
      (t.read(body + "." + sig2, NOW), t.read(body2 + "." + sig, NOW)), (None, None))
forged = b64e(json.dumps(json.loads(b64d(body))).replace("job-0123456789", "job-99").encode())
check("a re-encoded body with an edited job ID, the old signature: None",
      t.read(forged + "." + sig, NOW), None)
key = t._keys[0]


def signed(raw: bytes) -> str:
    """A body this secret really signed, whatever it holds."""
    b = b64e(raw)
    return f"{b}.{t._sign(key, b)}"


check("control: a hand-signed body of the right shape reads",
      t.read(signed(b'[1764500000123,{"j":"x"}]'), NOW), ({"j": "x"}, ISSUED))
BAD = {
    "None": None, "an int": 123, "a float": 1.5, "a bool": True, "a dict": {}, "an object": object(),
    "bytes": tok.encode(), "a bytearray": bytearray(b"a.b"), "a list": [tok], "empty": "",
    "a dot": ".", "dots only": "..", "two dots": tok + ".x", "no dot": tok.replace(".", ""),
    "separator doubled": body + ".." + sig, "a trailing dot": tok + ".",
    "a leading dot": "." + tok, "signature dropped": body + ".", "body dropped": "." + sig,
    "parts swapped": f"{sig}.{body}", "truncated": tok[:-1], "first char dropped": tok[1:],
    "extended": tok + "A", "padded": tok + "=", "a space": tok[:5] + " " + tok[5:],
    "upper-cased": tok.upper(), "surrounding whitespace": " " + tok + " ",
    "a trailing newline": tok + "\n", "not base64": "!!!.###",
    "standard base64 chars":
    tok.replace("-", "+").replace("_", "/") if ("-" in tok or "_" in tok) else tok[:3] + "+/",
    "huge": "A" * 10_000_000 + "." + sig, "lone surrogates": "\udcff\udcfe.\udcff",
    "non-ASCII": "é" * 40 + "." + sig, "NUL": "\x00." + sig,
    "signed non-UTF-8": signed(b"\xff\xfe\xfd"), "signed bad JSON": signed(b"[1,"),
    "signed NaN": signed(b"[NaN,{}]"), "signed a dict": signed(b'{"j":"x"}'),
    "signed one element": signed(b"[1764500000123]"),
    "signed three elements": signed(b'[1764500000123,{},1]'),
    "signed float time": signed(b'[1764500000123.0,{}]'),
    "signed bool time": signed(b"[true,{}]"), "signed str time": signed(b'["1",{}]'),
    "signed list payload": signed(b"[1764500000123,[]]"),
    "signed null payload": signed(b"[1764500000123,null]"),
    "signed with whitespace": signed(b'[1764500000123, {"j":"x"}]'),
    "signed duplicate keys": signed(b'[1764500000123,{"j":"x","j":"y"}]'),
    "signed escaped ASCII": signed(b'[1764500000123,{"j":"\\u0078"}]'),
    "signed huge int": signed(b"[" + b"9" * 5000 + b",{}]"),
    "signed deep nesting": signed(b"[1764500000123,{\"a\":" + b"[" * 100_000 + b"]" * 100_000
                                  + b"}]"),
}
outcomes = {}
for label, bad in BAD.items():
    try:
        outcomes[label] = t.read(bad, NOW)
    except BaseException as e:  # noqa: BLE001 - must never happen
        outcomes[label] = f"raised {type(e).__name__}"
check("every malformed or altered input reads as None",
      {k: v for k, v in outcomes.items() if v is not None}, {})
check("read never raises on a bad clock either", t.read(tok, "now"), None)

compared = []
_real_compare = hmac.compare_digest


def counting_compare(a, b):
    compared.append(1)
    return _real_compare(a, b)


hmac.compare_digest = counting_compare
try:
    t.read(tok, NOW)
    both.read(ot, NOW)
finally:
    hmac.compare_digest = _real_compare
check("the signature is compared with hmac.compare_digest", len(compared) >= 2, True)


# ═════════════════════════════════════════════════════════════════════════════
print("QueueRunner: construction")
check("JOB_STATES", JOB_STATES, ("queued", "running", "done", "failed", "cancelled"))
js = JobState("failed", error="KeyError")
check("JobState: value, message, and updated default to None",
      (js.value, js.message, js.updated, JobState("queued").error), (None,) * 4)
for bad in ("", 3, None, b"salt"):
    check(f"salt={bad!r} refused, even with secret=None",
          raises(lambda b=bad: FakeQueue(salt=b), ValueError), "ValueError")
for bad in (0, -1, float("inf"), float("nan"), True, "60", None):
    check(f"max_age={bad!r} refused, even with secret=None",
          raises(lambda b=bad: FakeQueue(max_age=b), ValueError), "ValueError")
check("a bad secret is refused at once", raises(lambda: FakeQueue(secret="short"), ValueError),
      "ValueError")
check("defaults", (FakeQueue().salt, FakeQueue().max_age), ("micromcp.tasks", 86400.0))

print("QueueRunner.add: registration")
mcp, q = build()
e = mcp.tools["add"]
check("registered with task=True and runner=the queue", (e["_task"], e["_runner"] is q),
      (True, True))
check("name, schema, and description from fn",
      (sorted(e["inputSchema"]["properties"]), e["description"]), (["a", "b"], "Add two numbers."))
check("required=True registers task='required'", mcp.tools["must"]["_task"], "required")
m2, q2 = MCP("r2", "1"), FakeQueue(secret=SECRET)
check("add returns the job", q2.add(m2, add, JOBS["add"]) is JOBS["add"], True)
check("task= refused", raises(lambda: q2.add(m2, must, JOBS["must"], task=True), TypeError),
      "TypeError")
check("task=False is refused too",
      raises(lambda: q2.add(m2, must, JOBS["must"], task=False), TypeError), "TypeError")
check("runner= refused", raises(lambda: q2.add(m2, must, JOBS["must"], runner=None), TypeError),
      "TypeError")
check("required must be a bool",
      raises(lambda: q2.add(m2, must, JOBS["must"], required=1), TypeError), "TypeError")
check("  nothing registered by those", "must" in m2.tools, False)
check("another job under a held name refused, even with replace=True",
      raises(lambda: q2.add(m2, add, Job("other"), replace=True), ValueError), "ValueError")
check("the same job again with replace=True is fine",
      q2.add(m2, add, JOBS["add"], replace=True) is JOBS["add"], True)
m_other = MCP("r3", "1")
check("one runner serves one MCP", raises(lambda: q2.add(m_other, must, JOBS["must"]),
                                          ValueError), "ValueError")
check("  and the second MCP got no tool", "must" in m_other.tools, False)
check("a Context parameter is refused (by mcp.tool)",
      raises(lambda: q2.add(m2, with_ctx, Job("ctx")), ValueError), "ValueError")
check("  and leaves nothing held: the name takes another job after",
      q2.add(m2, must, Job("another"), name="with_ctx").name, "another")
q3, m3b = FakeQueue(secret=SECRET), MCP("b", "1")
check("a failed first add does not bind the runner to that MCP",
      (raises(lambda: q3.add(MCP("a", "1"), with_ctx, Job("c")), ValueError),
       q3.add(m3b, add, JOBS["add"]) is JOBS["add"]), ("ValueError", True))
check("a bad tool name is refused", raises(lambda: q3.add(m3b, must, Job("n"), name="no spaces"),
                                           ValueError), "ValueError")
check("  and leaves nothing held", q3.add(m3b, must, Job("m"), name="ok_name").name, "m")


class ByName(FakeQueue):
    def same_job(self, a, b):
        return a.name == b.name


m4, q4 = MCP("r4", "1"), ByName(secret=SECRET)
q4.add(m4, add, Job("x"))
check("same_job decides: an equal job under the same name is accepted",
      q4.add(m4, add, Job("x"), replace=True).name, "x")
check("  and a different one refused", raises(lambda: q4.add(m4, add, Job("y"), replace=True),
                                              ValueError), "ValueError")
check("two runners on one MCP are fine",
      FakeQueue(secret=OLD).add(m4, must, Job("w")).name, "w")


class Racer(FakeQueue):
    def same_job(self, a, b):
        time.sleep(0.01)                     # widen the window between check and register
        return a is b


racer, rm = Racer(secret=SECRET), MCP("race", "1")
racer.add(rm, add, JOBS["add"])
errs = []


def race(job):
    try:
        racer.add(rm, add, job, replace=True)
    except ValueError:
        errs.append(job)


threads = [threading.Thread(target=race, args=(Job(f"j{i}"),)) for i in range(8)]
for th in threads:
    th.start()
for th in threads:
    th.join()
check("concurrent adds of other jobs under a held name: all refused", len(errs), 8)


# ═════════════════════════════════════════════════════════════════════════════
def suite(kind, make):
    T = f"[{kind}] "
    Srv = Server if kind == "WSGI" else ASGIServer
    mcp, q = build(others=True)
    app = Srv(mcp, task_poll=1.0, tasks=MemoryTaskStore())
    c = make(app)
    SCHEMA_SEEN[0], SCHEMA_BAD[:] = 0, []

    print(f"{T}registration over the wire")
    control = MCP("queue", "1")
    for fn in (add, boom, when, whoami, word, stamp):
        control.tool(fn, task=True)
    control.tool(must, task="required")
    control.tool(plain)
    control.tool(local, task=True)
    got = {x["name"]: x for x in result(rpc(c, "tools/list"))["tools"]}
    want = {x["name"]: x for x in
            result(rpc(make(Srv(control, tasks=MemoryTaskStore())), "tools/list"))["tools"]}
    check(T + "tools/list names match a control registered with mcp.tool(task=...)",
          sorted(got), sorted(want))
    check(T + "  and every entry is what mcp.tool would list", got, want)
    m_named, q_named = MCP("named", "1"), FakeQueue(secret=SECRET)
    q_named.add(m_named, add, Job("named"), name="sum_it", title="Sums")
    c_named = make(Srv(m_named))
    lst = {x["name"]: x for x in result(rpc(c_named, "tools/list"))["tools"]}
    check(T + "mcp.tool options pass through (name=, title=)",
          (sorted(lst), lst.get("sum_it", {}).get("title")), (["sum_it"], "Sums"))
    call(c_named, "sum_it", {"a": 1, "b": 2})
    check(T + "  and enqueue gets the registered name", [x[1] for x in q_named.calls], ["sum_it"])
    first = Job("first")
    m_dup, q_dup = MCP("dup", "1"), FakeQueue(secret=SECRET)
    q_dup.add(m_dup, add, first)
    check(T + "a held name refused for another job", raises(
        lambda: q_dup.add(m_dup, add, Job("second"), replace=True), ValueError), "ValueError")
    call(make(Srv(m_dup)), "add", {"a": 1, "b": 1})
    check(T + "  and enqueue still gets the first job", [x[2] for x in q_dup.calls], [first])

    print(f"{T}start: enqueue, then a 'queued' handle, no lookup")
    q.calls[:] = []
    h = call(c, "add", {"a": 2, "b": 3})
    tid = h["taskId"]
    check(T + "a task handle, working, 'queued'",
          (h.get("resultType"), h.get("status"), h.get("statusMessage")),
          ("task", "working", "queued"))
    check(T + "enqueue called once, with the tool, its job, and the client's arguments",
          [x[:4] for x in q.calls], [("enqueue", "add", JOBS["add"], {"a": 2, "b": 3})])
    check(T + "  on a pool thread", q.calls[0][4].startswith("micromcp-worker"), True)
    check(T + "ttlMs is max_age", h.get("ttlMs"), 86400 * 1000)
    check(T + "createdAt equals lastUpdatedAt", h["createdAt"], h["lastUpdatedAt"])
    check(T + "CreateTaskResult fits the schema", valid("CreateTaskResult", h), [])
    pay, issued = q._tokens().read(tid, time.time())
    check(T + "the ID is a token over j, o, t", sorted(pay), ["j", "o", "t"])
    check(T + "  j is the queue's job ID, t the tool, o None without auth",
          (pay["j"] in q.jobs, pay["t"], pay["o"]), (True, "add", None))
    check(T + "  issued at createdAt", iso(issued), h["createdAt"])
    check(T + "the ID fits the Mcp-Name header",
          (len(tid) <= 2048, all(33 <= ord(ch) <= 126 for ch in tid)), (True, True))
    q.calls[:] = []
    nothing = rpc(c, "tools/call", {"name": "add", "arguments": {"a": "two", "b": 3}})
    check(T + "bad arguments never become a job",
          ((result(nothing) or {}).get("resultType"), q.kinds()), ("complete", []))
    check(T + "an unknown tool never becomes a job",
          (error(rpc(c, "tools/call", {"name": "nosuch", "arguments": {}}))[1], q.kinds()),
          (-32602, []))

    print(f"{T}the table of 13.3, row by row")
    q.calls[:] = []
    g = result(get(c, tid))
    check(T + "queued: working, 'queued'", (g["status"], g.get("statusMessage")),
          ("working", "queued"))
    check(T + "  lookup got the tool, its job, and the job ID",
          [x[:4] for x in q.calls], [("lookup", "add", JOBS["add"], pay["j"])])
    check(T + "  on a pool thread", q.calls[0][4].startswith("micromcp-worker"), True)
    check(T + "GetTaskResult (working) fits the schema", valid("GetTaskResult", g), [])
    q.set(tid, JobState("queued", message="third in line"))
    check(T + "queued with a message: the message",
          result(get(c, tid)).get("statusMessage"), "third in line")
    q.set(tid, JobState("running"))
    g = result(get(c, tid))
    check(T + "running: working, 'running'", (g["status"], g.get("statusMessage")),
          ("working", "running"))
    q.set(tid, JobState("running", message="40%"))
    check(T + "running with a message: the message", result(get(c, tid)).get("statusMessage"),
          "40%")
    q.set(tid, JobState("running", message=""))
    check(T + "running with an empty message: the default",
          result(get(c, tid)).get("statusMessage"), "running")
    later = issued + 5.25
    q.set(tid, JobState("running", updated=later))
    check(T + "updated after creation: lastUpdatedAt", result(get(c, tid))["lastUpdatedAt"],
          iso(later))
    q.set(tid, JobState("running", updated=issued - 100))
    check(T + "updated before creation (another clock): never before createdAt",
          result(get(c, tid))["lastUpdatedAt"], h["createdAt"])
    q.set(tid, JobState("done", value={"sum": 5}, updated=later))
    g = result(get(c, tid))
    check(T + "done: completed", g["status"], "completed")
    check(T + "  result is core.tool_result(tool, value)", g["result"],
          app.tool_result("add", {"sum": 5}))
    check(T + "  structuredContent", g["result"]["structuredContent"], {"sum": 5})
    check(T + "  no statusMessage, no error", ("statusMessage" in g, "error" in g), (False, False))
    check(T + "  lastUpdatedAt from the state", g["lastUpdatedAt"], iso(later))
    check(T + "  ttlMs still max_age", g["ttlMs"], 86400 * 1000)
    check(T + "GetTaskResult (completed) fits the schema", valid("GetTaskResult", g), [])
    hw = call(c, "word", {"w": "hey"})
    q.set(hw["taskId"], JobState("done", value="HEY"))
    g = result(get(c, hw["taskId"]))
    check(T + "done for a str-returning tool: what an inline call answers",
          (g["status"], g["result"]["content"], g["result"].get("structuredContent")),
          ("completed", call(c, "word", {"w": "hey"}, declare=False)["content"],
           app.tool_result("word", "HEY").get("structuredContent")))
    hb = call(c, "boom", {"x": 1})
    q.set(hb["taskId"], JobState("failed", error="KeyError"))
    g = result(get(c, hb["taskId"]))
    check(T + "failed with error: completed, isError '<tool> failed: <error>'",
          (g["status"], g["result"]), ("completed", app.tool_error("boom failed: KeyError")))
    q.set(hb["taskId"], JobState("failed"))
    check(T + "failed without error: '<tool> failed'", result(get(c, hb["taskId"]))["result"],
          app.tool_error("boom failed"))
    hx = call(c, "add", {"a": 1})
    q.set(hx["taskId"], JobState("cancelled"))
    g = result(get(c, hx["taskId"]))
    check(T + "cancelled: cancelled, 'Cancelled'", (g["status"], g.get("statusMessage")),
          ("cancelled", "Cancelled"))
    check(T + "  no result", "result" in g, False)
    check(T + "GetTaskResult (cancelled) fits the schema", valid("GetTaskResult", g), [])
    hn = call(c, "add", {"a": 1})
    with q.lock:
        del q.jobs[q._tokens().read(hn["taskId"], time.time())[0]["j"]]
    check(T + "lookup returns None: not found", error(get(c, hn["taskId"])), NOT_FOUND)
    check(T + "  indistinguishable from an unknown ID", get(c, hn["taskId"])[1]["error"],
          get(c, "x" * 43)[1]["error"])
    check(T + "  and cancelling it is not found too", error(cancel(c, hn["taskId"])), NOT_FOUND)

    print(f"{T}a lookup that raises, or answers nonsense: 'status unavailable'")
    hu = call(c, "add", {"a": 7})
    mark, q.lookup_raises = len(CAPTURE.records), True
    try:
        reply = get(c, hu["taskId"])
    finally:
        q.lookup_raises = False
    g = result(reply) or {}
    check(T + "raises: 200, working, 'status unavailable'",
          (reply[0], g.get("status"), g.get("statusMessage")),
          (200, "working", "status unavailable"))
    check(T + "  createdAt, lastUpdatedAt, and ttlMs are the task's own",
          (g.get("createdAt"), g.get("lastUpdatedAt"), g.get("ttlMs")),
          (hu["createdAt"], hu["createdAt"], hu["ttlMs"]))
    check(T + "  a valid GetTaskResult", valid("GetTaskResult", g), [])
    check(T + "  logged, with the queue's exception", (logged(mark, "could not read the state"),
                                                         "SECRET-QUEUE-DETAIL" in log_text(mark)),
          (True, True))
    check(T + "  the detail is not in the response", "SECRET-QUEUE-DETAIL" in BODIES[-1], False)
    check(T + "  the token is not in the log", hu["taskId"] in log_text(mark), False)
    check(T + "  a forged ID is still not found", error(get(c, hu["taskId"][:-1] + "A"
                                                            if not hu["taskId"].endswith("A")
                                                            else hu["taskId"][:-1] + "B")),
          NOT_FOUND)
    for label, odd in (("an unknown state", JobState("exploded")),
                       ("not a JobState", {"state": "done"}),
                       ("a non-str message", JobState("running", message=5)),
                       ("a non-str error", JobState("failed", error=ValueError("x"))),
                       ("a non-number updated", JobState("running", updated="now")),
                       ("an infinite updated", JobState("running", updated=float("inf"))),
                       ("a non-str state", JobState(None))):
        mark, q.override = len(CAPTURE.records), odd
        try:
            g = result(get(c, hu["taskId"])) or {}
        finally:
            q.override = None
        check(T + f"{label}: working, 'status unavailable', logged",
              (g.get("status"), g.get("statusMessage"), logged(mark, "lookup returned")),
              ("working", "status unavailable", True))
    check(T + "once the queue answers again, the same ID reads",
          result(get(c, hu["taskId"])).get("statusMessage"), "queued")

    print(f"{T}IDs this runner did not issue: not found, no hook called")
    q.calls[:] = []
    now = time.time()
    other_salt = TaskTokens(SECRET, salt="another.salt").issue(
        {"j": pay["j"], "o": None, "t": "add"}, now)
    other_secret = TaskTokens("some-other-secret-entirely-not-ours").issue(
        {"j": pay["j"], "o": None, "t": "add"}, now)
    ghost = q._tokens().issue({"j": pay["j"], "o": None, "t": "ghost"}, now)
    # Tools the MCP holds that this runner does not: an ordinary tool, and an
    # in-process task tool.
    unheld = [q._tokens().issue({"j": pay["j"], "o": None, "t": n}, now)
              for n in ("plain", "local")]
    expired = q._tokens().issue({"j": pay["j"], "o": None, "t": "add"}, now - 86400 - 5)
    future = q._tokens().issue({"j": pay["j"], "o": None, "t": "add"}, now + 600)
    shapes = [q._tokens().issue(p, now) for p in (
        {"j": 5, "o": None, "t": "add"}, {"j": pay["j"], "o": 5, "t": "add"},
        {"j": pay["j"], "t": "add"}, {"j": pay["j"], "o": None, "t": "add", "x": 1})]
    for label, bad in (("garbage", "x" * 43), ("another salt", other_salt),
                       ("another secret", other_secret), ("tampered", tid[:-2] + (
                           "AA" if not tid.endswith("AA") else "BB")),
                       ("a tool this runner does not hold", ghost),
                       ("an ordinary tool of the MCP", unheld[0]),
                       ("an in-process task tool of the MCP", unheld[1]),
                       ("issued max_age + 5 s ago", expired),
                       ("issued 10 minutes in the future", future),
                       *((f"a payload of the wrong shape ({i})", s) for i, s in enumerate(shapes))):
        check(T + f"{label}: not found", error(get(c, bad)), NOT_FOUND)
        check(T + "  and on tasks/cancel", error(cancel(c, bad)), NOT_FOUND)
    check(T + "  and neither lookup nor stop was ever called", q.kinds(), [])
    check(T + "control: a token minted here for a held tool reads",
          result(get(c, q._tokens().issue({"j": pay["j"], "o": None, "t": "add"},
                                           time.time()))).get("status"), "completed")

    print(f"{T}the inline fallback")
    q.calls[:] = []
    r = call(c, "add", {"a": 4, "b": 4}, declare=False)
    check(T + "no extension: inline result, nothing enqueued",
          (r.get("resultType"), r.get("structuredContent"), q.kinds()),
          ("complete", {"sum": 8}, []))
    q.decline = True
    try:
        r = call(c, "add", {"a": 1, "b": 1})
    finally:
        q.decline = False
    check(T + "enqueue returns None: inline, with the extension declared",
          (r.get("resultType"), r.get("structuredContent"), q.kinds()),
          ("complete", {"sum": 2}, ["enqueue"]))
    q.calls[:] = []
    check(T + "required, no extension: -32021",
          error(rpc(c, "tools/call", {"name": "must", "arguments": {"x": 1}},
                    declare=False))[:2], (400, -32021))
    check(T + "  and nothing enqueued", q.kinds(), [])
    check(T + "required, declared: a task", call(c, "must", {"x": 1}).get("resultType"), "task")
    q.calls[:] = []
    hw = call(c, "when", {"day": "2026-03-04"})
    check(T + "arguments are the client's JSON values", q.calls[0][3], {"day": "2026-03-04"})
    check(T + "  inline too", call(c, "when", {"day": "2026-03-04"}, declare=False)
          ["content"][0]["text"], "str")
    q.decline = True
    try:
        r = call(c, "when", {"day": "2026-03-04"})
    finally:
        q.decline = False
    check(T + "  and when enqueue returns None", r["content"][0]["text"], "str")
    check(T + "  a handle", hw.get("resultType"), "task")
    sa = {"d": "2026-01-02", "n": 3, "tags": ["x", "y"]}
    q.calls[:] = []
    call(c, "stamp", sa)
    check(T + "a date, an int, and a list reach enqueue as the client's JSON", q.calls[0][3], sa)
    q.decline = True
    try:
        r = call(c, "stamp", sa)
    finally:
        q.decline = False
    check(T + "  run inline (enqueue said None) the function gets a str, an int, a list",
          r.get("structuredContent"), {"types": ["str", "int", "list"]})
    check(T + "  and undeclared too",
          call(c, "stamp", sa, declare=False).get("structuredContent"),
          {"types": ["str", "int", "list"]})

    print(f"{T}enqueue that fails, or answers nonsense: 500, nothing revealed")
    mark, q.enqueue_raises = len(CAPTURE.records), True
    try:
        reply = rpc(c, "tools/call", {"name": "add", "arguments": {"a": 1}})
    finally:
        q.enqueue_raises = False
    check(T + "enqueue raises: 500 Internal error", error(reply), INTERNAL)
    check(T + "  logged; the detail not in the response",
          (logged(mark, "failed to start"), "SECRET-QUEUE-DETAIL" in BODIES[-1]), (True, False))

    class Numeric(FakeQueue):
        def enqueue(self, tool, job, kwargs):
            return 12345
    mn, qn = build(Numeric(secret=SECRET))
    check(T + "enqueue returns a non-str: 500",
          error(rpc(make(Srv(mn)), "tools/call", {"name": "add", "arguments": {"a": 1}})),
          INTERNAL)

    print(f"{T}tasks/cancel calls stop; tasks/update is acknowledged")
    hc = call(c, "add", {"a": 9})
    jid = q._tokens().read(hc["taskId"], time.time())[0]["j"]
    q.calls[:] = []
    reply = cancel(c, hc["taskId"])
    check(T + "cancel: 200, a CancelTaskResult, no error",
          (reply[0], (result(reply) or {}).get("resultType"), "error" in reply[1]),
          (200, "complete", False))
    check(T + "  stop got the tool, its job, and the job ID",
          [x for x in q.calls if x[0] == "stop"], [("stop", "add", JOBS["add"], jid)])
    check(T + "  the task now reads cancelled", result(get(c, hc["taskId"]))["status"],
          "cancelled")
    q.calls[:] = []
    cancel(c, hc["taskId"])
    check(T + "cancel of a finished task: acknowledged, stop not called again",
          "stop" in q.kinds(), False)
    hd = call(c, "add", {"a": 3})
    q.set(hd["taskId"], JobState("done", value={"sum": 3}))
    q.calls[:] = []
    check(T + "cancel of a completed task: acknowledged",
          (result(cancel(c, hd["taskId"])) or {}).get("resultType"), "complete")
    check(T + "  without calling stop (12.2: only while working)", "stop" in q.kinds(), False)
    check(T + "  and completed stands", result(get(c, hd["taskId"]))["status"], "completed")
    check(T + "update: acknowledged",
          rpc(c, "tasks/update", {"taskId": hc["taskId"], "inputResponses": {}})[0], 200)
    check(T + "cancel of a forged ID: not found",
          error(cancel(c, "x" * 43)), NOT_FOUND)
    he = call(c, "add", {"a": 5})
    q.stop_raises = True
    try:
        reply = cancel(c, he["taskId"])
    finally:
        q.stop_raises = False
    check(T + "a stop that raises is still acknowledged",
          (reply[0], (result(reply) or {}).get("resultType")), (200, "complete"))
    check(T + "  stop was called", q.calls[-1][0], "stop")
    check(T + "  the exception text is not in the answer", "SECRET-QUEUE-DETAIL" in BODIES[-1],
          False)
    check(T + "  and the task still reads working", result(get(c, he["taskId"]))["status"],
          "working")
    mns, qns = build(NoStop(secret=SECRET))
    cns = make(Srv(mns))
    hs = call(cns, "add", {"a": 1})
    check(T + "the default stop: acknowledged", cancel(cns, hs["taskId"])[0], 200)
    check(T + "  and the work goes on", result(get(cns, hs["taskId"]))["status"], "working")

    print(f"{T}expiry")
    me, qe = build(FakeQueue(secret=SECRET, max_age=0.5))
    appe = Srv(me)
    ce = make(appe)
    before = time.time()
    he = call(ce, "add", {"a": 1})
    check(T + "ttlMs is max_age", he.get("ttlMs"), 500)
    # Read at the time the call was sent, not now: on a slow machine the half
    # second may already have passed, and the token would read as expired.
    created = qe._tokens().read(he["taskId"], before)[1]
    rec = qe.get(appe, he["taskId"], created + 0.499)
    check(T + "get just before max_age: the record", (type(rec).__name__, rec.status),
          ("TaskRecord", "working"))
    check(T + "  created, expires, deadline", (rec.created, rec.expires, rec.deadline),
          (created, created + 0.5, created + 0.5))
    check(T + "get at max_age: None", qe.get(appe, he["taskId"], created + 0.5), None)
    time.sleep(0.6)
    seen = len(qe.calls)
    check(T + "past max_age: not found", error(get(ce, he["taskId"])), NOT_FOUND)
    check(T + "  without a lookup", qe.kinds()[seen:], [])

    print(f"{T}owner binding")

    def authenticate(headers):
        tok = headers.get("authorization", "").removeprefix("Bearer ")
        return {"alice": {"sub": "alice"}, "bob": {"sub": "bob"}}.get(tok)
    mo, qo = build()
    co = make(Srv(mo, authenticate=authenticate))
    ho = call(co, "add", {"a": 1}, token="alice")
    check(T + "the token carries alice's key",
          qo._tokens().read(ho["taskId"], time.time())[0]["o"], json.dumps([None, "alice"]))
    check(T + "alice reads it", result(get(co, ho["taskId"], token="alice"))["taskId"],
          ho["taskId"])
    theirs = get(co, ho["taskId"], token="bob")
    check(T + "bob: not found", error(theirs), NOT_FOUND)
    check(T + "  indistinguishable from a forged ID", theirs[1]["error"],
          get(co, "x" * 43, token="bob")[1]["error"])
    check(T + "anonymous: not found", error(get(co, ho["taskId"])), NOT_FOUND)
    qo.calls[:] = []
    theirs = cancel(co, ho["taskId"], token="bob")
    check(T + "bob cannot cancel it",
          (error(theirs), "stop" in qo.kinds()), (NOT_FOUND, False))
    check(T + "  indistinguishable from cancelling a forged ID", theirs[1]["error"],
          cancel(co, "x" * 43, token="bob")[1]["error"])
    qo.set(ho["taskId"], JobState("done", value={"sum": 1}))
    check(T + "alice still gets her result",
          (result(get(co, ho["taskId"], token="alice")).get("result") or {}).get(
              "structuredContent"), {"sum": 1})
    qo.calls[:] = []
    call(co, "whoami", {"n": 2}, token="alice")
    check(T + "a Principal parameter is enqueued as is", qo.calls[0][3],
          {"n": 2, "p": {"sub": "alice"}})

    print(f"{T}rotation of secrets, and salts")
    shared: dict = {}
    m_old, q_old = build(FakeQueue(shared, secret=OLD))
    c_old = make(Srv(m_old))
    t_old = call(c_old, "add", {"a": 1})["taskId"]
    m_rot, q_rot = build(FakeQueue(shared, secret=[SECRET, OLD]))
    c_rot = make(Srv(m_rot))
    check(T + "secret=[new, old] reads an ID issued under the old one",
          result(get(c_rot, t_old)).get("status"), "working")
    t_new = call(c_rot, "add", {"a": 2})["taskId"]
    check(T + "  issues new IDs with the new one",
          (TaskTokens(SECRET).read(t_new, time.time()) is not None,
           TaskTokens(OLD).read(t_new, time.time())), (True, None))
    check(T + "  which a server with only the old one does not find",
          error(get(c_old, t_new)), NOT_FOUND)
    m_s, q_s = build(FakeQueue(shared, secret=OLD, salt="another.salt"))
    c_s = make(Srv(m_s))
    check(T + "same secret, another salt: not found", error(get(c_s, t_old)), NOT_FOUND)
    check(T + "  while that server reads its own",
          result(get(c_s, call(c_s, "add", {"a": 3})["taskId"])).get("status"), "working")

    print(f"{T}secret=None: secrets() on first use, once")

    class Lazy(FakeQueue):
        asked = 0

        def secrets(self):
            type(self).asked += 1
            time.sleep(0.02)
            return [SECRET, OLD]
    ml, ql = build(Lazy())
    check(T + "not asked at construction or registration", Lazy.asked, 0)
    cl = make(Srv(ml))
    hl = call(cl, "add", {"a": 1})
    check(T + "asked on the first start", Lazy.asked, 1)
    check(T + "  and signs with the first secret",
          TaskTokens(SECRET).read(hl["taskId"], time.time()) is not None, True)
    jl = TaskTokens(SECRET).read(hl["taskId"], time.time())[0]["j"]
    check(T + "  and verifies with the rest",
          result(get(cl, TaskTokens(OLD).issue({"j": jl, "o": None, "t": "add"}, time.time())))
          .get("status"), "working")
    errs = []

    def poll():
        try:
            result(get(cl, hl["taskId"]))
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    threads = [threading.Thread(target=poll) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    check(T + "eight concurrent polls later, still asked once", (Lazy.asked, errs), (1, []))
    Lazy.asked = 0

    class Racy(FakeQueue):
        asked = 0

        def secrets(self):
            type(self).asked += 1
            time.sleep(0.05)
            return SECRET
    mr, qr = build(Racy())
    ar = Srv(mr)
    tokens = TaskTokens(SECRET)
    probe = tokens.issue({"j": "x", "o": None, "t": "add"}, time.time())
    threads = [threading.Thread(target=qr.get, args=(ar, probe, time.time())) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    check(T + "eight concurrent first uses: secrets() called once", Racy.asked, 1)

    class Flaky(FakeQueue):
        asked = 0

        def secrets(self):
            type(self).asked += 1
            if type(self).asked == 1:
                raise RuntimeError("settings not ready")
            return SECRET
    mf, qf = build(Flaky())
    cf = make(Srv(mf))
    check(T + "secrets() raising: start is a 500",
          error(rpc(cf, "tools/call", {"name": "add", "arguments": {"a": 1}})), INTERNAL)
    check(T + "  without enqueueing (the signer comes first)", qf.kinds(), [])
    check(T + "  a failure is not cached: the next call works",
          call(cf, "add", {"a": 1}).get("resultType"), "task")

    mn2, qn2 = build(FakeQueue())         # no secret, no secrets()
    cn2 = make(Srv(mn2))
    mark = len(CAPTURE.records)
    check(T + "no secret and no secrets(): start is a 500",
          error(rpc(cn2, "tools/call", {"name": "add", "arguments": {"a": 1}})), INTERNAL)
    check(T + "  nothing enqueued", qn2.kinds(), [])
    check(T + "  the log says why", "pass secret=" in log_text(mark), True)
    check(T + "  get: not found", error(get(cn2, tid)), NOT_FOUND)
    check(T + "  inline still works", call(cn2, "add", {"a": 1}, declare=False)
          .get("structuredContent"), {"sum": 1})

    print(f"{T}close, with queue tasks outstanding")
    check(T + "closing the server raises nothing", raises(c.close, Exception), None)
    check(T + "  and closing it again is harmless (idempotent)", raises(app.close, Exception),
          None)
    check(T + f"all {SCHEMA_SEEN[0]} tasks/get and tasks/cancel results are schema-valid",
          SCHEMA_BAD[:3], [])
    print(f"{T}nothing secret in a response or a log line")
    leaks = [b for b in BODIES if "SECRET-" in b or "Traceback" in b]
    check(T + f"no queue detail in {len(BODIES)} responses", leaks, [])
    text = log_text()
    check(T + "no secret in the log", any(s in text for s in (SECRET, OLD)), False)
    # The core's own DEBUG line for a handed-over task names its ID, as it
    # does for in-process tasks; everything else, the runner's lines
    # included, must not.
    rest = "\n".join(FMT.format(r) for r in CAPTURE.records
                     if r.msg != "task %s handed to runner %s for tool %r")
    check(T + "no task ID this suite issued in the log (beyond the core's DEBUG line)",
          [x for x in (tid, hb["taskId"], hu["taskId"], ho["taskId"], t_old, t_new)
           if x in rest], [])


suite("WSGI", WsgiClient)
suite("ASGI", AsgiClient)


# ═════════════════════════════════════════════════════════════════════════════
# CeleryTasks (13.5) through the same runner, with a real worker in this process
CEL = {}
GATES = {}
RAN = set()
PUBLISHED = []                       # (task name, job id, kwargs) from after_task_publish
CELERY_DETAIL = "SECRET-CELERY-" + uuid.uuid4().hex     # must never reach a client


def gate(k):
    return GATES.setdefault(k, threading.Event())


def celery_env():
    """One Celery app, its tasks, and one worker thread, made on first use and
    reused by both transports. The worker runs a one-thread pool, so a gated
    job holds it and the next job waits its turn ("queued")."""
    if CEL:
        return CEL
    from celery import Celery
    from celery.contrib.testing.worker import start_worker
    from celery.signals import after_task_publish

    app = Celery("qwire", broker="memory://", backend="cache+memory://")
    app.conf.task_track_started = True
    app.conf.worker_hijack_root_logger = False
    nob = Celery("qwire_nob", broker="memory://")

    def on_publish(sender=None, headers=None, body=None, **kw):
        kwargs = body[1] if isinstance(body, (list, tuple)) and len(body) > 1 else None
        PUBLISHED.append((sender, (headers or {}).get("id"), kwargs))
    after_task_publish.connect(on_publish, weak=False)

    @app.task
    def c_add(a: int, b: int) -> dict:
        return {"sum": a + b}

    @app.task
    def c_gate(k: str) -> dict:
        gate(k).wait(60)             # the test sets it; this only guards against hanging
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_mark(k: str) -> dict:
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_boom(k: str) -> dict:
        raise ValueError(f"{CELERY_DETAIL} the database password is hunter2 ({k})")

    @app.task(queue="idle")
    def c_idle(k: str) -> dict:
        """Routed to a queue no worker consumes: stays PENDING."""
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_date(d: datetime.date) -> dict:
        return {"type": type(d).__name__, "value": str(d)}

    @app.task(ignore_result=True)
    def c_ignored(a: int) -> dict:
        return {"a": a}

    @app.task(bind=True)
    def c_bound(self, a: int) -> dict:
        return {"a": a}

    @nob.task(queue="nob")
    def c_nob(a: int) -> dict:
        return {"a": a}

    CEL.update(app=app, nob=nob, c_add=c_add, c_gate=c_gate, c_mark=c_mark, c_boom=c_boom,
               c_idle=c_idle, c_date=c_date, c_ignored=c_ignored, c_bound=c_bound, c_nob=c_nob)
    stack = contextlib.ExitStack()
    stack.enter_context(start_worker(app, perform_ping_check=False, loglevel="CRITICAL",
                                     pool="threads", concurrency=1, shutdown_timeout=10.0))
    CEL["stack"] = stack
    return CEL


def stop_celery():
    for g in GATES.values():
        g.set()
    if CEL.get("stack"):
        try:
            CEL["stack"].close()
        except Exception:  # noqa: BLE001 - shutting down the test worker
            traceback.print_exc()


def cstate(task, jid, want, timeout=60.0):
    """Celery's state of a job, once it is `want` (the deadline only guards
    against hanging)."""
    end = time.monotonic() + timeout
    while True:
        s = task.AsyncResult(jid).state
        if s == want or time.monotonic() > end:
            return s
        time.sleep(0.02)


def revoked_on_worker(jid, timeout=60.0):
    """Wait until the worker holds the revoke. It is a broadcast: open a gate
    only once the worker has it, or a queued job could start first on a slow
    machine."""
    from celery.worker import state as worker_state
    end = time.monotonic() + timeout
    while jid not in worker_state.revoked and time.monotonic() < end:
        time.sleep(0.02)


def celery_mcp(c, **kw):
    """An MCP with every Celery tool registered through one CeleryTasks."""
    jobs = CeleryTasks(secret=SECRET, **kw)
    mcp = MCP("celery-wire", "1")
    for n in ("c_add", "c_gate", "c_mark", "c_boom", "c_idle", "c_date"):
        jobs.tool(mcp)(c[n])
    return mcp, jobs


def c_start(client, task, name, args, **k):
    """Call a Celery tool as a task: (the handle, its task ID, the Celery job ID)."""
    n = len(PUBLISHED)
    h = call(client, name, args, **k)
    pub = [p for p in PUBLISHED[n:] if p[0] == task.name]
    return h, h.get("taskId"), (pub[-1][1] if pub else None)


def wait_for(client, tid, pred=lambda g: g.get("status") in ("completed", "failed", "cancelled")):
    """Poll tasks/get until pred(result) holds; returns the last result ({} on
    an error reply). Only the deadline guards against hanging."""
    end = time.monotonic() + 60
    while True:
        res = result(get(client, tid))
        if res is None or pred(res) or time.monotonic() > end:
            return res or {}
        time.sleep(0.02)


def call_result(res):
    """The CallToolResult part of a result: the envelope fields may differ
    between an inline answer and a task's inlined `result`."""
    return {k: v for k, v in (res or {}).items()
            if k not in ("resultType", "ttlMs", "cacheScope", "_meta")}


def text_of(res):
    return "".join(c.get("text", "") for c in (res or {}).get("content") or []
                   if isinstance(c, dict) and c.get("type") == "text")


def payload_of(res):
    """structuredContent, else the first text block parsed as JSON."""
    res = res or {}
    if "structuredContent" in res:
        return res["structuredContent"]
    try:
        return json.loads(text_of(res))
    except ValueError:
        return text_of(res)


def when_iso(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")) if isinstance(s, str) else None


def celery_registration():
    print("CeleryTasks: registration")
    c = celery_env()
    jobs = CeleryTasks(secret=SECRET)
    mcp = MCP("reg", "1")
    t = c["c_add"]
    check("tool(mcp)(task) returns the Celery task unchanged", jobs.tool(mcp)(t) is t, True)
    check("the tool is registered under the function's name", "c_add" in mcp.tools, True)
    check(".delay still works directly", t.delay(a=2, b=2).get(timeout=60), {"sum": 4})
    check(".apply_async still works directly",
          t.apply_async(kwargs={"a": 3, "b": 3}).get(timeout=60), {"sum": 6})

    def notatask(a: int) -> dict:
        return {"a": a}
    check("a plain function is refused",
          raises(lambda: jobs.tool(mcp)(notatask), Exception) is not None, True)
    check("  and not registered", "notatask" in mcp.tools, False)
    check("a bind=True task is refused",
          raises(lambda: jobs.tool(mcp)(c["c_bound"]), Exception) is not None, True)
    check("  and not registered", "c_bound" in mcp.tools, False)
    check("secret is required: CeleryTasks() is refused",
          raises(CeleryTasks, Exception) is not None, True)
    check("a short secret is refused", raises(lambda: CeleryTasks(secret="short"), ValueError),
          "ValueError")
    check("one CeleryTasks per MCP",
          raises(lambda: jobs.tool(MCP("x", "1"))(c["c_mark"]), Exception) is not None, True)
    check("required=True is accepted",
          raises(lambda: CeleryTasks(secret=SECRET).tool(MCP("y", "1"), required=True)(t),
                 Exception), None)
    check("mcp.tool options pass through (name=)",
          raises(lambda: jobs.tool(mcp, name="renamed_add", replace=False)(c["c_mark"]),
                 Exception), None)
    check("  registered under it", "renamed_add" in mcp.tools, True)


def celery_suite(kind, make):
    T = f"[{kind}] "
    Srv = Server if kind == "WSGI" else ASGIServer
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    cl = make(Srv(mcp))
    be = c["app"].backend
    since = len(BODIES)
    SCHEMA_SEEN[0], SCHEMA_BAD[:] = 0, []

    print(f"{T}CeleryTasks: call paths")
    mreq = MCP("req", "1")
    CeleryTasks(secret=SECRET).tool(mreq, required=True)(c["c_add"])
    creq = make(Srv(mreq))
    args = {"a": 4, "b": 5}
    h, tid, jid = c_start(cl, c["c_add"], "c_add", args)
    check(T + "declared: a handle", tid is not None, True)
    check(T + "  a valid CreateTaskResult", valid("CreateTaskResult", h), [])
    check(T + "  working, 'queued', ttlMs 86400000",
          (h.get("status"), h.get("statusMessage"), h.get("ttlMs")),
          ("working", "queued", 86_400_000))
    check(T + "exactly one Celery job was enqueued, with the JSON arguments as kwargs",
          [(p[0], p[2]) for p in PUBLISHED if p[1] == jid], [(c["c_add"].name, args)])
    res = wait_for(cl, tid)
    inline = call(cl, "c_add", args, declare=False)
    check(T + "SUCCESS: completed with the inline result",
          (res.get("status"), call_result(res.get("result"))),
          ("completed", call_result(inline)))
    lu, ca = when_iso(res.get("lastUpdatedAt")), when_iso(res.get("createdAt"))
    check(T + "  lastUpdatedAt (date_done) is between createdAt and now, in the right zone",
          lu is not None and ca is not None and ca <= lu and lu.timestamp() <= time.time() + 2,
          True)
    check(T + "  the job really ran on the worker", c["c_add"].AsyncResult(jid).state, "SUCCESS")
    n = len(PUBLISHED)
    r = call(cl, "c_add", args, declare=False)
    check(T + "undeclared: inline", r.get("structuredContent"), {"sum": 9})
    check(T + "  nothing enqueued", PUBLISHED[n:], [])
    check(T + "required=True, undeclared: -32021",
          error(rpc(creq, "tools/call", {"name": "c_add", "arguments": args},
                    declare=False))[:2], (400, -32021))
    check(T + "  nothing enqueued", PUBLISHED[n:], [])
    check(T + "required=True, declared: a handle",
          call(creq, "c_add", args).get("resultType"), "task")
    n = len(PUBLISHED)
    mn, mi = MCP("nob", "1"), MCP("ign", "1")
    CeleryTasks(secret=SECRET).tool(mn)(c["c_nob"])
    CeleryTasks(secret=SECRET).tool(mi)(c["c_ignored"])
    r = call(make(Srv(mn)), "c_nob", {"a": 1})
    check(T + "no result backend (DisabledBackend), declared: inline",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"a": 1}))
    r = call(make(Srv(mi)), "c_ignored", {"a": 2})
    check(T + "ignore_result=True, declared: inline",
          (r.get("resultType"), r.get("structuredContent")), ("complete", {"a": 2}))
    check(T + "  neither enqueued anything", PUBLISHED[n:], [])

    print(f"{T}CeleryTasks: the state table (13.5)")
    h, tid, jid = c_start(cl, c["c_idle"], "c_idle", {"k": "z"})
    check(T + "a job no worker takes: handle", (tid is not None, jid is not None), (True, True))

    def sm():
        g = result(get(cl, tid)) or {}
        return g.get("status"), g.get("statusMessage")
    check(T + "PENDING: working, 'queued'", sm(), ("working", "queued"))
    be.store_result(jid, None, "RECEIVED")
    check(T + "RECEIVED: working, 'queued'", sm(), ("working", "queued"))
    be.store_result(jid, None, "STARTED")
    check(T + "STARTED (stored): working, 'running'", sm(), ("working", "running"))
    be.store_result(jid, RuntimeError(CELERY_DETAIL), "RETRY",
                    traceback=f"Traceback {CELERY_DETAIL}")
    check(T + "RETRY: working, 'retrying'", sm(), ("working", "retrying"))
    be.store_result(jid, {"pct": 40}, "PROGRESSY")
    check(T + "a custom state: working, the state's name", sm(), ("working", "PROGRESSY"))
    be.store_result(jid, KeyError(CELERY_DETAIL), "FAILURE", traceback=f"Traceback {CELERY_DETAIL}")
    res = result(get(cl, tid)) or {}
    check(T + "FAILURE (stored): completed, isError, '<tool> failed: KeyError'",
          (res.get("status"), (res.get("result") or {}).get("isError"),
           text_of(res.get("result"))), ("completed", True, "c_idle failed: KeyError"))
    # Celery's key-value backends never overwrite SUCCESS, so each final
    # state below gets a job of its own.
    h, tid, jid = c_start(cl, c["c_idle"], "c_idle", {"k": "z"})
    be.store_result(jid, {"k": "z"}, "SUCCESS")
    res = result(get(cl, tid)) or {}
    inline = call(cl, "c_idle", {"k": "z"}, declare=False)
    check(T + "SUCCESS (stored): completed with the inline result",
          (res.get("status"), call_result(res.get("result"))),
          ("completed", call_result(inline)))
    h, tid, jid = c_start(cl, c["c_idle"], "c_idle", {"k": "y"})
    from celery.exceptions import TaskRevokedError
    be.store_result(jid, TaskRevokedError("revoked"), "REVOKED")
    check(T + "REVOKED (stored): cancelled, 'Cancelled'", sm(), ("cancelled", "Cancelled"))
    now = time.time()
    forged = TaskTokens(SECRET).issue({"j": "never-issued-" + uuid.uuid4().hex, "o": None,
                                       "t": "c_add"}, now)
    check(T + "a validly signed token for an unknown Celery ID reads queued (13.5: never None)",
          (result(get(cl, forged)) or {}).get("statusMessage"), "queued")
    check(T + "a token for a tool this CeleryTasks does not hold: not found",
          error(get(cl, TaskTokens(SECRET).issue({"j": jid, "o": None, "t": "nosuch"}, now))),
          NOT_FOUND)
    k = uuid.uuid4().hex
    h, tid, jid = c_start(cl, c["c_gate"], "c_gate", {"k": k})
    res = wait_for(cl, tid, pred=lambda g: g.get("statusMessage") == "running")
    check(T + "a real job held in STARTED: working, 'running'",
          (res.get("status"), res.get("statusMessage")), ("working", "running"))
    gate(k).set()
    res = wait_for(cl, tid)
    check(T + "  released: completed", (res.get("status"), payload_of(res.get("result"))),
          ("completed", {"k": k}))
    h, tid, jid = c_start(cl, c["c_boom"], "c_boom", {"k": "b"})
    res = wait_for(cl, tid)
    check(T + "a real FAILURE: completed, isError, text exactly 'c_boom failed: ValueError'",
          (res.get("status"), (res.get("result") or {}).get("isError"),
           text_of(res.get("result"))), ("completed", True, "c_boom failed: ValueError"))
    check(T + "  Celery did record the failure", c["c_boom"].AsyncResult(jid).state, "FAILURE")

    print(f"{T}CeleryTasks: cancel reaches Celery")
    ka, kb = uuid.uuid4().hex, uuid.uuid4().hex
    h, tida, jida = c_start(cl, c["c_gate"], "c_gate", {"k": ka})
    wait_for(cl, tida, pred=lambda g: g.get("statusMessage") == "running")
    h, tidb, jidb = c_start(cl, c["c_mark"], "c_mark", {"k": kb})
    # The only worker thread is held by the gated job, so this one cannot start.
    res = result(get(cl, tidb)) or {}
    check(T + "a job behind a busy worker: working, 'queued'",
          (res.get("status"), res.get("statusMessage")), ("working", "queued"))
    cr = cancel(cl, tidb)
    check(T + "tasks/cancel acknowledged", (cr[0], (result(cr) or {}).get("resultType")),
          (200, "complete"))
    revoked_on_worker(jidb)
    gate(ka).set()
    res = wait_for(cl, tida)
    check(T + "the running job finishes", res.get("status"), "completed")
    check(T + "Celery reports the cancelled job REVOKED", cstate(c["c_mark"], jidb, "REVOKED"),
          "REVOKED")
    res = wait_for(cl, tidb)
    check(T + "  and the MCP task reads cancelled", (res.get("status"), res.get("statusMessage")),
          ("cancelled", "Cancelled"))
    check(T + "  the cancelled job never ran", kb in RAN, False)

    print(f"{T}CeleryTasks: terminate= passes through to revoke")
    ctl = c["app"].control
    revokes = []

    def fake_revoke(*a, **kw):
        revokes.append((a, kw))
    ctl.revoke = fake_revoke
    try:
        for term in (True, False):
            mt, _ = celery_mcp(c, **({"terminate": True} if term else {}))
            ct = make(Srv(mt))
            revokes.clear()
            h, tid, jid = c_start(ct, c["c_idle"], "c_idle", {"k": "t"})
            cr = cancel(ct, tid)
            check(T + f"terminate={term}: cancel acknowledged",
                  (result(cr) or {}).get("resultType"), "complete")
            check(T + f"terminate={term}: revoke got the job ID",
                  [(a[0] if a else k.get("task_id")) for a, k in revokes], [jid])
            check(T + f"terminate={term}: revoke got terminate={term}",
                  [k.get("terminate", a[1] if len(a) > 1 else False) for a, k in revokes],
                  [term])
    finally:
        del ctl.revoke

    print(f"{T}CeleryTasks: a backend read that raises")
    cls = type(be)
    had = "get_task_meta" in cls.__dict__
    orig = cls.get_task_meta
    down = [False]

    def broken(self, *a, **kw):
        if down[0]:
            raise ConnectionError(f"backend down {CELERY_DETAIL}")
        return orig(self, *a, **kw)
    try:
        h, tid, jid = c_start(cl, c["c_idle"], "c_idle", {"k": "d"})
        check(T + "control: readable", (result(get(cl, tid)) or {}).get("statusMessage"), "queued")
        cls.get_task_meta = broken
        down[0] = True
        try:
            reply = get(cl, tid)
        finally:
            down[0] = False
    finally:
        if had:
            cls.get_task_meta = orig
        else:
            with contextlib.suppress(AttributeError):
                del cls.get_task_meta
    g = result(reply) or {}
    check(T + "backend raising: 200, working, 'status unavailable'",
          (reply[0], g.get("status"), g.get("statusMessage")),
          (200, "working", "status unavailable"))
    check(T + "  no exception text in the response", CELERY_DETAIL in BODIES[-1], False)

    print(f"{T}CeleryTasks: arguments are raw JSON")
    h, tid, jid = c_start(cl, c["c_date"], "c_date", {"d": "2026-01-02"})
    check(T + "the job's kwargs hold the date as a str",
          [p[2] for p in PUBLISHED if p[1] == jid], [{"d": "2026-01-02"}])
    res = wait_for(cl, tid)
    check(T + "on the worker the function gets a str", payload_of(res.get("result")),
          {"type": "str", "value": "2026-01-02"})
    r = call(cl, "c_date", {"d": "2026-01-02"}, declare=False)
    check(T + "inline the function gets a str too", payload_of(r),
          {"type": "str", "value": "2026-01-02"})

    check(T + f"all {SCHEMA_SEEN[0]} tasks/get and tasks/cancel results are schema-valid",
          SCHEMA_BAD[:3], [])
    mine = BODIES[since:]
    check(T + "no response holds an exception message, a password, or a traceback",
          [b[:80] for b in mine if CELERY_DETAIL in b or "hunter2" in b or "Traceback" in b], [])


if HAVE_CELERY:
    try:
        celery_registration()
        for label, Client in (("WSGI", WsgiClient), ("ASGI", AsgiClient)):
            try:
                celery_suite(label, Client)
            except Exception:  # noqa: BLE001 - one broken transport must not stop the rest
                FAIL += 1
                print(f"  FAIL  celery suite raised: [{label}]")
                print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
    finally:
        stop_celery()
else:
    print("CeleryTasks\n  SKIP  Celery is not installed")

# 13.6: packaging. Runs with or without Celery.
print("importing micromcp imports neither celery nor django")
_micromcp = sys.modules["micromcp"]
_f = pathlib.Path(_micromcp.__file__).resolve()
_root = _f.parent.parent if _f.name == "__init__.py" else _f.parent
_code = ("import sys, micromcp; from micromcp import CeleryTasks, DjangoTasks, QueueRunner, "
         "TaskTokens; print(micromcp.__file__); "
         "print(sorted(m for m in sys.modules if m.split('.')[0] in ('celery', 'django', "
         "'kombu')))")
_env = dict(os.environ, PYTHONPATH=str(_root) + os.pathsep + os.environ.get("PYTHONPATH", ""))
_p = subprocess.run([sys.executable, "-c", _code], capture_output=True, text=True, timeout=60,
                    env=_env, cwd=str(pathlib.Path(__file__).parent))
_lines = _p.stdout.strip().splitlines()
check("the subprocess ran", (_p.returncode, _p.stderr.strip()[-200:]), (0, ""))
check("  against the same micromcp", pathlib.Path(_lines[0]).resolve() if _lines else None, _f)
check("  and loaded no celery, kombu, or django module", _lines[1] if len(_lines) > 1 else None,
      "[]")


# ═════════════════════════════════════════════════════════════════════════════
print("wait=: a client that cannot take a task waits for the queue (django.md 10.3)")
for bad, exc in ((True, TypeError), ("5", TypeError), (0, ValueError), (-1, ValueError),
                 (float("nan"), ValueError), (float("inf"), ValueError)):
    check(f"wait={bad!r} refused", raises(lambda b=bad: FakeQueue(secret=SECRET, wait=b), exc),
          exc.__name__)
check("wait is exposed, as a float", (FakeQueue(secret=SECRET, wait=2).wait,
                                      FakeQueue(secret=SECRET).wait), (2.0, None))


def finish_next(q, state):
    """Play the worker: give the next job enqueued `state`. The deadline only
    keeps a lost job from leaving this thread behind for long."""
    n = len(q.jobs)

    def run():
        end = time.monotonic() + 60
        while len(q.jobs) <= n and time.monotonic() < end:
            time.sleep(0.01)
        with q.lock:
            for j in list(q.jobs.values())[n:]:
                j["state"] = state
    threading.Thread(target=run, daemon=True).start()


for label, Client, App in (("WSGI", WsgiClient, Server), ("ASGI", AsgiClient, ASGIServer)):
    # A wait far longer than any machine needs to enqueue and finish a job:
    # the call returns at the first poll after the job ends, so a long wait
    # costs nothing, and a short one would make a slow machine's answer the
    # timeout instead of the result.
    mcp, q = build(FakeQueue(secret=SECRET, wait=60))
    c = Client(App(mcp))
    finish_next(q, JobState("done", value={"sum": 5}))
    r = call(c, "add", {"a": 2, "b": 3}, declare=False)
    check(f"{label}: the queue's result, as an inline call answers it",
          (r.get("structuredContent"), r.get("resultType"), r.get("isError", False)),
          ({"sum": 5}, "complete", False))
    check(f"{label}:   enqueued, not run inline", q.kinds()[:1], ["enqueue"])
    finish_next(q, JobState("failed", error="KeyError"))
    r = call(c, "add", {"a": 1}, declare=False)
    check(f"{label}: a failed job is the isError a polling client reads",
          (r.get("isError"), r["content"][0]["text"]), (True, "add failed: KeyError"))
    r = call(c, "add", {"a": 1}, declare=True)
    check(f"{label}: a declaring client still gets a task handle", r.get("resultType"), "task")
    mcp, q = build(FakeQueue(secret=SECRET, wait=0.3))
    r = call(Client(App(mcp)), "add", {"a": 1}, declare=False)
    check(f"{label}: still running after wait: isError, and the job is not stopped",
          (r.get("isError"), r["content"][0]["text"], "stop" in q.kinds()),
          (True, "add is still running after 0.3 seconds; it was not stopped, and this "
                 "client cannot collect its result later", False))

logging.getLogger("micromcp").handlers.clear()
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
