"""The endpoint: `make_view` for any `MCP`, `view` for the app's, and
`get_server`, the app's one server.

The view drives an `ASGIServer` through its public step methods, as
`micromcp.contrib.django.django_async_view` does, and adds the caller: it
resolves Django's user and hands the server the principal (`prepare(...,
principal=)`), so the server never authenticates on its own."""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import threading

from micromcp import INTERNAL_ERROR, ASGIServer, Error, Unauthorized

from . import conf
from .auth import principal_for

log = logging.getLogger("micromcp.django")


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


def _server_options(options: dict) -> dict:
    for key in ("authenticate", "thread_scope", "fallback"):
        if key in options:
            raise TypeError(f"make_view sets {key}= itself"
                            + (": pass authenticate=(request) -> user instead"
                               if key == "authenticate" else ""))
    return {**options, "thread_scope": db_scope}


def _body(status, payload) -> tuple[int, bytes]:
    # A payload that will not serialize (a handler's return value the
    # server could not vet) is the server's -32603, not a crash in Django.
    if payload is None:
        return status, b""
    try:
        return status, json.dumps(payload, allow_nan=False).encode()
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
        return user._wrapped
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
            if inspect.iscoroutinefunction(authenticate):
                user = await authenticate(request)
            else:
                from asgiref.sync import sync_to_async
                user = await sync_to_async(authenticate, thread_sensitive=True)(request)
        except Error as e:              # Unauthorized(...): that is the answer
            return e
        except Exception:
            log.exception("MICROMCP['AUTHENTICATE'] raised; answered 500")
            return Error(INTERNAL_ERROR, "Internal error", 500)
    else:
        user = await _request_user(request)
    who = principal_for(user)
    if who is None and login_required:
        return Unauthorized()
    return who


async def serve(request, server, login_required=False, authenticate=None):
    """Answer one request with `server`, the caller resolved as Django sees it."""
    from django.core.exceptions import RequestDataTooBig
    from django.core.handlers.asgi import ASGIRequest
    from django.http import HttpResponse, StreamingHttpResponse

    headers = {k[5:].replace("_", "-").lower(): v
               for k, v in request.META.items() if k.startswith("HTTP_")}
    for k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
        if request.META.get(k):
            headers[k.replace("_", "-").lower()] = request.META[k]
    req = None
    early = server.document(request.method, request.path, headers)
    if early is None:
        if request.method == "POST":
            try:
                raw = request.body
            except RequestDataTooBig:
                # Django's own cap (DATA_UPLOAD_MAX_MEMORY_SIZE) is the lower
                # one here: answered as the server answers its own.
                early = server.too_large()
            else:
                who = await _caller(request, login_required, authenticate)
                early, req = await server.prepare(request.method, headers, raw, principal=who)
        else:
            # A preflight, or a method the server refuses: no caller needed.
            early, req = await server.prepare(request.method, headers, b"", principal=None)
    if early is None and server.wants_stream(req, headers):
        if isinstance(request, ASGIRequest):    # iterated on this view's event loop
            early, chunks = await server.begin_stream(req, headers)
        else:
            chunks = server.frames(req, headers)
        if chunks is not None:
            resp = StreamingHttpResponse(chunks, content_type="text/event-stream")
            resp["Cache-Control"] = "no-cache"
            resp["X-Accel-Buffering"] = "no"
            for k, v in server.stream_headers(req, headers):
                resp[k] = v
            return resp
    out = early if early is not None else await server.respond(req, headers=headers)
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


def _endpoint(fn):
    from django.contrib.auth.decorators import login_not_required
    from django.views.decorators.csrf import csrf_exempt
    # CSRF-exempt: MCP clients are not browsers with forms. A logged-in
    # browser is protected by the server's Origin rule instead: a request
    # whose Origin is not in allowed_origins is refused with 403.
    # Login not required: under LoginRequiredMiddleware an anonymous MCP
    # client would be redirected to a login page it cannot use; who may call
    # is decided by LOGIN_REQUIRED and the guards, which answer 401.
    return login_not_required(csrf_exempt(fn))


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
    server = ASGIServer(mcp, **_server_options(server_options))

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
            got = _state.get("server")
            if got is None:
                settings = conf.read()
                options = _server_options(dict(settings["SERVER"]))
                path = _endpoint_path()
                if path is not None:
                    options["path"] = path
                got = _state["server"] = ASGIServer(conf.app_mcp(), **options)
    return got


def _app_view():
    got = _state.get("view")
    if got is None:
        server = get_server()
        with _lock:
            got = _state.get("view")
            if got is None:
                settings = conf.read()
                got = _state["view"] = (server, settings["LOGIN_REQUIRED"],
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
