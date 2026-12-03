"""Asking the user (docs/design/ask.md): `ctx.ask` and its relatives, carried
by Multi Round-Trip Requests in an ordinary call and by the Tasks extension's
`input_required` status inside an in-process task, over both transports.

Covers the API tables of section 1, `fields` in every accepted form and each
refusal, keys, rounds, `ask_all` with every kind of question, `can_ask` and
`CannotAsk`, the missing `secret=`, every retry check of 2.2, prompts/get and
resources/read, a streaming tool, sync handlers, the task flow of section 3
end to end, the store changes, the 32-byte `TaskTokens` rule, legacy-era
calls, and that no secret, state, or answer reaches a log line above debug.
InputRequiredResult shapes are checked against the official 2026-07-28 schema
and task shapes against the vendored ext-tasks schema."""
import asyncio
import dataclasses
import datetime
import enum
import io
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
from typing import Literal, NotRequired, TypedDict

# Root names only: the suite also runs against the one-file bundle.
from micromcp import (ASK_TTL, MCP, META_CAPS, META_VER, PROTOCOL, TASK_STATUSES, TASK_TERMINAL,
                      TASKS_EXT, Answer, ASGIServer, CannotAsk, Context, MemoryTaskStore,
                      Server, TaskRecord, TaskTokens, input_request, new_secret, question,
                      url_question)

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


# ── every log record, to show secrets, states, and answers never leak ───────
class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def text(self, level=logging.DEBUG):
        out = []
        for r in self.records:
            if r.levelno >= level:
                msg = r.getMessage()
                if r.exc_info:
                    msg += "\n" + logging.Formatter().formatException(r.exc_info)
                out.append(msg)
        return "\n".join(out)


CAPTURE = Capture()
logging.getLogger("micromcp").addHandler(CAPTURE)
logging.getLogger("micromcp").setLevel(logging.DEBUG)
logging.getLogger("micromcp").propagate = False
# asyncio's own complaints ("Task exception was never retrieved") too: a stop
# that escaped a task would be logged there.
logging.getLogger("asyncio").addHandler(CAPTURE)
logging.getLogger("asyncio").propagate = False

SECRET = "an-ask-secret-of-at-least-32-bytes-0001"
OLD_SECRET = "an-old-ask-secret-being-rotated-out-02"
OTHER_SECRET = "a-completely-different-secret-of-32b"
STATES: set = set()                     # every requestState issued in this run
MARK = "ANSWER-MARKER-7f3a"            # in every answer a client sends here
BODIES: list = []                       # every response body, decoded
BAD_POLLS: list = []                    # task polls that did not fit the schema

# ── schemas ──────────────────────────────────────────────────────────────────
HERE = pathlib.Path(__file__).parent
try:
    from jsonschema import Draft202012Validator
    MCP_SCHEMA = json.loads((HERE / "schemas" / "mcp-2026-07-28.schema.json").read_text())
    TASK_SCHEMA = json.loads((HERE / "schemas" / "tasks-v2.schema.json").read_text())
except ImportError:                       # pragma: no cover - the test group has it
    Draft202012Validator = MCP_SCHEMA = TASK_SCHEMA = None


def valid(schema, shape, value):
    """Schema errors for `value` as `$defs[shape]`, or [] when it fits."""
    if schema is None:
        return []
    v = Draft202012Validator({"$defs": schema["$defs"], "$ref": f"#/$defs/{shape}"})
    return sorted(e.message for e in v.iter_errors(value))


def mcp_valid(shape, value):
    return valid(MCP_SCHEMA, shape, value)


def task_valid(shape, value):
    return valid(TASK_SCHEMA, shape, value)


# ── clients for both transports ──────────────────────────────────────────────
ALL = {"elicitation": {"form": {}, "url": {}}, "sampling": {}, "roots": {}}
FORM = {"elicitation": {}}
EXT = {"extensions": {TASKS_EXT: {}}}


def request(method, params=None, *, caps=None, legacy=False, rid=1, sse=False, user=None):
    """(headers, raw body) for one request."""
    params = dict(params or {})
    hdrs = {"content-type": "application/json",
            "accept": "application/json, text/event-stream" if sse else "application/json"}
    if user is not None:
        hdrs["x-user"] = user
    if legacy:
        hdrs["mcp-protocol-version"] = "2025-11-25"
    else:
        params["_meta"] = {META_VER: PROTOCOL, META_CAPS: ALL if caps is None else caps,
                           **params.get("_meta", {})}
        hdrs.update({"mcp-protocol-version": PROTOCOL, "mcp-method": method})
        name = params.get("taskId") or params.get("name") or params.get("uri")
        if isinstance(name, str):
            hdrs["mcp-name"] = name
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    return hdrs, json.dumps(body).encode()


def frames(data: bytes):
    return [json.loads(ln[6:]) for ln in data.split(b"\n") if ln.startswith(b"data: ")]


class WsgiClient:
    kind = "WSGI"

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
        BODIES.append(data.decode("utf-8", "replace"))
        return box["s"], box["h"], data


LOOP = asyncio.new_event_loop()
threading.Thread(target=LOOP.run_forever, daemon=True).start()


class AsgiClient:
    """Drives the ASGI app on one long-lived loop, as uvicorn would: a task
    must outlive the request that created it."""
    kind = "ASGI"

    def __init__(self, app):
        self.app = app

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
        reply = asyncio.run_coroutine_threadsafe(go(), LOOP).result(15)
        BODIES.append(reply[2].decode("utf-8", "replace"))
        return reply

    def lifespan(self):
        """Startup then shutdown, as uvicorn sends them; what the app sent back."""
        async def go():
            msgs = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
            sent = []

            async def receive():
                return msgs.pop(0)

            async def send(m):
                sent.append(m["type"])
            await self.app({"type": "lifespan"}, receive, send)
            return sent
        return asyncio.run_coroutine_threadsafe(go(), LOOP).result(15)


def rpc(client, method, params=None, **k):
    """(status, body, headers, raw): a JSON body, or an SSE stream's last frame."""
    status, hdrs, data = client.send(*request(method, params, **k))
    if hdrs.get("content-type", "").startswith("text/event-stream"):
        body = frames(data)[-1]
    else:
        body = json.loads(data) if data else None
    res = (body or {}).get("result") or {}
    if isinstance(res.get("requestState"), str):
        STATES.add(res["requestState"])
    return status, body, hdrs, data


def result(reply):
    return reply[1].get("result")


def error(reply):
    e = reply[1].get("error") or {}
    return reply[0], e.get("code"), e.get("message")


def text(reply):
    r = result(reply) or {}
    return "".join(b.get("text", "") for b in r.get("content", []))


def call(client, tool, args=None, *, responses=None, state=None, **k):
    params = {"name": tool, "arguments": args or {}}
    if responses is not None:
        params["inputResponses"] = responses
    if state is not None:
        params["requestState"] = state
    return rpc(client, "tools/call", params, **k)


def accept(content):
    return {"action": "accept", "content": {**content}}


def answer_all(res, content=None):
    """inputResponses answering every request of an InputRequiredResult."""
    out = {}
    for k, req in res["inputRequests"].items():
        if req["method"] == "elicitation/create":
            out[k] = ({"action": "accept"} if req["params"].get("mode") == "url"
                      else accept(content or {}))
        elif req["method"] == "sampling/createMessage":
            out[k] = {"role": "assistant", "content": {"type": "text", "text": MARK},
                      "model": "m", "stopReason": "endTurn"}
        else:
            out[k] = {"roots": [{"uri": "file:///r", "name": MARK}]}
    return out


REFUSED = (400, -32602, "Invalid or expired requestState")
DEFAULT_KEY = re.compile(r"^q\d+-[0-9a-f]{8}$")


def until(pred, limit=60.0):
    # The limit only guards against hanging: a loaded machine can take seconds.
    end = time.monotonic() + limit
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


# ── the tools ────────────────────────────────────────────────────────────────
class Color(enum.Enum):
    RED = "red"
    GREEN = "green"


class Level(enum.Enum):           # not a string Enum: refused in a form
    LOW = 1
    HIGH = 2


class Contact(TypedDict):
    name: str
    email: NotRequired[str]
    age: int | None


class Shape(TypedDict):
    n: int


@dataclasses.dataclass
class Booking:
    when: datetime.date
    seats: int = 1


RAW_SCHEMA = {
    "type": "object",
    "properties": {
        "tier": {"type": "string", "title": "Tier",
                 "oneOf": [{"const": "a", "title": "Gold"}, {"const": "b", "title": "Silver"}]},
        "extras": {"type": "array", "minItems": 1,
                   "items": {"anyOf": [{"const": "x", "title": "X"}, {"const": "y", "title": "Y"}]}},
        "email": {"type": "string", "format": "email"},
        "n": {"type": "number", "minimum": 0},
    },
    "required": ["tier"],
}

SEEN: dict = {}
COUNTS: dict = {}
PROMPT = {"text": "first"}
FIELDS = {"value": None}        # what `fieldcheck` asks with
ROUNDS: list = []
GATE = threading.Event()        # what `t_resume` waits on after its answer
ASK_HELD = threading.Event()    # `abandons`: its question's write is under way
ASK_GO_ON = threading.Event()   # `abandons`: the test has looked; it may return


def bump(name):
    COUNTS[name] = COUNTS.get(name, 0) + 1


