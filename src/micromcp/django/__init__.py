"""micromcp as a Django app (experimental): the caller is Django's user,
handlers run under Django's rules, task tools go through the queue, and
system checks report what cannot work. See docs/django.md.

    INSTALLED_APPS = [..., "micromcp.django"]
    urlpatterns = [..., path("", include("micromcp.django.urls"))]

    # reports/mcp.py, imported at startup
    from micromcp.django import mcp, jobs, permission_required

`mcp` (the app's `MCP`) and `jobs` (its `DjangoTasks`) are built on first
access from `settings.MICROMCP`, so importing this package needs configured
settings only when one of them is used. `micromcp.contrib.django` is the
low-level layer under it, for a project that wants none of this."""

from __future__ import annotations

import django

if django.VERSION < (5, 2):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        f"micromcp.django needs Django 5.2 or later; this is Django {django.get_version()}")

from .auth import (  # noqa: E402 - after the version check, which names the fix
    aget_user, db_guard, get_user, login_required, permission_required, staff_required,
    superuser_required,
)
from .views import get_server, make_view, view
from .widgets import widget_routes

__all__ = [
    "mcp", "jobs", "view", "make_view", "get_server", "get_user", "aget_user",
    "login_required", "staff_required", "superuser_required", "permission_required",
    "db_guard", "widget_routes",
]


def __getattr__(name):
    # Built on first access, then the real object: `from micromcp.django
    # import mcp` binds the MCP itself, not a proxy.
    if name == "mcp":
        from .conf import app_mcp
        return app_mcp()
    if name == "jobs":
        from .conf import app_jobs
        return app_jobs()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
