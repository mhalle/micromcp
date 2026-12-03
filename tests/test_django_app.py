"""micromcp.django, the Django app: docs/design/django.md sections 4 to 9 and 11.

Black-box: written from the design document (and the README's public
behavior of the server it builds on), not from the implementation. Django is
configured by this script: a SQLite file in a temporary directory, auth,
contenttypes and sessions, `micromcp.django`, two tiny apps written to the
temporary directory at run time (each with an `mcp.py`, to show
autodiscovery and its order), and a URLconf that includes
`micromcp.django.urls`. The view is driven through Django's own test tools,
`django.test.Client` (the WSGI handler) and `django.test.AsyncClient` (the
ASGI handler), and where real streaming matters through Django's
`ASGIHandler` with a hand-built scope.

Tasks use a queue backend defined here (a `DummyBackend` whose results live in
one process-wide dict, readable from any thread, as a database queue's are)
and a worker thread that plays `manage.py db_worker`: it runs a job only from
what crossed the queue, its arguments round-tripped through JSON, and marks
the thread so a job can report whether it ran there or in the web process.

The app builds its server once per process, so a case that needs other
settings runs in a child process (this file again, `--child <case>`); the
children run in parallel and their PASS/FAIL lines count here.

Skips: Django missing or older than 5.2; micromcp being the one-file bundle
(no subpackages). Parts that need `django.tasks` skip on Django before 6.0.
Where the design leaves room, the reading tested is marked ASSUMPTION.
"""
import asyncio
import atexit
import concurrent.futures
import contextlib
import contextvars
import functools
import importlib
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
import warnings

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
    # The single-file bundle carries only the core: micromcp.django is not in it.
    print("  SKIP  micromcp.django is not part of the single-file bundle")
    sys.exit(0)

from micromcp import (LEGACY_VERSIONS, MCP, META_CAPS, META_SERVER, META_VER, PROTOCOL,
                      SERVER_CARD_MIME, TASKS_EXT, ASGIServer, Context, DjangoTasks,
                      MemoryTaskStore, Principal, TaskTokens, Unauthorized)

HAVE_TASKS = django.VERSION >= (6, 0)
HERE = os.path.abspath(__file__)
CHILD = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--child" else None
TAG = f"[{CHILD}] " if CHILD else ""

OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {TAG}{label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


def skip(label):
    print(f"  SKIP  {TAG}{label}")


def say(title):
    print(f"{TAG}{title}")


def raised(fn):
    """The exception `fn()` raises, or None."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - the caller judges the exception
        return e
    return None


def kind(e):
    return None if e is None else type(e).__name__


def wait_until(pred, timeout=30.0, step=0.02):
    """Poll `pred` until true or the deadline; returns its last value. The
    deadline only guards against hanging: a slow machine may need seconds."""
    deadline = time.monotonic() + timeout
    while True:
        got = pred()
        if got or time.monotonic() > deadline:
            return got
        time.sleep(step)


# ── temporary packages: two test apps, a broken app, the project URLconf ────
TMP = tempfile.mkdtemp(prefix="mm-django-app-")
atexit.register(shutil.rmtree, TMP, True)


def write(rel, text):
    path = os.path.join(TMP, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


write("mmtest_order.py", "ORDER = []\n")
write("mmtest_app_a/__init__.py", "")
write("mmtest_app_a/mcp.py", '''\
from mmtest_order import ORDER
ORDER.append("mmtest_app_a")

from micromcp.django import mcp


@mcp.tool
def discovered_ping() -> dict:
    """Registered by an autodiscovered mcp.py."""
    return {"pong": True}
''')
write("mmtest_app_b/__init__.py", "")
write("mmtest_app_b/mcp.py", 'from mmtest_order import ORDER\nORDER.append("mmtest_app_b")\n')
write("mmtest_broken/__init__.py", "")
write("mmtest_broken/mcp.py", "import mmtest_module_that_does_not_exist  # noqa: F401\n")
# A middleware module whose import raises a BaseException, not an Exception.
write("mmtest_exit_mw.py", "raise SystemExit(3)\n")
write("mmtest_broken_mw.py", "raise RuntimeError('broken')\n")
write("mmtestsite/__init__.py", "")
# The project's URLconf: the include, plus whatever this script adds to
# EXTRA_URLS (the same list object) before the first URL is resolved.
write("mmtestsite/urls.py", '''\
import __main__
from django.urls import include, path

urlpatterns = getattr(__main__, "EXTRA_URLS", [])
urlpatterns.insert(0, path("", include("micromcp.django.urls")))
''')
# A project that routes the app's view itself, without the include.
write("mmtestown/__init__.py", "")
write("mmtestown/urls.py", '''\
from django.urls import path
from micromcp.django import view

urlpatterns = [path("api/mine", view)]
''')
sys.path.insert(0, TMP)
EXTRA_URLS: list = []

# ── settings, per case ───────────────────────────────────────────────────────
LONG_KEY = "mmtest-django-app-secret-key-0123456789abcdef"
SHORT_KEY = "too-short-key"
JOB_SECRET = "mmtest-job-secret-of-forty-bytes-0123456"
RM = {"resource": "http://testserver/tools/mcp",
      "authorization_servers": ["https://auth.example"]}
ALLOWED = "https://app.example"
AUTH_MW = "django.contrib.auth.middleware.AuthenticationMiddleware"
MW_FULL = ["django.contrib.sessions.middleware.SessionMiddleware",
           "django.middleware.csrf.CsrfViewMiddleware", AUTH_MW]
MW_NOAUTH = MW_FULL[:2]
APPS_CORE = ["django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
             "micromcp.django"]
# b before a: autodiscovery must follow INSTALLED_APPS order.
APPS_TEST = APPS_CORE + ["mmtest_app_b", "mmtest_app_a"]
ABSENT = object()
SECRET_MARK = "mm-secret-detail-" + uuid.uuid4().hex     # only ever inside an exception


def header_user(request):
    """AUTHENTICATE (sync): the user named by X-Test-User; 'deny' and 'boom' raise."""
    AUTH_THREADS.append(threading.current_thread().name)
    name = request.headers.get("X-Test-User")
    if not name:
        return None
    if name == "deny":
        raise Unauthorized()
    if name == "boom":
        raise RuntimeError(SECRET_MARK)
    from django.contrib.auth import get_user_model
    if name.startswith("only:"):                # is_active deferred: read with a query
        return get_user_model().objects.only("id").filter(username=name[5:]).first()
    return get_user_model().objects.filter(username=name).first()


async def header_user_async(request):
    """AUTHENTICATE (async), as header_user."""
    AUTH_THREADS.append(threading.current_thread().name)
    name = request.headers.get("X-Test-User")
    if not name:
        return None
    if name == "deny":
        raise Unauthorized()
    if name == "boom":
        raise RuntimeError(SECRET_MARK)
    from django.contrib.auth import get_user_model
    return await get_user_model().objects.filter(username=name).afirst()


AUTH_THREADS: list = []


class HeaderUserCallable:
    """AUTHENTICATE as an object whose `__call__` is `async def`, as
    header_user_async. Through 0.5.2 the app judged it sync (it checked the
    object, not its __call__) and every request was a 500."""

    async def __call__(self, request):
        return await header_user_async(request)


def _sub_auth_middleware():
    from django.contrib.auth.middleware import AuthenticationMiddleware

    class SubAuthMiddleware(AuthenticationMiddleware):
        """A project's own subclass of AuthenticationMiddleware."""
    return SubAuthMiddleware


def __getattr__(name):
    # MIDDLEWARE names "__main__.SubAuthMiddleware": built on first lookup,
    # once Django's settings are configured.
    if name == "SubAuthMiddleware":
        globals()[name] = _sub_auth_middleware()
        return globals()[name]
    raise AttributeError(name)


# Token middleware, the way django-oauth-toolkit's OAuth2TokenMiddleware (and
# many like it) works: sync, it looks the token's user up and puts it on the
# request as `request.user` and `request._cached_user`, which is not what
# `request.auser()` reads. X-Test-Token names the user (or "nobody").
def _token_user(request, header):
    name = request.headers.get(header)
    if not name:
        return None
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(username=name).first()


def token_before_auth(get_response):
    """Before AuthenticationMiddleware: sets `request._cached_user` (and
    `request.user`, which AuthenticationMiddleware then replaces with its lazy
    object), as OAuth2TokenMiddleware does when it comes first."""
    def middleware(request):
        user = _token_user(request, "X-Token-Before")
        if user is not None:
            request.user = request._cached_user = user
        return get_response(request)
    return middleware


def token_after_auth(get_response):
    """After AuthenticationMiddleware: reads `request.user` (evaluating the lazy
    session user) and, when that is anonymous, replaces it, as
    OAuth2TokenMiddleware does when it comes second."""
    def middleware(request):
        if request.headers.get("X-Token-After") and request.user.is_anonymous:
            user = _token_user(request, "X-Token-After")
            if user is not None:
                request.user = request._cached_user = user
        return get_response(request)
    return middleware


def lazy_user_no_auth(get_response):
    """With no AuthenticationMiddleware (so no `request.auser`): a lazy
    `request.user` whose loading queries the database, as a project's own
    middleware might set it."""
    from django.utils.functional import SimpleLazyObject

    def middleware(request):
        request.user = SimpleLazyObject(lambda: _token_user(request, "X-Token-Lazy"))
        return get_response(request)
    return middleware


def token_user_only(get_response):
    """After AuthenticationMiddleware: sets `request.user` alone, without
    evaluating the session user first."""
    def middleware(request):
        user = _token_user(request, "X-Token-User")
        if user is not None:
            request.user = user
        return get_response(request)
    return middleware

PARENT_MICROMCP = {
    "MCP": {"name": "mmtest", "version": "1.2.0", "description": "The micromcp.django test app"},
    "SERVER": {"allowed_origins": [ALLOWED],
               "server_card": {"url": "http://testserver/mcp", "name": "com.example/mmtest"}},
    "JOBS": {"max_age": 3600.0, "salt": "mmtest.salt", "secret": JOB_SECRET},
}

# name -> how the child process is configured. "run" names the case function.
CASES = {
    # sections 3 to 6
    "bare": dict(run="case_bare"),
    "defaults": dict(micromcp=ABSENT, apps=APPS_CORE, run="case_defaults"),
    "own_route": dict(micromcp={}, apps=APPS_CORE, extra={"ROOT_URLCONF": "mmtestown.urls"},
                      run="case_own_route"),
    "import_error": dict(micromcp={}, apps=APPS_CORE + ["mmtest_broken"], run="case_import_error"),
    "small_body": dict(micromcp={}, apps=APPS_CORE, extra={"DATA_UPLOAD_MAX_MEMORY_SIZE": 4096},
                       run="case_small_body"),
    # section 7
    "login": dict(micromcp={"LOGIN_REQUIRED": True, "PATH": "tools/mcp",
                            "SERVER": {"resource_metadata": RM, "allowed_origins": [ALLOWED]}},
                  db=True, run="case_login"),
    "auth_path": dict(micromcp={"LOGIN_REQUIRED": True, "AUTHENTICATE": "__main__.header_user"},
                      mw=MW_NOAUTH, db=True, run="case_auth_path"),
    "auth_async": dict(micromcp={"AUTHENTICATE": header_user_async}, db=True,
                       run="case_auth_async"),
    "token_mw": dict(micromcp={"LOGIN_REQUIRED": True}, db=True, run="case_token_mw",
                     mw=[MW_FULL[0], "__main__.token_before_auth", *MW_FULL[1:],
                         "__main__.token_after_auth", "__main__.token_user_only"]),
    "lazy_mw": dict(micromcp={}, db=True, run="case_lazy_mw",
                    mw=[*MW_NOAUTH, "__main__.lazy_user_no_auth"]),
    "own_mw": dict(micromcp={"LOGIN_REQUIRED": True}, db=True, run="case_own_mw",
                   mw=[*MW_NOAUTH, "__main__.lazy_user_no_auth"]),
    "atomic": dict(micromcp={}, apps=APPS_CORE, run="case_atomic",
                   extra={"DATABASES": {
                       alias: {"ENGINE": "django.db.backends.sqlite3", "ATOMIC_REQUESTS": True,
                               "NAME": os.path.join(TMP, f"atomic-{alias}.sqlite3")}
                       for alias in ("default", "other")}}),
    # section 9
    "legacy": dict(micromcp={"SERVER": {"legacy": "stateless"}}, apps=APPS_CORE, tasks=True,
                   run="case_legacy"),
    "wait_none": dict(micromcp={"JOBS": {"wait": None}}, apps=APPS_CORE, tasks=True,
                      run="case_wait_none"),
    "wait_small": dict(micromcp={"JOBS": {"wait": 0.5}}, apps=APPS_CORE, tasks=True,
                       run="case_wait_small"),
    "immediate": dict(micromcp={}, apps=APPS_CORE, tasks=True, backend="immediate",
                      run="case_immediate"),
    "store": dict(micromcp={"SERVER": {"tasks": MemoryTaskStore()}}, apps=APPS_CORE, db=True,
                  run="case_store"),
    # section 11
    "e002": dict(micromcp={}, apps=APPS_CORE, run="case_e002"),
    "e003_short": dict(micromcp={}, apps=APPS_CORE, key=SHORT_KEY, tasks=True,
                       run="case_e003_short"),
    "e003_secret": dict(micromcp={"JOBS": {"secret": JOB_SECRET}}, apps=APPS_CORE, key=SHORT_KEY,
                        tasks=True, run="case_e003_secret"),
    "e003_nojobs": dict(micromcp={}, apps=APPS_CORE, key=SHORT_KEY, mw=MW_NOAUTH,
                        run="case_e003_nojobs"),
    "e004": dict(micromcp={"LOGIN_REQUIRED": True}, apps=APPS_CORE, mw=MW_NOAUTH,
                 run="case_e004"),
    "e004_subclass": dict(micromcp={"LOGIN_REQUIRED": True}, apps=APPS_CORE,
                          mw=[*MW_NOAUTH, "__main__.SubAuthMiddleware"],
                          run="case_e004_subclass"),
}
# E001: each a setting the app must refuse, with no autodiscovered app (whose
# mcp.py would read the setting at startup). (setting, check IDs accepted, a
# word the message must contain).
BAD_CONF = {
    "conf_not_dict": (["LOGIN_REQUIRED", True], {"micromcp.E001"}, None),
    "conf_unknown_key": ({"LOGIN_REQUIERD": True}, {"micromcp.E001"}, "LOGIN_REQUIERD"),
    "conf_login_type": ({"LOGIN_REQUIRED": "yes"}, {"micromcp.E001"}, "LOGIN_REQUIRED"),
    "conf_path_type": ({"PATH": 5}, {"micromcp.E001"}, "PATH"),
    "conf_mcp_type": ({"MCP": "reports"}, {"micromcp.E001"}, "MCP"),
    "conf_server_type": ({"SERVER": "stateless"}, {"micromcp.E001"}, "SERVER"),
    "conf_jobs_type": ({"JOBS": ["wait", 1]}, {"micromcp.E001"}, "JOBS"),
    "conf_auth_type": ({"AUTHENTICATE": 42}, {"micromcp.E001"}, "AUTHENTICATE"),
    # ASSUMPTION: a SERVER key the app sets itself is refused as E001 (a bad
    # MICROMCP value) or E002 (the server cannot be built); 4 does not say which.
    "conf_server_authenticate": ({"SERVER": {"authenticate": print}},
                                 {"micromcp.E001", "micromcp.E002"}, "authenticate"),
    "conf_server_thread_scope": ({"SERVER": {"thread_scope": contextlib.nullcontext}},
                                 {"micromcp.E001", "micromcp.E002"}, "thread_scope"),
    "conf_server_path": ({"SERVER": {"path": "/elsewhere"}},
                         {"micromcp.E001", "micromcp.E002"}, "path"),
    "conf_server_fallback": ({"SERVER": {"fallback": print}},
                             {"micromcp.E001", "micromcp.E002"}, "fallback"),
    # Found by the fourth review (after 0.5.2): accepted, with no check
    # error. A bad timeout made every request under the WSGI handler a 500.
    "conf_mcp_name": ({"MCP": {"name": 5}}, {"micromcp.E001"}, "name"),
    "conf_mcp_version": ({"MCP": {"version": 5}}, {"micromcp.E001"}, "version"),
    "conf_server_timeout": ({"SERVER": {"timeout": "x"}}, {"micromcp.E001"}, "timeout"),
    "conf_server_timeout_neg": ({"SERVER": {"timeout": -1}}, {"micromcp.E001"}, "timeout"),
}
for _name, (_value, _ids, _word) in BAD_CONF.items():
    CASES[_name] = dict(micromcp=_value, apps=APPS_CORE, run="case_bad_conf")


def settings_for(case):
    spec = CASES.get(case, {}) if case else {}
    s = dict(DEBUG=False, SECRET_KEY=spec.get("key", LONG_KEY), ALLOWED_HOSTS=["*"],
             USE_TZ=True, ROOT_URLCONF="mmtestsite.urls",
             INSTALLED_APPS=spec.get("apps", APPS_TEST), MIDDLEWARE=spec.get("mw", MW_FULL),
             DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                    "NAME": os.path.join(TMP, "db.sqlite3"),
                                    "OPTIONS": {"timeout": 20}}},
             DEFAULT_AUTO_FIELD="django.db.models.AutoField")
    mm = spec.get("micromcp", PARENT_MICROMCP) if case else PARENT_MICROMCP
    if mm is not ABSENT:
        s["MICROMCP"] = mm
    if HAVE_TASKS:
        immediate = {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"}
        default = immediate if spec.get("backend") == "immediate" else \
            {"BACKEND": "__main__.QueueBackend"}
        s["TASKS"] = {"default": default, "immediate": immediate}
    s.update(spec.get("extra", {}))
    return s


# ── configure (the "bare" child imports the package with no settings at all) ─
if CHILD == "bare":
    say("importing micromcp.django needs no configured settings")
    e = raised(lambda: importlib.import_module("micromcp.django"))
    check("import micromcp.django with Django unconfigured", kind(e), None)
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{OK} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)

