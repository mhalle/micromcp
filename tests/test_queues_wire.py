"""Black-box tests for queue runners: TaskTokens, QueueRunner, CeleryTasks.

Written from section 13 of docs/design/tasks.md (with 12.2 for the runner
seam and 3 to 6 for the task behavior underneath), the ext-tasks v0.2.3
specification, and the vendored schema tests/schemas/tasks-v2.schema.json;
not from the implementation. Everything is imported from the root `micromcp`
package, because CI also runs this file against the one-file bundle.

    Part A  TaskTokens (13.2): pure unit checks.
    Part B  QueueRunner (13.3): a hand-driven in-memory queue, over the wire on
            both the WSGI `Server` and the `ASGIServer`.
    Part C  CeleryTasks (13.5): a real Celery worker inside this process
            (memory broker, in-memory cache backend). Skipped when Celery is
            not installed.

Each section runs on its own; an exception inside one is counted as one FAIL
named after the section, and the rest still run. "harness" sections check the
test machinery itself (the fake queue, the Celery worker fixture) against
nothing but Celery and the standard library, so they pass before the features
exist.

Assumptions where the design leaves room are marked ASSUMPTION.
"""
import asyncio
import base64
import contextlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import date, datetime

from jsonschema import Draft202012Validator

from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, ASGIServer, CeleryTasks, JobState,
                      MemoryTaskStore, QueueRunner, Server, TaskTokens)

try:
    import celery  # noqa: F401
    HAVE_CELERY = True
except ImportError:
    HAVE_CELERY = False

TASKS = "io.modelcontextprotocol/tasks"
EXT = {"extensions": {TASKS: {}}}
INVALID_PARAMS, MISSING_CAPABILITY = -32602, -32021
AUTO = object()
TERMINAL = ("completed", "failed", "cancelled")
MARKER = "SEKRIT-" + uuid.uuid4().hex          # must never reach a client
SECRET = "s" * 32 + "-queues-wire"
OTHER = "o" * 32 + "-queues-wire"
DAY = 86400.0

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


def info(msg):
    print(f"  INFO  {msg}")


def raises(fn, *a, **kw):
    """The exception `fn` raised, or None. NotImplementedError is returned as
    the class itself so a stub never reads as a deliberate refusal."""
    try:
        fn(*a, **kw)
    except NotImplementedError:
        return NotImplementedError
    except Exception as e:  # noqa: BLE001 - any refusal will do
        return e
    return None


def refused(fn, *a, **kw):
    """True when `fn` raised something other than NotImplementedError.
    ASSUMPTION: the design names no exception class for refusals."""
    e = raises(fn, *a, **kw)
    return e is not None and e is not NotImplementedError


# ── schema validation ────────────────────────────────────────────────────────
SCHEMA = json.loads((pathlib.Path(__file__).parent / "schemas" / "tasks-v2.schema.json")
                    .read_text())
_VALIDATORS = {}
SECTION_BAD = []          # schema failures of tasks/* results in the running section
SECTION_SEEN = [0]


def schema_errors(defname, obj):
    v = _VALIDATORS.get(defname)
    if v is None:
        v = _VALIDATORS[defname] = Draft202012Validator({**SCHEMA, "$ref": f"#/$defs/{defname}"})
    return [e.message[:200] for e in sorted(v.iter_errors(obj), key=lambda e: e.path)][:3]


def check_schema(label, defname, obj):
    return check(f"{label} validates as {defname}", schema_errors(defname, obj), [])


# ── transport drivers (copied from test_tasks_wire.py) ───────────────────────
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

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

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
    """An ASGI app on one long-lived event loop, with a lifespan startup."""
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
            except Exception:  # noqa: BLE001 - close may be idempotent-but-noisy
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)


def serve(kind, mcp, **opts):
    opts.setdefault("task_poll", 0.05)
    if kind == "wsgi":
        return WsgiDriver(Server(mcp, **opts))
    return AsgiDriver(ASGIServer(mcp, **opts))


_IDS = iter(range(1, 10 ** 9))
BODIES = []               # every response body of the running section, for leak greps


def call(drv, method, params=None, *, ext=True, name=AUTO, auth=None):
    """A modern request; `ext` declares the Tasks extension."""
    params = dict(params or {})
    params["_meta"] = {META_VER: PROTOCOL, META_CAPS: dict(EXT) if ext else {}}
    body = json.dumps({"jsonrpc": "2.0", "id": next(_IDS), "method": method,
                       "params": params}).encode()
    headers = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL,
               "Mcp-Method": method}
    if name is AUTO:
        v = params.get("taskId") if method.startswith("tasks/") else params.get("name")
        name = v if isinstance(v, str) else None
    if name is not None:
        headers["Mcp-Name"] = name
    if auth is not None:
        headers["Authorization"] = f"Bearer {auth}"
    r = drv.post(headers, body)
    BODIES.append(r.text)
    if method in ("tasks/get", "tasks/cancel") and r.result is not None:
        SECTION_SEEN[0] += 1
        d = "GetTaskResult" if method == "tasks/get" else "CancelTaskResult"
        errs = schema_errors(d, r.result)
        if errs:
            SECTION_BAD.append((method, r.result.get("status"), errs))
    return r


def tool(drv, tname, args=None, **kw):
    return call(drv, "tools/call", {"name": tname, "arguments": args or {}}, **kw)


def get(drv, tid, **kw):
    return call(drv, "tasks/get", {"taskId": tid}, **kw)


def cancel(drv, tid, **kw):
    return call(drv, "tasks/cancel", {"taskId": tid}, **kw)


def handle_of(r):
    res = r.result or {}
    return res.get("taskId") if res.get("resultType") == "task" else None


def wait_for(drv, tid, pred=lambda t: t.get("status") in TERMINAL, timeout=60.0, **kw):
    """Poll tasks/get until pred(result) holds; returns the last result ({}
    on an error reply). The timeout only guards against hanging."""
    end = time.monotonic() + timeout
    while True:
        r = get(drv, tid, **kw)
        res = r.result
        if res is None or pred(res) or time.monotonic() > end:
            return res or {}
        time.sleep(0.02)


def iso(s):
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def call_result(res):
    """The CallToolResult part of a result. ASSUMPTION (as in
    test_tasks_wire.py): the envelope fields may differ between an inline
    answer and a task's inlined `result`."""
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


def strip_id(err, tid):
    e = dict(err)
    if isinstance(e.get("message"), str) and tid:
        e["message"] = e["message"].replace(tid, "<id>")
    return e


def not_found(r):
    """(code, says "Task not found", result). The HTTP status is compared
    against an unknown ID's where it matters, not fixed here."""
    return (r.code, "Task not found" in str(r.error.get("message")), r.result)


NOT_FOUND = (INVALID_PARAMS, True, None)


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def contains(obj, want):
    """True when `want` (a dict) is `obj`, or appears anywhere inside it."""
    if obj == want:
        return True
    if isinstance(obj, dict):
        return any(contains(v, want) for v in obj.values())
    if isinstance(obj, list):
        return any(contains(v, want) for v in obj)
    return False


# ── sections ─────────────────────────────────────────────────────────────────
SECTIONS = []


def section(title, kinds=("wsgi", "asgi"), needs_celery=False):
    def deco(fn):
        SECTIONS.append((title, fn, kinds, needs_celery))
        return fn
    return deco


# ═════════════════════════════════════════════════════════════════════════════
# Part A: TaskTokens (13.2)
# ═════════════════════════════════════════════════════════════════════════════
T0 = 1_800_000_000.0
B64URL = re.compile(r"[A-Za-z0-9_-]+")


