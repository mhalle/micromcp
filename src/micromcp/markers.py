"""The two parameter annotations the server fills in itself, and the
questions a handler asks through `Context` (design: docs/design/ask.md)."""

from __future__ import annotations

import copy
import dataclasses
import datetime
import enum
import hashlib
import json
import re
import types
import typing
from urllib.parse import urlsplit

from ._constants import LOG_LEVELS


class Context:
    """Injected handler parameter for streaming progress and log messages.

        @mcp.tool
        async def segment(volume: str, ctx: Context) -> dict:
            for i, step in enumerate(steps, 1):
                await ctx.report_progress(i, len(steps), step.name)
            await ctx.info("done")

    Declaring this parameter is what makes a tool stream: the ASGI transport
    answers such a call with an SSE stream instead of a single JSON object,
    provided the client's Accept header admits text/event-stream. Like
    Principal it is filled server-side and hidden from the input schema.

    Under WSGI — which has no portable way to detect a client hang-up, and so
    cannot honor the spec's cancellation rule — notifications are dropped and
    the call still returns its normal JSON result.

    Log messages go out only when the request asked for them: a 2026-07-28
    request names `io.modelcontextprotocol/logLevel` in its `_meta`, and
    messages below that level are dropped (`ctx.log_level` is None when it
    asked for none). A 2025-era request, which has no such field, gets them all.

    Notification payloads must be JSON-serializable; a bad one raises inside
    the handler (surfacing as an in-band isError) rather than tearing the
    stream down. A sync (`def`) handler cannot be interrupted by cancellation;
    poll `ctx.cancelled` from long loops to stop cooperatively.

    When the call runs as a task (a tool registered with `task=`, called by a
    client that declared the Tasks extension), the same handler works
    unchanged: `report_progress`'s message becomes the task's status message
    (the numbers are dropped), log messages are dropped (the extension does
    not carry them), `streaming` is False, and `cancelled` turns true on
    `tasks/cancel` or when the task's run time is up. `task_id` tells the two
    modes apart, and `set_status` sets the status message directly.

    `ask`, `ask_url`, and `ask_all` put a question to the person at the other
    end and return the answer (docs/design/ask.md). In an ordinary call the
    server answers `input_required` and the client sends the request again
    with the answers, so **the handler runs again from the top**: code before
    an `ask` must have no side effects and ask the same questions in the same
    order. In a task the handler simply waits. `can_ask` says whether a
    question can reach this caller at all.
    """

    def __init__(self, emit=None, progress_token=None, stop=None, meta=None, log_level=None,
                 task_id=None, status=None, asker=None):
        self._emit = emit
        self._token = progress_token
        self._stop = stop
        self._meta = dict(meta or {})
        self._level = log_level
        self._task_id = task_id
        self._status = status       # (message) -> None, thread-safe; set only for a task
        # What carries questions for this call, supplied by the server core:
        # MRTR rounds inline, the input_required pause in a task. None when
        # nothing can (a Context made outside a request).
        self._asker = asker

    @property
    def log_level(self) -> str | None:
        """The least severe level the client wants log messages at, or None
        when it asked for none; check it before building a costly message."""
        return self._level

    @property
    def request_meta(self) -> dict:
        """The request's `_meta` as sent by the client (a copy)."""
        return dict(self._meta)

    @property
    def client_capabilities(self) -> dict:
        """`_meta["io.modelcontextprotocol/clientCapabilities"]`, e.g. to check for
        `extensions["io.modelcontextprotocol/ui"]` and degrade to a text-only result."""
        caps = self._meta.get("io.modelcontextprotocol/clientCapabilities")
        return dict(caps) if isinstance(caps, dict) else {}

    @property
    def client_info(self) -> dict:
        """`_meta["io.modelcontextprotocol/clientInfo"]` (name/version), when the
        client sent it; empty for a 2025-era client, whose identity travelled in
        an initialize this stateless server did not keep."""
        info = self._meta.get("io.modelcontextprotocol/clientInfo")
        return dict(info) if isinstance(info, dict) else {}

    @property
    def streaming(self) -> bool:
        """False when nothing is listening (WSGI, or a client sending no token)."""
        return self._emit is not None

    @property
    def cancelled(self) -> bool:
        """True once the client has gone away (for a task: once `tasks/cancel`
        arrived or its run time is up). Sync handlers should poll this."""
        return self._stop is not None and self._stop.is_set()

    @property
    def task_id(self) -> str | None:
        """The task's ID when this call runs as a task, else None."""
        return self._task_id

    def set_status(self, message: str) -> None:
        """Set the task's status message, which `tasks/get` shows the client.
        A no-op for an inline call. Plain `def` on purpose: a sync handler on
        a worker thread calls it as is. Writes to the task store are spaced at
        least a second apart; the latest message always lands."""
        if not isinstance(message, str):
            raise TypeError("set_status: message must be a str")
        if self._status is not None:
            self._status(message)

    async def report_progress(self, progress, total=None, message=None):
        if self._status is not None:
            # A task has no stream: progress travels as its status message,
            # which is all the extension can carry.
            if message is not None:
                self._status(str(message))
            return
        # No token means the client did not opt in; there is nothing to
        # correlate the notification to, so dropping it is the correct behavior.
        if self._emit is None or self._token is None:
            return
        params = {"progressToken": self._token, "progress": float(progress)}
        if total is not None:
            params["total"] = float(total)
        if message is not None:
            params["message"] = message
        await self._emit("notifications/progress", params)

    async def log(self, level, data, logger=None):
        # An unknown level is the handler's bug, so it raises whether or not
        # this client is listening.
        if level not in LOG_LEVELS:
            raise ValueError(f"unknown log level {level!r}; use one of {', '.join(LOG_LEVELS)}")
        if (self._emit is None or self._level is None
                or LOG_LEVELS.index(level) < LOG_LEVELS.index(self._level)):
            return
        params = {"level": level, "data": data}
        if logger:
            params["logger"] = logger
        await self._emit("notifications/message", params)

    async def debug(self, data, **k): await self.log("debug", data, **k)
    async def info(self, data, **k): await self.log("info", data, **k)
    async def warning(self, data, **k): await self.log("warning", data, **k)
    async def error(self, data, **k): await self.log("error", data, **k)

    # -- asking the user (docs/design/ask.md) ------------------------------
    @property
    def can_ask(self) -> bool:
        """Whether a form question can reach this caller: the request is of
        the 2026-07-28 era, its client declared `elicitation` (form mode), and
        the server can carry the question (always in a task; in an ordinary
        call only with `secret=`). When False, `ask` raises instead."""
        return self._asker is not None and self._asker.can("form")

    @property
    def can_ask_url(self) -> bool:
        """`can_ask` for a URL-mode question: the client must have declared
        `elicitation.url`."""
        return self._asker is not None and self._asker.can("url")

    async def ask(self, message: str, fields, *, key: str | None = None) -> Answer:
        """Ask the user to fill in a form and return their `Answer`. `fields`
        is a dict of field name to type (`{"confirm": bool, "note": str |
        None}`), a TypedDict or dataclass, or a ready JSON Schema object.

        In an ordinary call the handler stops here until the client answers,
        then runs again from the top: nothing before this line may have side
        effects. Raises `CannotAsk` when this client or era cannot be asked
        (see `can_ask`), and ValueError for `fields` a form cannot hold."""
        return (await self.ask_all(question(message, fields, key=key)))[0]

    async def ask_url(self, message: str, url: str, *, key: str | None = None) -> Answer:
        """Send the user to `url` (URL mode: for what must not pass through
        the client, such as a credential or a payment) and return their
        `Answer`, which has no content: `accepted` means they agreed to go."""
        return (await self.ask_all(url_question(message, url, key=key)))[0]

    async def ask_all(self, *questions) -> list:
        """Ask several questions in one round (`question(...)`,
        `url_question(...)`, `input_request(...)`) and return their answers in
        order: an `Answer` for each question, the client's raw response (a
        dict) for each `input_request`."""
        if not questions:
            return []
        return await self._asking(questions).ask(list(questions))

    def ask_sync(self, message: str, fields, *, key: str | None = None) -> Answer:
        """`ask` for a sync (`def`) handler. In an ordinary call it never
        blocks (it returns the answer or stops the handler); in a task it
        blocks this thread until the answer, a cancel, or the timeout."""
        return self.ask_all_sync(question(message, fields, key=key))[0]

    def ask_url_sync(self, message: str, url: str, *, key: str | None = None) -> Answer:
        """`ask_url` for a sync (`def`) handler."""
        return self.ask_all_sync(url_question(message, url, key=key))[0]

    def ask_all_sync(self, *questions) -> list:
        """`ask_all` for a sync (`def`) handler."""
        if not questions:
            return []
        return self._asking(questions).ask_sync(list(questions))

    def _asking(self, questions):
        for q in questions:
            if not isinstance(q, _Question):
                raise TypeError("ask_all takes question(...), url_question(...), or "
                                f"input_request(...), not {type(q).__name__}")
        if self._asker is None:
            raise CannotAsk("this call has nothing to carry a question to the user")
        return self._asker