if CHILD is not None and CHILD not in CASES:
    print(f"  FAIL  unknown child case {CHILD!r}")
    sys.exit(1)
if CHILD and CASES[CHILD].get("tasks") and not HAVE_TASKS:
    skip(f"needs django.tasks (Django 6.0+); found {django.get_version()}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0)

from django.conf import settings

settings.configure(**settings_for(CHILD))

# Section 8 says the thread scope calls django.db.close_old_connections(). It
# is replaced here by a recording wrapper BEFORE django.setup() imports
# micromcp.django, so the app gets the wrapper whether it looks the function
# up at call time or binds it at import: the test observes the documented
# call, not how the app is written. Django's own request_started/finished
# receivers were bound to the original at import and are not counted.
import django.db

EVENTS: list = []
EV_LOCK = threading.Lock()


def record(what, thread=None):
    with EV_LOCK:
        EVENTS.append((what, thread or threading.current_thread().name))


_real_close = django.db.close_old_connections


def recording_close(**kw):
    record("close")
    return _real_close(**kw)


django.db.close_old_connections = recording_close

# Logged errors ("a logged 500") are collected here; nothing reaches stderr.
LOGGED: list = []


class _Collect(logging.Handler):
    def emit(self, rec):
        LOGGED.append(rec)


logging.getLogger().addHandler(_Collect(level=logging.ERROR))


@contextlib.contextmanager
def collected(name, level):
    """The messages logged on logger `name` at `level` or above meanwhile."""
    got: list = []

    class H(logging.Handler):
        def emit(self, rec):
            got.append(rec.getMessage())
    h = H(level=level)
    logger = logging.getLogger(name)
    old = logger.level
    logger.addHandler(h)
    if logger.getEffectiveLevel() > level:
        logger.setLevel(level)
    try:
        yield got
    finally:
        logger.removeHandler(h)
        logger.setLevel(old)

if CHILD == "import_error":
    say("an import error in an autodiscovered mcp.py propagates")
    e = raised(django.setup)
    check("django.setup() raises the mcp.py's ModuleNotFoundError", kind(e), "ModuleNotFoundError")
    check("  naming the missing module", "mmtest_module_that_does_not_exist" in str(e), True)
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{OK} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.checks import ERROR, WARNING, run_checks
from django.core.exceptions import ImproperlyConfigured
from django.test import AsyncClient, Client, override_settings
from django.urls import path as route
from django.utils.functional import SimpleLazyObject
from django.urls import reverse

# ── the queue backend and the worker (Django 6.0+) ───────────────────────────
WORKER = threading.local()
HOLD: set = set()          # task names the worker leaves queued


def in_worker():
    return getattr(WORKER, "active", False)


if HAVE_TASKS:
    from django.tasks import task
    from django.tasks.backends.dummy import DummyBackend
    from django.tasks.base import TaskError, TaskResultStatus
    from django.tasks.exceptions import TaskResultDoesNotExist
    from django.tasks.signals import task_enqueued
    from django.utils import timezone
    from django.utils.json import normalize_json

    class QueueBackend(DummyBackend):
        """Results in one process-wide dict, readable from any thread. A job
        whose task is named in HANDOFF is enqueued and then run by the worker
        before `enqueue` returns: it has finished before the app can poll for
        it, however slow the machine."""
        supports_get_result = True
        STORE: dict = {}
        ENQUEUED: list = []
        HANDOFF: set = set()
        COND = threading.Condition()

        def _store_result(self, result):
            object.__setattr__(result, "enqueued_at", timezone.now())
            with self.COND:
                self.STORE[result.id] = result
                self.ENQUEUED.append(result.id)
                self.COND.notify_all()
                if result.task.name in self.HANDOFF:
                    self.COND.wait_for(lambda: result.status in (TaskResultStatus.SUCCESSFUL,
                                                                 TaskResultStatus.FAILED), 60)

        def get_result(self, result_id):
            with self.COND:
                try:
                    return self.STORE[result_id]
                except KeyError:
                    raise TaskResultDoesNotExist(result_id) from None

    def run_job(res):
        """Run one queued result from what crossed the queue: its stored
        arguments through JSON, never the web process's objects."""
        args = json.loads(json.dumps(res.args))
        kwargs = json.loads(json.dumps(res.kwargs))
        object.__setattr__(res, "status", TaskResultStatus.RUNNING)
        object.__setattr__(res, "started_at", timezone.now())
        try:
            value = res.task.call(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - recorded as Django's worker would
            object.__setattr__(res, "finished_at", timezone.now())
            res.errors.append(TaskError(
                exception_class_path=f"{type(e).__module__}.{type(e).__qualname__}",
                traceback="".join(traceback.format_exception(e))))
            object.__setattr__(res, "status", TaskResultStatus.FAILED)
        else:
            object.__setattr__(res, "_return_value", normalize_json(value))
            object.__setattr__(res, "finished_at", timezone.now())
            object.__setattr__(res, "status", TaskResultStatus.SUCCESSFUL)
        finally:
            _real_close()

    def worker_loop():
        WORKER.active = True
        cond = QueueBackend.COND
        while True:
            with cond:
                ready = [r for r in QueueBackend.STORE.values()
                         if r.status == TaskResultStatus.READY and r.task.name not in HOLD]
                if not ready:
                    cond.wait(1.0)
                    continue
                for r in ready:
                    object.__setattr__(r, "status", TaskResultStatus.RUNNING)
            for r in ready:
                run_job(r)
            with cond:
                cond.notify_all()          # wakes a HANDOFF enqueue waiting for its job

    def start_worker():
        threading.Thread(target=worker_loop, name="test-queue-worker", daemon=True).start()

    def release(name):
        with QueueBackend.COND:
            HOLD.discard(name)
            QueueBackend.COND.notify_all()

    ENQUEUE_SIGNALS: list = []

    def _on_enqueued(sender, task_result, **kw):
        ENQUEUE_SIGNALS.append(task_result.task.name)

    task_enqueued.connect(_on_enqueued, weak=False)

# ── the tools (registered per process by the case that needs them) ───────────
from micromcp.django import aget_user, get_user


def describe(who, via):
    return {"who": who, "is_dict": isinstance(who, dict), "type": type(who).__name__,
            "has_user": hasattr(who, "user"),
            "user_pk": getattr(getattr(who, "user", None), "pk", None),
            "get_user_is_user": (via is who.user) if hasattr(who, "user") else via is None}


def ident_sync(who: Principal) -> dict:
    """Who the web process sees (sync)."""
    return describe(who, get_user(who))


async def ident_async(who: Principal) -> dict:
    """Who the web process sees (async)."""
    return describe(who, await aget_user(who))


def orm_count() -> dict:
    """A sync tool on the ORM."""
    t = threading.current_thread().name
    record("tool", t)
    return {"users": get_user_model().objects.count(), "thread": t}


async def orm_aget(username: str) -> dict:
    """An async tool on the async ORM."""
    u = await get_user_model().objects.aget(username=username)
    return {"pk": u.pk}


async def progress_count(n: int, ctx: Context, who: Principal) -> dict:
    """Reports progress n times."""
    for i in range(n):
        await ctx.report_progress(i + 1, n)
    return {"n": n, "sub": who["sub"] if who else None}


async def stream_request(ctx: Context) -> dict:
    """Reports progress once, then answers: a stream of one frame."""
    await ctx.report_progress(1, 1)
    return {"streamed": True}


async def stream_denied(ctx: Context) -> dict:
    """Raises Unauthorized before its first frame."""
    raise Unauthorized()


async def stream_scope(ctx: Context) -> dict:
    """Raises insufficient_scope before its first frame."""
    raise Unauthorized.insufficient_scope("admin")


def guarded() -> dict:
    """Behind a guard."""
    return {"ok": True}


def staff_doc() -> str:
    return "staff only"


def open_doc() -> str:
    return "open"


def member_prompt() -> str:
    """For members."""
    return "hello member"


def open_prompt() -> str:
    """For anyone."""
    return "hello"


# Opened by the test. Until then local_task is still running, so it is sure
# to outlast the request that started it.
LOCAL_GATE = threading.Event()


def local_task() -> dict:
    """An in-process task tool that finishes when the test lets it."""
    LOCAL_GATE.wait(60)
    return {"done": True}


# A view's handler driving ANOTHER view's server in process (relay, below):
# which server, set by the test before each call.
RELAY_TARGETS: dict = {}


def _inner_call():
    hdrs = {"accept": "application/json", "mcp-protocol-version": PROTOCOL,
            "mcp-method": "tools/call", "mcp-name": "ident_sync",
            "content-type": "application/json", "host": "testserver"}
    raw = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
        "name": "ident_sync", "arguments": {}, "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}})
    return hdrs, raw.encode()


def _inner_answer(status, payload):
    result = (payload or {}).get("result") or {}
    return {"status": status, "who": (result.get("structuredContent") or {}).get("who")}


async def relay_async(target: str) -> dict:
    """Calls ident_sync on RELAY_TARGETS[target] in process (async handler)."""
    return _inner_answer(*await RELAY_TARGETS[target].handle("POST", *_inner_call()))


# Opened by the test once it holds a streamed response (relay_stream).
STREAM_GATE = threading.Event()


async def relay_stream(target: str, ctx: Context) -> dict:
    """As relay_async, streamed: reports progress first, then waits for
    STREAM_GATE before the call."""
    await ctx.report_progress(1, 1)
    await asyncio.to_thread(STREAM_GATE.wait, 60)
    return _inner_answer(*await RELAY_TARGETS[target].handle("POST", *_inner_call()))


def relay_sync(target: str) -> dict:
    """As relay_async, from a sync handler (on a worker thread, in the
    request's copied context)."""
    return _inner_answer(*asyncio.run(RELAY_TARGETS[target].handle("POST", *_inner_call())))


# Work a request starts that outlives it (an in-process task, a coroutine on
# the server's loop, a thread in the request's context), then calls the same
# server in process. Each waits for LATER_GATE, which the test opens once the
# response has arrived; LATER_SERVER is set by the test.
LATER_GATE = threading.Event()
LATER_SERVER: list = []
LATER: dict = {}                    # key -> the inner call's answer
LATER_DONE: dict = {}               # key -> set when LATER[key] is in
LATER_TASKS: set = set()            # strong references to spawned coroutines


async def _later(key):
    await asyncio.to_thread(LATER_GATE.wait, 60)
    LATER[key] = _inner_answer(*await LATER_SERVER[0].handle("POST", *_inner_call()))
    LATER_DONE[key].set()


async def later_spawn(key: str, how: str) -> dict:
    """Starts _later(key) as a coroutine on this loop or as a thread."""
    if how == "thread":
        ctx = contextvars.copy_context()
        threading.Thread(target=ctx.run, args=(asyncio.run, _later(key)), daemon=True).start()
    else:
        t = asyncio.get_running_loop().create_task(_later(key))
        LATER_TASKS.add(t)
    return {"started": True}


async def later_stream(key: str, ctx: Context) -> dict:
    """As later_spawn(key, "coroutine"), streamed (it declares a Context)."""
    return await later_spawn(key, "coroutine")


async def later_task(key: str) -> dict:
    """An in-process task tool that runs _later(key)."""
    await _later(key)
    return {}


# Handlers that do not end on their own, for the WSGI timeout: each sets its
# event when it stops (cancelled), which the test waits for. The 60 seconds
# only guard against hanging: without the timeout the call would then answer
# 200, and the check would fail instead of blocking the suite.
TIMED_TIMEOUT = 0.2
TIMED_ENDED = {"stuck": threading.Event(), "stuck_stream": threading.Event()}


async def stuck() -> dict:
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 60)      # set by nobody
    finally:
        TIMED_ENDED["stuck"].set()
    return {}


async def stuck_stream(ctx: Context) -> dict:
    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), 60)      # set by nobody
    finally:
        TIMED_ENDED["stuck_stream"].set()
    return {}


