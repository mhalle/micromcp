"""The endpoint: `make_view` for any `MCP`, `view` for the app's, and
`get_server`, the app's one server.

The view drives an `ASGIServer` through its public step methods, as
`micromcp.contrib.django.django_async_view` does, and adds the caller: the
server is built with `authenticate=` set to `_authenticator(...)`, which
resolves Django's user for the request being answered (`_caller`), when that
request is one `serve` is answering with this very server. So the caller is looked up
where the server would authenticate, after the Origin, Content-Type and
envelope checks: a request the server refuses anyway costs no session read
or token lookup."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import threading

from micromcp import INTERNAL_ERROR, ASGIServer, Error, Unauthorized

from . import conf
from .auth import principal_for

log = logging.getLogger("micromcp.django")

# How the view being served finds its caller: a `_Caller` cell, read by the
# authenticator of its `server` only. None outside `serve`.
_current_caller = contextvars.ContextVar("micromcp.django.caller", default=None)


class _Caller:
    """What `serve` puts in the context for the request it answers. The
    context is copied into every task the request starts (an in-process
    task, an `asyncio.create_task`), which can outlive the request: `serve`
    closes the cell when the view returns (before a streamed body is sent),
    and a closed cell is no caller."""

    __slots__ = ("server", "request", "login_required", "authenticate", "open")

    def __init__(self, server, request, login_required, authenticate):
        self.server, self.request = server, request
        self.login_required, self.authenticate = login_required, authenticate
        self.open = True


def _is_async(fn) -> bool:
    # As the core decides it: an `async def` function, or an object whose
    # `__call__` is one (inspect.iscoroutinefunction misses the latter).
    return (inspect.iscoroutinefunction(fn)
            or inspect.iscoroutinefunction(getattr(fn, "__call__", None)))  # noqa: B004


@contextlib.contextmanager
def db_scope():
    """The server's `thread_scope`: entered on a worker thread around every
    callable the server runs there. Django manages connections per request
    for its own threads only; closing the stale and broken ones on entry and
    on exit gives a worker thread the same hygiene (Channels'
    `database_sync_to_async` does the same)."""
    from django.db import close_old_connections
    close_old_connections()
    try:
        yield
    finally:
        close_old_connections()


def _server_options(options: dict, login_required: bool) -> tuple[dict, list]:
    """The options to build an `ASGIServer` with, and the holder its
    authenticator reads its server from: the caller fills it with the server
    as soon as it is built."""
    for key in ("authenticate", "thread_scope", "fallback"):
        if key in options:
            raise TypeError(f"make_view sets {key}= itself"
                            + (": pass authenticate=(request) -> user instead"
                               if key == "authenticate" else ""))
    holder: list = []
    return {**options, "thread_scope": db_scope,
            "authenticate": _authenticator(login_required, holder)}, holder


def _authenticator(login_required: bool, holder: list):
    """A server's `authenticate`: the caller of the request `serve` is
    answering with this server (`_caller`). `holder` holds the server, filled
    once it is built (this is made before it).

    Outside `serve` (the server driven directly, or mounted as an ASGI app)
    there is no Django request to read a user from: the caller is anonymous,
    which a server whose view requires login refuses, so mounting it does not
    open it. A request `serve` is answering with ANOTHER server is the same
    case: a handler of view A that drives view B's server in process (its
    `.server.handle(...)`, from an async or a sync handler or an in-process
    task, all of which carry the context) must not lend B A's request, A's
    rules, or A's user. The same server driven again from its own handler is
    the same request's caller, and is served as it, until the view returns:
    work that outlives it (a task it started, a streamed handler) is no caller
    (found by the fourth review, after 0.5.2: it was served as the request's
    user, from that request's stale user object)."""
    async def authenticate(headers):
        got = _current_caller.get()
        if got is None or not got.open or not holder or got.server is not holder[0]:
            return Unauthorized() if login_required else None
        return await _caller(got.request, got.login_required, got.authenticate)
    return authenticate


_LAZY_DEPTH = 8


async def _concrete(user):
    """`user`, evaluated while it is a lazy object (an AUTHENTICATE that
    returns `request.user`, which django-otp's middleware makes a lazy object
    wrapping AuthenticationMiddleware's): on a thread, since reading it may
    query. More than `_LAZY_DEPTH` levels is an error."""
    from django.utils.functional import LazyObject, empty
    for _ in range(_LAZY_DEPTH):
        if not isinstance(user, LazyObject):
            return user
        if user._wrapped is empty:
            from asgiref.sync import sync_to_async
            await sync_to_async(user._setup, thread_sensitive=True)()
        user = user._wrapped
    if isinstance(user, LazyObject):
        raise TypeError(f"AUTHENTICATE returned lazy objects nested more than {_LAZY_DEPTH} "
                        f"deep")
    return user


def _body(status, payload) -> tuple[int, bytes]:
    # A payload that will not serialize (a handler's return value the
    # server could not vet) is the server's -32603, not a crash in Django.
    if payload is None:
        return status, b""
    try:
        return status, json.dumps(payload, allow_nan=False, ensure_ascii=False).encode()
    except (TypeError, ValueError):
        log.exception("response payload is not JSON-serializable")
        rid = payload.get("id") if isinstance(payload, dict) else None
        return 500, json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
            "code": INTERNAL_ERROR, "message": "Internal error"}}).encode()


