"""micromcp.django.ninja: Django Ninja operations as tools (docs/design/django.md,
section 14).

Django is configured by this script, which is also the URLconf: one NinjaAPI
mounted at /api/, the app's endpoint at /mcp, and `expose` called on the
app's `mcp` as a project's `mcp.py` would. Each operation answers with what
it saw, so a check reads the operation's own view of the call. Calls go
through Django's test clients: `Client` (the WSGI handler) and `AsyncClient`
(the ASGI handler, on one event loop that runs for the whole script).

What `expose` refuses or decides at registration is checked once, on MCPs of
its own, through the public Python API.

Skips: Django missing or older than 5.2, django-ninja missing or older than
1.6, micromcp being the one-file bundle (no subpackages)."""
import asyncio
import atexit
import copy
import functools
import json
import logging
import os
import pickle
import shutil
import sys
import tempfile
import threading
import types
from typing import List, Optional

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

from micromcp import MCP, META_CAPS, META_VER, PROTOCOL

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


def raised(fn):
    """(exception class name, message) for what `fn()` raises, else (None, "")."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - the caller judges the exception
        return type(e).__name__, str(e)
    return None, ""


TMP = tempfile.mkdtemp(prefix="mm-django-ninja-")
atexit.register(shutil.rmtree, TMP, True)

from django.conf import settings

settings.configure(
    DEBUG=False, SECRET_KEY="k" * 60, ALLOWED_HOSTS=["testserver", "mcp.example.test"],
    USE_TZ=True, USE_X_FORWARDED_HOST=True,
    ROOT_URLCONF=__name__,
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes",
                    "django.contrib.sessions", "micromcp.django"],
    MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware",
                "django.contrib.auth.middleware.AuthenticationMiddleware",
                __name__ + ".acting_as", __name__ + ".refuse_blocked",
                __name__ + ".password_expired", __name__ + ".method_override"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                           "NAME": os.path.join(TMP, "db.sqlite3"),
                           "OPTIONS": {"timeout": 20}}},
    DEFAULT_AUTO_FIELD="django.db.models.AutoField")
django.setup()

try:
    import ninja
except ImportError:
    print("  SKIP  django-ninja is not installed")
    sys.exit(0)
if tuple(int(p) for p in ninja.__version__.split(".")[:2]) < (1, 6):
    print(f"  SKIP  micromcp.django.ninja needs django-ninja 1.6+; found {ninja.__version__}")
    sys.exit(0)

import datetime

from django.contrib.auth import get_user_model, logout
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.cache import SessionStore as CacheStore
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.cache import caches
from django.core.exceptions import BadRequest, PermissionDenied
from django.db import connection, connections
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.test import AsyncClient, Client, override_settings
from django.urls import include, path, re_path, register_converter
from django.utils.decorators import sync_and_async_middleware
from ninja import Body, Field, File, Form, Header, NinjaAPI, Path, Query, Router, Schema
from django.views.decorators.cache import cache_page
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.vary import vary_on_cookie
from ninja.decorators import decorate_view
from ninja.errors import HttpError
from ninja.files import UploadedFile
from ninja.pagination import paginate
from ninja.parser import Parser
from ninja.renderers import JSONRenderer
from ninja.security import (HttpBearer, SessionAuth, django_auth, django_auth_is_staff,
                            django_auth_superuser)
from ninja.throttling import BaseThrottle
from pydantic import ConfigDict, field_serializer, field_validator

from micromcp.django import mcp, staff_required
from micromcp.django.ninja import expose

# The user each X-Acting-As header names: a token middleware's way of
# setting request.user, so the caller is not the session's user. On the
# API's paths only: SWAP["api"] names a user this middleware sets,
# SWAP["deauth"] names users it makes AnonymousUser (a suspended account, a
# missing second factor), and SWAP["urlconf"] is a URLconf it routes with.
# SWAP["otherdb"] names a user it sets as loaded from another database.
USERS: dict = {}
SWAP: dict = {"api": None, "deauth": (), "urlconf": None, "otherdb": None}


@sync_and_async_middleware
def acting_as(get_response):
    def swap(request):
        name = request.headers.get("X-Acting-As")
        if name:
            request.user = USERS[name]
        if not request.path.startswith("/api/"):
            return
        if SWAP["api"]:
            request.user = USERS[SWAP["api"]]
        if SWAP["otherdb"]:
            twin = copy.copy(USERS[SWAP["otherdb"]])
            twin._state = copy.copy(twin._state)
            twin._state.db = "other"
            request.user = twin
        if request.user.get_username() in SWAP["deauth"]:
            request.user = AnonymousUser()
        if SWAP["urlconf"]:
            request.urlconf = SWAP["urlconf"]
    if asyncio.iscoroutinefunction(get_response):
        async def middleware(request):
            swap(request)
            return await get_response(request)
    else:
        def middleware(request):
            swap(request)
            return get_response(request)
    return middleware


@sync_and_async_middleware
def remote_user_header(get_response):
    """What a web server does for RemoteUserMiddleware: REMOTE_USER, here
    from the X-Remote-User header (an ASGI request has no other way). For an
    ASGI request Django's RemoteUserMiddleware reads the Remote-User header
    (HTTP_REMOTE_USER) instead, so that is set too."""
    def put(request):
        if "X-Remote-User" in request.headers:
            request.META["REMOTE_USER"] = request.META["HTTP_REMOTE_USER"] = \
                request.headers["X-Remote-User"]
    if asyncio.iscoroutinefunction(get_response):
        async def middleware(request):
            put(request)
            return await get_response(request)
    else:
        def middleware(request):
            put(request)
            return get_response(request)
    return middleware


def refuse_blocked(get_response):
    """A project middleware that refuses one API path, whoever asks."""
    def middleware(request):
        if request.path == "/api/shop/blocked":
            return JsonResponse({"refused": "by middleware"}, status=403)
        return get_response(request)
    return middleware


def password_expired(get_response):
    """A restriction a project keeps in the session: while the flag is set,
    the API refuses the session's user."""
    def middleware(request):
        if request.path.startswith("/api/") and request.session.get("password_expired"):
            return JsonResponse({"detail": "change your password first"}, status=403)
        return get_response(request)
    return middleware


def method_override(get_response):
    """A method override keyed on a query parameter, which puts the wire
    method back afterwards (so that logs show it)."""
    def middleware(request):
        wire = request.method
        if request.GET.get("mode") == "purge":
            request.method = "DELETE"
        try:
            return get_response(request)
        finally:
            request.method = wire
    return middleware


class Hex:
    """A converter whose URL text is not its value's str()."""
    regex = "[0-9a-f]+"

    def to_python(self, value):
        return int(value, 16)

    def to_url(self, value):
        return format(value, "x")


register_converter(Hex, "hex")


class Faulty:
    """A converter whose to_url fails in a way it should not."""
    regex = "[a-z]+"

    def to_python(self, value):
        return value

    def to_url(self, value):
        raise RuntimeError("secret converter detail")


register_converter(Faulty, "faulty")

# ── the API ──────────────────────────────────────────────────────────────────
BEARER_CALLS: list = []
ASKED: list = []           # the path of every request a Bearer was called for
GATE = {"open": True}


class Bearer(HttpBearer):
    """The API's own auth: reads an HTTP credential a tool call does not have."""

    def __call__(self, request):
        ASKED.append(request.path)
        return super().__call__(request)

    def authenticate(self, request, token):
        BEARER_CALLS.append(token)
        return token


class Gate(BaseThrottle):
    def allow_request(self, request):
        return GATE["open"]

    def wait(self):
        return 7


class Teapot(Exception):
    pass


class Filters(Schema):
    limit: int = Field(10, ge=1, le=100, description="How many to return")
    tags: List[str] = []
    since: Optional[str] = None


class ItemIn(Schema):
    title: str
    price: float = Field(..., gt=0)

    @field_validator("title")
    @classmethod
    def not_taken(cls, v):
        if v == "taken":
            raise ValueError("that title is taken")
        return v


class ItemOut(Schema):
    id: int
    title: str


def seen(request, **more):
    auth = getattr(request, "auth", "unset")
    if hasattr(auth, "get_username"):
        auth = f"user {auth.get_username()}"
    session = getattr(request, "session", None)
    return {"user": request.user.get_username() or "anonymous", "auth": auth,
            "method": request.method, "host": request.get_host(),
            "uri": request.build_absolute_uri(),
            "session": getattr(session, "session_key", None),
            "has_session": hasattr(request, "session"), **more}


api = NinjaAPI(urls_namespace="shop")
shop = Router(tags=["shop"])
staff = Router(tags=["staff"])