async def outlasts_timeout() -> dict:
    # Runs at least twice the view's timeout: a duration, not a wait for
    # anything; it outlasts the timeout however fast the machine is.
    await asyncio.sleep(2 * TIMED_TIMEOUT)
    return {"done": True}


async def _agen_guard_result():
    yield True


def unsaved_user(request):
    """AUTHENTICATE that builds a user and never saves it (pk None)."""
    return get_user_model()(username="ghost")


if HAVE_TASKS:
    @task
    def job_where(x: int = 0) -> dict:
        """Reports whether it ran in the queue worker."""
        return {"x": x, "worker": in_worker()}

    @task
    def job_caller(who: Principal) -> dict:
        """Reports the principal a queued job receives."""
        user = get_user(who)
        return {"type": type(who).__name__, "who": who, "has_user": hasattr(who, "user"),
                "username": None if user is None else user.username, "worker": in_worker()}

    @task(backend="immediate")
    def job_instant(x: int = 0) -> dict:
        """On Django's immediate backend."""
        return {"x": x, "worker": in_worker()}

    @task
    def job_held(x: int = 0) -> dict:
        """The worker leaves it queued until released."""
        return {"x": x, "worker": in_worker()}

    @task
    def job_required(x: int = 0) -> dict:
        """Registered with required=True."""
        return {"x": x, "worker": in_worker()}


GUARDS_ADMIT = {"g_login": {"plain", "staff", "super", "perm"}, "g_staff": {"staff", "super"},
                "g_super": {"super"}, "g_perm": {"perm", "super"}, "g_perms2": {"super"},
                # A sync guard that queries: without db_guard it raised on the
                # event loop and denied everyone (adversarial review, after 0.5.2).
                "g_db": {"staff", "super"},
                # Found by the second adversarial review (after 0.5.2): a guard
                # returning a lazy QuerySet raised on the event loop (bool()
                # ran the query there), and one returning an awaitable was
                # judged with bool(), so a coroutine admitted everyone. Truth
                # was taken on the thread and an awaitable awaited; since a
                # simplification after 0.5.2 a guard must return a bool, and any
                # other result (QuerySet, awaitable, generator) is refused.
                "g_qs": set(), "g_coro": set(),
                # Found by the third review (after 0.5.2): a guard returning
                # an async generator was truthy and admitted everyone.
                "g_agen": set(),
                # Found by the fourth review (after 0.5.2): a guard returning a
                # (sync) generator was truthy and admitted everyone.
                "g_gen": set()}


async def deny_async(who) -> bool:
    return False


def staff_by_query(who) -> bool:
    return who is not None and type(who.user).objects.filter(pk=who.user.pk,
                                                             is_staff=True).exists()


GUARD_THREADS: list = []


def thread_recorder(who) -> bool:
    GUARD_THREADS.append(threading.current_thread().name)
    return True


class ThreadBackend:
    """Records the thread `has_perm` runs on, and grants nothing."""

    def authenticate(self, request, **credentials):
        return None

    def has_perm(self, user_obj, perm, obj=None):
        GUARD_THREADS.append(threading.current_thread().name)
        return False


class RefusingBackend:
    """A sync-only authentication backend (no ahas_perm) that refuses every
    permission by raising PermissionDenied, as Django lets a backend do."""

    def authenticate(self, request, **credentials):
        return None

    def has_perm(self, user_obj, perm, obj=None):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied


def make_users():
    User = get_user_model()
    users = {"plain": User.objects.create_user("plain"),
             "staff": User.objects.create_user("staff", is_staff=True),
             "super": User.objects.create_superuser("super", email="s@example.test",
                                                    password=None)}
    perm = User.objects.create_user("perm")
    perm.user_permissions.add(Permission.objects.get(content_type__app_label="auth",
                                                     codename="view_group"))
    users["perm"] = User.objects.get(pk=perm.pk)        # no stale permission cache
    return users


def migrate():
    from django.core.management import call_command
    call_command("migrate", verbosity=0, skip_checks=True)


# ── clients ──────────────────────────────────────────────────────────────────
ENDPOINT = "/mcp"


class Reply:
    def __init__(self, status, headers, raw, chunks=None):
        self.status, self.headers, self.raw = status, headers, raw
        self.chunks = chunks
        self.frames = []
        if headers.get("content-type", "").startswith("text/event-stream"):
            for line in raw.decode().splitlines():
                if line.startswith("data:"):
                    self.frames.append(json.loads(line[5:].strip()))
            finals = [f for f in self.frames if "id" in f and ("result" in f or "error" in f)]
            self.body = finals[-1] if finals else None
        else:
            try:
                self.body = json.loads(raw) if raw else None
            except ValueError:
                self.body = None

    @property
    def result(self):
        return (self.body or {}).get("result") if isinstance(self.body, dict) else None

    @property
    def sc(self):
        return (self.result or {}).get("structuredContent")

    @property
    def error(self):
        e = (self.body or {}).get("error") or {} if isinstance(self.body, dict) else {}
        return self.status, e.get("code"), e.get("message")

    def text(self):
        content = (self.result or {}).get("content") or [{}]
        return content[0].get("text")

    def __repr__(self):
        return f"Reply({self.status}, {self.raw[:300]!r})"


class ServerLoop:
    """An event loop that runs in a thread of its own until closed, as an
    ASGI server's does: what a request leaves on it keeps running between
    requests."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="test-server-loop",
                                       daemon=True)
        self.thread.start()

    def run(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        if not self.thread.is_alive():
            self.loop.close()


class Caller:
    """One of Django's test clients, optionally logged in."""

    def __init__(self, kind, user=None, csrf=False, loop=None):
        # `loop`: a ServerLoop, one event loop running for every request this
        # caller makes, as a real ASGI server has. Without it each request
        # runs on a loop of its own that ends with the request (asyncio.run),
        # which is all most checks need: nothing they check outlives the
        # request on that loop.
        self.kind, self.loop = kind, loop
        if kind == "WSGI":
            self.c = Client(enforce_csrf_checks=csrf, raise_request_exception=False)
            if user is not None:
                self.c.force_login(user)
        else:
            self.c = AsyncClient(enforce_csrf_checks=csrf, raise_request_exception=False)
            if user is not None:
                self._run(self.c.aforce_login(user))

    def _run(self, coro):
        return asyncio.run(coro) if self.loop is None else self.loop.run(coro)

    def http(self, method, path, body=b"", headers=None):
        headers = dict(headers or {})
        ctype = headers.pop("Content-Type", "application/json")
        if self.kind == "WSGI":
            resp = self.c.generic(method, path, data=body, content_type=ctype, headers=headers)
            if resp.streaming:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    data = b"".join(resp)
            else:
                data = resp.content
        else:
            async def go():
                r = await self.c.generic(method, path, data=body, content_type=ctype,
                                         headers=headers)
                if not r.streaming:
                    return r, r.content
                if r.is_async:
                    return r, b"".join([c async for c in r.streaming_content])
                return r, b"".join(r.streaming_content)
            resp, data = self._run(go())
        return Reply(resp.status_code, {k.lower(): v for k, v in resp.items()}, data)


def envelope(method, params=None, *, declare=False, legacy=False, progress=None):
    params = dict(params or {})
    hdrs = {"Accept": "application/json, text/event-stream" if (progress or legacy)
            else "application/json"}
    if legacy:
        hdrs["MCP-Protocol-Version"] = LEGACY_VERSIONS[0]
    else:
        meta = {META_VER: PROTOCOL,
                META_CAPS: {"extensions": {TASKS_EXT: {}}} if declare else {}}
        if progress is not None:
            meta["progressToken"] = progress
        params["_meta"] = meta
        hdrs["MCP-Protocol-Version"] = PROTOCOL
        hdrs["Mcp-Method"] = method
        name = params.get("name") or params.get("taskId")
        if name:
            hdrs["Mcp-Name"] = name
    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    return hdrs, raw


def rpc(caller, method, params=None, *, path=None, headers=None, **k):
    hdrs, raw = envelope(method, params, **k)
    hdrs.update(headers or {})
    return caller.http("POST", path or ENDPOINT, raw, hdrs)


def call(caller, tool, args=None, **k):
    return rpc(caller, "tools/call", {"name": tool, "arguments": args or {}}, **k)


def names(reply, key, field="name"):
    return sorted(e[field] for e in (reply.result or {}).get(key, []))


def poll_task(caller, tid, timeout=60.0, **k):
    # The deadline only guards against hanging; a finished task ends the loop.
    deadline = time.monotonic() + timeout
    while True:
        r = rpc(caller, "tasks/get", {"taskId": tid}, declare=True, **k)
        st = (r.result or {}).get("status")
        if st in ("completed", "failed", "cancelled") or r.result is None \
                or time.monotonic() > deadline:
            return r
        time.sleep(0.05)


def asgi_run(app, method, path, headers=None, body=b"", timeout=60.0):
    """Drive an ASGI app (Django's ASGIHandler or a micromcp ASGIServer) with a
    hand-built scope; the client never disconnects early."""
    async def go():
        hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        hdrs.append((b"host", b"testserver"))
        if body:
            hdrs.append((b"content-length", str(len(body)).encode()))
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": method, "scheme": "http", "path": path,
                 "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": hdrs, "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}
        given = False
        msgs = []

        async def receive():
            nonlocal given
            if not given:
                given = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()          # never disconnects; cancelled at the end

        async def send(m):
            msgs.append(m)
        await asyncio.wait_for(app(scope, receive, send), timeout)
        start = next(m for m in msgs if m["type"] == "http.response.start")
        rh = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
        chunks = [m.get("body", b"") for m in msgs if m["type"] == "http.response.body"]
        return Reply(start["status"], rh, b"".join(chunks), [c for c in chunks if c])
    return asyncio.run(go())


def asgi_rpc(app, method, params=None, *, path=ENDPOINT, headers=None, **k):
    hdrs, raw = envelope(method, params, **k)
    hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    return asgi_run(app, "POST", path, hdrs, raw)


def micromcp_checks(deploy=False):
    """The app's check messages, or the exception run_checks raised."""
    try:
        msgs = run_checks(include_deployment_checks=deploy)
    except Exception as e:  # noqa: BLE001 - a check run that raises is the finding
        return e
    return [m for m in msgs if str(m.id or "").startswith("micromcp.")]


def check_ids(msgs):
    if isinstance(msgs, Exception):
        return f"run_checks raised {type(msgs).__name__}: {msgs}"
    return sorted(m.id for m in msgs)


def text_of(m):
    return f"{m.msg} {m.hint or ''}"


NOT_FOUND = (400, -32602, "Task not found")
KINDS = ("WSGI", "ASGI")


def section(title, fn):
    """Run one group of checks; an exception in it is one FAIL, and the rest run."""
    global FAIL
    say(title)
    try:
        fn()
    except Exception:  # noqa: BLE001 - reported, not hidden
        FAIL += 1
        print(f"  FAIL  {TAG}{title}: raised\n" +
              "".join("        " + ln + "\n" for ln in traceback.format_exc().splitlines()))


