"""Django views served to MCP Apps widgets, in process. Django is imported
lazily, when a request is served."""

from __future__ import annotations

import io
import json
import re
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

from micromcp import Principal   # module level: annotations resolve against globals

from .channels import log
from .widget import fragment

MCP_CONTEXT_HEADER = "X-MCP-Context"


def set_mcp_context(response, text: str, data: dict | None = None):
    """Attach model context to a view's response; `django_routes` forwards it
    to the widget, which pushes it to the model (`ui/update-model-context`).
    Works on redirects too: the last one set along a redirect chain wins.
    Returns the response, so a view can `return set_mcp_context(redirect(...), ...)`."""
    ctx = {"text": text} if data is None else {"text": text, "data": data}
    response[MCP_CONTEXT_HEADER] = json.dumps(ctx, ensure_ascii=True, allow_nan=False)
    return response


def _user_of(who):
    """The Django user behind `who` when it is `micromcp.django`'s principal,
    else None. Without that app loaded there is no such principal."""
    auth = sys.modules.get("micromcp.django.auth")
    return who.user if auth is not None and isinstance(who, auth.UserPrincipal) else None


def _login_refusal(nxt, who, host):
    """A fragment when the redirect to `nxt` (split) is Django sending the
    caller to sign in, as `redirect_to_login` writes it: `settings.LOGIN_URL`
    (on this host, or on LOGIN_URL's own when it names one; paths compared
    percent-decoded) with a `next` parameter. 401 for an anonymous caller;
    403 for a signed-in one, of whom the page wants more (a permission, a
    second factor). None for any other redirect, and when LOGIN_URL
    does not resolve (Django reports that where it is used)."""
    from django.conf import settings
    from django.contrib.auth import REDIRECT_FIELD_NAME
    from django.shortcuts import resolve_url
    try:
        login = urlsplit(str(resolve_url(settings.LOGIN_URL)))
    except Exception:  # noqa: BLE001 - a URL name that does not reverse
        return None
    if unquote(nxt.path) != unquote(login.path) \
            or nxt.netloc not in ((login.netloc,) if login.netloc else ("", host)) \
            or REDIRECT_FIELD_NAME not in dict(parse_qsl(nxt.query, keep_blank_values=True)):
        return None
    if _user_of(who) is None:
        return fragment("this page needs a signed-in user, and the MCP caller is not one",
                        status=401)
    return fragment("this page sent the signed-in MCP caller to sign in: it requires "
                    "something more of the user (a permission, a second factor)", status=403)


