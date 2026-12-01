"""Reading and validating `settings.MICROMCP`, and the app's `mcp` and `jobs`.

Nothing here touches settings at import: Django imports this package while
it is still loading apps."""

from __future__ import annotations

import threading

from micromcp import MCP, DjangoTasks

# key -> (default, accepted types, what the message calls them)
_KEYS = {
    "MCP": ({}, (dict,), "a dict of keyword arguments for MCP(...)"),
    "SERVER": ({}, (dict,), "a dict of keyword arguments for the server"),
    "JOBS": ({}, (dict,), "a dict of keyword arguments for DjangoTasks(...)"),
    "LOGIN_REQUIRED": (False, (bool,), "a bool"),
    "AUTHENTICATE": (None, None, "a callable, or a dotted path to one"),
    "PATH": ("mcp", (str,), "a str, the route relative to the URL include"),
}
JOBS_DEFAULTS = {"wait": 20.0}
_JOBS_KEYS = ("wait", "max_age", "secret", "salt")
# The app sets these itself; a project that could override them would lose
# the identity rules, the database hygiene, or the routing the app promises.
APP_SERVER_KEYS = ("authenticate", "thread_scope", "path", "fallback")


def problems(raw) -> list[str]:
    """What is wrong with a `MICROMCP` value, as messages that name the fix;
    empty when it is usable. Builds nothing that stays: an `MCP` and a
    `DjangoTasks` are made and dropped to check their arguments."""
    if not isinstance(raw, dict):
        return [f"settings.MICROMCP must be a dict, not {type(raw).__name__}"]
    out = []
    for key in raw:
        if key not in _KEYS:
            out.append(f"settings.MICROMCP has an unknown key {key!r} (expected one of "
                       f"{', '.join(_KEYS)})")
    for key, (_, types, what) in _KEYS.items():
        if key not in raw:
            continue
        value = raw[key]
        if key == "AUTHENTICATE":
            ok = value is None or isinstance(value, str) or callable(value)
        else:
            ok = isinstance(value, types)
        if not ok:
            out.append(f"settings.MICROMCP[{key!r}] must be {what}, not {type(value).__name__}")
    if out:
        return out
    if raw.get("PATH", "mcp").startswith("/"):
        out.append("settings.MICROMCP['PATH'] is relative to the URL include: drop the "
                   "leading '/'")
    for key in ("MCP", "SERVER", "JOBS"):
        bad = [k for k in raw.get(key, {}) if not isinstance(k, str)]
        if bad:
            out.append(f"settings.MICROMCP[{key!r}] keys must be strs, not {bad[0]!r}")
    if out:
        return out
    # Found by the fourth review (after 0.5.2): MCP(...) took these as they
    # came, and the server took any timeout (each request then a 500).
    for key in ("name", "version"):
        value = raw.get("MCP", {}).get(key, "")
        if not isinstance(value, str):
            out.append(f"settings.MICROMCP['MCP'][{key!r}] must be a str, not "
                       f"{type(value).__name__}")
    timeout = raw.get("SERVER", {}).get("timeout")
    if timeout is not None and (isinstance(timeout, bool)
                                or not isinstance(timeout, (int, float))
                                or not 0 <= timeout < float("inf")):
        shown = timeout if isinstance(timeout, (int, float)) else type(timeout).__name__
        out.append(f"settings.MICROMCP['SERVER']['timeout'] must be None or a finite number "
                   f"of seconds (0: no limit), not {shown}")
    taken = [k for k in raw.get("SERVER", {}) if k in APP_SERVER_KEYS]
    if taken:
        out.append(f"settings.MICROMCP['SERVER'] cannot set {taken[0]!r}: the app sets it "
                   f"(use MICROMCP['AUTHENTICATE'] for the caller and MICROMCP['PATH'] for "
                   f"the route)")
    unknown = [k for k in raw.get("JOBS", {}) if k not in _JOBS_KEYS]
    if unknown:
        out.append(f"settings.MICROMCP['JOBS'] has an unknown key {unknown[0]!r} (expected "
                   f"one of {', '.join(_JOBS_KEYS)})")
    if out:
        return out
    try:
        MCP(**mcp_options(raw))
    except (TypeError, ValueError) as e:
        out.append(f"settings.MICROMCP['MCP']: {e}")
    try:
        DjangoTasks(**{**JOBS_DEFAULTS, **raw.get("JOBS", {})})
    except (TypeError, ValueError) as e:
        out.append(f"settings.MICROMCP['JOBS']: {e}")
    return out


def raw_setting():
    from django.conf import settings
    return getattr(settings, "MICROMCP", {})


def read() -> dict:
    """`settings.MICROMCP` with every key present, or ImproperlyConfigured
    with the first problem, the message system check micromcp.E001 shows."""
    from django.core.exceptions import ImproperlyConfigured
    raw = raw_setting()
    found = problems(raw)
    if found:
        raise ImproperlyConfigured(found[0])
    conf = {k: raw.get(k, default) for k, (default, _, _) in _KEYS.items()}
    conf["JOBS"] = {**JOBS_DEFAULTS, **conf["JOBS"]}
    return conf


