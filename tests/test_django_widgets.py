"""micromcp.django and MCP Apps widgets: the views `widget_routes` serves see
the MCP caller as Django's `request.user`, and the route is guarded by default.

Django is configured here: a SQLite file in a temporary directory, auth,
contenttypes and sessions, `micromcp.django`, and a URLconf with the MCP
endpoint and a few views under /app/. The endpoint is driven through Django's
`Client` (the WSGI handler) and `AsyncClient` (the ASGI handler), logged in
with a session as a browser would be; the views are reached through the
route tool, as a widget reaches them.

Skips: Django missing or older than 5.2; micromcp being the one-file bundle.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types

try:
    import django
except ImportError:
    print("  SKIP  django is not installed")
    sys.exit(0)
if django.VERSION < (5, 2):
    print(f"  SKIP  micromcp.django needs Django 5.2+; found {django.get_version()}")
    sys.exit(0)

import micromcp

if not hasattr(micromcp, "__path__"):
    print("  SKIP  micromcp.django is not part of the single-file bundle")
    sys.exit(0)

from micromcp import META_CAPS, META_VER, PROTOCOL

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")


# ── the version floor, in a child process with an older Django pretended ────
print("version floor")
child = subprocess.run(
    [sys.executable, "-c",
     "import django; django.VERSION = (5, 1, 0, 'final', 0)\n"
     "try:\n    import micromcp.django\nexcept Exception as e:\n"
     "    print(type(e).__name__, str(e))"],
    capture_output=True, text=True, timeout=60)
check("micromcp.django refuses Django before 5.2, naming the version it needs",
      child.stdout.strip().startswith("ImproperlyConfigured micromcp.django needs Django 5.2"),
      True)

# ── the site ─────────────────────────────────────────────────────────────────
TMP = tempfile.mkdtemp(prefix="mm-widgets-")
site = types.ModuleType("widgetsite")
sys.modules["widgetsite"] = site

from django.conf import settings  # noqa: E402

settings.configure(
    DEBUG=False, SECRET_KEY="x" * 50, ALLOWED_HOSTS=["*"], USE_TZ=True,
    ROOT_URLCONF="widgetsite",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes",
                    "django.contrib.sessions", "micromcp.django"],
    MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware",
                "django.middleware.csrf.CsrfViewMiddleware",
                "django.contrib.auth.middleware.AuthenticationMiddleware"],
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates",
                "OPTIONS": {"context_processors": [
                    "django.contrib.auth.context_processors.auth"]}}],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                           "NAME": os.path.join(TMP, "db.sqlite3")}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField")
django.setup()

from django.contrib.auth.decorators import login_required as view_login_required  # noqa: E402
from django.contrib.auth.decorators import permission_required as view_perm  # noqa: E402
from django.contrib.auth.models import Permission, User  # noqa: E402
from django.core import checks  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.http import HttpResponse, HttpResponseRedirect, StreamingHttpResponse  # noqa: E402
from django.shortcuts import redirect  # noqa: E402
from django.test import override_settings  # noqa: E402
from django.template import RequestContext, Template  # noqa: E402
from django.test import AsyncClient, Client  # noqa: E402
from django.urls import include, path  # noqa: E402

from micromcp.django import widget_routes  # noqa: E402


def name_of(user):
    return user.get_username() if user.is_authenticated else "anon"


def who(request):
    return HttpResponse(f"user={name_of(request.user)}")


async def who_async(request):
    return HttpResponse(f"auser={name_of(await request.auser())}")


@view_login_required
def private(request):
    return HttpResponse(f"private for {name_of(request.user)}")


@view_perm("auth.view_user")
def perm(request):
    return HttpResponse("allowed")


def page(request):
    return HttpResponse(Template("hello {{ user.get_username }}").render(RequestContext(request)))


done = []


def finish(request):
    """Does its work, then redirects to the login page (as a logout might)."""
    done.append(name_of(request.user))
    return redirect("/accounts/login/")


def elsewhere(request):
    """Redirects to the login page's path, on another host."""
    return redirect("https://elsewhere.example/accounts/login/?next=/app/who/")


def endless(request):
    """Streams without end, as an SSE or Datastar view does."""
    def gen():
        while True:
            yield b"data: x\n\n"
    return StreamingHttpResponse(gen(), content_type="text/event-stream")


async def endless_async(request):
    async def gen():
        while True:
            yield b"data: x\n\n"
    return StreamingHttpResponse(gen(), content_type="text/event-stream")