_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_CTYPES = frozenset({"", "application/x-www-form-urlencoded", "application/json"})
_FORWARD_RE = re.compile(r"^(hx|fx|datastar)-[a-z0-9-]{1,64}$")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def django_routes(mcp, *, prefixes, name: str = "django_http", host: str = "localhost",
                  guards=(), visibility="app", max_redirects: int = 5, methods=_METHODS):
    """Register an app-only tool that serves Django views to an MCP Apps widget.

    The widget's hypermedia requests (`fx-action="/app/todos/"`, sent by
    `micromcp.apps.BRIDGE_JS` when the page has `<meta name="mcp-route"
    content="django_http">`) arrive as tool calls `{method, path, body}` and
    are dispatched in-process through Django's full handler — URL resolver,
    middleware, views, templates — the way Django's test client does. The
    response body comes back as a `fragment()`; same-host redirects are
    followed. Only paths under one of `prefixes` are served.

    The request carries no cookies, so session auth does not apply. Under the
    `micromcp.django` app the MCP caller is `request.user` (and what
    `request.auser()` returns), so `login_required`, `permission_required`,
    `LoginRequiredMiddleware` and `{{ user }}` see the caller; any other
    principal leaves `request.user` anonymous. The principal is also
    `request.mcp_principal`. CSRF checks are off: the inner request carries
    no cookie or token, and the outer MCP request is where a forged one is
    refused (for a cookie caller, the server's Origin rule). Django's redirect to sign in (to
    `settings.LOGIN_URL`, with `next=`) is answered 401 for an anonymous
    caller and 403 for a signed-in one, not followed. `host` is the Host the
    views see: it must pass `ALLOWED_HOSTS`. `methods` are the HTTP methods
    served (all of GET, POST, PUT, PATCH, DELETE by default); any other is
    answered 405 before Django sees it, on the first request and on each
    redirect followed. A streamed response is answered 502, not read.

    Returns the tool's name, for `Widget(route=django_routes(mcp, prefixes=[...]))`.
    """
    import posixpath
    import threading
    from urllib.parse import unquote, urljoin

    prefixes = tuple(prefixes)
    if not prefixes or any(not (isinstance(p, str) and p.startswith("/") and p.endswith("/"))
                           for p in prefixes):
        raise ValueError("django_routes: prefixes must be paths like '/app/' "
                         "(leading and trailing /)")
    if isinstance(methods, str):
        raise TypeError("django_routes: methods is a collection of method names, not a str")
    allowed = frozenset(m.upper() if isinstance(m, str) else m for m in methods)
    if not allowed or not allowed <= _METHODS:
        raise ValueError(f"django_routes: methods must be some of {sorted(_METHODS)}")
    state = {"handler": None}
    lock = threading.Lock()

    def handler():
        with lock:
            if state["handler"] is None:
                from django.core.handlers.wsgi import WSGIHandler
                state["handler"] = WSGIHandler()        # loads the middleware chain once
            return state["handler"]

    def clean(path):
        """(decoded normalized path, query), or None when outside the prefixes."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") \
                or "\\" in path or len(path) > 2048 or _CONTROL_RE.search(path):
            return None
        parts = urlsplit(path)
        if parts.scheme or parts.netloc:
            return None
        try:
            decoded = unquote(parts.path, errors="strict")    # invalid UTF-8 is refused
        except UnicodeDecodeError:
            return None
        if _CONTROL_RE.search(decoded):                        # NUL, CR/LF, and the rest
            return None
        norm = posixpath.normpath(decoded)
        if decoded.endswith("/") and not norm.endswith("/"):
            norm += "/"
        if not any(norm.startswith(p) or norm + "/" == p for p in prefixes):
            return None
        return norm, parts.query

    def dispatch(method, target, data, who, extra, ctype):
        from django.core import signals
        from django.core.handlers.wsgi import WSGIHandler, WSGIRequest
        p, query = target
        environ = {
            **extra,
            "REQUEST_METHOD": method, "SCRIPT_NAME": "",
            "PATH_INFO": p.encode("utf-8").decode("latin-1"), "QUERY_STRING": query,
            "SERVER_NAME": host, "SERVER_PORT": "443", "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_HOST": host, "HTTP_ACCEPT": "text/html", "HTTP_FX_REQUEST": "true",
            "wsgi.url_scheme": "https", "wsgi.input": io.BytesIO(data),
            "wsgi.errors": io.StringIO(), "CONTENT_LENGTH": str(len(data)),
        }
        if data:
            environ["CONTENT_TYPE"] = ctype or "application/x-www-form-urlencoded"
        h = handler()
        signals.request_started.send(sender=WSGIHandler, environ=environ)
        request = WSGIRequest(environ)
        request._dont_enforce_csrf_checks = True   # no cookies ride along; see docstring
        request.mcp_principal = who
        user = _user_of(who)
        if user is not None:
            # What AuthenticationMiddleware's lazy request.user and auser()
            # return, so they answer with the caller instead of reading the
            # (absent) session; set directly too, for a project without it.
            async def auser():
                return user
            request.user = request._cached_user = request._acached_user = user
            request.auser = auser
        response = h.get_response(request)
        try:
            # A streamed response (SSE, Datastar) may never end, and would
            # hold a worker thread forever: refused, not read. Found by
            # review after 0.5.2.
            body = None if response.streaming else response.content
        finally:
            response.close()                          # sends request_finished
        return response, body

    def route(method: str, path: str, who: Principal, body: str = "",
              headers: dict[str, str] | None = None, content_type: str = ""):
        """Serve a Django view to this server's MCP App widget (app-only).

        Args:
            method: HTTP method.
            path: Absolute path, optionally with a query string.
            body: Request body, form-encoded unless content_type says JSON.
            headers: Hypermedia request headers (HX-*, FX-*, Datastar-*) for the view.
            content_type: application/x-www-form-urlencoded (default) or application/json.
        """
        method = method.upper()
        if method not in allowed:
            return fragment(f"method {method} not allowed", status=405)
        if content_type not in _CTYPES:
            return fragment("unsupported content type", status=415)
        extra = {}
        for k, v in (headers or {}).items():
            k = k.lower()
            if len(extra) >= 16 or not _FORWARD_RE.match(k) or len(v) > 1024 \
                    or not v.isprintable():
                return fragment(f"header {k[:64]!r} is not forwarded to Django", status=400)
            extra["HTTP_" + k.upper().replace("-", "_")] = v
        data = body.encode("utf-8")
        pushed = None                                 # set_mcp_context() anywhere in the chain
        for _ in range(max_redirects + 1):
            target = clean(path)
            if target is None:
                return fragment("path not served to MCP Apps", status=404)
            response, content = dispatch(method, target, data, who, extra, content_type)
            if content is None:
                return fragment("a streamed response is not served to MCP Apps", status=502)
            pushed = response.get(MCP_CONTEXT_HEADER) or pushed
            loc = response.get("Location") if response.status_code in _REDIRECTS else None
            if not loc:
                break
            try:
                # Resolved against the path as the caller wrote it, still
                # encoded, as a browser would (found by review after 0.5.2:
                # against the decoded one, `%2541` became `A`).
                nxt = urlsplit(urljoin(urlsplit(path).path, loc))
            except ValueError:
                return fragment("a redirect to an invalid URL", status=502)
            refused = _login_refusal(nxt, who, host)
            if refused is not None:
                return refused
            if nxt.netloc and nxt.netloc != host:
                return fragment("redirect leaves the application", status=502)
            path = nxt.path + (f"?{nxt.query}" if nxt.query else "")
            code = response.status_code
            if code == 303 or (code in (301, 302) and method == "POST"):
                method, data = "GET", b""
            if method not in allowed:
                return fragment(f"method {method} not allowed", status=405)
        else:
            return fragment("too many redirects", status=508)
        try:
            text = content.decode(response.charset or "utf-8", errors="replace")
        except LookupError:
            return fragment(f"unknown charset {response.charset[:64]!r}", status=502)
        ctype = response.get("Content-Type", "text/html; charset=utf-8")
        if pushed:
            try:
                return fragment(text, status=response.status_code, content_type=ctype,
                                context=json.loads(pushed))
            except ValueError:
                log.warning("dropping an invalid %s header from %s", MCP_CONTEXT_HEADER, path)
        return fragment(text, status=response.status_code, content_type=ctype)

    mcp.tool(route, name=name, guards=guards, visibility=visibility,
             title="Django views for the MCP App")
    return name
