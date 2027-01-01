"""Transport-neutral request handling: validate, authenticate, dispatch, stream."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextvars
import copy
import dataclasses
import datetime
import enum
import functools
import hashlib
import inspect
import json
import os
import pathlib
import queue
import re
import secrets
import threading
import time

from collections.abc import Mapping
from urllib.parse import urlsplit

from ._constants import (
    ASK_TTL, CANCEL_GRACE, CORS_HEADERS, HANDSHAKE_METHODS, HEADER_MISMATCH, INTERNAL_ERROR,
    INVALID_PARAMS, INVALID_REQUEST, KEEPALIVE, LIST_METHODS, LOG_LEVELS, MAX_BODY, MAX_URI,
    LEGACY_VERSIONS, MAX_TASKS, META_CAPS, META_CLIENT, META_LOG, META_SERVER, META_SUB, META_VER,
    METHOD_NOT_FOUND, MISSING_CAPABILITY, OFFLOAD_BYTES, PARSE_ERROR, PROTOCOL, QUEUE_SIZE,
    ROUTING_HEADERS, SERVER_CARD, SERVER_CARD_MIME, SERVER_CARD_SCHEMA, SINGLETON_HEADERS,
    DIRECTORY_MIME, SKILLS_EXT, STREAM_BUDGET, TASK_POLL, TASK_RESULT_TTL, TASK_TIMEOUT,
    TASK_WORKERS, TASKS_EXT, UNSUPPORTED_VERSION, WELL_KNOWN, WORKERS, log,
)
from .errors import Error, Unauthorized, _Reply, _err
from .markers import _UNUSABLE, CannotAsk, Context, _AskStop, _ask_mode_ok, _ask_refusal
from .skills import read_contents
from .tasks import (_TASK_RUNNING, TASK_STATUSES, MemoryTaskStore, TaskRecord, TaskStore,
                    TaskTokens, _runner_wait)
from .registry import MCP, _allowed, _annotations_ok, _coerce, _is_async, _meta_ok
from .schema import _check, _convert, _converts_by_check, _extra, _Overflow, _Refusal

_SENTINEL_RE = re.compile(r"^=\?base64\?(.*)\?=$")
_CARD_NAME_RE = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")   # Server Card `name`
# What the Server Card schema calls a version range: ^1.2, ~1.2, >=1.2, 1.x, 1.*
_VERSION_RANGE_RE = re.compile(r"^[\^~<>=]|\*|(?:^|\.)[xX](?:\.|$)")


def _decode_hdr(v: str | None) -> str | None:
    """Undo the =?base64?...?= sentinel the spec defines for unsafe values.

    Mirrors the SDK codec: strict base64, canonical (re-encodes to the same
    bytes), valid UTF-8. Anything else decodes to None, which can never equal
    a body value — so a corrupt header is a mismatch, not a crash.
    """
    if not v:
        return v
    m = _SENTINEL_RE.match(v)
    if not m:
        return v
    try:
        raw = base64.b64decode(m.group(1), validate=True)
        if base64.b64encode(raw).decode() != m.group(1):
            return None
        return raw.decode()
    except Exception:
        return None


def _accepts(headers, mime: str) -> bool:
    """RFC 7231 Accept check with wildcards. No Accept header accepts anything."""
    accept = headers.get("accept")
    if not accept:
        return True
    major = mime.split("/", 1)[0]
    for part in accept.split(","):
        m = part.split(";", 1)[0].strip().lower()
        if m in (mime, "*/*", f"{major}/*"):
            return True
    return False


def _accepts_sse(headers) -> bool:
    """True only when Accept names text/event-stream itself (no wildcards)
    with a non-zero q: RFC 9110 §12.5.1 makes q=0 "not acceptable"."""
    for part in (headers.get("accept") or "").split(","):
        media, _, params = part.partition(";")
        if media.strip().lower() != "text/event-stream":
            continue
        for p in params.split(";"):
            k, _, v = p.strip().partition("=")
            if k.strip().lower() == "q":
                try:
                    return float(v.strip() or "1") > 0
                except ValueError:
                    return False
        return True
    return False


def _jsonable(o):
    """json.dumps default= for handler results: dataclasses, pydantic, sets, dates."""
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if callable(getattr(o, "model_dump", None)):
        return o.model_dump(mode="json")
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    if isinstance(o, (datetime.date, datetime.datetime, datetime.time)):
        return o.isoformat()
    if isinstance(o, (pathlib.PurePath, enum.Enum)):
        return o.value if isinstance(o, enum.Enum) else str(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


MCP_APP_MIME = "text/html;profile=mcp-app"


def embedded_resource(uri: str, *, mime_type: str = MCP_APP_MIME, text: str | None = None,
                      blob: bytes | None = None, meta: dict | None = None,
                      annotations: dict | None = None) -> dict:
    """An embedded-resource content block, the shape legacy MCP-UI hosts render: pass
    it to `result(content=[...])` from a tool handler. Exactly one of `text`
    (a str) or `blob` (bytes, sent base64) is required. `meta` goes on the
    embedded resource; `annotations` on the block.
    """
    if (text is None) == (blob is None):
        raise TypeError("embedded_resource: give exactly one of text= or blob=")
    if text is not None and not isinstance(text, str):
        raise TypeError("embedded_resource: text must be a str")
    if blob is not None and not isinstance(blob, (bytes, bytearray)):
        raise TypeError("embedded_resource: blob must be bytes")
    res: dict = {"uri": uri, "mimeType": mime_type}
    if blob is not None:
        res["blob"] = base64.b64encode(blob).decode()
    else:
        res["text"] = text
    if meta:
        _meta_ok(meta, "embedded resource")
        res["_meta"] = copy.deepcopy(meta)
    return _annotated({"type": "resource", "resource": res}, annotations, "embedded_resource")


def _annotated(block: dict, annotations, what: str) -> dict:
    if annotations is not None:
        block["annotations"] = _annotations_ok(annotations, what)
    return block


def text_content(text: str, *, annotations: dict | None = None) -> dict:
    """A text content block for `result(content=[...])`."""
    if not isinstance(text, str):
        raise TypeError("text_content: text must be a str")
    return _annotated({"type": "text", "text": text}, annotations, "text_content")


def _media(kind: str, data, mime_type, annotations) -> dict:
    what = f"{kind}_content"
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"{what}: data must be the raw bytes (they are base64-encoded for you)")
    if not isinstance(mime_type, str) or not mime_type.startswith(f"{kind}/"):
        raise ValueError(f"{what}: mime_type must be a {kind}/* type, e.g. "
                         + ("'image/png'" if kind == "image" else "'audio/wav'"))
    block = {"type": kind, "data": base64.b64encode(data).decode(), "mimeType": mime_type}
    return _annotated(block, annotations, what)


def image_content(data: bytes, mime_type: str, *, annotations: dict | None = None) -> dict:
    """An image content block from raw bytes, e.g.
    `result([image_content(png, "image/png")])`."""
    return _media("image", data, mime_type, annotations)


def audio_content(data: bytes, mime_type: str, *, annotations: dict | None = None) -> dict:
    """An audio content block from raw bytes, e.g.
    `result([audio_content(wav, "audio/wav")])`."""
    return _media("audio", data, mime_type, annotations)


def resource_link(uri: str, name: str, *, title: str | None = None,
                  description: str | None = None, mime_type: str | None = None,
                  size: int | None = None, annotations: dict | None = None) -> dict:
    """A resource-link content block: points at a resource the client can
    read (or not) instead of inlining it in the result."""
    for field, v in (("uri", uri), ("name", name)):
        if not isinstance(v, str) or not v:
            raise TypeError(f"resource_link: {field} must be a non-empty str")
    block = {"type": "resource_link", "uri": uri, "name": name}
    for key, v in (("title", title), ("description", description), ("mimeType", mime_type)):
        if v is not None:
            if not isinstance(v, str):
                raise TypeError(f"resource_link: {key} must be a str")
            block[key] = v
    if size is not None:
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise TypeError("resource_link: size must be a non-negative int (bytes)")
        block["size"] = size
    return _annotated(block, annotations, "resource_link")


class Result(dict):
    """A finished tool result a handler returns on purpose. Build it with
    `result(...)`; plain dicts are always data and get wrapped as JSON text.
    Only an explicit marker can control content types, `isError`, or `_meta`,
    so client-derived data can never be mistaken for one."""


def result(content=(), *, structured=None, is_error=False, meta=None) -> Result:
    """Build a tool result: `content` is a list of typed blocks (`{"type":
    "text", ...}`, `embedded_resource(...)`, ...); `structured` becomes
    `structuredContent`; `meta` becomes the result's `_meta` (merged with the
    server stamp; the reserved `io.modelcontextprotocol/` namespace is refused)."""
    out = Result(content=list(content))
    if structured is not None:
        out["structuredContent"] = structured
    if is_error:
        out["isError"] = True
    if meta:
        out["_meta"] = dict(meta)
    return out


_BLOCK_FIELDS = {"text": ("text",), "image": ("data", "mimeType"), "audio": ("data", "mimeType"),
                 "resource_link": ("uri", "name"), "resource": ("resource",)}


_RESULT_KEYS = ("content", "structuredContent", "isError", "_meta")


def _b64_ok(text) -> bool:
    try:
        base64.b64decode(text, validate=True)
        return True
    except ValueError:                        # binascii.Error is a ValueError
        return False


def _block_problem(b, where: str) -> str | None:
    """One content block checked as strictly as its helper would build it."""
    if not isinstance(b, dict) or b.get("type") not in _BLOCK_FIELDS:
        return f"{where} must be a block of type {sorted(_BLOCK_FIELDS)}"
    kind = b["type"]
    for f in _BLOCK_FIELDS[kind]:
        if f not in b:
            return f"{where} ({kind}) is missing {f!r}"
    if kind == "text" and not isinstance(b["text"], str):
        return f"{where} text must be a str"
    if kind in ("image", "audio"):
        if not isinstance(b["data"], str) or not _b64_ok(b["data"]):
            return (f"{where} ({kind}) data must be base64 text; "
                    f"use {kind}_content() to encode bytes")
        if not isinstance(b["mimeType"], str) or not b["mimeType"].startswith(f"{kind}/"):
            return f"{where} ({kind}) mimeType must be a {kind}/* type"
    if kind == "resource_link":
        for f in ("uri", "name", "title", "description", "mimeType"):
            if f in b and not isinstance(b[f], str):
                return f"{where} (resource_link) {f} must be a str"
        size = b.get("size")
        if "size" in b and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
            return f"{where} (resource_link) size must be a non-negative int"
    if kind == "resource":
        res = b["resource"]
        if not isinstance(res, dict) or not isinstance(res.get("uri"), str):
            return f"{where} resource needs a uri"
        if ("text" in res) == ("blob" in res):
            return f"{where} resource needs exactly one of text/blob"
        if "text" in res and not isinstance(res["text"], str):
            return f"{where} resource text must be a str"
        if "blob" in res and (not isinstance(res["blob"], str) or not _b64_ok(res["blob"])):
            return f"{where} resource blob must be base64 text; use embedded_resource(blob=...)"
        if "mimeType" in res and not isinstance(res["mimeType"], str):
            return f"{where} resource mimeType must be a str"
        if "_meta" in res:
            try:
                res["_meta"] = _meta_ok(res["_meta"], f"{where} resource")
            except ValueError as exc:
                return str(exc)
    if "_meta" in b:
        try:
            b["_meta"] = _meta_ok(b["_meta"], where)
        except ValueError as exc:
            return str(exc)
    if "annotations" in b:
        try:
            b["annotations"] = _annotations_ok(b["annotations"], where)
        except ValueError as exc:
            return str(exc)
    return None


_LONE = "a lone surrogate (half of a character), which UTF-8 cannot carry"


def _dumps(value, **kw) -> str:
    """The JSON text of anything this server sends: characters as they are,
    not `\\uXXXX` escapes (fewer bytes, and readable), no NaN/Infinity."""
    return json.dumps(value, allow_nan=False, ensure_ascii=False, **kw)


def _wire(value) -> bytes:
    """`_dumps` as UTF-8 bytes. A string holding a lone surrogate is refused
    here (UnicodeEncodeError, a ValueError): it is not a character."""
    return _dumps(value).encode()


def _utf8(text: str) -> str:
    try:
        text.encode()
    except UnicodeEncodeError:
        raise ValueError(f"the result has {_LONE}") from None
    return text


def _check_result(r: dict) -> str | None:
    """Validate an explicit Result against the CallToolResult shape hosts
    accept, normalizing it in place. Returns a problem string or None. A
    Result controls content, structuredContent, isError, and _meta only: the
    protocol fields every result carries (resultType, ttlMs, cacheScope) are
    the server's."""
    extra = sorted(str(k) for k in r if k not in _RESULT_KEYS)
    if extra:
        return f"unexpected key(s) {extra}; a result has {list(_RESULT_KEYS)}"
    if not isinstance(r.get("content"), list):
        return "content must be a list"
    for i, b in enumerate(r["content"]):
        problem = _block_problem(b, f"content[{i}]")
        if problem:
            return problem
    if "isError" in r and not isinstance(r["isError"], bool):
        return "isError must be a bool"
    if "structuredContent" in r and not isinstance(r["structuredContent"], dict):
        return "structuredContent must be an object"
    if "_meta" in r:
        try:
            _meta_ok(r["_meta"], "result")
        except ValueError as exc:
            return str(exc)
    try:
        _wire(r)
    except UnicodeEncodeError:
        return _LONE
    except (TypeError, ValueError) as exc:
        # As for a plain dict: an in-band isError, not a -32603 later.
        return f"not JSON ({exc})"
    return None


def _not_generator(value):
    """A generator handler is refused at registration; one that arrives
    through a wrapper would otherwise go out as its repr."""
    if inspect.isgenerator(value) or inspect.isasyncgen(value):
        raise ValueError("the handler returned a generator; return the whole value instead")


def _as_content(value) -> dict:
    if isinstance(value, Result):
        value = copy.deepcopy(dict(value))     # checked as a copy: annotations are normalized
        problem = _check_result(value)
        if problem:
            raise ValueError(f"handler returned a malformed result: {problem}")
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        # str() would send the Python repr as text. The MIME type is unknown,
        # so the handler has to say what the bytes are.
        raise ValueError("tool returned raw bytes; return result([image_content(data, "
                         "mime_type)]) (or audio_content / embedded_resource(blob=...))")
    _not_generator(value)      # here too for `tool_result`, which runs no handler
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = dataclasses.asdict(value)
    elif callable(getattr(value, "model_dump", None)):      # pydantic, no import
        value = value.model_dump(mode="json")
    if isinstance(value, (dict, list)):
        text = _utf8(_dumps(value, default=_jsonable))
        out = {"content": [{"type": "text", "text": text}]}
        if isinstance(value, dict):
            out["structuredContent"] = json.loads(text)   # the JSON-clean form
        return out
    return {"content": [{"type": "text", "text": _utf8(str(value))}]}


def _encode(status, payload) -> tuple[int, bytes]:
    """Serialize a response. A payload that will not serialize becomes -32603
    rather than an unframed transport error."""
    if payload is None:
        return status, b""
    try:
        return status, _wire(payload)
    except (TypeError, ValueError):
        log.exception("response payload is not JSON-serializable")
        rid = payload.get("id") if isinstance(payload, dict) else None
        status, payload = _err(500, rid, INTERNAL_ERROR, "Internal error")
        return status, json.dumps(payload).encode()


def _norm_path(p: str) -> str:
    return re.sub(r"/{2,}", "/", p or "/").rstrip("/")


_STATUS = {200: "200 OK", 202: "202 Accepted", 204: "204 No Content",
           304: "304 Not Modified", 400: "400 Bad Request", 401: "401 Unauthorized",
           403: "403 Forbidden", 404: "404 Not Found",
           405: "405 Method Not Allowed", 406: "406 Not Acceptable",
           411: "411 Length Required", 413: "413 Payload Too Large",
           500: "500 Internal Server Error", 503: "503 Service Unavailable"}


# ---------------------------------------------------------------- fork awareness
class _Fork:
    """A process-wide generation counter bumped in every forked child, so
    thread-backed state (pools, the WSGI loop) knows to rebuild itself."""
    gen = 0

    @classmethod
    def _after_fork(cls):
        cls.gen += 1


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_Fork._after_fork)