@shop.get("/items/{int:item_id}")
def get_item(request, item_id: int, verbose: bool = False,
             q: str = Query(None, description="Search text", min_length=2)):
    """Fetch one item.

    The second paragraph."""
    return seen(request, item_id=item_id, verbose=verbose, q=q)


@shop.get("/files/me", auth=Bearer(), tags=["hidden"])
def my_files(request):
    """Routed before /files/{name}: over HTTP, /files/me is this operation."""
    return {"mine": "the bearer's files"}


@shop.get("/files/{name}")
def get_file(request, name: str, who: str = "nobody"):
    return {"name": name, "who": who}


@shop.get("/hex/{hex:n}")
def get_hex(request, n: int):
    return {"n": n, "path": request.path}


@shop.get("/trail/")
def trail(request):
    return {"path": request.path}


@shop.get("/atomic")
def in_tx(request):
    return {"atomic": connection.in_atomic_block}


@shop.get("/aatomic", tags=["async_tx"])
async def ain_tx(request):
    return {"ran": True}


@shop.get("/whoami", auth=django_auth)
def whoami(request):
    return seen(request)


@shop.get("/staffonly", auth=django_auth_is_staff)
def staff_only(request):
    return seen(request)


@shop.get("/rootonly", auth=django_auth_superuser)
def root_only(request):
    return seen(request)


@shop.get("/either", auth=[django_auth_superuser, django_auth])
def either(request):
    return seen(request)


@shop.post("/session")
def session(request):
    """Reads the session it was given, writes to it, cycles its key, saves it."""
    uid, key = request.session.get("_auth_user_id"), request.session.session_key
    request.session["seen"] = True
    request.session.cycle_key()
    request.session.save()
    return {"uid": uid, "key": key}


@shop.post("/asession")
async def asession(request):
    """The same with the session's async API, and a flush."""
    uid, key = await request.session.aget("_auth_user_id"), request.session.session_key
    await request.session.aset("seen", True)
    await request.session.acycle_key()
    await request.session.asave()
    await request.session.aflush()
    return {"uid": uid, "key": key}


@shop.post("/logout", auth=django_auth)
def log_out(request):
    logout(request)
    return {"logged_out": True}


@shop.post("/touch", auth=django_auth)
def touch(request):
    """An unsafe method behind a session class: Ninja checks CSRF for it."""
    return seen(request)


@shop.get("/docs/{path:name}")
def doc(request, name: str):
    return {"doc": name}


@shop.get("/bearer", auth=Bearer(), tags=["token"])
def bearer(request):
    return seen(request)


@shop.post("/bpost", auth=Bearer(), tags=["token"])
def bpost(request):
    return seen(request)


@shop.get("/abearer", auth=Bearer(), tags=["token"])
async def abearer(request):
    return {"auth": request.auth}


@shop.get("/mixed", auth=[django_auth, Bearer()], tags=["token"], operation_id="mixed_auth")
def mixed_auth(request):
    return seen(request)


NESTED: dict = {}


@shop.get("/nest", auth=Bearer(), tags=["token"])
def nest(request, again: bool = False):
    """Makes a request of its own to itself, in process, without a key."""
    out = {"auth": request.auth}
    if again:
        r = Client(raise_request_exception=False).get("/api/shop/nest")
        out["nested"] = r.status_code
    return out


@shop.get("/anest", auth=Bearer(), tags=["token"])
async def anest(request, spawn: bool = False):
    """Starts a task that makes a request to it after the call has ended."""
    if spawn:
        def get():
            return Client(raise_request_exception=False).get("/api/shop/anest").status_code

        async def later():
            # In the call's context, as a task started in it has; the request
            # itself goes through a worker thread (which copies the context),
            # since the call's own executor is gone by then on WSGI.
            await NESTED["go"].wait()
            return await asyncio.to_thread(get)
        NESTED["task"] = asyncio.run_coroutine_threadsafe(later(), LOOP.loop)
    return {"auth": request.auth}


@shop.get("/awho", auth=django_auth, tags=["token"])
async def awho(request):
    """An async operation written for Django 5: auser() and resolver_match."""
    user = await request.auser()
    return {**seen(request), "auser": user.get_username(),
            "route": request.resolver_match.url_name}


@shop.get("/public")
def public(request):
    return seen(request)


@shop.get("/search")
def search(request, filters: Query[Filters]):
    return {"filters": filters.dict()}


@shop.get("/alias")
def aliased(request, term: str = Query(..., alias="search-term")):
    return {"term": term}


@shop.post("/items", response={201: ItemOut})
def create_item(request, item: ItemIn):
    return 201, {"id": 7, "title": item.title}


# PUT and DELETE share the GET's route: an /items/{item_id} beside it would
# never be reached over HTTP (Django matches items/<int:item_id> first).
@shop.put("/items/{int:item_id}")
async def put_item(request, item_id: int, item: ItemIn, note: str = Body("none")):
    users = await get_user_model().objects.acount()
    return {"id": item_id, "title": item.title, "note": note, "users": users}


@shop.delete("/items/{int:item_id}", response={204: None})
def delete_item(request, item_id: int):
    return 204, None


@shop.get("/page", response=List[ItemOut])
@paginate
def page(request, kind: str = "a"):
    return [{"id": i, "title": kind} for i in range(30)]


@shop.get("/count", operation_id="userCount")
def count(request):
    return {"users": get_user_model().objects.count()}


@shop.get("/missing")
def missing(request):
    raise HttpError(404, "no such item")


@shop.get("/teapot")
def teapot(request):
    raise Teapot


@shop.get("/boom")
def boom(request):
    raise RuntimeError("secret detail")


@shop.get("/gated", throttle=Gate())
def gated(request):
    return {"ok": True}


@shop.api_operation(["HEAD"], "/plain")
def plain_head(request):
    return HttpResponse("hello", content_type="text/plain")


@shop.get("/plain")
def plain(request):
    return HttpResponse("hello", content_type="text/plain")


@shop.get("/png")
def png(request):
    return HttpResponse(b"\x89PNG", content_type="image/png")


@shop.get("/nan")
def nan(request):
    return HttpResponse('{"x": NaN}', content_type="application/json")


@shop.get("/moved")
def moved(request):
    return HttpResponseRedirect("/elsewhere")


class Text(Schema):
    body: str


@shop.post("/echo")
def echo(request, t: Text):
    return {"bytes": len(request.body), "body": t.body}


@shop.get("/badcs")
def badcs(request):
    return HttpResponse(b"x", content_type="text/plain; charset=no-such-charset")


@shop.get("/latin")
def latin(request):
    return HttpResponse('{"a": "caf\xe9"}'.encode("latin-1"),
                        content_type="application/json; charset=latin-1")


@shop.post("/form")
def form(request, name: str = Form(...), n: int = Form(1)):
    return {"name": name, "n": n}


@shop.get("/agent")
def agent(request, ua: Optional[str] = Header(None, alias="User-Agent")):
    return {"ua": ua}


@shop.get("/shadowed")
def shadowed(request):
    return {"ninja": True}


@shop.get("/blocked")
def blocked(request):
    return {"reached": True}


@shop.get("/denied")
def denied(request):
    raise PermissionDenied("secret detail")


@shop.get("/bad")
def bad(request):
    raise BadRequest("secret detail")


@shop.get("/cookies")
def cookies(request):
    return {"cookies": dict(request.COOKIES),
            "authorization": request.headers.get("Authorization")}


@shop.get("/faulty/{faulty:x}")
def faulty(request, x: str):
    return {"x": x}


PURGED: list = []


@shop.get("/records/{int:rid}")
def read_record(request, rid: int, mode: str = "plain"):
    return {"read": rid}


@shop.delete("/records/{int:rid}", tags=["hidden"])
def purge_record(request, rid: int):
    """Not exposed: the same PathView as read_record."""
    PURGED.append(rid)
    return {"purged": rid}


@shop.get("/inbox", auth=django_auth)
@decorate_view(vary_on_cookie, cache_page(600))
def inbox(request):
    """Cached per Cookie header, as a project caches a per-user page."""
    return {"owner": request.user.get_username()}


@staff.get("/audit")
def audit(request):
    return seen(request)


def superuser_view(run):
    """A view-mode decorator, as a project writes a permission check."""
    def view(request, *args, **kwargs):
        if not request.user.is_superuser:
            return JsonResponse({"detail": "superusers only"}, status=403)
        return run(request, *args, **kwargs)
    return view


guarded = Router(tags=["shop"])
guarded.add_decorator(superuser_view, mode="view")


@guarded.get("/report")
def report(request):
    return {"report": "for superusers"}