def build() -> MCP:
    mcp = MCP("ask-test", "1")

    @mcp.tool
    def add(a: int, b: int) -> dict:
        """No Context and no questions: an ordinary tool beside the asking ones."""
        return {"sum": a + b}

    @mcp.tool
    async def greet(ctx: Context) -> str:
        """The conformance scenario's elicitation tool."""
        a = await ctx.ask("What is your name?", {"name": str}, key="user_name")
        return f"Hello, {a['name']}!"

    @mcp.tool
    async def confirm(ctx: Context) -> dict:
        """One question with the default key; reports the Answer."""
        bump("confirm_before")
        a = await ctx.ask("Delete the files?", {"confirm": bool})
        bump("confirm_after")
        return {"action": a.action, "accepted": a.accepted, "declined": a.declined,
                "cancelled": a.cancelled, "confirm": a.get("confirm", "absent"),
                "content": a.content, "repr": repr(a)}

    @mcp.tool
    async def named(who: str, ctx: Context) -> str:
        """Arguments are bound into the requestState."""
        a = await ctx.ask(f"Greet {who}?", {"ok": bool})
        return f"{who}:{a['ok']}"

    @mcp.tool
    async def twins(ctx: Context) -> dict:
        """The same question twice in one ask_all."""
        a, b = await ctx.ask_all(question("Same?", {"x": bool}), question("Same?", {"x": bool}))
        return {"x": [a.get("x"), b.get("x")]}

    @mcp.tool
    async def steps(ctx: Context) -> str:
        """Three rounds: two questions, one after the other."""
        ROUNDS.append("run")
        a = await ctx.ask("Step 1: name?", {"name": str})
        b = await ctx.ask("Step 2: color?", {"color": str})
        return f"{a['name']}/{b['color']}"

    @mcp.tool
    async def mixed(ctx: Context) -> dict:
        """ask_all with every kind of question."""
        form, url, sample, roots = await ctx.ask_all(
            question("Your name?", {"name": str}),
            url_question("Connect your account", "https://example.com/connect?x=1"),
            input_request("sampling/createMessage",
                          {"messages": [{"role": "user",
                                         "content": {"type": "text", "text": "Hi"}}],
                           "maxTokens": 10}),
            input_request("roots/list", {}, key="client_roots"))
        return {"name": form["name"], "url": [url.action, url.content],
                "sample": sample["content"]["text"] == MARK,
                "roots": roots["roots"][0]["uri"]}

    @mcp.tool
    async def typed(ctx: Context) -> dict:
        """Every allowed Python type; reports what the answer converted to."""
        a = await ctx.ask("All the types", {
            "s": str, "i": int, "f": float, "b": bool, "d": datetime.date,
            "dt": datetime.datetime, "c": Color, "l": Literal["x", "y"], "m": list[Color],
            "note": str | None})
        return {k: type(v).__name__ for k, v in a.content.items()} | {
            "c_is": a["c"] is Color.GREEN, "m_is": a["m"] == [Color.RED, Color.GREEN],
            "i_val": a["i"], "d_val": str(a["d"])}

    @mcp.tool
    async def fieldcheck(ctx: Context) -> str:
        """Asks with whatever FIELDS holds (set by the test)."""
        await ctx.ask("Fields", FIELDS["value"])
        return "answered"

    @mcp.tool
    async def keyed(which: str, ctx: Context) -> str:
        """Bad and duplicate keys."""
        if which == "bad":
            await ctx.ask("x", {"a": str}, key="no spaces allowed")
        elif which == "long":
            await ctx.ask("x", {"a": str}, key="k" * 65)
        elif which == "dup_batch":
            await ctx.ask_all(question("x", {"a": str}, key="same"),
                              question("y", {"a": str}, key="same"))
        elif which == "dup_later":
            await ctx.ask("x", {"a": str}, key="same")
            await ctx.ask("y", {"a": str}, key="same")
        elif which == "notq":
            await ctx.ask_all("not a question")
        return "unreached"

    @mcp.tool
    async def changing(ctx: Context) -> str:
        """Asks what PROMPT holds: a changed question at the same position."""
        a = await ctx.ask(PROMPT["text"], {"ok": bool})
        return f"{PROMPT['text']}:{a['ok']}"

    @mcp.tool
    async def go_url(ctx: Context) -> dict:
        """URL mode alone."""
        a = await ctx.ask_url("Pay here", "https://pay.example.com/checkout")
        return {"action": a.action, "content": a.content}

    @mcp.tool
    def probe(ctx: Context) -> dict:
        """can_ask and can_ask_url, asking nothing."""
        return {"form": ctx.can_ask, "url": ctx.can_ask_url}

    @mcp.tool
    async def guarded(kind: str, ctx: Context) -> str:
        """Catches CannotAsk to fall back."""
        try:
            if kind == "form":
                await ctx.ask("x", {"a": str})
            elif kind == "url":
                await ctx.ask_url("x", "https://example.com/")
            elif kind == "sampling":
                await ctx.ask_all(input_request("sampling/createMessage", {"messages": [],
                                                                           "maxTokens": 1}))
            else:
                await ctx.ask_all(input_request("roots/list", {}))
        except CannotAsk as e:
            return f"fallback: {e}"
        return "asked"

    @mcp.tool
    async def unguarded(ctx: Context, kind: str = "form") -> str:
        """CannotAsk uncaught: -32021 in an ordinary call."""
        if kind == "sampling":
            await ctx.ask_all(input_request("sampling/createMessage",
                                            {"messages": [], "maxTokens": 1}))
        else:
            await ctx.ask("x", {"a": str})
        return "unreached"

    @mcp.tool
    async def capped(ctx: Context) -> str:
        """The conformance capability scenario: sampling when no elicitation."""
        if ctx.can_ask:
            await ctx.ask("x", {"a": str})
        else:
            await ctx.ask_all(input_request("sampling/createMessage",
                                            {"messages": [], "maxTokens": 1}))
        return "done"

    @mcp.tool
    def sync_greet(ctx: Context) -> str:
        """A sync handler: ask_sync never blocks in an ordinary call."""
        SEEN["sync_thread"] = threading.current_thread().name
        SEEN["sync_greet_left"] = False
        try:
            a = ctx.ask_sync("Name?", {"name": str})
            b = ctx.ask_url_sync("Visit", "https://example.com/v")
            c, = ctx.ask_all_sync(question("Again?", {"ok": bool}))
            return f"{a['name']}/{b.action}/{c['ok']}"
        finally:
            SEEN["sync_greet_left"] = True

    @mcp.tool
    async def swallow(ctx: Context) -> str:
        """`except Exception` cannot swallow the stop; `finally` runs."""
        try:
            await ctx.ask("x", {"a": str})
        except Exception:
            return "swallowed"
        finally:
            bump("swallow_finally")
        return "answered"

    @mcp.tool
    def swallow_sync(ctx: Context) -> str:
        """The same from a sync handler."""
        try:
            ctx.ask_sync("x", {"a": str})
        except Exception:
            return "swallowed"
        finally:
            bump("swallow_sync_finally")
        return "answered"

    @mcp.tool
    async def streamer(ctx: Context) -> str:
        """Streams progress, then asks."""
        await ctx.report_progress(1, 2, "before the question")
        a = await ctx.ask("Go on?", {"ok": bool})
        await ctx.report_progress(2, 2, "after")
        return f"ok={a['ok']}"

    @mcp.tool
    async def big_answers(ctx: Context) -> str:
        """Two rounds: the first answer is carried in the second state."""
        a = await ctx.ask("Long text?", {"t": str})
        b = await ctx.ask("Then?", {"ok": bool})
        return f"{len(a['t'])}/{b['ok']}"

    @mcp.tool
    async def shaped(ctx: Context) -> Shape:
        """An outputSchema does not apply to an input_required round."""
        a = await ctx.ask("n?", {"n": int})
        return {"n": a["n"]}

    @mcp.tool
    async def inline_ask_sync_from_async(ctx: Context) -> str:
        """ask_sync from an async handler in an ordinary call: never blocks."""
        a = ctx.ask_sync("x", {"a": str})
        return a["a"]

    @mcp.prompt
    async def pick(topic: str, ctx: Context) -> str:
        """A prompt that asks."""
        a = await ctx.ask("Which context?", {"context": str}, key="user_context")
        return f"{topic} in {a['context']}"

    @mcp.tool(name="pick")
    async def pick_tool(topic: str, ctx: Context) -> str:
        """A tool named as the prompt is, asking the same question."""
        a = await ctx.ask("Which context?", {"context": str}, key="user_context")
        return f"{topic} in {a['context']}"

    @mcp.prompt
    async def needs_url(ctx: Context) -> str:
        """A prompt whose question needs URL mode."""
        return (await ctx.ask_url("sign in", "https://example.com/in")).action

    @mcp.resource("ask://needs")
    async def needs_roots(ctx: Context) -> str:
        """A resource whose question needs the roots capability."""
        (got,) = await ctx.ask_all(input_request("roots/list", {}))
        return str(len(got["roots"]))

    @mcp.tool
    async def raw(ctx: Context) -> str:
        """Raw sampling and roots requests, answered by hand."""
        said, roots = await ctx.ask_all(
            input_request("sampling/createMessage", {"messages": [], "maxTokens": 5},
                          key="said"),
            input_request("roots/list", {}, key="roots"))
        return f"{said['model']} {len(roots['roots'])}"

    @mcp.resource("res://ask/{item}")
    async def asked_resource(item: str, ctx: Context) -> str:
        """A resource that asks."""
        a = await ctx.ask(f"Unlock {item}?", {"ok": bool})
        return f"{item}:{a['ok']}"

    # -- task tools ------------------------------------------------------
    @mcp.tool(task=True)
    async def confirm_delete(filename: str, ctx: Context) -> str:
        """The conformance fixture: one question, then completes."""
        bump("cd_enter")
        a = await ctx.ask(f"Delete {filename}?", {"confirm": bool})
        return f"deleted {filename}" if a.accepted and a["confirm"] else "kept"

    @mcp.tool(task=True)
    async def abandons(ctx: Context) -> str:
        """Gives up on its question while the question is being written, and
        goes on without it."""
        asking = asyncio.ensure_future(ctx.ask("Never mind?", {"ok": bool}))
        for _ in range(6000):           # the bounds only guard a hang
            if ASK_HELD.is_set():
                break
            await asyncio.sleep(0.01)
        asking.cancel()
        try:
            await asking
        except asyncio.CancelledError:
            pass
        bump("abandons_went_on")
        for _ in range(6000):
            if ASK_GO_ON.is_set():
                break
            await asyncio.sleep(0.01)
        return "went on"

    @mcp.tool(task=True)
    def multi_input(ctx: Context) -> str:
        """The conformance fixture, as a sync handler: two at once."""
        a, b = ctx.ask_all_sync(question("Name?", {"name": str}),
                                question("Sure?", {"confirm": bool}))
        return f"{a['name']}/{b['confirm']}"

    @mcp.tool(task=True)
    async def t_seq(ctx: Context) -> str:
        """Two questions in turn, the second the same as the first."""
        a = await ctx.ask("Same question", {"ok": bool})
        b = await ctx.ask("Same question", {"ok": bool})
        return f"{a['ok']}/{b['ok']}"

    @mcp.tool(task=True)
    async def t_gather(ctx: Context) -> str:
        """Two asks awaited together."""
        a, b = await asyncio.gather(ctx.ask("A?", {"a": str}), ctx.ask("B?", {"b": str}))
        return f"{a['a']}/{b['b']}"

    @mcp.tool(task=True)
    def t_wait(ctx: Context) -> str:
        """A sync handler blocked in ask_sync until the end."""
        try:
            ctx.ask_sync("Wait?", {"ok": bool})
            return "answered"
        finally:
            SEEN.setdefault("t_wait_done", []).append(ctx.cancelled)

    @mcp.tool(task=True)
    async def t_await(ctx: Context) -> str:
        """An async handler waiting on its question."""
        try:
            await ctx.ask("Wait?", {"ok": bool})
            return "answered"
        except asyncio.CancelledError:
            SEEN.setdefault("t_await_cancelled", []).append(ctx.cancelled)
            raise

    @mcp.tool(task=True)
    async def t_probe(ctx: Context) -> dict:
        """can_ask in a task."""
        return {"form": ctx.can_ask, "url": ctx.can_ask_url, "task": ctx.task_id is not None}

    @mcp.tool(task=True)
    async def t_resume(ctx: Context) -> str:
        """Holds at GATE after its question is answered."""
        a = await ctx.ask("Go?", {"ok": bool})
        await asyncio.get_running_loop().run_in_executor(None, GATE.wait, 60)
        return f"went {a['ok']}"

    @mcp.tool(task=True)
    async def t_cannot(ctx: Context) -> str:
        """CannotAsk in a task."""
        await ctx.ask("x", {"a": str})
        return "unreached"

    @mcp.tool(task=True)
    async def t_blocking(ctx: Context) -> str:
        """ask_sync from an async handler in a task: refused, never blocks the loop."""
        ctx.ask_sync("x", {"a": str})
        return "unreached"

    @mcp.tool(task=True)
    async def t_keyed(ctx: Context) -> str:
        """An explicit key, then the same key again: refused in a task."""
        await ctx.ask("x", {"a": str}, key="q2")
        await ctx.ask("y", {"a": str})              # default: skips q2
        await ctx.ask("z", {"a": str}, key="q2")
        return "unreached"

    @mcp.tool(task=True)
    def t_url(ctx: Context) -> dict:
        """URL mode and a raw request in a task."""
        u, r = ctx.ask_all_sync(url_question("Go", "https://example.com/t"),
                                input_request("roots/list", {}))
        return {"url": u.action, "roots": len(r["roots"])}

    return mcp


MCP_APP = build()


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


class HeldWorking(MemoryTaskStore):
    """Holds the first `working` write (an answer being recorded) until the
    test opens `gate`, so the request that carried the answer can go away
    while it waits."""
    blocking = True

    def __init__(self):
        super().__init__()
        self.writing, self.gate, self.held = threading.Event(), threading.Event(), False

    def transition(self, task_id, now, **kw):
        if kw.get("status") == "working" and not self.held:
            self.held = True
            self.writing.set()
            self.gate.wait(60)         # only against hanging: the test opens it
        return super().transition(task_id, now, **kw)


class HeldAsk(MemoryTaskStore):
    """Holds the first question's write until the test opens `gate`, or until
    a later write lands first, which lets it go: the order a write that
    jumped its turn leaves behind."""
    blocking = True

    def __init__(self):
        super().__init__()
        self.gate, self.first_done, self.first, self.order = (threading.Event(),
                                                              threading.Event(), True, [])

    def transition(self, task_id, now, **kw):
        first = kw.get("status") == "input_required" and self.first
        if first:
            self.first = False
            ASK_HELD.set()
            self.gate.wait(60)         # only against hanging
        out = super().transition(task_id, now, **kw)
        self.order.append(kw.get("status"))
        (self.first_done if first else self.gate).set()
        return out


