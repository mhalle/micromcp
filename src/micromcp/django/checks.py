"""System checks: a configuration that cannot work, and one open to anyone.
Registered by `MicromcpConfig.ready()`."""

from __future__ import annotations

import functools

from django.core import checks

from . import conf

_AUTH_MIDDLEWARE = "django.contrib.auth.middleware.AuthenticationMiddleware"


def _never_raises(fn):
    """A check that reports, as micromcp.E005, what it could not examine
    instead of raising out of `manage.py check` (found by the fourth review,
    after 0.5.2: settings of unexpected types made several checks raise)."""
    @functools.wraps(fn)
    def check(app_configs=None, **kwargs):
        try:
            return fn(app_configs, **kwargs)
        except Exception as e:  # noqa: BLE001 - reported as a check error
            return [checks.Error(
                f"micromcp's system check {fn.__name__} could not run: it raised "
                f"{type(e).__name__}",
                hint="A setting it reads (MICROMCP, SECRET_KEY, MIDDLEWARE, ROOT_URLCONF) has "
                     "a value of an unexpected type.",
                id="micromcp.E005")]
    return check


def _settings():
    """The settings, or None when E001 reports them: the other checks have
    nothing sound to look at then."""
    raw = conf.raw_setting()
    return None if conf.problems(raw) else conf.read()


@_never_raises
def check_settings(app_configs=None, **kwargs):
    """micromcp.E001: MICROMCP is not a dict, has an unknown key, or a value
    of the wrong type (including an AUTHENTICATE path that does not import)."""
    found = conf.problems(conf.raw_setting())
    if not found:
        try:
            conf.authenticate_callable(conf.read()["AUTHENTICATE"])
        except Exception as e:
            found = [str(e)]
    return [checks.Error(msg, hint="See the settings reference in docs/django.md.",
                         id="micromcp.E001") for msg in found]


@_never_raises
def check_server(app_configs=None, **kwargs):
    """micromcp.E002: the server cannot be built from the settings and the
    registered tools. Built through get_server(), so the first request fails
    the same way."""
    if _settings() is None:
        return []
    from .views import get_server
    try:
        get_server()
    except Exception as e:
        return [checks.Error(str(e) or type(e).__name__,
                             hint=f"The MCP server cannot be built ({type(e).__name__}): fix "
                                  f"MICROMCP['SERVER'], or the registration the message names.",
                             id="micromcp.E002")]
    return []


@_never_raises
def check_job_secret(app_configs=None, **kwargs):
    """micromcp.E003: task tools on `jobs` would be signed with a SECRET_KEY
    too short to sign them, so the first task request would fail."""
    settings = _settings()
    jobs = conf.built("jobs")
    if settings is None or jobs is None or not jobs.registered:
        return []
    if settings["JOBS"].get("secret") is not None:
        return []
    from django.conf import settings as django_settings
    from django.core.exceptions import ImproperlyConfigured
    try:
        key = django_settings.SECRET_KEY
    except (ImproperlyConfigured, AttributeError):
        # Found by the fourth review (after 0.5.2): Django raises on reading
        # an empty or missing SECRET_KEY, and the check raised with it.
        key = None
    size = None
    if isinstance(key, str):
        try:
            size = len(key.encode())
        except UnicodeError:
            # A key UTF-8 cannot encode (a lone surrogate, say) cannot sign
            # anything (found by the third review).
            pass
    elif isinstance(key, (bytes, bytearray, memoryview)):
        # Only these: bytes(an int) is that many zero bytes (fourth review).
        size = len(bytes(key))
    if size is not None and size >= 32:
        return []
    what = ("SECRET_KEY is empty or not set" if key is None or size == 0 else
            f"SECRET_KEY is {size} bytes" if size is not None else
            "SECRET_KEY cannot be used (it is not a str UTF-8 can encode, or bytes)")
    return [checks.Error(
        f"{what}, and the task IDs of micromcp.django.jobs are signed with it: they need "
        f"at least 32 bytes, so the first task request would fail",
        hint="Use a longer SECRET_KEY (django-admin generates 50 characters), or give "
             "MICROMCP['JOBS']['secret'] a secret of its own (python -m micromcp secret).",
        id="micromcp.E003")]


_UNEXAMINED = object()


def _middleware_class(dotted):
    """The class (or factory) MIDDLEWARE names, or `_UNEXAMINED` when it is
    not a str or does not import (Django reports that itself). A check must
    not raise: a module that raises anything on import, SystemExit included,
    is an entry this check could not examine (found by the third review)."""
    from django.utils.module_loading import import_string
    if not isinstance(dotted, str):
        return _UNEXAMINED
    try:
        return import_string(dotted)
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001 - judged unknown, never raised from a check
        return _UNEXAMINED


def _sets_user(found) -> bool:
    from django.contrib.auth.middleware import AuthenticationMiddleware
    return isinstance(found, type) and issubclass(found, AuthenticationMiddleware)