@api.exception_handler(Teapot)
def on_teapot(request, exc):
    return api.create_response(request, {"brew": "tea"}, status=409)


org = Router(tags=["shop"])


@org.get("/members")
def members(request):
    return {"path": request.path}


api.add_router("/shop", shop)
api.add_router("/staff", staff)
api.add_router("/org/{int:org}", org)
api.add_router("/guarded", guarded)

# An API mounted under a URL with a parameter of its own.
tenants = NinjaAPI(urls_namespace="tenants")


@tenants.get("/items", tags=["tenant"])
def tenant_items(request, tenant: str = Path(...)):
    return {"tenant": tenant, "path": request.path,
            "kwargs": request.resolver_match.kwargs}


@tenants.get("/all", tags=["tenant"])
def tenant_all(request):
    return {"path": request.path}


# One mounted under a str parameter, which takes spaces and any letter.
places = NinjaAPI(urls_namespace="places")


@places.get("/where/{name}", tags=["place"])
def where(request, name: str, place: str = Path(...)):
    return {"place": place, "name": name, "path": request.path,
            "kwargs": request.resolver_match.kwargs}


# One the URLconf does not have.
loose = NinjaAPI(urls_namespace="loose")
loose.get("/x", tags=["loose"], operation_id="loose_x")(lambda request: {"reached": True})

# Operations that cannot be tools, and names that collide.
odd = NinjaAPI(urls_namespace="odd")
left, right = Router(tags=["twins"]), Router(tags=["twins"])


@odd.post("/upload", tags=["files"])
def upload(request, file: UploadedFile = File(...)):
    return {}


@odd.get("/keyed", tags=["headers"])
def keyed(request, key: str = Header(..., alias="X-Key")):
    return {}


@odd.get("/mine", tags=["mine"])
def mine(request, x: str = Query("", alias="_mcp_caller")):
    return {}


@odd.get("/fine", tags=["files", "headers"])
def fine(request):
    return {}


@left.get("/a")
def twin(request):
    return {}


@right.get("/b")
def twin(request):  # noqa: F811 - the same name on purpose
    return {}


@odd.get("/dotted", tags=["dotted"], operation_id="items.list")
def dotted(request):
    return {}


@odd.get("/bearer", tags=["bearer"], auth=Bearer())
def odd_bearer(request):
    return {}


class MySession(SessionAuth):
    pass


@odd.get("/mixed", tags=["mixed"], auth=[django_auth, MySession()])
def mixed(request):
    return {}


@odd.get("/sync_auth", tags=["sync_auth"], auth=django_auth)
def sync_auth(request):
    return {}


@odd.get("/dup", tags=["dup"])
def dup_first(request):
    return {}


@odd.get("/dup", tags=["dup2"])
def dup_second(request):
    """Declared second for GET /dup: Ninja never runs it."""
    return {}


org_clash = Router(tags=["clash"])


@org_clash.get("/x")
def clash(request, org: str = "q"):
    return {}


dup_a, dup_b = Router(tags=["dupr"]), Router(tags=["dupr"])
dup_a.get("/x", operation_id="dupr_first")(lambda request: {})
dup_b.get("/x", operation_id="dupr_second")(lambda request: {})
dup_b.post("/x", operation_id="dupr_post")(lambda request: {})

odd.add_router("/left", left)
odd.add_router("/right", right)
odd.add_router("/org/{org}", org_clash)
odd.add_router("/same", dup_a)
odd.add_router("/same", dup_b)


class Seconds(Schema):
    model_config = ConfigDict(ser_json_timedelta="float")
    td: datetime.timedelta


class AsText(Schema):
    n: int

    @field_serializer("n", when_used="json")
    def as_text(self, v):
        return str(v)


class Pattern(Schema):
    m: dict[str, int] = Field(..., min_length=1)


outs = NinjaAPI(urls_namespace="outs")
outs.get("/td", response=Seconds, operation_id="td", tags=["o"])(lambda request: {"td": 1})
outs.get("/ser", response=AsText, operation_id="ser", tags=["o"])(lambda request: {"n": 1})
outs.get("/pat", response=Pattern, operation_id="pat", tags=["o"])(lambda request: {})
outs.get("/ok", response=ItemOut, operation_id="ok", tags=["o"])(lambda request: {})


def token_for(user):
    if user.get_username() == "sam":
        raise RuntimeError("secret detail")
    return None if user.get_username() == "denied" else f"token for {user.get_username()}"


async def atoken_for(user):
    return None if user.get_username() == "denied" else f"async token for {user.get_username()}"


SHOP = expose(mcp, api, tags=["shop"])
STAFF = expose(mcp, api, tags=["staff"], prefix="staff_", guards=[staff_required])
TOKEN = expose(mcp, api, operations=["bearer", "bpost", "mixed_auth", "my_files", "nest"],
               prefix="tok_", auth=token_for)
ATOKEN = expose(mcp, api, operations=["abearer", "awho", "anest"], prefix="atok_",
                auth=atoken_for)
AWHO = expose(mcp, api, operations=["awho", "ain_tx"])
TENANT = expose(mcp, tenants, tags=["tenant"])
PLACES = expose(mcp, places, tags=["place"])
LOOSE = expose(mcp, loose, tags=["loose"])


PROJECT = {"hits": 0}       # how often a view of the project (not an operation) ran


def project_view(request):
    PROJECT["hits"] += 1
    return JsonResponse({"project": True})


def _path_view(api, name):
    for router in api._get_bound_routers():
        for path_view in router.path_operations.values():
            if any(op.view_func.__name__ == name for op in path_view.operations):
                return path_view


# A project view that claims to wrap the Ninja view of get_file
# (functools.update_wrapper sets __wrapped__) and never calls it.
impostor = functools.update_wrapper(
    lambda request, name: project_view(request), _path_view(api, "get_file").get_view())

# An API whose URL patterns the project wraps: one in Django's csrf_exempt,
# one in a decorator of its own that calls through.
wrapped = NinjaAPI(urls_namespace="wrapped")
WRAPPED: list = []          # the operations of `wrapped` that ran, and the wrapper


@wrapped.get("/c", tags=["wrapped"])
def wrapped_csrf(request):
    WRAPPED.append("wrapped_csrf")
    return {"ran": True}


@wrapped.get("/d", tags=["wrapped"])
def wrapped_deco(request):
    WRAPPED.append("wrapped_deco")
    return {"ran": True}


WRAPPED_TOOLS = expose(mcp, wrapped, tags=["wrapped"])


def calls_through(view):
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        WRAPPED.append("wrapper")
        return view(request, *args, **kwargs)
    return wrapper


def wrapped_urls():
    patterns, app, namespace = wrapped.urls
    for pattern in patterns:
        if str(pattern.pattern) == "c":
            pattern.callback = csrf_exempt(pattern.callback)
        elif str(pattern.pattern) == "d":
            pattern.callback = calls_through(pattern.callback)
    return patterns, app, namespace


# Another URLconf, which a middleware may route the API's paths with.
ALT = types.ModuleType("ninja_alt_urls")
ALT.urlpatterns = [path("api/shop/public", project_view)]
sys.modules[ALT.__name__] = ALT

# Project routes listed before the APIs win for their paths, over HTTP.
urlpatterns = [path("api/shop/shadowed", project_view),
               path("api/shop/docs/internal/", project_view),
               path("t/internal/api/items", project_view),
               re_path(r"^api/shop/files/(?P<name>legacy-.*)$", impostor),
               path("api/", api.urls), path("w/", wrapped_urls()),
               path("t/<slug:tenant>/api/", tenants.urls),
               path("p/<str:place>/api/", places.urls),
               path("", include("micromcp.django.urls"))]