async def _request_user(request):
    """`request.user` as Django's middleware left it, without a sync query on
    the event loop.

    A user some middleware has already resolved is honored: a token
    middleware (django-oauth-toolkit's `OAuth2TokenMiddleware`, and many like
    it) sets `request.user`, and often `request._cached_user`, but not what
    `request.auser()` reads, so `auser()` alone would answer with the
    session's user (anonymous) for a valid token. In order:

    1. `request.user` replaced by a concrete object: that object;
    2. `request.user` still AuthenticationMiddleware's lazy object, already
       evaluated: its value;
    3. `request._cached_user` set (what that lazy object returns without a
       query): it;
    4. otherwise `await request.auser()`, Django's async read of the session;
    5. no `auser` (no AuthenticationMiddleware) but a lazy `request.user`
       from some other middleware: evaluated in a thread, not on the loop;
       no `user` at all: None."""
    from django.utils.functional import LazyObject, empty
    attrs = vars(request)
    user = attrs.get("user")
    lazy = isinstance(user, LazyObject)
    if user is not None and not lazy:
        return user
    if lazy and user._wrapped is not empty:
        # django-otp's lazy object, already read, wraps
        # AuthenticationMiddleware's: unwrapped like AUTHENTICATE's result.
        return await _concrete(user._wrapped)
    if "_cached_user" in attrs:
        return attrs["_cached_user"]
    auser = getattr(request, "auser", None)
    if auser is not None:
        return await auser()
    if lazy:
        from asgiref.sync import sync_to_async

        def resolve():
            user._setup()
            return user._wrapped
        return await sync_to_async(resolve, thread_sensitive=True)()
    return None


async def _caller(request, login_required, authenticate):
    """The principal to hand the server for this request: a UserPrincipal,
    None for an anonymous caller, or an `Error` that is the answer where the
    server would authenticate."""
    if authenticate is not None:
        try:
            if _is_async(authenticate):
                user = await authenticate(request)
            else:
                from asgiref.sync import sync_to_async
                user = await sync_to_async(authenticate, thread_sensitive=True)(request)
            user = await _concrete(user)
        except Error as e:              # Unauthorized(...): that is the answer
            return e
        except Exception:
            log.exception("MICROMCP['AUTHENTICATE'] raised; answered 500")
            return Error(INTERNAL_ERROR, "Internal error", 500)
    else:
        user = await _request_user(request)
    deferred = getattr(user, "get_deferred_fields", None)
    if callable(deferred) and deferred():
        # A user loaded with .only() or .defer() reads a deferred field
        # (`is_active`) with a query, which Django refuses on the event loop
        # (found by review after 0.6.0: a 500 for a valid caller). Only then
        # is it read in a thread: every request through Django's one shared
        # thread would queue them all behind each other.
        from asgiref.sync import sync_to_async
        who = await sync_to_async(principal_for, thread_sensitive=True)(user)
    else:
        who = principal_for(user)
    if who is None and login_required:
        return Unauthorized()
    return who


