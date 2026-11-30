"""`path("", include("micromcp.django.urls"))`: the endpoint, named
`micromcp:endpoint`, and the documents the server answers beside it.

The documents' paths are derived from the settings as the server derives
them: the Server Card at the endpoint's path plus "/server-card" (when
`SERVER["server_card"]` is set), and the RFC 9728 document at
"/.well-known/oauth-protected-resource" plus the path of
`SERVER["resource_metadata"]["resource"]` (when that is set). The well-known
path is absolute, so this include routes it correctly only when the include
is at the root; under a prefix, route `view` at that path in the project's own
URLconf."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from django.urls import path

from micromcp import SERVER_CARD, WELL_KNOWN

from . import conf
from .views import view

app_name = "micromcp"


def _patterns():
    from django.core.exceptions import ImproperlyConfigured
    try:
        settings = conf.read()
    except ImproperlyConfigured:
        # Django's URL check imports this module: raising here would crash
        # `manage.py check` before system check micromcp.E001 could report
        # the setting. The default route serves until it is fixed, and the
        # first request raises the same error.
        return [path("mcp", view, name="endpoint")]
    route = settings["PATH"]
    server = settings["SERVER"]
    out = [path(route, view, name="endpoint")]
    if server.get("server_card") is not None:
        out.append(path(route.rstrip("/") + SERVER_CARD if route.rstrip("/")
                        else SERVER_CARD.lstrip("/"), view, name="server-card"))
    metadata = server.get("resource_metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("resource"), str):
        suffix = re.sub(r"/{2,}", "/", urlsplit(metadata["resource"]).path).rstrip("/")
        out.append(path(WELL_KNOWN.lstrip("/") + suffix, view, name="protected-resource"))
    return out


urlpatterns = _patterns()