# ── clients ──────────────────────────────────────────────────────────────────
class ServerLoop:
    """One event loop for every ASGI request, as an ASGI server has."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(60)


LOGGED: list = []          # micromcp.django
DJANGO_LOGGED: list = []   # django.request, its errors (what a server's request logs)


class _Collect(logging.Handler):
    def __init__(self, into, level=logging.NOTSET):
        super().__init__(level)
        self.into = into

    def emit(self, record):
        self.into.append(record)


for _name, _into, _level in (("micromcp.django", LOGGED, logging.NOTSET),
                             ("django.request", DJANGO_LOGGED, logging.ERROR)):
    logging.getLogger(_name).addHandler(_Collect(_into, _level))
    logging.getLogger(_name).propagate = False

LOOP = ServerLoop()
# The host the MCP requests arrive for: not the test clients' own default, so
# a request that merely has a default host shows.
HOST = {"X-Forwarded-Host": "mcp.example.test"}


class Caller:
    def __init__(self, kind, user=None, script=""):
        """`script`: the project is served under this prefix (SCRIPT_NAME,
        or ASGI's root_path)."""
        self.kind, self.extra = kind, {}
        self.path = "/mcp" if kind == "WSGI" else script + "/mcp"   # ASGI's path has it
        if kind == "WSGI":
            self.c = Client(raise_request_exception=False,
                            SCRIPT_NAME=script.encode().decode("iso-8859-1"))
            if user is not None:
                self.c.force_login(user)
        else:
            self.c = AsyncClient(raise_request_exception=False, root_path=script)
            if user is not None:
                LOOP.run(self.c.aforce_login(user))

    def rpc(self, method, params=None):
        params = {**(params or {}), "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}
        headers = {**HOST, **self.extra, "Accept": "application/json",
                   "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
        if params.get("name"):
            headers["Mcp-Name"] = params["name"]
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if self.kind == "WSGI":
            resp = self.c.generic("POST", self.path, data=raw, content_type="application/json",
                                  headers=headers)
        else:
            resp = LOOP.run(self.c.generic("POST", self.path, data=raw,
                                           content_type="application/json", headers=headers))
        try:
            return json.loads(resp.content)
        except ValueError:      # not the endpoint's answer: Django's own error page
            return {"error": {"code": ("HTTP", resp.status_code)}}

    def call(self, tool, args=None):
        """(structuredContent or text, isError) of a tools/call, or the
        JSON-RPC error as ("error", code)."""
        body = self.rpc("tools/call", {"name": tool, "arguments": args or {}})
        if "error" in body:
            return "error", body["error"]["code"]
        res = body["result"]
        content = res.get("content") or [{}]
        return res.get("structuredContent", content[0].get("text")), bool(res.get("isError"))

    def user(self, tool):
        """The user a tool's operation saw, else its result."""
        got = self.call(tool)
        return got[0]["user"] if isinstance(got[0], dict) else got

    def tools(self):
        return {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}

    def http_get(self, path):
        """The status of a plain GET of `path` with this caller's cookies."""
        if self.kind == "WSGI":
            return self.c.get(path).status_code
        return LOOP.run(self.c.get(path)).status_code

    def session_key(self):
        cookie = self.c.cookies.get("sessionid")
        return cookie.value if cookie else None


# ── registration, once ───────────────────────────────────────────────────────
def registration():
    print("which operations become tools")
    check("expose returns the tool names in the API's order", SHOP,
          ["get_item", "put_item", "delete_item", "get_file", "get_hex", "trail", "in_tx",
           "whoami", "staff_only", "root_only", "either", "session", "asession", "log_out", "touch",
           "doc",
           "public", "search",
           "aliased", "create_item", "page", "userCount", "missing", "teapot", "boom", "gated",
           "plain_head", "plain", "png", "nan", "moved", "echo", "badcs", "latin", "form", "agent",
           "shadowed", "blocked", "denied", "bad", "cookies", "faulty", "read_record", "inbox",
           "members", "report"])
    check("prefix= goes before each name", (STAFF, TOKEN),
          (["staff_audit"], ["tok_my_files", "tok_bearer", "tok_bpost", "tok_mixed_auth", "tok_nest"]))
    m = MCP("pick", "1")
    check("operations= picks by function name and by operation_id",
          expose(m, api, operations=["userCount", "public"]), ["public", "userCount"])
    check("exclude= leaves out what tags= chose",
          expose(MCP("x", "1"), odd, tags=["files"], exclude=["upload"]), ["fine"])
    # Found by the second review of the Ninja adapter: a misspelled name was
    # ignored, and exposed what it meant to leave out.
    check("a name in exclude= the API does not have: ValueError",
          raised(lambda: expose(MCP("x", "1"), odd, tags=["files"], exclude=["uplaod"])),
          ("ValueError", "the API has no operation named 'uplaod'"))
    check("neither tags= nor operations=: TypeError",
          raised(lambda: expose(MCP("x", "1"), api))[0], "TypeError")
    check("tags= given a str: TypeError",
          raised(lambda: expose(MCP("x", "1"), api, tags="shop"))[0], "TypeError")
    check("an operation name the API does not have: ValueError",
          raised(lambda: expose(MCP("x", "1"), api, operations=["nope"])),
          ("ValueError", "the API has no operation named 'nope'"))
    check("two chosen operations with one name: ValueError",
          raised(lambda: expose(MCP("x", "1"), odd, tags=["twins"]))[0], "ValueError")
    kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=["files"]))
    check("a file upload cannot be a tool, and the error says how to leave it out",
          (kind, "uploaded file" in text, "exclude=['upload']" in text),
          ("ValueError", True, True))
    kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=["headers"]))
    check("an operation that requires a header cannot be a tool",
          (kind, "'X-Key'" in text), ("ValueError", True))
    check("nor can one with a parameter named as the handler's own",
          raised(lambda: expose(MCP("x", "1"), odd, tags=["mine"]))[0], "ValueError")
    # Found by review of 95c2a09: a router prefix's path parameter the
    # operation does not declare was left empty in the URL.
    kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=["clash"]))
    check("nor one whose router prefix has a path parameter named as one of its own",
          (kind, "router prefix" in text), ("ValueError", True))
    # Found by the third review of the Ninja adapter: a path and method
    # declared twice made a tool of the second, which Ninja never runs.
    kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=["dup2"]))
    check("nor the second of two operations with one path and method; the first may be",
          (kind, "Ninja never runs it for GET" in text,
           expose(MCP("x", "1"), odd, tags=["dup"])), ("ValueError", True, ["dup_first"]))
    # Found by the fourth review of the Ninja adapter: the same route on two
    # routers (two PathViews) registered a tool for the second, whose every
    # call was a 404: Django routes every request for the URL to the first.
    got = [raised(lambda n=n: expose(MCP("x", "1"), odd, operations=[n]))
           for n in ("dupr_second", "dupr_post")]
    check("nor an operation of a route an earlier router of the API declares too (any "
          "method); the earlier one may be",
          ([(k, "Django never routes a request to it" in t) for k, t in got],
           expose(MCP("x", "1"), odd, operations=["dupr_first"])),
          ([("ValueError", True)] * 2, ["dupr_first"]))

    print("auth callbacks")
    # Found by review of 95c2a09: every auth callback became login_required,
    # so a staff-only or API-key operation was open to any logged-in caller.
    for tag, cls in (("bearer", "Bearer"), ("mixed", "MySession")):
        kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=[tag]))
        check(f"a callback that is not one of Ninja's session classes ({cls}) is a "
              f"ValueError naming it and the operation",
              (kind, f"callback {cls} " in text, f"'odd_{tag}'" in text or f"'{tag}'" in text),
              ("ValueError", True, True))
    # Found by the second review of the Ninja adapter: guards= alone unlocked
    # such an operation, and the call then had no request.auth it could use.
    kind, text = raised(lambda: expose(MCP("x", "1"), odd, tags=["bearer"],
                                       guards=[staff_required]))
    check("guards= alone does not unlock it: the ValueError says to pass auth=",
          (kind, "Pass auth=" in text), ("ValueError", True))
    check("auth= does, for a single key class and for a list mixing one with a session "
          "class", (expose(MCP("x", "1"), odd, tags=["bearer"], auth=token_for),
                    expose(MCP("x", "1"), odd, tags=["mixed"], auth=token_for)),
          (["odd_bearer"], ["mixed"]))
    # Found by the second review of the Ninja adapter: NinjaAPI(auth=[])
    # gives every operation the callback [].
    empty = NinjaAPI(urls_namespace="empty", auth=[])
    empty.get("/x", tags=["t"], operation_id="x")(lambda request: {})
    kind, text = raised(lambda: expose(MCP("x", "1"), empty, tags=["t"], auth=token_for))
    check("an auth callback that is not callable: ValueError",
          (kind, "not callable" in text), ("ValueError", True))

    # Found by the third review of the Ninja adapter: a wrapped callback
    # could not be copied (RecursionError), pickled, or found by equality.
    keyed = NinjaAPI(urls_namespace="keyed")
    original = Bearer()
    keyed.get("/k", tags=["t"], operation_id="k", auth=original)(lambda request: {})
    expose(MCP("x", "1"), keyed, tags=["t"], auth=token_for)
    op = keyed._get_bound_routers()[0].path_operations["/k"].operations[0]
    wrapped = op.auth_callbacks[0]
    check("a wrapped callback is equal to the callback, hashes as it does, and is found in "
          "its list", (wrapped is not original, wrapped == original, original == wrapped,
                       hash(wrapped) == hash(original), original in op.auth_callbacks),
          (True, True, True, True, True))
    check("a copy, a deep copy and a pickle of it are the callback, unwrapped; so is a deep "
          "copy of the operation's",
          [raised(fn)[0] or type(fn()).__name__ for fn in (
              lambda: copy.copy(wrapped), lambda: copy.deepcopy(wrapped),
              lambda: pickle.loads(pickle.dumps(wrapped)),
              lambda: copy.deepcopy(op).auth_callbacks[0])],
          ["Bearer"] * 4)

    async def async_auth(user):
        return user
    check("an async auth= on a sync operation it applies to: TypeError at expose",
          raised(lambda: expose(MCP("x", "1"), odd, tags=["bearer"], auth=async_auth))[0],
          "TypeError")

    print("what expose refuses, before registering anything")
    m = MCP("x", "1")
    kind, text = raised(lambda: expose(m, odd, tags=["fine", "dotted"]))
    check("an operation_id that is not a tool name is a ValueError naming the operation",
          (kind, "'items.list'" in text, "operation_id" in text, "exclude=" in text, list(m.tools)),
          ("ValueError", True, True, True, []))
    m = MCP("x", "1")
    m.tool(lambda: None, name="userCount")
    kind, text = raised(lambda: expose(m, api, operations=["public", "userCount"]))
    check("a name already registered: ValueError, and the operations before it are not "
          "registered", (kind, "already registered" in text, list(m.tools)),
          ("ValueError", True, ["userCount"]))
    for what, other in (("parser", NinjaAPI(urls_namespace="p", parser=type("P", (Parser,), {})())),
                        ("renderer", NinjaAPI(urls_namespace="r",
                                              renderer=type("R", (JSONRenderer,), {})()))):
        other.get("/x", tags=["t"], operation_id="x")(lambda request: {})
        kind, text = raised(lambda: expose(MCP("x", "1"), other, tags=["t"]))
        check(f"an API with its own {what}: ValueError", (kind, f"own {what}" in text),
              ("ValueError", True))
    try:
        from ninja.streaming import SSE
    except ImportError:
        print("  SKIP  this django-ninja has no streaming responses")
    else:
        streams = NinjaAPI(urls_namespace="streams")

        @streams.get("/feed", response=SSE[ItemOut], tags=["s"])
        def feed(request):
            yield {"id": 1, "title": "a"}
        check("an operation that streams cannot be a tool",
              raised(lambda: expose(MCP("x", "1"), streams, tags=["s"]))[0], "ValueError")

    late = NinjaAPI(urls_namespace="late")
    late.get("/first", tags=["t"], operation_id="first")(lambda request: {})
    expose(MCP("x", "1"), late, tags=["t"])
    check("the API takes no more routers once exposed, as after its first request",
          raised(lambda: late.add_router("/more", Router()))[0], "ConfigError")

    print("the API over HTTP is unchanged")
    http = Client(raise_request_exception=False)
    check("an operation that declares auth still asks for its own credential",
          (http.get("/api/shop/bearer").status_code,
           http.get("/api/shop/bearer", headers={"Authorization": "Bearer t0"}).json()["auth"],
           http.get("/api/shop/abearer", headers={"Authorization": "Bearer t1"}).json()["auth"]),
          (401, "t0", "t1"))
    # The hook expose gives the PathView of an exposed operation (fourth
    # review): Ninja's own dispatch is unchanged for every other request.
    del PURGED[:]
    pv = _path_view(api, "read_record")
    check("a PathView an exposed operation belongs to dispatches every method as before, "
          "a deep copy of it too",
          (http.delete("/api/shop/records/3").json(), PURGED,
           http.get("/api/shop/records/3").json(),
           [op.view_func.__name__ for op in (
               copy.deepcopy(pv)._find_operation(types.SimpleNamespace(method=m))
               for m in ("GET", "DELETE"))]),
          ({"purged": 3}, [3], {"read": 3}, ["read_record", "purge_record"]))
    doc = http.get("/api/openapi.json").json()
    check("the OpenAPI document still names each operation's security scheme",
          (sorted(doc["components"]["securitySchemes"]),
           doc["paths"]["/api/shop/bearer"]["get"]["security"],
           doc["paths"]["/api/shop/mixed"]["get"]["security"]),
          (["Bearer", "SessionAuth", "SessionAuthIsStaff", "SessionAuthSuperUser"],
           [{"Bearer": []}], [{"SessionAuth": []}, {"Bearer": []}]))

    print("what a tool says about itself")
    t = mcp.tools
    check("path and query parameters, flat, with Ninja's constraints",
          t["get_item"]["inputSchema"],
          {"type": "object", "additionalProperties": False, "required": ["item_id"],
           "properties": {
               "item_id": {"title": "Item Id", "type": "integer"},
               "verbose": {"default": False, "title": "Verbose", "type": "boolean"},
               "q": {"default": None, "description": "Search text", "minLength": 2,
                     "title": "Q", "type": "string"}}})
    check("a Query[Schema] parameter is its fields, as the query string has them",
          (sorted(t["search"]["inputSchema"]["properties"]),
           t["search"]["inputSchema"]["properties"]["limit"]["maximum"],
           "required" in t["search"]["inputSchema"]),
          (["limit", "since", "tags"], 100, False))
    check("a query alias is the argument's name",
          (list(t["aliased"]["inputSchema"]["properties"]),
           t["aliased"]["inputSchema"]["required"]), (["search-term"], ["search-term"]))
    check("a body parameter keeps its name, its schema in $defs",
          (t["create_item"]["inputSchema"]["properties"],
           t["create_item"]["inputSchema"]["required"],
           list(t["create_item"]["inputSchema"]["$defs"])),
          ({"item": {"$ref": "#/$defs/ItemIn"}}, ["item"], ["ItemIn"]))
    check("path, body and a second body parameter side by side",
          (sorted(t["put_item"]["inputSchema"]["properties"]),
           t["put_item"]["inputSchema"]["required"]),
          (["item", "item_id", "note"], ["item_id", "item"]))
    check("pagination's parameters are arguments",
          sorted(t["page"]["inputSchema"]["properties"]), ["kind", "limit", "offset"])
    check("an optional header is not an argument",
          t["agent"]["inputSchema"]["properties"], {})
    check("description and title come from the operation",
          (t["get_item"]["description"], t["get_item"]["title"]),
          ("Fetch one item.\n\nThe second paragraph.", "Get Item"))
    check("GET is read-only, PUT idempotent, DELETE destructive, POST says nothing",
          [t[n].get("annotations") for n in ("get_item", "put_item", "delete_item",
                                             "create_item")],
          [{"readOnlyHint": True}, {"idempotentHint": True},
           {"destructiveHint": True, "idempotentHint": True}, None])
    # Found by review of 95c2a09: a published outputSchema turned an
    # operation's own HttpResponse (text, empty, a list) into an error.
    check("no outputSchema by default", "outputSchema" in t["create_item"], False)
    m = MCP("out", "1")
    expose(m, api, operations=["create_item", "page", "get_item"], output_schemas=True)
    check("output_schemas=True: one success response that is an object is the outputSchema",
          (m.tools["create_item"]["outputSchema"]["required"],
           sorted(m.tools["page"]["outputSchema"]["properties"]),
           "outputSchema" in m.tools["get_item"]),
          (["id", "title"], ["count", "items"], False))
    m = MCP("out", "1")
    check("but none where Ninja's encoding is not what the schema says, or the server "
          "refuses the schema (minProperties)",
          (expose(m, outs, tags=["o"], output_schemas=True),
           [n for n in m.tools if "outputSchema" in m.tools[n]]),
          (["td", "ser", "pat", "ok"], ["ok"]))