# ═════════════════════════════════════════════════════════════════════════════
# The parent process: PARENT_MICROMCP, every test app installed.
# ═════════════════════════════════════════════════════════════════════════════
def parent():
    import micromcp.django as app
    from micromcp.django import (db_guard, get_server, login_required, make_view,
                                 permission_required, staff_required, superuser_required)

    migrate()
    U = make_users()

    # The app's mcp, as a project's mcp.py would fill it.
    mcp = app.mcp
    for fn in (ident_sync, ident_async, orm_count, orm_aget, progress_count, stream_request,
               stream_denied, stream_scope):
        mcp.tool(fn)
    for name, guard in (("g_login", login_required), ("g_staff", staff_required),
                        ("g_super", superuser_required),
                        ("g_perm", permission_required("auth.view_group")),
                        ("g_perms2", permission_required("auth.view_group", "auth.change_group")),
                        ("g_db", db_guard(staff_by_query)),
                        ("g_qs", db_guard(lambda who: who is not None and type(who.user)
                                          .objects.filter(pk=who.user.pk, is_staff=True))),
                        ("g_coro", db_guard(lambda who: deny_async(who))),
                        ("g_agen", db_guard(lambda who: _agen_guard_result())),
                        ("g_gen", db_guard(lambda who: (x for x in [True])))):
        mcp.tool(guarded, name=name, guards=[guard])
    mcp.tool(guarded, name="g_thread", guards=[db_guard(thread_recorder)])
    mcp.resource("mmtest://staff-only", guards=[staff_required])(staff_doc)
    mcp.resource("mmtest://open")(open_doc)
    mcp.prompt(member_prompt, guards=[login_required])
    mcp.prompt(open_prompt)
    if HAVE_TASKS:
        for t in (job_where, job_caller, job_instant):
            app.jobs.tool(mcp)(t)
        start_worker()

    # Views a project routes itself, with make_view (section 6), on another MCP.
    xmcp = MCP("extra", "1")
    xmcp.tool(ident_sync)
    views = {"plain": make_view(xmcp), "sync": make_view(xmcp, authenticate=header_user),
             "async": make_view(xmcp, authenticate=header_user_async),
             "async_obj": make_view(xmcp, authenticate=HeaderUserCallable()),
             "none": make_view(xmcp, authenticate=lambda request: None),
             "login": make_view(xmcp, login_required=True),
             "lazy": make_view(xmcp, authenticate=lambda request: request.user),
             "lazy2": make_view(xmcp, authenticate=lambda request: SimpleLazyObject(
                 lambda: request.user)),
             "unsaved": make_view(xmcp, authenticate=unsaved_user),
             "unsaved_login": make_view(xmcp, login_required=True, authenticate=unsaved_user)}
    rmcp = MCP("relay", "1")
    for fn in (relay_async, relay_sync, relay_stream, ident_sync):
        rmcp.tool(fn)
    views["relay"] = make_view(rmcp)
    lmcp = MCP("later", "1")
    lmcp.tool(later_spawn)
    lmcp.tool(later_stream)
    lmcp.tool(later_task, task=True)
    lmcp.tool(ident_sync)
    views["later"] = make_view(lmcp, login_required=True, tasks=MemoryTaskStore())
    tmcp = MCP("timed", "1")
    for fn in (stuck, stuck_stream, outlasts_timeout):
        tmcp.tool(fn)
    views["timed"] = make_view(tmcp, timeout=TIMED_TIMEOUT)
    EXTRA_URLS.extend(route(f"x/{k}", v) for k, v in views.items())

    callers = {}

    def caller(kind, who=None, csrf=False):
        key = (kind, who, csrf)
        if key not in callers:
            callers[key] = Caller(kind, U[who] if who else None, csrf)
        return callers[key]

    # -- section 5: the server is built once, thread-safely -------------------
    def server_once():
        barrier = threading.Barrier(16)
        got = [None] * 16

        def build(i):
            barrier.wait()
            got[i] = get_server()
        threads = [threading.Thread(target=build, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        first = got[0]
        check("get_server() from 16 threads at once: one object", all(s is first for s in got),
              True)
        check("  an ASGIServer", isinstance(first, ASGIServer), True)
        check("  the same object on later calls", get_server() is first, True)
        check("  built from the app's mcp", first.mcp is app.mcp, True)
        check("  with path= the endpoint's URL, reverse('micromcp:endpoint')",
              first.path, reverse("micromcp:endpoint"))
    section("section 5: get_server()", server_once)

    def package():
        public = ["mcp", "jobs", "view", "make_view", "get_server", "get_user", "aget_user",
                  "login_required", "staff_required", "superuser_required",
                  "permission_required", "db_guard"]
        check("the public names exist", [n for n in public if n != "jobs" and not hasattr(app, n)],
              [])
        from micromcp.django import mcp as m1
        # The design allows a thin subclass (the app's records which entries
        # have guards); what it rules out is a lazy proxy standing in for one.
        check("mcp is a real micromcp.MCP, not a proxy",
              (isinstance(m1, MCP), MCP in type(m1).__mro__), (True, True))
        check("  the same object on every import",
              (m1 is app.mcp, importlib.import_module("micromcp.django").mcp is m1), (True, True))
        if HAVE_TASKS:
            from micromcp.django import jobs as j1
            check("jobs is a DjangoTasks",
                  (isinstance(j1, DjangoTasks), DjangoTasks in type(j1).__mro__), (True, True))
            check("  the same object on every import", j1 is app.jobs, True)
        else:
            e = raised(lambda: app.jobs)
            check("jobs on Django before 6.0: ImproperlyConfigured", kind(e),
                  "ImproperlyConfigured")
            check("  saying it needs Django 6.0", "6.0" in str(e), True)
        from django.apps import apps
        cfg = apps.get_app_config("micromcp")
        check("the app config: label micromcp, name micromcp.django",
              (cfg.label, cfg.name, type(cfg).__name__),
              ("micromcp", "micromcp.django", "MicromcpConfig"))
        import mmtest_order
        check("each app's mcp.py imported at startup, in INSTALLED_APPS order",
              mmtest_order.ORDER, ["mmtest_app_b", "mmtest_app_a"])
        for k in KINDS:
            check(f"[{k}] the autodiscovered tool is in tools/list through the view",
                  "discovered_ping" in names(rpc(caller(k), "tools/list"), "tools"), True)
    section("sections 3 and 5: the package, the app, autodiscovery", package)

    def settings_honored():
        check("MCP: name and version from MICROMCP['MCP']", (app.mcp.name, app.mcp.version),
              ("mmtest", "1.2.0"))
        r = rpc(caller("WSGI"), "server/discover")
        info = ((r.result or {}).get("_meta") or {}).get(META_SERVER) or {}
        check("  serverInfo carries them", (info.get("name"), info.get("version")),
              ("mmtest", "1.2.0"))
        check("PATH: the default, /mcp", reverse("micromcp:endpoint"), "/mcp")
        if HAVE_TASKS:
            j = app.jobs
            check("JOBS: given keys replace the defaults one by one (wait kept at 20.0)",
                  (j.wait, j.max_age, j.salt), (20.0, 3600.0, "mmtest.salt"))
        for k in KINDS:
            r = rpc(caller(k), "tools/list", headers={"Origin": ALLOWED})
            check(f"[{k}] SERVER allowed_origins: a listed Origin is served, with CORS",
                  (r.status, r.headers.get("access-control-allow-origin")), (200, ALLOWED))
    section("section 4: settings are honored", settings_honored)

    def view_and_urls():
        for k in KINDS:
            r = rpc(caller(k), "server/discover")
            check(f"[{k}] the endpoint answers at /mcp", (r.status, "supportedVersions" in
                                                          (r.result or {})), (200, True))
            r = caller(k).http("GET", "/mcp/server-card")
            check(f"[{k}] the Server Card at the server's derived path, /mcp/server-card",
                  (r.status, r.headers.get("content-type"), (r.body or {}).get("name")),
                  (200, SERVER_CARD_MIME, "com.example/mmtest"))
            r = rpc(caller(k, "plain"), "tools/call", {"name": "ident_sync", "arguments": {}},
                    headers={"Origin": "https://evil.example"})
            check(f"[{k}] a cross-origin POST with a valid session cookie: 403", r.status, 403)
            r = call(caller(k, "plain", csrf=True), "ident_sync")
            check(f"[{k}] no Origin, a session cookie, CSRF checks on: served as that user",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["plain"].pk)}))
        for label, v in (("make_view(mcp)", views["plain"]), ("micromcp.django.view", app.view)):
            check(f"{label} is an async view", inspect.iscoroutinefunction(v), True)
            check(f"{label} is CSRF-exempt", getattr(v, "csrf_exempt", False), True)
        for k in KINDS:
            r = call(caller(k, "plain"), "ident_sync", path="/x/plain")
            check(f"[{k}] a make_view view routed by the project serves its own MCP",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["plain"].pk)}))
    section("section 6: the view and the URLs", view_and_urls)

    def handlers():
        from django.core.handlers.asgi import ASGIHandler
        handler = ASGIHandler()
        cookie = Client()
        cookie.force_login(U["plain"])
        sid = cookie.cookies[settings.SESSION_COOKIE_NAME].value
        sess = {"Cookie": f"{settings.SESSION_COOKIE_NAME}={sid}"}
        r = asgi_rpc(handler, "tools/call", {"name": "ident_sync", "arguments": {}},
                     headers=sess)
        check("[ASGIHandler] a plain call, as the session's user",
              (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["plain"].pk)}))
        r = asgi_rpc(handler, "tools/call", {"name": "progress_count", "arguments": {"n": 3}},
                     progress="p1", headers=sess)
        progress = [f for f in r.frames if f.get("method") == "notifications/progress"]
        check("[ASGIHandler] a Context tool streams SSE",
              (r.status, r.headers.get("content-type", "").split(";")[0]),
              (200, "text/event-stream"))
        check("  in several body messages, not one buffer", len(r.chunks or []) >= 2, True)
        check("  three progress frames, then the result",
              (len(progress), r.sc), (3, {"n": 3, "sub": str(U["plain"].pk)}))
        r = call(caller("ASGI", "plain"), "progress_count", {"n": 2}, progress="p2")
        check("[ASGI test client] a Context tool streams SSE frames",
              (r.headers.get("content-type", "").split(";")[0],
               len([f for f in r.frames if f.get("method") == "notifications/progress"]), r.sc),
              ("text/event-stream", 2, {"n": 2, "sub": str(U["plain"].pk)}))
        r = call(caller("WSGI", "plain"), "progress_count", {"n": 2}, progress="p3")
        # ASSUMPTION: "one buffered response" may be SSE frames or plain JSON;
        # either way it is one 200 holding the result.
        check("[WSGI] a Context tool's stream arrives as one response holding the result",
              (r.status, r.sc), (200, {"n": 2, "sub": str(U["plain"].pk)}))
        # Found by the second adversarial review (after 0.5.2): under the WSGI
        # handler a streamed tool that raised Unauthorized before its first
        # frame was answered 200 text/event-stream; ASGI answered 401/403 with
        # the challenge.
        for tool in ("stream_denied", "stream_scope"):
            seen = {k: call(caller(k), tool, progress="p6") for k in KINDS}
            check(f"{tool}: Unauthorized before the first frame is the same on both transports",
                  {k: (r.status, bool(r.headers.get("www-authenticate")))
                   for k, r in seen.items()},
                  {k: (seen["ASGI"].status, True) for k in KINDS})
            check(f"{tool}:   and an error status, not a stream",
                  seen["ASGI"].status in (401, 403), True)
        # Through 0.5.2 Django warned, for a streamed reply under the WSGI
        # handler, that it had to consume an async iterator.
        hdrs, raw = envelope("tools/call", {"name": "stream_request", "arguments": {}},
                             progress="p5")
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            resp = Client().generic("POST", ENDPOINT, data=raw, content_type="application/json",
                                    headers=hdrs)
            b"".join(resp)
        check("[WSGI] the streamed response raises no warning from Django",
              [str(w.message)[:80] for w in seen], [])
    section("section 6: both handlers, streaming", handlers)

    def identity():
        pk = str(U["plain"].pk)
        for k in KINDS:
            for tool in ("ident_sync", "ident_async"):
                r = call(caller(k, "plain"), tool)
                sc = r.sc or {}
                check(f"[{k}] {tool}: a logged-in user's principal is {{'sub': str(pk)}}",
                      sc.get("who"), {"sub": pk})
                check(f"[{k}] {tool}:   a dict subclass with .user, that user",
                      (sc.get("is_dict"), sc.get("type") != "dict", sc.get("has_user"),
                       sc.get("user_pk")), (True, True, True, U["plain"].pk))
                check(f"[{k}] {tool}:   get_user/aget_user give who.user itself",
                      sc.get("get_user_is_user"), True)
                r = call(caller(k), tool)
                check(f"[{k}] {tool}: anonymous is None (and get_user(None) is None)",
                      ((r.sc or {}).get("who"), (r.sc or {}).get("get_user_is_user")),
                      (None, True))
    section("section 7: the principal", identity)

    def make_view_identity():
        pk = str(U["plain"].pk)
        main = threading.main_thread().name
        get_user_model().objects.create_superuser("inactive_super", email="i@example.test",
                                                  password=None, is_active=False)
        for k in KINDS:
            anon = caller(k)
            for mode in ("sync", "async"):
                p = f"/x/{mode}"
                AUTH_THREADS.clear()
                r = call(anon, "ident_sync", path=p, headers={"X-Test-User": "plain"})
                check(f"[{k}] authenticate= {mode}: its user is the caller",
                      (r.status, (r.sc or {}).get("who")), (200, {"sub": pk}))
                if mode == "sync":
                    # sync_to_async(thread_sensitive=True): under the WSGI
                    # handler that is the request's own (here the main)
                    # thread; under ASGI it is never the event loop's thread.
                    on_main = bool(AUTH_THREADS) and AUTH_THREADS[-1] == main
                    check(f"[{k}] authenticate= sync: run thread-sensitively",
                          on_main, k == "WSGI")
                r = call(anon, "ident_sync", path=p)
                check(f"[{k}] authenticate= {mode} returning None: anonymous",
                      (r.status, (r.sc or {}).get("who")), (200, None))
                r = call(anon, "ident_sync", path=p, headers={"X-Test-User": "deny"})
                check(f"[{k}] authenticate= {mode} raising Unauthorized: 401 with the challenge",
                      (r.status, r.headers.get("www-authenticate", "").startswith("Bearer")),
                      (401, True))
                n = len(LOGGED)
                r = call(anon, "ident_sync", path=p, headers={"X-Test-User": "boom"})
                check(f"[{k}] authenticate= {mode} raising anything else: 500",
                      r.status, 500)
                check(f"[{k}]   logged", len(LOGGED) > n, True)
                check(f"[{k}]   without the exception's text", SECRET_MARK in r.raw.decode(),
                      False)
            r = call(anon, "ident_sync", path="/x/async_obj", headers={"X-Test-User": "plain"})
            check(f"[{k}] authenticate= an object with async __call__: its user is the caller",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": pk}))
            # Through 0.5.2 a user with is_active false (a token issued before
            # the account was disabled, say) was a caller, and passed
            # LOGIN_REQUIRED and the staff and superuser guards.
            r = call(anon, "ident_sync", path="/x/sync", headers={"X-Test-User": "inactive_super"})
            check(f"[{k}] authenticate= returns an inactive user: anonymous",
                  (r.status, (r.sc or {}).get("who", "missing")), (200, None))
            # Found by review after 0.6.0: a user loaded with .only("id") had
            # `is_active` read on the event loop, a query Django refuses: 500.
            for name, want in (("plain", {"sub": pk}), ("inactive_super", None)):
                r = call(anon, "ident_sync", path="/x/sync", headers={"X-Test-User": f"only:{name}"})
                check(f"[{k}] authenticate= returns {name} with is_active deferred: read",
                      (r.status, (r.sc or {}).get("who", "missing")), (200, want))
            # Through 0.5.2 AUTHENTICATE ran before the Origin, Content-Type and
            # JSON checks: a request refused anyway still cost a lookup.
            AUTH_THREADS.clear()
            hdrs = {"X-Test-User": "plain"}
            refused = (call(anon, "ident_sync", path="/x/sync",
                            headers={**hdrs, "Origin": "https://evil.example"}).status,
                       call(anon, "ident_sync", path="/x/sync",
                            headers={**hdrs, "Content-Type": "text/plain"}).status,
                       anon.http("POST", "/x/sync", b"{not json",
                                 {**envelope("tools/list")[0], **hdrs}).status)
            check(f"[{k}] Origin, Content-Type and JSON refused before authenticate= runs",
                  (refused, AUTH_THREADS), ((403, 400, 400), []))
            r = call(caller(k, "plain"), "ident_sync", path="/x/none")
            check(f"[{k}] with authenticate= set, request.user is not consulted",
                  (r.status, (r.sc or {}).get("who")), (200, None))
            r = call(caller(k, "plain"), "ident_sync", path="/x/plain")
            check(f"[{k}] make_view without authenticate=: request.user",
                  (r.sc or {}).get("who"), {"sub": pk})
            r = call(anon, "ident_sync", path="/x/login")
            check(f"[{k}] make_view(login_required=True): anonymous gets 401 Bearer",
                  (r.status, r.headers.get("www-authenticate", "")[:6]), (401, "Bearer"))
            r = call(caller(k, "plain"), "ident_sync", path="/x/login")
            check(f"[{k}] make_view(login_required=True): a logged-in user is served",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": pk}))
            # Found by the second adversarial review (after 0.5.2):
            # authenticate=lambda request: request.user returned the lazy
            # user, which was evaluated on the event loop and answered 500.
            r = call(caller(k, "plain"), "ident_sync", path="/x/lazy")
            check(f"[{k}] authenticate=lambda request: request.user: a logged-in user is the caller",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": pk}))
            r = call(caller(k), "ident_sync", path="/x/lazy")
            check(f"[{k}] authenticate=lambda request: request.user: anonymous is anonymous",
                  (r.status, (r.sc or {}).get("who", "missing")), (200, None))
            # Found by the third review (after 0.5.2): only one lazy level was
            # unwrapped, and a lazy object wrapping request.user was a 500.
            # Refusing it again (a simplification after 0.5.2) broke django-otp,
            # whose middleware makes request.user exactly that.
            r = call(caller(k, "plain"), "ident_sync", path="/x/lazy2")
            check(f"[{k}] authenticate= a lazy object wrapping request.user: that user",
                  (r.status, (r.sc or {}).get("who")), (200, {"sub": pk}))
            # Found by the third review (after 0.5.2): a user never saved
            # (pk None) became {"sub": "None"}, one identity for every such
            # user, each able to read the others' tasks.
            with collected("micromcp.django", logging.WARNING) as warned:
                r = call(anon, "ident_sync", path="/x/unsaved")
            check(f"[{k}] authenticate= returns an unsaved user: anonymous",
                  (r.status, (r.sc or {}).get("who", "missing")), (200, None))
            # Fourth review (after 0.5.2): logged once per process, not per
            # request (a client could flood the log). WSGI runs first.
            check(f"[{k}]   with a warning on micromcp.django saying so, once per process",
                  any("unsaved user" in m for m in warned), k == "WSGI")
            r = call(anon, "ident_sync", path="/x/unsaved_login")
            check(f"[{k}]   and under login_required, 401", r.status, 401)
        # Found by the second adversarial review (after 0.5.2): a server whose
        # view requires login, driven outside the view (a raw ASGI mount), had
        # no request to read a user from and served every caller as anonymous
        # and allowed. Not transport-specific: no view is involved.
        raw_status = {name: asgi_rpc(views[name].server, "tools/list").status
                      for name in ("login", "plain")}
        check("a login_required view's .server driven as a raw ASGI app: 401; without: 200",
              raw_status, {"login": 401, "plain": 200})
    section("section 7: who the caller is (make_view)", make_view_identity)

    def other_servers():
        # Found by the third review (after 0.5.2): the request being answered
        # was not tied to the server answering it. A handler of one view that
        # drove another view's server in process made that server apply the
        # outer view's rules and user: a login_required server served an
        # anonymous outer caller, and a server's own authenticate= was never
        # called.
        pk = str(U["plain"].pk)
        RELAY_TARGETS.update(login=views["login"].server, sync=views["sync"].server,
                             own=views["relay"].server)
        for k in KINDS:
            for tool in ("relay_async", "relay_sync"):
                r = call(caller(k), tool, {"target": "login"}, path="/x/relay")
                check(f"[{k}] {tool}: an anonymous caller of an open view, its handler driving "
                      f"a login_required view's server: that server's 401", r.sc,
                      {"status": 401, "who": None})
            # That server has no request of its own to give its authenticate=:
            # its caller is anonymous, not the outer view's user.
            r = call(caller(k, "plain"), "relay_async", {"target": "sync"}, path="/x/relay")
            check(f"[{k}] a logged-in caller's handler driving a server with its own "
                  f"authenticate=: the outer user is not lent to it", r.sc,
                  {"status": 200, "who": None})
            # The same server driven again from its own handler: the same
            # request, so the same caller.
            r = call(caller(k, "plain"), "relay_async", {"target": "own"}, path="/x/relay")
            check(f"[{k}] a handler driving its own view's server in process: the same caller",
                  r.sc, {"status": 200, "who": {"sub": pk}})
        # Found by the fifth review (after 0.5.2): a streamed call's caller
        # lasted until its body ended under ASGI, so a body never read left
        # it open for good. It now ends when the view returns, while the body
        # is still being read: the handler calls in process only once the
        # test has the response object, and is anonymous then.
        hdrs, raw = envelope("tools/call", {"name": "relay_stream",
                                            "arguments": {"target": "own"}}, progress="p1")
        c = caller("ASGI", "plain")
        STREAM_GATE.clear()

        async def streamed():
            resp = await c.c.generic("POST", "/x/relay", data=raw,
                                     content_type="application/json", headers=hdrs)
            STREAM_GATE.set()
            return resp, b"".join([x async for x in resp.streaming_content])
        try:
            resp, data = c._run(streamed())
        finally:
            STREAM_GATE.set()
        r = Reply(resp.status_code, {k.lower(): v for k, v in resp.items()}, data)
        check("[ASGI] a streamed call's handler driving its own server after the view "
              "returned, while the stream is open: anonymous", (bool(r.frames), r.sc),
              (True, {"status": 200, "who": None}))
    section("section 7: a server reads only the requests it answers", other_servers)

    def outlived():
        # Found by the fourth review (after 0.5.2): the request's caller was
        # in the context every task it started copies, so work that outlived
        # the request and called the same server in process was answered as
        # that request's user, from its stale user object (a user deactivated
        # since was still served). The caller now ends with the request.
        LATER_SERVER[:] = [views["later"].server]
        want = {"status": 401, "who": None}
        for k in KINDS:
            # Under the WSGI handler the request's event loop ends with it, and
            # a task or coroutine on it is cancelled: only a thread outlives it.
            hows = ("thread",) if k == "WSGI" else ("thread", "coroutine", "task")
            loop = ServerLoop() if k == "ASGI" else None
            try:
                c = Caller(k, U["plain"], loop=loop)
                LATER_GATE.clear()
                for how in hows:
                    key = f"{k}-{how}"
                    LATER_DONE[key] = threading.Event()
                    if how == "task":
                        r = call(c, "later_task", {"key": key}, path="/x/later", declare=True)
                        got = (r.result or {}).get("resultType")
                    else:
                        r = call(c, "later_spawn", {"key": key, "how": how}, path="/x/later")
                        got = r.sc
                    check(f"[{k}] {how} started by a logged-in caller's request",
                          got, "task" if how == "task" else {"started": True})
                LATER_GATE.set()
                for how in hows:
                    key = f"{k}-{how}"
                    LATER_DONE[key].wait(60)
                    check(f"[{k}] {how} that calls its own login_required server in process "
                          f"after the request returned: anonymous, 401", LATER.get(key), want)
            finally:
                LATER_GATE.set()
                if loop is not None:
                    loop.close()
        # Found by the fifth review (after 0.5.2): under ASGI a streamed
        # call's caller closed only when its body ended, so a body never read
        # (a disconnect, a middleware replacing the response) left it open
        # and work the handler started was served as the stale user. Under
        # WSGI the view reads the stream whole before it returns.
        loop = ServerLoop()
        try:
            c = Caller("ASGI", U["plain"], loop=loop)
            LATER_GATE.clear()
            key = "ASGI-unread-stream"
            LATER_DONE[key] = threading.Event()
            hdrs, raw = envelope("tools/call", {"name": "later_stream",
                                                "arguments": {"key": key}}, progress="u1")
            resp = c._run(c.c.generic("POST", "/x/later", data=raw,
                                      content_type="application/json", headers=hdrs))
            check("[ASGI] a streamed call by a logged-in caller, its body never read",
                  (resp.status_code, resp.streaming), (200, True))
            LATER_GATE.set()
            LATER_DONE[key].wait(60)
            check("[ASGI]   a coroutine its handler started that calls its own login_required "
                  "server in process: anonymous, 401", LATER.get(key), want)
        finally:
            LATER_GATE.set()
            loop.close()
    section("section 7: work that outlives its request is not its caller", outlived)

    def wsgi_timeout():
        # Found by the third review (after 0.5.2): under Django's WSGI handler
        # SERVER["timeout"] bound nothing, and a handler that never ended
        # held the worker for good (a stream buffering keepalives meanwhile).
        for tool, progress in (("stuck", None), ("stuck_stream", "t1")):
            n = len(LOGGED)
            t0 = time.monotonic()
            r = call(caller("WSGI"), tool, path="/x/timed", progress=progress)
            took = time.monotonic() - t0
            check(f"[WSGI] {tool}: a call waiting in asyncio past the server's timeout: "
                  f"500 / -32603", r.error, (500, -32603, "Internal error"))
            if tool == "stuck":
                # Found by review after 0.6.0: it sent "id": null, which the
                # schema's RequestId (a string or an integer) does not allow.
                check(f"[WSGI] {tool}:   its error carries no id, as the WSGI Server's",
                      "id" in r.body, False)
            # Not before the timeout ran out (no upper bound).
            check(f"[WSGI] {tool}:   no sooner than timeout seconds", took >= TIMED_TIMEOUT,
                  True)
            check(f"[WSGI] {tool}:   logged", any("exceeded timeout" in rec.getMessage()
                                                  for rec in LOGGED[n:]), True)
            check(f"[WSGI] {tool}:   and the handler is cancelled",
                  TIMED_ENDED[tool].wait(60), True)
        r = call(caller("ASGI"), "outlasts_timeout", path="/x/timed")
        check("[ASGI] micromcp sets no bound: a call outlasting the server's timeout is served",
              (r.status, r.sc), (200, {"done": True}))
    section("section 6: the server's timeout under the WSGI handler", wsgi_timeout)

    def guards():
        # Found by review after 0.5.2: the promise that db_guard and
        # permission_required run on the request's thread (so Django closes
        # its connection) was untested; thread_sensitive=False passed.
        main = threading.main_thread().name
        backends = [f"{__name__}.ThreadBackend", "django.contrib.auth.backends.ModelBackend"]
        for k in KINDS:
            GUARD_THREADS.clear()
            call(caller(k, "plain"), "g_thread")
            check(f"[{k}] db_guard runs on the request's thread under WSGI, off the loop "
                  f"under ASGI", bool(GUARD_THREADS) and GUARD_THREADS[-1] == main, k == "WSGI")
            GUARD_THREADS.clear()
            with override_settings(AUTHENTICATION_BACKENDS=backends):
                call(caller(k, "perm"), "g_perm")
            check(f"[{k}] permission_required too",
                  bool(GUARD_THREADS) and GUARD_THREADS[-1] == main, k == "WSGI")
        everyone = (None, "plain", "staff", "super", "perm")
        for k in KINDS:
            for who in everyone:
                c = caller(k, who)
                label = who or "anonymous"
                listed = set(names(rpc(c, "tools/list"), "tools")) & set(GUARDS_ADMIT)
                want = {g for g, admit in GUARDS_ADMIT.items() if who in admit}
                check(f"[{k}] {label}: tools/list shows exactly the guards that admit it",
                      sorted(listed), sorted(want))
                for g, admit in GUARDS_ADMIT.items():
                    r = call(c, g)
                    if who in admit:
                        check(f"[{k}] {label}: {g} callable", (r.status, r.sc), (200, {"ok": True}))
                    else:
                        check(f"[{k}] {label}: {g} is an unknown tool", r.error,
                              (400, -32602, f"Unknown tool: {g}"))
                uris = names(rpc(c, "resources/list"), "resources", "uri")
                check(f"[{k}] {label}: a staff_required resource listed only for staff",
                      "mmtest://staff-only" in uris, who in ("staff", "super"))
                check(f"[{k}] {label}:   an unguarded one for everyone", "mmtest://open" in uris,
                      True)
                prompts = names(rpc(c, "prompts/list"), "prompts")
                check(f"[{k}] {label}: a login_required prompt listed only when logged in",
                      "member_prompt" in prompts, who is not None)
        async def async_fn(who):
            return True

        async def async_gen_fn(who):
            yield True
        def gen_fn(who):
            yield True

        class GenCall:
            def __call__(self, who):
                yield True
        # db_guard is for sync functions. Found by the second adversarial
        # review (after 0.5.2), see GUARDS_ADMIT (g_qs, g_coro): an async def;
        # by the third, as g_agen: an async generator function; by the
        # fourth, as g_gen: a generator function, and behind a partial.
        check("db_guard of an async def, an async generator function, a generator "
              "function, a partial of an async def: TypeError at once",
              [kind(raised(lambda f=fn: db_guard(f)))
               for fn in (async_fn, async_gen_fn, gen_fn, functools.partial(async_fn))],
              ["TypeError"] * 4)
        # A callable that hides what it returns is made, and refused when it
        # runs: its result is not a bool, so the guard raises, and so denies.
        made = db_guard(GenCall())
        check("db_guard(an object whose __call__ is a generator function): made, then "
              "refused when it runs", kind(raised(lambda: asyncio.run(made(None)))), "TypeError")
        # Found by the review of that change (after 0.5.2): `who is not None and ...` gives
        # None for an anonymous caller, and every such evaluation was logged
        # as an error. None is a quiet no.
        with collected("micromcp", logging.WARNING) as logged:
            got = asyncio.run(db_guard(lambda who: who and True)(None))
        check("db_guard returning None: no, and nothing logged", (got, logged), (False, []))

        # Found by the review of the simplification (after 0.5.2): ahas_perms skips a
        # backend with no ahas_perm, and a user model may have none at all;
        # has_perms is what decides.
        class SyncOnlyUser:
            pk, is_authenticated, is_active = 7, True, True

            def has_perms(self, perms):
                return perms == ("auth.view_group",)
        from micromcp.django.auth import UserPrincipal
        g = permission_required("auth.view_group")
        check("permission_required asks has_perms (a user with no ahas_perms)",
              asyncio.run(g(UserPrincipal(SyncOnlyUser()))), True)
        # Found by the review of that fix (after 0.5.2): the test above could not tell
        # has_perms from ahas_perms. A sync-only backend that refuses, ahead
        # of one that grants, refuses; ahas_perms skipped it and allowed.
        backends = [f"{__name__}.RefusingBackend", "django.contrib.auth.backends.ModelBackend"]
        g = permission_required("auth.view_group")
        with override_settings(AUTHENTICATION_BACKENDS=backends):
            user = get_user_model().objects.get(pk=U["perm"].pk)
            check("permission_required: a sync-only backend's PermissionDenied refuses",
                  asyncio.run(g(UserPrincipal(user))), False)
        # Found by the same review (after 0.5.2): the docs say any non-bool denies; an int
        # (a .count()) was untested.
        with collected("micromcp", logging.WARNING):
            got = raised(lambda: asyncio.run(db_guard(lambda who: 1)(None)))
        check("db_guard returning an int (a .count()): raises, so denies", kind(got), "TypeError")
        # And closing a returned coroutine (never awaited) was untested.
        import gc
        import warnings

        async def never():
            return True
        with warnings.catch_warnings(record=True) as warned, \
                collected("micromcp", logging.WARNING):
            warnings.simplefilter("always")
            raised(lambda: asyncio.run(db_guard(lambda who: never())(None)))
            gc.collect()
        check("db_guard returning a coroutine closes it: no 'never awaited' warning",
              [str(w.message) for w in warned if issubclass(w.category, RuntimeWarning)], [])
        # And the lazy-object depth limit was untested.
        from micromcp.django.views import _concrete
        # Found by review after 0.5.2: with no AUTHENTICATE, a request.user
        # already read (django-otp's lazy object around AuthenticationMiddleware's)
        # gave a lazy object as the caller's user.
        from micromcp.django.views import _request_user

        class Req:
            pass
        req = Req()
        req.user = SimpleLazyObject(lambda: SimpleLazyObject(lambda: U["plain"]))
        req.user._setup()
        check("a request.user already read, wrapping a lazy user: the user itself",
              type(asyncio.run(_request_user(req))) is get_user_model(), True)
        deep = target = object()
        for _ in range(8):                      # the 8 levels the CHANGELOG promises
            deep = SimpleLazyObject(lambda d=deep: d)
        check("8 nested lazy objects resolve",
              asyncio.run(_concrete(deep)) is target, True)
        check("  and 9: TypeError",
              kind(raised(lambda: asyncio.run(_concrete(SimpleLazyObject(lambda: deep))))),
              "TypeError")
        g = permission_required("auth.view_group")
        check("permission_required(...) is an async guard",
              inspect.iscoroutinefunction(g)
              or inspect.iscoroutinefunction(type(g).__call__), True)
        for label, args in (("no permission", ()), ("a non-string", (5,)),
                            ("a string and a non-string", ("auth.view_group", None)),
                            ("a list", (["auth.view_group"],))):
            check(f"permission_required with {label}: TypeError at once",
                  kind(raised(lambda a=args: permission_required(*a))), "TypeError")
    section("section 7: guards", guards)

    def users():
        User = get_user_model()
        check("get_user(None) is None", get_user(None), None)
        check("aget_user(None) is None", asyncio.run(aget_user(None)), None)
        plain = {"sub": str(U["plain"].pk)}
        got = get_user(dict(plain))
        check("get_user of a plain dict {'sub': pk}: that user (a query by pk)",
              (type(got) is User, getattr(got, "pk", None)), (True, U["plain"].pk))
        got = asyncio.run(aget_user(dict(plain)))
        check("aget_user of a plain dict: that user", getattr(got, "pk", None), U["plain"].pk)
        gone = User.objects.create_user("gone")
        gone_pk = str(gone.pk)
        gone.delete()
        e = raised(lambda: get_user({"sub": gone_pk}))
        check("get_user of a deleted user: the model's DoesNotExist",
              isinstance(e, User.DoesNotExist), True)
        e = raised(lambda: asyncio.run(aget_user({"sub": gone_pk})))
        check("aget_user of a deleted user: DoesNotExist", isinstance(e, User.DoesNotExist), True)
        inactive = User.objects.create_user("inactive", is_active=False)
        check("neither checks is_active", get_user({"sub": str(inactive.pk)}).pk, inactive.pk)
    section("section 7: get_user and aget_user", users)

    def no_authenticate_call():
        from django.contrib.auth import authenticate
        from django.contrib.auth.signals import user_login_failed
        fired = []

        def receiver(sender, credentials, **kw):
            fired.append(credentials)
        user_login_failed.connect(receiver, weak=False)
        try:
            authenticate(username="nobody", password="wrong")
            check("(control: a failed authenticate() does send user_login_failed)", len(fired), 1)
            fired.clear()
            for k in KINDS:
                call(caller(k), "ident_sync")
                rpc(caller(k), "tools/list")
                call(caller(k), "ident_sync", path="/x/plain")
                call(caller(k), "ident_sync", path="/x/login")
            check("anonymous requests never send user_login_failed", fired, [])
        finally:
            user_login_failed.disconnect(receiver)
    section("section 7: the app never calls django.contrib.auth.authenticate()",
            no_authenticate_call)

    def where_handlers_run():
        main = threading.main_thread().name
        n = get_user_model().objects.count()
        for k in KINDS:
            with EV_LOCK:
                EVENTS.clear()
            r = call(caller(k), "orm_count")
            check(f"[{k}] a sync tool on the ORM works", (r.status, (r.sc or {}).get("users")),
                  (200, n))
            t = (r.sc or {}).get("thread")
            check(f"[{k}]   on a worker thread, not the request's", t not in (None, main), True)

            def around():
                with EV_LOCK:
                    seq = [w for w, th in EVENTS if th == t]
                if "tool" not in seq:
                    return None
                i = seq.index("tool")
                return (seq[i - 1] if i else None, seq[i + 1] if i + 1 < len(seq) else None)
            got = wait_until(lambda: (around() or (None, None))[1] == "close") and around()
            check(f"[{k}]   close_old_connections() on that thread just before and just after",
                  got, ("close", "close"))
            r = call(caller(k), "orm_aget", {"username": "staff"})
            check(f"[{k}] an async tool on the async ORM works", (r.status, r.sc),
                  (200, {"pk": U["staff"].pk}))
    section("section 8: where handlers run", where_handlers_run)

    def tasks():
        if not HAVE_TASKS:
            skip(f"section 9 needs django.tasks (Django 6.0+); found {django.get_version()}")
            return
        pk = str(U["plain"].pk)
        tokens = TaskTokens(JOB_SECRET, salt="mmtest.salt")
        for k in KINDS:
            c = caller(k, "plain")
            r = call(c, "job_where", {"x": 1}, declare=True)
            h = r.result or {}
            check(f"[{k}] declares the extension: a task handle",
                  (r.status, h.get("resultType"), h.get("status")), (200, "task", "working"))
            check(f"[{k}]   ttlMs is JOBS['max_age']", h.get("ttlMs"), 3600 * 1000)
            check(f"[{k}]   the ID is signed with JOBS['secret'] under JOBS['salt']",
                  tokens.read(h.get("taskId", ""), time.time()) is not None, True)
            g = poll_task(c, h.get("taskId", ""))
            check(f"[{k}]   polling reads the result the worker computed",
                  ((g.result or {}).get("status"),
                   ((g.result or {}).get("result") or {}).get("structuredContent")),
                  ("completed", {"x": 1, "worker": True}))
            check(f"[{k}]   another user: Task not found",
                  rpc(caller(k, "staff"), "tasks/get", {"taskId": h.get("taskId")},
                      declare=True).error, NOT_FOUND)
            check(f"[{k}]   anonymous: Task not found",
                  rpc(caller(k), "tasks/get", {"taskId": h.get("taskId")}, declare=True).error,
                  NOT_FOUND)
            n = len(QueueBackend.ENQUEUED)
            r = call(c, "job_where", {"x": 2})
            check(f"[{k}] does not declare it: the result, computed in the queue worker",
                  (r.status, (r.result or {}).get("resultType"), r.sc),
                  (200, "complete", {"x": 2, "worker": True}))
            check(f"[{k}]   one job enqueued", len(QueueBackend.ENQUEUED), n + 1)
            r = call(c, "job_caller")
            check(f"[{k}] a queued job's Principal: a plain dict {{'sub': pk}}, no .user",
                  r.sc, {"type": "dict", "who": {"sub": pk}, "has_user": False,
                         "username": "plain", "worker": True})
            stored = QueueBackend.STORE[QueueBackend.ENQUEUED[-1]].kwargs
            check(f"[{k}]   what crossed the queue is exactly {{'sub': pk}}",
                  (stored, type(next(iter(stored.values()), None)).__name__),
                  ({"who": {"sub": pk}}, "dict"))
            r = call(c, "job_caller", declare=True)
            g = poll_task(c, (r.result or {}).get("taskId", ""))
            check(f"[{k}]   the same through a task handle",
                  ((g.result or {}).get("result") or {}).get("structuredContent"),
                  {"type": "dict", "who": {"sub": pk}, "has_user": False,
                   "username": "plain", "worker": True})
            r = call(caller(k), "job_caller")
            check(f"[{k}] an anonymous caller's job receives None", r.sc,
                  {"type": "NoneType", "who": None, "has_user": False, "username": None,
                   "worker": True})
            sig = len(ENQUEUE_SIGNALS)
            for declare in (True, False):
                r = call(c, "job_instant", {"x": 3}, declare=declare)
                check(f"[{k}] a backend that cannot read results (declare={declare}): inline",
                      ((r.result or {}).get("resultType"), r.sc),
                      ("complete", {"x": 3, "worker": False}))
            check(f"[{k}]   and nothing enqueued on it", ENQUEUE_SIGNALS[sig:], [])
    section("section 9: tasks", tasks)

    def checks():
        want = ["micromcp.W002"] if HAVE_TASKS else []
        msgs = micromcp_checks()
        check("checks: only W002 (a jobs tool on the immediate backend)", check_ids(msgs), want)
        deploy = micromcp_checks(deploy=True)
        check("checks --deploy: W001 too", check_ids(deploy), sorted(["micromcp.W001", *want]))
        if isinstance(deploy, Exception):
            return
        w1 = [m for m in deploy if m.id == "micromcp.W001"]
        if w1:
            m = w1[0]
            unguarded = [("ident_sync",), ("ident_async",), ("orm_count",), ("orm_aget",),
                         ("progress_count",), ("stream_request",), ("discovered_ping",),
                         ("open_doc", "mmtest://open"), ("open_prompt",)]
            if HAVE_TASKS:
                unguarded += [("job_where",), ("job_caller",), ("job_instant",)]
            t = text_of(m)
            named = [e[0] for e in unguarded if any(n in t for n in e)]
            check("W001 is a warning", m.level, WARNING)
            check(f"W001 names five of the {len(unguarded)} unguarded entries", len(named), 5)
            check("W001 names no guarded entry",
                  [n for n in ("g_login", "g_staff", "g_super", "g_perm", "member_prompt",
                               "mmtest://staff-only") if n in t], [])
        w2 = [m for m in msgs if m.id == "micromcp.W002"] if not isinstance(msgs, Exception) \
            else []
        if HAVE_TASKS and w2:
            t = text_of(w2[0])
            check("W002 is a warning", w2[0].level, WARNING)
            check("W002 names the tool", "job_instant" in t, True)
            check("W002 names the backend", any(s in t for s in ("immediate", "ImmediateBackend")),
                  True)
            check("W002 does not name a tool on a backend that can read results",
                  any(n in t for n in ("job_where", "job_caller")), False)
    section("section 11: checks on a working configuration", checks)


# ═════════════════════════════════════════════════════════════════════════════
# Child cases
# ═════════════════════════════════════════════════════════════════════════════
def case_defaults():
    import micromcp.django as app
    check("MICROMCP absent: MCP name is ROOT_URLCONF's first component", app.mcp.name,
          "mmtestsite")
    check("PATH default: the endpoint is /mcp", reverse("micromcp:endpoint"), "/mcp")
    check("get_server() is built with path='/mcp'", app.get_server().path, "/mcp")
    if HAVE_TASKS:
        check("JOBS default: wait is 20.0", app.jobs.wait, 20.0)
    for k in KINDS:
        r = rpc(Caller(k), "server/discover")
        info = ((r.result or {}).get("_meta") or {}).get(META_SERVER) or {}
        check(f"[{k}] LOGIN_REQUIRED default false: anonymous is served",
              (r.status, info.get("name")), (200, "mmtestsite"))
    check("no check fires on an empty registry", check_ids(micromcp_checks()), [])
    check("  nor with --deploy (nothing is unguarded)", check_ids(micromcp_checks(True)), [])


def case_own_route():
    import micromcp.django as app
    from django.urls import NoReverseMatch
    app.mcp.tool(ident_sync)
    for k in KINDS:
        r = call(Caller(k), "ident_sync", path="/api/mine")
        check(f"[{k}] the app's view routed by the project itself serves the endpoint",
              (r.status, (r.sc or {}).get("who", "missing")), (200, None))
    check("without the include there is no micromcp:endpoint",
          isinstance(raised(lambda: reverse("micromcp:endpoint")), NoReverseMatch), True)
    check("  and the server is built with no path=", app.get_server().path, None)


def case_small_body():
    import micromcp.django as app
    app.mcp.tool(open_prompt, name="small")
    pad = {"name": "small", "arguments": {}, "pad": "x" * 10000}
    hdrs, raw = envelope("tools/call", pad)
    hdrs["Content-Type"] = "application/json"
    ref = asgi_run(ASGIServer(MCP("ref", "1"), max_body=4096), "POST", "/mcp", hdrs, raw)
    check("(the reference: a plain ASGIServer with max_body=4096 answers 413)", ref.status, 413)
    for k in KINDS:
        r = Caller(k).http("POST", "/mcp", raw, dict(hdrs))
        # The message too: through 0.5.2 it named the server's max_body (4 MiB),
        # not the limit that applied.
        check(f"[{k}] a body over DATA_UPLOAD_MAX_MEMORY_SIZE: answered as the server answers "
              f"an oversized body, naming that limit", r.error,
              (413, ref.error[1], "request body exceeds 4096 bytes"))
        r = call(Caller(k), "small")
        check(f"[{k}]   (a small body is served)", r.status, 200)


def case_login():
    from micromcp.django import get_server
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    ep = "/tools/mcp"
    check("PATH honored: reverse('micromcp:endpoint')", reverse("micromcp:endpoint"), ep)
    check("  and get_server()'s path=", get_server().path, ep)

    def deny(headers):
        raise Unauthorized()
    ref = ASGIServer(MCP("ref", "1"), path=ep, resource_metadata=RM, authenticate=deny,
                     allowed_origins=[ALLOWED])
    want = asgi_rpc(ref, "tools/list", path=ep)
    challenge = want.headers.get("www-authenticate")
    check("(the reference challenge names the metadata document)",
          "oauth-protected-resource/tools/mcp" in (challenge or ""), True)
    bad_hdrs, _ = envelope("tools/list")
    bad_hdrs["Content-Type"] = "application/json"
    bad = asgi_run(ref, "POST", ep, bad_hdrs, b"{not json")
    pre_h = {"Origin": ALLOWED, "Access-Control-Request-Method": "POST",
             "Access-Control-Request-Headers": "content-type, mcp-protocol-version"}
    pre = asgi_run(ref, "OPTIONS", ep, pre_h)
    for k in KINDS:
        anon = Caller(k)
        r = rpc(anon, "tools/list", path=ep)
        check(f"[{k}] LOGIN_REQUIRED, anonymous: 401 as when authenticate raises Unauthorized",
              (r.status, r.error[1], r.headers.get("www-authenticate")),
              (401, want.error[1], challenge))
        r = call(Caller(k, U["plain"]), "ident_sync", path=ep)
        check(f"[{k}] LOGIN_REQUIRED, logged in: served as that user",
              (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["plain"].pk)}))
        r = anon.http("POST", ep, b"{not json", dict(bad_hdrs))
        check(f"[{k}] a malformed request is still answered as malformed",
              r.error[:2], bad.error[:2])
        check(f"[{k}]   (not 401)", r.status != 401, True)
        r = anon.http("OPTIONS", ep, b"", dict(pre_h))
        check(f"[{k}] an OPTIONS preflight needs no user", (r.status, pre.status != 401),
              (pre.status, True))
        r = anon.http("GET", "/.well-known/oauth-protected-resource/tools/mcp")
        check(f"[{k}] the RFC 9728 document at the derived path, for anyone",
              (r.status, r.body), (200, RM))
        r = rpc(anon, "tools/list", path="/mcp")
        check(f"[{k}] nothing at the default path when PATH is set", r.status, 404)
    check("E004 silent: AuthenticationMiddleware is installed", check_ids(micromcp_checks()), [])
    check("W001 silent with --deploy: LOGIN_REQUIRED is true",
          check_ids(micromcp_checks(deploy=True)), [])


def case_auth_path():
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    check("E004 silent: AUTHENTICATE is set (no AuthenticationMiddleware)",
          check_ids(micromcp_checks()), [])
    for k in KINDS:
        c = Caller(k)
        r = call(c, "ident_sync", headers={"X-Test-User": "staff"})
        check(f"[{k}] AUTHENTICATE as a dotted path (sync): its user is the caller",
              (r.status, (r.sc or {}).get("who"), (r.sc or {}).get("user_pk")),
              (200, {"sub": str(U["staff"].pk)}, U["staff"].pk))
        r = call(c, "ident_sync")
        check(f"[{k}] it returns None, LOGIN_REQUIRED: 401 Bearer",
              (r.status, r.headers.get("www-authenticate", "")[:6]), (401, "Bearer"))
        r = call(c, "ident_sync", headers={"X-Test-User": "deny"})
        check(f"[{k}] it raises Unauthorized: 401", r.status, 401)
        r = call(c, "ident_sync", headers={"X-Test-User": "boom"})
        check(f"[{k}] it raises anything else: 500", (r.status, SECRET_MARK in r.raw.decode()),
              (500, False))


def case_auth_async():
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    for k in KINDS:
        c = Caller(k, U["plain"])
        r = call(c, "ident_sync")
        check(f"[{k}] AUTHENTICATE (an async callable) returning None, with a logged-in "
              f"session: anonymous (request.user not consulted)", (r.status, (r.sc or {})
                                                                    .get("who")), (200, None))
        r = call(c, "ident_sync", headers={"X-Test-User": "staff"})
        check(f"[{k}] its user is the caller", (r.sc or {}).get("who"),
              {"sub": str(U["staff"].pk)})
        r = call(c, "ident_sync", headers={"X-Test-User": "deny"})
        check(f"[{k}] it raises Unauthorized: 401 Bearer",
              (r.status, r.headers.get("www-authenticate", "")[:6]), (401, "Bearer"))
        r = call(c, "ident_sync", headers={"X-Test-User": "boom"})
        check(f"[{k}] it raises anything else: 500", r.status, 500)


def case_token_mw():
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    app.mcp.tool(ident_async)
    want = {"sub": str(U["staff"].pk)}
    for k in KINDS:
        anon = Caller(k)
        for header, how in (("X-Token-After", "after AuthenticationMiddleware, request.user "
                                              "and request._cached_user"),
                            ("X-Token-Before", "before AuthenticationMiddleware, "
                                               "request._cached_user"),
                            ("X-Token-User", "after AuthenticationMiddleware, request.user "
                                             "alone")):
            for tool in ("ident_sync", "ident_async"):
                r = call(anon, tool, headers={header: "staff"})
                check(f"[{k}] a token middleware sets the user {how}: {tool} is served as "
                      f"that user", (r.status, (r.sc or {}).get("who"),
                                     (r.sc or {}).get("user_pk")), (200, want, U["staff"].pk))
        r = call(anon, "ident_sync", headers={"X-Token-After": "nobody"})
        check(f"[{k}] the middleware finds no user: anonymous, 401 Bearer",
              (r.status, r.headers.get("www-authenticate", "")[:6]), (401, "Bearer"))
        r = call(Caller(k, U["plain"]), "ident_sync", headers={"X-Token-After": "staff"})
        check(f"[{k}] a logged-in session with the after-middleware: the session's user "
              f"(the middleware leaves it)", (r.sc or {}).get("who"), {"sub": str(U["plain"].pk)})
        # Nothing evaluated request.user: the app reads it with auser(), so under
        # the ASGI handler no sync query runs on the event loop (Django would
        # raise SynchronousOnlyOperation, a 500).
        r = call(Caller(k, U["perm"]), "ident_async")
        check(f"[{k}] a session user no middleware touched: served as that user",
              (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["perm"].pk)}))