def server(kind, **kw):
    kw.setdefault("tasks", MemoryTaskStore())
    cls = Server if kind == "WSGI" else ASGIServer
    app = cls(MCP_APP, **kw)
    return (WsgiClient if kind == "WSGI" else AsgiClient)(app), app


def users(headers):
    """A principal per X-User; 'nosub' has no key to bind to."""
    u = headers.get("x-user")
    if u is None:
        return None
    if ":" in u:                         # "sub:client", the same identity provider
        sub, client = u.split(":")
        return {"sub": sub, "client_id": client, "claims": {"iss": "https://idp.one"}}
    return {"name": u} if u == "nosub" else {"sub": u}


# ═════════════════════════════════════════════════════════════════════════════
def schema_suite():
    # The validators are only worth trusting if they refuse what the schema refuses.
    print("the schemas the checks below validate against")
    if MCP_SCHEMA is None:
        print("  SKIP  jsonschema is not installed: the schema checks pass vacuously")
        return
    ex = {"resultType": "input_required",
          "inputRequests": {"github_login": {"method": "elicitation/create", "params": {
              "mode": "form", "message": "Please provide your GitHub username",
              "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                                  "required": ["name"]}}}},
          "requestState": "AEAD-protected blob"}
    check("the MRTR page's example fits InputRequiredResult", mcp_valid("InputRequiredResult", ex),
          [])
    bad = {"resultType": "input_required", "inputRequests": {"x": {
        "method": "elicitation/create", "params": {"message": "no schema"}}}}
    check("a form request without requestedSchema is rejected",
          bool(mcp_valid("InputRequiredResult", bad)), True)
    nested = {"mode": "form", "message": "m", "requestedSchema": {
        "type": "object", "properties": {"o": {"type": "object", "properties": {}}}}}
    check("a nested object in requestedSchema is rejected",
          bool(mcp_valid("ElicitRequestFormParams", nested)), True)
    check("an ElicitResult fits", mcp_valid("ElicitResult", {"action": "decline"}), [])
    task = {"resultType": "complete", "taskId": "t", "status": "input_required",
            "createdAt": "2025-11-25T10:30:00Z", "lastUpdatedAt": "2025-11-25T10:30:00Z",
            "ttlMs": 60000, "inputRequests": ex["inputRequests"]}
    check("the tasks spec's input_required shape fits GetTaskResult",
          task_valid("GetTaskResult", task), [])
    check("an input_required task without inputRequests is rejected",
          bool(task_valid("GetTaskResult", {k: v for k, v in task.items() if k != "inputRequests"})),
          True)


def api_suite():
    print("question(): fields in each accepted form")
    q = question("Hi", {"confirm": bool, "note": str | None})
    check("a dict of types: the schema", q.params, {
        "mode": "form", "message": "Hi",
        "requestedSchema": {"type": "object",
                            "properties": {"confirm": {"type": "boolean"}, "note": {"type": "string"}},
                            "required": ["confirm"]}})
    check("... is a valid ElicitRequest", mcp_valid("ElicitRequest", q.request()), [])
    q = question("All", {"s": str, "i": int, "f": float, "b": bool, "d": datetime.date,
                         "dt": datetime.datetime, "c": Color, "l": Literal["x", "y"],
                         "m": list[Color], "lm": list[Literal["p", "q"]]})
    check("every allowed type", q.params["requestedSchema"]["properties"], {
        "s": {"type": "string"}, "i": {"type": "integer"}, "f": {"type": "number"},
        "b": {"type": "boolean"}, "d": {"type": "string", "format": "date"},
        "dt": {"type": "string", "format": "date-time"},
        "c": {"type": "string", "enum": ["red", "green"]},
        "l": {"type": "string", "enum": ["x", "y"]},
        "m": {"type": "array", "items": {"type": "string", "enum": ["red", "green"]}},
        "lm": {"type": "array", "items": {"type": "string", "enum": ["p", "q"]}}})
    check("... all required", q.params["requestedSchema"]["required"],
          ["s", "i", "f", "b", "d", "dt", "c", "l", "m", "lm"])
    check("... a valid ElicitRequest", mcp_valid("ElicitRequest", q.request()), [])
    q = question("C", Contact)
    check("a TypedDict: NotRequired and X | None are not required", q.params["requestedSchema"], {
        "type": "object", "properties": {"name": {"type": "string"}, "email": {"type": "string"},
                                         "age": {"type": "integer"}}, "required": ["name"]})
    q = question("B", Booking)
    check("a dataclass: a field with a default is not required", q.params["requestedSchema"], {
        "type": "object", "properties": {"when": {"type": "string", "format": "date"},
                                         "seats": {"type": "integer"}}, "required": ["when"]})
    q = question("R", RAW_SCHEMA)
    check("a ready JSON Schema: kept as given", q.params["requestedSchema"], RAW_SCHEMA)
    check("... and copied, not shared", q.params["requestedSchema"] is RAW_SCHEMA, False)
    check("... a valid ElicitRequest", mcp_valid("ElicitRequest", q.request()), [])
    check("an optional enum is not required",
          question("O", {"color": Color | None}).params["requestedSchema"],
          {"type": "object", "properties": {"color": {"type": "string", "enum": ["red", "green"]}}})
    check("an empty form (a plain confirmation) is allowed",
          question("OK?", {}).params["requestedSchema"], {"type": "object", "properties": {}})
    check("a field named 'type' in a dict of types is a field, not a schema",
          question("T", {"type": str}).params["requestedSchema"]["properties"],
          {"type": {"type": "string"}})
    q = url_question("Go", "https://example.com/a?b=1")
    check("url_question: the request", q.request(), {
        "method": "elicitation/create",
        "params": {"mode": "url", "message": "Go", "url": "https://example.com/a?b=1"}})
    check("... a valid ElicitRequest", mcp_valid("ElicitRequest", q.request()), [])
    q = input_request("roots/list", None)
    check("input_request: roots/list, params None is {}", q.request(),
          {"method": "roots/list", "params": {}})
    check("... a valid InputRequest", mcp_valid("InputRequest", q.request()), [])
    q = input_request("sampling/createMessage", {"messages": [], "maxTokens": 5}, key="s1")
    check("input_request: sampling, an explicit key",
          (q.request()["method"], q.key), ("sampling/createMessage", "s1"))

    print("question(): refusals (ValueError: a handler bug)")
    for label, fields in [
        ("a nested object (a TypedDict field)", {"who": Contact}),
        ("a list of ints", {"xs": list[int]}),
        ("a list of strings", {"tags": list[str]}),
        ("a bare list", {"xs": list}),
        ("bytes", {"blob": bytes}),
        ("a dataclass as a field", {"thing": Booking}),
        ("a dict", {"d": dict}),
        ("a set", {"s": set[str]}),
        ("a tuple", {"t": tuple[str, str]}),
        ("an Enum with int values", {"l": Level}),
        ("a Literal of ints", {"l": Literal[1, 2]}),
        ("a union of two types", {"u": int | str}),
        ("Any-like: object", {"o": object}),
        ("a string annotation", {"s": "str"}),
        ("a non-str field name", {1: str}),
        ("an empty field name", {"": str}),
        ("fields that are not a dict or class", 5),
        ("a plain class", Color),
        ("a schema with a nested object",
         {"type": "object", "properties": {"o": {"type": "object", "properties": {}}}}),
        ("a schema with an unsupported keyword",
         {"type": "object", "properties": {"s": {"type": "string", "pattern": "x"}}}),
        ("a schema with an unknown format",
         {"type": "object", "properties": {"s": {"type": "string", "format": "ipv4"}}}),
        ("a schema whose required names a missing property",
         {"type": "object", "properties": {}, "required": ["x"]}),
        ("a schema with an array of free strings",
         {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "string"}}}}),
        ("a schema with $defs", {"type": "object", "properties": {}, "$defs": {}}),
        ("a titled option without its title",
         {"type": "object", "properties": {"e": {"type": "string", "oneOf": [{"const": "a"}]}}}),
        ("a schema with a non-str enum",
         {"type": "object", "properties": {"e": {"type": "string", "enum": [1]}}}),
        # Keys alone were checked: no answer could pass minLength "3" (the
        # check failed inside), so the question was asked again forever.
        ("a schema with a keyword value of the wrong kind",
         {"type": "object", "properties": {"s": {"type": "string", "minLength": "3"}}}),
    ]:
        check(f"refused: {label}", raises(lambda f=fields: question("x", f), ValueError),
              "ValueError")
    check("message must be a str", raises(lambda: question(5, {}), TypeError), "TypeError")
    for bad in ("has space", "", "k" * 65, "é", "a/b", "a:b", 5):
        check(f"key {bad!r} refused", raises(lambda b=bad: question("x", {}, key=b), ValueError),
              "ValueError")
    check("a key of 64 of [A-Za-z0-9_.-] is fine",
          question("x", {}, key="aZ0_.-" + "k" * 58).key, "aZ0_.-" + "k" * 58)
    for bad in ("not a url", "/relative", "https://", "https://ex ample.com", 5, None):
        check(f"url_question: {bad!r} refused",
              raises(lambda b=bad: url_question("x", b), ValueError), "ValueError")
    check("input_request: elicitation/create refused (use question)",
          raises(lambda: input_request("elicitation/create", {}), ValueError), "ValueError")
    check("input_request: an unknown method refused",
          raises(lambda: input_request("tools/call", {}), ValueError), "ValueError")
    check("input_request: params not a dict refused",
          raises(lambda: input_request("roots/list", [1]), ValueError), "ValueError")
    check("input_request: params not JSON refused",
          raises(lambda: input_request("roots/list", {"x": object()}), ValueError), "ValueError")

    print("Answer")
    a = Answer("accept", {"x": 1})
    check("accept: the flags", (a.accepted, a.declined, a.cancelled), (True, False, False))
    check("accept: a field and get", (a["x"], a.get("x"), a.get("y", "d")), (1, 1, "d"))
    check("accept: a missing field is a KeyError", raises(lambda: a["y"], KeyError), "KeyError")
    d = Answer("decline")
    check("decline: the flags and no content",
          (d.accepted, d.declined, d.cancelled, d.content), (False, True, False, None))
    check("decline: answer['x'] is a KeyError", raises(lambda: d["x"], KeyError), "KeyError")
    check("decline: get gives the default", d.get("x", 7), 7)
    check("cancel: the flags", Answer("cancel").cancelled, True)
    check("repr names fields, never values", repr(Answer("accept", {"pw": MARK})),
          "Answer('accept', fields=['pw'])")
    check("equality", (Answer("accept", {"a": 1}) == Answer("accept", {"a": 1}),
                       Answer("decline") == Answer("cancel")), (True, False))
    check("CannotAsk is a plain Exception, which a handler may catch",
          issubclass(CannotAsk, Exception), True)


class _NoRunner:
    def start(self, *a): return None
    def get(self, *a): return None
    def cancel(self, *a): return None


def _ctx_tool(ctx: Context) -> str:
    return "x"


