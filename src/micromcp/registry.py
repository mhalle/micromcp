"""The `MCP` registry: tools, resources, templates, prompts, and their guards."""

from __future__ import annotations

import base64
import copy
import datetime
import inspect
import json
import re
from urllib.parse import urlsplit

from ._constants import _NAME_RE, INVALID_PARAMS, SKILLS_EXT, TASKS_EXT, log

from .docstrings import _parse_doc
from .errors import Error, Unauthorized
from .schema import _fname, _hints, _input_schema, _output_schema, _unwrap
from .skills import build_skill

# The 2026 MetaObject key: an optional prefix of dot-separated labels (each
# starting with a letter) and a slash, then a name, which may be empty.
_LABEL = r"[a-zA-Z](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?"
_META_KEY_RE = re.compile(rf"^(?:({_LABEL}(?:\.{_LABEL})*)/)?"
                          r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?)?$")
_APP_MIME = "text/html;profile=mcp-app"


def _meta_ok(meta, what: str) -> dict:
    """Validate a `_meta` object the way the 2026 MetaObject schema does and
    return a detached JSON-clean copy. Reserved prefixes (`io.modelcontextprotocol/`,
    any `*.mcp/`) are refused: they belong to the protocol, not to handlers.
    The copy is what is checked, so a dict subclass whose items() differ from
    its keys cannot slip a reserved key past the check onto the wire."""
    if not isinstance(meta, dict) or not all(isinstance(k, str) for k in meta):
        # Before copying: json.dumps would quietly turn a key 5 into "5".
        raise ValueError(f"{what} meta must be a dict with string keys")
    try:
        copy = json.loads(json.dumps(meta, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} meta is not JSON-serializable: {exc}") from None
    for k in copy:
        m = _META_KEY_RE.fullmatch(k)       # not match: `$` allows a final newline
        if not m:
            raise ValueError(f"{what} meta key {k!r} is not a valid _meta key")
        labels = (m.group(1) or "").split(".")
        if len(labels) >= 2 and labels[1] in ("modelcontextprotocol", "mcp"):
            raise ValueError(f"{what} meta key {k!r} uses a reserved prefix")
    return copy


def _extensions_ok(extensions) -> dict:
    """Validate server extension declarations ({identifier: settings}) and
    return a detached copy. An identifier is a prefixed `_meta`-style key,
    such as `io.modelcontextprotocol/ui` or `com.example/feature`."""
    if not isinstance(extensions, dict):
        raise TypeError("extensions must be a dict of {identifier: settings dict}")
    for ident, settings in extensions.items():
        m = _META_KEY_RE.fullmatch(ident) if isinstance(ident, str) else None
        if not m or not m.group(1) or ident.endswith("/"):
            raise ValueError(f"extension identifier {ident!r} must be 'vendor-prefix/name', "
                             f"e.g. 'com.example/feature'")
        if ident == SKILLS_EXT:
            raise ValueError(f"{SKILLS_EXT} is declared by mcp.skill(), not by hand")
        if ident == TASKS_EXT:
            raise ValueError(f"{TASKS_EXT} is declared by mcp.tool(task=...), not by hand")
        if not isinstance(settings, dict):
            raise ValueError(f"extension {ident!r}: settings must be a dict ({{}} for none)")
    try:
        return json.loads(json.dumps(extensions, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"extension settings are not JSON-serializable: {exc}") from None


_AUDIENCE = ("user", "assistant")
# The RFC 3339 form JSON Schema's date-time, JavaScript's Date, and Python all
# read (uppercase T and Z): fromisoformat alone also takes week dates, basic
# format, and missing offsets.
_RFC3339_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                         r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})")