def case_lazy_mw():
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    for k in KINDS:
        # Loading it queries the database: under the ASGI handler that must
        # happen off the event loop (Django would raise SynchronousOnlyOperation).
        r = call(Caller(k), "ident_sync", headers={"X-Token-Lazy": "staff"})
        check(f"[{k}] no AuthenticationMiddleware, a lazy request.user from another middleware: "
              f"loaded off the event loop, served as that user",
              (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["staff"].pk)}))
        r = call(Caller(k), "ident_sync")
        check(f"[{k}]   it loads as None: anonymous", (r.status, (r.sc or {}).get("who")),
              (200, None))


def case_own_mw():
    import micromcp.django as app
    migrate()
    U = make_users()
    app.mcp.tool(ident_sync)
    # Through 0.5.2 this was the error E004, "every request would be answered
    # 401", though the project's own middleware sets request.user.
    msgs = micromcp_checks()
    check("LOGIN_REQUIRED, no AuthenticationMiddleware, a project middleware: W003 only",
          check_ids(msgs), ["micromcp.W003"])
    if not isinstance(msgs, Exception) and msgs:
        check("  a warning naming that middleware",
              (msgs[0].level, "__main__.lazy_user_no_auth" in msgs[0].msg), (WARNING, True))
    for k in KINDS:
        r = call(Caller(k), "ident_sync", headers={"X-Token-Lazy": "staff"})
        check(f"[{k}]   and the middleware's user is served",
              (r.status, (r.sc or {}).get("who")), (200, {"sub": str(U["staff"].pk)}))


