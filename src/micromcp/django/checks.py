"""System checks: a configuration that cannot work, and one open to anyone.
Registered by `MicromcpConfig.ready()`."""

from __future__ import annotations

from django.core import checks

from . import conf

_AUTH_MIDDLEWARE = "django.contrib.auth.middleware.AuthenticationMiddleware"


def _settings():
    """The settings, or None when E001 reports them: the other checks have
    nothing sound to look at then."""
    raw = conf.raw_setting()
    return None if conf.problems(raw) else conf.read()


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
    key = getattr(django_settings, "SECRET_KEY", "") or ""
    size = len(key.encode() if isinstance(key, str) else key)
    if size >= 32:
        return []
    return [checks.Error(
        f"SECRET_KEY is {size} bytes, and the task IDs of micromcp.django.jobs are signed "
        f"with it: they need at least 32, so the first task request would fail",
        hint="Use a longer SECRET_KEY (django-admin generates 50 characters), or give "
             "MICROMCP['JOBS']['secret'] a secret of its own (python -m micromcp secret).",
        id="micromcp.E003")]


def check_login_possible(app_configs=None, **kwargs):
    """micromcp.E004: LOGIN_REQUIRED, and nothing that could ever log a
    caller in."""
    settings = _settings()
    if settings is None or not settings["LOGIN_REQUIRED"] or settings["AUTHENTICATE"]:
        return []
    from django.conf import settings as django_settings
    if _AUTH_MIDDLEWARE in getattr(django_settings, "MIDDLEWARE", ()):
        return []
    return [checks.Error(
        "MICROMCP['LOGIN_REQUIRED'] is True, but nothing can authenticate a caller: "
        "MICROMCP['AUTHENTICATE'] is not set and AuthenticationMiddleware is not in "
        "MIDDLEWARE, so every request would be answered 401",
        hint=f"Add {_AUTH_MIDDLEWARE!r} to MIDDLEWARE (with a token middleware for MCP "
             f"clients), or set MICROMCP['AUTHENTICATE'].",
        id="micromcp.E004")]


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