class Principal:
    """Marker annotation: this parameter receives the authenticated principal.

        @mcp.tool
        def whoami(who: Principal) -> dict:
            return {"sub": who["sub"] if who else None}

    Parameters annotated this way are filled server-side and are excluded from
    the input schema, so the model never sees them and cannot supply them.
    Detection works through Optional, Union, Annotated, and PEP 695 aliases,
    and through an otherwise-unresolvable signature (PEP 563 / 649) as long as
    `micromcp.Principal` itself is importable at runtime. An annotation that
    merely *reads* `Principal` but does not resolve to this class, or a
    subclass of it, is refused at registration rather than guessed at.
    """


# ---------------------------------------------------------------- asking the user
# The questions behind `Context.ask` (docs/design/ask.md). They are plain
# values: the server core decides how a question travels (MRTR rounds in an
# ordinary call, the input_required pause in a task) through the "asker" it
# gives the Context.

_ASK_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_ASK_ACTIONS = ("accept", "decline", "cancel")
# The other requests MRTR may carry, and the capability each needs.
_RAW_METHODS = {"sampling/createMessage": "sampling", "roots/list": "roots"}
_UNUSABLE = object()     # _Question.accept: the response does not answer it

# The restricted schema of a form (the spec's PrimitiveSchemaDefinition): a
# flat object of strings, numbers, booleans, and enums, plus arrays of enums.
_FORM_TOP = frozenset({"$schema", "type", "properties", "required", "title", "description"})
_FORM_KEYS = {
    "string": frozenset({"type", "title", "description", "minLength", "maxLength", "format",
                         "default", "enum", "enumNames", "oneOf"}),
    "number": frozenset({"type", "title", "description", "minimum", "maximum", "default"}),
    "integer": frozenset({"type", "title", "description", "minimum", "maximum", "default"}),
    "boolean": frozenset({"type", "title", "description", "default"}),
    "array": frozenset({"type", "title", "description", "minItems", "maxItems", "items",
                        "default"}),
}
_FORM_FORMATS = ("email", "uri", "date", "date-time")