async def serve(request, server, login_required=False, authenticate=None):
    """Answer one request with `server`, the caller resolved as Django sees it."""
    cell = _Caller(server, request, login_required, authenticate)
    caller = _current_caller.set(cell)
    try:
        return await _serve(request, server)
    finally:
        # Closed when the view returns, a streamed response too: its body may
        # never be read (a disconnect, a middleware replacing it), and nothing
        # else would close the cell then.
        cell.open = False               # for the copies of this context in tasks
        _current_caller.reset(caller)


async def _serve(request, server):
    from django.conf import settings
    from django.core.exceptions import RequestDataTooBig
    from django.core.handlers.asgi import ASGIRequest
    from django.http import HttpResponseBase

    headers = {k[5:].replace("_", "-").lower(): v
               for k, v in request.META.items() if k.startswith("HTTP_")}
    for k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
        if request.META.get(k):
            headers[k.replace("_", "-").lower()] = request.META[k]
    out = server.document(request.method, request.path, headers)
    if out is None:
        try:
            raw = request.body if request.method == "POST" else b""
        except RequestDataTooBig:
            # Django's own cap (DATA_UPLOAD_MAX_MEMORY_SIZE) is the lower one
            # here: answered as the server answers its own, naming the limit
            # that applied (not the server's max_body).
            status, payload = server.too_large()
            limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
            out = (status, {**payload, "error": {
                **payload["error"], "message": f"request body exceeds {limit} bytes"}})
    if out is None:
        wsgi = not isinstance(request, ASGIRequest)
        work = _answer(request, server, headers, raw, buffer=wsgi)
        if wsgi and server.timeout:
            # Under the WSGI handler nothing else in micromcp bounds a call.
            # wait_for cancels a call waiting in asyncio (the same 500 and log
            # line as micromcp's WSGI Server), but waits for the cancelled
            # work to end: one inside sync_to_async is answered only when it
            # returns (a sync handler's thread runs on after its answer).
            # Under ASGI micromcp sets no bound.
            try:
                out = await asyncio.wait_for(work, server.timeout)
            except TimeoutError:
                log.error("request exceeded timeout=%ss", server.timeout)
                # No id, as the WSGI Server answers: the schema's RequestId is
                # a string or an integer, never null (found by review after
                # 0.6.0: this sent "id": null, which a strict client refuses).
                out = (500, {"jsonrpc": "2.0", "error": {
                    "code": INTERNAL_ERROR, "message": "Internal error"}})
        else:
            out = await work
        if isinstance(out, HttpResponseBase):
            return out
    return _response(request, server, headers, out)


async def _answer(request, server, headers, raw, *, buffer):
    """The answer to a request that passed the checks before the body: a
    (status, payload) reply, or a streaming response. `buffer`: read a stream
    whole here (the WSGI handler)."""
    from django.http import StreamingHttpResponse

    # The caller is resolved inside, by the server's authenticator, only once
    # the request has passed the checks that come before it.
    early, req = await server.prepare(request.method, headers, raw)
    if early is not None:
        return early
    if server.wants_stream(req, headers):
        early, chunks = await server.begin_stream(req, headers)
        if early is not None:
            return early
        if buffer:
            # Under the WSGI handler this view's event loop lasts only the
            # view, so the stream is read whole here and sent as one body
            # (Django would buffer it the same way, with a warning). Closed
            # however that ends (the timeout, say), which cancels the handler.
            frames = chunks
            try:
                chunks = [chunk async for chunk in frames]
            finally:
                await frames.aclose()
        resp = StreamingHttpResponse(chunks, content_type="text/event-stream")
        resp["Cache-Control"] = "no-cache"
        resp["X-Accel-Buffering"] = "no"
        for k, v in server.stream_headers(req, headers):
            resp[k] = v
        return resp
    return await server.respond(req, headers=headers)


def _response(request, server, headers, out):
    from django.http import HttpResponse

    status, body = _body(*out)
    resp = HttpResponse(b"" if request.method == "HEAD" else body, status=status,
                        content_type=("application/json" if body else None))
    if request.method == "HEAD":
        resp["Content-Length"] = str(len(body))
    for k, v in server.extra_headers(request.method, headers, status,
                                     getattr(out, "headers", ())):
        resp[k] = v
    if not body and "Content-Type" in resp and not any(
            k.lower() == "content-type" for k, _ in getattr(out, "headers", ())):
        del resp["Content-Type"]                # an empty 202 or 204: not text/html
    return resp


