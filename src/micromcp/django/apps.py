"""The app config: `INSTALLED_APPS = [..., "micromcp.django"]`."""

from __future__ import annotations

from django.apps import AppConfig


class MicromcpConfig(AppConfig):
    """Imports each installed app's `mcp` module at startup, in
    INSTALLED_APPS order, as the admin does with `admin.py` (an import error
    in one propagates), and registers the system checks."""

    name = "micromcp.django"
    label = "micromcp"
    verbose_name = "micromcp"
    default = True

    def ready(self):
        from django.core.signals import setting_changed
        from django.utils.module_loading import autodiscover_modules

        from . import checks, views
        checks.register()
        setting_changed.connect(views.reset, dispatch_uid="micromcp.django.reset")
        autodiscover_modules("mcp")
