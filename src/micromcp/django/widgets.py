"""Django views served to MCP Apps widgets, registered on the app's `mcp`."""

from __future__ import annotations

from .auth import login_required


def widget_routes(prefixes, *, guards=(login_required,), methods=("GET",), **options):
    """Serve the views under `prefixes` to MCP Apps widgets: the app-only tool
    of `micromcp.apps.django.django_routes`, registered on the app's `mcp`.
    Returns the tool's name, for `Widget(route=...)`.

    The views see the MCP caller as `request.user`. The tool takes
    `login_required` as its guard unless `guards=` says otherwise, so an
    anonymous MCP client reaches no view; `guards=()` opens it (and system
    check micromcp.W001 names it).

    Only GET is served unless `methods=` names more (`("GET", "POST")` for a
    form): app-only is a label hosts honor, and a client that does not
    support MCP Apps may let its model call the tool, so a view that changes
    data is reachable only when you say so. `options` go to `django_routes`
    (`name`, `host`, `visibility`, `max_redirects`)."""
    from micromcp.apps.django import django_routes

    from .conf import app_mcp
    return django_routes(app_mcp(), prefixes=prefixes, guards=guards, methods=methods,
                         **options)