@section("A1. TaskTokens: round trip and token shape", kinds=("unit",))
def a_roundtrip(kind):
    t = TaskTokens(SECRET)
    p = {"j": "job-1", "o": "https://idp.one sub", "t": "build_report"}
    tok = t.issue(p, T0)
    check("issue returns a str", type(tok), str)
    check("read returns (payload, issued)", t.read(tok, T0 + 1), (p, T0))
    check("a second instance with the same secret and salt reads it",
          TaskTokens(SECRET).read(tok, T0 + 1), (p, T0))
    check("the token is <body>.<signature>", tok.count("."), 1)
    body, _, sig = tok.partition(".")
    check("body is base64url without padding", bool(B64URL.fullmatch(body)), True)
    check("signature is base64url without padding", bool(B64URL.fullmatch(sig)), True)
    check("no '=' padding anywhere", "=" in tok, False)
    check("ASSUMPTION: the signature is a full HMAC-SHA256 (32 bytes, 43 chars)",
          len(sig), 43)
    fancy = {"j": "é-ü-漢字", "o": None, "t": "x", "n": [1, 2.5, True, None], "d": {"k": "v"}}
    tok2 = t.issue(fancy, T0)
    check("non-ASCII and nested JSON round-trip", t.read(tok2, T0), (fancy, T0))
    check("... and the token stays ASCII-safe for a header",
          bool(re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", tok2)), True)
    tok3 = t.issue(p, T0 + 0.25)
    r = t.read(tok3, T0 + 1)
    check("ASSUMPTION: a fractional issue time comes back within 1 ms",
          r is not None and abs(r[1] - (T0 + 0.25)) < 1e-3, True)
    check("two tokens issued at different times differ", t.issue(p, T0) != t.issue(p, T0 + 1),
          True)
    try:
        dec = json.loads(b64d(body))
    except Exception as e:  # noqa: BLE001
        dec = repr(e)
    check("signed, not encrypted: the body decodes to JSON holding the payload",
          contains(dec, p) or (isinstance(dec, dict) and all(dec.get(k) == v for k, v in p.items())),
          True)
    check("... and the issue time", str(int(T0)) in json.dumps(dec)
          if isinstance(dec, (dict, list)) else False, True)


@section("A2. TaskTokens: constructor validation, str and bytes secrets", kinds=("unit",))
def a_ctor(kind):
    for label, args, kw in [
        ("a 15-byte str secret", ("k" * 15,), {}),
        ("a 15-byte bytes secret", (b"k" * 15,), {}),
        ("an empty str secret", ("",), {}),
        ("an empty list", ([],), {}),
        ("a list holding one short secret", (["k" * 32, "short"],), {}),
        ("an int secret", (12345678901234567890,), {}),
        ("None as the secret", (None,), {}),
        ("a list holding an int", ([12345678901234567890],), {}),
        ("a non-str salt (int)", (SECRET,), {"salt": 5}),
        ("None as the salt", (SECRET,), {"salt": None}),
        ("a negative max_age", (SECRET,), {"max_age": -1}),
        ("a str max_age", (SECRET,), {"max_age": "60"}),
        ("None as max_age", (SECRET,), {"max_age": None}),
    ]:
        check(f"refused: {label}", refused(TaskTokens, *args, **kw), True)
    for label, kw in [("max_age=0", {"max_age": 0}), ("max_age=nan", {"max_age": float("nan")}),
                      ("max_age=inf", {"max_age": float("inf")}), ("salt=''", {"salt": ""})]:
        e = raises(TaskTokens, SECRET, **kw)
        info(f"{label}: {'refused (' + type(e).__name__ + ')' if e else 'accepted'}"
             " (the design does not say)")
    for label, s in [("a 32-byte str", "k" * 32), ("32 bytes", b"k" * 32),
                     ("a list of str and bytes", ["k" * 32, b"j" * 32]),
                     ("a tuple? no: a one-item list", ["k" * 32])]:
        e = raises(TaskTokens, s)
        check(f"accepted: {label}", e, None)
    a, b = TaskTokens("k" * 32), TaskTokens(b"k" * 32)
    p = {"j": "1"}
    check("str and bytes secrets both work", (a.read(a.issue(p, T0), T0), b.read(b.issue(p, T0), T0)),
          ((p, T0), (p, T0)))
    check("ASSUMPTION: a str secret is its UTF-8 bytes (str and bytes forms interoperate)",
          b.read(a.issue(p, T0), T0), (p, T0))
    c = TaskTokens("k" * 32, salt="micromcp.tasks", max_age=DAY)
    check("the defaults are salt='micromcp.tasks', max_age=86400",
          (c.read(a.issue(p, T0), T0 + DAY - 1), a.read(c.issue(p, T0), T0 + DAY)),
          ((p, T0), None))


@section("A3. TaskTokens: rotation and salts", kinds=("unit",))
def a_rotation(kind):
    new, old = "n" * 32 + "-new", "o" * 32 + "-old"
    p = {"j": "job", "o": None, "t": "x"}
    old_tok = TaskTokens(old).issue(p, T0)
    both = TaskTokens([new, old])
    check("a list verifies a token from its second secret", both.read(old_tok, T0), (p, T0))
    tok = both.issue(p, T0)
    check("the first secret signs", TaskTokens(new).read(tok, T0), (p, T0))
    check("... the second does not", TaskTokens(old).read(tok, T0), None)
    check("once the old secret is removed, its token no longer reads",
          TaskTokens([new]).read(old_tok, T0), None)
    check("bytes and str mixed in one list", TaskTokens([new.encode(), old]).read(old_tok, T0),
          (p, T0))
    a, b = TaskTokens(new, salt="one"), TaskTokens(new, salt="two")
    check("a token made under one salt never reads under another", b.read(a.issue(p, T0), T0),
          None)
    check("... nor under the default salt", TaskTokens(new).read(a.issue(p, T0), T0), None)
    check("... but reads under its own", a.read(a.issue(p, T0), T0), (p, T0))
    check("a different secret never reads it", TaskTokens(old).read(TaskTokens(new).issue(p, T0), T0),
          None)


@section("A4. TaskTokens: expiry and future dating", kinds=("unit",))
def a_expiry(kind):
    t = TaskTokens(SECRET, max_age=100.0)
    p = {"j": "e"}
    tok = t.issue(p, T0)
    check("read at the issue time", t.read(tok, T0), (p, T0))
    check("read just before max_age", t.read(tok, T0 + 99.999), (p, T0))
    check("expired at exactly max_age (issued + max_age <= now)", t.read(tok, T0 + 100.0), None)
    check("expired after max_age", t.read(tok, T0 + 150), None)
    check("a longer max_age elsewhere still reads it",
          TaskTokens(SECRET, max_age=1000.0).read(tok, T0 + 150), (p, T0))
    check("issued 59 s in the future: accepted", t.read(tok, T0 - 59), (p, T0))
    check("issued exactly 60 s in the future: accepted (only 'more than 60' is refused)",
          t.read(tok, T0 - 60), (p, T0))
    check("issued 60.5 s in the future: refused", t.read(tok, T0 - 60.5), None)
    check("issued an hour in the future: refused", t.read(tok, T0 - 3600), None)
    short = TaskTokens(SECRET, max_age=0.5)
    tok = short.issue(p, T0)
    check("a fractional max_age: just before", short.read(tok, T0 + 0.49), (p, T0))
    check("a fractional max_age: at it", short.read(tok, T0 + 0.5), None)


@section("A5. TaskTokens: tampering, truncation, splicing", kinds=("unit",))
def a_tamper(kind):
    t = TaskTokens(SECRET)
    p = {"j": "job-77", "o": "alice", "t": "build"}
    tok = t.issue(p, T0)
    body, _, sig = tok.partition(".")
    alpha = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

    def flip(c):                       # change the top bit of the 6-bit value
        return alpha[alpha.index(c) ^ 32]
    accepted = []
    for i, c in enumerate(tok):
        if c == ".":
            continue
        bad = tok[:i] + flip(c) + tok[i + 1:]
        if t.read(bad, T0) is not None:
            accepted.append(i)
    check(f"every one of {len(tok) - 1} single-character changes is refused", accepted, [])
    # The low bits of the last character of an unpadded base64 string can be
    # padding bits; a decoder that ignores them accepts a different string.
    loose = [w for w, s in (("body", body), ("signature", sig))
             if t.read((s[:-1] + alpha[alpha.index(s[-1]) ^ 1] + "." + sig) if w == "body"
                       else (body + "." + s[:-1] + alpha[alpha.index(s[-1]) ^ 1]), T0)
             is not None]
    if loose:
        info(f"non-canonical base64 (low bits of the last char) still reads in: {loose}")
    for label, bad in [
        ("separator replaced with '_'", body + "_" + sig),
        ("separator replaced with '-'", body + "-" + sig),
        ("separator removed", body + sig),
        ("separator doubled", body + ".." + sig),
        ("an extra segment", tok + ".x"),
        ("a trailing dot", tok + "."),
        ("a leading dot", "." + tok),
        ("padding appended", tok + "=="),
        ("a char appended", tok + "A"),
        ("a char appended to the body", body + "A." + sig),
        ("last char dropped", tok[:-1]),
        ("first char dropped", tok[1:]),
        ("signature dropped", body + "."),
        ("body dropped", "." + sig),
        ("body only", body),
        ("signature only", sig),
        ("upper-cased", tok.upper()),
        ("reversed halves", sig + "." + body),
        ("surrounding whitespace", " " + tok + " "),
        ("a trailing newline", tok + "\n"),
    ]:
        check(f"refused: {label}", t.read(bad, T0), None)
    for k in range(0, len(tok), 7):
        if t.read(tok[:k], T0) is not None:
            check(f"truncated to {k} chars is refused", False, True)
    q = {"j": "job-78", "o": "bob", "t": "build"}
    tok2 = t.issue(q, T0)
    b2, _, s2 = tok2.partition(".")
    check("body of one with the signature of another", t.read(body + "." + s2, T0), None)
    check("... and the other way round", t.read(b2 + "." + sig, T0), None)
    forged = base64.urlsafe_b64encode(
        json.dumps(json.loads(b64d(body))).replace("job-77", "job-99").encode()).decode().rstrip("=")
    check("a re-encoded body with an edited job ID", t.read(forged + "." + sig, T0), None)
    check("the original still reads after all that", t.read(tok, T0), (p, T0))


@section("A6. TaskTokens: garbage never raises", kinds=("unit",))
def a_garbage(kind):
    t = TaskTokens(SECRET)
    good = t.issue({"j": "x"}, T0)
    raised, nonnull = [], []
    junk = [None, 0, 1, 1.5, True, [], {}, ["a.b"], {"a": "b"}, object(), b"", b"a.b",
            bytearray(b"a.b"), "", ".", "..", "...", "a", "a.", ".a", "a.b", "a.b.c",
            "=.=", "!!!.###", "x" * 100_000, ("A" * 50_000) + "." + ("B" * 50_000),
            "é.é", "漢字.漢字", "\x00.\x00", "\ud800.\udfff", "\n", "a\nb.c",
            base64.urlsafe_b64encode(b"not json at all").decode().rstrip("=") + ".AAAA",
            base64.urlsafe_b64encode(b'{"j": 1}').decode().rstrip("=") + "." + "A" * 43,
            base64.urlsafe_b64encode(b"\xff\xfe\xfd").decode().rstrip("=") + "." + "A" * 43,
            "%%%%." + "A" * 43, good.encode()]
    for j in junk:
        try:
            r = t.read(j, T0)
        except Exception as e:  # noqa: BLE001 - the point of the check
            raised.append((repr(j)[:40], type(e).__name__))
            continue
        if r is not None and not isinstance(j, bytes):
            nonnull.append(repr(j)[:40])
    check(f"read() never raises on {len(junk)} kinds of garbage", raised, [])
    check("... and returns None for all of them (a valid token as bytes aside)", nonnull, [])
    try:
        r = t.read(good.encode(), T0)
        info(f"a valid token passed as bytes reads as {'None' if r is None else 'the payload'}")
    except Exception:  # noqa: BLE001
        pass
    for now in (float("nan"), float("inf"), -1.0, 0):
        e = raises(t.read, good, now)
        if e is not None:
            info(f"read(good, now={now!r}) raised {e!r} (a caller bug, not a bad token)")


# ═════════════════════════════════════════════════════════════════════════════
# Part B: QueueRunner (13.3) through a hand-driven fake queue
# ═════════════════════════════════════════════════════════════════════════════
class Job:
    """What the fake adapter 'enqueues' for a tool: an opaque object."""

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"<Job {self.name}>"


class FakeQueueMixin:
    """The four hooks over an in-memory queue whose job states the test sets
    by hand. Kept separate from QueueRunner so the harness section can prove
    the bookkeeping on its own."""

    def _fake_init(self, jobs=None):
        self.fake_jobs = {} if jobs is None else jobs          # job_id -> JobState
        self.fake_enqueued, self.fake_lookups, self.fake_stops = [], [], []
        self.fake_inline_tools, self.fake_lookup_raises, self.fake_stop_raises = set(), set(), set()
        self.fake_lock = threading.Lock()

    def enqueue(self, tool, job, kwargs):
        with self.fake_lock:
            self.fake_enqueued.append((tool, job, json.loads(json.dumps(kwargs))))
            if tool in self.fake_inline_tools:
                return None
            jid = f"job-{uuid.uuid4().hex[:12]}"
            self.fake_jobs[jid] = JobState("queued")
            return jid

    def lookup(self, tool, job, job_id):
        with self.fake_lock:
            self.fake_lookups.append((tool, job, job_id))
        if job_id in self.fake_lookup_raises:
            raise RuntimeError(f"queue down {MARKER}")
        return self.fake_jobs.get(job_id)

    def stop(self, tool, job, job_id):
        with self.fake_lock:
            self.fake_stops.append((tool, job, job_id))
        if job_id in self.fake_stop_raises:
            raise RuntimeError(f"cannot stop {MARKER}")


class FakeQueue(FakeQueueMixin, QueueRunner):
    def __init__(self, *, jobs=None, **kw):
        self._fake_init(jobs)
        super().__init__(**kw)


class SecretFake(FakeQueue):
    """No secret= given: the secret comes from the secrets() hook."""

    def __init__(self, provided, **kw):
        self.fake_provided = provided
        super().__init__(secret=None, **kw)

    def secrets(self):
        return self.fake_provided


SEEN = {}


def add(a: int, b: int) -> dict:
    """Adds two numbers."""
    return {"sum": a + b}


def must(a: int) -> dict:
    """Only ever a task."""
    return {"a": a}


def stamp(d: date, n: int, tags: list[str], k: str = "") -> dict:
    """Records what types arrived."""
    SEEN[k] = (type(d).__name__, type(n).__name__, type(tags).__name__)
    return {"d": str(d), "type": type(d).__name__}


def word(w: str) -> str:
    """Shouts."""
    return w.upper()


def plain(a: int) -> dict:
    """An ordinary tool."""
    return {"a": a}


def local(a: int) -> dict:
    """An in-process task tool."""
    return {"a": a}


def fake_mcp(runner=None, jobs=None, **rkw):
    """An MCP with four runner tools (add, must, stamp, word), an ordinary
    tool (plain) and an in-process task tool (local)."""
    runner = runner if runner is not None else FakeQueue(secret=SECRET, jobs=jobs, **rkw)
    mcp = MCP("queues-wire", "1")
    job = {n: Job(n) for n in ("add", "must", "stamp", "word")}
    runner.add(mcp, add, job["add"])
    runner.add(mcp, must, job["must"], required=True)
    runner.add(mcp, stamp, job["stamp"])
    runner.add(mcp, word, job["word"])
    mcp.tool(plain)
    mcp.tool(local, task=True)
    return mcp, runner, job


def start(drv, runner, name, args, **kw):
    """Call a runner tool as a task: (reply, taskId, the fake's job ID)."""
    before = set(runner.fake_jobs)
    r = tool(drv, name, args, **kw)
    new = [j for j in runner.fake_jobs if j not in before]
    return r, handle_of(r), (new[-1] if new else None)


@section("B0. harness: the fake queue's bookkeeping", kinds=("unit",))
def b_harness(kind):
    class Bare(FakeQueueMixin):
        pass
    q = Bare()
    q._fake_init()
    j = Job("t")
    jid = q.enqueue("t", j, {"a": 1})
    check("enqueue records (tool, job, kwargs) and returns a job ID",
          (q.fake_enqueued, isinstance(jid, str)), ([("t", j, {"a": 1})], True))
    check("a new job is queued", q.lookup("t", j, jid).state, "queued")
    q.fake_jobs[jid] = JobState("done", value={"x": 1})
    check("lookup reports what the test set", (q.lookup("t", j, jid).state,
                                               q.lookup("t", j, jid).value), ("done", {"x": 1}))
    check("lookup of an unknown ID is None", q.lookup("t", j, "nope"), None)
    check("every lookup is recorded", len(q.fake_lookups), 4)
    q.fake_inline_tools.add("t")
    check("enqueue for an inline tool returns None", q.enqueue("t", j, {}), None)
    q.fake_lookup_raises.add(jid)
    check("lookup can be made to raise", type(raises(q.lookup, "t", j, jid)).__name__,
          "RuntimeError")
    q.stop("t", j, jid)
    q.fake_stop_raises.add(jid)
    check("stop records and can be made to raise",
          (q.fake_stops[0], type(raises(q.stop, "t", j, jid)).__name__),
          (("t", j, jid), "RuntimeError"))
    s = JobState("failed", error="KeyError")
    check("JobState defaults", (s.value, s.message, s.updated, JobState("queued").error),
          (None, None, None, None))


@section("B1. QueueRunner.add: registration rules")
def b_register(kind):
    mcp, runner, job = fake_mcp()
    control = MCP("queues-wire", "1")
    control.tool(add, task=True)
    control.tool(must, task="required")
    control.tool(stamp, task=True)
    control.tool(word, task=True)
    control.tool(plain)
    control.tool(local, task=True)
    drv, cdrv = serve(kind, mcp, tasks=MemoryTaskStore()), serve(kind, control, tasks=MemoryTaskStore())
    try:
        got = {t["name"]: t for t in (call(drv, "tools/list").result or {}).get("tools", [])}
        want = {t["name"]: t for t in (call(cdrv, "tools/list").result or {}).get("tools", [])}
        check("tools/list names match a control registered with mcp.tool(task=...)",
              sorted(got), sorted(want))
        for n in ("add", "must", "stamp", "word"):
            check(f"tools/list entry for {n!r} is what mcp.tool would list", got.get(n), want.get(n))
    finally:
        drv.close()
        cdrv.close()

    m2 = MCP("opts", "1")
    r2 = FakeQueue(secret=SECRET)
    check("task= in the options is refused", refused(r2.add, m2, add, Job("a"), task=True), True)
    check("runner= in the options is refused",
          refused(r2.add, m2, add, Job("a"), runner=FakeQueue(secret=SECRET)), True)
    check("task=False is refused too", refused(r2.add, m2, add, Job("a"), task=False), True)
    check("... and nothing was registered by the refusals", "add" in m2.tools, False)
    r2.add(m2, add, Job("named"), name="sum_it", title="Sums")
    drv = serve(kind, m2)
    try:
        lst = {t["name"]: t for t in (call(drv, "tools/list").result or {}).get("tools", [])}
        check("mcp.tool options pass through (name=, title=)",
              (sorted(lst), (lst.get("sum_it") or {}).get("title")), (["sum_it"], "Sums"))
        r, tid, _ = start(drv, r2, "sum_it", {"a": 1, "b": 2})
        check("... and enqueue gets the registered name", [e[0] for e in r2.fake_enqueued], ["sum_it"])
    finally:
        drv.close()

    other = MCP("other", "1")
    check("one runner serves one MCP: adding to a second MCP is refused",
          refused(runner.add, other, plain, Job("p")), True)
    check("... and the second MCP got no tool", "plain" in other.tools, False)

    a1 = Job("first")
    m3 = MCP("dup", "1")
    r3 = FakeQueue(secret=SECRET)
    r3.add(m3, add, a1)
    check("a name held for a different job is refused (even with replace=True)",
          refused(r3.add, m3, add, Job("second"), replace=True), True)
    check("ASSUMPTION: the same name for the same job is allowed (with replace=True, which "
          "mcp.tool needs for any re-registration)", raises(r3.add, m3, add, a1, replace=True), None)
    check("two runners on one MCP are fine (one MCP, many runners is not refused)",
          raises(FakeQueue(secret=OTHER).add, m3, word, Job("w")), None)
    drv = serve(kind, m3)
    try:
        start(drv, r3, "add", {"a": 1, "b": 1})
        check("after the refused re-registration, enqueue still gets the first job",
              [e[1] for e in r3.fake_enqueued], [a1])
    finally:
        drv.close()


@section("B2. QueueRunner: call paths and the handle")
def b_paths(kind):
    mcp, runner, job = fake_mcp()
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        args = {"a": 2, "b": 3}
        r, tid, jid = start(drv, runner, "add", args)
        check("declared client: a task handle", (r.status, tid is not None), (200, True))
        res = r.result or {}
        check_schema("the handle", "CreateTaskResult", res)
        check("... working, 'queued'", (res.get("status"), res.get("statusMessage")),
              ("working", "queued"))
        check("... ttlMs is max_age in ms (default 86400 s)", res.get("ttlMs"), 86_400_000)
        check("enqueue got (tool, job, exactly the JSON arguments)", runner.fake_enqueued,
              [("add", job["add"], args)])
        check("start did not call lookup", runner.fake_lookups, [])
        check("ASSUMPTION: the task ID is the TaskTokens token for {j, o, t} under the "
              "runner's secret and the default salt",
              (TaskTokens(SECRET).read(tid, time.time()) or (None,))[0],
              {"j": jid, "o": None, "t": "add"})
        check("createdAt == lastUpdatedAt on the handle", res.get("createdAt"),
              res.get("lastUpdatedAt"))
        g = get(drv, tid)
        check("tasks/get right after: working, 'queued'",
              ((g.result or {}).get("status"), (g.result or {}).get("statusMessage")),
              ("working", "queued"))
        check("... same ttlMs", (g.result or {}).get("ttlMs"), 86_400_000)
        check("... lookup was called with (tool, job, job ID)", runner.fake_lookups[-1:],
              [("add", job["add"], jid)])

        n = len(runner.fake_enqueued)
        r = tool(drv, "add", args, ext=False)
        check("undeclared client: inline result", (r.result or {}).get("structuredContent"),
              {"sum": 5})
        check("... nothing enqueued", len(runner.fake_enqueued), n)
        r = tool(drv, "must", {"a": 1}, ext=False)
        check("required=True, undeclared: -32021", r.code, MISSING_CAPABILITY)
        check("... nothing enqueued", len(runner.fake_enqueued), n)
        r, tid, _ = start(drv, runner, "must", {"a": 1})
        check("required=True, declared: a handle", tid is not None, True)

        runner.fake_inline_tools.add("word")
        n = len(runner.fake_enqueued)
        r = tool(drv, "word", {"w": "hi"})
        inline = tool(drv, "word", {"w": "hi"}, ext=False)
        check("enqueue returning None: the call runs inline", (r.result or {}).get("resultType"),
              "complete")
        check("... enqueue was asked", runner.fake_enqueued[n:], [("word", job["word"], {"w": "hi"})])
        check("... with the same result an undeclared call gets", call_result(r.result),
              call_result(inline.result))

        a = {"d": "2026-01-02", "n": 3, "tags": ["x", "y"], "k": "q-" + kind}
        r, tid, jid = start(drv, runner, "stamp", a)
        check("a date parameter reaches enqueue as the JSON string", runner.fake_enqueued[-1][2], a)
        runner.fake_inline_tools.add("stamp")
        k2 = "i-" + kind
        r = tool(drv, "stamp", {**a, "k": k2})
        check("... and run inline (enqueue said None) the function gets a str",
              SEEN.get(k2), ("str", "int", "list"))
        k3 = "u-" + kind
        tool(drv, "stamp", {**a, "k": k3}, ext=False)
        check("... and undeclared too", SEEN.get(k3), ("str", "int", "list"))
        runner.fake_inline_tools.discard("stamp")
        n = len(runner.fake_enqueued)
        start(drv, runner, "stamp", {"d": "2026-01-02", "n": 3, "tags": []})
        info(f"an omitted defaulted argument: enqueue got {runner.fake_enqueued[-1][2]!r}")
        n = len(runner.fake_enqueued)
        r = tool(drv, "add", {"a": "two", "b": 3})
        check("bad arguments never become a job", (handle_of(r), len(runner.fake_enqueued) - n),
              (None, 0))
        r = tool(drv, "nosuch", {})
        check("an unknown tool never becomes a job", (r.code, len(runner.fake_enqueued) - n),
              (INVALID_PARAMS, 0))
    finally:
        drv.close()
    mcp, runner, job = fake_mcp(max_age=120.0)
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 1})
        check("max_age=120: ttlMs 120000 on the handle", (r.result or {}).get("ttlMs"), 120_000)
        runner.fake_jobs[jid] = JobState("done", value={"sum": 2})
        check("... and on the finished task (not extended)", (get(drv, tid).result or {}).get("ttlMs"),
              120_000)
    finally:
        drv.close()