class CannotAsk(Exception):
    """A question this call cannot put to the user: the request is of the
    2025 era, or its client did not declare the capability the question needs
    (`elicitation`, its `url` mode, `sampling`, `roots`). The specification
    forbids sending a client a request it did not declare.

    Check `ctx.can_ask` first, or catch this, to offer a fallback. Uncaught in
    an ordinary 2026-07-28 call, it is answered as the specification requires
    of a request that needs a capability its client did not declare: `-32021`
    (`400`) naming the capability, so the client learns what to declare.
    Uncaught in a task or a 2025-era call, where that answer does not exist,
    it is the handler's failure like any other.

    `required` is the missing capability as the client would declare it
    (`{"elicitation": {}}`, `{"elicitation": {"url": {}}}`, `{"sampling": {}}`,
    `{"roots": {}}`), or None when no declaration would help (the 2025 era).
    """

    def __init__(self, reason="", required=None):
        super().__init__(reason)
        self.required = required


class _AskStop(BaseException):
    """Control flow, not an error: an `ask` stops the handler here. A
    BaseException, so a handler's `except Exception` cannot swallow it, and
    not a CancelledError, so no cancel path mistakes it for one; `finally`
    blocks run as usual. The server core always catches it.

    reason    "input": an ordinary call needs answers; `requests` is the
              wire `inputRequests` (key to request)
              "carry": an ordinary call asked on a server with no `secret=`
              (a configuration error, answered with a logged 500)
              "halted": a task stopped (cancel, timeout, shutdown) while a
              sync handler waited for its answers; nobody reads the result
    """

    def __init__(self, reason: str, requests: dict | None = None):
        super().__init__(reason)
        self.reason, self.requests = reason, requests