def _annotations_ok(ann, what: str) -> dict:
    """Validate content/resource `annotations` (audience, priority,
    lastModified) and return a detached copy. Unknown keys are refused, so a
    misspelled one fails here instead of being silently ignored by hosts. A
    `datetime` lastModified is rendered as ISO 8601."""
    if not isinstance(ann, dict):
        raise ValueError(f"{what} annotations must be a dict")
    unknown = sorted(str(k) for k in ann if k not in ("audience", "priority", "lastModified"))
    if unknown:
        raise ValueError(f"{what} annotations: unknown key(s) {unknown} "
                         f"(expected audience, priority, lastModified)")
    out = {}
    if "audience" in ann:
        aud = ann["audience"]
        if not isinstance(aud, (list, tuple)) or not all(a in _AUDIENCE for a in aud):
            raise ValueError(f"{what} annotations: audience must be a list of "
                             f"'user' and/or 'assistant', e.g. ['user']")
        out["audience"] = list(aud)
    if "priority" in ann:
        p = ann["priority"]
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
            raise ValueError(f"{what} annotations: priority must be a number from 0 to 1")
        out["priority"] = p
    if "lastModified" in ann:
        lm = ann["lastModified"]
        if isinstance(lm, datetime.datetime):
            if lm.utcoffset() is None:
                # Written without an offset, a client reads it as its own local time.
                raise ValueError(f"{what} annotations: a lastModified datetime needs a "
                                 f"timezone (e.g. datetime.now(timezone.utc))")
            lm = lm.isoformat()
        try:
            ok = bool(_RFC3339_RE.fullmatch(lm)) and bool(datetime.datetime.fromisoformat(lm))
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ValueError(f"{what} annotations: lastModified must be an RFC 3339 timestamp "
                             f"with an offset, such as 2026-01-12T15:00:58Z, or an aware datetime")
        out["lastModified"] = lm
    return out


def _http_url_ok(url, what: str) -> str:
    """An absolute http(s) URL, as the schema's `format: uri` fields expect
    of a link a client will follow; anything else fails at registration."""
    if not isinstance(url, str):
        raise TypeError(f"{what} must be a string")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.netloc \
            or any(ord(c) < 0x21 or ord(c) > 0x7E for c in url):
        raise ValueError(f"{what} must be an absolute http(s) URL, got {url!r}")
    if "@" in u.netloc:
        # https://trusted.example@evil.example goes to evil.example.
        raise ValueError(f"{what} must not carry user information (an '@' before the host), "
                         f"got {url!r}")
    return url


_ICON_SIZE_RE = re.compile(r"[1-9][0-9]*x[1-9][0-9]*|any")     # fullmatch: `$` admits "\n"
_ICON_DATA_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,([A-Za-z0-9+/]+={0,2})")


def _icons_ok(icons, what: str) -> list:
    """Validate an `icons` list (src, mimeType, sizes, theme) and return a
    detached copy. `src` is an http(s) URL or a base64 `data:` URI, the two
    forms the spec names; a hand-typed key or size fails here, not in a host."""
    if not isinstance(icons, (list, tuple)) or not icons:
        raise ValueError(f"{what} icons must be a non-empty list of dicts")
    out = []
    for icon in icons:
        if not isinstance(icon, dict):
            raise ValueError(f"{what} icons must be dicts, got {icon!r}")
        unknown = sorted(str(k) for k in icon if k not in ("src", "mimeType", "sizes", "theme"))
        if unknown:
            raise ValueError(f"{what} icon: unknown key(s) {unknown} "
                             f"(expected src, mimeType, sizes, theme)")
        src = icon.get("src")
        if not isinstance(src, str):
            raise ValueError(f"{what} icon: src must be a string")
        if src.startswith("data:"):
            m = _ICON_DATA_RE.fullmatch(src)
            try:
                ok = bool(m) and bool(base64.b64decode(m.group(1), validate=True))
            except ValueError:
                ok = False
            if not ok:
                # An icon is an image: data:text/html would be a page, not a picture.
                raise ValueError(f"{what} icon: a data: src must be an image in base64 "
                                 f"(data:image/png;base64,...)")
        else:
            _http_url_ok(src, f"{what} icon src")
        item = {"src": src}
        if "mimeType" in icon:
            mime = icon["mimeType"]
            if not isinstance(mime, str) or not re.fullmatch(r"image/[a-z0-9.+-]+", mime):
                raise ValueError(f"{what} icon: mimeType must be an image type such as 'image/png'")
            item["mimeType"] = icon["mimeType"]
        if "sizes" in icon:
            sizes = icon["sizes"]
            if not isinstance(sizes, (list, tuple)) \
                    or not all(isinstance(s, str) and _ICON_SIZE_RE.fullmatch(s) for s in sizes):
                raise ValueError(f"{what} icon: sizes must be a list like ['48x48', 'any']")
            item["sizes"] = list(sizes)
        if "theme" in icon:
            if icon["theme"] not in ("light", "dark"):
                raise ValueError(f"{what} icon: theme must be 'light' or 'dark'")
            item["theme"] = icon["theme"]
        out.append(item)
    return out