@section("B3. QueueRunner: the lookup table (13.3)")
def b_states(kind):
    mcp, runner, job = fake_mcp()
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 2, "b": 3})
        created = iso((r.result or {}).get("createdAt"))

        def state(js):
            runner.fake_jobs[jid] = js
            g = get(drv, tid)
            return g, g.result or {}

        def sm(js):
            _, res = state(js)
            return res.get("status"), res.get("statusMessage")
        check("queued", sm(JobState("queued")), ("working", "queued"))
        check("queued with a message", sm(JobState("queued", message="3rd in line")),
              ("working", "3rd in line"))
        check("running", sm(JobState("running")), ("working", "running"))
        check("running with a message", sm(JobState("running", message="frame 4 of 9")),
              ("working", "frame 4 of 9"))

        g, res = state(JobState("running"))
        check("no updated given: lastUpdatedAt is createdAt", res.get("lastUpdatedAt"),
              res.get("createdAt"))
        c = created.timestamp()
        g, res = state(JobState("running", updated=c - 1000))
        lu = iso(res.get("lastUpdatedAt"))
        check("updated before created: lastUpdatedAt is never before createdAt",
              lu is not None and lu >= created, True)
        g, res = state(JobState("running", updated=c + 5))
        lu = iso(res.get("lastUpdatedAt"))
        check("updated given: lastUpdatedAt follows it (createdAt + 5 s)",
              lu is not None and abs((lu - created).total_seconds() - 5) < 0.01, True)
        check("... createdAt does not move", iso(res.get("createdAt")), created)

        inline = tool(drv, "add", {"a": 2, "b": 3}, ext=False)
        g, res = state(JobState("done", value={"sum": 5}, updated=c + 1))
        check("done: completed", res.get("status"), "completed")
        check("... the result is what an inline call answers", call_result(res.get("result")),
              call_result(inline.result))
        check("... no error", "error" in res, False)
        check("... lastUpdatedAt follows updated", iso(res.get("lastUpdatedAt")) is not None
              and abs((iso(res.get("lastUpdatedAt")) - created).total_seconds() - 1) < 0.01, True)

        r2, tid2, jid2 = start(drv, runner, "word", {"w": "hey"})
        runner.fake_jobs[jid2] = JobState("done", value="HEY")
        res2 = get(drv, tid2).result or {}
        check("done for a str-returning tool equals the inline answer",
              call_result(res2.get("result")), call_result(tool(drv, "word", {"w": "hey"},
                                                                ext=False).result))

        g, res = state(JobState("failed", error="KeyError"))
        check("failed with error: completed (not failed)", res.get("status"), "completed")
        check("... isError", (res.get("result") or {}).get("isError"), True)
        check("... text '<tool> failed: <error>'", text_of(res.get("result")),
              "add failed: KeyError")
        g, res = state(JobState("failed"))
        check("failed without error: text '<tool> failed'",
              (res.get("status"), (res.get("result") or {}).get("isError"),
               text_of(res.get("result"))), ("completed", True, "add failed"))
        g, res = state(JobState("cancelled"))
        check("cancelled: cancelled, 'Cancelled'", (res.get("status"), res.get("statusMessage")),
              ("cancelled", "Cancelled"))
        check("... no result", "result" in res, False)

        g, res = state(JobState("exploded"))
        check("an unknown state: HTTP 200, working, 'status unavailable'",
              (g.status, res.get("status"), res.get("statusMessage")),
              (200, "working", "status unavailable"))
        runner.fake_lookup_raises.add(jid)
        g, res = state(JobState("done", value={"sum": 5}))
        check("lookup raising: HTTP 200, working, 'status unavailable'",
              (g.status, res.get("status"), res.get("statusMessage")),
              (200, "working", "status unavailable"))
        check("... the exception text is nowhere in the response", MARKER in g.text, False)
        check("... nor 'Traceback'", "Traceback" in g.text, False)
        runner.fake_lookup_raises.discard(jid)

        runner.fake_jobs.pop(jid)
        g = get(drv, tid)
        unknown = get(drv, "C" * 43)
        check("lookup returning None: Task not found (-32602)", not_found(g), NOT_FOUND)
        check("... indistinguishable from an unknown ID",
              (g.status, strip_id(g.error, tid)), (unknown.status, strip_id(unknown.error, "C" * 43)))
        check("cancelling it: also Task not found", not_found(cancel(drv, tid)), NOT_FOUND)
        check("leak check: no response in this section holds the exception text",
              [b[:80] for b in BODIES if MARKER in b], [])
    finally:
        drv.close()