def d(request, s):
    return redirect("show/")


def show(request, s):
    return HttpResponse(f"s={s}")


def echo(request):
    return HttpResponse(f"{request.method} {request.body.decode()} "
                        f"hx={request.headers.get('HX-Request')}")


def see_other(request):
    return HttpResponseRedirect("/app/echo/", status=303)


def keep(request):
    return HttpResponseRedirect("/app/echo/", status=307)


def to_echo(request):
    return redirect("/app/echo/")


def local_login(request):
    return redirect("/login?next=/app/who/")


def abs_login(request):
    return redirect("https://localhost/accounts/login/?next=/app/who/")


def bogus_charset(request):
    return HttpResponse(b"x", content_type="text/html; charset=bogus")


def bad_location(request):
    r = HttpResponse(status=302)
    r["Location"] = "http://[::1/x"
    return r


site.urlpatterns = [path("", include("micromcp.django.urls")),
                    path("app/who/", who), path("app/who-async/", who_async),
                    path("app/private/", private), path("app/perm/", perm),
                    path("app/page/", page), path("app/finish/", finish),
                    path("app/elsewhere/", elsewhere), path("app/endless/", endless),
                    path("app/endless-async/", endless_async),
                    path("app/d/<str:s>/", d), path("app/d/<str:s>/show/", show),
                    path("app/echo/", echo), path("app/see-other/", see_other),
                    path("app/keep/", keep), path("app/to-echo/", to_echo),
                    path("app/abs-login/", abs_login),
                    path("app/local-login/", local_login), path("app/charset/", bogus_charset),
                    path("app/bad-location/", bad_location)]

call_command("migrate", verbosity=0, skip_checks=True)
alice = User.objects.create_user("alice")
alice.user_permissions.add(Permission.objects.get(codename="view_user"))
bob = User.objects.create_user("bob")
carol = User.objects.create_user("carol", is_active=False)

check("widget_routes returns the tool's name, for Widget(route=); name=, guards= and "
      "methods= (any case) pass through",
      [widget_routes(["/app/"]), widget_routes(["/app/"], name="open_http", guards=()),
       widget_routes(["/app/"], name="write_http", methods=("GET", "post"))],
      ["django_http", "open_http", "write_http"])
# Each route loads Django's middleware when first used: these two are first
# used under other MIDDLEWARE settings below.
widget_routes(["/app/"], name="lrm_http", guards=())
widget_routes(["/app/"], name="noauth_http")
widget_routes(["/app/"], name="all_http",
              methods=("GET", "POST", "PUT", "PATCH", "DELETE"))
widget_routes(["/app/"], name="post_only_http", methods=("POST",))
for bad, label, exc in (("GET", "a str", TypeError), ((), "nothing", ValueError),
                        (("GET", "TRACE"), "a method not served", ValueError)):
    try:
        widget_routes(["/app/"], name="bad_http", methods=bad)
        got = None
    except Exception as e:  # noqa: BLE001 - the test reports the wrong type
        got = type(e)
    check(f"methods= {label}: {exc.__name__} at registration", got, exc)


# ── driving the endpoint ─────────────────────────────────────────────────────
def envelope(tool, args):
    params = {"name": tool, "arguments": args,
              "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}
    hdrs = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL,
            "Mcp-Method": "tools/call", "Mcp-Name": tool}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    return hdrs, body


class Caller:
    def __init__(self, kind, user=None):
        self.kind = kind
        if kind == "WSGI":
            self.c = Client(raise_request_exception=False)
            if user is not None:
                self.c.force_login(user)
        else:
            self.c = AsyncClient(raise_request_exception=False)
            if user is not None:
                asyncio.run(self.c.aforce_login(user))

    def page(self, path, tool="django_http", method="GET", body="", headers=None):
        """(isError, the view's status, the fragment's text), or the JSON-RPC
        error's code when the call is refused before the tool runs."""
        args = {"method": method, "path": path, "body": body}
        if headers:
            args["headers"] = headers
        hdrs, body = envelope(tool, args)
        if self.kind == "WSGI":
            resp = self.c.post("/mcp", body, content_type="application/json", headers=hdrs)
        else:
            resp = asyncio.run(self.c.post("/mcp", body, content_type="application/json",
                                           headers=hdrs))
        msg = json.loads(resp.content)
        if "error" in msg:
            return ("error", msg["error"]["code"])
        r = msg["result"]
        status = (r.get("_meta") or {}).get("micromcp/http", {}).get("status")
        return (r.get("isError", False), status,
                "".join(b.get("text", "") for b in r.get("content", [])))