class _EveryAlias(frozenset):
    """`_non_atomic_requests` naming every database alias, present and to
    come: Django looks an alias up with `in`."""

    def __contains__(self, alias):
        return True

    def add(self, alias):
        # Django's non_atomic_requests(using=...) applied on top: already in.
        return None


def _endpoint(fn):
    from django.contrib.auth.decorators import login_not_required
    from django.views.decorators.csrf import csrf_exempt
    # CSRF-exempt: MCP clients are not browsers with forms. A logged-in
    # browser is protected by the server's Origin rule instead: a request
    # whose Origin is not in allowed_origins is refused with 403.
    # Login not required: under LoginRequiredMiddleware an anonymous MCP
    # client would be redirected to a login page it cannot use; who may call
    # is decided by LOGIN_REQUIRED and the guards, which answer 401.
    view = login_not_required(csrf_exempt(fn))
    # Not atomic, for every database: Django refuses ATOMIC_REQUESTS on an
    # async view (every request a 500), and handlers run on other threads,
    # outside any transaction the request could hold. A handler that wants
    # one uses transaction.atomic itself. (The bare non_atomic_requests
    # decorator covers only the "default" alias.)
    view._non_atomic_requests = _EveryAlias()
    return view


def make_view(mcp, *, login_required=False, authenticate=None, **server_options):
    """The view for any `MCP`: an async, CSRF-exempt Django view serving the
    endpoint with the app's identity rules and thread scope. `authenticate`
    is `(request) -> user or None` (sync or async, or a dotted path), in
    place of `request.user`; `server_options` go to `ASGIServer` (not
    `authenticate`, `thread_scope`, or `fallback`, which the app sets). The
    server is built now, so a bad option fails where the view is made."""
    if not isinstance(login_required, bool):
        raise TypeError("login_required must be a bool")
    authenticate = conf.authenticate_callable(authenticate)
    options, holder = _server_options(server_options, login_required)
    server = ASGIServer(mcp, **options)
    holder.append(server)

    async def view(request):
        return await serve(request, server, login_required, authenticate)

    view.server = server
    return _endpoint(view)


# -- the app's server and view -------------------------------------------------

_lock = threading.Lock()
_state: dict = {}


def _endpoint_path():
    from django.urls import NoReverseMatch, reverse
    try:
        return reverse("micromcp:endpoint")
    except NoReverseMatch:
        return None         # `view` routed by the project itself: no path=


def get_server() -> ASGIServer:
    """The app's one server, built on first use from `mcp`, MICROMCP["SERVER"],
    the thread scope, and `path=` (the endpoint's URL when the app's URLs are
    included). Thread-safe; once per process (again after the MICROMCP or
    ROOT_URLCONF setting changes, which only tests do)."""
    got = _state.get("server")
    if got is None:
        with _lock:
            got = _built_server(conf.read())
    return got


def _built_server(settings) -> ASGIServer:
    """`get_server()` with `_lock` held, built from `settings` if it is not
    built yet. Its login rule is read here, once: the reset that forgets the
    server is what makes a changed setting count."""
    got = _state.get("server")
    if got is None:
        options, holder = _server_options(dict(settings["SERVER"]),
                                          settings["LOGIN_REQUIRED"])
        path = _endpoint_path()
        if path is not None:
            options["path"] = path
        got = ASGIServer(conf.app_mcp(), **options)
        holder.append(got)
        _state["server"] = got
    return got


def _app_view():
    # The server and the view's settings are taken under one lock, from one
    # read of the settings: a reset in between cannot pair an old server
    # with new settings.
    got = _state.get("view")
    if got is None:
        with _lock:
            got = _state.get("view")
            if got is None:
                settings = conf.read()
                got = _state["view"] = (_built_server(settings), settings["LOGIN_REQUIRED"],
                                        conf.authenticate_callable(settings["AUTHENTICATE"]))
    return got


def reset(**kwargs):
    """`setting_changed` receiver: forget the server and the view so the next
    request builds them from the new settings. `mcp` and `jobs` stay: they
    hold what the project registered."""
    if kwargs.get("setting") in ("MICROMCP", "ROOT_URLCONF"):
        with _lock:
            _state.clear()


async def view(request):
    """The app's endpoint: `make_view` applied to the app's `mcp` and
    settings, on first request."""
    return await serve(request, *_app_view())


view = _endpoint(view)