@section("B4. QueueRunner: tasks/cancel calls stop")
def b_cancel(kind):
    mcp, runner, job = fake_mcp()
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 1})
        runner.fake_jobs[jid] = JobState("running")
        c = cancel(drv, tid)
        check("cancel is acknowledged", (c.status, (c.result or {}).get("resultType")),
              (200, "complete"))
        if c.result is not None:
            check_schema("the acknowledgment", "CancelTaskResult", c.result)
        check("stop got (tool, job, job ID)", runner.fake_stops, [("add", job["add"], jid)])
        runner.fake_jobs[jid] = JobState("cancelled")
        res = get(drv, tid).result or {}
        check("once the queue says cancelled, the task reads cancelled",
              (res.get("status"), res.get("statusMessage")), ("cancelled", "Cancelled"))

        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 2})
        runner.fake_stop_raises.add(jid)
        c = cancel(drv, tid)
        check("a stop that raises is still acknowledged",
              (c.status, (c.result or {}).get("resultType")), (200, "complete"))
        check("... and stop was called", runner.fake_stops[-1], ("add", job["add"], jid))
        check("... the exception text is not in the answer", MARKER in c.text, False)
        check("... the task still reads", (get(drv, tid).result or {}).get("status"), "working")

        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 3})
        runner.fake_jobs[jid] = JobState("done", value={"sum": 4})
        n = len(runner.fake_stops)
        c = cancel(drv, tid)
        check("cancel of a finished task: acknowledged", (c.result or {}).get("resultType"),
              "complete")
        check("... without calling stop (12.2: only while working)", len(runner.fake_stops), n)
        check("... and completed stands", (get(drv, tid).result or {}).get("status"), "completed")

        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 4})
        n = len(runner.fake_stops)
        c = cancel(drv, tid)
        check("cancel of a queued job calls stop", runner.fake_stops[n:], [("add", job["add"], jid)])
        upd = call(drv, "tasks/update", {"taskId": tid, "inputResponses": {}})
        check("tasks/update on a runner task is acknowledged", (upd.result or {}).get("resultType"),
              "complete")
    finally:
        drv.close()