def case_atomic():
    import micromcp.django as app
    app.mcp.tool(ident_sync)
    from django.db import connections
    check("(ATOMIC_REQUESTS on both databases)",
          [connections.settings[a]["ATOMIC_REQUESTS"] for a in ("default", "other")],
          [True, True])
    # Through 0.5.2 every request was a 500: Django refuses ATOMIC_REQUESTS on
    # an async view not marked non-atomic.
    for k in KINDS:
        r = call(Caller(k), "ident_sync")
        check(f"[{k}] ATOMIC_REQUESTS on every database: the endpoint is served",
              (r.status, (r.sc or {}).get("who", "missing")), (200, None))


def case_legacy():
    import micromcp.django as app
    app.jobs.tool(app.mcp)(job_where)
    app.jobs.tool(app.mcp, required=True)(job_required)
    start_worker()
    for k in KINDS:
        n = len(QueueBackend.ENQUEUED)
        r = call(Caller(k), "job_where", {"x": 4}, legacy=True)
        check(f"[{k}] a 2025-era client: the result, computed in the queue worker",
              (r.status, r.sc), (200, {"x": 4, "worker": True}))
        check(f"[{k}]   one job enqueued", len(QueueBackend.ENQUEUED), n + 1)
        r = call(Caller(k), "job_required", {"x": 5}, legacy=True)
        check(f"[{k}] a 2025-era call to a required task tool is waited for too",
              (r.status, r.sc), (200, {"x": 5, "worker": True}))
        r = call(Caller(k), "job_required", {"x": 6})
        check(f"[{k}] a 2026 client that did not declare: required still answers -32021",
              r.error[:2], (400, -32021))