class Answer:
    """The user's answer to one question.

    action      "accept", "decline", or "cancel"
    accepted, declined, cancelled
                booleans for the three
    content     on accept in form mode, the submitted fields (a dict, each
                value converted to the type the field was declared with, as a
                tool's arguments are); otherwise None

    `answer["name"]` reads a field (KeyError when not accepted or not
    given); `answer.get("name", default)` returns the default instead.
    """

    __slots__ = ("action", "content")
    __hash__ = None

    def __init__(self, action: str, content: dict | None = None):
        self.action, self.content = action, content

    @property
    def accepted(self) -> bool:
        return self.action == "accept"

    @property
    def declined(self) -> bool:
        return self.action == "decline"

    @property
    def cancelled(self) -> bool:
        return self.action == "cancel"

    def __getitem__(self, name):
        if self.content is None:
            raise KeyError(name)
        return self.content[name]

    def get(self, name, default=None):
        return default if self.content is None else self.content.get(name, default)

    def __eq__(self, other):
        if not isinstance(other, Answer):
            return NotImplemented
        return (self.action, self.content) == (other.action, other.content)

    def __repr__(self):
        # Field names only: an Answer that reaches a log or a traceback must
        # not carry what the user typed with it.
        fields = "" if self.content is None else f", fields={sorted(self.content)}"
        return f"Answer({self.action!r}{fields})"


class _Question:
    """One question, as `question`, `url_question`, and `input_request` build
    it: the wire request plus what is needed to judge a response to it."""

    __slots__ = ("method", "params", "key", "schema", "hints")

    def __init__(self, method, params, key, schema=None, hints=None):
        self.method, self.params, self.key = method, params, key
        self.schema, self.hints = schema, hints or {}

    @property
    def digest(self) -> str:
        """Eight hex digits of what is asked: part of the default key, so a
        handler that asks something else at the same position on a later
        round is asked again rather than handed a stale answer."""
        text = json.dumps([self.method, self.params], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("ascii")).hexdigest()[:8]

    def request(self) -> dict:
        """The wire request (an entry of `inputRequests`), a fresh copy."""
        return {"method": self.method, "params": copy.deepcopy(self.params)}

    def accept(self, raw):
        """The answer `raw` gives this question, or _UNUSABLE when it gives
        none: not an object, an unknown action, or accepted form content that
        does not fit the schema asked. An unusable response is no answer, so
        the question is asked again, never answered with an error."""
        if not isinstance(raw, dict):
            return _UNUSABLE
        if self.method != "elicitation/create":
            # input_request: the client's raw response, once it has the shape
            # its method's result must have; anything else is asked again.
            return copy.deepcopy(raw) if _raw_answer_ok(self.method, raw) else _UNUSABLE
        action = raw.get("action")
        if action not in _ASK_ACTIONS:
            return _UNUSABLE
        if action != "accept" or self.schema is None:
            return Answer(action)                # URL mode, decline, cancel: no content
        from .schema import _check, _from_json
        content = raw.get("content")
        if not isinstance(content, dict) or _check(content, self.schema) is not None:
            return _UNUSABLE
        try:
            content = {k: _from_json(v, self.hints[k]) if k in self.hints else copy.deepcopy(v)
                       for k, v in content.items()}
        except Exception:
            return _UNUSABLE
        return Answer("accept", content)


def _ask_key(key):
    if key is not None and (not isinstance(key, str) or not _ASK_KEY_RE.fullmatch(key)):
        raise ValueError(f"key must match [A-Za-z0-9_.-]{{1,64}}, not {key!r}")
    return key


def _ask_message(message, what):
    if not isinstance(message, str):
        raise TypeError(f"{what}: message must be a str")


def _string_choices(ann):
    """The values of a string Enum or a Literal of strings, else None."""
    if isinstance(ann, type) and issubclass(ann, enum.Enum):
        vals = [m.value for m in ann]
    elif typing.get_origin(ann) is typing.Literal:
        vals = list(typing.get_args(ann))
    else:
        return None
    return vals if vals and all(isinstance(v, str) for v in vals) else None