PRINCIPALS = {
    "alice": {"sub": "alice", "claims": {"iss": "https://idp.one"}},
    "bob": {"sub": "bob", "claims": {"iss": "https://idp.one"}},
}


def authenticate(headers):
    return PRINCIPALS.get((headers.get("authorization") or "").removeprefix("Bearer "))


@section("B5. QueueRunner: owner binding")
def b_owner(kind):
    mcp, runner, job = fake_mcp()
    drv = serve(kind, mcp, authenticate=authenticate, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 1}, auth="alice")
        check("alice gets a handle", tid is not None, True)
        payload = (TaskTokens(SECRET).read(tid, time.time()) or ({},))[0]
        check("the token carries an owner key (not None)", payload.get("o") is not None, True)
        check("alice reads it", (get(drv, tid, auth="alice").result or {}).get("status"), "working")
        unknown = "C" * 43
        n = len(runner.fake_stops)
        for method in ("tasks/get", "tasks/cancel"):
            theirs = call(drv, method, {"taskId": tid}, auth="bob")
            missing = call(drv, method, {"taskId": unknown}, auth="bob")
            check(f"{method} by bob: Task not found", not_found(theirs), NOT_FOUND)
            check("... indistinguishable from an unknown ID",
                  (theirs.status, strip_id(theirs.error, tid)),
                  (missing.status, strip_id(missing.error, unknown)))
        check("bob's cancel never reached stop", len(runner.fake_stops), n)
        check("anonymous: Task not found", not_found(get(drv, tid)), NOT_FOUND)
        runner.fake_jobs[jid] = JobState("done", value={"sum": 2})
        check("alice still gets her result",
              ((get(drv, tid, auth="alice").result or {}).get("result") or {}).get(
                  "structuredContent"), {"sum": 2})
    finally:
        drv.close()