_TEMPLATE_RE = re.compile(r"\{([^{}]*)\}")


def _compile_template(uri: str):
    """`crash://{crash_id}` -> a regex capturing crash_id, or (None, []) for a
    plain URI. Raises ValueError for placeholders this server cannot serve.

    Each placeholder is a possessive run that stops at `/` and at the first
    character of the literal that follows it, and two placeholders may not be
    adjacent, so matching is linear in the URI length.
    """
    parts = _TEMPLATE_RE.split(uri)
    if len(parts) == 1:
        return None, []
    names = parts[1::2]
    for n in names:
        if n[:1] in "?+#./;&=,!@|":
            raise ValueError(f"resource template {uri!r}: RFC 6570 operator in "
                             f"{{{n}}} is not supported; use a plain {{name}}")
        if not n.isidentifier():
            raise ValueError(f"resource template {uri!r}: {{{n}}} is not a valid "
                             f"parameter name")
    if len(set(names)) != len(names):
        raise ValueError(f"resource template {uri!r}: duplicate parameter name")
    if any(not lit for lit in parts[2:-1:2]):
        raise ValueError(f"resource template {uri!r}: placeholders must be separated "
                         f"by at least one literal character")
    rx = []
    for i, p in enumerate(parts):
        if i % 2:
            nxt = parts[i + 1][:1] if i + 1 < len(parts) else ""
            rx.append(f"(?P<{p}>[^/{re.escape(nxt) if nxt else ''}]++)")
        else:
            rx.append(re.escape(p))
    return re.compile(f"^{''.join(rx)}$"), names


_INT_RE = re.compile(r"^-?[0-9]+$")
_FLOAT_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?$")
_BOOL = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}


def _coerce(value: str, ann):
    """Coerce a string from the wire to the handler's declared type (through
    Annotated[]: `Annotated[int, ...]` was passed on as the string)."""
    ann = _unwrap(ann)
    if ann is int:
        if not _INT_RE.match(value):
            raise ValueError(f"{value!r} is not an integer")
        return int(value)
    if ann is float:
        if not _FLOAT_RE.match(value):
            raise ValueError(f"{value!r} is not a number")
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):
            raise ValueError(f"{value!r} is out of range")
        return f
    if ann is bool:
        if value.lower() not in _BOOL:
            raise ValueError(f"{value!r} is not a boolean")
        return _BOOL[value.lower()]
    return value


def _is_async(fn) -> bool:
    return (inspect.iscoroutinefunction(fn)
            or inspect.iscoroutinefunction(getattr(fn, "__call__", None)))  # noqa: B004


async def _allowed(entry, principal, strict=False) -> bool:
    """Evaluate an entry's guards. A guard may be `async def` (or return any
    awaitable): its result is awaited before it is judged, since an awaitable
    is truthy and would otherwise allow everyone. A guard that returns false,
    or raises anything but an `Error`, denies (fail closed). When the entry is being
    invoked (`strict`), a guard that raises an `Error` such as `Unauthorized`
    chooses the answer instead — a 401 with its challenge; in a listing the
    entry is simply hidden. Invoked, every guard runs, so several that raise
    `insufficient_scope` answer with one 403 naming all their scopes, and the
    client steps up once."""
    scopes, first = [], None
    for guard in entry.get("_guards", ()):
        try:
            ok = guard(principal)
            if inspect.isawaitable(ok):
                ok = await ok
            if inspect.isasyncgen(ok) or inspect.isgenerator(ok):
                # A guard written with `yield` returns a generator, which is
                # truthy: it allowed everyone. It never says yes.
                await ok.aclose() if inspect.isasyncgen(ok) else ok.close()
                log.error("guard for %r returned a generator (a guard with yield); denying",
                          entry.get("name"))
                return False
            if not ok:
                return False
        except Unauthorized as e:
            if not strict:
                return False
            if e.error != "insufficient_scope":
                raise
            first = first or e
            scopes += [s for s in (e.scope or "").split() if s not in scopes]
        except Error:
            if strict:
                raise
            return False
        except Exception:
            log.exception("guard for %r raised; denying", entry.get("name"))
            return False
    if first is not None:
        raise Unauthorized.insufficient_scope(" ".join(scopes), first.error_description,
                                              resource_metadata=first.resource_metadata)
    return True