def _django_own(dotted, found) -> bool:
    """Middleware Django itself ships: known not to set `request.user`
    unless it is AuthenticationMiddleware (RemoteUserMiddleware and its kin
    need AuthenticationMiddleware before them)."""
    if found is _UNEXAMINED:
        return False
    module = getattr(found, "__module__", None)
    if not isinstance(module, str):
        module = dotted.rpartition(".")[0]
    return module == "django" or module.startswith("django.")


@_never_raises
def check_login_possible(app_configs=None, **kwargs):
    """micromcp.E004: LOGIN_REQUIRED, and nothing that could ever log a
    caller in. micromcp.W003: LOGIN_REQUIRED, no AuthenticationMiddleware,
    but middleware this check cannot see into, which may set `request.user`
    itself (the app reads it)."""
    settings = _settings()
    if settings is None or not settings["LOGIN_REQUIRED"] or settings["AUTHENTICATE"]:
        return []
    from django.conf import settings as django_settings
    middleware = getattr(django_settings, "MIDDLEWARE", None) or ()
    try:
        middleware = list(middleware)
    except TypeError:
        middleware = [middleware]       # not a list: one entry, not examined
    found = [(dotted, _middleware_class(dotted)) for dotted in middleware]
    if any(_sets_user(cls) for _, cls in found):
        return []
    others = [dotted if cls is not _UNEXAMINED else
              f"{dotted!r} (which could not be examined)" if isinstance(dotted, str) else
              f"{dotted!r} (not a dotted path, so it could not be examined)"
              for dotted, cls in found if not _django_own(dotted, cls)]
    if others:
        return [checks.Warning(
            f"MICROMCP['LOGIN_REQUIRED'] is True, MICROMCP['AUTHENTICATE'] is not set, and "
            f"AuthenticationMiddleware is not in MIDDLEWARE: unless one of "
            f"{', '.join(others)} sets request.user, every request will be answered 401",
            hint=f"If your middleware sets request.user, silence this with "
                 f"SILENCED_SYSTEM_CHECKS = ['micromcp.W003']. Otherwise add "
                 f"{_AUTH_MIDDLEWARE!r} to MIDDLEWARE, or set MICROMCP['AUTHENTICATE'].",
            id="micromcp.W003")]
    return [checks.Error(
        "MICROMCP['LOGIN_REQUIRED'] is True, but nothing can authenticate a caller: "
        "MICROMCP['AUTHENTICATE'] is not set and AuthenticationMiddleware is not in "
        "MIDDLEWARE, so every request would be answered 401",
        hint=f"Add {_AUTH_MIDDLEWARE!r} to MIDDLEWARE (with a token middleware for MCP "
             f"clients), or set MICROMCP['AUTHENTICATE'].",
        id="micromcp.E004")]


@_never_raises
def check_open_entries(app_configs=None, **kwargs):
    """micromcp.W001 (--deploy): anonymous callers can reach unguarded tools,
    resources, or prompts."""
    settings = _settings()
    mcp = conf.built("mcp")
    if settings is None or settings["LOGIN_REQUIRED"] or mcp is None:
        return []
    open_ = [f"{kind} {name!r}" for (kind, name), unguarded in mcp.unguarded.items()
             if unguarded]
    if not open_:
        return []
    named = ", ".join(open_[:5]) + (f", and {len(open_) - 5} more" if len(open_) > 5 else "")
    return [checks.Warning(
        f"MICROMCP['LOGIN_REQUIRED'] is False and {len(open_)} "
        f"{'entry has' if len(open_) == 1 else 'entries have'} no guard, so anyone who can "
        f"reach the endpoint can use them: {named}",
        hint="Set MICROMCP['LOGIN_REQUIRED'] = True, or give each one guards=[...] "
             "(login_required, permission_required(...) from micromcp.django).",
        id="micromcp.W001")]


@_never_raises
def check_job_backends(app_configs=None, **kwargs):
    """micromcp.W002: a task tool whose backend cannot read results back
    runs every call in the web process."""
    jobs = conf.built("jobs")
    if jobs is None:
        return []
    out = []
    for name, task in jobs.registered.items():
        try:
            backend = task.get_backend()
        except Exception:
            continue                    # Django's own task checks report this
        if not backend.supports_get_result:
            out.append(checks.Warning(
                f"task tool {name!r} uses the task backend {task.backend!r} "
                f"({type(backend).__name__}), which cannot read results back: every call "
                f"to it runs in the web process, not on a queue",
                hint="Use a backend that stores results (django-tasks-db's DatabaseBackend, "
                     "say) for this task, if it should run in a worker.",
                id="micromcp.W002"))
    return out


def register():
    checks.register(check_settings)
    checks.register(check_server)
    checks.register(check_job_secret)
    checks.register(check_login_possible)
    checks.register(check_job_backends)
    checks.register(check_open_entries, checks.Tags.security, deploy=True)