@section("B6. QueueRunner: tokens it must not honor never reach lookup")
def b_foreign(kind):
    jobs = {}
    mcp, runner, job = fake_mcp(jobs=jobs)
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 1})
        now = time.time()

        def forge(tokens, t="add", j=jid, at=None):
            return tokens.issue({"j": j, "o": None, "t": t}, now if at is None else at)
        ctl = forge(TaskTokens(SECRET))
        good = check("control: a token made with the runner's secret and salt reads",
                     (get(drv, ctl).result or {}).get("status"), "working")
        if not good:
            info("the 'not found' checks below are vacuous until the control passes")
        n = len(runner.fake_lookups)
        for label, t in [
            ("a tool this runner does not hold ('plain')", forge(TaskTokens(SECRET), t="plain")),
            ("an in-process task tool ('local')", forge(TaskTokens(SECRET), t="local")),
            ("a tool nobody holds", forge(TaskTokens(SECRET), t="nosuch")),
            ("another secret", forge(TaskTokens(OTHER))),
            ("another salt", forge(TaskTokens(SECRET, salt="elsewhere"))),
            ("issued max_age + 5 s ago", forge(TaskTokens(SECRET), at=now - DAY - 5)),
            ("issued 10 minutes in the future", forge(TaskTokens(SECRET), at=now + 600)),
            ("a tampered real ID", tid[:-1] + ("A" if tid[-1] != "A" else "B")),
            ("garbage", "not-a-token"),
            ("a dot", "."),
        ]:
            check(f"{label}: Task not found", not_found(get(drv, t)), NOT_FOUND)
            check("... and on tasks/cancel", not_found(cancel(drv, t)), NOT_FOUND)
        check("lookup was never called for any of them", runner.fake_lookups[n:], [])
        check("stop was never called for any of them", runner.fake_stops, [])
        m2, r2, _ = fake_mcp(runner=FakeQueue(secret=OTHER, jobs=jobs))
        d2 = serve(kind, m2, tasks=MemoryTaskStore())
        try:
            _, tid2, _ = start(d2, r2, "add", {"a": 1, "b": 1})
        finally:
            d2.close()
        n = len(runner.fake_lookups)
        check("a real ID from another runner with another secret: not found",
              not_found(get(drv, tid2)), NOT_FOUND)
        check("... lookup not called", runner.fake_lookups[n:], [])
        m3, r3, _ = fake_mcp(runner=FakeQueue(secret=SECRET, salt="s2", jobs=jobs))
        d3 = serve(kind, m3, tasks=MemoryTaskStore())
        try:
            _, tid3, _ = start(d3, r3, "add", {"a": 1, "b": 1})
        finally:
            d3.close()
        check("a real ID from another runner with another salt: not found",
              not_found(get(drv, tid3)), NOT_FOUND)
        check("... lookup not called", runner.fake_lookups[n:], [])
    finally:
        drv.close()
    mcp, runner, job = fake_mcp(max_age=1.0)
    drv = serve(kind, mcp, tasks=MemoryTaskStore())
    try:
        r, tid, jid = start(drv, runner, "add", {"a": 1, "b": 1})
        check("max_age=1: ttlMs 1000", (r.result or {}).get("ttlMs"), 1000)
        check("... readable at once", (get(drv, tid).result or {}).get("status"), "working")
        time.sleep(1.1)
        n = len(runner.fake_lookups)
        check("... after max_age: Task not found", not_found(get(drv, tid)), NOT_FOUND)
        check("... without a lookup", runner.fake_lookups[n:], [])
    finally:
        drv.close()


@section("B7. QueueRunner: secret=None and the secrets() hook")
def b_secrets(kind):
    where = None
    try:
        q = FakeQueue(secret=None)
    except NotImplementedError:
        raise
    except Exception as e:  # noqa: BLE001
        where = f"construction ({type(e).__name__}: {e})"
    if where is None:
        m = MCP("nosecret", "1")
        e = raises(q.add, m, add, Job("a"))
        if e is NotImplementedError:
            raise NotImplementedError
        if e is not None:
            where = f"add ({type(e).__name__}: {e})"
        else:
            drv = serve(kind, m)
            try:
                r = tool(drv, "add", {"a": 1, "b": 1})
                if handle_of(r) is None and (r.status >= 500 or r.code is not None):
                    where = f"first use (HTTP {r.status}, {r.error.get('message')!r})"
                check("secret=None without secrets(): no task handle is ever issued",
                      handle_of(r), None)
                check("... and no job was enqueued unsigned", len(q.fake_enqueued) == 0 or
                      handle_of(r) is None, True)
            finally:
                drv.close()
    check("secret=None with no secrets() override fails clearly", where is not None, True)
    info(f"it fails at: {where}")

    new, old = "n" * 32 + "-rotated", "o" * 32 + "-retired"
    jobs = {}
    m_old, r_old, _ = fake_mcp(runner=FakeQueue(secret=old, jobs=jobs))
    m_new, r_new, _ = fake_mcp(runner=SecretFake([new, old], jobs=jobs))
    d_old, d_new = serve(kind, m_old, tasks=MemoryTaskStore()), serve(kind, m_new, tasks=MemoryTaskStore())
    try:
        _, tid_new, jid = start(d_new, r_new, "add", {"a": 2, "b": 2})
        check("secrets() override: a handle", tid_new is not None, True)
        jobs[jid] = JobState("done", value={"sum": 4})
        check("... and it completes", (get(d_new, tid_new).result or {}).get("status"), "completed")
        now = time.time()
        check("... signed by the first secret the hook returned",
              (TaskTokens(new).read(tid_new, now) is not None,
               TaskTokens(old).read(tid_new, now) is None), (True, True))
        _, tid_old, jid_old = start(d_old, r_old, "add", {"a": 1, "b": 1})
        check("rotation: a token from the retired secret still reads",
              (get(d_new, tid_old).result or {}).get("status"), "working")
        m_cut, r_cut, _ = fake_mcp(runner=SecretFake(new, jobs=jobs))
        d_cut = serve(kind, m_cut, tasks=MemoryTaskStore())
        try:
            check("... until the retired secret is dropped", not_found(get(d_cut, tid_old)),
                  NOT_FOUND)
        finally:
            d_cut.close()
    finally:
        d_old.close()
        d_new.close()


# ═════════════════════════════════════════════════════════════════════════════
# Part C: CeleryTasks (13.5) with a real in-process worker
# ═════════════════════════════════════════════════════════════════════════════
CEL = {}
GATES = {}
RAN = set()
PUBLISHED = []                       # (task name, job id, kwargs) from after_task_publish
CSECRET = "c" * 32 + "-celery-wire"


def gate(k):
    return GATES.setdefault(k, threading.Event())


def celery_env():
    """One Celery app, its tasks, and one worker thread, made on first use and
    reused by every Part C section. The worker runs a one-thread pool, so a
    gated job holds it and the next job waits its turn ("queued")."""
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
        gate(k).wait(8)
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_mark(k: str) -> dict:
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_boom(k: str) -> dict:
        raise ValueError(f"{MARKER} the database password is hunter2 ({k})")

    @app.task(queue="idle")
    def c_idle(k: str) -> dict:
        """Routed to a queue no worker consumes: stays PENDING."""
        RAN.add(k)
        return {"k": k}

    @app.task
    def c_date(d: date) -> dict:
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
    end = time.monotonic() + timeout
    while True:
        s = task.AsyncResult(jid).state
        if s == want or time.monotonic() > end:
            return s
        time.sleep(0.02)


def published(task, since):
    return [p for p in PUBLISHED[since:] if p[0] == task.name]


def celery_mcp(c, jobs=None, **kw):
    """An MCP with every Celery tool registered through one CeleryTasks."""
    jobs = jobs or CeleryTasks(secret=CSECRET, **kw)
    mcp = MCP("celery-wire", "1")
    for n in ("c_add", "c_gate", "c_mark", "c_boom", "c_idle", "c_date"):
        jobs.tool(mcp)(c[n])
    return mcp, jobs


def c_start(drv, task, name, args, **kw):
    """Call a Celery tool as a task: (reply, taskId, the Celery job ID)."""
    n = len(PUBLISHED)
    r = tool(drv, name, args, **kw)
    pub = published(task, n)
    return r, handle_of(r), (pub[-1][1] if pub else None)


@section("C0. harness: the Celery worker fixture", kinds=("unit",), needs_celery=True)
def c_harness(kind):
    c = celery_env()
    n = len(PUBLISHED)
    r = c["c_add"].delay(a=1, b=2)
    check("plain Celery: delay runs on the in-process worker", r.get(timeout=8), {"sum": 3})
    check("the publish signal saw it", [p[1] for p in published(c["c_add"], n)], [r.id])
    k = uuid.uuid4().hex
    a = c["c_gate"].apply_async(kwargs={"k": k})
    check("a gated job reads STARTED (task_track_started)", cstate(c["c_gate"], a.id, "STARTED"),
          "STARTED")
    k2 = uuid.uuid4().hex
    b = c["c_mark"].apply_async(kwargs={"k": k2})
    time.sleep(0.2)
    check("the next job waits behind it: PENDING", b.state, "PENDING")
    c["app"].control.revoke(b.id)
    # The revoke is a broadcast: open the gate only once the worker has it,
    # or the queued job could start first on a slow machine.
    from celery.worker import state as worker_state
    end = time.monotonic() + 60
    while b.id not in worker_state.revoked and time.monotonic() < end:
        time.sleep(0.02)
    gate(k).set()
    check("the gated job finishes once released", cstate(c["c_gate"], a.id, "SUCCESS"), "SUCCESS")
    check("a revoked queued job reads REVOKED", cstate(c["c_mark"], b.id, "REVOKED"), "REVOKED")
    check("... and never ran", k2 in RAN, False)
    i = c["c_idle"].apply_async(kwargs={"k": "idle-h"})
    time.sleep(0.3)
    check("a job on the 'idle' queue stays PENDING", i.state, "PENDING")
    be = c["app"].backend
    for st in ("RECEIVED", "RETRY", "PROGRESSY"):
        be.store_result(i.id, RuntimeError("x") if st == "RETRY" else None, st)
        check(f"store_result can put a job in {st}", c["c_idle"].AsyncResult(i.id).state, st)
    check("an unknown ID reads PENDING", c["c_add"].AsyncResult("never-issued").state, "PENDING")
    check("the no-backend app has a DisabledBackend",
          type(c["nob"].backend).__name__, "DisabledBackend")