for kind in ("WSGI", "ASGI"):
    print(f"the caller in widget views [{kind}]")
    a, b = Caller(kind, alice), Caller(kind, bob)
    check(f"[{kind}] request.user is the MCP caller", a.page("/app/who/"),
          (False, 200, "user=alice"))
    check(f"[{kind}] request.auser() is the MCP caller", a.page("/app/who-async/"),
          (False, 200, "auser=alice"))
    check(f"[{kind}] login_required, a template's {{{{ user }}}} and permission_required "
          f"see the caller", [a.page(p) for p in ("/app/private/", "/app/page/", "/app/perm/")],
          [(False, 200, "private for alice"), (False, 200, "hello alice"),
           (False, 200, "allowed")])
    # Django sends a caller without the permission to LOGIN_URL, which is no
    # page a widget can use. Found by review after 0.5.2: it was answered 401 "not
    # signed in" for a signed-in caller.
    check(f"[{kind}] permission_required refuses a signed-in caller without it: 403",
          b.page("/app/perm/")[:2], (True, 403))
    # Found by review after 0.5.2: any redirect to LOGIN_URL was taken for a refusal, so
    # a view that had done its work reported 401. Only Django's redirect to
    # sign in (with next=) is; this one is followed, to a page not served.
    done.clear()
    check(f"[{kind}] a view that redirects to the login page after its work: not a refusal",
          (a.page("/app/finish/")[:2], done), ((True, 404), ["alice"]))
    # Found by review after 0.5.2: Django's default backend never loads an inactive
    # user from the session, so this checked Django. With a backend that
    # does, micromcp is what refuses.
    with override_settings(AUTHENTICATION_BACKENDS=[
            "django.contrib.auth.backends.AllowAllUsersModelBackend"]):
        check(f"[{kind}] an inactive user is no caller: refused",
              Caller(kind, carol).page("/app/who/")[0], "error")

print("methods")
for kind in ("WSGI", "ASGI"):
    a = Caller(kind, alice)
    # Decided after review: app-only is a label, and a client without MCP
    # Apps may let its model call the route, so it serves GET unless the
    # project names more.
    before = len(done)
    check(f"[{kind}] the default route refuses POST before Django sees it: 405",
          (a.page("/app/finish/", method="POST")[:3], len(done) - before),
          ((True, 405, "method POST not allowed"), 0))
    check(f"[{kind}] a route with methods=(GET, POST) serves POST",
          a.page("/app/who/", tool="write_http", method="POST"), (False, 200, "user=alice"))

print("responses and redirects")
for kind in ("WSGI", "ASGI"):
    a, anon = Caller(kind, alice), Caller(kind)
    # Found by the review after 0.5.2: a stream that never ends held a
    # worker thread forever (a few such calls made the server answer 503),
    # and an async one crashed the call.
    for p in ("/app/endless/", "/app/endless-async/"):
        check(f"[{kind}] a streamed response ({p}) is refused, not read: 502",
              a.page(p)[:3], (True, 502, "a streamed response is not served to MCP Apps"))
    # Found by the same review (after 0.5.2): a relative redirect was resolved against the
    # decoded path, so /app/d/%2541/ landed on s='A', not s='%41'.
    check(f"[{kind}] a relative redirect is resolved against the path as written",
          a.page("/app/d/%2541/"), (False, 200, "s=%41"))
    check(f"[{kind}] 303 after PUT is followed as GET, without the body",
          a.page("/app/see-other/", tool="all_http", method="PUT", body="x=1"),
          (False, 200, "GET  hx=None"))
    check(f"[{kind}] 307 keeps the method and the body",
          a.page("/app/keep/", tool="all_http", method="PATCH", body="x=1"),
          (False, 200, "PATCH x=1 hx=None"))
    check(f"[{kind}] a method in any case, and a header name in any case",
          a.page("/app/echo/", method="get", headers={"HX-Request": "true"}),
          (False, 200, "GET  hx=true"))
    check(f"[{kind}] the method is checked on each redirect too: POST, then GET, refused",
          a.page("/app/to-echo/", tool="post_only_http", method="POST")[:3],
          (True, 405, "method GET not allowed"))
    # Found by the redundancy audit after 0.5.2: this compared only (True,
    # 404), which "path not served" also is.
    check(f"[{kind}] the prefix itself without its slash is served (Django answers)",
          a.page("/app")[2] != "path not served to MCP Apps", True)
    check(f"[{kind}] a sign-in redirect to this host, written absolute: 401",
          anon.page("/app/abs-login/", tool="open_http")[:2], (True, 401))
    check(f"[{kind}] an unknown charset: 502, not a crash",
          a.page("/app/charset/")[:3], (True, 502, "unknown charset 'bogus'"))
    check(f"[{kind}] a Location that is no URL: 502, not a crash",
          a.page("/app/bad-location/")[:3], (True, 502, "a redirect to an invalid URL"))
    with override_settings(LOGIN_URL="/konto/anmeldung-%C3%BC/"):
        check(f"[{kind}] a LOGIN_URL written percent-encoded: still 401",
              anon.page("/app/private/", tool="open_http")[:2], (True, 401))