def options_suite():
    print("server options: secret= and ask_ttl=; TaskTokens' 32-byte minimum")
    mini = MCP("mini", "1")
    for bad in ("short", "x" * 31, b"y" * 31, ["x" * 32, "short"], [], 12345, "é" * 15):
        check(f"secret={bad!r:.24} refused", raises(lambda b=bad: Server(mini, secret=b), ValueError),
              "ValueError")
    for good in ("x" * 32, b"y" * 32, ["x" * 32, b"z" * 40], "é" * 16):
        check(f"secret={good!r:.24} accepted", raises(lambda g=good: Server(mini, secret=g),
                                                      Exception), None)
    for bad in (0, -1, float("inf"), float("nan"), True, "60", None):
        check(f"ask_ttl={bad!r} refused",
              raises(lambda b=bad: Server(mini, secret=SECRET, ask_ttl=b), ValueError), "ValueError")
    check("ask_ttl is checked without a secret too",
          raises(lambda: Server(mini, ask_ttl=0), ValueError), "ValueError")
    check("ASK_TTL is the default", (ASK_TTL, Server(mini).ask_ttl), (600.0, 600.0))
    check("TaskTokens refuses 31 bytes", raises(lambda: TaskTokens("x" * 31), ValueError),
          "ValueError")
    check("TaskTokens refuses 31 bytes in a rotation list",
          raises(lambda: TaskTokens(["x" * 32, b"y" * 31]), ValueError), "ValueError")
    check("TaskTokens takes 32 bytes", type(TaskTokens(b"x" * 32)).__name__, "TaskTokens")

    print("a tool with runner= takes no Context, so it cannot ask")
    check("registering one is refused",
          raises(lambda: MCP("r", "1").tool(_ctx_tool, task=True, runner=_NoRunner()), ValueError),
          "ValueError")

    print("a secret generator")
    made = new_secret()
    check("new_secret(): a str of URL-safe characters, well over 32 bytes",
          (isinstance(made, str), bool(re.fullmatch(r"[A-Za-z0-9_-]{64}", made))), (True, True))
    check("  different every time", len({new_secret() for _ in range(50)}), 50)
    check("  accepted as a server secret", isinstance(Server(MCP("g", "1"), secret=made), Server),
          True)
    check("  and as a TaskTokens secret",
          TaskTokens(made).read(TaskTokens(made).issue({}, 1.0), 2.0), ({}, 1.0))
    run = subprocess.run([sys.executable, "-m", "micromcp", "secret"], capture_output=True,
                         text=True, env={**os.environ}, timeout=30)
    line = run.stdout.strip()
    check("`python -m micromcp secret` prints one secret and nothing else",
          (run.returncode, bool(re.fullmatch(r"[A-Za-z0-9_-]{64}", line)), run.stderr),
          (0, True, ""))
    check("  which a server accepts", isinstance(Server(MCP("g", "1"), secret=line), Server), True)
    run = subprocess.run([sys.executable, "-m", "micromcp", "nope"], capture_output=True, text=True,
                         env={**os.environ}, timeout=30)
    check("an unknown command: usage, exit 2", (run.returncode, "usage:" in run.stdout), (2, True))
    try:
        TaskTokens("short")
        told = ""
    except ValueError as exc:
        told = str(exc)
    check("a short secret's error says how to make one", "python -m micromcp secret" in told, True)


def store_suite():
    print("the store: input_required (docs/design/ask.md, section 3)")
    check("TASK_STATUSES gains input_required, which is not terminal",
          ("input_required" in TASK_STATUSES, "input_required" in TASK_TERMINAL), (True, False))
    st = MemoryTaskStore()
    QS = {"q1": question("x", {}).request()}
    st.create(TaskRecord(task_id="t", owner=None, tool="x", status="working", created=1.0,
                         updated=1.0, deadline=50.0, expires=100.0))
    check("a new record has no input_requests", st.get("t", 2).input_requests, None)
    check("working -> input_required stores the questions",
          (st.transition("t", 2, expect="working", status="input_required", input_requests=QS),
           st.get("t", 2).input_requests), (True, QS))
    check("set_message, heartbeat, and request_cancel apply while input_required",
          (st.set_message("t", "m", 3), st.heartbeat("t", 3), st.request_cancel("t", 3)),
          (True, False, True))
    check("a tuple expect leaves input_required for working, clearing the questions",
          (st.transition("t", 4, expect=("working", "input_required"), status="working"),
           st.get("t", 4).input_requests), (True, None))