@section("C1. CeleryTasks: registration", kinds=("unit",), needs_celery=True)
def c_register(kind):
    c = celery_env()
    jobs = CeleryTasks(secret=CSECRET)
    mcp = MCP("reg", "1")
    t = c["c_add"]
    check("tool(mcp)(task) returns the Celery task unchanged", jobs.tool(mcp)(t) is t, True)
    check("the tool is registered under the function's name", "c_add" in mcp.tools, True)
    check(".delay still works directly", t.delay(a=2, b=2).get(timeout=8), {"sum": 4})
    check(".apply_async still works directly", t.apply_async(kwargs={"a": 3, "b": 3}).get(timeout=8),
          {"sum": 6})

    def notatask(a: int) -> dict:
        return {"a": a}
    check("a plain function is refused", refused(lambda: jobs.tool(mcp)(notatask)), True)
    check("... and not registered", "notatask" in mcp.tools, False)
    check("a bind=True task is refused", refused(lambda: jobs.tool(mcp)(c["c_bound"])), True)
    check("... and not registered", "c_bound" in mcp.tools, False)
    check("secret is required: CeleryTasks() is refused", refused(CeleryTasks), True)
    e = raises(CeleryTasks, secret="short")
    check("... and a short secret is refused", e is not None and e is not NotImplementedError, True)
    check("one CeleryTasks per MCP", refused(lambda: jobs.tool(MCP("x", "1"))(c["c_mark"])), True)
    check("required=True is accepted",
          raises(lambda: CeleryTasks(secret=CSECRET).tool(MCP("y", "1"), required=True)(t)), None)
    check("mcp.tool options pass through (name=)",
          raises(lambda: jobs.tool(mcp, name="renamed_add", replace=False)(c["c_mark"])), None)
    check("... registered under it", "renamed_add" in mcp.tools, True)


@section("C2. CeleryTasks: call paths", kinds=("wsgi",), needs_celery=True)
def c_paths(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    req = CeleryTasks(secret=CSECRET)
    mreq = MCP("req", "1")
    req.tool(mreq, required=True)(c["c_add"])
    drv, dreq = serve(kind, mcp), serve(kind, mreq)
    try:
        args = {"a": 4, "b": 5}
        r, tid, jid = c_start(drv, c["c_add"], "c_add", args)
        check("declared: a handle", tid is not None, True)
        check_schema("the handle", "CreateTaskResult", r.result or {})
        check("... working, 'queued', ttlMs 86400000",
              ((r.result or {}).get("status"), (r.result or {}).get("statusMessage"),
               (r.result or {}).get("ttlMs")), ("working", "queued", 86_400_000))
        pub = [p for p in PUBLISHED if p[1] == jid]
        check("exactly one Celery job was enqueued, with the JSON arguments as kwargs",
              [(p[0], p[2]) for p in pub], [(c["c_add"].name, args)])
        res = wait_for(drv, tid)
        inline = tool(drv, "c_add", args, ext=False)
        check("SUCCESS: completed with the inline result",
              (res.get("status"), call_result(res.get("result"))),
              ("completed", call_result(inline.result)))
        lu, ca = iso(res.get("lastUpdatedAt")), iso(res.get("createdAt"))
        check("... lastUpdatedAt (date_done) is between createdAt and now, in the right zone",
              lu is not None and ca is not None and ca <= lu
              and lu.timestamp() <= time.time() + 2, True)
        check("... the job really ran on the worker",
              c["c_add"].AsyncResult(jid).state, "SUCCESS")

        n = len(PUBLISHED)
        r = tool(drv, "c_add", args, ext=False)
        check("undeclared: inline", (r.result or {}).get("structuredContent"), {"sum": 9})
        check("... nothing enqueued", PUBLISHED[n:], [])
        r = tool(dreq, "c_add", args, ext=False)
        check("required=True, undeclared: -32021", r.code, MISSING_CAPABILITY)
        check("... nothing enqueued", PUBLISHED[n:], [])
        r = tool(dreq, "c_add", args)
        check("required=True, declared: a handle", handle_of(r) is not None, True)

        n = len(PUBLISHED)
        mn = MCP("nob", "1")
        CeleryTasks(secret=CSECRET).tool(mn)(c["c_nob"])
        mi = MCP("ign", "1")
        CeleryTasks(secret=CSECRET).tool(mi)(c["c_ignored"])
        dn, di = serve(kind, mn), serve(kind, mi)
        try:
            r = tool(dn, "c_nob", {"a": 1})
            check("no result backend (DisabledBackend), declared: inline",
                  ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
                  ("complete", {"a": 1}))
            r = tool(di, "c_ignored", {"a": 2})
            check("ignore_result=True, declared: inline",
                  ((r.result or {}).get("resultType"), (r.result or {}).get("structuredContent")),
                  ("complete", {"a": 2}))
            check("... neither enqueued anything", PUBLISHED[n:], [])
        finally:
            dn.close()
            di.close()
    finally:
        drv.close()
        dreq.close()


@section("C3. CeleryTasks: the state table (13.5)", kinds=("wsgi",), needs_celery=True)
def c_states(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    drv = serve(kind, mcp)
    be = c["app"].backend
    try:
        r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "z"})
        check("a job no worker takes: handle", (tid is not None, jid is not None), (True, True))

        def sm():
            res = get(drv, tid).result or {}
            return res.get("status"), res.get("statusMessage")
        time.sleep(0.2)
        check("PENDING: working, 'queued'", sm(), ("working", "queued"))
        be.store_result(jid, None, "RECEIVED")
        check("RECEIVED: working, 'queued'", sm(), ("working", "queued"))
        be.store_result(jid, None, "STARTED")
        check("STARTED (stored): working, 'running'", sm(), ("working", "running"))
        be.store_result(jid, RuntimeError(MARKER), "RETRY", traceback=f"Traceback {MARKER}")
        check("RETRY: working, 'retrying'", sm(), ("working", "retrying"))
        be.store_result(jid, {"pct": 40}, "PROGRESSY")
        check("a custom state: working, the state's name", sm(), ("working", "PROGRESSY"))
        be.store_result(jid, KeyError(MARKER), "FAILURE", traceback=f"Traceback {MARKER}")
        res = get(drv, tid).result or {}
        check("FAILURE (stored): completed, isError, '<tool> failed: KeyError'",
              (res.get("status"), (res.get("result") or {}).get("isError"),
               text_of(res.get("result"))), ("completed", True, "c_idle failed: KeyError"))
        # Celery's key-value backends never overwrite SUCCESS, so each final
        # state below gets a job of its own.
        r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "z"})
        be.store_result(jid, {"k": "z"}, "SUCCESS")
        res = get(drv, tid).result or {}
        inline = tool(drv, "c_idle", {"k": "z"}, ext=False)
        check("SUCCESS (stored): completed with the inline result",
              (res.get("status"), call_result(res.get("result"))),
              ("completed", call_result(inline.result)))
        r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "y"})
        from celery.exceptions import TaskRevokedError
        be.store_result(jid, TaskRevokedError("revoked"), "REVOKED")
        check("REVOKED (stored): cancelled, 'Cancelled'", sm(), ("cancelled", "Cancelled"))

        now = time.time()
        forged = TaskTokens(CSECRET).issue({"j": "never-issued-" + uuid.uuid4().hex, "o": None,
                                            "t": "c_add"}, now)
        check("ASSUMPTION (13.5: never None): a validly signed token for an unknown Celery ID "
              "reads queued", (get(drv, forged).result or {}).get("statusMessage"), "queued")
        check("a token for a tool this CeleryTasks does not hold: not found",
              not_found(get(drv, TaskTokens(CSECRET).issue({"j": jid, "o": None, "t": "nosuch"},
                                                          now))), NOT_FOUND)

        k = uuid.uuid4().hex
        r, tid, jid = c_start(drv, c["c_gate"], "c_gate", {"k": k})
        res = wait_for(drv, tid, pred=lambda t: t.get("statusMessage") == "running")
        check("a real job held in STARTED: working, 'running'",
              (res.get("status"), res.get("statusMessage")), ("working", "running"))
        gate(k).set()
        res = wait_for(drv, tid)
        check("... released: completed", (res.get("status"), payload_of(res.get("result"))),
              ("completed", {"k": k}))

        r, tid, jid = c_start(drv, c["c_boom"], "c_boom", {"k": "b"})
        res = wait_for(drv, tid)
        check("a real FAILURE: completed, isError, text exactly 'c_boom failed: ValueError'",
              (res.get("status"), (res.get("result") or {}).get("isError"),
               text_of(res.get("result"))), ("completed", True, "c_boom failed: ValueError"))
        check("... Celery did record the failure", c["c_boom"].AsyncResult(jid).state, "FAILURE")
        check("leak check: no task response holds the exception message",
              [b[:80] for b in BODIES if MARKER in b or "hunter2" in b], [])
        check("leak check: nor a traceback", [b[:80] for b in BODIES if "Traceback" in b], [])
    finally:
        drv.close()