class _Pool:
    """A small thread pool built for this server's needs, where the stdlib
    executor is the wrong shape:

    - threads are daemons, so a handler the client abandoned can never hold
      the process open at exit;
    - it knows how busy it is, so a full pool refuses new work (503) instead
      of queueing it behind threads that will never come back;
    - it rebuilds itself after fork(), like `_Loop`, instead of inheriting a
      parent's dead threads.

    `submit()` returns a concurrent.futures.Future, which is all
    `loop.run_in_executor` needs. With `scope` (the server's `thread_scope=`),
    every callable runs inside a fresh `scope()`, entered and exited on the
    worker thread; see `_in_scope`.
    """

    def __init__(self, size: int, name: str, scope=None):
        self.size, self.name, self.scope = max(1, size), name, scope
        self._lock = threading.Lock()
        self._reset()

    def _reset(self):
        # A worker serves the queue it was started with, and frees a slot
        # only in that generation: after shutdown() or a fork, a job still
        # running in the old one cannot drive the new count below zero, and
        # an old worker cannot take the new queue's jobs (found by review
        # after 0.5.2: a size-1 pool ran two at once after shutdown()).
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self.inflight = 0
        self._gen = _Fork.gen

    def _forked(self):
        """Rebuild after a fork: the old threads are gone, and the lock may
        have been held by one of them at the fork, so it is replaced, not
        taken. Found by review after 0.5.2: a pool forked while busy was
        `full` in the child forever, so every call there was a 503."""
        if self._gen != _Fork.gen:
            self._lock = threading.Lock()
            self._reset()

    @property
    def full(self) -> bool:
        self._forked()
        return self.inflight >= self.size

    def submit(self, fn, *args):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._forked()
        with self._lock:
            self.inflight += 1
            q = self._q
            if len(self._threads) < self.size and self.inflight > len(self._threads):
                t = threading.Thread(target=self._worker, args=(q,), daemon=True,
                                     name=f"{self.name}-{len(self._threads)}")
                self._threads.append(t)
                t.start()
            # Queued under the lock, so a job is always ahead of the stop
            # markers shutdown() queues (found by review after 0.6.0: put
            # after them, it was left with no worker and its future unresolved).
            q.put((fut, fn, args))
        return fut

    def _worker(self, q):
        while True:
            item = q.get()
            if item is None:                    # shutdown(): this generation is over
                return
            fut, fn, args = item
            ran, out, exc = fut.set_running_or_notify_cancel(), None, None
            if ran:
                try:
                    out = (fn(*args) if self.scope is None
                           else _in_scope(self.scope, fn, args))
                except BaseException as e:
                    exc = e
            # The slot is free before the future resolves: its waiter may
            # submit at once (a check that went to the pool, then its
            # conversion), and found the pool full with nothing running.
            # Found by review after 0.5.2: a spurious 503 "server busy".
            with self._lock:
                if self._q is q:
                    self.inflight -= 1
            if ran:
                if exc is None:
                    fut.set_result(out)
                else:
                    fut.set_exception(exc)
                out = exc = None

    def shutdown(self):
        with self._lock:
            old, n = self._q, len(self._threads)
            self._reset()
        for _ in range(n):
            old.put(None)           # after the jobs already queued, each worker stops


def _in_scope(scope, fn, args):
    """`fn(*args)` inside a fresh `scope()`, on this thread. Entering or
    exiting the scope may raise, and that is then the call's failure. A scope
    cannot suppress the call's own exception: the server must not read a
    failed handler as one that returned None."""
    cm = scope()
    kind = type(cm)
    kind.__enter__(cm)
    try:
        out = fn(*args)
    except BaseException as exc:
        kind.__exit__(cm, type(exc), exc, exc.__traceback__)
        raise
    kind.__exit__(cm, None, None, None)
    return out

def _not_json(token):
    raise ValueError(f"{token} is not JSON")


def _finite(text):
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError(f"{text} overflows a double")
    return value


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate object key")
    return obj


_SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F]")


def _loads(raw: bytes):
    """json.loads that refuses what RFC 8259 does not define: the NaN/Infinity
    literals Python's parser accepts, numbers that overflow to infinity, an
    object that repeats a key (RFC 8259 leaves which one wins to each
    parser), and a string with a lone surrogate (a `\\uD83C` escape without
    its other half, which no UTF-8 reply could repeat). Handlers only ever
    see finite numbers, one value per key, and text that is all characters."""
    body = json.loads(raw, parse_constant=_not_json, parse_float=_finite,
                      object_pairs_hook=_unique_keys)
    if _SURROGATE_ESCAPE.search(raw):
        # Only an escape can bring one in (raw surrogate bytes are not
        # UTF-8), and a body with none skips this second pass. Pairs pass.
        _wire(body)
    return body


_LEGACY_RESOURCE_NOT_FOUND = -32002      # the 2025-11-25 code
# Errors about the envelope, not the request's own answer: these keep their
# 4xx for a 2025-era client too (see `_error_reply`).
_LEGACY_HTTP_CODES = (PARSE_ERROR, INVALID_REQUEST, UNSUPPORTED_VERSION, HEADER_MISMATCH)


class _ResourceNotFound(Error):
    """`resources/read` of a URI that is not served (or is hidden): -32602
    with the URI in `data`, as 2026-07-28 shows; -32002 to a 2025-era client."""

    def __init__(self, uri):
        super().__init__(INVALID_PARAMS, "Resource not found", data={"uri": uri})


def _error_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


class _BadArguments:
    """What `_bind_call` hands back for arguments that fail the tool's schema
    or conversion. The call is answered with an in-band `isError` result, so
    the model reads the problem and can retry; 2026-07-28 reserves -32602 for
    a `tools/call` that is itself malformed (`arguments` not an object)."""

    __slots__ = ("message",)

    def __init__(self, message):
        self.message = message

    def result(self):
        return _error_result(self.message)


# ---------------------------------------------------------------- asking the user
# Questions in an ordinary call travel by Multi Round-Trip Requests: the
# server answers input_required, the client sends the same request again with
# the answers, and the handler runs again from the top. Nothing is kept here
# between rounds: the answers so far ride in a signed requestState. Design:
# docs/design/ask.md, section 2.
_ASK_METHODS = frozenset({"tools/call", "prompts/get", "resources/read"})
_ASK_SALT = "micromcp.ask"
_STATE_REFUSED = "Invalid or expired requestState"   # every refusal, whatever the reason


class _InputRequired(dict):
    """An InputRequiredResult. It names its own `resultType` and carries
    exactly `inputRequests` and `requestState` (plus the server `_meta` every
    result has), so `respond` must not give it a finished result's cache
    defaults; nor is it ever an `isError` result or checked against an
    `outputSchema`."""


def _ask_target(method, params):
    """What a requestState is bound to besides the method: the tool or
    prompt name, or the resource URI."""
    return params.get("uri") if method == "resources/read" else params.get("name")