# ═════════════════════════════════════════════════════════════════════════════
def inline_suite(kind):
    T = f"[{kind}] "
    c, _ = server(kind, secret=SECRET)

    print(f"\n{kind}: one round (the conformance elicitation tool)")
    r1 = call(c, "greet")
    res = result(r1)
    check(T + "HTTP 200, an InputRequiredResult", (r1[0], res.get("resultType")),
          (200, "input_required"))
    check(T + "exactly resultType, inputRequests, requestState, and _meta",
          sorted(res), ["_meta", "inputRequests", "requestState", "resultType"])
    check(T + "valid as InputRequiredResult (official schema)",
          mcp_valid("InputRequiredResult", res), [])
    check(T + "the explicit key, an elicitation/create",
          (list(res["inputRequests"]), res["inputRequests"]["user_name"]["method"]),
          (["user_name"], "elicitation/create"))
    params = res["inputRequests"]["user_name"]["params"]
    check(T + "the request: mode form, the message, a required string",
          params, {"mode": "form", "message": "What is your name?",
                   "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                                       "required": ["name"]}})
    check(T + "... a valid ElicitRequest (official schema)",
          mcp_valid("ElicitRequest", res["inputRequests"]["user_name"]), [])
    check(T + "no isError, no ttlMs, no cacheScope",
          ("isError" in res, "ttlMs" in res, "cacheScope" in res), (False, False, False))
    check(T + "the server _meta is there", "io.modelcontextprotocol/serverInfo" in res["_meta"],
          True)
    r2 = call(c, "greet", responses={"user_name": accept({"name": "Alice"})},
              state=res["requestState"], rid=2)
    check(T + "the retry completes", (r2[0], result(r2)["resultType"], text(r2)),
          (200, "complete", "Hello, Alice!"))
    check(T + "... and its result carries no requestState, no isError",
          ("requestState" in result(r2), "isError" in result(r2)), (False, False))
    check(T + "valid as CallToolResult", mcp_valid("CallToolResult", result(r2)), [])

    r = call(c, "confirm_delete", {"filename": "f"})        # tasks not declared: ALL only
    check(T + "a task=True tool called without the extension asks by MRTR",
          result(r)["resultType"], "input_required")

    r = call(c, "add", {"a": 2, "b": 3})
    check(T + "a tool that asks nothing is untouched by all this",
          (r[0], result(r)["resultType"], result(r)["structuredContent"]),
          (200, "complete", {"sum": 5}))

    print(f"{kind}: inputResponses without requestState, extra keys, wrong keys")
    r = call(c, "greet", responses={"user_name": accept({"name": "Bo"}),
                                    "unknown_extra": accept({"foo": "bar"})})
    check(T + "accepted without a state; unknown keys ignored", text(r), "Hello, Bo!")
    r = call(c, "greet", responses={"wrong_key": accept({"name": "x"})})
    check(T + "a wrong key: asked again, not an error",
          (r[0], result(r)["resultType"], list(result(r)["inputRequests"])),
          (200, "input_required", ["user_name"]))

    print(f"{kind}: the Answer the handler sees, default keys, replay from the top")
    COUNTS.clear()
    r1 = call(c, "confirm")
    keys = list(result(r1)["inputRequests"])
    check(T + "a default key is q<position>-<8 hex digits>",
          (len(keys), bool(DEFAULT_KEY.match(keys[0])), keys[0].startswith("q1-")),
          (1, True, True))
    check(T + "the handler stopped at the ask", (COUNTS.get("confirm_before"),
                                                 COUNTS.get("confirm_after")), (1, None))
    st1 = result(r1)["requestState"]
    r2 = call(c, "confirm", responses={keys[0]: accept({"confirm": True})}, state=st1)
    sc = result(r2)["structuredContent"]
    check(T + "accept: action, flags, content", (sc["action"], sc["accepted"], sc["content"]),
          ("accept", True, {"confirm": True}))
    check(T + "the handler ran again from the top",
          (COUNTS["confirm_before"], COUNTS["confirm_after"]), (2, 1))
    check(T + "the same question gets the same key on a new call",
          list(result(call(c, "confirm"))["inputRequests"]), keys)
    for action in ("decline", "cancel"):
        r = call(c, "confirm", responses={keys[0]: {"action": action}})
        sc = result(r)["structuredContent"]
        check(T + f"{action}: no content, get() gives the default",
              (sc["action"], sc["content"], sc["confirm"], sc["accepted"]),
              (action, None, "absent", False))
    r = call(c, "confirm", responses={keys[0]: {"action": "decline",
                                                "content": {"confirm": "junk"}}})
    check(T + "decline ignores any content sent with it",
          result(r)["structuredContent"]["content"], None)

    print(f"{kind}: unusable responses are asked again, under the same key")
    for label, resp in [
        ("an unknown action", {"action": "maybe"}),
        ("no action", {"content": {"confirm": True}}),
        ("accept without content", {"action": "accept"}),
        ("accept with content not an object", {"action": "accept", "content": [True]}),
        ("accept missing a required field", accept({})),
        ("accept with a wrong type", accept({"confirm": "yes"})),
    ]:
        r = call(c, "confirm", responses={keys[0]: resp})
        check(T + f"{label}: input_required again, same key",
              (r[0], result(r)["resultType"], list(result(r)["inputRequests"])),
              (200, "input_required", keys))
    r = call(c, "confirm", responses={keys[0]: accept({"confirm": False, "extra": MARK})})
    check(T + "extra fields beside the schema's are kept (JSON Schema allows them)",
          result(r)["structuredContent"]["content"], {"confirm": False, "extra": MARK})

    print(f"{kind}: several rounds, each with a new state")
    ROUNDS.clear()
    r1 = call(c, "steps")
    k1 = list(result(r1)["inputRequests"])
    r2 = call(c, "steps", responses={k1[0]: accept({"name": "Ann"})},
              state=result(r1)["requestState"])
    res2 = result(r2)
    k2 = list(res2["inputRequests"])
    check(T + "round 2: another question, a new key at position 2",
          (res2["resultType"], k2[0].startswith("q2-"), k2 != k1), ("input_required", True, True))
    check(T + "round 2: a different requestState", res2["requestState"] != result(r1)["requestState"],
          True)
    r3 = call(c, "steps", responses={k2[0]: accept({"color": "blue"})},
              state=res2["requestState"])
    check(T + "round 3: complete, the first answer came from the state", text(r3), "Ann/blue")
    check(T + "the handler ran once per round", len(ROUNDS), 3)
    r3b = call(c, "steps", responses={k2[0]: accept({"color": "red"})},
               state=result(r1)["requestState"])
    check(T + "round 1's state with round 2's answer: step 1 is asked again",
          list(result(r3b)["inputRequests"]), k1)
    r = call(c, "steps", responses={k1[0]: accept({"name": "Zed"}), k2[0]: accept({"color": "x"})},
             state=res2["requestState"])
    check(T + "the state's answer wins over one resent for the same key", text(r), "Ann/x")

    print(f"{kind}: ask_all with mixed questions, partial answers carried")
    r1 = call(c, "mixed")
    res = result(r1)
    reqs = res["inputRequests"]
    check(T + "four requests, one round", sorted(q["method"] for q in reqs.values()),
          ["elicitation/create", "elicitation/create", "roots/list", "sampling/createMessage"])
    check(T + "valid as InputRequiredResult", mcp_valid("InputRequiredResult", res), [])
    sampling = next(q for q in reqs.values() if q["method"] == "sampling/createMessage")
    check(T + "the raw sampling request's params pass through", sampling["params"],
          {"messages": [{"role": "user", "content": {"type": "text", "text": "Hi"}}],
           "maxTokens": 10})
    check(T + "the raw request's explicit key, the rest default",
          ("client_roots" in reqs, sum(bool(DEFAULT_KEY.match(k)) for k in reqs)), (True, 3))
    every = answer_all(res, {"name": "Cy"})
    form_key = next(k for k, q in reqs.items() if q["params"].get("mode") == "form")
    half = {k: v for k, v in every.items() if k in (form_key, "client_roots")}
    r2 = call(c, "mixed", responses=half, state=res["requestState"])
    check(T + "half answered: only the other half asked again",
          sorted(result(r2)["inputRequests"]), sorted(set(reqs) - set(half)))
    rest = {k: v for k, v in every.items() if k not in half}
    r3 = call(c, "mixed", responses=rest, state=result(r2)["requestState"])
    check(T + "the rest answered, the first half from the state: complete",
          result(r3)["structuredContent"],
          {"name": "Cy", "url": ["accept", None], "sample": True, "roots": "file:///r"})
    r = call(c, "mixed", responses={**every, form_key: accept({"name": 5})},
             state=res["requestState"])
    check(T + "one answer unusable, the rest usable: only that one is asked again",
          list(result(r)["inputRequests"]), [form_key])
    r = call(c, "twins")
    check(T + "two identical questions in one ask_all: two distinct default keys",
          len(result(r)["inputRequests"]), 2)

    print(f"{kind}: raw answers must have the shape of their result")
    both = {"sampling": {}, "roots": {}}
    r1 = call(c, "raw", caps=both)
    st = result(r1)["requestState"]
    good_said = {"role": "assistant", "model": "m1", "content": {"type": "text", "text": "hi"}}
    r2 = call(c, "raw", caps=both, state=st,
              responses={"said": {"garbage": True}, "roots": {"roots": "nope"}})
    check(T + "answers without their result's shape are asked again, both",
          (result(r2)["resultType"], sorted(result(r2)["inputRequests"])),
          ("input_required", ["roots", "said"]))
    r3 = call(c, "raw", caps=both, state=result(r2)["requestState"],
              responses={"said": good_said, "roots": {"roots": [{"uri": "file:///a"}, {"uri": 3}]}})
    check(T + "  a roots entry without a string uri is unusable; the good answer is kept",
          sorted(result(r3)["inputRequests"]), ["roots"])
    r4 = call(c, "raw", caps=both, state=result(r3)["requestState"],
              responses={"roots": {"roots": [{"uri": "file:///a"}]}})
    check(T + "  well-shaped answers complete the call", text(r4), "m1 1")
    r5 = call(c, "raw", caps=both, state=st,
              responses={"said": {**good_said, "content": [{"type": "text", "text": "a"}]},
                         "roots": {"roots": []}})
    check(T + "  sampling content may be one block or a list", text(r5), "m1 0")

    print(f"{kind}: every type, converted as a tool's arguments are")
    r1 = call(c, "typed")
    k = list(result(r1)["inputRequests"])[0]
    wire = result(r1)["inputRequests"][k]["params"]
    check(T + "the form on the wire: a valid ElicitRequestFormParams, the optional one not required",
          (mcp_valid("ElicitRequestFormParams", wire), wire["requestedSchema"]["required"]),
          ([], ["s", "i", "f", "b", "d", "dt", "c", "l", "m"]))
    r2 = call(c, "typed", responses={k: accept({
        "s": "x", "i": 5.0, "f": 1.5, "b": True, "d": "2026-01-02",
        "dt": "2026-01-02T03:04:05+00:00", "c": "green", "l": "y", "m": ["red", "green"]})},
        state=result(r1)["requestState"])
    check(T + "str, int (from 5.0), float, bool, date, datetime, Enum, Literal, list[Enum]",
          result(r2)["structuredContent"], {
              "s": "str", "i": "int", "f": "float", "b": "bool", "d": "date",
              "dt": "datetime", "c": "Color", "l": "str", "m": "list",
              "c_is": True, "m_is": True, "i_val": 5, "d_val": "2026-01-02"})
    r = call(c, "typed", responses={k: accept({
        "s": "x", "i": 5, "f": 1, "b": True, "d": "not a date", "dt": "2026-01-02T03:04:05",
        "c": "green", "l": "y", "m": []})})
    check(T + "a value that fails its format: asked again", result(r)["resultType"],
          "input_required")
    r = call(c, "typed", responses={k: accept({
        "s": "x", "i": 5, "f": 1, "b": True, "d": "2026-01-02", "dt": "2026-01-02T03:04:05",
        "c": "purple", "l": "y", "m": []})})
    check(T + "a value outside its enum: asked again", result(r)["resultType"], "input_required")

    print(f"{kind}: fields refused inside a handler: an isError result")
    for label, fields in [("a nested object", {"who": Contact}), ("list[int]", {"x": list[int]}),
                          ("a nested schema", {"type": "object",
                                               "properties": {"o": {"type": "object"}}})]:
        FIELDS["value"] = fields
        r = call(c, "fieldcheck")
        check(T + f"{label}: isError, the ValueError text",
              (r[0], result(r).get("isError"), "cannot be asked" in text(r) or "flat" in text(r)),
              (200, True, True))

    print(f"{kind}: keys")
    for which, phrase in [("bad", "key must match"), ("long", "key must match"),
                          ("dup_batch", "used twice"), ("dup_later", "used twice"),
                          ("notq", "ask_all takes")]:
        r = call(c, "keyed", {"which": which})
        if which == "dup_later":
            # The first ask stops the handler; answer it to reach the second.
            k = list(result(r)["inputRequests"])[0]
            r = call(c, "keyed", {"which": which}, responses={k: accept({"a": "1"})},
                     state=result(r)["requestState"])
        check(T + f"{which}: isError naming the problem",
              (result(r).get("isError"), phrase in text(r)), (True, True))
    PROMPT["text"] = "first"
    r1 = call(c, "changing")
    old = list(result(r1)["inputRequests"])[0]
    PROMPT["text"] = "second"
    r2 = call(c, "changing", responses={old: accept({"ok": True})},
              state=result(r1)["requestState"])
    new = list(result(r2)["inputRequests"])
    check(T + "a changed question at the same position: asked again, under a new key",
          (result(r2)["resultType"], new[0] != old, new[0].startswith("q1-")),
          ("input_required", True, True))
    r3 = call(c, "changing", responses={new[0]: accept({"ok": False})},
              state=result(r2)["requestState"])
    check(T + "... and its own answer completes it", text(r3), "second:False")

    print(f"{kind}: URL mode")
    r1 = call(c, "go_url")
    req = list(result(r1)["inputRequests"].values())[0]
    check(T + "the request: mode url, the url, no schema", req["params"],
          {"mode": "url", "message": "Pay here", "url": "https://pay.example.com/checkout"})
    k = list(result(r1)["inputRequests"])[0]
    r2 = call(c, "go_url", responses={k: {"action": "accept", "content": {"ignored": 1}}})
    check(T + "accept: an Answer with no content", result(r2)["structuredContent"],
          {"action": "accept", "content": None})

    print(f"{kind}: can_ask and CannotAsk")
    for caps, want in [({}, (False, False)), (FORM, (True, False)),
                       ({"elicitation": {"form": {}}}, (True, False)),
                       ({"elicitation": {"url": {}}}, (False, True)), (ALL, (True, True)),
                       ({"elicitation": True}, (False, False)), ({"sampling": {}}, (False, False))]:
        r = call(c, "probe", caps=caps)
        sc = result(r)["structuredContent"]
        check(T + f"caps {json.dumps(caps)}: can_ask, can_ask_url", (sc["form"], sc["url"]), want)
    for kind_, caps, phrase in [("form", {}, "elicitation capability"),
                                ("form", {"elicitation": {"url": {}}}, "elicitation capability"),
                                ("url", FORM, "with URL mode"),
                                ("url", {}, "elicitation capability"),
                                ("sampling", FORM, "sampling capability"),
                                ("roots", FORM, "roots capability")]:
        r = call(c, "guarded", {"kind": kind_}, caps=caps)
        check(T + f"{kind_} without its capability: CannotAsk, caught",
              (text(r).startswith("fallback:"), phrase in text(r)), (True, True))
    for kind_, caps in [("sampling", {"sampling": {}}), ("roots", {"roots": {}})]:
        r = call(c, "guarded", {"kind": kind_}, caps=caps)
        check(T + f"{kind_} with its capability: asked", result(r)["resultType"],
              "input_required")
    n = len(CAPTURE.records)
    r = call(c, "unguarded", caps={})
    check(T + "CannotAsk uncaught: -32021 under 400, naming the capability to declare",
          (error(r)[:2], r[1]["error"].get("data")),
          ((400, -32021), {"requiredCapabilities": {"elicitation": {}}}))
    r = call(c, "unguarded", caps={"elicitation": {"url": {}}})
    check(T + "  a client with URL mode only is told form mode is what is missing",
          r[1]["error"]["data"], {"requiredCapabilities": {"elicitation": {"form": {}}}})
    r = call(c, "unguarded", {"kind": "sampling"}, caps=FORM)
    check(T + "  a raw sampling request names sampling",
          (error(r)[:2], r[1]["error"].get("data")),
          ((400, -32021), {"requiredCapabilities": {"sampling": {}}}))
    r = rpc(c, "prompts/get", {"name": "needs_url"}, caps=FORM)
    check(T + "  a prompt: -32021 naming URL mode, not a 500",
          (error(r)[:2], r[1]["error"]["data"]),
          ((400, -32021), {"requiredCapabilities": {"elicitation": {"url": {}}}}))
    r = rpc(c, "resources/read", {"uri": "ask://needs"}, caps=FORM)
    check(T + "  a resource: -32021 naming roots, not a 500",
          (error(r)[:2], r[1]["error"]["data"]),
          ((400, -32021), {"requiredCapabilities": {"roots": {}}}))
    check(T + "  none of these is logged as a handler failure",
          [x.getMessage() for x in CAPTURE.records[n:] if x.levelno >= logging.WARNING], [])
    r = call(c, "capped", caps={"sampling": {}})
    methods = [q["method"] for q in result(r)["inputRequests"].values()]
    check(T + "the capability scenario: sampling only, no elicitation",
          methods, ["sampling/createMessage"])

    print(f"{kind}: an outputSchema does not apply to input_required")
    r1 = call(c, "shaped")
    check(T + "input_required, not an isError for the missing structuredContent",
          (result(r1)["resultType"], "isError" in result(r1)), ("input_required", False))
    k = list(result(r1)["inputRequests"])[0]
    r2 = call(c, "shaped", responses={k: accept({"n": 3})}, state=result(r1)["requestState"])
    check(T + "the final result is checked against it as usual",
          (result(r2)["structuredContent"], result(r2).get("isError")), ({"n": 3}, None))

    print(f"{kind}: a handler cannot swallow the stop")
    COUNTS.clear()
    for name, counter in (("swallow", "swallow_finally"), ("swallow_sync", "swallow_sync_finally")):
        r = call(c, name)
        check(T + f"{name}: except Exception does not catch it; finally runs",
              (result(r)["resultType"], COUNTS.get(counter)), ("input_required", 1))
        k = list(result(r)["inputRequests"])[0]
        r2 = call(c, name, responses={k: accept({"a": "v"})}, state=result(r)["requestState"])
        check(T + f"{name}: the retry completes", (text(r2), COUNTS.get(counter)),
              ("answered", 2))

    print(f"{kind}: sync handlers")
    r1 = call(c, "sync_greet")
    # Not a duration: the handler's thread had left ask_sync (its finally
    # ran) by the time the answer came back, so nothing was left blocked.
    check(T + "ask_sync stops the handler at once (no blocking)",
          (result(r1)["resultType"], SEEN.get("sync_greet_left")), ("input_required", True))
    check(T + "the handler ran on a pool thread", SEEN["sync_thread"].startswith("micromcp-"),
          True)
    k1 = list(result(r1)["inputRequests"])
    r2 = call(c, "sync_greet", responses={k1[0]: accept({"name": "Di"})},
              state=result(r1)["requestState"])
    k2 = list(result(r2)["inputRequests"])
    check(T + "ask_url_sync: the next round asks a URL question",
          result(r2)["inputRequests"][k2[0]]["params"]["mode"], "url")
    r3 = call(c, "sync_greet", responses={k2[0]: {"action": "decline"}},
              state=result(r2)["requestState"])
    k3 = list(result(r3)["inputRequests"])
    r4 = call(c, "sync_greet", responses={k3[0]: accept({"ok": True})},
              state=result(r3)["requestState"])
    check(T + "ask_all_sync: four rounds to the end", text(r4), "Di/decline/True")
    r = call(c, "inline_ask_sync_from_async")
    check(T + "ask_sync in an async handler, inline: it stops, it never blocks",
          result(r)["resultType"], "input_required")

    print(f"{kind}: prompts/get and resources/read")
    r1 = rpc(c, "prompts/get", {"name": "pick", "arguments": {"topic": "cats"}})
    res = result(r1)
    check(T + "prompts/get: an InputRequiredResult",
          (r1[0], res["resultType"], list(res["inputRequests"])),
          (200, "input_required", ["user_context"]))
    check(T + "valid as InputRequiredResult", mcp_valid("InputRequiredResult", res), [])
    r2 = rpc(c, "prompts/get", {"name": "pick", "arguments": {"topic": "cats"},
                                "inputResponses": {"user_context": accept({"context": "a box"})},
                                "requestState": res["requestState"]})
    check(T + "prompts/get: then a GetPromptResult",
          (result(r2)["resultType"], result(r2)["messages"][0]["content"]["text"]),
          ("complete", "cats in a box"))
    check(T + "valid as GetPromptResult", mcp_valid("GetPromptResult", result(r2)), [])
    r = rpc(c, "prompts/get", {"name": "pick", "arguments": {"topic": "dogs"},
                               "inputResponses": {"user_context": accept({"context": "x"})},
                               "requestState": res["requestState"]})
    check(T + "prompts/get: another argument with the old state is refused", error(r), REFUSED)
    r = call(c, "pick", {"topic": "cats"},
             responses={"user_context": accept({"context": "a box"})}, state=res["requestState"])
    check(T + "a prompts/get state on tools/call of the same name and arguments: refused",
          error(r), REFUSED)
    r1 = rpc(c, "resources/read", {"uri": "res://ask/door"})
    res = result(r1)
    check(T + "resources/read: an InputRequiredResult", res["resultType"], "input_required")
    check(T + "... with no cache fields", ("ttlMs" in res, "cacheScope" in res), (False, False))
    k = list(res["inputRequests"])[0]
    r2 = rpc(c, "resources/read", {"uri": "res://ask/door",
                                   "inputResponses": {k: accept({"ok": True})},
                                   "requestState": res["requestState"]})
    check(T + "resources/read: then the contents",
          (result(r2)["resultType"], result(r2)["contents"][0]["text"]), ("complete", "door:True"))
    r = rpc(c, "resources/read", {"uri": "res://ask/window",
                                  "inputResponses": {k: accept({"ok": True})},
                                  "requestState": res["requestState"]})
    check(T + "resources/read: another URI with the state is refused", error(r), REFUSED)
    r = rpc(c, "tools/list", {"inputResponses": {"x": accept({})}})
    check(T + "tools/list is never input_required", "tools" in result(r), True)
    r = rpc(c, "prompts/list", {})
    check(T + "prompts/list is never input_required",
          result(r).get("resultType"), "complete")

    print(f"{kind}: what the server checks on a retry (2.2)")
    r1 = call(c, "greet")
    good = result(r1)["requestState"]
    resp = {"user_name": accept({"name": "Eve"})}
    i = len(good) // 2
    for label, state in [
        ("tampered (a suffix)", good + "-TAMPERED"),
        ("tampered (one character)", good[:i] + ("A" if good[i] != "A" else "B") + good[i + 1:]),
        ("tampered (the body re-signed by nobody)", "e30." + good.split(".")[1]),
        ("truncated", good[:-4]),
        ("extended", good + "AAAA"),
        ("the parts swapped", ".".join(good.split(".")[::-1])),
        ("not a token at all", "hello"),
        ("an empty string", ""),
        ("longer than the cap", "a" * 3_000_000),
    ]:
        check(T + f"{label}: -32602, 400, the fixed message",
              error(call(c, "greet", responses=resp, state=state)), REFUSED)
    parts = good.split(".")
    for i, part in enumerate(parts):
        if len(part) >= 3:
            flipped = part[:len(part) // 2] + ("B" if part[len(part) // 2] != "B" else "C") \
                + part[len(part) // 2 + 1:]
            bad = ".".join(parts[:i] + [flipped] + parts[i + 1:])
            check(T + f"part {i + 1} of {len(parts)} tampered in its middle: refused",
                  error(call(c, "greet", responses=resp, state=bad)), REFUSED)
    r = call(c, "greet", responses=resp, state=good + "-TAMPERED")
    check(T + "a refusal says nothing more: no data, the state not echoed",
          ("data" in r[1]["error"], (good + "-TAMPERED") in r[3].decode()), (False, False))
    for label, state in [("a number", 123), ("null", None), ("an object", {"s": good}),
                         ("a list", [good])]:
        r = rpc(c, "tools/call", {"name": "greet", "arguments": {}, "inputResponses": resp,
                                  "requestState": state})
        check(T + f"requestState {label}: refused the same way", error(r), REFUSED)
    COUNTS.clear()
    other = result(call(c, "confirm"))["requestState"]
    check(T + "another tool's state: refused", error(call(c, "greet", responses=resp,
                                                          state=other)), REFUSED)
    call(c, "confirm", responses=resp, state=good)
    call(c, "confirm", responses=resp, state="junk")
    check(T + "the handler never ran for a refused retry", COUNTS.get("confirm_before"), 1)
    r = call(c, "greet", state=good)
    check(T + "requestState without inputResponses: asked again, under the same key",
          (result(r)["resultType"], list(result(r)["inputRequests"])),
          ("input_required", ["user_name"]))
    ra = call(c, "named", {"who": "ann"})
    sa = result(ra)["requestState"]
    ka = list(result(ra)["inputRequests"])[0]
    check(T + "the same arguments: accepted",
          text(call(c, "named", {"who": "ann"}, responses={ka: accept({"ok": True})}, state=sa)),
          "ann:True")
    check(T + "changed arguments: refused",
          error(call(c, "named", {"who": "bob"}, responses={ka: accept({"ok": True})}, state=sa)),
          REFUSED)
    check(T + "an added argument: refused",
          error(call(c, "named", {"who": "ann", "x": 1}, state=sa)), REFUSED)
    for label, responses in [("a list", [1]), ("a string", "x"), ("null", None), ("a number", 5),
                             ("a value not an object", {"user_name": 12345}),
                             ("a value that is null", {"user_name": None}),
                             ("a value that is a list", {"user_name": []})]:
        r = rpc(c, "tools/call", {"name": "greet", "arguments": {}, "inputResponses": responses})
        check(T + f"inputResponses {label}: -32602",
              error(r)[:2], (400, -32602))
    r = rpc(c, "tools/call", {"name": "greet", "arguments": {}, "requestState": good + "x",
                              "inputResponses": [1]})
    check(T + "both bad: requestState is checked first", error(r), REFUSED)
    r = rpc(c, "tools/call", {"name": "no_such_tool", "arguments": {}, "requestState": "junk"})
    check(T + "an unknown tool with a bad state: the same refusal (no existence oracle)",
          error(r), REFUSED)
    check(T + "an unknown tool with no state: Unknown tool, as before",
          error(rpc(c, "tools/call", {"name": "no_such_tool", "arguments": {}}))[:2],
          (400, -32602))

    print(f"{kind}: stateless: another instance with the same secret finishes the call")
    c2, _ = server(kind, secret=SECRET)
    r = call(c2, "greet", responses=resp, state=good)
    check(T + "a retry reaching another worker completes", text(r), "Hello, Eve!")
    c3, _ = server(kind, secret=OTHER_SECRET)
    check(T + "an instance with another secret refuses it",
          error(call(c3, "greet", responses=resp, state=good)), REFUSED)
    c4, _ = server(kind, secret=[OLD_SECRET.encode(), SECRET])
    check(T + "rotation: a list whose second secret signed it accepts it",
          text(call(c4, "greet", responses=resp, state=good)), "Hello, Eve!")
    fresh = result(call(c4, "greet"))["requestState"]
    c6, _ = server(kind, secret=OLD_SECRET)
    check(T + "rotation: a new state is signed with the first secret (it alone verifies it)",
          text(call(c6, "greet", responses=resp, state=fresh)), "Hello, Eve!")
    check(T + "... and a server without the first secret refuses it",
          error(call(c2, "greet", responses=resp, state=fresh)), REFUSED)
    c5, _ = server(kind)
    check(T + "a server with no secret refuses any requestState",
          error(call(c5, "greet", responses=resp, state=good)), REFUSED)

    print(f"{kind}: expiry (ask_ttl)")
    ct, _ = server(kind, secret=SECRET, ask_ttl=0.3)
    r1 = call(ct, "greet")
    time.sleep(0.4)
    check(T + "a state past ask_ttl: refused",
          error(call(ct, "greet", responses=resp, state=result(r1)["requestState"])), REFUSED)
    check(T + "a state of the ttl server, in time on a longer-lived one: accepted",
          text(call(c, "greet", responses=resp, state=result(r1)["requestState"])),
          "Hello, Eve!")

    print(f"{kind}: owners")
    ca, _ = server(kind, secret=SECRET, authenticate=users)
    r1 = call(ca, "greet", user="alice")
    sa = result(r1)["requestState"]
    check(T + "the principal's own state: accepted",
          text(call(ca, "greet", responses=resp, state=sa, user="alice")), "Hello, Eve!")
    check(T + "another principal's state: refused",
          error(call(ca, "greet", responses=resp, state=sa, user="mallory")), REFUSED)
    check(T + "no principal with a principal's state: refused",
          error(call(ca, "greet", responses=resp, state=sa)), REFUSED)
    n = len(CAPTURE.records)
    r = call(ca, "greet", user="nosub")
    check(T + "a principal with no key: a logged 500 when the state is made",
          error(r), (500, -32603, "Internal error"))
    check(T + "... the log says to pass task_owner=",
          any("task_owner=" in x.getMessage() and x.levelno == logging.ERROR
              for x in CAPTURE.records[n:]), True)
    check(T + "... and when a state is read",
          error(call(ca, "greet", responses=resp, state=sa, user="nosub")),
          (500, -32603, "Internal error"))
    r1 = call(ca, "greet", user="alice:c1")
    sa = result(r1)["requestState"]
    check(T + "the same iss and sub through another client is the same owner",
          text(call(ca, "greet", responses=resp, state=sa, user="alice:c2")), "Hello, Eve!")
    check(T + "another sub of the same issuer: refused",
          error(call(ca, "greet", responses=resp, state=sa, user="bob:c1")), REFUSED)
    cb, _ = server(kind, secret=SECRET, authenticate=users,
                   task_owner=lambda p: "tenant-1")
    r1 = call(cb, "greet", user="alice")
    check(T + "task_owner= keys the state: another user of the same tenant may finish it",
          text(call(cb, "greet", responses=resp, state=result(r1)["requestState"], user="bob")),
          "Hello, Eve!")

    print(f"{kind}: no secret=: a question in an ordinary call is a logged 500")
    n = len(CAPTURE.records)
    r = call(c5, "greet")
    check(T + "500, -32603 Internal error", error(r), (500, -32603, "Internal error"))
    check(T + "the log names the tool and says to pass secret=",
          any("secret=" in x.getMessage() and "greet" in x.getMessage()
              and x.levelno == logging.ERROR for x in CAPTURE.records[n:]), True)
    check(T + "can_ask is False there", result(call(c5, "probe"))["structuredContent"],
          {"form": False, "url": False})
    r = call(c5, "unguarded", caps={})
    check(T + "a client that cannot be asked still gets CannotAsk (-32021), not 500",
          error(r)[:2], (400, -32021))
    r = rpc(c5, "prompts/get", {"name": "pick", "arguments": {"topic": "x"}})
    check(T + "prompts/get on that server: 500 too", error(r), (500, -32603, "Internal error"))

    print(f"{kind}: the requestState size cap (max_body // 2)")
    cs, app = server(kind, secret=SECRET, max_body=8192)
    r1 = call(cs, "big_answers")
    k1 = list(result(r1)["inputRequests"])[0]
    n = len(CAPTURE.records)
    r = call(cs, "big_answers", responses={k1: accept({"t": "x" * 4500})})
    check(T + "answers too large to carry: -32602", error(r)[:2], (400, -32602))
    check(T + "... with a warning that holds no answer",
          any(x.levelno == logging.WARNING and "cap" in x.getMessage()
              and "xxxx" not in x.getMessage() for x in CAPTURE.records[n:]), True)
    r = call(cs, "big_answers", responses={k1: accept({"t": "x" * 1000})})
    check(T + "answers within the cap: carried", result(r)["resultType"], "input_required")
    check(T + "the issued state is within the cap",
          len(result(r)["requestState"]) <= app.max_body // 2, True)

    print(f"{kind}: text JSON allows but UTF-8 cannot carry")
    st_, _, data = cs.send(*request("tools/call", {"name": "named",
                                                   "arguments": {"who": "\ud800"}}))
    check(T + "a lone surrogate in the arguments: hashed, asked",
          (st_, json.loads(data)["result"]["resultType"]), (200, "input_required"))
    r1 = call(cs, "big_answers")
    k1 = list(result(r1)["inputRequests"])[0]
    r = call(cs, "big_answers", responses={k1: accept({"t": "\ud800"})})
    check(T + "a lone surrogate in an answer to carry: -32602, not a 500", error(r),
          (400, -32602, "The input responses cannot be carried"))

    print(f"{kind}: legacy (2025-era) calls")
    cl, _ = server(kind, secret=SECRET, legacy="stateless")
    r = call(cl, "probe", legacy=True)
    check(T + "can_ask is False for a 2025-era request",
          result(r)["structuredContent"], {"form": False, "url": False})
    r = call(cl, "greet", legacy=True)
    check(T + "ask: CannotAsk, an isError result",
          (r[0], result(r).get("isError"), "2025-era" in text(r)), (200, True, True))
    r = call(cl, "greet", legacy=True, sse=True)
    check(T + "a 2025-era client that accepts SSE: the same isError result",
          (r[0], result(r).get("isError"), "2025-era" in text(r)), (200, True, True))
    r = call(cl, "greet", legacy=True, state="junk", responses={"user_name": 5})
    check(T + "a 2025-era request's requestState and inputResponses are not this era's: "
          "ignored", (r[0], result(r).get("isError")), (200, True))
    check(T + "a modern request on that server still asks",
          result(call(cl, "greet"))["resultType"], "input_required")


def stream_suite():
    print("\nASGI: a streaming tool")
    c, _ = server("ASGI", secret=SECRET)
    st, hdrs, data = c.send(*request("tools/call", {"name": "streamer", "arguments": {},
                                                    "_meta": {"progressToken": "p1"}}, sse=True))
    fs = frames(data)
    check("an SSE stream", (st, hdrs.get("content-type", "").startswith("text/event-stream")),
          (200, True))
    check("the progress notification first, then the result",
          [f.get("method") or f["result"]["resultType"] for f in fs],
          ["notifications/progress", "input_required"])
    res = fs[-1]["result"]
    STATES.add(res["requestState"])
    check("the final frame is a valid InputRequiredResult",
          mcp_valid("InputRequiredResult", res), [])
    k = list(res["inputRequests"])[0]
    st, hdrs, data = c.send(*request("tools/call", {
        "name": "streamer", "arguments": {}, "_meta": {"progressToken": "p2"},
        "inputResponses": {k: accept({"ok": True})}, "requestState": res["requestState"]},
        sse=True))
    fs = frames(data)
    check("the retry streams both notifications and the result",
          [f.get("method") or f["result"]["content"][0]["text"] for f in fs],
          ["notifications/progress", "notifications/progress", "ok=True"])
    st, hdrs, data = c.send(*request("tools/call", {"name": "streamer", "arguments": {},
                                                    "requestState": "junk"}, sse=True))
    check("a refused state on a streaming tool: a plain 400, before any stream",
          (st, json.loads(data)["error"]["message"]), (400, "Invalid or expired requestState"))
    print("WSGI: the same tool answers one JSON object")
    w, _ = server("WSGI", secret=SECRET)
    st, hdrs, data = w.send(*request("tools/call", {"name": "streamer", "arguments": {}},
                                     sse=True))
    check("JSON, input_required", (hdrs.get("content-type"),
                                   json.loads(data)["result"]["resultType"]),
          ("application/json", "input_required"))


# ═════════════════════════════════════════════════════════════════════════════
def tget(c, tid, caps=EXT):
    return rpc(c, "tasks/get", {"taskId": tid}, caps=caps)


def tupdate(c, tid, responses, caps=EXT):
    return rpc(c, "tasks/update", {"taskId": tid, "inputResponses": responses}, caps=caps)


def wait_status(c, tid, statuses, limit=60.0, keys=None):
    end = time.monotonic() + limit
    while True:
        r = result(tget(c, tid)) or {}
        if r and task_valid("GetTaskResult", r):
            BAD_POLLS.append((r.get("status"), task_valid("GetTaskResult", r)))
        if r.get("status") in statuses and (keys is None
                                            or len(r.get("inputRequests", {})) >= keys):
            return r
        if time.monotonic() > end:
            return r
        time.sleep(0.01)


def start_task(c, tool, args=None, caps=None):
    r = call(c, tool, args, caps={**ALL, **EXT} if caps is None else caps)
    return result(r)


def task_suite(kind):
    T = f"[{kind}] "
    store = MemoryTaskStore()
    c, app = server(kind, tasks=store)          # no secret=: a task needs none

    print(f"\n{kind}: a task pauses at its question (section 3)")
    COUNTS.clear()
    h = start_task(c, "confirm_delete", {"filename": "a.txt"})
    check(T + "the call answers a task handle, working", (h["resultType"], h["status"]),
          ("task", "working"))
    tid = h["taskId"]
    g = wait_status(c, tid, ("input_required",))
    check(T + "tasks/get: input_required", g.get("status"), "input_required")
    check(T + "valid as GetTaskResult (ext-tasks schema)", task_valid("GetTaskResult", g), [])
    check(T + "valid as InputRequiredTask", task_valid("InputRequiredTask", g), [])
    check(T + "the inputRequests: key q1, the question",
          (list(g["inputRequests"]), g["inputRequests"]["q1"]["params"]["message"]),
          (["q1"], "Delete a.txt?"))
    check(T + "inputRequests valid (official schema)",
          mcp_valid("InputRequests", g["inputRequests"]), [])
    check(T + "the store holds the same questions", store.get(tid, time.time()).input_requests,
          g["inputRequests"])
    check(T + "a second poll shows the same request again", result(tget(c, tid))["inputRequests"],
          g["inputRequests"])
    ack = tupdate(c, tid, {"q9": accept({"confirm": True})})
    check(T + "an answer to a key not outstanding: acknowledged",
          (ack[0], result(ack)["resultType"]), (200, "complete"))
    check(T + "... a valid UpdateTaskResult", task_valid("UpdateTaskResult", result(ack)), [])
    check(T + "the ack carries no task fields",
          sorted(set(result(ack)) & {"taskId", "status", "result", "error", "inputRequests"}), [])
    check(T + "... and is ignored", result(tget(c, tid))["status"], "input_required")
    tupdate(c, tid, {"q1": accept({"confirm": "not a bool"})})
    check(T + "an unusable answer leaves its question outstanding",
          (result(tget(c, tid))["status"], list(result(tget(c, tid))["inputRequests"])),
          ("input_required", ["q1"]))
    tupdate(c, tid, {"q1": {"action": "maybe"}})
    check(T + "an unknown action too", result(tget(c, tid))["status"], "input_required")
    ack = tupdate(c, tid, {"q1": accept({"confirm": True, "name": MARK})})
    check(T + "the answer: acknowledged", result(ack)["resultType"], "complete")
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "the handler resumed and completed",
          (done.get("status"), done.get("result", {}).get("content", [{}])[0].get("text")),
          ("completed", "deleted a.txt"))
    check(T + "the store cleared the questions", store.get(tid, time.time()).input_requests,
          None)
    check(T + "the handler ran once: it paused at its question, it was not replayed",
          COUNTS.get("cd_enter"), 1)
    check(T + "a finished task: no inputRequests on the wire", "inputRequests" in done, False)
    ack = tupdate(c, tid, {"q1": accept({"confirm": False})})
    check(T + "tasks/update to a finished task: acknowledged, ignored",
          (result(ack)["resultType"], result(tget(c, tid))["status"]), ("complete", "completed"))

    print(f"{kind}: a decline reaches the handler; answered, the task is working again")
    tid = start_task(c, "confirm_delete", {"filename": "d.txt"})["taskId"]
    wait_status(c, tid, ("input_required",))
    tupdate(c, tid, {"q1": {"action": "decline"}})
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "a decline in a task: the handler's other branch",
          (done.get("status"), done["result"]["content"][0]["text"]), ("completed", "kept"))
    GATE.clear()
    try:
        tid = start_task(c, "t_resume")["taskId"]
        wait_status(c, tid, ("input_required",))
        tupdate(c, tid, {"q1": accept({"ok": True})})
        # The handler holds at GATE after its question, so nothing but the
        # return to working can end the task's wait.
        g = wait_status(c, tid, ("working", "completed", "failed"))
        check(T + "answered: working again, no questions, the handler held after its ask",
              (g.get("status"), "inputRequests" in g), ("working", False))
    finally:
        GATE.set()
    check(T + "... then it finishes", wait_status(c, tid, TASK_TERMINAL)["result"]["content"][0]["text"],
          "went True")

    print(f"{kind}: two questions at once, answered one at a time (sync handler)")
    tid = start_task(c, "multi_input")["taskId"]
    g = wait_status(c, tid, ("input_required",), keys=2)
    check(T + "two keys pending", sorted(g.get("inputRequests", {})), ["q1", "q2"])
    tupdate(c, tid, {"q1": accept({"name": "partial-1", "confirm": True})})
    g = result(tget(c, tid))
    check(T + "right after a partial update: still input_required, only q2 left",
          (g["status"], sorted(g["inputRequests"])), ("input_required", ["q2"]))
    check(T + "... valid as InputRequiredTask", task_valid("InputRequiredTask", g), [])
    tupdate(c, tid, {"q2": accept({"name": "partial-2", "confirm": True})})
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "both answered: completed", (done["status"], done["result"]["content"][0]["text"]),
          ("completed", "partial-1/True"))
    check(T + "the completed task validates", task_valid("GetTaskResult", done), [])

    print(f"{kind}: keys are unique over the task's life")
    tid = start_task(c, "t_seq")["taskId"]
    g = wait_status(c, tid, ("input_required",))
    check(T + "the first question: q1", list(g["inputRequests"]), ["q1"])
    tupdate(c, tid, {"q1": accept({"ok": True})})
    g = wait_status(c, tid, ("input_required",))
    until(lambda: list((result(tget(c, tid)) or {}).get("inputRequests", {})) == ["q2"])
    g = result(tget(c, tid))
    check(T + "the same question asked again: a new key, q2", list(g["inputRequests"]), ["q2"])
    tupdate(c, tid, {"q1": accept({"ok": False})})
    check(T + "an answer to the spent key q1 is ignored", result(tget(c, tid))["status"],
          "input_required")
    tupdate(c, tid, {"q2": accept({"ok": False})})
    check(T + "q2 answered: completed",
          wait_status(c, tid, TASK_TERMINAL)["result"]["content"][0]["text"], "True/False")
    tid = start_task(c, "t_keyed")["taskId"]
    g = wait_status(c, tid, ("input_required",))
    check(T + "an explicit key in a task", list(g["inputRequests"]), ["q2"])
    tupdate(c, tid, {"q2": accept({"a": "1"})})
    until(lambda: list((result(tget(c, tid)) or {}).get("inputRequests", {})) == ["q1"])
    tupdate(c, tid, {"q1": accept({"a": "2"})})
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "the default key skipped the used one; reusing a key is refused (isError)",
          (done["status"], done["result"].get("isError"),
           "already used in this task" in done["result"]["content"][0]["text"]),
          ("completed", True, True))

    print(f"{kind}: two asks gathered")
    tid = start_task(c, "t_gather")["taskId"]
    g = wait_status(c, tid, ("input_required",), keys=2)
    check(T + "both asks' questions outstanding", sorted(g.get("inputRequests", {})),
          ["q1", "q2"])
    tupdate(c, tid, {"q2": accept({"b": "B"})})
    check(T + "one answered: the other remains",
          sorted(result(tget(c, tid))["inputRequests"]), ["q1"])
    tupdate(c, tid, {"q1": accept({"a": "A"})})
    check(T + "both answered: completed",
          wait_status(c, tid, TASK_TERMINAL)["result"]["content"][0]["text"], "A/B")

    print(f"{kind}: URL mode and a raw request in a task")
    tid = start_task(c, "t_url")["taskId"]
    g = wait_status(c, tid, ("input_required",), keys=2)
    methods = sorted(q["method"] for q in g["inputRequests"].values())
    check(T + "an elicitation and a roots/list", methods, ["elicitation/create", "roots/list"])
    tupdate(c, tid, answer_all(g))
    check(T + "answered: completed", wait_status(c, tid, TASK_TERMINAL)["result"][
        "structuredContent"], {"url": "accept", "roots": 1})

    print(f"{kind}: cancel while waiting")
    SEEN.clear()
    tid = start_task(c, "t_await")["taskId"]
    wait_status(c, tid, ("input_required",))
    ack = rpc(c, "tasks/cancel", {"taskId": tid}, caps=EXT)
    check(T + "tasks/cancel on an input_required task: acknowledged", result(ack)["resultType"],
          "complete")
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "async handler: cancelled", done.get("status"), "cancelled")
    check(T + "... it saw CancelledError with ctx.cancelled true", SEEN.get("t_await_cancelled"),
          [True])
    check(T + "... the store cleared the questions", store.get(tid, time.time()).input_requests,
          None)
    check(T + "... and the cancelled task shows none", "inputRequests" in done, False)
    tid = start_task(c, "t_wait")["taskId"]
    wait_status(c, tid, ("input_required",))
    rpc(c, "tasks/cancel", {"taskId": tid}, caps=EXT)
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "sync handler: cancelled", done.get("status"), "cancelled")
    check(T + "... and its thread was released: ask_sync returned, finally ran",
          until(lambda: SEEN.get("t_wait_done") == [True]), True)
    ack = tupdate(c, tid, {"q1": accept({"ok": True})})
    check(T + "tasks/update after the cancel: acknowledged, ignored",
          (result(ack)["resultType"], result(tget(c, tid))["status"]), ("complete", "cancelled"))

    print(f"{kind}: timeout while waiting")
    SEEN.clear()
    # The timeout's write of the end waits at a hold point until the test has
    # seen the task waiting: with task_timeout=0.4 a slow poll could
    # otherwise first see it already failed.
    held = HeldEnd()
    ct, _ = server(kind, task_timeout=0.4, tasks=held)
    tid = start_task(ct, "t_wait")["taskId"]
    g = wait_status(ct, tid, ("input_required",))
    check(T + "waiting", g.get("status"), "input_required")
    held.gate.set()
    done = wait_status(ct, tid, TASK_TERMINAL)
    check(T + "task_timeout keeps running while it waits: failed, task timed out",
          (done.get("status"), done.get("error", {}).get("message")),
          ("failed", "task timed out"))
    check(T + "the sync handler's thread was released",
          until(lambda: SEEN.get("t_wait_done") == [True]), True)
    tid = start_task(ct, "t_await")["taskId"]
    done = wait_status(ct, tid, TASK_TERMINAL)
    check(T + "an async waiter times out the same way", done.get("status"), "failed")

    print(f"{kind}: can_ask in a task; CannotAsk; ask_sync on the loop")
    tid = start_task(c, "t_probe")["taskId"]
    check(T + "no secret=, a declaring client: can_ask and can_ask_url",
          wait_status(c, tid, TASK_TERMINAL)["result"]["structuredContent"],
          {"form": True, "url": True, "task": True})
    tid = start_task(c, "t_probe", caps={**FORM, **EXT})["taskId"]
    check(T + "the creating call's capabilities decide (form only)",
          wait_status(c, tid, TASK_TERMINAL)["result"]["structuredContent"],
          {"form": True, "url": False, "task": True})
    tid = start_task(c, "t_cannot", caps=EXT)["taskId"]
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "a client without elicitation: CannotAsk, a completed isError task",
          (done["status"], done["result"].get("isError"),
           "elicitation" in done["result"]["content"][0]["text"]), ("completed", True, True))
    tid = start_task(c, "t_blocking")["taskId"]
    done = wait_status(c, tid, TASK_TERMINAL)
    check(T + "ask_sync from an async task handler: refused (it would block the loop)",
          (done["status"], "block the event loop" in done["result"]["content"][0]["text"]),
          ("completed", True))

    print(f"{kind}: owners and the task methods")
    co, _ = server(kind, authenticate=users)
    h = result(call(co, "confirm_delete", {"filename": "o"}, caps={**ALL, **EXT}, user="alice"))
    tid = h["taskId"]
    until(lambda: (result(rpc(co, "tasks/get", {"taskId": tid}, caps=EXT, user="alice"))
                   or {}).get("status") == "input_required")
    r = rpc(co, "tasks/update", {"taskId": tid, "inputResponses": {"q1": accept({"confirm": True})}},
            caps=EXT, user="mallory")
    check(T + "tasks/update from another principal: Task not found", error(r),
          (400, -32602, "Task not found"))
    check(T + "... and the task still waits", result(rpc(co, "tasks/get", {"taskId": tid},
                                                         caps=EXT, user="alice"))["status"],
          "input_required")
    rpc(co, "tasks/update", {"taskId": tid, "inputResponses": {"q1": accept({"confirm": False})}},
        caps=EXT, user="alice")
    until(lambda: (result(rpc(co, "tasks/get", {"taskId": tid}, caps=EXT, user="alice"))
                   or {}).get("status") == "completed")
    check(T + "the owner's answer completes it", result(rpc(
        co, "tasks/get", {"taskId": tid}, caps=EXT, user="alice"))["result"]["content"][0]["text"],
        "kept")
    r = rpc(c, "tasks/update", {"taskId": "x" * 43, "inputResponses": {}}, caps=EXT)
    check(T + "tasks/update of an unknown task: Task not found", error(r),
          (400, -32602, "Task not found"))

    print(f"{kind}: a store record that says input_required, with no run here")
    now = time.time()
    store.create(TaskRecord(task_id="orphan-1", owner=None, tool="confirm_delete",
                            status="input_required", created=now, updated=now,
                            deadline=now + 60, expires=now + 120,
                            input_requests={"q1": question("Orphan?", {}).request()}))
    g = result(tget(c, "orphan-1"))
    check(T + "tasks/get shows its questions", (g["status"], list(g["inputRequests"])),
          ("input_required", ["q1"]))
    ack = tupdate(c, "orphan-1", {"q1": {"action": "accept", "content": {}}})
    check(T + "tasks/update for a task not running in this process: acknowledged, ignored",
          (result(ack)["resultType"], result(tget(c, "orphan-1"))["status"]),
          ("complete", "input_required"))
    ack = rpc(c, "tasks/cancel", {"taskId": "orphan-1"}, caps=EXT)
    check(T + "tasks/cancel records the request on an input_required record",
          (result(ack)["resultType"], store.get("orphan-1", time.time()).cancel_requested),
          ("complete", True))

    print(f"{kind}: an answer outlives the request that brought it")
    # Found by review after 0.6.0 (and in 0.5.2): tasks/update took the
    # answers, then waited for the store before it woke the handler. A request
    # that went away there (a WSGI timeout, a dropped ASGI client) never woke
    # it, and a retry found nothing outstanding: the task hung until
    # task_timeout.
    held = HeldWorking()
    ch, apph = server(kind, tasks=held, **({"timeout": 2.0} if kind == "WSGI" else {}))
    try:
        tid = start_task(ch, "confirm_delete", {"filename": "c.txt"})["taskId"]
        asked = wait_status(ch, tid, ("input_required",)).get("inputRequests", {})
        answer = {k: accept({"confirm": True}) for k in asked}
        if kind == "WSGI":
            gone = tupdate(ch, tid, answer)[0]           # held past timeout=
        else:
            fut = asyncio.run_coroutine_threadsafe(apph.handle("POST", *request(
                "tasks/update", {"taskId": tid, "inputResponses": answer}, caps=EXT)), LOOP)
            until(held.writing.is_set)
            fut.cancel()                                 # the client went away
            gone = until(fut.done) and fut.cancelled()
        held.gate.set()
        done = wait_status(ch, tid, TASK_TERMINAL, limit=15.0)
    finally:
        held.gate.set()
        apph.close()
    check(T + "the request went away while the answer was recorded",
          gone, 500 if kind == "WSGI" else True)
    check(T + "the handler was woken all the same, and completed",
          (done.get("status"), (done.get("result") or {}).get("content")),
          ("completed", [{"type": "text", "text": "deleted c.txt"}]))

    print(f"{kind}: a question given up on stays gone")
    # Found by review after 0.6.0 (and in 0.5.2): an ask cancelled while its
    # question was being written let go of the write's turn, though its store
    # thread wrote on. The cleanup write ("working") landed first, then the
    # older one: the task showed a question no handler was waiting for.
    ASK_HELD.clear()
    ASK_GO_ON.clear()
    held = HeldAsk()
    ca, appa = server(kind, tasks=held)
    try:
        tid = start_task(ca, "abandons")["taskId"]
        went_on = until(lambda: COUNTS.get("abandons_went_on"))
        # Out of turn, the cleanup write lands at once and lets the held one
        # go (HeldAsk). In turn, it waits behind it, and so does this, for 1 s.
        until(held.first_done.is_set, limit=1.0)
        held.gate.set()
        until(lambda: len(held.order) >= 2)
        order, g = held.order[:2], result(tget(ca, tid))
    finally:
        held.gate.set()
        ASK_GO_ON.set()
        appa.close()
    check(T + "the handler gave up on its question and went on", bool(went_on), True)
    check(T + "  the writes landed in turn: the question, then its withdrawal",
          order, ["input_required", "working"])
    check(T + "  and the task shows no question", (g["status"], "inputRequests" in g),
          ("working", False))
    COUNTS.pop("abandons_went_on", None)

    print(f"{kind}: shutdown fails a waiting task")
    SEEN.clear()
    cz, appz = server(kind)
    tid = start_task(cz, "t_wait")["taskId"]
    wait_status(cz, tid, ("input_required",))
    if kind == "ASGI":
        check(T + "the lifespan shutdown does it, and is answered",
              cz.lifespan(), ["lifespan.startup.complete", "lifespan.shutdown.complete"])
    else:
        appz.close()
    g = result(tget(cz, tid))
    check(T + "failed, server shut down", (g["status"], g["error"]["message"]),
          ("failed", "server shut down"))
    check(T + "the waiting thread was released", until(lambda: SEEN.get("t_wait_done") == [True]),
          True)