def case_wait_none():
    import micromcp.django as app
    app.jobs.tool(app.mcp)(job_where)
    start_worker()
    check("JOBS['wait'] None: jobs.wait is None", app.jobs.wait, None)
    for k in KINDS:
        n = len(QueueBackend.ENQUEUED)
        r = call(Caller(k), "job_where", {"x": 7})
        check(f"[{k}] a client that cannot poll: run in the web process",
              (r.status, r.sc), (200, {"x": 7, "worker": False}))
        check(f"[{k}]   nothing enqueued", len(QueueBackend.ENQUEUED), n)
        r = call(Caller(k), "job_where", {"x": 8}, declare=True)
        check(f"[{k}] a declaring client still gets a task handle",
              (r.result or {}).get("resultType"), "task")


def case_wait_small():
    import micromcp.django as app
    app.jobs.tool(app.mcp)(job_where)
    app.jobs.tool(app.mcp)(job_held)
    HOLD.add("job_held")
    start_worker()
    check("JOBS['wait']: jobs.wait", app.jobs.wait, 0.5)
    # job_where is handed off: the worker has run it before enqueue returns,
    # so it finishes within the half second however slow the machine is.
    # (Left to the worker's own pace, a loaded machine could take longer than
    # the wait, and the answer would be the timeout instead.)
    QueueBackend.HANDOFF.add("job_where")
    for k in KINDS:
        r = call(Caller(k), "job_where", {"x": 9})
        check(f"[{k}] a job that finishes within wait: its result", r.sc,
              {"x": 9, "worker": True})
        HOLD.add("job_held")
        t0 = time.monotonic()
        r = call(Caller(k), "job_held", {"x": 10})
        took = time.monotonic() - t0
        check(f"[{k}] a job that outlasts wait: isError, still running",
              ((r.result or {}).get("isError"), r.text()),
              (True, "job_held is still running after 0.5 seconds; it was not stopped, and "
                     "this client cannot collect its result later"))
        # Not before the wait ran out. (No upper bound: the text above already
        # names the 0.5 seconds, and a loaded machine may take much longer.)
        check(f"[{k}]   answered no sooner than wait seconds", took >= 0.5, True)
        res = QueueBackend.STORE[QueueBackend.ENQUEUED[-1]]
        check(f"[{k}]   the job is not stopped: still queued", str(res.status), "READY")
        release("job_held")
        check(f"[{k}]   and a worker still runs it",
              wait_until(lambda: str(res.status) == "SUCCESSFUL"), True)


