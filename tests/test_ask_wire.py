"""Black-box wire conformance for asking the user (ctx.ask): MRTR and task input.

Written from docs/design/ask.md, docs/design/tasks.md, the 2026-07-28 MCP
specification (basic/patterns/mrtr, client/elicitation, and its JSON Schema),
and the Tasks extension (schema v2), not from the implementation. Every check
drives a server over its public transport surface: the WSGI `Server` called
with a WSGI environ, and the `ASGIServer` called with ASGI scope/receive/send
on a long-lived event loop.

Each section runs on its own and against both transports where it applies; an
exception inside a section is counted as one FAIL named after the section, and
the rest still run. A name the package does not export yet makes the sections
that need it fail, not the whole file.

Assumptions where the design or the spec leaves room are marked ASSUMPTION.
"""
import asyncio
import dataclasses
import datetime as dt
import enum
import io
import json
import logging
import pathlib
import re
import sys
import threading
import time
import traceback
import uuid
from typing import Literal, TypedDict

from jsonschema import Draft202012Validator

import micromcp as M
from micromcp import (MCP, META_CAPS, META_VER, PROTOCOL, ASGIServer, Context, MemoryTaskStore,
                      Server)

TASKS = "io.modelcontextprotocol/tasks"
INVALID_PARAMS = -32602
BAD_STATE = "Invalid or expired requestState"
LEGACY = "2025-11-25"
AUTO = object()                       # "derive the Mcp-Name header from the body"
MISSING = object()                    # "leave this parameter out"
TERMINAL = ("completed", "failed", "cancelled")
JSON_ONLY = "application/json"
SSE_OK = "application/json, text/event-stream"

FORM = {"elicitation": {}}
FORM2 = {"elicitation": {"form": {}}}
URL_ONLY = {"elicitation": {"url": {}}}
BOTH = {"elicitation": {"form": {}, "url": {}}}
NONE = {}
RAW = {"elicitation": {}, "sampling": {}, "roots": {}}
TCAPS = {"extensions": {TASKS: {}}, "elicitation": {}}
TCAPS_NO_ELICIT = {"extensions": {TASKS: {}}}

# Distinctive secrets, so a leak into a log line or a body is findable.
S1 = "S1-ask-wire-secret-0123456789abcdef-0123456789"
S2 = b"S2-ask-wire-secret-fedcba9876543210-9876543210"
S3 = "S3-ask-wire-secret-another-server-entirely-000"
SECRETS = [S1, S2.decode(), S3, S2.hex(), repr(S2)]

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r:.600}\n        want {want!r:.600}")
    return good


def skip(label):
    print(f"  SKIP  {label}")


# ── names under test (missing ones give FAILs, not an ImportError) ───────────
class _Absent(Exception):
    """Stands in for a missing exception class; never raised."""


def _name(n):
    return getattr(M, n, None)


question = _name("question")
url_question = _name("url_question")
input_request = _name("input_request")
CannotAsk = _name("CannotAsk") or _Absent


# ── schema validation ────────────────────────────────────────────────────────
HERE = pathlib.Path(__file__).parent
FROZEN = pathlib.Path("/private/tmp/claude-501/-Users-halazar--claude-spares-spare-8NT7Rf/"
                      "a8145705-e6da-4653-9700-a85e1e63b3cb/scratchpad/review_spec/spec/schema.json")
TASK_SCHEMA = json.loads((HERE / "schemas" / "tasks-v2.schema.json").read_text())
MCP_SCHEMA = None
for _p in (HERE / "schemas" / "mcp-2026-07-28.schema.json", FROZEN):
    try:
        if _p.exists():
            MCP_SCHEMA = json.loads(_p.read_text())
            break
    except (OSError, ValueError):
        pass
_VALIDATORS = {}


def schema_errors(doc, defname, obj):
    key = (id(doc), defname)
    v = _VALIDATORS.get(key)
    if v is None:
        v = _VALIDATORS[key] = Draft202012Validator({**doc, "$ref": f"#/$defs/{defname}"})
    return [e.message[:200] for e in sorted(v.iter_errors(obj), key=lambda e: list(e.path))][:3]


def check_mcp(label, defname, obj):
    """Validate against the official 2026-07-28 schema, or SKIP without it."""
    if MCP_SCHEMA is None:
        skip(f"{label} validates as {defname} (official schema not found)")
        return True
    return check(f"{label} validates as {defname}", schema_errors(MCP_SCHEMA, defname, obj), [])


def check_task(label, defname, obj):
    return check(f"{label} validates as tasks {defname}",
                 schema_errors(TASK_SCHEMA, defname, obj), [])


# ── log and body capture (for the leak checks) ───────────────────────────────
LOGS: list = []           # (levelno, formatted text incl. traceback)
BODIES: list = []         # every response body, decoded
ISSUED: list = []         # every requestState a server issued
SENT: list = []           # every string requestState this suite sent
ANSWERS: list = []        # distinctive answer values this suite sent


class _Capture(logging.Handler):
    def emit(self, record):
        try:
            LOGS.append((record.levelno, self.format(record)))
        except Exception:  # noqa: BLE001 - a broken record must not break the run
            LOGS.append((record.levelno, repr(record.msg)))


_CAP = _Capture()
_CAP.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))


def marker():
    m = "ANS-" + uuid.uuid4().hex[:12]
    ANSWERS.append(m)
    return m


def errors_since(n):
    return [t for lvl, t in LOGS[n:] if lvl >= logging.ERROR]


# ── transport drivers ────────────────────────────────────────────────────────
class Reply:
    """One HTTP exchange: status, lowercase headers, body, and the JSON-RPC
    response (the last message carrying an id when the body is SSE)."""

    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body
        self.text = body.decode("utf-8", "replace")
        BODIES.append(self.text)
        self.ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        self.msgs = []
        if self.ctype == "text/event-stream":
            for frame in self.text.split("\n\n"):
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
        st = (self.result or {}).get("requestState") if isinstance(self.result, dict) else None
        if isinstance(st, str):
            ISSUED.append(st)

    @property
    def result(self):
        return self.json.get("result")

    @property
    def res(self):
        r = self.json.get("result")
        return r if isinstance(r, dict) else {}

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
        try:
            self.app.close()
        except Exception:  # noqa: BLE001 - closing a test server
            pass


class AsgiDriver:
    """Drives an ASGI app on one event loop that lives for the driver's
    lifetime, with a lifespan startup as uvicorn would send. After the final
    body chunk, `receive` reports a client disconnect."""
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
        except Exception:  # noqa: BLE001 - closing a test server
            pass
        finally:
            try:
                self.app.close()
            except Exception:  # noqa: BLE001 - close is idempotent
                pass
            self.loop.call_soon_threadsafe(self.loop.stop)


def serve(kind, mcp, **opts):
    if kind == "wsgi":
        return WsgiDriver(Server(mcp, **opts))
    return AsgiDriver(ASGIServer(mcp, **opts))


_IDS = iter(range(1, 10 ** 9))