# ═════════════════════════════════════════════════════════════════════════════
def logs_suite():
    print("\nlogs and bodies: no secret, state, or answer leaks")
    above = CAPTURE.text(logging.INFO)
    everything = CAPTURE.text(logging.DEBUG)
    bodies = "\n".join(BODIES)
    check("states were issued (the checks below mean something)", len(STATES) > 20, True)
    secrets = [SECRET, OLD_SECRET, OTHER_SECRET, OLD_SECRET.encode().hex(),
               repr(OLD_SECRET.encode())]
    check("no secret in any log line, debug included",
          [s[:12] for s in secrets if s in everything], [])
    check("no secret in any response body", [s[:12] for s in secrets if s in bodies], [])
    check("no requestState in any log line, debug included",
          [s[:20] for s in STATES if s in everything], [])
    check("no answer in any log line, debug included", MARK in everything, False)
    check("the refusal's reason is logged, at debug only",
          ("requestState refused" in everything, "requestState refused" in above), (True, False))
    check("no 'Task exception was never retrieved' (nothing escaped)",
          "never retrieved" in everything, False)
    check("every task poll fit the tasks schema", BAD_POLLS, [])


def run():
    schema_suite()
    api_suite()
    options_suite()
    for kind in ("WSGI", "ASGI"):
        inline_suite(kind)
    stream_suite()
    store_suite()
    for kind in ("WSGI", "ASGI"):
        task_suite(kind)
    logs_suite()


run()
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