def case_immediate():
    import micromcp.django as app
    app.jobs.tool(app.mcp)(job_where)
    for k in KINDS:
        sig = len(ENQUEUE_SIGNALS)
        for declare in (True, False):
            r = call(Caller(k), "job_where", {"x": 11}, declare=declare)
            check(f"[{k}] Django's default ImmediateBackend (declare={declare}): inline",
                  (r.status, (r.result or {}).get("resultType"), r.sc),
                  (200, "complete", {"x": 11, "worker": False}))
        check(f"[{k}]   nothing enqueued", ENQUEUE_SIGNALS[sig:], [])
    msgs = micromcp_checks()
    check("W002 fires", check_ids(msgs), ["micromcp.W002"])
    if not isinstance(msgs, Exception) and msgs:
        t = text_of(msgs[0])
        check("  naming the tool and the backend",
              ("job_where" in t, any(s in t for s in ("default", "ImmediateBackend"))),
              (True, True))


def case_store():
    import micromcp.django as app
    from micromcp.django import login_required
    migrate()
    U = make_users()
    app.mcp.tool(local_task, task=True, guards=[login_required])
    check("SERVER['tasks'] given: no E002", check_ids(micromcp_checks()), [])
    check("W001 silent with --deploy when everything is guarded",
          check_ids(micromcp_checks(deploy=True)), [])
    # An in-process task runs on the event loop of the request that started
    # it. A real ASGI server runs one loop for every request; the ASGI caller
    # here is given one too (ServerLoop). On a loop of the request's own
    # (asyncio.run) the task would be cancelled when the request returned,
    # unless it happened to finish first, which made "completes" depend on
    # the machine's speed. LOCAL_GATE keeps the task running until the test
    # has seen it outlive its request, so that race cannot be won by luck.
    for k in KINDS:
        if k == "WSGI":
            # The design is silent here. An in-process task runs on the server's
            # event loop, and under Django's WSGI handler that loop lasts one
            # request (README, Tasks), so the task is cancelled with it. The
            # gate is open: nothing here waits on it.
            LOCAL_GATE.set()
            r = call(Caller(k, U["plain"]), "local_task", declare=True)
            check(f"[{k}] an in-process task tool gets a handle from the given store",
                  (r.result or {}).get("resultType"), "task")
            skip("[WSGI]   completion of an in-process task under the WSGI handler: the "
                 "request's loop ends with the request (design silent)")
            continue
        LOCAL_GATE.clear()
        server_loop = ServerLoop()
        try:
            c = Caller(k, U["plain"], loop=server_loop)
            r = call(c, "local_task", declare=True)
            check(f"[{k}] an in-process task tool gets a handle from the given store",
                  (r.result or {}).get("resultType"), "task")
            tid = (r.result or {}).get("taskId", "")
            g = rpc(c, "tasks/get", {"taskId": tid}, declare=True)
            check(f"[{k}]   it is still working after its request returned",
                  (g.result or {}).get("status"), "working")
            LOCAL_GATE.set()
            g = poll_task(c, tid)
            check(f"[{k}]   and completes", ((g.result or {}).get("status"),
                                              ((g.result or {}).get("result") or {})
                                              .get("structuredContent")),
                  ("completed", {"done": True}))
        finally:
            LOCAL_GATE.set()
            server_loop.close()


def case_e002():
    import micromcp.django as app
    app.mcp.tool(local_task, task=True)
    msgs = micromcp_checks()
    check("E002: an in-process task tool and no store", check_ids(msgs), ["micromcp.E002"])
    e = raised(app.get_server)
    check("  get_server() raises", e is not None, True)
    if not isinstance(msgs, Exception) and msgs and e is not None:
        check("  E002 is an error", msgs[0].level >= ERROR, True)
        check("  its message is the exception's", msgs[0].msg, str(e))
    r = rpc(Caller("WSGI"), "tools/list")
    check("the first request fails as the check does (500)", r.status, 500)


def case_e003_short():
    import micromcp.django as app
    app.jobs.tool(app.mcp)(job_where)
    msgs = micromcp_checks()
    check("E003: a jobs tool, no JOBS secret, a short SECRET_KEY: an error saying so",
          [(m.id, m.level >= ERROR, "cannot sign" in m.msg) for m in msgs]
          if not isinstance(msgs, Exception) else msgs, [("micromcp.E003", True, True)])
    # Each SECRET_KEY the signer refuses, through the jobs check alone
    # (Django's own checks read these settings too). Found by the third
    # review (after 0.5.2): a key UTF-8 cannot encode made the check raise.
    # By the fourth: an empty key (Django raises on reading it) made it
    # raise, and an int passed (bytes(n) is n zero bytes). By the review of
    # the simplification: any object exposing 32 bytes passed, and a
    # memoryview (docs/design/hardening.md). The check asks the signer's own
    # rule (micromcp.tasks), so it accepts exactly the keys that sign.
    from micromcp.django import checks as app_checks
    import array
    for label, key in (("a lone surrogate", "\udcff" * 40), ("empty", ""), ("an int", 10 ** 6),
                       ("an array of 32 bytes", array.array("i", [1] * 8)),
                       ("a memoryview of 40 bytes", memoryview(b"x" * 40))):
        with override_settings(SECRET_KEY=key):
            got = app_checks.check_job_secret()
        check(f"E003: a SECRET_KEY that is {label}, not a crash",
              [(m.id, "cannot sign" in m.msg) for m in got], [("micromcp.E003", True)])


def case_e003_secret():
    import micromcp.django as app
    from micromcp.django import login_required
    app.jobs.tool(app.mcp, guards=[login_required])(job_where)
    check("E003 silent with JOBS['secret'] set (W002 silent on a queue backend)",
          check_ids(micromcp_checks()), [])
    check("W001 silent with --deploy when everything is guarded",
          check_ids(micromcp_checks(deploy=True)), [])


def case_e003_nojobs():
    import micromcp.django as app
    app.mcp.tool(ident_sync)
    check("E003 silent with no jobs tool; E004 silent with LOGIN_REQUIRED false",
          check_ids(micromcp_checks()), [])
    for k in KINDS:
        r = call(Caller(k), "ident_sync")
        check(f"[{k}] no AuthenticationMiddleware: the caller is anonymous",
              (r.status, (r.sc or {}).get("who")), (200, None))


def case_e004():
    msgs = micromcp_checks()
    check("E004: LOGIN_REQUIRED, no AUTHENTICATE, no AuthenticationMiddleware, only Django's "
          "own middleware", check_ids(msgs), ["micromcp.E004"])
    if not isinstance(msgs, Exception) and msgs:
        check("  an error", msgs[0].level >= ERROR, True)
    # Found by the third review (after 0.5.2): a MIDDLEWARE entry that is not
    # a str (AttributeError) escaped the check; it is an entry it could not
    # examine: W003. A module that raises SystemExit on import is not caught
    # (a simplification after 0.5.2): Django's own import of it exits the same way.
    from micromcp.django import checks as app_checks
    with override_settings(MIDDLEWARE=[*MW_NOAUTH, "mmtest_exit_mw.Middleware"]):
        got = None
        try:
            app_checks.check_login_possible()
        except SystemExit:
            got = "SystemExit"
    check("a middleware module that exits on import: SystemExit, as Django's own import",
          got, "SystemExit")
    # Found by review after 0.5.2: with the SystemExit case gone, nothing
    # covered a module raising anything else on import (except ImportError).
    for label, entry, named in (("an entry that is not a str", 42, "42"),
                                ("a module that raises RuntimeError on import",
                                 "mmtest_broken_mw.Middleware", "mmtest_broken_mw")):
        with override_settings(MIDDLEWARE=[*MW_NOAUTH, entry]):
            try:
                got = app_checks.check_login_possible()
            except BaseException as e:  # noqa: BLE001 - a check that raises is the finding
                got = e
        check(f"{label} in MIDDLEWARE: W003 naming it as not examined, not a crash",
              [(m.id, named in m.msg, "could not be examined" in m.msg) for m in got]
              if isinstance(got, list) else f"raised {type(got).__name__}",
              [("micromcp.W003", True, True)])

    # Found by the fourth review (after 0.5.2): settings of unexpected types
    # made checks raise. ROOT_URLCONF is read for the default MCP name.
    class Unreadable:
        def __bool__(self):
            raise RuntimeError("unreadable")
        __iter__ = __bool__
    with override_settings(MIDDLEWARE=Unreadable()):
        got = app_checks.check_login_possible()
    check("a check that raises anyway: one E005 naming the check and the exception class",
          [(m.id, "check_login_possible" in m.msg, "RuntimeError" in m.msg) for m in got],
          [("micromcp.E005", True, True)])
    with override_settings(ROOT_URLCONF=5):
        got = raised(app_checks.check_settings) or app_checks.check_settings()
    check("ROOT_URLCONF not a str: the settings check runs (no AttributeError)", got, [])


def case_e004_subclass():
    # Through 0.5.2 only the exact dotted path counted.
    check("E004 silent: a subclass of AuthenticationMiddleware is in MIDDLEWARE",
          check_ids(micromcp_checks()), [])


def case_bad_conf():
    import micromcp.django as app
    _value, ids, word = BAD_CONF[CHILD]
    msgs = micromcp_checks()
    got = check_ids(msgs)
    errs = [] if isinstance(msgs, Exception) else [m for m in msgs if m.level >= ERROR]
    check(f"MICROMCP = {_value!r}: an error check, {' or '.join(sorted(ids))}",
          isinstance(got, list) and len(errs) == 1 and errs[0].id in ids, True)
    if not isinstance(got, list) or len(got) != 1:
        print(f"        checks: {got!r}")
    e = raised(app.get_server)
    check("  reading the setting raises ImproperlyConfigured" if ids == {"micromcp.E001"}
          else "  get_server() refuses it",
          kind(e) if ids == {"micromcp.E001"} else e is not None,
          "ImproperlyConfigured" if ids == {"micromcp.E001"} else True)
    if errs and e is not None:
        if word:
            check(f"  the message names {word}", (word in errs[0].msg, word in str(e)),
                  (True, True))
        if errs[0].id == "micromcp.E001" and isinstance(e, ImproperlyConfigured):
            check("  the check's message is the exception's", errs[0].msg, str(e))


# ═════════════════════════════════════════════════════════════════════════════
# Dispatch
# ═════════════════════════════════════════════════════════════════════════════
# Only a guard against a hung child: on a starved machine, with the others
# running beside it, a child that takes a second here can take minutes.
CHILD_TIMEOUT = 900


def run_child(name):
    try:
        p = subprocess.run([sys.executable, HERE, "--child", name], capture_output=True,
                           text=True, timeout=CHILD_TIMEOUT, stdin=subprocess.DEVNULL,
                           env=dict(os.environ))
        return name, p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        return name, None, out, f"timed out after {CHILD_TIMEOUT} s"


def collect(name, code, out, err):
    global OK, FAIL
    passes = fails = skips = 0
    for line in out.splitlines():
        s = line.strip()
        if re.fullmatch(r"\d+ passed, \d+ failed", s):
            continue
        if s.startswith("PASS "):
            OK, passes = OK + 1, passes + 1
        elif s.startswith("FAIL "):
            FAIL, fails = FAIL + 1, fails + 1
        elif s.startswith("SKIP "):
            skips += 1
        if s:
            print(line if line.startswith(" ") or s.startswith("[") else f"[{name}] {line}")
    if code not in (0, 1) or (code == 1 and not fails) or not (passes or fails or skips):
        FAIL += 1
        print(f"  FAIL  [{name}] the child process exited {code}")
        for ln in (err or "").strip().splitlines()[-15:]:
            print(f"        {ln}")


if CHILD:
    def _run_case():
        globals()[CASES[CHILD]["run"]]()
    section(f"child case {CHILD}", _run_case)
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{OK} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)

# The children run in parallel while the parent runs its own checks.
_pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2))
_futures = [_pool.submit(run_child, name) for name in CASES]
try:
    parent()
finally:
    say("child processes (settings that differ from the parent's)")
    for f in _futures:
        collect(*f.result())
    _pool.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