print("LOGIN_URL and middleware")
for kind in ("WSGI", "ASGI"):
    a, anon = Caller(kind, alice), Caller(kind)
    # Found by review after 0.5.2: LOGIN_URL was resolved on every call, so a name that
    # does not reverse broke every widget request.
    with override_settings(LOGIN_URL="no_such_url_name"):
        check(f"[{kind}] a LOGIN_URL that does not resolve breaks nothing that never redirects",
              a.page("/app/who/"), (False, 200, "user=alice"))
        # Found by review after 0.5.2: that it breaks no redirect either was untested.
        check(f"[{kind}]   nor a redirect, which is followed",
              a.page("/app/finish/")[:3], (True, 404, "path not served to MCP Apps"))
    # Found by review after 0.5.2: a LOGIN_URL on another host was "redirect leaves the
    # application" (502).
    with override_settings(LOGIN_URL="https://sso.example.com/login"):
        check(f"[{kind}] a LOGIN_URL on another host: still 401",
              anon.page("/app/private/", tool="open_http")[:2], (True, 401))
        # Found by the audit after 0.5.2: only that host counts, untested.
        check(f"[{kind}]   and a redirect to its path on this host is followed, not a refusal",
              anon.page("/app/local-login/", tool="open_http")[:3],
              (True, 404, "path not served to MCP Apps"))

    # Found by the review of those fixes (after 0.5.2): a redirect to the login page's
    # path on a foreign host was reported as a sign-in refusal (it leaves
    # the application); and a LOGIN_URL Django percent-encodes in Location
    # was not recognized.
    check(f"[{kind}] a redirect to the login path on another host: leaves the application",
          a.page("/app/elsewhere/")[:3], (True, 502, "redirect leaves the application"))
    with override_settings(LOGIN_URL="/konto/anmeldung-ü/"):
        check(f"[{kind}] a LOGIN_URL with a non-ASCII path: still 401",
              anon.page("/app/private/", tool="open_http")[:2], (True, 401))

mw = settings.MIDDLEWARE
# Each route loads Django's middleware when first used (the WSGI pass), and
# each outer client when it first calls (here, before the override): only
# the route sees the settings below. Found by review after 0.5.2: these ran on WSGI only.
for kind in ("WSGI", "ASGI"):
    a, anon = Caller(kind, alice), Caller(kind)
    a.page("/app/who/")
    anon.page("/app/who/", tool="open_http")
    with override_settings(MIDDLEWARE=[*mw,
                                       "django.contrib.auth.middleware.LoginRequiredMiddleware"]):
        check(f"[{kind}] LoginRequiredMiddleware: the caller is signed in, an anonymous "
              f"one is sent to sign in (401)",
              [a.page("/app/who/", tool="lrm_http"), anon.page("/app/who/", tool="lrm_http")[:2]],
              [(False, 200, "user=alice"), (True, 401)])
    # A project without AuthenticationMiddleware: request.user is set directly.
    with override_settings(MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware"]):
        check(f"[{kind}] without AuthenticationMiddleware, request.user is still the caller",
              a.page("/app/who/", tool="noauth_http"), (False, 200, "user=alice"))
        check(f"[{kind}]   and request.auser() too",
              a.page("/app/who-async/", tool="noauth_http"), (False, 200, "auser=alice"))

print("system checks")
found = [m.msg for m in checks.run_checks(include_deployment_checks=True)
         if m.id == "micromcp.W001"]
check("W001 names the open routes and not the guarded ones",
      (len(found) == 1, "'open_http'" in found[0], "'lrm_http'" in found[0],
       "'django_http'" in found[0], "'noauth_http'" in found[0]),
      (True, True, True, False, False))

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