def _ask_digest(method, params) -> str:
    """A digest of the request's arguments, so a requestState cannot be
    replayed on the same tool with other arguments."""
    args = {} if method == "resources/read" else (params.get("arguments") or {})
    text = json.dumps(args, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


class _NoAsk:
    """The asker of a call that can ask nothing: a 2025-era request, whose
    era asked over a session this server does not keep."""

    def __init__(self, reason):
        self.reason = reason

    def can(self, mode):
        return False

    async def ask(self, qs):
        raise CannotAsk(self.reason)

    def ask_sync(self, qs):
        raise CannotAsk(self.reason)


class _InlineAsk:
    """Questions in an ordinary call. It never waits: a question whose key
    has a usable answer in `answers` (the requestState's, then the retry's
    `inputResponses`) gets it; at the first one without, the handler stops
    with `_AskStop` and the core answers input_required, with a requestState
    carrying `kept`. One per request; nothing outlives it.

    The default key is the question's position in the run plus a digest of
    what it asks, so a replay that asks the same things in the same order
    finds its answers, and one that asks something else at a position is
    asked again rather than handed a stale answer."""

    def __init__(self, caps, carry, answers):
        self.caps, self.carry, self.answers = caps, carry, answers
        self.pos = 0          # questions asked so far in this run
        self.keys = set()
        self.kept = {}        # key -> raw response: the answers this run used

    def can(self, mode):
        return self.carry and _ask_mode_ok(self.caps, mode)

    async def ask(self, qs):
        return self._ask(qs)

    def ask_sync(self, qs):
        return self._ask(qs)    # a sync handler too: an inline question never blocks

    def _ask(self, qs):
        for q in qs:
            refusal = _ask_refusal(self.caps, q)
            if refusal:
                raise CannotAsk(*refusal)
        if not self.carry:
            raise _AskStop("carry")
        keys = []
        for q in qs:
            self.pos += 1
            k = q.key or f"q{self.pos}-{q.digest}"
            if k in self.keys or k in keys:
                raise ValueError(f"question key {k!r} is used twice in this call")
            keys.append(k)
        self.keys.update(keys)
        out, missing = [], {}
        for k, q in zip(keys, qs, strict=True):
            raw = self.answers.get(k)
            got = _UNUSABLE if raw is None else q.accept(raw)
            if got is _UNUSABLE:
                missing[k] = q.request()     # unanswered, or answered unusably: asked again
            else:
                self.kept[k] = raw
                out.append(got)
        if missing:
            raise _AskStop("input", missing)
        return out


# ---------------------------------------------------------------- tasks (experimental)
_TASK_METHODS = frozenset({"tasks/get", "tasks/cancel", "tasks/update"})
_STATUS_EVERY = 1.0     # seconds between status-message writes for one task
_PURGE_EVERY = 30.0     # seconds between purges of expired tasks, outside task creation


class _TaskShape(dict):
    """A result that is a task (CreateTaskResult, GetTaskResult). It names its
    own `resultType`, and its `ttlMs` is the task's lifetime, so `respond`
    must not give it the cache defaults every other result gets: inheriting
    `ttlMs: 0` would make a live task read as already expired."""


def _declares_tasks(params) -> bool:
    """True when this request's own capabilities declare the Tasks extension.
    The spec decides per request: an earlier declaration never carries over."""
    caps = (params.get("_meta") or {}).get(META_CAPS)
    ext = caps.get("extensions") if isinstance(caps, dict) else None
    return isinstance(ext, dict) and isinstance(ext.get(TASKS_EXT), dict)


def _needs_capability(exc: CannotAsk) -> Error:
    """An uncaught `CannotAsk` in an ordinary 2026-07-28 call: the request
    needed a capability its client did not declare, which the specification
    answers with -32021 (400) naming it, not with a tool error or a 500."""
    return Error(MISSING_CAPABILITY, "Missing required client capability",
                 data={"requiredCapabilities": exc.required})


def _needs_tasks() -> Error:
    """-32021, naming the extension the client must declare; 400, as the spec
    requires for this code over HTTP."""
    return Error(MISSING_CAPABILITY, "Missing required client capability",
                 data={"requiredCapabilities": {"extensions": {TASKS_EXT: {}}}})


def _names_task_ids(params) -> bool:
    subs = params.get("notifications")
    return isinstance(subs, dict) and "taskIds" in subs


def _iso(t: float) -> str:
    """Epoch seconds as the ISO 8601 UTC timestamp the wire carries."""
    return datetime.datetime.fromtimestamp(t, datetime.UTC).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _rpc_error(code, message, data=None) -> dict:
    """A JSON-RPC error object to store on a failed task. `data` that will not
    serialize is dropped here, or every later `tasks/get` would fail on it."""
    out = {"code": code, "message": str(message)}
    if data is not None:
        try:
            json.dumps(data, allow_nan=False)
            out["data"] = data
        except (TypeError, ValueError):
            log.warning("a task's error data is not JSON-serializable; dropped")
    return out


def _inline_result(result: dict) -> dict:
    """A runner's finished CallToolResult (enveloped, as `tool_result` makes
    it) as an inline call returns it before `respond`: without the envelope,
    which `respond` adds back for the modern era and a 2025-era answer never
    carries."""
    out = {k: v for k, v in result.items() if k not in ("resultType", "ttlMs", "cacheScope")}
    meta = out.get("_meta")
    if isinstance(meta, dict) and META_SERVER in meta:
        meta = {k: v for k, v in meta.items() if k != META_SERVER}
        if meta:
            out["_meta"] = meta
        else:
            del out["_meta"]
    return out


# `prepare(principal=...)` not given: `authenticate` decides, as it always has.
_NOT_SUPPLIED = object()


class _RunnerFailed(Exception):
    """A TaskRunner method raised; the runner's exception is its __cause__."""


def _runner_record_problem(rec, owner) -> str | None:
    """Why the record `runner.start` returned cannot be a task handle, or None.
    The ID goes into a header and into later requests, so it is checked here,
    once, rather than trusted."""
    if not isinstance(rec, TaskRecord):
        return f"start must return a TaskRecord or None, not {type(rec).__name__}"
    tid = rec.task_id
    if not isinstance(tid, str) or not tid or len(tid) > MAX_URI \
            or any(ord(c) < 0x21 or ord(c) > 0x7E for c in tid):
        return (f"task_id must be 1 to {MAX_URI} printable ASCII characters without "
                f"spaces (it travels in the Mcp-Name header)")
    if rec.owner != owner:
        return "the record's owner is not the one start was given"
    if rec.status not in TASK_STATUSES:
        return f"unknown status {rec.status!r}"
    return None


def _on_loop(loop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:                     # a worker thread: no running loop
        return False


def _call_on(loop, fn, *args):
    """Run `fn(*args)` on `loop`: at once when this is its thread, else soon."""
    if _on_loop(loop):
        fn(*args)
        return
    try:
        loop.call_soon_threadsafe(fn, *args)
    except RuntimeError:                     # the loop is closed: nothing left to stop
        pass


def _quietly(fn, *args, **kw):
    """A store write nobody waits for: a failure is logged, not lost."""
    try:
        fn(*args, **kw)
    except Exception:
        log.exception("task store write failed")


def _wake_future(fut):
    if not fut.done():
        fut.set_result(None)


class _Waiting:
    """One `ask` waiting in a task: its questions still outstanding (key to
    question), the answers so far, and what wakes the handler."""

    __slots__ = ("order", "asked", "got", "wake", "fut")

    def __init__(self, order, asked, fut):
        self.order, self.asked, self.got = order, asked, {}
        self.wake = threading.Event()        # a sync handler's thread waits on this
        self.fut = fut                       # an async handler awaits this, on the run's loop


class _TaskRun:
    """One task running in this process: what stops it, its status messages
    on their way to the store, and the questions its handler asks.

    `status()` may be called from any thread, since a sync handler runs on a
    pool thread. Writes are spaced `_STATUS_EVERY` apart so a tight loop
    cannot flood the store; a message that arrives too soon waits on a timer
    on the loop, so the latest one always lands, at the latest when the run
    ends. A blocking store is never written on the event loop itself.

    It is also the Context's asker in a task (section 3 of
    docs/design/ask.md): an `ask` pauses the handler, the task shows
    `input_required` with the outstanding questions, and `tasks/update`
    (`deliver`) answers them. Questions and answers are kept under `_qlock`,
    so any thread may ask or answer, and every store write of them goes
    through `sync_store`, one at a time.
    """

    def __init__(self, core, store, task_id, tool, loop, caps=None):
        self.core, self.store, self.task_id, self.tool, self.loop = core, store, task_id, tool, loop
        self.stop = threading.Event()        # what `ctx.cancelled` reads; set it with halt()
        self.handle = None                   # the asyncio.Task, once scheduled
        self.held = True                     # holds a max_tasks slot (under the core's _task_lock)
        self.ending = None                   # the kept write of its end, once begun
        self._lock = threading.Lock()
        self._pending = None                 # the latest message not yet written
        self._last = float("-inf")           # time.monotonic() of the last write
        self._timer = False                  # a delayed write is scheduled
        self._ended = False
        # Questions: the capabilities of the tools/call that created the task
        # decide what may be asked, as the design says.
        self.caps = caps if isinstance(caps, dict) else {}
        self._qlock = threading.Lock()
        self._waiting: list[_Waiting] = []   # asks in progress (several, if gathered)
        self._keys: set[str] = set()         # every key used: unique over the task's life
        self._count = 0
        self._qwrite = asyncio.Lock()        # one store write of the questions at a time
        self._kept: set = set()              # store writes in flight, kept from the GC

    def halt(self):
        """Stop the run: `ctx.cancelled` turns true, and a sync handler that
        waits for answers wakes and stops. Any thread; idempotent."""
        self.stop.set()
        with self._qlock:
            waiting = list(self._waiting)
        for w in waiting:
            w.wake.set()

    # -- the Context's asker ----------------------------------------------
    def can(self, mode):
        return _ask_mode_ok(self.caps, mode)    # nothing leaves the process: no secret needed

    def _open(self, qs, fut):
        for q in qs:
            refusal = _ask_refusal(self.caps, q)
            if refusal:
                raise CannotAsk(*refusal)
        with self._qlock:
            keys = []
            for q in qs:
                if q.key is not None:
                    k = q.key
                    # The spec forbids reusing a key over a task's life, so a
                    # client never pairs an answer with the wrong question.
                    if k in self._keys or k in keys:
                        raise ValueError(f"question key {k!r} was already used in this task; "
                                         f"keys are unique over a task's life")
                else:
                    while True:
                        self._count += 1
                        k = f"q{self._count}"
                        if k not in self._keys and k not in keys:
                            break
                keys.append(k)
            self._keys.update(keys)
            w = _Waiting(keys, dict(zip(keys, qs, strict=True)), fut)
            self._waiting.append(w)
        return w

    def _close(self, w):
        """Forget an ask that returned or was abandoned. True when it left
        questions outstanding on a run that goes on (the handler gave up on
        the ask itself), so the store must be told."""
        with self._qlock:
            if w in self._waiting:
                self._waiting.remove(w)
            return bool(w.asked) and not self.stop.is_set()

    def keep(self, coro):
        """Run `coro`, a store write of something already decided, as a task
        of its own on the run's loop (call this there). Whoever waits for it
        waits through asyncio.shield: a cancel ends the wait, never the write,
        which would leave the store telling an old state for good (found by
        review after 0.6.0: a task left "working" after it completed, and
        answers taken that never woke the handler)."""
        t = self.loop.create_task(coro)
        self._kept.add(t)
        t.add_done_callback(self._kept.discard)
        return t

    def _resync(self):
        """Rewrite the questions from any thread, without waiting."""
        _call_on(self.loop, lambda: self.keep(self._write_questions()))

    async def sync_store(self):
        """Write the questions now outstanding to the store: `input_required`
        with them, or `working` when none is left. Writes go one at a time
        and each takes the questions as they are when it starts, so the last
        write always tells the latest state, however askers and answers
        interleave. A task that has ended is never revived: `expect` names
        only the running statuses. Call it on the run's loop.

        The write is kept (`keep`): a caller that stops waiting (an ask
        abandoned, a request gone away) leaves it, and the one after it, in
        order. Found by review after 0.6.0: a cancelled wait let go of the
        turn while its store thread still wrote, so the next write could land
        first and be overwritten by the older one: an abandoned question
        shown again."""
        await asyncio.shield(self.keep(self._write_questions()))

    async def _write_questions(self):
        async with self._qwrite:
            with self._qlock:
                asked = {k: q.request() for w in self._waiting for k, q in w.asked.items()}
            try:
                await self.core._sc(self.store, "transition", self.task_id, time.time(),
                                    expect=_TASK_RUNNING,
                                    status="input_required" if asked else "working",
                                    input_requests=asked or None, wait=True)
            except Exception:
                log.exception("could not record the questions of a task of tool %r", self.tool)

    async def ask(self, qs):
        """Pause an async handler until every question in `qs` is answered.
        Cancellation (tasks/cancel, the timeout) arrives as CancelledError."""
        if self.stop.is_set():
            raise asyncio.CancelledError()
        w = self._open(qs, self.loop.create_future())
        try:
            await self.sync_store()
            await w.fut
        finally:
            if self._close(w):
                self._resync()
        return [w.got[k] for k in w.order]

    def ask_sync(self, qs):
        """Block a sync handler's pool thread until every question in `qs`
        is answered, or the run is stopped (cancel, timeout, shutdown), which
        raises `_AskStop` so the thread unwinds and returns to its pool."""
        if _on_loop(self.loop):
            raise RuntimeError("ask_sync would block the event loop: an async handler "
                               "uses await ctx.ask(...)")
        if self.stop.is_set():
            raise _AskStop("halted")
        w = self._open(qs, None)
        try:
            try:
                written = asyncio.run_coroutine_threadsafe(self.sync_store(), self.loop)
            except RuntimeError:                 # the loop is closed: the run is over
                raise _AskStop("halted") from None
            while True:
                try:
                    written.result(0.25)
                    break
                except TimeoutError:
                    if self.stop.is_set():
                        written.cancel()
                        raise _AskStop("halted") from None
            w.wake.wait()
            if w.asked:                          # woken by halt(), not by the answers
                raise _AskStop("halted")
        finally:
            if self._close(w):
                self._resync()
        return [w.got[k] for k in w.order]

    def _offer(self, responses):
        """Take the usable answers among `responses` (key to response).
        Keys not outstanding are ignored, and an unusable response leaves its
        question outstanding. Returns (anything taken, asks now complete)."""
        taken, done = False, []
        with self._qlock:
            for w in self._waiting:
                for k in [k for k in w.asked if k in responses]:
                    got = w.asked[k].accept(responses[k])
                    if got is _UNUSABLE:
                        continue
                    w.got[k] = got
                    del w.asked[k]
                    taken = True
                    if not w.asked:
                        done.append(w)
        return taken, done

    async def deliver(self, responses):
        """`tasks/update`: answer outstanding questions, wake each handler
        whose questions are all answered, and return once the store shows the
        new state (the answered keys gone, or `working`), so a `tasks/get`
        right after the acknowledgment sees it. What was taken is never lost
        to a request that goes away meanwhile: the wake comes first, and the
        write is kept (`sync_store`). A woken handler may write its next
        question before or after this write; either way each write takes the
        questions as they are when its turn comes, so the last one tells the
        latest state, and a terminal write is never overwritten (`expect`)."""
        if not _on_loop(self.loop):
            # The run's lock and futures belong to its loop.
            try:
                handed = asyncio.run_coroutine_threadsafe(self.deliver(responses), self.loop)
            except RuntimeError:                 # its loop is closed: nothing waits any more
                return
            await asyncio.wrap_future(handed)
            return
        taken, done = self._offer(responses)
        for w in done:
            w.wake.set()
            if w.fut is not None:
                _wake_future(w.fut)
        if taken:
            await self.sync_store()

    def status(self, message):
        with self._lock:
            if self._ended:
                return
            self._pending = message
            if self._timer:
                return                       # the scheduled write takes the latest
            wait = self._last + _STATUS_EVERY - time.monotonic()
            if wait > 0:
                self._timer = True
            else:
                self._last, self._pending = time.monotonic(), None
        if wait > 0:
            _call_on(self.loop, self.loop.call_later, wait, self._flush)
        else:
            self._write(message)

    def _flush(self):
        with self._lock:
            self._timer = False
            if self._ended or self._pending is None:
                return
            message, self._pending = self._pending, None
            self._last = time.monotonic()
        self._write(message)

    def _write(self, message):
        if self.store.blocking and _on_loop(self.loop):
            self.core._aux.submit(functools.partial(
                _quietly, self.store.set_message, self.task_id, message, time.time()))
        else:
            _quietly(self.store.set_message, self.task_id, message, time.time())

    def end(self):
        """Stop taking messages. Returns the one still waiting, if any, for
        the final write to carry."""
        with self._lock:
            self._ended = True
            message, self._pending = self._pending, None
        return message


class _Core:
    """Transport-neutral MCP logic: validate, dispatch, wrap.

    Both transports feed it a lowercase header mapping and a parsed body, and
    get back (http_status, json_payload). Nothing here knows about WSGI, ASGI,
    sockets, or frameworks.

    allowed_origins   browser Origins admitted (and given CORS headers)
    allowed_hosts     Host values admitted; empty disables the check
    authenticate      (headers) -> principal | None; may be `async def`. A sync
                      callback runs on its own small pool, so it may block
                      without competing with handlers.
    path              if set, only this path is served (404 elsewhere)
    max_body          request body cap in bytes
    workers           thread-pool size for sync handlers; a full pool answers
                      503 rather than queueing
    timeout           seconds a WSGI request may take before it fails with 500
                      (None or 0: no cap)
    stream_budget     notification bytes one streaming call may emit
    keepalive         seconds of SSE silence before a comment frame is sent
    cancel_grace      seconds a cancelled handler gets before it is logged
    queue_size        SSE frames buffered ahead of the client
    offload_bytes     bodies larger than this are parsed off the event loop
    legacy            None (default): only the stateless 2026-07-28 revision is
                      served and a handshake-era client is refused with -32022.
                      "stateless": 2025-era clients are served too, per request
                      and without sessions — `initialize` is answered from the
                      registry each time, the initialized notification gets 202,
                      and GET/DELETE stay 405. That is the posture the official
                      SDKs call stateless legacy serving; it reaches hosts still
                      on the handshake era without reintroducing session state.
    resource_metadata the RFC 9728 protected-resource document (a dict) to serve
                      at /.well-known/oauth-protected-resource[<path>]; it also
                      supplies the default challenge URL for `Unauthorized`.
    server_card       {"url": ..., "name": ..., "repository": ...} to publish a
                      Server Card at <url>/server-card: `url` is this endpoint's
                      public URL, `name` a reverse-DNS "namespace/name", and
                      `repository` ({"url", "source"}) optional. The rest comes
                      from the registry (`MCP(description=...)` is required).
    fallback          an app for every other path, once `path=` is set: an ASGI
                      app on `ASGIServer`, a WSGI app on `Server`. It gets the
                      request untouched (body unread, no MCP checks) after the
                      `allowed_hosts` check; the endpoint, the Server Card, and
                      the RFC 9728 document stay micromcp's. For plain routes
                      beside /mcp, such as links a tool returns to things it
                      renders.
    thread_scope      None, or a callable taking no arguments that returns a
                      context manager. Every callable the server runs on its
                      thread pools (sync handlers, the consuming of a sync
                      generator, a sync `authenticate`, task runner calls,
                      blocking task-store calls) runs inside a fresh one,
                      entered and exited on that worker thread, also when the
                      callable raises. An exception from entering or exiting
                      is the callable's failure. For per-thread resources a
                      framework manages per request: closing stale database
                      connections, a scoped session. It runs on every
                      offloaded call, so keep it cheap.

    Tasks (experimental, the `io.modelcontextprotocol/tasks` extension; they
    apply to tools registered with `task=`):

    tasks             a TaskStore, such as `MemoryTaskStore()` for one process.
                      Required when a tool runs its tasks here (`task=` with no
                      `runner=`): None then raises ValueError, since no store
                      is ever made for you. Per-process memory under several
                      workers is a choice the operator must make in writing,
                      not a default nobody noticed. Tools with `runner=` need
                      no store.
    task_timeout      seconds a task may run before it is cancelled and failed
                      (the WSGI `timeout=` does not apply to tasks)
    task_result_ttl   seconds a finished task is kept after it ends
    task_poll         seconds, sent to clients as `pollIntervalMs`
    task_workers      thread-pool size for sync task handlers, apart from
                      `workers`, so long jobs cannot hold every request thread
    max_tasks         tasks running at once; one more is refused with 503
    task_owner        (principal) -> str, the key that binds a task to whoever
                      created it; may be `async def`. The default is the
                      principal's `sub`, paired with `claims["iss"]` when
                      present. Without `authenticate=` tasks have no owner and
                      the unguessable task ID is the only credential.

    Asking the user (`ctx.ask`; docs/design/ask.md):

    secret            a str or bytes of at least 32 bytes, or a list of them
                      (the first signs, all verify, for rotation): signs the
                      `requestState` that carries the answers between rounds
                      of an ordinary call. Required for questions outside a
                      task; there is no generated default, since a
                      per-process key fails whenever a retry reaches another
                      worker. Use the same secret on every worker.
    ask_ttl           seconds a `requestState` stays valid
    """

    def __init__(self, mcp: MCP, *, allowed_origins=(), allowed_hosts=(),
                 authenticate=None, path=None, max_body=MAX_BODY,
                 workers=WORKERS, timeout=300.0, stream_budget=STREAM_BUDGET,
                 keepalive=KEEPALIVE, cancel_grace=CANCEL_GRACE,
                 queue_size=QUEUE_SIZE, offload_bytes=OFFLOAD_BYTES,
                 legacy=None, resource_metadata=None, server_card=None, fallback=None,
                 tasks=None, task_timeout=TASK_TIMEOUT, task_result_ttl=TASK_RESULT_TTL,
                 task_poll=TASK_POLL, task_workers=TASK_WORKERS, max_tasks=MAX_TASKS,
                 task_owner=None, secret=None, ask_ttl=ASK_TTL, thread_scope=None):
        if thread_scope is not None and not callable(thread_scope):
            raise TypeError("thread_scope must be None or a callable returning a context "
                            "manager")
        self.thread_scope = thread_scope
        if legacy not in (None, "stateless"):
            raise ValueError('legacy must be None or "stateless"')
        if path and not str(path).startswith("/"):
            # "/mcp" would never match "mcp": every request would be a 404,
            # or, with a fallback, handed to it with its bearer token.
            raise ValueError(f"path must start with '/' (got {path!r})")
        if fallback is not None:
            if not callable(fallback):
                raise TypeError("fallback must be an app (a callable)")
            if not path:
                raise ValueError("fallback= needs path=: without it every path is the MCP "
                                 "endpoint, and the fallback would never be called")
        self.fallback = fallback
        if fallback is not None and not allowed_hosts:
            # The endpoint is shielded from DNS rebinding by its Origin check
            # too; the fallback is not, since a same-origin GET carries none.
            log.warning("fallback= without allowed_hosts: a DNS-rebinding page can read what "
                        "the fallback serves; pass allowed_hosts= with this server's names")
        self.metadata_url = None
        if resource_metadata is not None:
            if not isinstance(resource_metadata, dict):
                raise TypeError("resource_metadata must be a dict (RFC 9728 document)")
            json.dumps(resource_metadata, allow_nan=False)   # fail at construction, not on GET
            res = resource_metadata.get("resource")
            u = urlsplit(res) if isinstance(res, str) else None
            if not u or u.scheme not in ("http", "https") or not u.netloc or u.query \
                    or u.fragment or any(ord(c) < 0x21 or ord(c) > 0x7E for c in res):
                raise ValueError("resource_metadata['resource'] must be an absolute http(s) "
                                 "URL without query or fragment (RFC 9728)")
            # RFC 9728 §3: the metadata URL is the resource's origin plus the
            # well-known path plus the resource's path. Derived from the
            # operator's own configuration — never from Host or a proxy header —
            # and the document is served at exactly that path, so the challenge
            # can never point at something this server does not answer.
            suffix = _norm_path(u.path) if u.path not in ("", "/") else ""
            self.metadata_url = f"{u.scheme}://{u.netloc}{WELL_KNOWN}{suffix}"
            self.well_known_path = WELL_KNOWN + suffix
            if path and suffix and _norm_path(path) != suffix:
                log.warning("resource_metadata['resource'] path %r differs from path=%r: the "
                            "document is served at %s; make sure requests for it reach this "
                            "server (a proxy that strips a prefix must not strip this one)",
                            suffix, path, self.well_known_path)
        self.legacy = legacy
        self.resource_metadata = copy.deepcopy(resource_metadata)
        self._warned_bare = False
        self.mcp = mcp
        self.allowed_origins = set(allowed_origins)
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        self.authenticate = authenticate
        self.path = _norm_path(path) if path else None
        self.max_body = max_body
        if timeout is not None and (isinstance(timeout, bool)
                                    or not isinstance(timeout, (int, float))
                                    or not 0 <= timeout < float("inf")):
            raise ValueError("timeout must be None or a finite number of seconds, 0 or more "
                             "(0: no limit)")
        self.timeout = timeout or None
        self.stream_budget = stream_budget
        self.keepalive = keepalive
        self.cancel_grace = cancel_grace
        self.queue_size = queue_size
        self.offload_bytes = offload_bytes
        self.server_card = self.card_path = self._card_etag = None
        if server_card is not None:
            self._build_card(server_card, path)
        self._pool = _Pool(workers, "micromcp-worker", thread_scope)
        # Pre-dispatch work (authenticate, parsing large bodies) gets its own
        # lane, so untrusted handler code can never starve the auth path.
        self._aux = _Pool(max(2, workers // 4), "micromcp-aux", thread_scope)
        self._init_tasks(tasks, task_timeout, task_result_ttl, task_poll, task_workers,
                         max_tasks, task_owner)
        self._init_ask(secret, ask_ttl)

    def _init_ask(self, secret, ttl):
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) \
                or not 0 < ttl < float("inf"):
            raise ValueError("ask_ttl must be a finite number of seconds above 0")
        self.ask_ttl = float(ttl)
        self._ask_tokens = None
        if secret is not None:
            tok = TaskTokens(secret, salt=_ASK_SALT, max_age=self.ask_ttl)
            # A requestState comes back inside a request body, beside the
            # retry's own arguments and answers, so it may use at most half
            # of `max_body`; one larger is neither issued nor read.
            tok._limit = self.max_body // 2
            self._ask_tokens = tok

    def _init_tasks(self, store, timeout, result_ttl, poll, workers, max_tasks, owner):
        if store is not None and not isinstance(store, TaskStore):
            raise TypeError("tasks must be a TaskStore, such as MemoryTaskStore()")
        for label, v, low in (("task_timeout", timeout, 0), ("task_poll", poll, 0),
                              ("task_result_ttl", result_ttl, None)):
            # Finite, since each becomes an integer count of milliseconds.
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not (0 <= v < float("inf")) or (low is not None and v <= low):
                raise ValueError(f"{label} must be a finite number of seconds"
                                 + (" above 0" if low is not None else " (0 or more)"))
        for label, v in (("task_workers", workers), ("max_tasks", max_tasks)):
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError(f"{label} must be an int of 1 or more")
        if owner is not None and not callable(owner):
            raise TypeError("task_owner must be a callable (principal) -> str")
        if store is None:
            local = [e["name"] for e in list(self.mcp.tools.values())
                     if e.get("_task") and e.get("_runner") is None]
            if local:
                raise ValueError(
                    f"tool {local[0]!r} has task= but no runner=, so its tasks run in this "
                    f"process and need a store: pass tasks= to the server, such as "
                    f"tasks=MemoryTaskStore() for one process")
        self._tasks_given = store
        self.task_timeout, self.task_result_ttl, self.task_poll = timeout, result_ttl, poll
        self.max_tasks, self.task_owner = max_tasks, owner
        self._task_pool = _Pool(workers, "micromcp-task", self.thread_scope)
        self._warned_fork = False
        self._no_store_logged: set[str] = set()   # tool names, logged once each
        self._bad_wait_logged: set[str] = set()   # runner class names, logged once each
        self._purged_at = float("-inf")
        self._task_gen = None
        self._task_state()

    async def offload(self, fn, *args, aux=False):
        """Run a blocking callable off the loop, with contextvars. A full pool
        is refused up front: queueing behind abandoned threads only hides it."""
        pool = self._aux if aux else self._pool
        if pool.full:
            raise Error(INTERNAL_ERROR, "server busy", status=503)
        ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            pool, functools.partial(ctx.run, fn, *args))

    def close(self):
        """Release the worker pools, and fail the tasks still running here so
        a store that outlives this process does not keep them as `working`.
        Idempotent; the ASGI lifespan calls it."""
        self._close_tasks()
        self._pool.shutdown()
        self._aux.shutdown()
        self._task_pool.shutdown()

    # -- HTTP-level answers -----------------------------------------------
    def _origin_ok(self, headers) -> bool:
        origin = headers.get("origin")
        return origin is None or origin in self.allowed_origins

    def _host_ok(self, headers) -> bool:
        """The DNS-rebinding guard: Host is an allowed name, optionally with a
        port of ASCII digits. Anything else after a colon is not a port
        (`localhost:@evil.test` is not `localhost`), and a comma means two
        Host headers folded into one, which no check can trust."""
        if not self.allowed_hosts:
            return True
        host = headers.get("host", "").lower()
        if host in self.allowed_hosts:
            return True
        name, colon, port = host.rpartition(":")
        return (bool(colon) and name in self.allowed_hosts and port.isascii()
                and port.isdigit() and len(port) <= 5)

    def extra_headers(self, http_method, headers, status, reply_headers=()) -> list:
        """Headers every response carries: protocol version, Allow on 405,
        CORS, and Connection: close on a 413 whose body we will not read.
        `reply_headers` (an answer's own, e.g. a challenge or a legacy
        version stamp) are merged in and win on a name clash."""
        out = self._base_headers(http_method, headers, status)
        if reply_headers:
            override = {k.lower() for k, _ in reply_headers}
            out = [(k, v) for k, v in out if k.lower() not in override] + list(reply_headers)
        return out

    def _base_headers(self, http_method, headers, status) -> list[tuple[str, str]]:
        out = [("MCP-Protocol-Version", PROTOCOL)]
        if status == 405:
            out.append(("Allow", "POST, OPTIONS"))
        if status == 413:
            out.append(("Connection", "close"))
        origin = headers.get("origin")
        if origin is not None:
            out.append(("Vary", "Origin"))
        if origin and origin in self.allowed_origins:
            out += [("Access-Control-Allow-Origin", origin),
                    ("Access-Control-Expose-Headers", "MCP-Protocol-Version, WWW-Authenticate")]
            if http_method == "OPTIONS":
                out += [("Access-Control-Allow-Methods", "POST, OPTIONS"),
                        ("Access-Control-Allow-Headers", CORS_HEADERS),
                        ("Access-Control-Max-Age", "600")]
        return out

    def path_ok(self, path: str) -> bool:
        return self.path is None or _norm_path(path) == self.path

    def to_fallback(self, path: str) -> bool:
        """True when `path` belongs to the fallback app: one is set, and the
        path is neither the endpoint nor a document served beside it."""
        if self.fallback is None or self.path_ok(path):
            return False
        p = _norm_path(path)
        return p != self.card_path and not (self.resource_metadata is not None
                                            and p == self.well_known_path)

    def fallback_refusal(self, headers, hosts=1):
        """The answer instead of the fallback, or None to hand the request on.
        Only the DNS-rebinding guard applies: `allowed_hosts` protects every
        path this server answers. `hosts` is how many Host headers came, since
        a fallback that read another copy than the guard would be unguarded."""
        if not self.allowed_hosts:
            return None
        if hosts > 1:
            return _err(400, None, INVALID_REQUEST, "repeated Host header")
        if not self._host_ok(headers):
            return _err(403, None, INVALID_REQUEST, "Host not allowed")
        return None

    def well_known(self, http_method, path, headers):
        """The RFC 9728 document, when configured: GET answers it (readable
        cross-origin, as the RFC's clients fetch it from anywhere), OPTIONS is
        a bare preflight, anything else is 405. None when not ours."""
        if self.resource_metadata is None or _norm_path(path) != self.well_known_path:
            return None
        if not self._host_ok(headers):            # DNS-rebinding guard applies here too
            return _err(403, None, INVALID_REQUEST, "Host not allowed")
        # Readable from any origin: RFC 9728 clients fetch it cross-site, with
        # no credentials. These win over the endpoint's own CORS answers.
        cors = [("Access-Control-Allow-Origin", "*"),
                ("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS"),
                ("Access-Control-Allow-Headers", "Accept"),
                ("Access-Control-Max-Age", "600")]
        if http_method == "OPTIONS":
            return _Reply(204, None, cors)
        if http_method not in ("GET", "HEAD"):
            return _err(405, None, INVALID_REQUEST, "GET only",
                        headers=[("Allow", "GET, HEAD, OPTIONS"), *cors])
        # HEAD gets the same answer; the transports send the head without the
        # body. The document is only ever serialized, never handed out, so no
        # copy is needed per request.
        return _Reply(200, self.resource_metadata, cors)

    def _build_card(self, spec, path):
        """Assemble and check the Server Card once, at construction: it is a
        static public document, so a bad one should fail here, not on GET."""
        if not isinstance(spec, dict):
            raise TypeError("server_card must be a dict")
        unknown = sorted(str(k) for k in spec if k not in ("url", "name", "repository"))
        if unknown:
            raise ValueError(f"server_card: unknown key(s) {unknown} (expected url, name, "
                             f"repository; the rest comes from MCP(...))")
        name = spec.get("name")
        if not isinstance(name, str) or not 3 <= len(name) <= 200 \
                or not _CARD_NAME_RE.fullmatch(name):
            raise ValueError("server_card['name'] must be reverse-DNS 'namespace/name', "
                             "e.g. 'com.example/weather'")
        # The endpoint's public URL comes from the operator, never from Host
        # or a proxy header, for the same reason as the RFC 9728 document.
        url = spec.get("url")
        u = urlsplit(url) if isinstance(url, str) else None
        if not u or u.scheme not in ("http", "https") or not u.netloc or u.query \
                or u.fragment or any(ord(c) < 0x21 or ord(c) > 0x7E for c in url):
            raise ValueError("server_card['url'] must be this endpoint's absolute http(s) URL "
                             "without query or fragment")
        m = self.mcp
        if not m.description or len(m.description) > 100:
            raise ValueError("a Server Card needs a description of at most 100 characters: "
                             "pass MCP(..., description=...)")
        if m.title is not None and not 1 <= len(m.title) <= 100:
            raise ValueError("a Server Card's title must be 1 to 100 characters")
        if not isinstance(m.version, str) or not m.version or len(m.version) > 255 \
                or _VERSION_RANGE_RE.search(m.version):
            raise ValueError(f"a Server Card's version must be one version, not a range: "
                             f"{m.version!r}")
        card = {"$schema": SERVER_CARD_SCHEMA, **m.server_info()}
        card["name"] = name                       # the card's own reverse-DNS name
        repo = spec.get("repository")
        if repo is not None:
            if not isinstance(repo, dict) or not isinstance(repo.get("url"), str) \
                    or not isinstance(repo.get("source"), str) \
                    or any(k not in ("url", "source", "subfolder", "id") for k in repo) \
                    or any(not isinstance(repo[k], str) for k in ("subfolder", "id") if k in repo):
                raise ValueError("server_card['repository'] must be {'url': ..., 'source': "
                                 "'github', ...} with optional string subfolder and id")
            ru = urlsplit(repo["url"])
            if ru.scheme not in ("http", "https") or not ru.netloc:
                raise ValueError("server_card['repository']['url'] must be an http(s) URL")
            card["repository"] = dict(repo)
        card["remotes"] = [{"type": "streamable-http", "url": url,
                            "supportedProtocolVersions": self._supported()}]
        endpoint = _norm_path(u.path)
        if path and _norm_path(path) != endpoint:
            log.warning("server_card['url'] path %r differs from path=%r: the card is served "
                        "at %s; make sure requests for it reach this server",
                        endpoint or "/", path, endpoint + SERVER_CARD)
        self.server_card = card
        self.card_path = endpoint + SERVER_CARD
        self._card_etag = '"' + hashlib.sha256(_encode(200, card)[1]).hexdigest()[:32] + '"'

    def card(self, http_method, path, headers):
        """The Server Card, when configured: GET and HEAD answer it with an
        ETag (304 when If-None-Match names it), readable from any origin, as
        it carries public metadata only; OPTIONS is a bare preflight. It is
        answered before authentication. None when not ours."""
        if self.server_card is None or _norm_path(path) != self.card_path:
            return None
        if not self._host_ok(headers):            # DNS-rebinding guard applies here too
            return _err(403, None, INVALID_REQUEST, "Host not allowed")
        cors = [("Access-Control-Allow-Origin", "*"),
                ("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS"),
                ("Access-Control-Allow-Headers", "Content-Type, If-None-Match"),
                ("Access-Control-Expose-Headers", "ETag"),
                ("Access-Control-Max-Age", "600")]
        if http_method == "OPTIONS":
            return _Reply(204, None, cors)
        if http_method not in ("GET", "HEAD"):
            return _err(405, None, INVALID_REQUEST, "GET only",
                        headers=[("Allow", "GET, HEAD, OPTIONS"), *cors])
        cache = [("Cache-Control", "public, max-age=3600"), ("ETag", self._card_etag)]
        tags = headers.get("if-none-match", "")
        if tags.strip() == "*" or self._card_etag in (
                t.strip().removeprefix("W/") for t in tags.split(",")):
            return _Reply(304, None, [*cors, *cache])
        return _Reply(200, self.server_card,
                      [("Content-Type", SERVER_CARD_MIME), *cors, *cache])

    def document(self, http_method, path, headers):
        """The public documents served beside the endpoint (the Server Card,
        the RFC 9728 metadata), answered before any MCP processing. None when
        the path is neither."""
        reply = self.card(http_method, path, headers)
        return reply if reply is not None else self.well_known(http_method, path, headers)

    def _supported(self) -> list:
        return [PROTOCOL, *LEGACY_VERSIONS] if self.legacy else [PROTOCOL]

    @staticmethod
    def _served(ver) -> str:
        """The 2025 revision a legacy reply names: the request's, else newest."""
        return ver if ver in LEGACY_VERSIONS else LEGACY_VERSIONS[0]

    def stream_headers(self, req, headers) -> list:
        """Response headers for a request-scoped SSE stream (committed as 200
        before the handler runs); a legacy stream names the era served."""
        era = req[5] if len(req) > 5 else "modern"
        own = ([("MCP-Protocol-Version", self._served(headers.get("mcp-protocol-version")))]
               if era == "legacy" else ())
        return self.extra_headers("POST", headers, 200, own)

    def _capabilities(self, modern=True) -> dict:
        caps = {"tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
                "logging": {}}      # notifications/message on a streamed call naming a logLevel
        ext = copy.deepcopy(self.mcp.extensions)
        if self.mcp.skills:
            ext[SKILLS_EXT] = {"directoryRead": True}
        if modern and self._tasks_offered():
            # Not to a 2025-era client: its era's tasks were another protocol,
            # and this server runs every call of that era inline.
            ext[TASKS_EXT] = {}
        if ext:
            caps["extensions"] = ext
        return caps

    def reject_duplicates(self, names):
        """Early answer for repeated headers that identify the caller or route
        the request (first- and last-copy readers would disagree)."""
        dup = sorted(n for n in names if n in SINGLETON_HEADERS)
        if dup:
            code = HEADER_MISMATCH if dup[0] in ROUTING_HEADERS else INVALID_REQUEST
            return _err(400, None, code, f"{dup[0]} header appears more than once")
        return None

    def too_large(self):
        return _err(413, None, INVALID_REQUEST,
                    f"request body exceeds {self.max_body} bytes")

    # -- validation required by the spec ---------------------------------
    def _validate_http(self, headers):
        """Transport-level rungs that apply to every POST, notifications included."""
        if not self._origin_ok(headers):
            raise Error(INVALID_REQUEST, "Origin not allowed", status=403)
        if not self._host_ok(headers):
            raise Error(INVALID_REQUEST, "Host not allowed", status=403)
        ctype = headers.get("content-type")
        if ctype and ctype.split(";", 1)[0].strip().lower() != "application/json":
            raise Error(INVALID_REQUEST, "Content-Type must be application/json")
        if not _accepts(headers, "application/json"):
            raise Error(INVALID_REQUEST, "Accept must admit application/json", status=406)
        for h in ("mcp-protocol-version", "mcp-method", "authorization", "host", "origin"):
            # None of these legitimately contains a comma (bearer and basic
            # credentials never do; digest is not supported), so one means a
            # WSGI server folded two copies. Mcp-Name may (data: URIs), so it
            # is exempt; ASGI catches its duplicates on the raw pairs instead.
            if "," in headers.get(h, ""):
                code = HEADER_MISMATCH if h in ROUTING_HEADERS else INVALID_REQUEST
                raise Error(code, f"{h} header appears more than once")

    def _validate(self, headers, body):
        """Returns (method, params, era). A request that claims a revision in
        its `_meta` envelope, or names the modern one in its header, is
        "modern" and climbs the 2026-07-28 ladder; anything else is 2025-era
        traffic, "legacy", served only when the server was built with
        legacy="stateless" and otherwise refused on the modern ladder."""
        ver = headers.get("mcp-protocol-version")
        method = body.get("method")
        if not isinstance(method, str):
            raise Error(INVALID_REQUEST, "Invalid Request: method must be a string")
        params = body.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise Error(INVALID_PARAMS, "params must be an object")
        meta = params.get("_meta")
        if meta is not None and not isinstance(meta, dict):
            raise Error(INVALID_PARAMS, "params._meta must be an object")

        # A PRESENT claim key routes modern, whatever its value (a null claim
        # is a malformed modern request, not a legacy one), as the SDK does.
        claimed = meta is not None and META_VER in meta
        if self.legacy and not claimed and ver != PROTOCOL:
            era = "legacy"
            try:
                self._validate_legacy(ver, method, params, headers)
            except Error as e:
                e.headers.append(("MCP-Protocol-Version", self._served(ver)))
                raise
        else:
            self._validate_modern(ver, method, headers, meta)
            era = "modern"

        token = (meta or {}).get("progressToken")
        if token is not None and (isinstance(token, bool) or not isinstance(token, (str, int))):
            raise Error(INVALID_PARAMS, "_meta.progressToken must be a string or integer")
        info = (meta or {}).get(META_CLIENT)
        if info is not None and not isinstance(info, dict):
            raise Error(INVALID_PARAMS, f"_meta.{META_CLIENT} must be an object")
        # Present means present: a null level is malformed, not a missing one.
        if META_LOG in (meta or {}) and meta[META_LOG] not in LOG_LEVELS:
            raise Error(INVALID_PARAMS, f"_meta.{META_LOG} must be one of {', '.join(LOG_LEVELS)}")

        if method in ("tools/call", "resources/read", "prompts/get"):
            # Bind the header to the field this method actually dispatches on;
            # a decoy `name` in a resources/read body must not satisfy the check.
            field = "uri" if method == "resources/read" else "name"
            want = params.get(field)
            if want is not None:
                if not isinstance(want, str):
                    raise Error(INVALID_PARAMS, f"params.{field} must be a string")
                if len(want) > MAX_URI:
                    raise Error(INVALID_PARAMS, f"params.{field} is too long")
                # Modern requests must carry the binding; a legacy request
                # need not, but one that does must agree with its body, so a
                # gateway routing on the header cannot be shown a decoy.
                if (era == "modern" or headers.get("mcp-name")) \
                        and _decode_hdr(headers.get("mcp-name")) != want:
                    raise Error(HEADER_MISMATCH,
                                f"Mcp-Name header does not match body value {want!r}")
            args = params.get("arguments")
            if args is not None and not isinstance(args, dict):
                raise Error(INVALID_PARAMS, "params.arguments must be an object")
        if method in _TASK_METHODS and era == "modern" and self._tasks_on():
            # The same binding for the task methods: clients route them by
            # Mcp-Name to the instance holding the task. A 2025-era request
            # falls through to "unknown method"; tasks are not of its era.
            tid = params.get("taskId")
            if not isinstance(tid, str):
                raise Error(INVALID_PARAMS, "params.taskId must be a string")
            if len(tid) > MAX_URI:
                raise Error(INVALID_PARAMS, "params.taskId is too long")
            if _decode_hdr(headers.get("mcp-name")) != tid:
                raise Error(HEADER_MISMATCH, "Mcp-Name header does not match params.taskId")
            if method == "tasks/update":
                answers = params.get("inputResponses")
                if not isinstance(answers, dict) or not all(
                        isinstance(v, dict) for v in answers.values()):
                    raise Error(INVALID_PARAMS,
                                "params.inputResponses must be an object of objects")
        if (method in LIST_METHODS or method in ("skills/list", "resources/directory/read")) \
                and params.get("cursor") is not None:
            # We never issue cursors, so any cursor is one we did not issue.
            raise Error(INVALID_PARAMS, "unknown cursor")
        if method == "subscriptions/listen":
            subs = params.get("notifications")
            if subs is None:
                subs = {}
            if not isinstance(subs, dict):
                raise Error(INVALID_PARAMS, "params.notifications must be an object")
            for key in ("toolsListChanged", "promptsListChanged", "resourcesListChanged"):
                if key in subs and not isinstance(subs[key], bool):
                    raise Error(INVALID_PARAMS, f"params.notifications.{key} must be a boolean")
            uris = subs.get("resourceSubscriptions")
            if uris is not None and (not isinstance(uris, list)
                                     or not all(isinstance(u, str) for u in uris)):
                raise Error(INVALID_PARAMS,
                            "params.notifications.resourceSubscriptions must be a list of strings")
            ids = subs.get("taskIds")
            if ids is not None and (not isinstance(ids, list)
                                    or not all(isinstance(t, str) for t in ids)):
                raise Error(INVALID_PARAMS,
                            "params.notifications.taskIds must be a list of strings")
        return method, params, era

    def _validate_modern(self, ver, method, headers, meta):
        if method in HANDSHAKE_METHODS and not (meta is not None and META_VER in meta):
            # A handshake-era client on the modern ladder: it sent no modern
            # envelope. (A request that does carry the envelope is a modern
            # one asking for a method this revision does not have; it climbs
            # the ladder below and is answered 404/-32601 like any other
            # unknown method, as the transport requires.) Answer with -32022
            # and our version list rather than a header complaint: -32022 is
            # the code a dual-era client reads as "modern peer, renegotiate",
            # which turns a confusing failure into an accurate "no mutually
            # supported version" (or, with legacy serving on, tells a client
            # that mixed the eras which revisions it may retry with).
            # The envelope ladder names only the modern revisions, as the SDK
            # entry does: a client that used the envelope is a modern client,
            # and listing 2025 versions here would send it round in a loop.
            raise Error(UNSUPPORTED_VERSION,
                        f"this server implements the stateless MCP revision {PROTOCOL}"
                        + ("" if self.legacy else " only")
                        + f"; {method!r} belongs to the initialize-handshake era",
                        data={"supported": [PROTOCOL],
                              "requested": ver or (meta or {}).get(META_VER) or ""})

        # Envelope first (the SDK's rung 1), then headers, then version.
        if meta is None:
            raise Error(INVALID_PARAMS,
                        f"params._meta missing {META_VER} and {META_CAPS}")
        if not isinstance(meta.get(META_VER), str):
            # A required field is missing (or is not a version at all): the
            # request is malformed, -32602. With no body value there is
            # nothing for the header to disagree with, so this is not -32020.
            raise Error(INVALID_PARAMS, f"request _meta missing {META_VER} (a string)")
        if not ver:
            raise Error(HEADER_MISMATCH, "missing MCP-Protocol-Version header")
        if ver != meta.get(META_VER):
            raise Error(HEADER_MISMATCH,
                        f"MCP-Protocol-Version {ver!r} != body _meta {meta.get(META_VER)!r}")
        if ver != PROTOCOL:
            # -32022, not -32020: the client reads data.supported to renegotiate
            # (among modern revisions; the 2025 era is reached by dropping the
            # envelope, never by naming a 2025 version inside it).
            raise Error(UNSUPPORTED_VERSION,
                        f"unsupported protocol version {ver!r}",
                        data={"supported": [PROTOCOL], "requested": ver})
        if not isinstance(meta.get(META_CAPS), dict):
            raise Error(INVALID_PARAMS, f"request _meta missing {META_CAPS} (an object)")
        # Mcp-Method is compared verbatim (as the SDK does); only Mcp-Name
        # carries the base64 sentinel.
        if headers.get("mcp-method") != method:
            raise Error(HEADER_MISMATCH, "Mcp-Method header does not match body method")

    def _validate_legacy(self, ver, method, params, headers):
        """The 2025-era rungs: the version header, when present, must name a
        revision we serve (an absent one is tolerated, per the spec's
        backwards-compatibility note), `initialize` must be well-formed, and
        routing headers, while not required of a 2025 client, must agree with
        the body when they are sent."""
        if ver is not None and ver not in LEGACY_VERSIONS:
            raise Error(UNSUPPORTED_VERSION, f"unsupported protocol version {ver!r}",
                        data={"supported": self._supported(), "requested": ver})
        if headers.get("mcp-method") and headers["mcp-method"] != method:
            raise Error(HEADER_MISMATCH, "Mcp-Method header does not match body method")
        if method == "notifications/initialized":
            raise Error(INVALID_REQUEST, "Invalid Request: a notification must not carry an id")
        if method == "initialize":
            if not isinstance(params.get("protocolVersion"), str):
                raise Error(INVALID_PARAMS, "params.protocolVersion must be a string")
            for key in ("capabilities", "clientInfo"):
                if not isinstance(params.get(key), dict):
                    raise Error(INVALID_PARAMS, f"params.{key} must be an object")

    def _legacy_open(self, method, params):
        """`initialize` and `ping` for a 2025-era client. The handshake is
        answered from the registry every time: there is no session to open."""
        if method == "ping":
            return {}
        pv = params.get("protocolVersion")
        out = {"protocolVersion": pv if pv in LEGACY_VERSIONS else LEGACY_VERSIONS[0],
               "capabilities": self._capabilities(modern=False),
               "serverInfo": self.mcp.server_info()}
        if self.mcp.instructions:
            out["instructions"] = self.mcp.instructions
        return out

    async def _bind_call(self, params, principal, big):
        """Validate and convert a tools/call's arguments before any response
        byte is committed, so a call with bad arguments is answered as plain
        JSON even on a tool that would otherwise stream. Returns the kwargs
        the handler will receive, a `_BadArguments` when they fail (dispatch
        answers an in-band `isError`), or None when the tool is unknown or
        denied (dispatch answers those)."""
        entry = self.mcp.tools.get(params.get("name"))
        if not entry or not await _allowed(entry, principal, strict=True):
            return None
        name, kwargs = entry["name"], dict(params.get("arguments") or {})
        reserved = entry.get("_reserved", ())
        if reserved and not reserved.isdisjoint(kwargs):
            # Bound by functools.partial, `self`, or injected: an open
            # schema let a client replace a partial's keyword (registry.tool).
            return _BadArguments(f"Invalid arguments for tool {name}: "
                                 f"{_extra([k for k in kwargs if k in reserved]).text('')}")
        listed = entry["_names"]
        if listed is not None and not listed.issuperset(kwargs):
            # An `input_schema=` for a handler without **kwargs (registry.tool).
            return _BadArguments(f"Invalid arguments for tool {name}: "
                                 f"{_extra([k for k in kwargs if k not in listed]).text('')}")
        # An `input_schema=`'s `pattern`s are published, not enforced: its
        # handler validates (registry.tool).
        problem, pooled = await self._bounded(functools.partial(
            _check, kwargs, entry["inputSchema"], patterns=entry.get("_patterns", True)), big)
        if problem:
            return _BadArguments(f"Invalid arguments for tool {name}: {problem}")
        if entry.get("_runner") is not None:
            # A runner's tool gets the JSON values themselves, in both modes:
            # what crosses to its queue must be JSON, and the function must
            # see the same values whether it runs there or inline here.
            return kwargs
        try:
            # A value whose check needed the pool is converted there too: the
            # conversion calls pydantic and constructors, whose work no
            # budget here counts. So is one that may check a Union member's
            # schema, the only conversion work a budget counts: over the
            # inline budget it would run again from the start, and the
            # constructors and validators that had run would run twice.
            pooled = pooled or _converts_by_check(entry["_hints"])
            return (await self._bounded(functools.partial(
                _convert, kwargs, entry["_hints"], entry["inputSchema"]), pooled))[0]
        except Error:
            raise                                # the pool is full: 503, as for the check
        except _Refusal as exc:
            return _BadArguments(f"Invalid arguments for tool {name}: {exc}")
        except Exception:
            # Constructor/validator text can carry server-side detail; keep it here.
            log.info("argument conversion for tool %r failed", name, exc_info=True)
            return _BadArguments(f"Invalid arguments for tool {name}")

    async def _bounded(self, work, big, queue=None):
        """`work(inline=...)`, a check or a conversion of a request's value,
        and whether it ran on the pool: on the event loop with the small
        INLINE_WORK budget, and if it goes over that, again from the start
        on the worker pool with the full budget, where a large body (`big`)
        goes at once. So `work` must be safe to run twice: a conversion
        that may go over goes to the pool at once (_bind_call). The pool
        refuses when full (503), or with `queue` (a pool) waits for a
        thread."""
        if not big:
            try:
                return work(inline=True), False
            except _Overflow:
                pass
        if queue is not None:
            return await self._queue_on(queue, work), True
        return await self.offload(work), True

    # -- dispatch ---------------------------------------------------------
    async def _queue_on(self, pool, fn, *args):
        """Run a blocking callable on `pool`, waiting for a thread rather than
        refusing: for work already accepted (a running task, a store write it
        depends on), where a 503 has no client left to receive it."""
        ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            pool, functools.partial(ctx.run, fn, *args))

    async def _invoke(self, entry, kwargs=None, pool=None):
        """Call a handler. Sync handlers run on the request pool, which
        refuses when full; or on `pool`, the task pool, which queues."""
        fn, kwargs = entry["_fn"], kwargs or {}
        off = self.offload if pool is None else functools.partial(self._queue_on, pool)
        if _is_async(fn):
            out = fn(**kwargs)
        else:
            try:
                out = await off(functools.partial(fn, **kwargs))
            except asyncio.CancelledError:
                # Threads cannot be interrupted: the call keeps running
                # until it returns. Make that visible. For a task this is
                # routine (tasks/cancel, or the timeout), and a handler that
                # polls ctx.cancelled is already stopping: not a warning.
                (log.warning if pool is None else log.info)(
                    "sync handler %r abandoned on cancellation; its thread "
                    "runs until it returns (poll ctx.cancelled to stop early)",
                    entry.get("name"))
                raise
        if inspect.isawaitable(out):
            out = await out
        _not_generator(out)
        return out

    async def _tool_result(self, entry, kwargs, pool=None) -> dict:
        """Run a tool and turn what it returns into a CallToolResult; an
        ordinary exception becomes an in-band `isError`, and an `Error`
        propagates. Inline calls and in-process tasks both end here."""
        try:
            value = await self._invoke(entry, kwargs, pool)
        except Error:
            raise                      # transport-level answers (503 busy) keep their status
        except CannotAsk as exc:
            # Inline (no task pool) and with a capability to name: -32021.
            # In a task, or of the 2025 era, it is the handler's failure.
            if pool is None and exc.required:
                raise _needs_capability(exc) from None
            return _error_result(str(exc))
        except Exception as exc:
            return _error_result(str(exc))
        # The handler has run: an output check over the inline budget waits
        # for a worker thread rather than answering 503 for work done. Only
        # the check is retried there: the content is built once, so a
        # model's serializers run once (found by review after 0.6.0: they
        # ran again, and the second serialization was the one sent).
        result = self._content(value)
        return (await self._bounded(functools.partial(self._checked, entry, result), False,
                                    queue=pool or self._pool))[0]

    def _shape(self, entry, value) -> dict:
        """What a tool returned, as a CallToolResult: content conversion and
        the `outputSchema` check. The one tail shared by inline calls,
        in-process tasks, and `tool_result` (task runners), so no two of them
        can ever answer the same value differently."""
        return self._checked(entry, self._content(value))

    @staticmethod
    def _content(value) -> dict:
        try:
            return _as_content(value)
        except Error:
            raise
        except Exception as exc:
            return _error_result(str(exc))

    @staticmethod
    def _checked(entry, result, *, inline=False) -> dict:
        """`result` itself, or an `isError` result when it breaks the tool's
        `outputSchema`. Reads `result` and changes nothing, so it is safe to
        run again (`_bounded`)."""
        if "outputSchema" in entry and not result.get("isError"):
            # An error result is the handler saying what went wrong, not a
            # value of the declared shape: the schema does not apply to it.
            sc = result.get("structuredContent")
            problem = ("no structuredContent returned" if sc is None
                       else _check(sc, entry["outputSchema"], inline=inline))
            if problem:
                return _error_result(f"tool {entry['name']!r} result does not match "
                                     f"its outputSchema: {problem}")
        return result

    def tool_result(self, tool: str, value) -> dict:
        """The result an inline call of `tool` would answer had it returned
        `value`: content conversion, the `outputSchema` check (a mismatch is
        an `isError` result), and the envelope, exactly as an in-process task
        stores it. For TaskRunners, which report results computed elsewhere.
        Synchronous and safe on any thread. Raises LookupError when no tool of
        that name is registered."""
        entry = self.mcp.tools.get(tool)
        if entry is None:
            raise LookupError(f"no tool named {tool!r} is registered")
        return self._complete(self._shape(entry, value))

    def tool_error(self, text: str) -> dict:
        """An `isError` result carrying `text`, enveloped as `tool_result`'s
        are: a tool-level failure the model reads. Say nothing in `text` that
        the caller must not see; a traceback never belongs here."""
        if not isinstance(text, str):
            raise TypeError("tool_error text must be a string")
        return self._complete(_error_result(text))

    async def _dispatch(self, method, params, principal, emit=None, stop=None, bound=None,
                        era="modern", answers=None):
        """Async so handlers may be `async def`. Sync handlers run on the pool.
        `answers` are the ones a retry brought (see `_carried`)."""
        m = self.mcp
        run = self._invoke

        def asker():
            """What carries this call's questions: MRTR rounds."""
            if era != "modern":
                return _NoAsk("a 2025-era request cannot be asked a question: that era asked "
                              "over a session this server does not keep")
            caps = (params.get("_meta") or {}).get(META_CAPS)
            return _InlineAsk(caps if isinstance(caps, dict) else {},
                              self._ask_tokens is not None, answers or {})

        async def public(entries):
            out = []
            for e in list(entries):
                if not await _allowed(e, principal):
                    continue
                item = {k: v for k, v in e.items() if not k.startswith("_")}
                if e.get("_meta_out"):
                    item["_meta"] = copy.deepcopy(e["_meta_out"])
                out.append(item)
            return out

        def inject(entry, kwargs, ctx=None, ask=None):
            if entry["_principal"]:
                kwargs[entry["_principal"]] = principal
            if entry["_context"]:
                meta = params.get("_meta") or {}
                # 2026-07-28 sends log messages only to a request that names a
                # level; a 2025-era request has no such field and gets them all.
                level = meta.get(META_LOG) or (None if era == "modern" else LOG_LEVELS[0])
                kwargs[entry["_context"]] = ctx or Context(emit, meta.get("progressToken"), stop,
                                                           meta, log_level=level, asker=ask)

        if method == "server/discover":
            # Era negotiation. A modern client probes this FIRST; answering it
            # is what stops the client falling back to the legacy handshake.
            # Only what an enveloped request may name: a client picks from
            # this list, and a 2025 version inside the envelope is refused
            # (that era is reached by dropping the envelope, not by naming it).
            out = {"supportedVersions": [PROTOCOL],
                   "capabilities": self._capabilities()}
            if m.instructions:
                out["instructions"] = m.instructions
            return out
        if method == "tools/list":
            return {"tools": await public(m.tools.values())}
        if method == "resources/list":
            # A skill's SKILL.md is listed with its frontmatter's name and
            # description; its other files are readable but not listed.
            listed = await public(m.resources.values()) + [
                {"uri": uri, "name": rec["name"],
                 "description": rec["entry"]["frontmatter"]["description"],
                 "mimeType": m.skill_files[uri]["mime"]}
                for uri, rec in list(m.skills.items()) if await _allowed(rec, principal)]
            return {"resources": listed}
        if method == "resources/templates/list":
            return {"resourceTemplates": await public(m.templates.values())}
        if method == "prompts/list":
            return {"prompts": await public(m.prompts.values())}

        if method == "tools/call":
            name = params.get("name")
            entry = m.tools.get(name)
            # An unknown name is a bad parameter (-32602), not an unknown
            # method: 404/-32601 is reserved for methods the server does not
            # implement. A hidden tool answers exactly like a missing one, as
            # for resources and prompts: no existence oracle.
            if not entry or not await _allowed(entry, principal, strict=True):
                raise Error(INVALID_PARAMS, f"Unknown tool: {name}")
            kwargs = bound if bound is not None else await self._bind_call(params, principal, False)
            if isinstance(kwargs, _BadArguments):
                return kwargs.result()
            # Everything above answers at once, so a bad call never becomes a
            # task. A 2025-era call always runs inline: that era cannot
            # declare the extension, and its own tasks were another protocol.
            mode = entry.get("_task") if era == "modern" else False
            if mode and entry.get("_runner") is None and self._tasks_given is None:
                # Registered after the server was built, with no store (the
                # constructor refuses the rest): no task can be made for it.
                if mode == "required" and _declares_tasks(params):
                    # Every such 500 is logged, as any server fault is.
                    log.error("tool %r has task=\"required\" but this server was built "
                              "without tasks=, so it cannot make the task: answered 500. "
                              "Pass tasks= (such as MemoryTaskStore()) to the server", name)
                    raise Error(INTERNAL_ERROR, "Internal error", 500)
                self._no_store(name)
                if mode is True:
                    mode = False         # inline, for every client
            if mode:
                if _declares_tasks(params):
                    if entry.get("_runner") is None:
                        return await self._start_task(entry, kwargs, params, principal, inject)
                    handle = await self._start_runner(entry, kwargs, principal)
                    if handle is not None:
                        return handle
                    # The runner made no task of it: inline, as for a client
                    # without the extension.
                elif mode == "required":
                    raise _needs_tasks()
            if entry.get("_task") and entry.get("_runner") is not None \
                    and (era != "modern" or not _declares_tasks(params)):
                # A client that cannot take a task, for a runner's tool: with
                # the runner's `wait`, the job still goes to its queue and
                # this request waits for it (docs/design/django.md 10.3).
                wait = self._runner_wait_of(entry["_runner"])
                if wait is not None:
                    waited = await self._wait_runner(entry, kwargs, principal, wait)
                    if waited is not None:
                        return waited
            ask = asker()
            inject(entry, kwargs, ask=ask)
            try:
                return await self._tool_result(entry, kwargs)
            except _AskStop as halt:
                return await self._input_required(halt, ask, method, params, principal,
                                                  f"tool {name!r}")

        if method == "resources/read":
            uri = params.get("uri") or ""
            # The first thing at this URI the caller may use answers it: a
            # skill file, the exact resource, then templates by longest literal
            # prefix. One the caller may not use is passed over as if it were
            # not registered, so a hidden entry neither shadows a visible
            # template nor tells the caller, by doing so, that it exists.
            held = m.skill_files.get(uri)
            # A file of a nested skill belongs to its enclosing skill too, so
            # it is readable when any skill that holds it is.
            owners = [m.skills[s] for s in held["skills"]] if held is not None else []
            if owners and any([await _allowed(o, principal) for o in owners]):
                return {"contents": [read_contents(uri, held["data"], held["mime"])]}
            entry = raw = None
            for candidate, captures in m._matches(uri):
                if await _allowed(candidate, principal):
                    entry, raw = candidate, captures
                    break
            if entry is None:
                # Nothing here the caller may use. The most specific entry's
                # guards still choose the answer (a 401 that starts a sign-in);
                # otherwise it is not found, exactly as for an unserved URI.
                first = owners[0] if owners else m._match(uri)[0]
                if first is not None:
                    await _allowed(first, principal, strict=True)
                raise _ResourceNotFound(uri)
            kwargs = m.coerce_params(entry, uri, raw)   # after the guard: -32602 reveals it
            ask = asker()
            inject(entry, kwargs, ask=ask)
            try:
                value = await run(entry, kwargs)
            except _AskStop as halt:
                return await self._input_required(halt, ask, method, params, principal,
                                                  f"resource {uri!r}")
            except Error:
                raise
            except CannotAsk as exc:
                if exc.required:
                    raise _needs_capability(exc) from None
                log.info("resource handler for %r could not ask: %s", uri, exc)
                raise Error(INTERNAL_ERROR, "resource handler failed", 500) from None
            except Exception:
                log.exception("resource handler for %r failed", uri)
                raise Error(INTERNAL_ERROR, "resource handler failed", 500) from None
            item = {"uri": uri, "mimeType": entry["mimeType"]}
            if isinstance(value, (bytes, bytearray)):
                item["blob"] = base64.b64encode(value).decode()
            else:
                item["text"] = value if isinstance(value, str) else str(value)
            if entry.get("_meta_out"):
                item["_meta"] = copy.deepcopy(entry["_meta_out"])
            return {"contents": [item]}

        if method == "prompts/get":
            name = params.get("name")
            entry = m.prompts.get(name)
            if not entry or not await _allowed(entry, principal, strict=True):
                raise Error(INVALID_PARAMS, f"Unknown prompt: {name}")
            args = dict(params.get("arguments") or {})
            declared = {a["name"] for a in entry["arguments"]}
            extra = sorted(set(args) - declared)
            if extra:
                raise Error(INVALID_PARAMS, f"prompt {name!r}: unexpected {extra!r}")
            for k, v in list(args.items()):
                if not isinstance(v, str):
                    raise Error(INVALID_PARAMS, f"prompt {name!r}: argument {k!r} must be a string")
                try:
                    args[k] = _coerce(v, entry["_hints"].get(k))
                except ValueError as exc:
                    raise Error(INVALID_PARAMS,
                                f"prompt {name!r}: argument {k!r}: {exc}") from None
            ask = asker()
            inject(entry, args, ask=ask)
            try:
                inspect.signature(entry["_fn"]).bind(**args)
            except TypeError as exc:
                raise Error(INVALID_PARAMS,
                            f"invalid arguments for prompt {name!r}: {exc}") from None
            try:
                out = await run(entry, args)
            except _AskStop as halt:
                return await self._input_required(halt, ask, method, params, principal,
                                                  f"prompt {name!r}")
            except Error:
                raise
            except CannotAsk as exc:
                if exc.required:
                    raise _needs_capability(exc) from None
                log.info("prompt handler for %r could not ask: %s", name, exc)
                raise Error(INTERNAL_ERROR, "prompt handler failed", 500) from None
            except Exception:
                log.exception("prompt handler for %r failed", name)
                raise Error(INTERNAL_ERROR, "prompt handler failed", 500) from None
            if isinstance(out, dict) and "role" in out and "content" in out:
                out = [out]
            msgs = out if isinstance(out, list) else [
                {"role": "user", "content": {"type": "text", "text": str(out)}}]
            # A handler's messages are checked as a tool's content is: a shape
            # the schema does not allow is the handler's bug, answered as a
            # server error, never sent for the client to choke on.
            for i, msg in enumerate(msgs):
                problem = (f"messages[{i}] must be a dict with role and content"
                           if not isinstance(msg, dict)
                           else f"messages[{i}].role must be 'user' or 'assistant'"
                           if msg.get("role") not in ("user", "assistant")
                           else _block_problem(msg.get("content"), f"messages[{i}].content"))
                if problem:
                    log.error("prompt %r returned a bad message: %s", name, problem)
                    raise Error(INTERNAL_ERROR, "prompt handler failed", 500)
            return {"messages": msgs}

        if m.skills and method in ("skills/list", "skills/get", "resources/directory/read"):
            return await self._skills(method, params, principal)
        if method in _TASK_METHODS and self._tasks_on():
            return await self._task_method(method, params, principal)

        raise Error(METHOD_NOT_FOUND, f"unknown method {method!r}", 404)

    async def _skills(self, method, params, principal):
        """`skills/list`, `skills/get`, and `resources/directory/read`, the
        methods of the Skills extension; answered only while a skill is
        registered. A skill the caller may not use is not served at all."""
        m = self.mcp
        if method == "skills/list":
            return {"skills": [copy.deepcopy(rec["entry"]) for rec in list(m.skills.values())
                               if await _allowed(rec, principal)]}
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise Error(INVALID_PARAMS, "params.uri must be a string")
        if method == "skills/get":
            rec = m.skills.get(uri)
            if rec is None or not await _allowed(rec, principal, strict=True):
                raise Error(INVALID_PARAMS, f"No skill is served at {uri}", data={"uri": uri})
            return {"skill": copy.deepcopy(rec["entry"])}
        # resources/directory/read: every directory level of the skill URIs
        # the caller may see, from the authority down, is a directory resource.
        children: dict[str, dict] = {}
        visible = {s for s, rec in list(m.skills.items()) if await _allowed(rec, principal)}
        for fu, held in list(m.skill_files.items()):
            if not visible.intersection(held["skills"]):
                continue
            parts = fu[len("skill://"):].split("/")
            for depth in range(1, len(parts)):
                parent = "skill://" + "/".join(parts[:depth])
                child = "skill://" + "/".join(parts[:depth + 1])
                mime = DIRECTORY_MIME if depth + 1 < len(parts) else held["mime"]
                children.setdefault(parent, {})[child] = {"uri": child, "name": parts[depth],
                                                          "mimeType": mime}
        if uri not in children:
            raise Error(INVALID_PARAMS, f"{uri} is not a directory resource", data={"uri": uri})
        return {"resources": [children[uri][k] for k in sorted(children[uri])]}

    # -- tasks (experimental: io.modelcontextprotocol/tasks) ---------------
    def _tasks_offered(self) -> bool:
        """Whether discovery lists the extension: only when a task can really
        be made, by a runner, or here with a store and an in-process task tool.
        A task tool registered late with no store makes none, so a client
        must not be told to expect one."""
        if self._runners():
            return True
        return self._tasks_given is not None and any(
            e.get("_task") and e.get("_runner") is None for e in list(self.mcp.tools.values()))

    def _tasks_on(self) -> bool:
        """Whether `tasks/*` are served: a store was given, or a tool has a
        runner. Neither means no task can exist here to be asked about."""
        return self._tasks_given is not None or bool(self._runners())

    def _no_store(self, name):
        """Log, once per tool, that a task tool registered after the server
        was built has no store to keep its tasks: an operator error the
        constructor could not see. Once, not per call, so a busy tool does not
        flood the log; `_dispatch` runs on one loop, so no lock is needed."""
        if name not in self._no_store_logged:
            self._no_store_logged.add(name)
            log.error("tool %r has task= but no runner=, and this server was built without "
                      "tasks=, so it cannot make tasks for it: task=True runs inline and "
                      "task=\"required\" fails with 500. Pass tasks= (such as "
                      "MemoryTaskStore()) to the server", name)

    def _runners(self) -> list:
        """Each distinct runner named by a tool, in registration order."""
        out = []
        for e in list(self.mcp.tools.values()):
            r = e.get("_runner")
            if r is not None and e.get("_task") and not any(r is o for o in out):
                out.append(r)
        return out

    async def _runner_call(self, fn, *args, queue=False):
        """Call a runner method on the request pool. A full pool is the usual
        503 `Error` (with `queue`, the call waits for a thread instead);
        anything the runner itself raises comes out as `_RunnerFailed`,
        chained, so the two cannot be confused: a runner's own `Error` must
        not choose the answer."""
        def call():
            try:
                return fn(*args)
            except Exception as exc:
                raise _RunnerFailed() from exc
        return await (self._queue_on(self._pool, call) if queue else self.offload(call))

    async def _runner_get(self, runner, tid, now, queue=False):
        """`runner.get`, read defensively. A runner that raises, or answers
        with anything but a live record for this very ID, is logged and read
        as "not mine": one broken runner must not hide every other runner's
        tasks and the store's, and answering anything but "Task not found"
        would let a caller tell IDs apart by how a runner fails on them."""
        try:
            rec = await self._runner_call(runner.get, self, tid, now, queue=queue)
        except _RunnerFailed:
            log.exception("task runner %s raised in get; read as not its task",
                          type(runner).__name__)
            return None
        if rec is None:
            return None
        if not isinstance(rec, TaskRecord) or rec.task_id != tid:
            log.error("task runner %s returned %s from get, not the record for the ID "
                      "asked; read as not its task", type(runner).__name__, type(rec).__name__)
            return None
        return rec if rec.expires > now else None

    async def _start_runner(self, entry, kwargs, principal):
        """Hand a tools/call to its tool's runner: the owner is derived as for
        an in-process task, then `runner.start` runs on the request pool.
        Returns the task handle, or None when the runner made no task (the
        caller then runs the tool inline). `max_tasks` is not consumed: the
        work does not run here."""
        name, runner = entry["name"], entry["_runner"]
        owner = await self._creator(name, principal)
        args = dict(kwargs)
        if entry["_principal"]:
            args[entry["_principal"]] = principal      # passed as is
        now = time.time()
        try:
            rec = await self._runner_call(runner.start, self, name, args, owner, now)
        except _RunnerFailed:
            log.exception("task runner %s failed to start a task for tool %r",
                          type(runner).__name__, name)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None
        if rec is None:
            return None
        problem = _runner_record_problem(rec, owner)
        if problem:
            log.error("task runner %s returned a bad record for tool %r: %s",
                      type(runner).__name__, name, problem)
            raise Error(INTERNAL_ERROR, "Internal error", 500)
        log.debug("task %s handed to runner %s for tool %r", rec.task_id,
                  type(runner).__name__, name)
        return self._task_wire(rec, "task")

    def _runner_wait_of(self, runner):
        """The runner's `wait`, or None: a runner without the attribute, or
        with a value that is not a finite number above 0, does not wait. The
        latter is logged once per runner class, since it is a mistake (a
        method named `wait`, say), but not one worth failing calls over."""
        wait = getattr(runner, "wait", None)
        try:
            return _runner_wait(wait)
        except (TypeError, ValueError):
            kind = type(runner).__name__
            if kind not in self._bad_wait_logged:
                self._bad_wait_logged.add(kind)
                log.warning("task runner %s has a wait attribute that is not None or a finite "
                            "number of seconds above 0; its tools run inline for clients that "
                            "cannot take a task", kind)
            return None

    async def _wait_runner(self, entry, kwargs, principal, wait):
        """Run a call from a client that cannot take a task through the tool's
        runner and wait for the result (section 10.3 of docs/design/django.md).
        The task is bound to no owner, since its ID never leaves the server,
        and `max_tasks` is not consumed. Returns the CallToolResult an inline
        call would have answered, or None when `start` made no task (the
        caller then runs the tool inline). `get` is polled with no thread held
        between polls: first after 50 ms, then at intervals growing by half,
        to at most a second. A task that is still running when `wait` runs
        out is left running."""
        name, runner = entry["name"], entry["_runner"]
        args = dict(kwargs)
        if entry["_principal"]:
            args[entry["_principal"]] = principal      # passed as is
        try:
            rec = await self._runner_call(runner.start, self, name, args, None, time.time())
        except _RunnerFailed:
            log.exception("task runner %s failed to start a task for tool %r",
                          type(runner).__name__, name)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None
        if rec is None:
            return None
        problem = _runner_record_problem(rec, None)
        if problem:
            log.error("task runner %s returned a bad record for tool %r: %s",
                      type(runner).__name__, name, problem)
            raise Error(INTERNAL_ERROR, "Internal error", 500)
        tid = rec.task_id
        # Its shortest form: 3, 0.5 (never 3.0, nor :g's 1e+06).
        shown = str(int(wait)) if wait.is_integer() else repr(wait)
        deadline = time.monotonic() + wait
        delay = 0.05
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return _error_result(f"{name} is still running after {shown} seconds; it was "
                                     f"not stopped, and this client cannot collect its "
                                     f"result later")
            await asyncio.sleep(min(delay, left))
            delay = min(delay * 1.5, 1.0)
            # Queued, not refused, when the pool is full: the job is already
            # in the queue, and a 503 now would lose its result.
            rec = await self._runner_get(runner, tid, time.time(), queue=True)
            if rec is None:
                # Never the task ID in a log line: it is a credential.
                log.error("task runner %s lost the job of a waited call of tool %r: get "
                          "found no task", type(runner).__name__, name)
                return _error_result(f"{name} failed")
            if rec.status == "completed":
                if not isinstance(rec.result, dict):
                    log.error("task runner %s reported a completed task of tool %r with no "
                              "result", type(runner).__name__, name)
                    return _error_result(f"{name} failed")
                return _inline_result(rec.result)
            if rec.status == "cancelled":
                return _error_result(f"{name} was cancelled")
            if rec.status == "failed":
                # A runner's own failure record; its JSON-RPC error is not
                # the caller's to read here (QueueRunner never makes one).
                log.error("task runner %s reported a waited call of tool %r as failed",
                          type(runner).__name__, name)
                return _error_result(f"{name} failed")
            # working or input_required ("status unavailable" included): on.

    def _task_state(self):
        """Reset the bookkeeping of running tasks in a forked child: the
        parent's runs (and their loop thread) did not come along, and a lock
        held across fork() would never be released."""
        if self._task_gen != _Fork.gen:
            self._task_lock = threading.Lock()
            self._runs: dict[str, _TaskRun] = {}
            self._active = 0             # running tasks, plus those being created
            self._task_gen = _Fork.gen

    def _task_store(self):
        """The store given as `tasks=`; called only when there is one."""
        self._task_state()
        store = self._tasks_given
        if _Fork.gen and isinstance(store, MemoryTaskStore) and not self._warned_fork:
            self._warned_fork = True
            log.warning("tasks are kept in this worker's memory, and this is a forked worker: "
                        "a tasks/get that reaches another worker answers 'Task not found'. "
                        "Run one worker, or route tasks/* by Mcp-Name to the worker that "
                        "created the task")
        return store

    async def _sc(self, store, name, *args, wait=False, **kw):
        """Call the store. A store that never blocks is called directly; a
        blocking one runs on the aux pool, refused when full on a request
        path, queued (`wait`) when a running task depends on the write."""
        fn = functools.partial(getattr(store, name), *args, **kw)
        if not store.blocking:
            return fn()
        return await (self._queue_on(self._aux, fn) if wait else self.offload(fn, aux=True))

    async def _purge(self, store, now, force=False):
        """Delete expired tasks: on every creation, and at most every
        `_PURGE_EVERY` seconds otherwise. Never on the read path itself:
        deleting there races writers, and reads hide expired records anyway."""
        if not force and now - self._purged_at < _PURGE_EVERY:
            return
        self._purged_at = now
        try:
            await self._sc(store, "purge", now)
        except Error:
            pass                         # aux pool full: the next request purges
        except Exception:
            log.exception("task store purge failed")

    async def _owner_of(self, principal):
        """The owner key for `principal`, or None when there is none. Raises
        LookupError when a principal is present and no key can be derived:
        guessing would lock everyone out or let everyone in."""
        if principal is None:
            return None
        if self.task_owner is not None:
            key = self.task_owner(principal)
            if inspect.isawaitable(key):
                key = await key
        else:
            key, sub = None, principal.get("sub") if isinstance(principal, Mapping) else None
            if isinstance(sub, str) and sub:
                claims = principal.get("claims")
                iss = claims.get("iss") if isinstance(claims, Mapping) else None
                # One JSON pair, so no (iss, sub) can spell another one's key.
                key = json.dumps([iss if isinstance(iss, str) else None, sub])
        if not isinstance(key, str) or not key:
            raise LookupError("no task owner key")
        return key

    async def _owns(self, rec, principal) -> bool:
        if rec.owner is None:
            return True                  # created without a principal: the ID is the credential
        try:
            return await self._owner_of(principal) == rec.owner
        except Exception:
            return False

    def _task_wire(self, rec, result_type, detailed=False) -> _TaskShape:
        """A record as the wire's Task: `ttlMs` counts from `createdAt` to the
        record's expiry, so it grows once the task finishes (see 5.7 of the
        design). `detailed` inlines a finished task's result or error."""
        out = _TaskShape(resultType=result_type, taskId=rec.task_id, status=rec.status,
                         createdAt=_iso(rec.created), lastUpdatedAt=_iso(rec.updated),
                         ttlMs=max(0, round((rec.expires - rec.created) * 1000)),
                         pollIntervalMs=max(1, round(self.task_poll * 1000)))
        if rec.message is not None:
            out["statusMessage"] = rec.message
        if detailed and rec.status == "completed" and rec.result is not None:
            out["result"] = rec.result
        if detailed and rec.status == "failed" and rec.error is not None:
            out["error"] = rec.error
        if rec.status == "input_required":
            # Required of every input_required Task, poll or notification.
            out["inputRequests"] = rec.input_requests or {}
        return out

    async def _creator(self, name, principal):
        """The owner key a new task of tool `name` is bound to (see
        `_owner_of`); a principal with no derivable key is a logged 500."""
        try:
            return await self._owner_of(principal)
        except LookupError:
            log.error("tool %r: cannot bind a task to this principal: it has no 'sub', or "
                      "task_owner returned no key. Pass task_owner= to the server to say "
                      "which key identifies a caller", name)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None
        except Exception:
            log.exception("tool %r: task_owner raised", name)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None

    async def _start_task(self, entry, kwargs, params, principal, inject):
        """Answer a tools/call with a task: reserve a slot (503 when
        `max_tasks` are running), write the record and wait for the write, so
        `tasks/get` finds the handle the client is about to receive, then
        schedule the handler on this loop and return the handle. Under WSGI
        this loop is the process-wide background loop, so the run outlives
        the request and its `timeout=`."""
        name = entry["name"]
        owner = await self._creator(name, principal)
        store = self._task_store()
        with self._task_lock:
            if self._active >= self.max_tasks:
                raise Error(INTERNAL_ERROR, "server busy", status=503)
            self._active += 1
        try:
            now = time.time()
            await self._purge(store, now, force=True)
            rec = TaskRecord(task_id=secrets.token_urlsafe(32), owner=owner, tool=name,
                             status="working", created=now, updated=now,
                             deadline=now + self.task_timeout,
                             expires=now + self.task_timeout + self.task_result_ttl,
                             heartbeat=now)
            await self._sc(store, "create", rec)
            loop = asyncio.get_running_loop()
            meta = params.get("_meta") or {}
            run = _TaskRun(self, store, rec.task_id, name, loop, meta.get(META_CAPS))
            inject(entry, kwargs, Context(None, None, run.stop, meta, task_id=rec.task_id,
                                          status=run.status, asker=run))
            with self._task_lock:
                self._runs[rec.task_id] = run
            # The arguments live only in this coroutine, never in the store.
            run.handle = loop.create_task(self._run_task(run, entry, kwargs, rec.deadline))
            run.handle.add_done_callback(lambda _t: self._task_over(run))
        except BaseException:
            with self._task_lock:
                self._active -= 1
            raise
        # One step of the loop, so the handler has started before anyone has
        # the task's id: a tasks/cancel then reaches it, and the body records
        # "cancelled". A task cancelled before its first step never runs its
        # body, so nothing would record its end (found by review after 0.6.0;
        # close() records its own, and _task_over frees the slot).
        await asyncio.sleep(0)
        log.debug("task %s started for tool %r", rec.task_id, name)
        return self._task_wire(rec, "task")

    async def _run_task(self, run, entry, kwargs, deadline):
        """Run one task to its end and record how it ended (design table 5.3):
        a result (an ordinary exception included, as `isError`) completes it;
        an `Error` fails it with that JSON-RPC error; cancellation cancels it;
        running past `task_timeout` fails it with -32603."""
        name = entry["name"]
        fields = {}
        try:
            async with asyncio.timeout(max(0.0, deadline - time.time())):
                result = await self._tool_result(entry, kwargs, self._task_pool)
        except TimeoutError:
            status, fields["error"] = "failed", _rpc_error(INTERNAL_ERROR, "task timed out")
        except asyncio.CancelledError:
            status, fields["message"] = "cancelled", "Cancelled"
        except _AskStop:
            # A sync handler woken from ask_sync by a cancel that reached
            # its thread before the loop: the same end, by another route.
            status, fields["message"] = "cancelled", "Cancelled"
        except Error as e:
            status, fields["error"] = "failed", _rpc_error(e.code, e.message, e.data)
        except Exception:
            log.exception("task for tool %r failed", name)
            status, fields["error"] = "failed", _rpc_error(INTERNAL_ERROR, "Internal error")
        else:
            # Stored as the inline call would have answered: what tasks/get
            # inlines is "exactly what the underlying request would have
            # returned". Its size counts against max_body.
            result = self._complete(result)
            try:
                size = len(_wire(result))
            except (TypeError, ValueError):
                log.exception("task result of tool %r is not JSON", name)
                size = None
            if size is None or size > self.max_body:
                if size is not None:
                    log.warning("tool %r returned %d bytes for a task; the cap is "
                                "max_body=%d", name, size, self.max_body)
                status, fields["error"] = "failed", _rpc_error(
                    INTERNAL_ERROR, "task result is too large" if size else "Internal error")
            else:
                status, fields["result"] = "completed", result
        run.halt()                       # an abandoned sync handler sees ctx.cancelled
        pending = run.end()
        if "error" in fields:
            fields["message"] = fields["error"]["message"]
        elif pending is not None and status == "completed":
            fields["message"] = pending
        # The slot is given back before the end is recorded, not after:
        # the handler is done, and a client that reads "completed" and
        # starts its next task at once must not be refused as busy for a
        # task it has just been told is over.
        self._free(run)
        # Kept: a tasks/cancel that arrives now ends this wait, not the write,
        # and the run stays where close() finds it until the write is done.
        run.ending = run.keep(self._record_end(run, status, fields))
        run.ending.add_done_callback(lambda _t: self._task_over(run))
        await asyncio.shield(run.ending)

    async def _record_end(self, run, status, fields):
        now = time.time()
        try:
            await self._sc(run.store, "transition", run.task_id, now, expect=_TASK_RUNNING,
                           status=status, expires=now + self.task_result_ttl, wait=True,
                           **fields)
        except Exception:
            log.exception("could not record the end of a task for tool %r", run.tool)
        log.debug("task %s ended %s", run.task_id, status)

    def _free(self, run):
        """Give back the run's max_tasks slot, once."""
        with self._task_lock:
            if run.held:
                run.held = False
                self._active -= 1

    def _task_over(self, run):
        """The one cleanup of a task's run, however its asyncio task ended:
        its body done, cancelled, or cancelled before its first step (by
        close(), say), when the body never ran and kept its slot for good
        (found by review after 0.6.0). Recording the end is the body's (or
        close()'s) part; this frees what the run holds. A run whose end is
        still being written stays in `_runs` until it is (the write's own
        callback comes back here), so a close() meanwhile finds it and fails
        it: found by review after 0.6.0, a close() that missed it left the
        record "working" when the loop's shutdown cancelled the write.
        Idempotent."""
        run.halt()
        run.end()
        self._free(run)
        if run.ending is not None and not run.ending.done():
            return
        with self._task_lock:
            if self._runs.get(run.task_id) is run:
                del self._runs[run.task_id]

    async def _task_method(self, method, params, principal):
        """`tasks/get`, `tasks/cancel`, and `tasks/update`. An unknown, expired,
        or someone else's task is "Task not found", alike in all three cases,
        as hidden tools are. Tool guards are not re-run here; the owner check
        is the authorization. Each task runner is asked first, then the
        in-process store."""
        if not _declares_tasks(params):
            raise _needs_tasks()
        tid, now = params["taskId"], time.time()
        for runner in self._runners():
            rec = await self._runner_get(runner, tid, now)
            if rec is None:
                continue
            # Claimed: this runner's answer is final, found or not, so a
            # foreign owner reads exactly like an ID nobody issued.
            if not await self._owns(rec, principal):
                raise Error(INVALID_PARAMS, "Task not found")
            if method == "tasks/get":
                return self._task_wire(rec, "complete", detailed=True)
            if method == "tasks/cancel" and rec.status in _TASK_RUNNING:
                try:
                    await self._runner_call(runner.cancel, self, rec, now)
                except _RunnerFailed:
                    log.exception("task runner %s failed to cancel a task of tool %r",
                                  type(runner).__name__, rec.tool)
            return {}                    # acknowledged, as for an in-process task
        if self._tasks_given is None:
            # Runners only, and none claimed it: no task is kept here.
            raise Error(INVALID_PARAMS, "Task not found")
        store = self._task_store()
        await self._purge(store, now)
        rec = await self._sc(store, "get", tid, now)
        if rec is None or not await self._owns(rec, principal):
            raise Error(INVALID_PARAMS, "Task not found")
        if method == "tasks/get":
            return self._task_wire(rec, "complete", detailed=True)
        if method == "tasks/cancel" and await self._sc(store, "request_cancel", rec.task_id, now):
            self._cancel_run(rec.task_id)
        if method == "tasks/update":
            # Only the process running the task can hand its handler the
            # answers. A task that is not waiting, or not running here, has
            # no outstanding key, and the spec says to ignore answers to such
            # keys: acknowledged either way.
            with self._task_lock:
                run = self._runs.get(rec.task_id)
            if run is not None:
                await run.deliver(params["inputResponses"])
        return {}

    def _cancel_run(self, task_id):
        """Stop a task running in this process, as `finish()` stops a dropped
        stream: set the event `ctx.cancelled` reads, and cancel the coroutine.
        A sync handler's thread runs on; its result is discarded."""
        with self._task_lock:
            run = self._runs.get(task_id)
        if run is not None:
            # The coroutine first, then the thread: a sync handler woken from
            # ask_sync must find its task already being cancelled.
            if run.handle is not None:
                _call_on(run.loop, run.handle.cancel)
            run.halt()

    def _close_tasks(self):
        """Fail every task still running here (see `close`)."""
        if getattr(self, "_task_gen", None) is None:
            return                       # never set up (a failed constructor)
        self._task_state()
        with self._task_lock:
            runs = list(self._runs.values())
        now = time.time()
        for run in runs:
            run.stop.set()
            run.end()
            try:
                run.store.transition(run.task_id, now, expect=_TASK_RUNNING, status="failed",
                                     message="server shut down",
                                     error=_rpc_error(INTERNAL_ERROR, "server shut down"),
                                     expires=now + self.task_result_ttl)
            except Exception:
                log.exception("could not fail a task for tool %r at shutdown", run.tool)
            if run.handle is not None:
                _call_on(run.loop, run.handle.cancel)
            run.halt()

    # -- one request, start to finish -------------------------------------
    async def prepare(self, http_method, headers, raw, *, principal=_NOT_SUPPLIED):
        """Parse, validate, authenticate, and bind tool arguments — everything
        that must happen before a single response byte is committed.

        Returns (early, req): `early` is a finished (status, payload) answer
        (payload None means an empty body), otherwise `req` is the validated
        (method, params, principal, id, bound-kwargs) tuple for `respond`.

        `principal`, when given, is who the caller is, already established by
        the adapter calling this (a framework's own login, say): `authenticate`
        is not called for this request, whether or not the server has one, and
        wherever it would have been, the given value is used exactly as if it
        had returned it. An `Error` instance (such as `Unauthorized(...)`) is
        that answer; any other exception instance or class is a logged 500;
        None is an anonymous caller; anything else is the principal.
        """
        if http_method == "OPTIONS":                       # CORS preflight
            if not self._origin_ok(headers) or not self._host_ok(headers):
                return _err(403, None, INVALID_REQUEST, "Origin or Host not allowed"), None
            return (204, None), None
        if http_method != "POST":
            # Legacy GET/DELETE session mechanics are gone in this revision.
            return _err(405, None, INVALID_REQUEST, "POST only"), None
        try:
            self._validate_http(headers)
        except Error as e:
            return _err(e.status, None, e.code, e.message, e.data), None
        if len(raw) > self.max_body:
            return self.too_large(), None
        big = len(raw) > self.offload_bytes
        rid, era = None, "modern"
        try:
            try:
                body = (await self.offload(_loads, raw, aux=True) if big
                        else _loads(raw))        # an empty body is a parse error
            except Error:
                raise
            except Exception:
                return _err(400, None, PARSE_ERROR, "Parse error"), None
            if not isinstance(body, dict):
                return _err(400, None, INVALID_REQUEST,
                            "Invalid Request: body must be a single JSON-RPC object"), None
            if body.get("jsonrpc") != "2.0":
                # Not a JSON-RPC 2.0 message at all ({} or {"foo": 1} included):
                # there is nothing here to accept, so it is not a 202.
                return _err(400, None, INVALID_REQUEST,
                            'Invalid Request: jsonrpc must be "2.0"'), None
            if "method" not in body and ("result" in body or "error" in body):
                # A posted JSON-RPC response. This server never sends requests,
                # so there is nothing it can answer; the transport spec says 202.
                return (202, None), None
            if "id" not in body:
                if not isinstance(body.get("method"), str):
                    return _err(400, None, INVALID_REQUEST,
                                "Invalid Request: method must be a string"), None
                # A notification. Acknowledge it and do NOT dispatch: notifications
                # get no response, and a side-effecting tool must not run without
                # an id to correlate its result to.
                return (202, None), None
            rid = body.get("id")
            if isinstance(rid, bool) or not isinstance(rid, (str, int)):
                return _err(400, None, INVALID_REQUEST,
                            "Invalid Request: id must be a string or integer"), None
            try:
                method, params, era = self._validate(headers, body)
            except Error as e:
                # A refused protocol version (-32022) answers a client probing for
                # an era, and SDK clients fall back to the 2025 handshake on any
                # error: an outage or a missing token on the modern probe would
                # reach the user as this refusal. Authentication answers first.
                if e.code == UNSUPPORTED_VERSION and (
                        self.authenticate or principal is not _NOT_SUPPLIED):
                    await self._authenticate(headers, principal)
                raise
            principal = (await self._authenticate(headers, principal)
                         if self.authenticate or principal is not _NOT_SUPPLIED else None)
            # A retry's answers are checked before anything else about the
            # call, whether or not its target exists, so a bad requestState
            # answers alike for a hidden, a missing, and a visible tool.
            answers = (await self._carried(method, params, principal)
                       if era == "modern" and method in _ASK_METHODS else None)
            bound = (await self._bind_call(params, principal, big)
                     if method == "tools/call" else None)
        except Error as e:            # an auth error names the era the request was served in
            return self._error_reply(e, rid, headers, era), None
        except Exception:
            log.exception("request preparation failed")
            return _err(200 if era == "legacy" else 500, rid, INTERNAL_ERROR,
                        "Internal error"), None
        return None, (method, params, principal, rid, bound, era, answers)

    async def _carried(self, method, params, principal):
        """The answers a request brings, checked before its handler runs
        (2.2 of docs/design/ask.md): `requestState` first, which must verify,
        then `inputResponses`, which must be an object of objects. Returns
        key -> raw response; the state's answers win over a resent one, as
        they were already found usable. Whether a response answers its
        question is judged only when the handler asks it."""
        state = await self._read_state(method, params, principal) \
            if "requestState" in params else {}
        responses = params.get("inputResponses", {})
        if not isinstance(responses, dict) or not all(isinstance(v, dict)
                                                       for v in responses.values()):
            raise Error(INVALID_PARAMS, "params.inputResponses must be an object of objects")
        return {**responses, **state}

    async def _read_state(self, method, params, principal) -> dict:
        """The answers a `requestState` carries, or -32602 with the one fixed
        message whatever is wrong: the reason goes to the debug log only (it
        is about a token the caller holds, which is never logged)."""
        def refused(why):
            log.debug("requestState refused for %s: %s", method, why)
            return Error(INVALID_PARAMS, _STATE_REFUSED)

        token = params["requestState"]
        if not isinstance(token, str):
            raise refused("not a string")
        if self._ask_tokens is None:
            raise refused("this server has no secret=, so it issues none")
        got = self._ask_tokens.read(token, time.time())
        if got is None:
            raise refused("not signed here, altered, too long, or expired")
        p = got[0]
        r = p.get("r")
        if set(p) != {"m", "t", "a", "o", "r"} or not isinstance(r, dict) \
                or not all(isinstance(v, dict) for v in r.values()):
            raise refused("not the shape this server issues")
        if p["m"] != method or p["t"] != _ask_target(method, params):
            raise refused("issued for another method or target")
        if p["a"] != _ask_digest(method, params):
            raise refused("issued for other arguments")
        if p["o"] != await self._ask_owner(principal, method):
            raise refused("issued to another principal")
        return r

    async def _ask_owner(self, principal, what):
        """The owner key a requestState is bound to, derived as for a task;
        a principal with no derivable key is the same logged 500."""
        try:
            return await self._owner_of(principal)
        except LookupError:
            log.error("%s: cannot bind a requestState to this principal: it has no 'sub', or "
                      "task_owner returned no key. Pass task_owner= to the server to say "
                      "which key identifies a caller", what)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None
        except Exception:
            log.exception("%s: task_owner raised", what)
            raise Error(INTERNAL_ERROR, "Internal error", 500) from None

    async def _input_required(self, halt, ask, method, params, principal, what):
        """What a handler that stopped at an unanswered question answers
        (2.1 of docs/design/ask.md): the questions, and a requestState
        carrying the answers this run used, bound to this request and caller.
        A question on a server with no `secret=` is a configuration error: a
        logged 500."""
        if halt.reason != "input" or self._ask_tokens is None:
            log.error("%s asked the user a question, but this server was built without "
                      "secret=, so it cannot carry the answers between rounds: answered 500. "
                      "Pass secret= (at least 32 bytes, the same on every worker) to the "
                      "server; `python -m micromcp secret` prints one", what)
            raise Error(INTERNAL_ERROR, "Internal error", 500)
        payload = {"m": method, "t": _ask_target(method, params),
                   "a": _ask_digest(method, params),
                   "o": await self._ask_owner(principal, what), "r": ask.kept}
        try:
            state = self._ask_tokens.issue(payload, time.time())
        except ValueError:
            # Answers that cannot be carried. `_loads` refuses a lone surrogate,
            # so a request over HTTP no longer gets here with one.
            raise Error(INVALID_PARAMS, "The input responses cannot be carried") from None
        if len(state) > self._ask_tokens._limit:
            # The client's own answers are what is too large: its error.
            log.warning("%s: the answers to carry make a requestState of %d characters, over "
                        "the cap of %d (max_body // 2): refused", what, len(state),
                        self._ask_tokens._limit)
            raise Error(INVALID_PARAMS, "The input responses are too large to carry")
        return _InputRequired(resultType="input_required", inputRequests=halt.requests,
                              requestState=state)

    async def _authenticate(self, headers, supplied=_NOT_SUPPLIED):
        """The principal `authenticate` returns, or the one `prepare` was
        given in its place; an `Error` it raises or returns, or that was
        given, is raised."""
        if supplied is not _NOT_SUPPLIED:
            principal, source = supplied, "the supplied principal is"
        elif _is_async(self.authenticate):
            principal, source = await self.authenticate(headers), "authenticate returned"
        else:
            principal, source = (await self.offload(self.authenticate, headers, aux=True),
                                 "authenticate returned")
        if isinstance(principal, Error):
            raise principal          # `return Unauthorized(...)` means raise, never "allow"
        if isinstance(principal, BaseException) or (
                isinstance(principal, type) and issubclass(principal, BaseException)):
            log.error("%s an exception %r; refusing", source, principal)
            raise Error(INTERNAL_ERROR, "Internal error", 500)
        return principal

    def _error_reply(self, e, rid, headers=None, era="modern"):
        """An Error as a reply. An `Unauthorized` without its own challenge URL
        names this server's well-known document, derived at construction from
        `resource_metadata["resource"]`; the exception is never mutated, so a
        shared instance cannot carry one caller's data to the next. A legacy
        reply names the era served, and never travels under 404: the 2025-era
        SDK clients read that status as a terminated session and discard the
        JSON-RPC error inside it."""
        hdrs = list(e.headers)
        status = e.status
        if era == "legacy":
            if not any(k.lower() == "mcp-protocol-version" for k, _ in hdrs):
                hdrs.append(("MCP-Protocol-Version",
                             self._served((headers or {}).get("mcp-protocol-version"))))
            # A 2025-era client reads a JSON-RPC error only out of a 200: the
            # 1.x Python client raises on any 4xx/5xx and takes its session
            # down with it, and the 1.x TypeScript one keeps the session but
            # loses the error's code. So an error that answers the request
            # itself travels under 200, as the reference servers send it to
            # that era. What keeps its status is what the era's transport and
            # HTTP themselves define: a refused envelope (400), an
            # authorization challenge (401, 403), and a busy server (503).
            if status not in (401, 403, 503) and e.code not in _LEGACY_HTTP_CODES:
                status = 200
        if isinstance(e, Unauthorized):
            if not (e.resource_metadata or self.metadata_url) and not self._warned_bare:
                self._warned_bare = True
                log.warning("401 challenge carries no resource_metadata URL: pass "
                            "resource_metadata= to the server (or to Unauthorized); "
                            "MCP clients cannot start OAuth from a bare challenge")
            hdrs = ([h for h in hdrs if h[0].lower() != "www-authenticate"]
                    + e.challenge(self.metadata_url))
        # 2025-11-25 named a missing resource -32002; a 2025-era client gets
        # its own era's code (2026-07-28 clients accept both).
        code = (_LEGACY_RESOURCE_NOT_FOUND if era == "legacy" and isinstance(e, _ResourceNotFound)
                else e.code)
        return _err(status, rid, code, e.message, e.data, headers=hdrs)

    async def respond(self, req, emit=None, stop=None, headers=None):
        """Dispatch a prepared request. Returns (status_code, payload)."""
        method, params, principal, rid, bound, *rest = req
        era = rest[0] if rest else "modern"
        answers = rest[1] if len(rest) > 1 else None
        try:
            if era == "legacy":
                if method in HANDSHAKE_METHODS:
                    result = self._legacy_open(method, params)
                elif method == "logging/setLevel":
                    # The 2025-era `logging` capability this server advertises
                    # includes this method. There is no session to keep a
                    # level in, and a 2025-era request gets every message
                    # anyway, so a valid level is acknowledged and that is all.
                    if params.get("level") not in LOG_LEVELS:
                        raise Error(INVALID_PARAMS,
                                    f"level must be one of {', '.join(LOG_LEVELS)}")
                    result = {}
                elif method in ("server/discover", "subscriptions/listen") \
                        or method in _TASK_METHODS:
                    # Modern methods without the envelope: not a 2025 method.
                    raise Error(METHOD_NOT_FOUND, f"unknown method {method!r}", 404)
                else:
                    result = await self._dispatch(method, params, principal, emit, stop, bound,
                                                  era)
                # A 2025-era result: no resultType/ttlMs/cacheScope, and the
                # server identifies itself in initialize, not in every _meta.
                # The response names the era actually served.
                served = (result.get("protocolVersion") if method == "initialize"
                          else (headers or {}).get("mcp-protocol-version") or LEGACY_VERSIONS[0])
                return _Reply(200, {"jsonrpc": "2.0", "id": rid, "result": result},
                              [("MCP-Protocol-Version", served)])
            if method == "subscriptions/listen":
                if _names_task_ids(params) and not _declares_tasks(params):
                    raise _needs_tasks()     # the spec's MUST, tasks served here or not
                result = await self._listen(rid, emit)
            else:
                result = await self._dispatch(method, params, principal, emit, stop, bound,
                                              answers=answers)
            if isinstance(result, (_TaskShape, _InputRequired)):
                # A task names its own resultType, and its ttlMs is its lifetime;
                # an InputRequiredResult has exactly its own fields.
                result = {**result, "_meta": {META_SERVER: self.mcp.server_info()}}
            else:
                result = self._complete(result)
            return _Reply(200, {"jsonrpc": "2.0", "id": rid, "result": result})
        except Error as e:
            return self._error_reply(e, rid, headers or {}, era)
        except Exception:
            log.exception("dispatch of %r failed", method)
            return _err(200 if era == "legacy" else 500, rid, INTERNAL_ERROR, "Internal error")

    def _complete(self, result) -> dict:
        """A finished result as the wire carries it. 2026-07-28 requires
        these on EVERY result. They have SDK-side defaults when parsing, but
        the strict per-version schema that governs a live connection demands
        them explicitly. Server identity travels in _meta on every result, not
        in discover."""
        result = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private", **result}
        result["_meta"] = {**result.get("_meta", {}), META_SERVER: self.mcp.server_info()}
        return result

    async def _listen(self, rid, emit):
        """`subscriptions/listen`, answered by graceful closure.

        This server never emits change notifications (every `listChanged` it
        advertises is false and it does not support resource subscriptions),
        so a subscription has nothing to deliver. Rather than hold a stream
        open for nothing — or 404 the method, which some SDK clients treat as
        a failed connection — it does what the spec describes for a server
        ending a subscription: acknowledge with the honored subset (empty),
        then answer the request with a completion result and close. WSGI
        sends the same two messages as one finished event-stream body (see
        `wsgi.Server._answer`); only a client that does not accept SSE gets
        the result alone, since there is no stream to carry the acknowledgment.
        """
        sub = {META_SUB: rid}
        if emit is not None:
            await emit("notifications/subscriptions/acknowledged",
                       {"_meta": sub, "notifications": {}})
        return {"_meta": sub}

    async def handle(self, http_method, headers, raw, emit=None, *, principal=_NOT_SUPPLIED):
        """Return (status_code, payload). The only entry point transports need.

        `emit(method, params)` is an async sink for notifications; None means
        nothing is listening and Context silently drops them. `principal`, when
        given, stands in for `authenticate`, as for `prepare`.
        """
        early, req = await self.prepare(http_method, headers, raw, principal=principal)
        if early is not None:
            return early
        return await self.respond(req, emit, headers=headers)

    def wants_stream(self, req, headers) -> bool:
        """True when a validated, argument-bound tools/call addresses a
        Context-declaring tool AND the client accepts text/event-stream, or
        for a `subscriptions/listen` the client can receive as a stream.
        Decided only after `prepare` succeeded — once an SSE stream is open
        there is no way back to a JSON error response with the right status."""
        method, params = req[0], req[1]
        era = req[5] if len(req) > 5 else "modern"
        # An explicit opt-in only: an absent or wildcard Accept must not put a
        # `data:`-prefixed body in front of a JSON-only client.
        if not _accepts_sse(headers):
            return False
        if method == "subscriptions/listen":
            # A -32021 refusal is answered as plain JSON with its 400.
            return era == "modern" and (_declares_tasks(params) or not _names_task_ids(params))
        if method != "tools/call":
            return False
        # `prepare` bound arguments only for a tool this caller may use. A
        # hidden one must not stream: its 200 head would tell it from a
        # missing tool, whose -32602 keeps its 400. Bad arguments are answered
        # at once, as one JSON result: there is nothing to stream.
        if req[4] is None or isinstance(req[4], _BadArguments):
            return False
        entry = self.mcp.tools.get(params.get("name"))
        if entry and era == "modern" and entry.get("_task") and (
                entry["_task"] == "required" or _declares_tasks(params)) and not (
                entry["_task"] is True and entry.get("_runner") is None
                and self._tasks_given is None):
            # It becomes a task, answered by one JSON handle; or it is
            # refused with -32021 (or, with no store, 500), which needs its
            # status. A task=True tool with no store runs inline: it may stream.
            return False
        return bool(entry and entry.get("_context"))

    _HEAD_HOLD = 1.0       # seconds a stream's head waits for its first frame, at most
    _SILENT = object()     # begin_stream: no frame within the hold; a keepalive is due
    _NOTHING = object()    # _frames: no first item taken off the queue

    def spawn(self, req, headers=None):
        """Start `req` on a task that feeds a bounded queue: notifications as
        SSE frames (bytes), then the final answer as its (status, payload)
        reply, then None, the end-of-stream sentinel. Returns (queue, worker,
        stop).

        Transports hold the response head up to `_HEAD_HOLD` seconds for the
        first item (see `begin_stream`), so a handler that fails with an
        `Error` at its start, before any notification (a 403 from a scope
        check), is answered with that status and its headers. Once the head is
        committed as 200 SSE, an `Error` travels in-band as an error frame."""
        q: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
        stop = threading.Event()
        sent = [0]

        async def emit(method, params):
            # Serialize here, on the handler's side of the queue: a bad payload
            # raises into the handler instead of killing an open stream. The
            # byte budget is the backstop for servers whose send() never
            # blocks (daphne buffers without limit).
            frame = _wire({"jsonrpc": "2.0", "method": method, "params": params})
            sent[0] += len(frame)
            if sent[0] > self.stream_budget:
                raise RuntimeError(f"stream budget of {self.stream_budget} bytes exceeded")
            await q.put(b"data: " + frame + b"\n\n")

        async def run():
            try:
                await q.put(await self.respond(req, emit=emit, stop=stop, headers=headers))
            finally:
                await q.put(None)

        return q, asyncio.create_task(run()), stop

    async def finish(self, q, worker, stop, req):
        """Stop a spawned worker: signal sync handlers, cancel, let a blocked
        put() unwind, and log a handler that ignores cancellation."""
        stop.set()
        if not worker.done():
            worker.cancel()
            while not q.empty():
                q.get_nowait()
        done, _ = await asyncio.wait({worker}, timeout=self.cancel_grace)
        if not done:
            log.warning("handler for %r ignored cancellation and is still running",
                        req[1].get("name"))

    def _frame(self, item, req) -> bytes:
        """The SSE bytes for one queue item: a notification as it is, the final
        answer as its frame (logged when its status cannot reach the client)."""
        if isinstance(item, bytes):
            return item
        status, payload = item
        if status != 200:
            log.warning("streamed %r ended with HTTP %s; delivered in-band, "
                        "its status and headers cannot reach the client",
                        req[1].get("name") or req[0], status)
        return b"data: " + _encode(200, payload)[1] + b"\n\n"

    async def begin_stream(self, req, headers=None):
        """Start a streaming request, holding its response head up to
        `_HEAD_HOLD` seconds (or `keepalive`, if shorter) for the first frame.
        Returns (out, None) when the
        handler finished first with an answer other than 200 (an `Error` such
        as `Unauthorized` raised before its first notification), for the caller
        to send as an ordinary reply with its status and headers; otherwise
        (None, frames), an async generator of SSE bytes whose closing cancels
        the handler. Iterate it on the event loop this was awaited on."""
        q, worker, stop = self.spawn(req, headers)
        try:
            first = await asyncio.wait_for(q.get(), min(self.keepalive, self._HEAD_HOLD))
        except TimeoutError:
            first = self._SILENT
        except BaseException:
            await self.finish(q, worker, stop, req)
            raise
        if isinstance(first, tuple) and first[0] != 200:
            await self.finish(q, worker, stop, req)
            return first, None
        return None, self._frames(q, worker, stop, req, first)

    async def frames(self, req, headers=None):
        """Async generator of SSE bytes for a validated streaming request, with
        keepalive comments during silence. Closing the generator cancels the
        handler. For adapters that stream but have no ASGI receive channel;
        `begin_stream` also keeps the status of an early `Error`."""
        q, worker, stop = self.spawn(req, headers)
        gen = self._frames(q, worker, stop, req)
        try:
            async for chunk in gen:
                yield chunk
        finally:
            await gen.aclose()

    async def _frames(self, q, worker, stop, req, first=_NOTHING):
        """SSE bytes from a spawned request's queue. `first` is an item already
        taken off it (or _SILENT: a keepalive is due first)."""
        try:
            if first is self._SILENT:
                yield b": keepalive\n\n"
            elif first is None:
                return
            elif first is not self._NOTHING:
                yield self._frame(first, req)
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), self.keepalive)
                except TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                if item is None:
                    return
                yield self._frame(item, req)
        finally:
            await self.finish(q, worker, stop, req)