# ── calls, on each transport ─────────────────────────────────────────────────
def calls(kind, users):
    def ok(label, got, want):
        return check(f"[{kind}] {label}", got, want)

    anon, alice = Caller(kind), Caller(kind, users["alice"])
    sam, denied = Caller(kind, users["sam"]), Caller(kind, users["denied"])
    root = Caller(kind, users["root"])

    print(f"[{kind}] who the operation sees")
    got, err = alice.call("get_item", {"item_id": 3, "verbose": True, "q": "ab"})
    ok("arguments arrive as path and query parameters",
       (err, got["item_id"], got["verbose"], got["q"], got["method"]),
       (False, 3, True, "ab", "GET"))
    ok("request.user is the MCP caller", got["user"], "alice")
    ok("the request stands at the API's address on the MCP request's host",
       (got["host"], got["uri"]),
       ("mcp.example.test", "http://mcp.example.test/api/shop/items/3?verbose=true&q=ab"))
    ok("an operation without auth: an anonymous caller is AnonymousUser, auth unset",
       [anon.call("public")[0][k] for k in ("user", "auth")], ["anonymous", "unset"])

    # Found by review of 95c2a09 (a token caller got a browser's session),
    # then by the third review of the Ninja adapter: forwarding even the
    # caller's own session made two SessionStores of one key, so a write or
    # a logout in the operation was lost or ended the MCP request in a 400.
    # Then by the fourth: a new, empty session let through a call that a
    # restriction kept in the caller's session refuses over HTTP.
    uid = str(users["alice"].pk)

    def stored(engine, client):
        """The caller's session as its storage holds it, byte for byte."""
        key = client.session_key()
        if engine == "db":
            return Session.objects.get(session_key=key).session_data
        if engine == "cache":
            return pickle.dumps(caches["default"].get(CacheStore(key).cache_key))
        return key                      # signed_cookies: the cookie is the session

    for engine, every in (("db", False), ("db", True), ("cache", False), ("cache", True),
                          ("signed_cookies", False)):
        with override_settings(SESSION_ENGINE="django.contrib.sessions.backends." + engine,
                               SESSION_SAVE_EVERY_REQUEST=every):
            owner = Caller(kind, users["alice"])
            key, before = owner.session_key(), stored(engine, owner)
            got = (owner.call("session"), owner.call("asession"), owner.call("log_out"))
            ok(f"the caller's own session ({engine}{', saved every request' if every else ''})"
               f" is the operation's, as a read-only copy: same key, same contents; what it "
               f"writes, a cycled key, a flush, a logout are not kept, and the session is "
               f"byte for byte as it was",
               (got, owner.session_key() == key, stored(engine, owner) == before,
                owner.user("whoami")),
               ((({"uid": uid, "key": key}, False),) * 2 + (({"logged_out": True}, False),),
                True, True, "alice"))
    key = alice.session_key()
    tok = Caller(kind)
    tok.extra = {"X-Acting-As": "alice"}
    alice.extra = {"X-Acting-As": "sam"}
    ok("a caller without a session (a token), and a caller whose session is another "
       "user's, get a new, empty one",
       (tok.call("session"), alice.call("session")),
       (({"uid": None, "key": None}, False),) * 2)
    alice.extra = {}
    store = SessionStore(key)
    store["password_expired"] = True
    store.save()
    try:
        got = (alice.call("public"), alice.http_get("/api/shop/public"), tok.user("public"))
    finally:
        store = SessionStore(key)
        del store["password_expired"]
        store.save()
    ok("a restriction a middleware keeps in the caller's session applies, as over HTTP; "
       "not to a caller who is the same user without that session",
       got, (('403 Forbidden: {"detail": "change your password first"}', True), 403, "alice"))
    with override_settings(MIDDLEWARE=[]):
        got = anon.call("public")[0]
    ok("a project without SessionMiddleware: the request has no session, as over HTTP",
       (got["has_session"], got["user"]), (False, "anonymous"))

    # Changed by the fourth review of the Ninja adapter: no cookie at all made
    # every call the same client to a cache that varies on Cookie.
    alice.c.cookies["other"] = "1"
    alice.extra = {"Authorization": "Basic eDp5"}
    first, second = alice.call("cookies")[0], alice.call("cookies")[0]
    values = [c["cookies"].get("micromcp_ninja_call", "") for c in (first, second)]
    ok("one cookie is sent, the adapter's own, with a new value every call; none of the "
       "caller's, and no Authorization header",
       (list(first["cookies"]), list(second["cookies"]), first["authorization"],
        len(values[0]) >= 40, values[0] != values[1]),
       (["micromcp_ninja_call"], ["micromcp_ninja_call"], None, True, True))
    alice.extra = {}
    del alice.c.cookies["other"]

    # Found by the fourth review of the Ninja adapter: the stand-in request
    # had no cookie, and the caller was read without touching the session,
    # so the answer did not vary on Cookie: a cache served alice's answer to
    # sam's call and to an anonymous browser.
    site_cache = ["django.middleware.cache.UpdateCacheMiddleware", *settings.MIDDLEWARE,
                  "django.middleware.cache.FetchFromCacheMiddleware"]
    got = []
    with override_settings(MIDDLEWARE=site_cache, CACHE_MIDDLEWARE_SECONDS=600):
        for tool, where in (("whoami", "/api/shop/whoami"), ("inbox", "/api/shop/inbox")):
            caches["default"].clear()
            got.append((alice.user(tool) if tool == "whoami" else alice.call(tool)[0]["owner"],
                        sam.user(tool) if tool == "whoami" else sam.call(tool)[0]["owner"],
                        Client().get(where).status_code))
    ok("a site-wide cache, and a per-operation cache_page varying on Cookie: each caller "
       "gets their own answer, and an anonymous browser what it gets with no call made",
       got, [("alice", "sam", 401)] * 2)

    # Found by the third review of the Ninja adapter: RemoteUserMiddleware
    # saw no REMOTE_USER on the operation's request and logged the caller's
    # browser session out on every call. Now that request has no remote user
    # and no session of the caller's: the middleware de-authenticates it, so
    # the call fails closed (Ninja's 401, or AnonymousUser), and the browser's
    # session is untouched. (Copying REMOTE_USER made it a 500: Django's
    # RemoteUserMiddleware then reads the login's backend from the session.)
    with override_settings(
            MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware",
                        "django.contrib.auth.middleware.AuthenticationMiddleware",
                        __name__ + ".remote_user_header",
                        "django.contrib.auth.middleware.RemoteUserMiddleware"],
            AUTHENTICATION_BACKENDS=["django.contrib.auth.backends.RemoteUserBackend"]):
        remote = Caller(kind)
        remote.extra = {"X-Remote-User": "alice"}
        remote.rpc("tools/list")            # the server logs alice in: a session
        key = remote.session_key()
        del DJANGO_LOGGED[:]
        got = (remote.call("whoami"), remote.user("public"))
        ok("RemoteUserMiddleware: the operation's request is de-authenticated (Ninja's 401, "
           "or AnonymousUser), no 500, and the session the server logged in is as it was",
           (got, DJANGO_LOGGED, key is not None, remote.session_key() == key,
            SessionStore(key).get("_auth_user_id")),
           ((('401 Unauthorized: {"detail": "Unauthorized"}', True), "anonymous"), [], True,
            True, str(users["alice"].pk)))

    print(f"[{kind}] an operation that declares auth")
    before = len(BEARER_CALLS)
    ok("is hidden from an anonymous caller, listed for a logged-in one",
       ("whoami" in anon.tools(), "whoami" in alice.tools()), (False, True))
    ok("and unknown to an anonymous caller who calls it", anon.call("whoami"),
       ("error", -32602))
    ok("request.auth is the caller's user", alice.call("whoami")[0]["auth"], "user alice")
    # Changed by the third review of the Ninja adapter: Ninja's session
    # classes run as over HTTP, so request.auth is what the middleware made
    # request.user (it was the MCP caller whatever the middleware did).
    SWAP["api"] = "denied"
    try:
        got = alice.call("whoami")[0]
    finally:
        SWAP["api"] = None
    ok("a middleware that sets another request.user: request.auth is that user, as over HTTP",
       (got["user"], got["auth"]), ("denied", "user denied"))
    # Found by the third review of the Ninja adapter: a middleware that
    # de-authenticates was ignored, and the tool ran where HTTP refuses.
    # Then for an auth= operation, whose answer ignored request.user.
    SWAP["deauth"] = ("alice",)
    try:
        got = (alice.call("whoami"), alice.call("touch"), alice.call("tok_bearer"),
               alice.call("tok_bpost"), alice.call("tok_mixed_auth"),
               alice.http_get("/api/shop/whoami"))
    finally:
        SWAP["deauth"] = ()
    unauthorized = ('401 Unauthorized: {"detail": "Unauthorized"}', True)
    ok("a middleware that de-authenticates the caller: Ninja's 401, for GET and POST, for "
       "a session class, an auth= operation and a mixed list, as over HTTP", got,
       (unauthorized,) * 5 + (401,))
    got, err = alice.call("touch")
    ok("a POST behind a session class runs without a CSRF token",
       (err, [got.get(k) for k in ("method", "user", "auth")] if not err else got),
       (False, ["POST", "alice", "user alice"]))
    ok("Ninja's staff and superuser classes are guards; a list passes if any passes",
       [sorted(n for n in c.tools() if n in ("staff_only", "root_only", "either"))
        for c in (alice, sam, root)],
       [["either"], ["either", "staff_only"], ["either", "root_only", "staff_only"]])
    ok("auth= decides request.auth for an API-key operation", alice.call("tok_bearer")[0]["auth"],
       "token for alice")
    ok("auth= returning a false value refuses the call: Ninja's 401", denied.call("tok_bearer"),
       unauthorized)
    # Found by the coordinator's review of the third round: a middleware
    # that set another request.user still got the caller's auth= value.
    SWAP["api"] = "sam"
    try:
        got = alice.call("tok_bearer")
    finally:
        SWAP["api"] = None
    ok("a middleware that sets another request.user: auth= does not answer (Ninja's 401)",
       got, unauthorized)
    # Found by the fourth review of the Ninja adapter: the caller was matched
    # by model and primary key only.
    SWAP["otherdb"] = "alice"
    try:
        got = alice.call("tok_bearer")
    finally:
        SWAP["otherdb"] = None
    ok("so does one that sets the caller's twin from another database", got, unauthorized)
    # Found by the second review of the Ninja adapter: guards=/auth= let in
    # an operation whose list mixes a session class with a key class, and
    # dropped the session class. Changed by the third: each callback of the
    # list acts by its kind (the session class runs, the key class answers
    # with auth=), and the first that authenticates wins, as in Ninja. (A
    # de-authenticated caller is refused by both: checked above.)
    ok("a list mixing a session class with a key class: login_required; the session class "
       "runs first", ("tok_mixed_auth" in anon.tools(), alice.call("tok_mixed_auth")[0]["auth"]),
       (False, "user alice"))
    ok("the operation's own auth callback never ran", len(BEARER_CALLS), before)
    # Found by the third review of the Ninja adapter: the answer was keyed
    # to the call's context, so a request the operation made, or one a task
    # it started made after the call, was answered too.
    ok("a request the operation makes in process is not answered for: its own auth runs",
       alice.call("tok_nest", {"again": True}), ({"auth": "token for alice", "nested": 401},
                                                 False))
    NESTED["go"] = asyncio.Event()
    got = alice.call("atok_anest", {"spawn": True})

    async def after_the_call():
        NESTED["go"].set()
        return await asyncio.wrap_future(NESTED["task"])
    ok("nor one a task it started makes after the call has ended",
       (got, LOOP.run(after_the_call())), (({"auth": "async token for alice"}, False), 401))
    # Found by review of 95c2a09: an async auth= was never awaited, and its
    # coroutine (truthy) let every caller in.
    ok("an async auth= is awaited for an async operation",
       (alice.call("atok_abearer")[0]["auth"], denied.call("atok_abearer")),
       ("async token for alice", unauthorized))
    # Found by the second review of the Ninja adapter: auth= replaced
    # request.auth of an operation whose auth is django_auth.
    ok("auth= does not change request.auth of a django_auth operation",
       alice.call("atok_awho")[0]["auth"], "user alice")
    # Found by review of 95c2a09: request.auser() and request.resolver_match
    # did not work.
    got = alice.call("awho")[0]
    ok("request.auser() is the caller, request.resolver_match the route",
       (got["auser"], got["route"]), ("alice", "awho"))
    ok("guards= are applied beside it",
       ("staff_audit" in alice.tools(), sam.call("staff_audit")[0]["user"]), (False, "sam"))
    # Found by the second review of the Ninja adapter: a decorator added
    # with add_decorator(mode="view") was dropped by the copy that ran.
    ok("a router's view-mode decorator applies",
       (alice.call("report"), root.call("report")),
       (('403 Forbidden: {"detail": "superusers only"}', True),
        ({"report": "for superusers"}, False)))

    # Found while reworking the Ninja adapter: the script prefix was lost.
    ok("a project served under a script prefix: the request carries it, as a server's does",
       Caller(kind, script="/app").call("trail"), ({"path": "/app/api/shop/trail/"}, False))

    print(f"[{kind}] the project's middleware and URLconf")
    # Found by the second review of the Ninja adapter (this section): the
    # project's middleware never ran, and URL routing was not followed.
    ok("a project middleware that refuses an API path refuses the call",
       alice.call("blocked"), ('403 Forbidden: {"refused": "by middleware"}', True))
    with override_settings(MIDDLEWARE=[*settings.MIDDLEWARE,
                                       "django.contrib.auth.middleware.LoginRequiredMiddleware"]):
        got, err = anon.call("public")
        ok("LoginRequiredMiddleware redirects an anonymous caller, lets alice through",
           (err, str(got).startswith("302 Found to /accounts/login/?next="),
            alice.call("public")[0]["user"]), (True, True, "alice"))
    # Changed by the third review of the Ninja adapter (the shadowing
    # route answered; now no view but the operation's may) and found by it
    # (arguments steered the request to another view, which ran as the
    # caller: the admin, under a mount parameter "admin").
    hits = PROJECT["hits"]
    ok("a project route listed before the API path is the 404 the operation's URL gives, "
       "and does not run", anon.call("shadowed"), ("404 Not Found", True))
    ok("so is a {path:} argument that spells a project route listed before the API",
       alice.call("doc", {"name": "internal/"}), ("404 Not Found", True))
    ok("and a mount parameter that does",
       alice.call("tenant_items", {"tenant": "internal"}), ("404 Not Found", True))
    ok("none of those project views ran", PROJECT["hits"], hits)
    ok("an API the URLconf does not have is a 404", anon.call("loose_x"),
       ("404 Not Found", True))
    del ASKED[:]
    ok("a path Ninja routes to an earlier operation is a 404, and that operation is not "
       "reached (its auth is never asked)", (alice.call("get_file", {"name": "me"}), ASKED),
       (("404 Not Found", True), []))
    # Found by the third review of the Ninja adapter: a middleware that
    # routes with another URLconf ran another view as the caller.
    del LOGGED[:]
    SWAP["urlconf"] = ALT.__name__
    try:
        got = alice.call("public")
    finally:
        SWAP["urlconf"] = None
    ok("a middleware that routes the request to another view: its answer is discarded, the "
       "404 is the result, and it is logged",
       (got, PROJECT["hits"] - hits, [(r.levelname, "'public'" in r.getMessage())
                                      for r in LOGGED]),
       (("404 Not Found", True), 1, [("ERROR", True)]))
    # Found by the fourth review of the Ninja adapter (the three below): the
    # checks before and after the dispatch read the method outside the view,
    # so a method override in a middleware ran another operation of the
    # same PathView (with Ninja's CSRF check switched off), and a view that
    # only claimed to wrap Ninja's (its __wrapped__) passed both.
    del LOGGED[:], PURGED[:]
    ok("a middleware that changes the method: the other operation of the path does not "
       "run, the result is the 404, and it is logged",
       (alice.call("read_record", {"rid": 7, "mode": "purge"}), PURGED,
        [(r.levelname, "'read_record'" in r.getMessage()) for r in LOGGED],
        alice.call("read_record", {"rid": 7})),
       (("404 Not Found", True), [], [("ERROR", True)], ({"read": 7}, False)))
    del LOGGED[:]
    hits = PROJECT["hits"]
    ok("a project view that claims (functools.update_wrapper) to wrap the operation's: "
       "it does not run, the result is the 404, and it is logged",
       (alice.call("get_file", {"name": "legacy-x"}), PROJECT["hits"] - hits,
        ["does not know" in r.getMessage() for r in LOGGED]),
       (("404 Not Found", True), 0, [True]))
    del LOGGED[:], WRAPPED[:]
    ok("the operation's view wrapped in Django's csrf_exempt runs; in a project decorator "
       "that calls through, it is refused before anything runs, and that is logged",
       (WRAPPED_TOOLS, alice.call("wrapped_csrf"), alice.call("wrapped_deco"), WRAPPED,
        ["does not know" in r.getMessage() for r in LOGGED]),
       (["wrapped_csrf", "wrapped_deco"], ({"ran": True}, False), ("404 Not Found", True),
        ["wrapped_csrf"], [True]))
    got = anon.call("where", {"place": "new york é", "name": "a b ü"})
    ok("a mount parameter and a path argument arrive decoded, resolver_match too", got,
       ({"place": "new york é", "name": "a b ü",
         "path": "/p/new york é/api/where/a b ü",
         "kwargs": {"place": "new york é", "name": "a b ü"}}, False))

    print(f"[{kind}] arguments")
    ok("a flattened query schema: list, default, and value",
       anon.call("search", {"tags": ["a", "b"], "since": "2026-01-02"}),
       ({"filters": {"limit": 10, "tags": ["a", "b"], "since": "2026-01-02"}}, False))
    ok("an aliased query parameter", anon.call("aliased", {"search-term": "x y&z"}),
       ({"term": "x y&z"}, False))
    ok("a JSON body, and the declared status", anon.call("create_item",
       {"item": {"title": "lamp", "price": 2}}), ({"id": 7, "title": "lamp"}, False))
    ok("an async operation: path, two body parameters, the async ORM",
       anon.call("put_item", {"item_id": 4, "item": {"title": "t", "price": 1},
                              "note": "n"}),
       ({"id": 4, "title": "t", "note": "n", "users": 4}, False))
    ok("a body parameter left out takes Ninja's default",
       anon.call("put_item", {"item_id": 4, "item": {"title": "t", "price": 1}})[0]["note"],
       "none")
    ok("a parameter may have any other name, the handler's usual `who` included",
       anon.call("get_file", {"name": "a", "who": "me"}), ({"name": "a", "who": "me"}, False))
    ok("an integer written 5.0 is that integer", anon.call("get_item", {"item_id": 5.0})[0]
       ["item_id"], 5)
    ok("form parameters", anon.call("form", {"name": "a b", "n": 3}),
       ({"name": "a b", "n": 3}, False))
    got, err = anon.call("page", {"kind": "z", "limit": 2, "offset": 1})
    ok("pagination applies", (err, got),
       (False, {"items": [{"id": 1, "title": "z"}, {"id": 2, "title": "z"}], "count": 30}))
    ok("a sync operation uses the ORM", anon.call("userCount"), ({"users": 4}, False))
    ok("an optional header parameter the request does not carry takes its default",
       anon.call("agent"), ({"ua": None}, False))
    # Found by review of 95c2a09 (items below): a custom converter was given
    # str(value), a trailing slash was dropped, a router prefix's parameter
    # was left empty, and an API mounted under a parameter was always a 404.
    ok("a path argument is put in the URL by its converter's to_url, as reverse() does",
       anon.call("get_hex", {"n": 255}), ({"n": 255, "path": "/api/shop/hex/ff"}, False))
    ok("a trailing slash stays in the path", anon.call("trail")[0]["path"], "/api/shop/trail/")
    ok("a router prefix's path parameter is an argument that fills the URL",
       anon.call("members", {"org": 5}), ({"path": "/api/org/5/members"}, False))
    ok("an API mounted under a parameter the operation declares",
       anon.call("tenant_items", {"tenant": "acme"}),
       ({"tenant": "acme", "path": "/t/acme/api/items", "kwargs": {"tenant": "acme"}}, False))
    ok("and one the operation does not take is an error, not a wrong URL",
       anon.call("tenant_all"),
       ("the API is mounted under a URL with parameters this operation does not take, so "
        "the URL it would be called at cannot be built", True))
    # Found by review of 95c2a09: \\u escapes could grow a body past
    # DATA_UPLOAD_MAX_MEMORY_SIZE.
    ok("a JSON body carries UTF-8, not \\u escapes",
       anon.call("echo", {"t": {"body": "\u00e9"}}),
       ({"bytes": len('{"body": "\u00e9"}'.encode()), "body": "\u00e9"}, False))
    # Found by review of 95c2a09: over HTTP a sync view runs in a transaction
    # on each database with ATOMIC_REQUESTS.
    connections.settings["default"]["ATOMIC_REQUESTS"] = True
    del DJANGO_LOGGED[:]
    try:
        ok("a sync operation runs in a transaction under ATOMIC_REQUESTS",
           anon.call("in_tx"), ({"atomic": True}, False))
        ok("an async one is Django's logged 500, as over HTTP (Django refuses "
           "ATOMIC_REQUESTS for an async view)",
           (anon.call("ain_tx"), [r.exc_info[0].__name__ for r in DJANGO_LOGGED]),
           (("500 Internal Server Error", True), ["RuntimeError"]))
    finally:
        connections.settings["default"]["ATOMIC_REQUESTS"] = False

    print(f"[{kind}] what goes wrong")
    ok("an argument the schema refuses never reaches the operation",
       anon.call("search", {"limit": 500}),
       ("Invalid arguments for tool search: limit must be <= 100", True))
    got, err = anon.call("create_item", {"item": {"title": "taken", "price": 2}})
    ok("what only Ninja's validation refuses is a 422 the model can read",
       (err, got.startswith("422 "), "that title is taken" in got), (True, True, True))
    # Found by adversarial review of 95c2a09: these reached the operation,
    # which over HTTP can rely on its route's converters having refused them.
    ok("a path argument its URL converter refuses is the 404 HTTP gives",
       [anon.call(tool, args) for tool, args in (
           ("get_file", {"name": "../../etc/passwd"}), ("get_file", {"name": ""}),
           ("get_item", {"item_id": -1}))], [("404 Not Found", True)] * 3)
    ok("an argument a URL or a body cannot carry (a lone surrogate) is a 400",
       [anon.call("get_file", {"name": "a", "who": "\ud800"}),
        anon.call("echo", {"t": {"body": "\ud800"}})],
       [("400 Bad Request: an argument is not valid Unicode", True)] * 2)
    # Found by review of 95c2a09: Django's SuspiciousOperation was a logged 500.
    del LOGGED[:]
    ok("too many query fields is the 400 HTTP gives, not a logged 500",
       (anon.call("search", {"tags": ["t"] * 1001}), LOGGED), (("400 Bad Request", True), []))
    ok("an HttpError is an error result with its detail", anon.call("missing"),
       ('404 Not Found: {"detail": "no such item"}', True))
    ok("the API's own exception handler answers", anon.call("teapot"),
       ('409 Conflict: {"brew": "tea"}', True))
    # Found by the second review of the Ninja adapter: Django's own mapping
    # of exceptions to statuses was not followed (both were 500s).
    ok("PermissionDenied is Django's 403, BadRequest its 400, with no page and no detail",
       (anon.call("denied"), anon.call("bad")),
       (("403 Forbidden", True), ("400 Bad Request", True)))
    del LOGGED[:], DJANGO_LOGGED[:]
    ok("an unhandled exception is a 500 that says nothing of it", anon.call("boom"),
       ("500 Internal Server Error", True))
    ok("and is logged with its traceback where Django logs it",
       ([(r.getMessage(), r.exc_info[0].__name__) for r in DJANGO_LOGGED], LOGGED),
       ([("Internal Server Error: /api/shop/boom", "RuntimeError")], []))
    del LOGGED[:]
    ok("an exception from auth= is a 500, logged on micromcp.django",
       (sam.call("tok_bearer"), [r.exc_info[0].__name__ for r in LOGGED]),
       (("500 Internal Server Error", True), ["RuntimeError"]))
    # Found by the second review of the Ninja adapter: an exception while
    # the request was built escaped the handler, its text to the client.
    del LOGGED[:]
    ok("so is one from building the request (a converter's to_url), none of its text sent",
       (anon.call("faulty", {"x": "a"}), [r.exc_info[0].__name__ for r in LOGGED]),
       (("500 Internal Server Error", True), ["RuntimeError"]))
    GATE["open"] = False
    got, err = anon.call("gated")
    GATE["open"] = True
    ok("a throttle applies", (err, got.startswith("429 ")), (True, True))
    ok("and lets the next call through", anon.call("gated"), ({"ok": True}, False))

    print(f"[{kind}] answers that are not JSON objects")
    ok("a text response is the text", anon.call("plain"), ("hello", False))
    ok("a HEAD operation's body is dropped, as HTTP drops it", anon.call("plain_head"),
       (None, False))
    # Found by review of 95c2a09: an empty body was the text "None".
    ok("an empty response is an empty result",
       alice.rpc("tools/call", {"name": "delete_item", "arguments": {"item_id": 4}})
       ["result"]["content"], [])
    ok("a JSON body is read in its declared charset", anon.call("latin"),
       ({"a": "caf\xe9"}, False))
    del LOGGED[:]
    ok("an unknown charset is the logged 500", (anon.call("badcs"), len(LOGGED)),
       (("500 Internal Server Error", True), 1))
    ok("a body that is not JSON (NaN) is an error", anon.call("nan"),
       ("the operation answered 200 with a body that is not JSON", True))
    ok("a redirect is an error naming where", anon.call("moved"),
       ("302 Found to /elsewhere", True))
    got, err = anon.call("png")
    ok("a binary response is an error", (err, "image/png" in got), (True, True))


def main():
    from django.core.management import call_command
    call_command("migrate", verbosity=0, skip_checks=True)
    User = get_user_model()
    users = {name: User.objects.create_user(name, is_staff=(name == "sam"),
                                            is_superuser=(name == "root"))
             for name in ("alice", "sam", "denied", "root")}
    USERS.update(users)
    registration()
    for kind in ("WSGI", "ASGI"):
        calls(kind, users)
    print(f"\n{OK} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


main()