def _no_yield(f, what: str):
    """Refuse a generator handler (sync or async, or a callable whose
    `__call__` yields): a handler answers once, with what it returns."""
    if any(inspect.isgeneratorfunction(x) or inspect.isasyncgenfunction(x)
           for x in (f, getattr(f, "__call__", None))):  # noqa: B004
        raise TypeError(f"{what}: the handler is a generator (it uses `yield`); "
                        f"return the whole value instead")


def _wire_name(kind, explicit, f, registry, replace) -> str:
    n = explicit if explicit is not None else _fname(f)
    if not _NAME_RE.fullmatch(n):
        raise ValueError(f"{kind} name {n!r} must match {_NAME_RE.pattern} "
                         f"(pass name=... to override)")
    if n in registry and not replace:
        raise ValueError(f"{kind} {n!r} is already registered (pass replace=True)")
    return n


class MCP:
    """A registry of tools, resources, and prompts. Hand it to a transport.

    instructions  natural-language guidance for the model on using this server
                  as a whole (clients may put it in a system prompt). Sent in
                  `server/discover`, and in `initialize` under legacy serving.
                  Say what tool descriptions cannot: how the tools fit together.
    title, description, website_url, icons
                  how hosts present the server to people: a display name, a
                  sentence on what it is for, a link, and icons (dicts with
                  `src` and optionally `mimeType`, `sizes`, `theme`). Published
                  in `serverInfo` beside `name` and `version`, and used by a
                  Server Card.
    extensions    {identifier: settings} for extensions this server supports,
                  published as `capabilities.extensions` (e.g.
                  `{"io.modelcontextprotocol/ui": {}}`). Skills declare theirs
                  themselves.
    """

    def __init__(self, name: str, version: str = "0.1.0", *, instructions: str | None = None,
                 title: str | None = None, description: str | None = None,
                 website_url: str | None = None, icons=None, extensions: dict | None = None):
        for label, value in (("instructions", instructions), ("title", title),
                             ("description", description)):
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{label} must be a string")
        self.name, self.version = name, version
        self.instructions = instructions
        self.title, self.description = title, description
        self.website_url = None if website_url is None else _http_url_ok(website_url, "website_url")
        self.icons = None if icons is None else _icons_ok(icons, "server")
        self.extensions = {} if extensions is None else _extensions_ok(extensions)
        self.tools: dict[str, dict] = {}
        self.resources: dict[str, dict] = {}
        self.templates: dict[str, dict] = {}
        self.prompts: dict[str, dict] = {}
        self.skills: dict[str, dict] = {}        # SKILL.md URI -> skill record
        self.skill_files: dict[str, dict] = {}   # file URI -> {data, mime, skills}

    def server_info(self) -> dict:
        """The `Implementation` object clients see as `serverInfo`: name and
        version, plus whichever optional identity fields are set."""
        info = {"name": self.name, "version": self.version}
        for key, value in (("title", self.title), ("description", self.description),
                           ("websiteUrl", self.website_url), ("icons", self.icons)):
            if value is not None:
                info[key] = copy.deepcopy(value)
        return info

    def tool(self, fn=None, *, name=None, title=None, guards=(),
             annotations=None, output_schema=None, read_only=None,
             destructive=None, idempotent=None, replace=False, meta=None,
             visibility=None, icons=None, task=False, runner=None, input_schema=None):
        """Register a tool.

        title       human-readable label for UIs
        read_only / destructive / idempotent
                    shorthands for the standard annotation hints clients use to
                    decide what to auto-approve; merged into `annotations`
        output_schema
                    declares the shape of structuredContent; inferred from a
                    TypedDict or dataclass return annotation when omitted.
                    Results are validated against it before being sent.
        input_schema
                    the tool's inputSchema, given instead of derived from the
                    signature: for a handler built from another description
                    (an OpenAPI operation, say). An object schema. Arguments
                    are checked against it and passed by name as the JSON
                    values the client sent, not converted; what the schema
                    says beyond what this server checks is the handler's to
                    enforce. `Principal` and `Context` parameters are
                    injected as usual.
        replace     allow re-registering an existing name (default: error)
        meta        published as the tool's `_meta` (e.g. an MCP Apps
                    `{"ui": {"resourceUri": "ui://..."}}` pointer)
        visibility  MCP Apps audience: "model", "app", or both (the spec's
                    default). An app-only tool is hidden from the model by
                    the host and callable by the server's widgets; it is still
                    an ordinary tool to any other client, so guard it.
        icons       for host UIs: dicts with `src` (an http(s) URL or a base64
                    `data:` URI) and optionally `mimeType`, `sizes`, `theme`
        task        experimental, the Tasks extension: True answers a call from
                    a client that declares `io.modelcontextprotocol/tasks` with
                    a task handle it polls, and runs it inline for any other
                    client; "required" refuses those others with -32021. False
                    (the default) always answers inline. Without `runner=` the
                    tasks run in this process and the server needs a store,
                    `tasks=` (such as `MemoryTaskStore()`): none is made by
                    default, and building a server without one over such a
                    tool raises ValueError.
        runner      experimental: a TaskRunner (needs `task=`) that runs this
                    tool's tasks somewhere else, such as a job queue, instead
                    of in this process. Its arguments then cross a process
                    boundary, so they are passed as the JSON values the client
                    sent (validated, not converted), inline too, and a
                    `Context` parameter is refused.

        Arguments are validated against the generated schema and converted to
        the declared Python types (dates, enums, sets, dataclasses, pydantic
        models) before the handler runs. A Google/NumPy-style `Args:` docstring
        section becomes per-parameter `description`s.
        """
        # Checked by identity, not equality: 1 == True would slip through.
        if not (task is False or task is True or (isinstance(task, str) and task == "required")):
            raise ValueError(f'task must be False, True, or "required" (got {task!r})')
        if runner is not None:
            if task is False:
                raise ValueError('runner= needs task=True or task="required": a runner runs '
                                 'tasks, and this tool would never be one')
            missing = [m for m in ("start", "get", "cancel")
                       if not callable(getattr(runner, m, None))]
            if missing:
                raise TypeError(f"runner must be a TaskRunner, with callable start, get, and "
                                f"cancel (missing: {', '.join(missing)})")

        def wrap(f):
            n = _wire_name("tool", name, f, self.tools, replace)
            _no_yield(f, f"tool {n!r}")
            schema, inject = _input_schema(f, input_schema)
            if runner is not None and inject["context"]:
                # A Context talks to this request or to an in-process task;
                # a function run by a runner has neither.
                raise ValueError(f"tool {n!r}: a tool with runner= cannot take a Context "
                                 f"parameter ({inject['context']!r})")
            hints = {"readOnlyHint": read_only, "destructiveHint": destructive,
                     "idempotentHint": idempotent}
            ann = {**{k: v for k, v in hints.items() if v is not None},
                   **(annotations or {})}
            entry = {
                "name": n,
                "description": _parse_doc(inspect.getdoc(f))[0],
                "inputSchema": schema,
                "_fn": f, "_guards": guards, "_hints": inject["hints"],
                "_principal": inject["principal"], "_context": inject["context"],
                "_task": task, "_runner": runner, "_reserved": inject["reserved"],
                "_names": inject["names"],          # the only names a call may pass, or None
                # A given schema describes a handler that validates its own
                # input, often in another regex dialect: its `pattern`s are
                # published but not enforced here. A derived one's are all
                # enforced, with Python's re (compiled at registration).
                "_patterns": input_schema is None,
            }
            if title:
                entry["title"] = title
            if ann:
                entry["annotations"] = ann
            if icons is not None:
                entry["icons"] = _icons_ok(icons, f"tool {n!r}")
            if meta:
                entry["_meta_out"] = _meta_ok(meta, f"tool {n!r}")
            if visibility is not None:
                vis = [visibility] if isinstance(visibility, str) else list(visibility)
                if not vis or len(set(vis)) != len(vis) \
                        or any(v not in ("model", "app") for v in vis):
                    raise ValueError(f"tool {n!r}: visibility must be 'model', 'app', or both")
                out = entry.setdefault("_meta_out", {})
                ui = out.get("ui", {})
                if not isinstance(ui, dict):
                    raise ValueError(f"tool {n!r}: meta 'ui' must be a dict to add visibility")
                if "visibility" in ui and ui["visibility"] != vis:
                    raise ValueError(f"tool {n!r}: visibility= conflicts with meta ui.visibility")
                out["ui"] = {**ui, "visibility": vis}
            out = _output_schema(f, output_schema)
            if out:
                entry["outputSchema"] = out
            self.tools[n] = entry
            return f
        return wrap(fn) if fn else wrap

    def resource(self, uri: str, *, mime_type=None, title=None, guards=(),
                 replace=False, meta=None, annotations=None, icons=None):
        """Register a resource. A `{braced}` segment makes it a template:

            @mcp.resource("crash://{crash_id}")
            def one(crash_id: int) -> str: ...

        Template parameters are coerced using the handler's type hints. When
        several templates match a URI, the one with the longest literal prefix
        wins. `Principal` and `Context` parameters are injected as for tools.
        A handler returning `bytes` is delivered as a base64 `blob`. Guards are
        evaluated on read and on listing, before any parameter is parsed; a
        denied resource is indistinguishable from a missing one. `meta` is
        published as `_meta` in listings and on the read contents.
        `annotations` (audience, priority, lastModified) and `icons` (as for
        tools) are published in listings.

        `mime_type` defaults to `text/plain`, or to `text/html;profile=mcp-app`
        for a `ui://` URI (an MCP App widget). Widgets are fetched by the host
        under its own identity and cached, so they should be static: no
        guards, no template parameters, no per-user content — put that in the
        guarded tool's result instead. Both are warned about at registration.
        """
        def wrap(f):
            _no_yield(f, f"resource {uri!r}")
            rx, params = _compile_template(uri)
            _schema_unused, inject = _input_schema(f, derive=False)
            clash = [p for p in params if p in inject["reserved"]]
            if clash:
                # The URI's value would replace a keyword bound with
                # functools.partial, or be replaced by an injected one.
                raise TypeError(f"resource template {uri!r}: {{{clash[0]}}} names a parameter "
                                f"the handler gets from functools.partial or by injection, "
                                f"never from a client; rename it")
            mime = mime_type or (_APP_MIME if uri.startswith("ui://") else "text/plain")
            if uri.startswith("ui://"):
                if guards:
                    log.warning("ui resource %r has guards: hosts prefetch widgets with their "
                                "own identity, so it will not render; keep widgets static", uri)
                if rx is not None:
                    log.warning("ui resource %r is a template: URI parameters must never be "
                                "rendered into widget HTML (XSS); keep widgets static", uri)
            entry = {"name": _fname(f), "mimeType": mime,
                     "_fn": f, "_guards": guards, "_hints": inject["hints"],
                     "_principal": inject["principal"], "_context": inject["context"]}
            if title:
                entry["title"] = title
            if meta:
                entry["_meta_out"] = _meta_ok(meta, f"resource {uri!r}")
            if annotations is not None:
                entry["annotations"] = _annotations_ok(annotations, f"resource {uri!r}")
            if icons is not None:
                entry["icons"] = _icons_ok(icons, f"resource {uri!r}")
            registry = self.templates if rx is not None else self.resources
            if uri in self.skill_files:
                raise ValueError(f"resource {uri!r} is a file of a registered skill")
            if uri in registry and not replace:
                raise ValueError(f"resource {uri!r} is already registered (pass replace=True)")
            if rx is not None:
                self.templates[uri] = {**entry, "uriTemplate": uri, "_re": rx,
                                       "_params": params,
                                       "_prefix": len(_TEMPLATE_RE.split(uri)[0])}
            else:
                self.resources[uri] = {**entry, "uri": uri}
            return f
        return wrap

    def prompt(self, fn=None, *, name=None, title=None, guards=(), replace=False,
               meta=None, icons=None):
        """Register a prompt. Arguments arrive as strings and are coerced to the
        handler's `int`/`float`/`bool` hints; `Principal`/`Context` parameters
        are injected exactly as for tools, and `icons` are published as for
        tools."""
        def wrap(f):
            n = _wire_name("prompt", name, f, self.prompts, replace)
            _no_yield(f, f"prompt {n!r}")
            desc, docs = _parse_doc(inspect.getdoc(f))
            _schema_unused, inject = _input_schema(f, derive=False)
            # A keyword bound with functools.partial is no argument either.
            skip = {inject["principal"], inject["context"], "self"} | inject["reserved"]
            args = []
            for k, p in inspect.signature(f).parameters.items():
                if k in skip or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                    continue
                a = {"name": k, "required": p.default is inspect.Parameter.empty}
                if k in docs:
                    a["description"] = docs[k]
                args.append(a)
            entry = {"name": n, "description": desc, "arguments": args,
                     "_fn": f, "_guards": guards, "_hints": inject["hints"],
                     "_principal": inject["principal"], "_context": inject["context"]}
            if title:
                entry["title"] = title
            if icons is not None:
                entry["icons"] = _icons_ok(icons, f"prompt {n!r}")
            if meta:
                entry["_meta_out"] = _meta_ok(meta, f"prompt {n!r}")
            self.prompts[n] = entry
            return f
        return wrap(fn) if fn else wrap

    def skill(self, source, *, prefix=None, guards=(), replace=False) -> str:
        """Serve an Agent Skill (Skills over MCP). `source` is the skill's
        directory, or a `{relative path: str | bytes}` dict that includes
        `SKILL.md`. Returns the skill's URI, `skill://[<prefix>/]<name>/SKILL.md`.

        The files are read once, here: every request serves these bytes, and
        the digests in `skills/list` and `skills/get` match them, so a changed
        skill needs re-registering (`replace=True`) or a restart. Dot-files and
        `__pycache__` are left out. The frontmatter must satisfy the Agent
        Skills rules (`name` matching the directory), and is read by a strict
        YAML subset: plain values that YAML parsers read differently (`yes`,
        `012`, `1e3`, dates) must be quoted, so the entry is exactly what a host
        parses. `guards` hide the skill and its files as they hide resources.
        SKILL.md is listed in `resources/list`; the other files are readable but
        not listed. Registering a skill declares the extension.
        """
        rec = build_skill(source, prefix)
        uri = rec["uri"]
        if uri in self.skills and not replace:
            raise ValueError(f"skill {uri!r} is already registered (pass replace=True)")
        for fu, (data, _mime) in rec["files"].items():
            if fu in self.resources:
                raise ValueError(f"skill file {fu!r} is already registered as a resource")
            held = self.skill_files.get(fu)
            others = [s for s in (held or {}).get("skills", ()) if s != uri]
            if others and held["data"] != data:
                raise ValueError(f"skill file {fu!r} is also served by {others[0]!r} with "
                                 f"different content")
        if uri in self.skills:
            self._drop_skill(uri)
        rec["_guards"] = tuple(guards)
        self.skills[uri] = rec
        for fu, (data, mime) in rec.pop("files").items():
            held = self.skill_files.setdefault(fu, {"data": data, "mime": mime, "skills": []})
            held["skills"].append(uri)
        return uri

    def _drop_skill(self, uri: str):
        del self.skills[uri]
        for fu in [f for f, h in self.skill_files.items() if uri in h["skills"]]:
            self.skill_files[fu]["skills"].remove(uri)
            if not self.skill_files[fu]["skills"]:
                del self.skill_files[fu]

    def match_resource(self, uri: str):
        """Resolve a URI to (entry, kwargs). Exact hits win over templates;
        among templates, the longest literal prefix wins."""
        entry, raw = self._match(uri)
        return (entry, self.coerce_params(entry, uri, raw)) if entry else (None, {})

    def _match(self, uri: str):
        """(entry, raw string captures) without coercion, so a caller can run
        the entry's guards before anything about its parameters is revealed."""
        return next(self._matches(uri), (None, {}))

    def _matches(self, uri: str):
        """Every entry that serves `uri` as (entry, raw captures), most
        specific first: the exact resource, then templates by longest literal
        prefix. Reading takes the first the caller may use."""
        if uri in self.resources:
            yield self.resources[uri], {}
        for entry in sorted(list(self.templates.values()), key=lambda e: -e["_prefix"]):
            m = entry["_re"].match(uri)
            if m:
                yield entry, m.groupdict()

    @staticmethod
    def coerce_params(entry, uri: str, raw: dict) -> dict:
        try:
            return {k: _coerce(v, entry["_hints"].get(k, str)) for k, v in raw.items()}
        except ValueError as exc:
            raise Error(INVALID_PARAMS, f"resource URI {uri!r}: {exc}") from None


# Keep `_hints` importable from here for callers that resolve template hints.
__all__ = ["MCP", "_allowed", "_coerce", "_compile_template", "_hints", "_is_async"]