def _field_schema(name, hint):
    """(schema, the type to convert an answer with, required) for one form
    field declared as a Python type."""
    from .schema import _unwrap
    ann, required = _unwrap(hint), True
    while typing.get_origin(ann) in (typing.Required, typing.NotRequired):
        # A TypedDict's own markers: whether the key is required comes from
        # the class (`__required_keys__`), the type from inside.
        ann = _unwrap(typing.get_args(ann)[0])
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        args = typing.get_args(ann)
        rest = [a for a in args if a is not type(None)]
        if len(rest) == 1 and len(rest) < len(args):
            ann, required = _unwrap(rest[0]), False
    out = None
    if ann is bool:                              # before int: bool is an int
        out = {"type": "boolean"}
    elif ann is str:
        out = {"type": "string"}
    elif ann is int:
        out = {"type": "integer"}
    elif ann is float:
        out = {"type": "number"}
    elif ann is datetime.datetime:               # before date: a datetime is a date
        out = {"type": "string", "format": "date-time"}
    elif ann is datetime.date:
        out = {"type": "string", "format": "date"}
    elif (vals := _string_choices(ann)) is not None:
        out = {"type": "string", "enum": vals}
    elif typing.get_origin(ann) is list and len(typing.get_args(ann)) == 1 \
            and (vals := _string_choices(_unwrap(typing.get_args(ann)[0]))) is not None:
        out = {"type": "array", "items": {"type": "string", "enum": vals}}
    if out is None:
        raise ValueError(f"field {name!r}: {hint!r} cannot be asked in a form; use str, int, "
                         f"float, bool, date, datetime, a string Enum or Literal, a list of "
                         f"those, or X | None")
    return out, ann, required


def _titled(options) -> bool:
    return isinstance(options, list) and bool(options) and all(
        isinstance(o, dict) and set(o) == {"const", "title"} and isinstance(o["const"], str)
        and isinstance(o["title"], str) for o in options)


def _form_problem(schema) -> str | None:
    """Why a ready JSON Schema is not a form the specification allows, or None."""
    extra = sorted(str(k) for k in schema if k not in _FORM_TOP)
    if extra:
        return f"unsupported key(s) {extra} at the top of the schema"
    props = schema["properties"]
    req = schema.get("required", [])
    if not isinstance(req, list) or not all(isinstance(r, str) and r in props for r in req):
        return "required must be a list of property names"
    for name, prop in props.items():
        t = prop.get("type") if isinstance(prop, dict) else None
        if t not in _FORM_KEYS:
            return (f"property {name!r} must be a string, number, integer, boolean, or "
                    f"multi-select array (a form is flat: no nested objects)")
        bad = sorted(str(k) for k in prop if k not in _FORM_KEYS[t])
        if bad:
            return f"property {name!r}: unsupported key(s) {bad}"
        if t == "string":
            if "format" in prop and prop["format"] not in _FORM_FORMATS:
                return f"property {name!r}: format must be one of {list(_FORM_FORMATS)}"
            if "enum" in prop and not (isinstance(prop["enum"], list) and prop["enum"]
                                       and all(isinstance(v, str) for v in prop["enum"])):
                return f"property {name!r}: enum must be a list of strings"
            if "oneOf" in prop and not _titled(prop["oneOf"]):
                return f"property {name!r}: oneOf must be a list of {{const, title}}"
        if t == "array":
            items = prop.get("items")
            plain = (isinstance(items, dict) and items.get("type") == "string"
                     and set(items) == {"type", "enum"} and isinstance(items["enum"], list)
                     and items["enum"] and all(isinstance(v, str) for v in items["enum"]))
            titled = isinstance(items, dict) and set(items) == {"anyOf"} \
                and _titled(items["anyOf"])
            if not (plain or titled):
                return f"property {name!r}: an array must be a multi-select of string enums"
    try:
        json.dumps(schema, allow_nan=False)
    except (TypeError, ValueError):
        return "the schema is not JSON"
    return None


def _form(fields):
    """(requestedSchema, field name -> type to convert answers with)."""
    if isinstance(fields, dict) and fields.get("type") == "object" \
            and isinstance(fields.get("properties"), dict):
        problem = _form_problem(fields)
        if not problem:
            # Keys alone passed {"minLength": "3"}, which no answer could
            # then satisfy: the question was asked again forever.
            from .schema import _vet
            problem = _vet(fields, "fields", patterns=True)
        if problem:
            raise ValueError(problem if problem.startswith("fields") else f"fields: {problem}")
        return copy.deepcopy(fields), {}
    if isinstance(fields, type) and (typing.is_typeddict(fields)
                                     or dataclasses.is_dataclass(fields)):
        from .schema import _fields
        hints, optional = _fields(fields)
    elif isinstance(fields, dict):
        hints, optional = fields, set()
    else:
        raise ValueError("fields must be a dict of field name to type, a TypedDict or "
                         "dataclass, or a JSON Schema object")
    props, required, conv = {}, [], {}
    for name, hint in hints.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"field names must be non-empty strings, not {name!r}")
        props[name], conv[name], req = _field_schema(name, hint)
        if req and name not in optional:
            required.append(name)
    out = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out, conv