@section("C4. CeleryTasks: cancel reaches Celery", kinds=("wsgi",), needs_celery=True)
def c_cancel(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    drv = serve(kind, mcp)
    try:
        ka, kb = uuid.uuid4().hex, uuid.uuid4().hex
        r, tida, jida = c_start(drv, c["c_gate"], "c_gate", {"k": ka})
        wait_for(drv, tida, pred=lambda t: t.get("statusMessage") == "running")
        r, tidb, jidb = c_start(drv, c["c_mark"], "c_mark", {"k": kb})
        time.sleep(0.2)
        res = get(drv, tidb).result or {}
        check("a job behind a busy worker: working, 'queued'",
              (res.get("status"), res.get("statusMessage")), ("working", "queued"))
        cr = cancel(drv, tidb)
        check("tasks/cancel acknowledged", (cr.status, (cr.result or {}).get("resultType")),
              (200, "complete"))
        time.sleep(0.3)
        gate(ka).set()
        res = wait_for(drv, tida)
        check("the running job finishes", res.get("status"), "completed")
        check("Celery reports the cancelled job REVOKED", cstate(c["c_mark"], jidb, "REVOKED"),
              "REVOKED")
        res = wait_for(drv, tidb)
        check("... and the MCP task reads cancelled", (res.get("status"),
                                                       res.get("statusMessage")),
              ("cancelled", "Cancelled"))
        check("... the cancelled job never ran", kb in RAN, False)
    finally:
        drv.close()


@section("C5. CeleryTasks: terminate= passes through to revoke", kinds=("wsgi",),
         needs_celery=True)
def c_terminate(kind):
    c = celery_env()
    ctl = c["app"].control
    calls = []

    def fake_revoke(*a, **kw):
        calls.append((a, kw))
    ctl.revoke = fake_revoke
    try:
        for term in (True, False):
            kw = {"terminate": True} if term else {}
            mcp, jobs = celery_mcp(c, **kw)
            drv = serve(kind, mcp)
            try:
                calls.clear()
                r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "t"})
                cr = cancel(drv, tid)
                check(f"terminate={term}: cancel acknowledged", (cr.result or {}).get("resultType"),
                      "complete")
                ids = [(a[0] if a else k.get("task_id")) for a, k in calls]
                check(f"terminate={term}: revoke got the job ID", ids, [jid])
                check(f"terminate={term}: revoke got terminate={term}",
                      [k.get("terminate", a[1] if len(a) > 1 else False) for a, k in calls], [term])
            finally:
                drv.close()
    finally:
        del ctl.revoke


@section("C6. CeleryTasks: a backend read that raises", kinds=("wsgi",), needs_celery=True)
def c_backend_down(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    drv = serve(kind, mcp)
    cls = type(c["app"].backend)
    had = "get_task_meta" in cls.__dict__
    orig = cls.get_task_meta
    down = [False]

    def broken(self, *a, **kw):
        if down[0]:
            raise ConnectionError(f"backend down {MARKER}")
        return orig(self, *a, **kw)
    try:
        r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "d"})
        check("control: readable", (get(drv, tid).result or {}).get("statusMessage"), "queued")
        cls.get_task_meta = broken
        down[0] = True
        try:
            g = get(drv, tid)
        finally:
            down[0] = False
        res = g.result or {}
        check("backend raising: HTTP 200, working, 'status unavailable'",
              (g.status, res.get("status"), res.get("statusMessage")),
              (200, "working", "status unavailable"))
        check("... no exception text in the response", MARKER in g.text, False)
    finally:
        if had:
            cls.get_task_meta = orig
        else:
            with contextlib.suppress(AttributeError):
                del cls.get_task_meta
        drv.close()


@section("C7. CeleryTasks: arguments are raw JSON", kinds=("wsgi",), needs_celery=True)
def c_raw(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    drv = serve(kind, mcp)
    try:
        r, tid, jid = c_start(drv, c["c_date"], "c_date", {"d": "2026-01-02"})
        check("the job's kwargs hold the date as a str",
              [p[2] for p in PUBLISHED if p[1] == jid], [{"d": "2026-01-02"}])
        res = wait_for(drv, tid)
        check("on the worker the function gets a str", payload_of(res.get("result")),
              {"type": "str", "value": "2026-01-02"})
        r = tool(drv, "c_date", {"d": "2026-01-02"}, ext=False)
        check("inline the function gets a str too", payload_of(r.result),
              {"type": "str", "value": "2026-01-02"})
    finally:
        drv.close()


@section("C8. CeleryTasks over ASGI", kinds=("asgi",), needs_celery=True)
def c_asgi(kind):
    c = celery_env()
    mcp, jobs = celery_mcp(c)
    drv = serve(kind, mcp)
    try:
        r, tid, jid = c_start(drv, c["c_add"], "c_add", {"a": 20, "b": 22})
        check("declared: a handle", tid is not None, True)
        res = wait_for(drv, tid)
        check("... completes with the inline result",
              (res.get("status"), call_result(res.get("result"))),
              ("completed", call_result(tool(drv, "c_add", {"a": 20, "b": 22}, ext=False).result)))
        r, tid, jid = c_start(drv, c["c_idle"], "c_idle", {"k": "a"})
        check("a waiting job reads queued", (get(drv, tid).result or {}).get("statusMessage"),
              "queued")
    finally:
        drv.close()


@section("C9. importing micromcp imports neither celery nor django", kinds=("unit",))
def c_imports(kind):
    import micromcp
    f = pathlib.Path(micromcp.__file__).resolve()
    root = f.parent.parent if f.name == "__init__.py" else f.parent
    code = ("import sys, micromcp; from micromcp import CeleryTasks, DjangoTasks, QueueRunner, "
            "TaskTokens; print(micromcp.__file__); "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('celery', 'django', "
            "'kombu')))")
    env = dict(os.environ, PYTHONPATH=str(root) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       env=env, cwd=str(pathlib.Path(__file__).parent))
    lines = p.stdout.strip().splitlines()
    check("the subprocess ran", (p.returncode, p.stderr.strip()[-200:]), (0, ""))
    check("... against the same micromcp", pathlib.Path(lines[0]).resolve() if lines else None, f)
    check("... and loaded no celery, kombu, or django module", lines[1] if len(lines) > 1 else None,
          "[]")


# ── run ──────────────────────────────────────────────────────────────────────
def main():
    global FAIL
    t0 = time.monotonic()
    try:
        for title, fn, kinds, needs_celery in SECTIONS:
            if needs_celery and not HAVE_CELERY:
                print(f"\n{title}\n  SKIP  Celery is not installed")
                continue
            for kind in kinds:
                print(f"\n[{kind}] {title}", flush=True)
                SECTION_BAD.clear()
                SECTION_SEEN[0] = 0
                BODIES.clear()
                try:
                    fn(kind)
                except Exception:  # noqa: BLE001 - one broken section must not stop the rest
                    FAIL += 1
                    print(f"  FAIL  section raised: [{kind}] {title}")
                    print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
                if SECTION_SEEN[0]:
                    check(f"all {SECTION_SEEN[0]} tasks/get and tasks/cancel results in this "
                          "section are schema-valid", SECTION_BAD[:3], [])
    finally:
        stop_celery()
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