def mcp_options(raw) -> dict:
    """MCP(...)'s keyword arguments: `name` defaults to the first component
    of ROOT_URLCONF, the project's package."""
    from django.conf import settings
    options = dict(raw.get("MCP", {}))
    if "name" not in options:
        root = getattr(settings, "ROOT_URLCONF", None)
        options["name"] = (root if isinstance(root, str) and root else "django").split(".")[0]
    return options


def authenticate_callable(value):
    """The `AUTHENTICATE` value as a callable (a dotted path is imported), or
    None; ImproperlyConfigured when the path does not import."""
    if value is None or callable(value):
        return value
    from django.core.exceptions import ImproperlyConfigured
    from django.utils.module_loading import import_string
    try:
        found = import_string(value)
    except ImportError as e:
        raise ImproperlyConfigured(f"settings.MICROMCP['AUTHENTICATE'] {value!r} does not "
                                   f"import: {e}") from e
    if not callable(found):
        raise ImproperlyConfigured(f"settings.MICROMCP['AUTHENTICATE'] {value!r} is not "
                                   f"callable")
    return found


# -- the app's registry and runner -------------------------------------------

def _new(before: dict, after: dict):
    """Names whose entry is new or replaced, by identity: the registry makes
    a fresh entry for every registration."""
    return [name for name, entry in after.items() if before.get(name) is not entry]


class AppMCP(MCP):
    """The app's `MCP`: an ordinary one that also remembers which entries were
    registered without guards, for system check micromcp.W001. The registry
    keeps guards in its entries' private fields, so the app records them
    where they are given instead."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.unguarded: dict[tuple[str, str], bool] = {}   # (kind, name) -> True if no guard

    def _tracked(self, kind, attrs, guards, register):
        before = [dict(getattr(self, a)) for a in attrs]
        out = register()
        for attr, old in zip(attrs, before, strict=True):
            for name in _new(old, getattr(self, attr)):
                self.unguarded[(kind, name)] = not guards
        return out

    def _either(self, kind, attrs, fn, sup, **options):
        # Direct (`mcp.tool(f)`) or decorator (`@mcp.tool(...)`) use alike.
        guards = options["guards"]
        if fn is not None:
            return self._tracked(kind, attrs, guards, lambda: sup(fn, **options))
        wrap = sup(None, **options)
        return lambda f: self._tracked(kind, attrs, guards, lambda: wrap(f))

    def tool(self, fn=None, *, guards=(), **options):
        guards = tuple(guards)
        return self._either("tool", ("tools",), fn, super().tool, guards=guards, **options)

    def prompt(self, fn=None, *, guards=(), **options):
        guards = tuple(guards)
        return self._either("prompt", ("prompts",), fn, super().prompt, guards=guards,
                            **options)

    def resource(self, uri, *, guards=(), **options):
        guards = tuple(guards)
        wrap = super().resource(uri, guards=guards, **options)
        return lambda f: self._tracked("resource", ("resources", "templates"), guards,
                                       lambda: wrap(f))

    def skill(self, source, *, guards=(), **options):
        guards = tuple(guards)
        sup = super().skill
        return self._tracked("resource", ("skills",), guards,
                             lambda: sup(source, guards=guards, **options))


class AppTasks(DjangoTasks):
    """The app's `DjangoTasks`. It remembers each tool's task (for the system
    checks), and hands Django a plain dict for the caller: the principal is a
    dict subclass carrying the user, which a queue should never see, whatever
    its backend does with mappings."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.registered: dict = {}              # tool name -> django.tasks Task

    def add(self, mcp, fn, job, **options):
        before = dict(mcp.tools)
        out = super().add(mcp, fn, job, **options)
        for name in _new(before, mcp.tools):
            self.registered[name] = job
        return out

    def enqueue(self, tool, job, kwargs):
        from .auth import UserPrincipal
        plain = {k: dict(v) if isinstance(v, UserPrincipal) else v for k, v in kwargs.items()}
        return super().enqueue(tool, job, plain)


_lock = threading.Lock()
_built: dict = {}


def built(name):
    """The app's `mcp` or `jobs` if it has been built, else None."""
    return _built.get(name)


def app_mcp() -> AppMCP:
    got = _built.get("mcp")
    if got is None:
        with _lock:
            got = _built.get("mcp")
            if got is None:
                got = _built["mcp"] = AppMCP(**mcp_options(read()))
    return got


def app_jobs() -> AppTasks:
    got = _built.get("jobs")
    if got is None:
        import django
        from django.core.exceptions import ImproperlyConfigured
        if django.VERSION < (6, 0):
            raise ImproperlyConfigured(
                f"micromcp.django.jobs needs Django 6.0 or later (django.tasks); this is "
                f"Django {django.get_version()}. Everything else in micromcp.django works.")
        with _lock:
            got = _built.get("jobs")
            if got is None:
                got = _built["jobs"] = AppTasks(**read()["JOBS"])
    return got