def question(message: str, fields, *, key: str | None = None) -> _Question:
    """A form question, for `ctx.ask_all`. `fields` as for `ctx.ask`; `key`
    pairs the question with its answer (default: its position in the call
    plus a digest of what is asked)."""
    _ask_message(message, "question")
    schema, hints = _form(fields)
    return _Question("elicitation/create",
                     {"mode": "form", "message": message, "requestedSchema": schema},
                     _ask_key(key), schema, hints)


def url_question(message: str, url: str, *, key: str | None = None) -> _Question:
    """A URL-mode question, for `ctx.ask_all`: the user is sent to `url`,
    an absolute URL. Put nothing in it that identifies or authenticates the
    user: the client sees it."""
    _ask_message(message, "url_question")
    u = urlsplit(url) if isinstance(url, str) else None
    if not u or not u.scheme or not u.netloc or any(ord(c) <= 0x20 or ord(c) == 0x7F
                                                    for c in url):
        raise ValueError(f"url_question: url must be an absolute URL, not {url!r}")
    return _Question("elicitation/create", {"mode": "url", "message": message, "url": url},
                     _ask_key(key))


def input_request(method: str, params: dict | None, *, key: str | None = None) -> _Question:
    """A raw server-to-client request for the two other methods MRTR may
    carry, `sampling/createMessage` and `roots/list`, for `ctx.ask_all`. The
    specification deprecates both: this makes them possible, not
    recommended. Its answer is the client's raw response, a dict, as sent."""
    if method not in _RAW_METHODS:
        raise ValueError(f"input_request: method must be one of {sorted(_RAW_METHODS)}; "
                         f"ask the user with question() or url_question()")
    params = {} if params is None else params
    if not isinstance(params, dict):
        raise ValueError("input_request: params must be a dict")
    try:
        json.dumps(params, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("input_request: params must be JSON") from None
    return _Question(method, copy.deepcopy(params), _ask_key(key))


def _ask_mode_ok(caps, mode) -> bool:
    """Whether `caps` (the request's client capabilities) admit an
    elicitation in `mode`. An empty `elicitation` object means form only."""
    e = caps.get("elicitation") if isinstance(caps, dict) else None
    if not isinstance(e, dict):
        return False
    if mode == "form":
        return not e or isinstance(e.get("form"), dict)
    return isinstance(e.get("url"), dict)


def _ask_refusal(caps, q):
    """Why a client with capabilities `caps` cannot be sent `q`: (reason, the
    capability it would have to declare), or None when it can."""
    if q.method == "elicitation/create":
        mode = q.params.get("mode", "form")
        if _ask_mode_ok(caps, mode):
            return None
        declared = isinstance(caps, dict) and isinstance(caps.get("elicitation"), dict)
        if mode == "url":
            return ("the client did not declare the elicitation capability with URL mode",
                    {"elicitation": {"url": {}}})
        return ("the client did not declare the elicitation capability"
                + (" with form mode" if declared else ""), {"elicitation": {"form": {}}}
                if declared else {"elicitation": {}})
    cap = _RAW_METHODS[q.method]
    if isinstance(caps, dict) and isinstance(caps.get(cap), dict):
        return None
    return f"the client did not declare the {cap} capability", {cap: {}}


def _raw_answer_ok(method, raw) -> bool:
    """Whether `raw` has the minimal shape of the result `method` returns
    (CreateMessageResult, ListRootsResult). Not a full validation: enough
    that a handler reading the documented fields is not handed nonsense."""
    if method == "sampling/createMessage":
        content = raw.get("content")
        return (isinstance(raw.get("role"), str) and isinstance(raw.get("model"), str)
                and (isinstance(content, dict)
                     or (isinstance(content, list) and all(isinstance(b, dict) for b in content))))
    roots = raw.get("roots")
    return isinstance(roots, list) and all(
        isinstance(r, dict) and isinstance(r.get("uri"), str) for r in roots)


_MARKERS = (Principal, Context)