def call(drv, method, params=None, *, caps=FORM, name=AUTO, auth=None, accept=JSON_ONLY,
         progress=None):
    """A modern (2026-07-28) request whose client declares `caps`. Each call
    has a fresh JSON-RPC id, as a retry must."""
    params = dict(params or {})
    meta = {META_VER: PROTOCOL, META_CAPS: caps}
    if progress is not None:
        meta["progressToken"] = progress
    params["_meta"] = meta
    st = params.get("requestState")
    if isinstance(st, str) and len(st) >= 8:
        SENT.append(st)
    body = json.dumps({"jsonrpc": "2.0", "id": next(_IDS), "method": method,
                       "params": params}).encode()
    headers = {"Accept": accept, "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    if name is AUTO:
        field = ("taskId" if method.startswith("tasks/")
                 else "uri" if method == "resources/read" else "name")
        v = params.get(field)
        name = v if isinstance(v, str) else None
    if name is not None:
        headers["Mcp-Name"] = name
    if auth is not None:
        headers["Authorization"] = f"Bearer {auth}"
    return drv.post(headers, body)


def legacy_call(drv, method, params=None):
    """A 2025-era request: no _meta envelope, a 2025 protocol version header."""
    body = json.dumps({"jsonrpc": "2.0", "id": next(_IDS), "method": method,
                       "params": params or {}}).encode()
    headers = {"Accept": SSE_OK}
    if method != "initialize":
        headers["MCP-Protocol-Version"] = LEGACY
    return drv.post(headers, body)


def tool(drv, tname, args=None, responses=MISSING, state=MISSING, **kw):
    params = {"name": tname, "arguments": args or {}}
    if responses is not MISSING:
        params["inputResponses"] = responses
    if state is not MISSING:
        params["requestState"] = state
    return call(drv, "tools/call", params, **kw)


def keys_of(res):
    return sorted(((res or {}).get("inputRequests") or {}).keys())


def only_key(res):
    ks = keys_of(res)
    return ks[0] if len(ks) == 1 else None


def accept(content=None):
    return {"action": "accept"} if content is None else {"action": "accept", "content": content}


def is_ir(r):
    return r.res.get("resultType") == "input_required"


def check_refused(label, r, state=None):
    """The fixed requestState refusal of design 2.2, which says nothing more."""
    check(f"{label}: -32602", r.code, INVALID_PARAMS)
    check(f"{label}: message is exactly {BAD_STATE!r}", r.error.get("message"), BAD_STATE)
    check(f"{label}: HTTP 400", r.status, 400)
    check(f"{label}: no result", r.result, None)
    # ASSUMPTION: "never revealing why" means no data member at all.
    check(f"{label}: no data explaining why", "data" in r.error, False)
    if isinstance(state, str) and state:
        check(f"{label}: the state is not echoed", state in r.text, False)


# ── the handlers under test ──────────────────────────────────────────────────
RUNS: dict = {}           # k -> handler entries
TRACE: dict = {}          # k -> what the handler passed through
SHIFT: dict = {}          # k -> the message the shifty tool asks


def enter(k):
    RUNS[k] = RUNS.get(k, 0) + 1
    TRACE.setdefault(k, []).append("enter")


def note(k, what):
    TRACE.setdefault(k, []).append(what)


def key():
    return uuid.uuid4().hex[:16]


def summary(a, field="confirm"):
    """What a handler can read off an Answer, as JSON."""
    try:
        item = a[field]
    except KeyError:
        item = "KeyError"
    return {"action": a.action, "accepted": a.accepted, "declined": a.declined,
            "cancelled": a.cancelled, "content": a.content, "item": item,
            "get": a.get(field, "dflt")}


class Color(enum.Enum):
    RED = "red"
    GREEN = "green"


class Level(enum.Enum):
    LOW = 1
    HIGH = 2


class Person(TypedDict):
    name: str
    age: int
    nick: str | None


@dataclasses.dataclass
class Prefs:
    color: Color
    notify: bool


READY = {"type": "object",
         "properties": {"email": {"type": "string", "format": "email"},
                        "n": {"type": "integer", "minimum": 1}},
         "required": ["email"]}

# name -> (fields, {property: expected subset}, sorted required or None to skip)
FIELDS = {
    "primitives": ({"confirm": bool, "note": str | None, "n": int, "x": float},
                   {"confirm": {"type": "boolean"}, "note": {"type": "string"},
                    "n": {"type": "integer"}, "x": {"type": "number"}},
                   ["confirm", "n", "x"]),
    "dates": ({"day": dt.date, "at": dt.datetime},
              {"day": {"type": "string", "format": "date"},
               "at": {"type": "string", "format": "date-time"}}, ["at", "day"]),
    "enum": ({"color": Color}, {"color": {"type": "string", "enum": ["green", "red"]}},
             ["color"]),
    "literal": ({"size": Literal["s", "m", "l"]},
                {"size": {"type": "string", "enum": ["l", "m", "s"]}}, ["size"]),
    "multi": ({"colors": list[Color]},
              {"colors": {"type": "array", "items": {"type": "string", "enum": ["green", "red"]}}},
              ["colors"]),
    "multi_literal": ({"tags": list[Literal["a", "b"]]},
                      {"tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}},
                      ["tags"]),
    "optional_enum": ({"color": Color | None},
                      {"color": {"type": "string", "enum": ["green", "red"]}}, []),
    "typeddict": (Person, {"name": {"type": "string"}, "age": {"type": "integer"},
                           "nick": {"type": "string"}}, ["age", "name"]),
    "dataclass": (Prefs, {"color": {"type": "string", "enum": ["green", "red"]},
                          "notify": {"type": "boolean"}}, ["color", "notify"]),
    "ready": (READY, {"email": {"type": "string", "format": "email"},
                      "n": {"type": "integer"}}, ["email"]),
}

REFUSED_FIELDS = {
    "a nested dict type": {"inner": dict},
    "a nested object schema": {"type": "object", "properties": {
        "inner": {"type": "object", "properties": {"x": {"type": "string"}}}}},
    "a list of str": {"tags": list[str]},
    "a list of int": {"ns": list[int]},
    "bare list": {"xs": list},
    "bytes": {"blob": bytes},
    "an arbitrary class": {"thing": Prefs},
    "an int-valued Enum": {"level": Level},
    "a Literal of ints": {"n": Literal[1, 2]},
    "a union of two types": {"v": str | int},
    "a TypedDict as a field": {"p": Person},
    "an array of strings in a ready schema": {"type": "object", "properties": {
        "xs": {"type": "array", "items": {"type": "string"}}}},
    "not a mapping at all": 42,
}

SAMPLING = {"messages": [{"role": "user", "content": {"type": "text", "text": "Capital of France?"}}],
            "maxTokens": 50}
SAMPLED = {"role": "assistant", "content": {"type": "text", "text": "Paris"}, "model": "m-1",
           "stopReason": "endTurn"}
ROOTS = {"roots": [{"uri": "file:///tmp/project", "name": "project"}]}


def _key_case(ctx, which):
    if which == "plain":
        return ctx.ask("Keyed?", {"ok": bool}, key="my.key_1")
    if which == "max":
        return ctx.ask("Keyed?", {"ok": bool}, key="x" * 64)
    if which == "dash":
        return ctx.ask("Keyed?", {"ok": bool}, key="A-b_9.z")
    bad = {"space": "has space", "empty": "", "long": "x" * 65, "unicode": "clé",
           "slash": "a/b", "colon": "a:b"}
    if which in bad:
        return ctx.ask("Keyed?", {"ok": bool}, key=bad[which])
    if which == "dup_all":
        return ctx.ask_all(question("One?", {"a": bool}, key="d"),
                           question("Two?", {"b": bool}, key="d"))
    raise AssertionError(which)


def build():
    """Tools, a prompt, and a resource that ask; for ordinary (MRTR) calls."""
    mcp = MCP("ask-wire", "1")

    @mcp.tool
    def add(a: int, b: int) -> dict:
        """No questions at all."""
        return {"sum": a + b}

    @mcp.tool
    async def confirm(k: str, ctx: Context, n: int = 0) -> dict:
        """One form question."""
        enter(k)
        a = await ctx.ask("Proceed?", {"confirm": bool})
        note(k, "answered")
        return summary(a)

    @mcp.tool
    async def confirm_twin(k: str, ctx: Context, n: int = 0) -> dict:
        """The same as confirm, under another name."""
        enter(k)
        a = await ctx.ask("Proceed?", {"confirm": bool})
        return summary(a)

    @mcp.tool
    def sync_confirm(k: str, ctx: Context) -> dict:
        """One form question, from a sync handler."""
        enter(k)
        a = ctx.ask_sync("Proceed?", {"confirm": bool})
        return summary(a)

    @mcp.tool
    async def url_ask(k: str, ctx: Context) -> dict:
        """One URL-mode question."""
        enter(k)
        a = await ctx.ask_url("Sign in at the provider", "https://auth.example.com/start?s=1")
        return summary(a)

    @mcp.tool
    def sync_url(k: str, ctx: Context) -> dict:
        """One URL-mode question, sync."""
        enter(k)
        a = ctx.ask_url_sync("Sign in at the provider", "https://auth.example.com/start?s=2")
        return summary(a)

    @mcp.tool
    async def pair(k: str, ctx: Context) -> dict:
        """Two form questions in one round."""
        enter(k)
        a, b = await ctx.ask_all(question("First?", {"a": str}), question("Second?", {"b": int}))
        return {"a": a.get("a"), "b": b.get("b"), "actions": [a.action, b.action]}

    @mcp.tool
    def sync_pair(k: str, ctx: Context) -> dict:
        """Two form questions in one round, sync."""
        enter(k)
        a, b = ctx.ask_all_sync(question("First?", {"a": str}), question("Second?", {"b": int}))
        return {"a": a.get("a"), "b": b.get("b"), "actions": [a.action, b.action]}

    @mcp.tool
    async def twins(k: str, ctx: Context) -> dict:
        """The same question twice in one ask_all."""
        enter(k)
        a, b = await ctx.ask_all(question("Same?", {"x": bool}), question("Same?", {"x": bool}))
        return {"x": [a.get("x"), b.get("x")]}

    @mcp.tool
    async def mixed(k: str, ctx: Context) -> dict:
        """A form and a URL question together."""
        enter(k)
        a, b = await ctx.ask_all(question("Form?", {"a": str}),
                                 url_question("Visit", "https://x.example/go"))
        return {"a": a.get("a"), "url_action": b.action, "url_content": b.content}

    @mcp.tool
    async def raw(k: str, ctx: Context) -> dict:
        """Raw sampling and roots requests."""
        enter(k)
        s, r = await ctx.ask_all(input_request("sampling/createMessage", SAMPLING),
                                 input_request("roots/list", {}))
        return {"sampling": s, "roots": r}

    @mcp.tool
    async def rounds(k: str, ctx: Context) -> dict:
        """Three questions, one per round."""
        enter(k)
        a = await ctx.ask("Name?", {"name": str})
        note(k, "after-name")
        b = await ctx.ask("Age?", {"age": int})
        note(k, "after-age")
        c = await ctx.ask("Size?", {"size": Literal["s", "m", "l"]})
        note(k, "after-size")
        return {"name": a.get("name"), "age": b.get("age"), "size": c.get("size")}

    @mcp.tool
    async def guarded(k: str, ctx: Context) -> dict:
        """try/finally and except Exception around an ask."""
        enter(k)
        try:
            try:
                a = await ctx.ask("Proceed?", {"confirm": bool})
            except Exception:  # noqa: BLE001 - the point: this must not catch the stop
                note(k, "swallowed")
                return {"swallowed": True}
            note(k, "answered")
            return {"confirm": a.get("confirm")}
        finally:
            note(k, "finally")

    @mcp.tool
    def sync_guarded(k: str, ctx: Context) -> dict:
        """The same, sync."""
        enter(k)
        try:
            try:
                a = ctx.ask_sync("Proceed?", {"confirm": bool})
            except Exception:  # noqa: BLE001 - the point: this must not catch the stop
                note(k, "swallowed")
                return {"swallowed": True}
            note(k, "answered")
            return {"confirm": a.get("confirm")}
        finally:
            note(k, "finally")

    @mcp.tool
    async def shifty(k: str, ctx: Context) -> dict:
        """Asks whatever SHIFT[k] says, at position 1."""
        enter(k)
        a = await ctx.ask(SHIFT.get(k, "first wording"), {"x": str})
        return {"x": a.get("x")}

    @mcp.tool
    async def topic(k: str, t: str, ctx: Context) -> dict:
        """A question whose text depends on the arguments."""
        enter(k)
        a = await ctx.ask(f"About {t}?", {"ok": bool})
        return {"ok": a.get("ok")}

    @mcp.tool
    async def keyed(k: str, which: str, ctx: Context) -> dict:
        """Explicit keys, good and bad."""
        enter(k)
        try:
            await _key_case(ctx, which)
        except ValueError:
            return {"refused": which}
        return {"ok": which}

    @mcp.tool
    async def dup_seq(k: str, ctx: Context) -> dict:
        """The same explicit key in two asks of one call."""
        enter(k)
        await ctx.ask("One?", {"a": bool}, key="d")
        try:
            await ctx.ask("Two?", {"b": bool}, key="d")
        except ValueError:
            return {"refused": "second"}
        return {"refused": None}

    @mcp.tool
    async def form(k: str, which: str, ctx: Context) -> dict:
        """Asks with FIELDS[which] or REFUSED_FIELDS[which]."""
        enter(k)
        fields = FIELDS[which][0] if which in FIELDS else REFUSED_FIELDS[which]
        try:
            a = await ctx.ask("Form", fields)
        except ValueError:
            return {"refused": True}
        return {"keys": sorted(a.content or {})}

    @mcp.tool
    async def probe(ctx: Context) -> dict:
        """Reports can_ask and can_ask_url."""
        return {"can_ask": ctx.can_ask, "can_ask_url": ctx.can_ask_url}

    @mcp.tool
    async def cannot(k: str, mode: str, catch: bool, ctx: Context) -> dict:
        """Asks in `mode`, optionally falling back on CannotAsk."""
        enter(k)
        try:
            if mode == "form":
                await ctx.ask("Proceed?", {"confirm": bool})
            elif mode == "url":
                await ctx.ask_url("Go", "https://x.example/")
            else:
                await ctx.ask_all(input_request("sampling/createMessage", SAMPLING))
        except CannotAsk:
            if catch:
                return {"fallback": True}
            raise
        return {"asked": True}

    @mcp.tool
    async def stream_ask(k: str, ctx: Context) -> dict:
        """Sends progress, then asks."""
        enter(k)
        await ctx.report_progress(1, 2, message="before the question")
        a = await ctx.ask("Proceed?", {"confirm": bool})
        return {"confirm": a.get("confirm")}

    @mcp.tool
    async def greet(k: str, ctx: Context) -> dict:
        """A tool sharing its name with the prompt."""
        enter(k)
        a = await ctx.ask("Your name?", {"name": str})
        return {"name": a.get("name")}

    @mcp.prompt(name="greet")
    async def greet_prompt(k: str, ctx: Context) -> list:
        """A prompt that asks."""
        enter(k)
        a = await ctx.ask("Your name?", {"name": str})
        return [{"role": "user", "content": {"type": "text", "text": f"Hello {a.get('name')}"}}]

    @mcp.resource("ask://{k}", mime_type="text/plain")
    async def asked(k: str, ctx: Context) -> str:
        """A resource that asks."""
        enter(k)
        a = await ctx.ask("Your name?", {"name": str})
        return f"resource for {a.get('name')}"

    return mcp


def build_tasks():
    """In-process task tools that ask."""
    mcp = MCP("ask-tasks", "1")

    @mcp.tool(task=True)
    def add(a: int, b: int) -> dict:
        """An ordinary task."""
        return {"sum": a + b}

    @mcp.tool(task=True)
    async def task_confirm(k: str, ctx: Context) -> dict:
        """One question in a task."""
        enter(k)
        try:
            a = await ctx.ask("Proceed?", {"confirm": bool})
            note(k, "answered")
            return summary(a)
        finally:
            note(k, "finally")

    @mcp.tool(task=True)
    async def task_pair(k: str, ctx: Context) -> dict:
        """Two questions in one round, in a task."""
        enter(k)
        a, b = await ctx.ask_all(question("First?", {"a": str}), question("Second?", {"b": int}))
        return {"a": a.get("a"), "b": b.get("b")}

    @mcp.tool(task=True)
    async def task_again(k: str, ctx: Context) -> dict:
        """The same question asked twice in sequence."""
        enter(k)
        a = await ctx.ask("Same?", {"x": bool})
        b = await ctx.ask("Same?", {"x": bool})
        return {"x": [a.get("x"), b.get("x")]}

    @mcp.tool(task=True)
    def task_sync(k: str, ctx: Context) -> dict:
        """ask_sync in a task."""
        enter(k)
        a = ctx.ask_sync("Proceed?", {"confirm": bool})
        return summary(a)

    @mcp.tool(task=True)
    async def task_probe(ctx: Context) -> dict:
        """can_ask inside a task."""
        return {"can_ask": ctx.can_ask, "can_ask_url": ctx.can_ask_url,
                "task": ctx.task_id is not None}

    return mcp


# ── task helpers ─────────────────────────────────────────────────────────────
STALLED = [False]


def tget(drv, tid, caps=TCAPS):
    return call(drv, "tasks/get", {"taskId": tid}, caps=caps)


def tupdate(drv, tid, responses, caps=TCAPS):
    return call(drv, "tasks/update", {"taskId": tid, "inputResponses": responses}, caps=caps)


def tcancel(drv, tid, caps=TCAPS):
    return call(drv, "tasks/cancel", {"taskId": tid}, caps=caps)


class Poll:
    def __init__(self):
        self.replies, self.bad = [], []

    @property
    def task(self):
        return self.replies[-1].res if self.replies else {}


def wait_for(drv, tid, pred=lambda t: t.get("status") in TERMINAL, timeout=60.0):
    """Poll tasks/get until `pred(result)` holds or `timeout` passes, schema-
    checking each reply. The timeout only guards against hanging: a loaded
    machine can take seconds. After one timeout in a section, later waits are short."""
    if STALLED[0]:
        timeout = min(timeout, 0.5)
    p, end = Poll(), time.monotonic() + timeout
    while True:
        r = tget(drv, tid)
        p.replies.append(r)
        if r.result is None:
            p.bad.append(("error", r.status, r.error))
            return p
        errs = schema_errors(TASK_SCHEMA, "GetTaskResult", r.res)
        if errs:
            p.bad.append((r.res.get("status"), errs))
        if pred(r.res):
            return p
        if time.monotonic() > end:
            STALLED[0] = True
            return p
        time.sleep(0.01)


def waiting(t):
    return t.get("status") == "input_required"


def started_task(drv, name, args=None, caps=TCAPS):
    r = tool(drv, name, args, caps=caps)
    return r, (r.res.get("taskId") if r.res.get("resultType") == "task" else None)


# ── section machinery ────────────────────────────────────────────────────────
SECTIONS = []


def section(title, kinds=("wsgi", "asgi")):
    def deco(fn):
        SECTIONS.append((title, fn, kinds))
        return fn
    return deco


def mrtr(kind, **opts):
    opts.setdefault("secret", S1)
    return serve(kind, build(), **opts)


# 0 ─ the harness itself ──────────────────────────────────────────────────────
@section("harness: an ordinary call, an ordinary task, the validators")
def s_harness(kind):
    drv = serve(kind, build())
    try:
        r = tool(drv, "add", {"a": 2, "b": 3})
        check("ordinary tools/call answers 200", r.status, 200)
        check("... complete, with structuredContent",
              (r.res.get("resultType"), r.res.get("structuredContent")), ("complete", {"sum": 5}))
        check_mcp("... the result", "CallToolResult", r.res)
        r = tool(drv, "nope", {})
        check("unknown tool is -32602", r.code, INVALID_PARAMS)
    finally:
        drv.close()
    drv = serve(kind, build_tasks(), tasks=MemoryTaskStore(), task_poll=0.05)
    try:
        _, tid = started_task(drv, "add", {"a": 1, "b": 2})
        check("an ordinary task starts", tid is not None, True)
        p = wait_for(drv, tid)
        check("... and completes", p.task.get("status"), "completed")
        check("... with its result", (p.task.get("result") or {}).get("structuredContent"),
              {"sum": 3})
        check("... every poll validated", p.bad, [])
    finally:
        drv.close()


@section("harness: validators accept the spec's examples and reject near misses", kinds=("-",))
def s_validators(kind):
    ex = {"resultType": "input_required",
          "inputRequests": {"github_login": {"method": "elicitation/create", "params": {
              "mode": "form", "message": "Please provide your GitHub username",
              "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                                  "required": ["name"]}}}},
          "requestState": "AEAD-protected blob"}
    if MCP_SCHEMA is None:
        skip("official MCP schema not found: official-schema checks are skipped")
    else:
        check_mcp("the MRTR page's example", "InputRequiredResult", ex)
        bad = {"resultType": "input_required", "inputRequests": {"x": {
            "method": "elicitation/create", "params": {"message": "no schema"}}}}
        check("a form request without requestedSchema is rejected",
              bool(schema_errors(MCP_SCHEMA, "InputRequiredResult", bad)), True)
        nested = {"mode": "form", "message": "m", "requestedSchema": {
            "type": "object", "properties": {"o": {"type": "object", "properties": {}}}}}
        check("a nested object in requestedSchema is rejected",
              bool(schema_errors(MCP_SCHEMA, "ElicitRequestFormParams", nested)), True)
        check_mcp("an ElicitResult", "ElicitResult", {"action": "decline"})
    task = {"resultType": "complete", "taskId": "t", "status": "input_required",
            "createdAt": "2025-11-25T10:30:00Z", "lastUpdatedAt": "2025-11-25T10:30:00Z",
            "ttlMs": 60000, "inputRequests": ex["inputRequests"]}
    check_task("the tasks spec's input_required shape", "GetTaskResult", task)
    check("an input_required task without inputRequests is rejected",
          bool(schema_errors(TASK_SCHEMA, "GetTaskResult",
                             {k: v for k, v in task.items() if k != "inputRequests"})), True)


@section("names: the public API exists", kinds=("-",))
def s_names(kind):
    for n in ("question", "url_question", "input_request", "Answer", "CannotAsk"):
        check(f"micromcp exports {n}", hasattr(M, n), True)
    check("CannotAsk is an Exception (a plain exception, design 1.3)",
          isinstance(_name("CannotAsk"), type) and issubclass(_name("CannotAsk"), Exception), True)
    for n in ("ask", "ask_url", "ask_all", "ask_sync", "ask_url_sync", "ask_all_sync",
              "can_ask", "can_ask_url"):
        check(f"Context has {n}", hasattr(Context, n), True)
    for n in ("action", "accepted", "declined", "cancelled", "content", "get"):
        A = _name("Answer")
        check(f"Answer has {n}", A is not None and hasattr(A, n), True)


# 1 ─ handler API ─────────────────────────────────────────────────────────────
@section("1. handler API: ask, ask_url, ask_all, raw input_request, sync forms, Answer")
def s_api(kind):
    drv = mrtr(kind)
    try:
        for tname in ("confirm", "sync_confirm"):
            k = key()
            r = tool(drv, tname, {"k": k})
            kk, st = only_key(r.res), r.res.get("requestState")
            check(f"{tname}: one question", kk is not None, True)
            r2 = tool(drv, tname, {"k": k}, {kk: accept({"confirm": True})}, st)
            check(f"{tname}: accept -> Answer members",
                  r2.res.get("structuredContent"),
                  {"action": "accept", "accepted": True, "declined": False, "cancelled": False,
                   "content": {"confirm": True}, "item": True, "get": True})
            for action in ("decline", "cancel"):
                r2 = tool(drv, tname, {"k": k}, {kk: {"action": action}}, st)
                check(f"{tname}: {action} -> Answer members", r2.res.get("structuredContent"),
                      {"action": action, "accepted": False, "declined": action == "decline",
                       "cancelled": action == "cancel", "content": None, "item": "KeyError",
                       "get": "dflt"})
            check(f"{tname}: entered once per round", RUNS.get(k), 4)

        for tname in ("url_ask", "sync_url"):
            k = key()
            r = tool(drv, tname, {"k": k}, caps=BOTH)
            req = (r.res.get("inputRequests") or {}).get(only_key(r.res)) or {}
            p = req.get("params") or {}
            check(f"{tname}: elicitation/create", req.get("method"), "elicitation/create")
            check(f"{tname}: mode url", p.get("mode"), "url")
            check(f"{tname}: the url", p.get("url", "").startswith("https://auth.example.com/start"),
                  True)
            check(f"{tname}: the message", p.get("message"), "Sign in at the provider")
            check(f"{tname}: no requestedSchema in URL mode", "requestedSchema" in p, False)
            check_mcp(f"{tname}: the request", "ElicitRequest", req)
            r2 = tool(drv, tname, {"k": k}, {only_key(r.res): accept()}, r.res.get("requestState"),
                      caps=BOTH)
            sc = r2.res.get("structuredContent") or {}
            check(f"{tname}: accept -> accepted with no content",
                  (sc.get("action"), sc.get("accepted"), sc.get("content")), ("accept", True, None))

        for tname in ("pair", "sync_pair"):
            k = key()
            r = tool(drv, tname, {"k": k})
            ks = keys_of(r.res)
            check(f"{tname}: both questions in one result", len(ks), 2)
            msgs = sorted(((r.res.get("inputRequests") or {}).get(x) or {}).get("params", {})
                          .get("message", "") for x in ks)
            check(f"{tname}: their messages", msgs, ["First?", "Second?"])
            by_msg = {r.res["inputRequests"][x]["params"]["message"]: x for x in ks} if ks else {}
            v = marker()
            r2 = tool(drv, tname, {"k": k},
                      {by_msg.get("First?", "?"): accept({"a": v}),
                       by_msg.get("Second?", "?"): accept({"b": 7})}, r.res.get("requestState"))
            check(f"{tname}: answers in order", r2.res.get("structuredContent"),
                  {"a": v, "b": 7, "actions": ["accept", "accept"]})

        k = key()
        r = tool(drv, "mixed", {"k": k}, caps=BOTH)
        reqs = r.res.get("inputRequests") or {}
        modes = sorted((v.get("params") or {}).get("mode", "") for v in reqs.values())
        check("ask_all with question and url_question: one form, one url", modes, ["form", "url"])
        by_mode = {(v.get("params") or {}).get("mode"): x for x, v in reqs.items()}
        v = marker()
        r2 = tool(drv, "mixed", {"k": k},
                  {by_mode.get("form", "?"): accept({"a": v}), by_mode.get("url", "?"): accept()},
                  r.res.get("requestState"), caps=BOTH)
        check("... answered together", r2.res.get("structuredContent"),
              {"a": v, "url_action": "accept", "url_content": None})

        k = key()
        r = tool(drv, "raw", {"k": k}, caps=RAW)
        reqs = r.res.get("inputRequests") or {}
        check_mcp("raw input_request result", "InputRequiredResult", r.res)
        by_method = {v.get("method"): x for x, v in reqs.items()}
        check("raw: sampling/createMessage and roots/list",
              sorted(by_method), ["roots/list", "sampling/createMessage"])
        check("raw: sampling params passed through",
              (reqs.get(by_method.get("sampling/createMessage")) or {}).get("params"), SAMPLING)
        r2 = tool(drv, "raw", {"k": k}, {by_method.get("sampling/createMessage", "?"): SAMPLED,
                                         by_method.get("roots/list", "?"): ROOTS},
                  r.res.get("requestState"), caps=RAW)
        check("raw: the handler gets the client's raw responses",
              r2.res.get("structuredContent"), {"sampling": SAMPLED, "roots": ROOTS})
    finally:
        drv.close()


@section("1.2 fields: accepted forms and the schema they produce; refusals")
def s_fields(kind):
    drv = mrtr(kind)
    try:
        for which, (_, props, required) in FIELDS.items():
            r = tool(drv, "form", {"k": key(), "which": which})
            req = (r.res.get("inputRequests") or {}).get(only_key(r.res)) or {}
            p = req.get("params") or {}
            sch = p.get("requestedSchema") or {}
            check(f"{which}: asked as input_required", is_ir(r), True)
            check_mcp(f"{which}: params", "ElicitRequestFormParams", p)
            check(f"{which}: a flat object", sch.get("type"), "object")
            got = {}
            for name, want in props.items():
                have = (sch.get("properties") or {}).get(name) or {}
                sub = {f: have.get(f) for f in want}
                if "enum" in sub and isinstance(sub["enum"], list):
                    sub["enum"] = sorted(sub["enum"])
                if isinstance(sub.get("items"), dict):
                    it = dict(sub["items"])
                    if isinstance(it.get("enum"), list):
                        it["enum"] = sorted(it["enum"])
                    sub["items"] = {f: it.get(f) for f in want["items"]}
                got[name] = sub
            check(f"{which}: properties", got, props)
            check(f"{which}: no other properties", sorted(sch.get("properties") or {}),
                  sorted(props))
            if required is not None:
                check(f"{which}: required", sorted(sch.get("required") or []), required)
        for which in REFUSED_FIELDS:
            r = tool(drv, "form", {"k": key(), "which": which})
            check(f"refused: {which} raises ValueError from the ask",
                  r.res.get("structuredContent"), {"refused": True})
    finally:
        drv.close()


# 2 ─ one round ───────────────────────────────────────────────────────────────
@section("2. one round: the input_required result and the retry")
def s_round(kind):
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "confirm", {"k": k})
        res = r.res
        check("HTTP 200", r.status, 200)
        check("no JSON-RPC error", r.error, {})
        check("resultType input_required", res.get("resultType"), "input_required")
        check("exactly resultType, inputRequests, requestState (plus _meta)",
              sorted(set(res) - {"_meta"}), ["inputRequests", "requestState", "resultType"])
        check("not isError", "isError" in res, False)
        check_mcp("the result", "InputRequiredResult", res)
        kk = only_key(res)
        req = (res.get("inputRequests") or {}).get(kk) or {}
        check("the key is [A-Za-z0-9_.-]", bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", kk or "")),
              True)
        check("method elicitation/create", req.get("method"), "elicitation/create")
        p = req.get("params") or {}
        check("mode form", p.get("mode"), "form")
        check("the message", p.get("message"), "Proceed?")
        sch = p.get("requestedSchema") or {}
        check("requestedSchema asks a boolean confirm",
              ((sch.get("properties") or {}).get("confirm") or {}).get("type"), "boolean")
        check("... which is required", sch.get("required"), ["confirm"])
        check_mcp("the request", "ElicitRequest", req)
        st = res.get("requestState")
        check("requestState is a non-empty string", isinstance(st, str) and bool(st), True)
        r2 = tool(drv, "confirm", {"k": k}, {kk: accept({"confirm": True})}, st)
        check("retry: 200", r2.status, 200)
        check("retry: complete", r2.res.get("resultType"), "complete")
        check("retry: not isError", r2.res.get("isError", False), False)
        check("retry: the answer reached the handler",
              (r2.res.get("structuredContent") or {}).get("item"), True)
        check("retry: no requestState in the final result", "requestState" in r2.res, False)
        check_mcp("the final result", "CallToolResult", r2.res)

        # A task=True tool called inline (client did not declare the extension) asks by MRTR.
        d2 = serve(kind, build_tasks(), tasks=MemoryTaskStore(), secret=S1)
        try:
            r = tool(d2, "task_confirm", {"k": key()}, caps=FORM)
            check("a task tool called inline asks by MRTR", r.res.get("resultType"),
                  "input_required")
        finally:
            d2.close()
    finally:
        drv.close()


# 3 ─ replay ──────────────────────────────────────────────────────────────────
@section("3. the replay rule: from the top, finally runs, except Exception does not catch")
def s_replay(kind):
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "rounds", {"k": k})
        check("round 1: entered once, stopped at the first ask", (RUNS.get(k), TRACE.get(k)),
              (1, ["enter"]))
        st = r.res.get("requestState")
        r = tool(drv, "rounds", {"k": k}, {only_key(r.res): accept({"name": "n"})}, st)
        check("round 2: entered again from the top", TRACE.get(k),
              ["enter", "enter", "after-name"])
        for tname in ("guarded", "sync_guarded"):
            k = key()
            r = tool(drv, tname, {"k": k})
            check(f"{tname}: still input_required (except Exception did not swallow the stop)",
                  r.res.get("resultType"), "input_required")
            check(f"{tname}: finally ran, nothing swallowed", TRACE.get(k), ["enter", "finally"])
            r = tool(drv, tname, {"k": k}, {only_key(r.res): accept({"confirm": False})},
                     r.res.get("requestState"))
            check(f"{tname}: the retry completes", r.res.get("structuredContent"),
                  {"confirm": False})
            check(f"{tname}: trace over two rounds", TRACE.get(k),
                  ["enter", "finally", "enter", "answered", "finally"])
    finally:
        drv.close()


# 4 ─ several rounds ──────────────────────────────────────────────────────────
@section("4. several rounds; earlier answers come back from requestState")
def s_rounds(kind):
    drv = mrtr(kind)
    try:
        k = key()
        name = marker()
        r = tool(drv, "rounds", {"k": k})
        q1 = only_key(r.res)
        r = tool(drv, "rounds", {"k": k}, {q1: accept({"name": name})}, r.res.get("requestState"))
        q2 = only_key(r.res)
        check("round 2 asks the second question", is_ir(r) and q2 not in (None, q1), True)
        check("... its message", ((r.res.get("inputRequests") or {}).get(q2) or {})
              .get("params", {}).get("message"), "Age?")
        # Only the newest answer is sent: the name must come from the state.
        r = tool(drv, "rounds", {"k": k}, {q2: accept({"age": 41})}, r.res.get("requestState"))
        q3 = only_key(r.res)
        check("round 3 asks the third question", is_ir(r) and q3 not in (None, q1, q2), True)
        r = tool(drv, "rounds", {"k": k}, {q3: accept({"size": "m"})}, r.res.get("requestState"))
        check("round 4 completes with every answer", r.res.get("structuredContent"),
              {"name": name, "age": 41, "size": "m"})
        check("four rounds, four entries", RUNS.get(k), 4)
        check("each round went one ask further", TRACE.get(k),
              ["enter", "enter", "after-name", "enter", "after-name", "after-age",
               "enter", "after-name", "after-age", "after-size"])
    finally:
        drv.close()


# 5 ─ ask_all partial ─────────────────────────────────────────────────────────
@section("5. ask_all: one round for all; a partial answer asks only for the rest")
def s_partial(kind):
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "pair", {"k": k})
        reqs = r.res.get("inputRequests") or {}
        by_msg = {v["params"]["message"]: x for x, v in reqs.items()}
        check("both unanswered questions in one result", sorted(by_msg), ["First?", "Second?"])
        a = marker()
        # ASSUMPTION (MRTR "Error Handling"): the server asks again only for what is missing.
        r2 = tool(drv, "pair", {"k": k}, {by_msg.get("First?", "?"): accept({"a": a})},
                  r.res.get("requestState"))
        check("partial: input_required again", r2.res.get("resultType"), "input_required")
        check("... asking only the missing question", keys_of(r2.res),
              [by_msg.get("Second?")])
        r3 = tool(drv, "pair", {"k": k}, {by_msg.get("Second?", "?"): accept({"b": 3})},
                  r2.res.get("requestState"))
        check("... then completes with the first answer from the state",
              r3.res.get("structuredContent"), {"a": a, "b": 3, "actions": ["accept", "accept"]})
    finally:
        drv.close()


# 6 ─ keys ────────────────────────────────────────────────────────────────────
@section("6. keys: default keys and explicit key=")
def s_keys(kind):
    drv = mrtr(kind)
    try:
        r = tool(drv, "twins", {"k": key()})
        ks = keys_of(r.res)
        check("two identical questions get two distinct default keys", len(set(ks)), 2)
        k1 = only_key(tool(drv, "confirm", {"k": key()}).res)
        k2 = only_key(tool(drv, "confirm", {"k": key()}).res)
        check("a default key is stable across calls for the same question", k1, k2)
        r = tool(drv, "pair", {"k": key()})
        check("ask_all keys are unique in the call", len(set(keys_of(r.res))), 2)
        ka = only_key(tool(drv, "topic", {"k": key(), "t": "apples"}).res)
        kb = only_key(tool(drv, "topic", {"k": key(), "t": "pears"}).res)
        check("a different question at the same position gets a different key",
              ka is not None and kb is not None and ka != kb, True)

        k = key()
        r = tool(drv, "rounds", {"k": k})
        q1 = only_key(r.res)
        r = tool(drv, "rounds", {"k": k}, {q1: {"action": "maybe"}}, r.res.get("requestState"))
        check("the same question asked again on a later round keeps its key", only_key(r.res), q1)

        k = key()
        SHIFT[k] = "first wording"
        r = tool(drv, "shifty", {"k": k})
        qa = only_key(r.res)
        SHIFT[k] = "second wording"
        r = tool(drv, "shifty", {"k": k}, {qa: accept({"x": "stale"})}, r.res.get("requestState"))
        check("a changed question at position 1 is asked again, not given the stale answer",
              r.res.get("resultType"), "input_required")
        check("... under a new key", only_key(r.res) not in (None, qa), True)

        for which, want in (("plain", "my.key_1"), ("max", "x" * 64), ("dash", "A-b_9.z")):
            r = tool(drv, "keyed", {"k": key(), "which": which})
            check(f"explicit key {which!r} used verbatim", keys_of(r.res), [want])
        for which in ("space", "empty", "long", "unicode", "slash", "colon", "dup_all"):
            r = tool(drv, "keyed", {"k": key(), "which": which})
            check(f"bad explicit key ({which}) raises ValueError", r.res.get("structuredContent"),
                  {"refused": which})
        k = key()
        r = tool(drv, "dup_seq", {"k": k})
        check("dup_seq round 1 asks under 'd'", keys_of(r.res), ["d"])
        r = tool(drv, "dup_seq", {"k": k}, {"d": accept({"a": True})}, r.res.get("requestState"))
        check("an explicit key reused by a later ask in the call raises ValueError",
              r.res.get("structuredContent"), {"refused": "second"})
    finally:
        drv.close()


# 7 ─ retry checks ────────────────────────────────────────────────────────────
PRINCIPALS = {
    "alice": {"sub": "alice", "client_id": "c1", "claims": {"iss": "https://idp.one"}},
    "alice2": {"sub": "alice", "client_id": "c2", "claims": {"iss": "https://idp.one"}},
    "bob": {"sub": "bob", "claims": {"iss": "https://idp.one"}},
    "nosub": {"name": "carol"},
}


def authenticate(headers):
    return PRINCIPALS.get((headers.get("authorization") or "").removeprefix("Bearer "))


def _flip(s, i):
    c = s[i]
    return s[:i] + ("B" if c != "B" else "C") + s[i + 1:]


@section("7. retry checks (design 2.2, 2.3): every refusal is the same -32602")
def s_retry(kind):
    drv = mrtr(kind)
    errors = []
    try:
        k = key()
        r = tool(drv, "confirm", {"k": k, "n": 1})
        kk, st = only_key(r.res), r.res.get("requestState") or ""
        ans = {kk: accept({"confirm": True})}
        before = RUNS.get(k)
        # Tamper with each part (split on "."), in its middle: a middle base64url
        # character carries only significant bits, so the decoded bytes change.
        parts = st.split(".")
        for i, part in enumerate(parts):
            if len(part) < 3:
                continue
            bad = ".".join(parts[:i] + [_flip(part, len(part) // 2)] + parts[i + 1:])
            r2 = tool(drv, "confirm", {"k": k, "n": 1}, ans, bad)
            check_refused(f"tampered part {i + 1} of {len(parts)}", r2, bad)
            errors.append(r2.error)
        for label, bad in (("truncated", st[:-4]), ("extended", st + "AAAA"), ("empty", ""),
                           ("garbage", "not-a-state"), ("parts swapped", ".".join(parts[::-1]))):
            if bad == st:
                continue
            r2 = tool(drv, "confirm", {"k": k, "n": 1}, ans, bad)
            check_refused(f"{label} state", r2, bad)
            errors.append(r2.error)
        r2 = tool(drv, "confirm_twin", {"k": k, "n": 1}, ans, st)
        check_refused("a state issued for another tool", r2, st)
        errors.append(r2.error)
        r2 = tool(drv, "confirm", {"k": k, "n": 2}, ans, st)
        check_refused("the same tool with different arguments", r2, st)
        errors.append(r2.error)
        for bad in (123, ["x"], {"s": st}, True):
            r2 = tool(drv, "confirm", {"k": k, "n": 1}, ans, bad)
            check_refused(f"a non-string state ({type(bad).__name__})", r2)
            errors.append(r2.error)
        check("the handler never ran for a refused retry", RUNS.get(k), before)
        r2 = tool(drv, "confirm", {"k": k, "n": 1}, "not-an-object", "bogus")
        check("bad state and bad inputResponses: the state is checked first",
              r2.error.get("message"), BAD_STATE)
        check("every refusal is the same error object",
              len({json.dumps(e, sort_keys=True) for e in errors}), 1)

        for bad, label in (("x", "a string"), ([], "a list"), (5, "a number"),
                           ({kk: "yes"}, "an object of strings"), ({kk: [1]}, "an object of lists"),
                           ({kk: None}, "an object with a null")):
            r2 = tool(drv, "confirm", {"k": k, "n": 1}, bad, st)
            check(f"inputResponses as {label}: -32602", r2.code, INVALID_PARAMS)
        r2 = tool(drv, "confirm", {"k": k, "n": 1},
                  {kk: accept({"confirm": True}), "zz-unknown": accept({"x": 1}),
                   "other": {"action": "decline"}}, st)
        check("extra unknown keys in inputResponses are ignored",
              (r2.res.get("structuredContent") or {}).get("item"), True)
        r2 = tool(drv, "confirm", {"k": k, "n": 1}, ans)
        check("inputResponses without requestState is accepted",
              (r2.res.get("resultType"), (r2.res.get("structuredContent") or {}).get("item")),
              ("complete", True))
        r2 = tool(drv, "confirm", {"k": k, "n": 1}, state=st)
        check("requestState without inputResponses asks again", only_key(r2.res), kk)
    finally:
        drv.close()

    other = mrtr(kind, secret=S3)
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "confirm", {"k": k})
        st, kk = r.res.get("requestState"), only_key(r.res)
        r2 = tool(other, "confirm", {"k": k}, {kk: accept({"confirm": True})}, st)
        check_refused("a state signed by a server with another secret", r2, st)
        errors.append(r2.error)
    finally:
        other.close()
        drv.close()

    drv = mrtr(kind, authenticate=authenticate)
    try:
        k = key()
        r = tool(drv, "confirm", {"k": k}, auth="alice")
        st, kk = r.res.get("requestState"), only_key(r.res)
        ans = {kk: accept({"confirm": True})}
        r2 = tool(drv, "confirm", {"k": k}, ans, st, auth="bob")
        check_refused("a state presented by another principal", r2, st)
        errors.append(r2.error)
        r2 = tool(drv, "confirm", {"k": k}, ans, st, auth="alice2")
        check("the same iss and sub through another client is the same owner",
              r2.res.get("resultType"), "complete")
        r2 = tool(drv, "confirm", {"k": k}, ans, st, auth="alice")
        check("the issuing principal's retry completes", r2.res.get("resultType"), "complete")
        n = len(LOGS)
        r2 = tool(drv, "confirm", {"k": key()}, auth="nosub")
        check("a principal with no derivable owner key: 500", r2.status, 500)
        check("... logged", bool(errors_since(n)), True)
    finally:
        drv.close()
    check("all refusals in this section are identical",
          len({json.dumps(e, sort_keys=True) for e in errors}), 1)


@section("7b. an expired requestState (ask_ttl)", kinds=("both",))
def s_expired(kind):
    # Each state is issued by a server with the default ask_ttl and the same
    # secret, and verified there while fresh; ask_ttl is the reader's, so the
    # short-lived server then refuses it once a second has surely passed. A
    # fresh check on the one-second server would race a slow machine's clock.
    drvs = [mrtr("wsgi", ask_ttl=1.0), mrtr("asgi", ask_ttl=1.0)]
    issuers = [mrtr("wsgi"), mrtr("asgi")]
    try:
        pending = []
        for d, i in zip(drvs, issuers):
            k = key()
            r = tool(i, "confirm", {"k": k})
            ans = {only_key(r.res): accept({"confirm": True})}
            r2 = tool(i, "confirm", {"k": k}, ans, r.res.get("requestState"))
            check(f"[{d.kind}] a fresh state verifies", r2.res.get("resultType"), "complete")
            pending.append((d, k, ans, r.res.get("requestState")))
        # ASSUMPTION: expiry may have one-second resolution; wait well past it.
        time.sleep(2.3)
        for d, k, ans, st in pending:
            r2 = tool(d, "confirm", {"k": k}, ans, st)
            check_refused(f"[{d.kind}] an expired state", r2, st)
    finally:
        for d in drvs + issuers:
            d.close()


# 8 ─ unusable responses ──────────────────────────────────────────────────────
@section("8. unusable responses ask again, they are not errors")
def s_unusable(kind):
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "confirm", {"k": k})
        kk, st = only_key(r.res), r.res.get("requestState")
        cases = [("an unknown action", {kk: {"action": "maybe"}}),
                 ("accept with content breaking the schema", {kk: accept({"confirm": "yes"})}),
                 ("accept with a required field missing", {kk: accept({})}),
                 ("accept with no content", {kk: {"action": "accept"}}),
                 ("accept with content that is not an object",
                  {kk: {"action": "accept", "content": "yes"}}),
                 ("no action at all", {kk: {"content": {"confirm": True}}}),
                 ("the key missing", {})]
        for label, resp in cases:
            n = RUNS.get(k, 0)
            r2 = tool(drv, "confirm", {"k": k}, resp, st)
            check(f"{label}: input_required again", r2.res.get("resultType"), "input_required")
            check(f"{label}: the same question", only_key(r2.res), kk)
            check(f"{label}: no error", (r2.status, r2.error), (200, {}))
            check(f"{label}: the handler ran", RUNS.get(k, 0), n + 1)
        k = key()
        r = tool(drv, "pair", {"k": k})
        by_msg = {v["params"]["message"]: x for x, v in (r.res.get("inputRequests") or {}).items()}
        r2 = tool(drv, "pair", {"k": k}, {by_msg.get("First?", "?"): accept({"a": "fine"}),
                                         by_msg.get("Second?", "?"): accept({"b": "not-int"})},
                  r.res.get("requestState"))
        check("ask_all: one usable, one not -> asks only the unusable one", keys_of(r2.res),
              [by_msg.get("Second?")])
    finally:
        drv.close()


# 9 ─ can_ask and CannotAsk ───────────────────────────────────────────────────
@section("9. can_ask, can_ask_url, CannotAsk, no secret=, 2025-era calls")
def s_canask(kind):
    drv = mrtr(kind, legacy="stateless")
    try:
        for caps, want, label in ((FORM, (True, False), "elicitation {}"),
                                  (FORM2, (True, False), "elicitation {form}"),
                                  (URL_ONLY, (False, True), "elicitation {url}"),
                                  (BOTH, (True, True), "elicitation {form, url}"),
                                  (NONE, (False, False), "no elicitation"),
                                  ({"sampling": {}}, (False, False), "sampling only")):
            sc = tool(drv, "probe", {}, caps=caps).res.get("structuredContent") or {}
            check(f"{label}: (can_ask, can_ask_url)", (sc.get("can_ask"), sc.get("can_ask_url")),
                  want)
        r = legacy_call(drv, "tools/call", {"name": "probe", "arguments": {}})
        sc = r.res.get("structuredContent") or {}
        check("2025-era call: cannot ask", (sc.get("can_ask"), sc.get("can_ask_url")),
              (False, False))
        r = legacy_call(drv, "tools/call",
                        {"name": "cannot", "arguments": {"k": key(), "mode": "form", "catch": False}})
        check("2025-era ask: an isError result, never input_required",
              (r.res.get("isError"), r.res.get("resultType", "complete")), (True, "complete"))

        for mode, caps, label in (("form", NONE, "form ask, no elicitation declared"),
                                  ("form", URL_ONLY, "form ask, only url declared"),
                                  ("url", FORM, "url ask, only form declared"),
                                  ("url", NONE, "url ask, no elicitation declared"),
                                  ("sampling", FORM, "input_request sampling, not declared")):
            r = tool(drv, "cannot", {"k": key(), "mode": mode, "catch": False}, caps=caps)
            # The specification's answer to a request that needs a capability
            # its client did not declare: -32021 under 400, naming it.
            need = {"form": "elicitation", "url": "elicitation", "sampling": "sampling"}[mode]
            check(f"{label}, uncaught: 400 / -32021 naming the capability",
                  (r.status, r.code, need in ((r.json.get("error") or {}).get("data") or {})
                   .get("requiredCapabilities", {})), (400, -32021, True))
            check(f"{label}, uncaught: no inputRequests", "inputRequests" in r.res, False)
            r = tool(drv, "cannot", {"k": key(), "mode": mode, "catch": True}, caps=caps)
            check(f"{label}, caught: the handler falls back", r.res.get("structuredContent"),
                  {"fallback": True})
        r = tool(drv, "cannot", {"k": key(), "mode": "url", "catch": True}, caps=URL_ONLY)
        check("url ask with url declared asks", only_key(r.res) is not None, True)
    finally:
        drv.close()

    drv = serve(kind, build())      # no secret=
    try:
        sc = tool(drv, "probe", {}, caps=BOTH).res.get("structuredContent") or {}
        check("no secret=: can_ask and can_ask_url are false in an ordinary call",
              (sc.get("can_ask"), sc.get("can_ask_url")), (False, False))
        n = len(LOGS)
        r = tool(drv, "confirm", {"k": key()}, caps=FORM)
        check("no secret=: an ask in an ordinary call is a 500", r.status, 500)
        check("... not input_required", r.res.get("resultType"), None)
        check("... logged", bool(errors_since(n)), True)
    finally:
        drv.close()


# 10 ─ prompts and resources ──────────────────────────────────────────────────
@section("10. prompts/get and resources/read ask with the same rounds")
def s_prompt_resource(kind):
    drv = mrtr(kind)
    try:
        k = key()
        p = {"name": "greet", "arguments": {"k": k}}
        r = call(drv, "prompts/get", p)
        check("prompts/get: input_required", r.res.get("resultType"), "input_required")
        check_mcp("prompts/get round 1", "InputRequiredResult", r.res)
        kk, st = only_key(r.res), r.res.get("requestState")
        name = marker()
        r2 = call(drv, "prompts/get", {**p, "inputResponses": {kk: accept({"name": name})},
                                       "requestState": st})
        check("prompts/get retry: complete", r2.res.get("resultType"), "complete")
        check("... the answer in the message",
              (((r2.res.get("messages") or [{}])[0].get("content") or {}).get("text")),
              f"Hello {name}")
        check_mcp("... the result", "GetPromptResult", r2.res)
        check("prompts/get: two rounds, two entries", RUNS.get(k), 2)
        r3 = tool(drv, "greet", {"k": k}, {kk: accept({"name": name})}, st)
        check_refused("a prompts/get state on tools/call of the same name and arguments", r3, st)

        k = key()
        uri = f"ask://{k}"
        r = call(drv, "resources/read", {"uri": uri})
        check("resources/read: input_required", r.res.get("resultType"), "input_required")
        check_mcp("resources/read round 1", "InputRequiredResult", r.res)
        kk, st = only_key(r.res), r.res.get("requestState")
        r2 = call(drv, "resources/read", {"uri": uri, "inputResponses": {
            kk: accept({"name": name})}, "requestState": st})
        check("resources/read retry: complete", r2.res.get("resultType"), "complete")
        check("... the answer in the contents",
              ((r2.res.get("contents") or [{}])[0]).get("text"), f"resource for {name}")
        check_mcp("... the result", "ReadResourceResult", r2.res)
        r3 = call(drv, "resources/read", {"uri": f"ask://{key()}", "inputResponses": {
            kk: accept({"name": name})}, "requestState": st})
        check_refused("a resources/read state on another URI", r3, st)
    finally:
        drv.close()


# 11 ─ streaming ──────────────────────────────────────────────────────────────
@section("11. a streaming (Context) tool: input_required is the stream's last frame")
def s_stream(kind):
    drv = mrtr(kind)
    try:
        k = key()
        r = tool(drv, "stream_ask", {"k": k}, accept=SSE_OK, progress="p-1")
        if kind == "asgi":
            check("ASGI: the answer is an SSE stream", r.ctype, "text/event-stream")
            check("... carrying the progress notification first",
                  [m.get("method") for m in r.msgs[:-1]], ["notifications/progress"])
        check("the last frame is the JSON-RPC response", "id" in (r.msgs[-1] if r.msgs else {}),
              True)
        last = (r.msgs[-1] if r.msgs else {}).get("result") or {}
        check("... an input_required result", last.get("resultType"), "input_required")
        check("... with exactly the three fields", sorted(set(last) - {"_meta"}),
              ["inputRequests", "requestState", "resultType"])
        r2 = tool(drv, "stream_ask", {"k": k}, {only_key(last): accept({"confirm": True})},
                  last.get("requestState"), accept=SSE_OK, progress="p-2")
        last = (r2.msgs[-1] if r2.msgs else {}).get("result") or {}
        check("the retry's last frame is the complete result",
              (last.get("resultType"), last.get("structuredContent")),
              ("complete", {"confirm": True}))
    finally:
        drv.close()


# 12 ─ secret rules ───────────────────────────────────────────────────────────
@section("12. secret=: length, and rotation with a list")
def s_secret(kind):
    for bad, label in (("x" * 31, "a 31-byte str"), (b"x" * 31, "a 31-byte bytes"),
                       ("é" * 15, "a 15-character str of 30 UTF-8 bytes"),
                       ([S1, "short"], "a list holding a short one")):
        try:
            d = serve(kind, build(), secret=bad)
            d.close()
            check(f"secret= {label} is refused", "accepted", "refused")
        except (ValueError, TypeError):
            check(f"secret= {label} is refused", "refused", "refused")
    for good, label in (("x" * 32, "a 32-byte str"), (b"\x00" * 32, "32 bytes")):
        try:
            serve(kind, build(), secret=good).close()
            check(f"secret= {label} is accepted", True, True)
        except Exception as e:  # noqa: BLE001 - reported as a FAIL
            check(f"secret= {label} is accepted", repr(e), True)

    a = mrtr(kind, secret=S1)
    b = mrtr(kind, secret=[S2, S1])
    c = mrtr(kind, secret=[S2])
    try:
        k = key()
        r = tool(a, "rounds", {"k": k})
        st1, q1 = r.res.get("requestState"), only_key(r.res)
        r = tool(b, "rounds", {"k": k}, {q1: accept({"name": "rot"})}, st1)
        check("a state signed with an older secret verifies while it is in the list",
              only_key(r.res) not in (None, q1), True)
        st2, q2 = r.res.get("requestState"), only_key(r.res)
        r = tool(c, "rounds", {"k": k}, {q2: accept({"age": 3})}, st2)
        check("a new state is signed with the first secret (verifies under it alone)",
              r.res.get("resultType"), "input_required")
        r = tool(a, "rounds", {"k": k}, {q2: accept({"age": 3})}, st2)
        check_refused("that state on a server without the first secret", r, st2)
    finally:
        for d in (a, b, c):
            d.close()


# 13 ─ in a task ──────────────────────────────────────────────────────────────
class HeldEnd(MemoryTaskStore):
    """Writes nothing after a task's question until the test opens `gate`:
    neither its end nor the `working` a stopped wait writes on its way out."""
    blocking = True                    # called off the event loop

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()

    def transition(self, task_id, now, **kw):
        if kw.get("status") != "input_required":
            self.gate.wait(60)         # only against hanging: the test opens it
        return super().transition(task_id, now, **kw)


def tasks_server(kind, **opts):
    opts.setdefault("tasks", MemoryTaskStore())
    opts.setdefault("task_poll", 0.05)
    return serve(kind, build_tasks(), **opts)


@section("13. in a task: input_required status, tasks/update, no replay")
def s_task(kind):
    drv = tasks_server(kind)          # no secret=: nothing leaves the process
    try:
        k = key()
        r, tid = started_task(drv, "task_confirm", {"k": k})
        check("a task handle", (r.res.get("resultType"), tid is not None), ("task", True))
        p = wait_for(drv, tid, waiting)
        t = p.task
        check("tasks/get shows input_required", t.get("status"), "input_required")
        check_task("the waiting task", "GetTaskResult", t)
        check("every poll validated", p.bad, [])
        kk = only_key(t)
        req = (t.get("inputRequests") or {}).get(kk) or {}
        check("one elicitation/create request", req.get("method"), "elicitation/create")
        check("... mode form, the message", ((req.get("params") or {}).get("mode"),
                                            (req.get("params") or {}).get("message")),
              ("form", "Proceed?"))
        check_mcp("... the request", "ElicitRequest", req)
        check("the handler is paused at the ask", TRACE.get(k), ["enter"])
        check("a second poll shows the same key", keys_of(tget(drv, tid).res), [kk])
        u = tupdate(drv, tid, {kk: accept({"confirm": True})})
        check("tasks/update is acknowledged", (u.status, u.res.get("resultType")), (200, "complete"))
        check_task("the acknowledgment", "UpdateTaskResult", u.res)
        check("... and it is empty (envelope fields aside)",
              sorted(set(u.res) - {"resultType", "_meta", "ttlMs", "cacheScope"}), [])
        t = wait_for(drv, tid, lambda t: not waiting(t)).task
        check("after the answer the task is working (or already done)",
              t.get("status") in ("working", "completed"), True)
        p = wait_for(drv, tid)
        t = p.task
        check("the task completes", t.get("status"), "completed")
        check("... with the answer", (t.get("result") or {}).get("structuredContent"),
              {"action": "accept", "accepted": True, "declined": False, "cancelled": False,
               "content": {"confirm": True}, "item": True, "get": True})
        check("... and no inputRequests once done", "inputRequests" in t, False)
        check("the handler body ran once (no replay)", RUNS.get(k), 1)
        check("... resuming after the ask", TRACE.get(k), ["enter", "answered", "finally"])

        # decline in a task
        k = key()
        _, tid = started_task(drv, "task_confirm", {"k": k})
        kk = only_key(wait_for(drv, tid, waiting).task)
        tupdate(drv, tid, {kk: {"action": "decline"}})
        t = wait_for(drv, tid).task
        check("a decline in a task reaches the handler",
              ((t.get("result") or {}).get("structuredContent") or {}).get("declined"), True)

        # partial, unusable, unknown, re-answered
        k = key()
        _, tid = started_task(drv, "task_pair", {"k": k})
        t = wait_for(drv, tid, lambda t: waiting(t) and len(keys_of(t)) == 2).task
        by_msg = {v["params"]["message"]: x for x, v in (t.get("inputRequests") or {}).items()}
        ka, kb = by_msg.get("First?"), by_msg.get("Second?")
        check("ask_all in a task: both questions outstanding", sorted(by_msg),
              ["First?", "Second?"])
        a = marker()
        tupdate(drv, tid, {ka: accept({"a": a})})
        t = wait_for(drv, tid, lambda t: keys_of(t) == [kb]).task
        check("a partial answer leaves the rest outstanding",
              (t.get("status"), keys_of(t)), ("input_required", [kb]))
        u = tupdate(drv, tid, {kb: accept({"b": "not-an-int"})})
        check("an unusable answer is acknowledged", u.res.get("resultType"), "complete")
        time.sleep(0.3)
        t = tget(drv, tid).res
        check("... and leaves its question outstanding", (t.get("status"), keys_of(t)),
              ("input_required", [kb]))
        u = tupdate(drv, tid, {"never-issued": accept({"x": 1}), ka: accept({"a": "late"})})
        check("answers to unknown or answered keys are acknowledged", u.res.get("resultType"),
              "complete")
        time.sleep(0.2)
        t = tget(drv, tid).res
        check("... and ignored", (t.get("status"), keys_of(t)), ("input_required", [kb]))
        tupdate(drv, tid, {kb: accept({"b": 9})})
        t = wait_for(drv, tid).task
        check("the task completes with the first answer and the good one",
              (t.get("status"), (t.get("result") or {}).get("structuredContent")),
              ("completed", {"a": a, "b": 9}))
        check("ask_all in a task ran once", RUNS.get(k), 1)

        # keys unique over the task's life
        k = key()
        _, tid = started_task(drv, "task_again", {"k": k})
        k1 = only_key(wait_for(drv, tid, waiting).task)
        tupdate(drv, tid, {k1: accept({"x": True})})
        t = wait_for(drv, tid, lambda t: waiting(t) and keys_of(t) not in ([], [k1])).task
        k2 = only_key(t)
        check("the same question asked again gets a new key", k2 not in (None, k1), True)
        tupdate(drv, tid, {k1: accept({"x": True})})
        time.sleep(0.2)
        check("re-answering the old key does not answer the new one", keys_of(tget(drv, tid).res),
              [k2])
        tupdate(drv, tid, {k2: accept({"x": False})})
        t = wait_for(drv, tid).task
        check("... then completes", (t.get("result") or {}).get("structuredContent"),
              {"x": [True, False]})
        check("... running once", RUNS.get(k), 1)

        # sync handler
        k = key()
        _, tid = started_task(drv, "task_sync", {"k": k})
        kk = only_key(wait_for(drv, tid, waiting).task)
        tupdate(drv, tid, {kk: accept({"confirm": False})})
        t = wait_for(drv, tid).task
        check("a sync handler's ask_sync in a task",
              (t.get("status"), ((t.get("result") or {}).get("structuredContent") or {})
               .get("item")), ("completed", False))
        check("... ran once", RUNS.get(k), 1)

        # cancel while waiting
        k = key()
        _, tid = started_task(drv, "task_confirm", {"k": k})
        wait_for(drv, tid, waiting)
        c = tcancel(drv, tid)
        check("tasks/cancel while input_required is acknowledged", c.res.get("resultType"),
              "complete")
        t = wait_for(drv, tid).task
        check("... and the task ends cancelled", t.get("status"), "cancelled")
        check("... with no inputRequests", "inputRequests" in t, False)

        # can_ask in a task
        _, tid = started_task(drv, "task_probe", {})
        sc = (wait_for(drv, tid).task.get("result") or {}).get("structuredContent") or {}
        check("in a task with elicitation declared (no secret=): can_ask",
              (sc.get("task"), sc.get("can_ask")), (True, True))
        _, tid = started_task(drv, "task_probe", {}, caps=TCAPS_NO_ELICIT)
        sc = ((wait_for(drv, tid).task.get("result") or {}).get("structuredContent") or {})
        check("in a task without elicitation declared: not can_ask",
              (sc.get("task"), sc.get("can_ask"), sc.get("can_ask_url")), (True, False, False))
    finally:
        drv.close()

    # The timeout's write of the end waits at a hold point until the test has
    # seen the task waiting: with task_timeout=0.5 a slow poll could
    # otherwise first see it already failed.
    held = HeldEnd()
    drv = tasks_server(kind, task_timeout=0.5, tasks=held)
    try:
        k = key()
        _, tid = started_task(drv, "task_confirm", {"k": k})
        w = wait_for(drv, tid, waiting).task.get("status")
        check("the task waits for its answer first", w, "input_required")
        held.gate.set()
        t = wait_for(drv, tid).task
        check("task_timeout while waiting ends the task failed", t.get("status"), "failed")
    finally:
        drv.close()


# 14 ─ leaks ──────────────────────────────────────────────────────────────────
@section("14. leak checks over every log line and response body", kinds=("-",))
def s_leaks(kind):
    check("the run produced log lines to scan", len(LOGS) > 0, True)
    check("the run issued states to look for", len(ISSUED) > 0, True)
    lines = [t for _, t in LOGS]
    for s in SECRETS:
        check(f"no log line holds secret {s[:6]}...", [t[:120] for t in lines if s in t], [])
        check(f"no response body holds secret {s[:6]}...",
              sum(s in b for b in BODIES), 0)
    states = {s for s in ISSUED + SENT if isinstance(s, str) and len(s) >= 16}
    hits = [t[:160] for t in lines if any(s in t for s in states)]
    check("no log line holds a requestState (issued or sent)", hits, [])
    hits = [t[:160] for t in lines if any(a in t for a in ANSWERS)]
    check("no log line holds an answer value", hits, [])


# ── run ──────────────────────────────────────────────────────────────────────
def main():
    global FAIL
    t0 = time.monotonic()
    lg = logging.getLogger("micromcp")
    old = lg.level
    lg.addHandler(_CAP)
    lg.setLevel(logging.DEBUG)
    try:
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
    finally:
        lg.removeHandler(_CAP)
        lg.setLevel(old)
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
