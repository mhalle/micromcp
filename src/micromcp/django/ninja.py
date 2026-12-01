"""Django Ninja operations as MCP tools (experimental). See docs/django.md.

    # reports/mcp.py
    from micromcp.django import mcp
    from micromcp.django.ninja import expose
    from .api import api

    expose(mcp, api, tags=["reports"])

Each chosen operation becomes one tool. Its arguments are the operation's
path, query and form parameters under the names an HTTP client uses, and its
body parameters under the names the function gives them; the schema is the
one Ninja's own models produce. A call builds the request an HTTP client
would send to the operation's URL and hands it to Django's request handling,
as a server does: the project's middleware, the URLconf, ATOMIC_REQUESTS,
Ninja's dispatch, the operation's decorators, throttles and auth callbacks,
the API's exception handlers and Django's conversion of exceptions to
responses all apply.

The rule every part of this serves: a tool call never gives the caller more
than the same person gets over HTTP, and a tool only ever runs the one
operation it is named for. So:

- the request is checked against the URLconf before it is dispatched, and
  refused ("404 Not Found") unless it resolves to this operation's own
  Ninja view (directly, or through Django's csrf_exempt: no other wrapper)
  and that view would dispatch its method to this operation;
- the request carries a record of the call, and the operation's PathView
  (hooked at `expose`) hands a request with a record this operation only,
  and only when Ninja itself picks it for the request's method at that
  moment; the answer is used only when it did. Another view, another
  operation of the PathView (a middleware changed the method), a wrapper
  that answered without Ninja: the answer is discarded, logged, and the
  result is "404 Not Found";
- the caller is the MCP caller: `request.user` is the user Django resolved
  for the MCP request (or `AnonymousUser`), as a middleware of the project
  then leaves or changes it. Reading it marks the session accessed, as
  Django's own reading does (so a response that depends on it varies on
  Cookie). The request carries one cookie, unique to the call, and no
  Authorization header. Its session is a read-only copy of the MCP
  request's when that session is the caller's (restrictions a middleware
  keeps in it apply; writes are not kept), else a new, empty one;
- Ninja's session classes (`django_auth`, `django_auth_is_staff`,
  `django_auth_superuser`) run as they do over HTTP, reading
  `request.user`; they are also the tool's guards. Any other auth callback
  needs `auth=` on `expose`, and during the call answers with its value for
  the caller instead of reading an HTTP credential.

Needs django-ninja 1.6 or later. It reads operations the way Ninja's OpenAPI
generator does, which is not a documented interface of Ninja: docs/django.md
names the releases it is tested with."""

from __future__ import annotations

import copy
import inspect
import json
import logging
import re
import secrets
import urllib.parse

from micromcp import MCP, Principal, result, text_content

from . import views
from .auth import UserPrincipal, login_required, staff_required, superuser_required

__all__ = ["expose"]

log = logging.getLogger("micromcp.django")

_HINTS = {"GET": {"read_only": True}, "HEAD": {"read_only": True},
          "PUT": {"idempotent": True},
          "DELETE": {"destructive": True, "idempotent": True}}
_PATH_PARAM = re.compile(r"{(?:[^}:]+:)?([^}]+)}")
_PATH_PARAM_FULL = re.compile(r"{(?:([^}:]+):)?[^}]+}")


def _as_matched(m) -> str:
    """A path parameter as Django matches it: its converter (str by default),
    not its name."""
    return "{" + (m.group(1) or "str") + "}"
# The handler's own parameter, which no argument may be named.
_CALLER = "_mcp_caller"
# What the stand-in request takes from the MCP request it answers: enough
# for get_host(), build_absolute_uri() and a throttle keyed on the address.
_COPIED_META = ("SERVER_NAME", "SERVER_PORT", "HTTP_HOST", "REMOTE_ADDR",
                "HTTP_X_FORWARDED_FOR", "HTTP_X_FORWARDED_HOST", "HTTP_X_FORWARDED_PROTO",
                "HTTP_X_FORWARDED_PORT")
# The attribute of a stand-in request that holds (operation, value for
# request.auth, the caller's user): what that operation's wrapped auth
# callbacks answer for that request, and for no other (_Answering).
_ANSWER = "_micromcp_ninja_answer"
# The attribute of a stand-in request that holds its _Record.
_RECORD = "_micromcp_ninja_call"
# The one cookie a stand-in request carries: its value is new for every call,
# so a cache that varies on Cookie never serves one call's entry to another
# call or to an HTTP client, nor an HTTP client's entry to a call.
_COOKIE = "micromcp_ninja_call"
# What the stand-in request class (_StandIn) keeps in the instance's __dict__.
_WHO, _USER, _SESSION, _SNAPSHOT = ("_micromcp_ninja_caller", "_micromcp_ninja_user",
                                    "_micromcp_ninja_session", "_micromcp_ninja_snapshot")


class _Skip(Exception):
    """Why an operation cannot be a tool."""


class _Refused(Exception):
    """Why this call does not reach the operation: the text of its error result."""


# -- finding operations -----------------------------------------------------------

def _route(prefix, path) -> str:
    """The route Ninja gives Django for `path` on a router at `prefix`, in
    Ninja's `{...}` notation (a trailing slash kept)."""
    route = "/".join(part for part in (prefix, path) if part)
    while "//" in route:
        route = route.replace("//", "/")
    return route.lstrip("/")


def _bound_operations(api):
    """(path template, PathView, operation) for every operation of `api`,
    bound: with the auth, throttles and tags its routers give it. The
    PathView is the one whose view the API's URL patterns route to."""
    try:
        routers = api._get_bound_routers()
    except AttributeError:
        raise RuntimeError("micromcp.django.ninja needs django-ninja 1.6 or later") from None
    for router in routers:
        for path, path_view in router.path_operations.items():
            template = _route(router.prefix, path)
            for op in path_view.operations:
                yield template, path_view, op


# -- which operation a request reaches --------------------------------------------

def _cell(fn, name):
    """The value of the closure variable `name` of function `fn`, else None."""
    code, cells = getattr(fn, "__code__", None), getattr(fn, "__closure__", None)
    if code is None or not cells:
        return None
    for var, cell in zip(code.co_freevars, cells, strict=True):
        if var == name:
            try:
                return cell.cell_contents
            except ValueError:          # an empty cell
                return None
    return None


_CODES = None


def _known_codes():
    """(the code of the view functions PathView.get_view() makes, sync and
    async; the code of the wrappers Django's csrf_exempt makes): the only
    functions a URL pattern of an exposed operation may route to. Read from
    the installed Ninja and Django, not written down."""
    global _CODES
    if _CODES is None:
        from django.views.decorators.csrf import csrf_exempt
        from ninja.operation import PathView
        probe = PathView()
        ninja = {probe.get_view().__code__}
        probe.is_async = True
        ninja.add(probe.get_view().__code__)

        async def view(request):
            return None
        csrf = {csrf_exempt(lambda request: None).__code__, csrf_exempt(view).__code__}
        _CODES = (frozenset(ninja), frozenset(csrf))
    return _CODES


def _path_view_of(view):
    """The Ninja PathView whose own view function `view` is, else None:
    the function PathView.get_view() makes (a closure over the PathView,
    `self`, in 1.6 to 1.8), reached directly or through Django's csrf_exempt
    (which only calls it). Any other wrapper, `functools.wraps` or not, is
    not looked through: a function's __wrapped__ says nothing of what it
    runs, so a view that only claims to wrap Ninja's is not Ninja's."""
    ninja, csrf = _known_codes()
    for _ in range(8):                  # csrf_exempt applied a few times, at most
        code = getattr(view, "__code__", None)
        if code in ninja:
            return _cell(view, "self")
        if code not in csrf:
            return None
        view = _cell(view, "view_func")
    return None


def _what(view) -> str:
    """A view function as a log names it: by its code, which a wrapper
    cannot borrow from the function it claims to wrap (functools.wraps
    copies __module__, __qualname__ and __name__)."""
    code = getattr(view, "__code__", None)
    if code is None:
        return repr(view)
    return f"{code.co_qualname} ({code.co_filename}, line {code.co_firstlineno})"


def _claims(view):
    """The PathView behind `view` by its __wrapped__ chain (what the check
    used to trust): to say why a view that is not Ninja's own was refused."""
    try:
        return _cell(inspect.unwrap(view), "self")
    except ValueError:                  # a __wrapped__ cycle
        return None


def _dispatched_to(path_view, method):
    """The operation `path_view` runs for `method`: the first that declares
    it, as Ninja's PathView chooses."""
    for op in path_view.operations:
        if method in op.methods:
            return op
    return None


def _reaches(call, view, method) -> bool:
    """Whether `view`, for a request of `method`, is the call's operation's
    own Ninja view and would run the call's operation."""
    return _path_view_of(view) is call.path_view and \
        _dispatched_to(call.path_view, method) is call.op


class _Record:
    """What a stand-in request carries for its call: the operation it is for,
    and what the operation's PathView did with it (_Hooked)."""

    __slots__ = ("op", "path_view", "dispatched", "refused")

    def __init__(self, op, path_view):
        self.op, self.path_view = op, path_view
        self.dispatched = self.refused = False


_HOOKED = {}


def _hooked_class(base):
    """A subclass of the PathView class `base` whose `_find_operation` (what
    Ninja's sync and async views call to pick the operation for a request,
    in 1.6 to 1.8) answers a stand-in request with its call's operation
    only: when the request carries a _Record, the operation Ninja picks is
    handed out only if it is the record's, on the record's PathView, and
    then the record says so (`dispatched`) and Ninja's CSRF check of the
    session classes is switched off for the request (see _prepare); any
    other pick is refused (None: Ninja's 405) and the record says that
    (`refused`). A request without a record is answered as Ninja does."""
    if getattr(base, "_micromcp_hooked", False) is True:
        return base
    found = _HOOKED.get(base)
    if found is not None:
        return found
    for view in (getattr(base, "_sync_view", None), getattr(base, "_async_view", None)):
        code = getattr(view, "__code__", None)
        if code is None or "_find_operation" not in code.co_names:
            # Without the hook a call could run another operation, and the
            # view of a call would look as if it never ran (_ran_elsewhere).
            raise RuntimeError("this django-ninja picks the operation for a request in a "
                               "way micromcp.django.ninja does not know")

    class Hooked(base):
        __slots__ = ()
        _micromcp_hooked = True

        def _find_operation(self, request):
            op = super()._find_operation(request)
            record = getattr(request, "__dict__", {}).get(_RECORD)
            if type(record) is not _Record:
                return op
            if op is not None and op is record.op and self is record.path_view:
                record.dispatched = True
                request._dont_enforce_csrf_checks = True
                return op
            record.refused = True
            return None

    Hooked.__name__ = Hooked.__qualname__ = f"_Hooked{base.__name__}"
    Hooked.__module__ = __name__
    Hooked = _HOOKED.setdefault(base, Hooked)
    if base.__name__ == "PathView" and base.__module__ == "ninja.operation":
        globals()[Hooked.__name__] = Hooked     # so that pickle finds it by name
    return Hooked


def _hooked(path_view) -> bool:
    return getattr(type(path_view), "_micromcp_hooked", False) is True


def _hook(path_view):
    """Give `path_view` the _Hooked `_find_operation` (once: its class
    becomes the hooked subclass of its class, which copies and deep copies
    keep, and which behaves as Ninja's for every request without a record)."""
    if not _hooked(path_view):
        path_view.__class__ = _hooked_class(type(path_view))


def _name(op) -> str:
    return op.operation_id or op.view_func.__name__


def _check_api(api):
    """Refuse an API whose requests or answers this adapter would get wrong:
    it builds query strings and forms as Ninja's own parser reads them, and
    reads answers as JSON."""
    from ninja.parser import Parser
    from ninja.renderers import JSONRenderer
    if type(api.parser) is not Parser:
        raise ValueError(f"the API has its own parser ({type(api.parser).__name__}); expose "
                         f"builds requests for Ninja's default Parser only")
    if type(api.renderer) is not JSONRenderer:
        raise ValueError(f"the API has its own renderer ({type(api.renderer).__name__}); "
                         f"expose reads answers rendered by Ninja's JSONRenderer only")


# -- who may call it --------------------------------------------------------------

def _staff_or_superuser(who) -> bool:
    """Guard: what `django_auth_is_staff` lets in (staff, or a superuser)."""
    return staff_required(who) or superuser_required(who)


def _any_of(guards):
    def guard(who):
        return any(g(who) for g in guards)
    return guard


def _session_guards():
    from ninja.security import SessionAuth, SessionAuthIsStaff, SessionAuthSuperUser
    return {SessionAuth: login_required, SessionAuthIsStaff: _staff_or_superuser,
            SessionAuthSuperUser: superuser_required}


def _is_async_callable(fn) -> bool:
    return inspect.iscoroutinefunction(fn) or \
        inspect.iscoroutinefunction(type(fn).__call__)      # an object with async __call__


def _same(value):
    """What an unpickled _Answering is: the callback it wrapped."""
    return value


class _Answering:
    """One auth callback of one exposed operation that reads an HTTP
    credential (not one of Ninja's session classes), in the operation's
    place. Called with a stand-in request that a tool call of that same
    operation built, it answers with the call's value for `request.auth`
    while `request.user` is still the caller (a middleware that made it
    AnonymousUser or another user gets no answer: Ninja's 401); with any
    other request (HTTP, a request the operation itself makes, one
    made later by a task it started) it is the callback itself. Every
    attribute is the callback's, its class included, so that Ninja's OpenAPI
    generator and its sync/async inspection see the callback; it is equal to
    the callback and hashes as it does. A copy, a deep copy or a pickle of
    it is (a copy of) the callback alone: a copy belongs to no exposed
    operation."""

    __slots__ = ("_mcp_op", "_mcp_callback")

    def __init__(self, op, callback):
        object.__setattr__(self, "_mcp_op", op)
        object.__setattr__(self, "_mcp_callback", callback)

    def __getattr__(self, name):
        if name in _Answering.__slots__:
            # Unset (an instance made without __init__): not the callback's.
            raise AttributeError(name)
        return getattr(self._mcp_callback, name)

    def __setattr__(self, name, value):
        setattr(self._mcp_callback, name, value)

    @property
    def __class__(self):
        return type(self._mcp_callback)

    def __eq__(self, other):
        return self._mcp_callback == _original(other)

    def __hash__(self):
        return hash(self._mcp_callback)

    def __copy__(self):
        return copy.copy(self._mcp_callback)

    def __deepcopy__(self, memo):
        return copy.deepcopy(self._mcp_callback, memo)

    def __reduce_ex__(self, protocol):
        return _same, (self._mcp_callback,)

    def _answer(self, request):
        """(whether `request` is a stand-in of this operation's tool call,
        the value to answer: None when request.user is no longer the
        caller). For a stand-in the callback itself is never called: the
        request carries no credential for it to read, so a refused answer is
        "not authenticated by this callback", as for a request without the
        credential over HTTP."""
        found = getattr(request, _ANSWER, None)
        if found is None or found[0] is not self._mcp_op:
            return False, None
        _, value, caller = found
        return True, (value if _still_caller(request, caller) else None)

    def __call__(self, request, *args, **kwargs):
        mine, value = self._answer(request)
        return value if mine else self._mcp_callback(request, *args, **kwargs)

    def __repr__(self):
        return repr(self._mcp_callback)


class _AnsweringAsync(_Answering):
    """The same, for a callback Ninja awaits."""

    __slots__ = ()

    async def __call__(self, request, *args, **kwargs):
        mine, value = self._answer(request)
        if mine:
            return value
        out = self._mcp_callback(request, *args, **kwargs)
        return await out if inspect.isawaitable(out) else out


def _still_caller(request, caller) -> bool:
    """Whether request.user is, at this moment, the authenticated `caller`
    (the same model, primary key, and database, where both say which): a
    project middleware may have made it AnonymousUser (a suspended account,
    a missing second factor) or another user, and then auth= does not
    answer, as a session class would not. A request.user that cannot be read
    here (a lazy user that would query the database on the event loop) is
    not the caller."""
    try:
        user = request.user
        if not user.is_authenticated:
            return False
        if user._meta.concrete_model is not caller._meta.concrete_model or \
                user.pk != caller.pk:
            return False
        dbs = [getattr(getattr(u, "_state", None), "db", None) for u in (user, caller)]
        return None in dbs or dbs[0] == dbs[1]
    except Exception:
        return False


def _original(callback):
    return callback._mcp_callback if type(callback) in (_Answering, _AnsweringAsync) \
        else callback


def _translated(callback) -> bool:
    """Whether `callback` is one of Ninja's session classes (by exact class),
    which run as they are: they read request.user, which is the caller."""
    return type(_original(callback)) in _session_guards()


def _answer_for(op):
    """Put each auth callback of `op` that is not a session class behind an
    _Answering of its own (once: an operation exposed again keeps the ones
    it has); session classes stay as they are. The list is a new one:
    operations of a router share the router's."""
    current = list(op.auth_callbacks)
    wrapped, changed = [], False
    for cb in current:
        if _translated(cb):
            wrapped.append(_original(cb))
            changed = changed or cb is not _original(cb)
        elif type(cb) in (_Answering, _AnsweringAsync) and cb._mcp_op is op:
            wrapped.append(cb)
        else:
            cb = _original(cb)
            awaited = _is_async_callable(cb) or getattr(cb, "is_async", False) is True
            wrapped.append((_AnsweringAsync if awaited else _Answering)(op, cb))
            changed = True
    if changed:
        op.auth_callbacks = wrapped


def _access(op, guards, auth):
    """(guards of the tool for `op`, whether `auth=` gives its request.auth).
    Ninja's session classes are translated; an operation with any other
    callback is exposed only when `auth=` says what a call gives it."""
    callbacks = [_original(cb) for cb in op.auth_callbacks]
    if not callbacks:
        return guards, False
    for cb in callbacks:
        if not callable(cb):
            raise _Skip(f"its auth callback {cb!r} is not callable")
    known = _session_guards()
    translated = [known.get(type(cb)) for cb in callbacks]   # by exact class
    if all(translated):
        return ((translated[0] if len(translated) == 1 else _any_of(translated)),) + guards, \
            False
    if auth is not None:
        return (login_required,) + guards, True
    cb = callbacks[translated.index(None)]
    what = getattr(cb, "__qualname__", None) or type(cb).__qualname__
    raise _Skip(f"its auth callback {what} reads an HTTP credential a tool call does not "
                f"carry, and is not one of Ninja's session classes (django_auth, "
                f"django_auth_is_staff, django_auth_superuser). Pass auth=(user) -> the "
                f"value of request.auth to say what a call gives it (guards= alone does "
                f"not)")


# -- the input schema -------------------------------------------------------------

def _deref(node, defs):
    """`node` with a `$ref` followed, and whether it may be left out (an
    `anyOf` with null: Ninja's optional nested schema)."""
    optional = False
    while isinstance(node, dict):
        if "$ref" in node:
            node = defs[node["$ref"].rsplit("/", 1)[-1]]
        elif len(node.get("allOf", ())) == 1:
            node = node["allOf"][0]
        elif "anyOf" in node:
            rest = [n for n in node["anyOf"] if n != {"type": "null"}]
            if len(rest) != 1 or len(rest) == len(node["anyOf"]):
                break
            optional, node = True, rest[0]
        else:
            break
    return node, optional


def _reachable(node, defs, found):
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            key = ref.rsplit("/", 1)[-1]
            if key in defs and key not in found:
                found[key] = defs[key]
                _reachable(defs[key], defs, found)
        for value in node.values():
            _reachable(value, defs, found)
    elif isinstance(node, list):
        for value in node:
            _reachable(value, defs, found)


def _arguments(op, template, converters):
    """(inputSchema, routes) for `op`. `routes` says where each argument goes
    in the request: {"path": [name], "query": [name], "form": [name],
    "body": [name], "url": [name], "single": name or None}. "url" are path
    parameters of a router prefix that the operation does not declare: they
    are in its URL, and over HTTP the operation never sees them."""
    from django.urls.converters import IntConverter
    from pydantic.json_schema import models_json_schema
    refs, top = models_json_schema([(m, "validation") for m in op.models])
    defs = top.get("$defs", {})
    props, required = {}, []
    routes = {"path": [], "query": [], "form": [], "body": [], "url": [], "single": None}

    def add(name, schema, needed, source):
        if name == _CALLER:
            raise _Skip(f"a parameter is named {name!r}, which this adapter keeps for itself")
        if name in props:
            raise _Skip(f"two parameters are both named {name!r}")
        props[name] = schema
        if needed:
            required.append(name)
        routes[source].append(name)

    for model in op.models:
        source = model.__ninja_param_source__
        schema, _ = _deref(refs[(model, "validation")], defs)
        fields, needed = schema.get("properties", {}), set(schema.get("required", ()))
        if source == "file":
            raise _Skip("it takes an uploaded file, which a tool call cannot carry")
        if source in ("header", "cookie"):
            missing = sorted(needed)
            if missing:
                raise _Skip(f"it requires the {source} {missing[0]!r}, which a tool call "
                            f"does not send")
            continue                    # optional ones are left to their defaults
        if source == "body":
            if hasattr(model, "__ninja_body_params__"):
                raise _Skip("it takes a multipart body, which a tool call cannot carry")
            routes["single"] = getattr(model, "__read_from_single_attr__", None)
            for name, sub in fields.items():
                add(name, sub, name in needed, "body")
            continue
        if source not in ("path", "query", "form"):
            raise _Skip(f"it reads a {source!r} parameter, which this adapter does not know")
        for name, path in getattr(model, "__ninja_flatten_map__", {}).items():
            node, here, must = schema, None, True
            for step in path:
                node, optional = _deref(node, defs)
                here = node.get("properties", {}).get(step)
                if here is None:
                    raise _Skip(f"the schema of parameter {name!r} could not be read")
                must = must and not optional and step in node.get("required", ())
                node = here
            add(name, here, must, source)
    if len(routes["form"]) and len(routes["body"]):
        raise _Skip("it takes both a form and a JSON body")
    for name in _PATH_PARAM.findall(template):
        if name in routes["path"]:
            continue
        if name in props:
            raise _Skip(f"its URL has the path parameter {name!r} (from a router prefix), "
                        f"which it does not declare, and it takes another parameter of "
                        f"that name")
        integer = isinstance(converters[name], IntConverter)
        add(name, {"type": "integer", "minimum": 0} if integer else {"type": "string"},
            True, "url")
    out = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    used = {}
    _reachable(props, defs, used)
    if used:
        out["$defs"] = used
    return out, routes


# -- the output schema ------------------------------------------------------------

# pydantic core schema types whose python-mode value Ninja's encoder writes
# as the JSON-mode schema describes it.
_PLAIN = {"any", "none", "bool", "int", "float", "str", "literal", "decimal", "date", "time",
          "datetime", "uuid", "definition-ref"}
_INNER = {"nullable": ("schema",), "default": ("schema",), "model": ("schema",),
          "dataclass": ("schema",), "function-wrap": ("schema",),
          "function-before": ("schema",), "function-after": ("schema",),
          "list": ("items_schema",), "dict": ("keys_schema", "values_schema"),
          "lax-or-strict": ("lax_schema", "strict_schema"),
          "json-or-python": ("json_schema", "python_schema")}


def _encodes_as_published(node) -> bool:
    """Whether a value of the pydantic core schema `node`, dumped as Ninja
    dumps it (python mode) and encoded by its JSON encoder, is what the
    JSON-mode schema says. Not for a custom serializer (it may apply in JSON
    mode only), an Enum that is not a str, int or float, a timedelta, bytes,
    a set, or any type not known here."""
    if not isinstance(node, dict) or "serialization" in node:
        return False
    kind = node.get("type")
    if kind in _PLAIN:
        return True
    if kind == "enum":
        return node.get("sub_type") in ("str", "int", "float")
    computed = [c["return_schema"] for c in node.get("computed_fields") or ()]
    if kind == "union":
        children = [c[0] if isinstance(c, tuple) else c for c in node["choices"]]
    elif kind == "tagged-union":
        children = list(node["choices"].values())
    elif kind in ("model-fields", "typed-dict"):
        children = [f["schema"] for f in node["fields"].values()] + computed
    elif kind == "dataclass-args":
        children = [f["schema"] for f in node["fields"]] + computed
    elif kind == "tuple":
        children = list(node.get("items_schema", ()))
    elif kind == "definitions":
        children = [node["schema"], *node["definitions"]]
    elif kind in _INNER:
        children = [node[k] for k in _INNER[kind] if k in node]
    else:
        return False
    return all(_encodes_as_published(c) for c in children)


def _output_schema(op):
    """The schema of the operation's one success response, when that is a
    JSON object, nothing is left out of it, and Ninja's encoding of it is
    what the schema says; else None."""
    if op.exclude_unset or op.exclude_defaults or op.exclude_none:
        return None
    models = [m for status, m in op.response_models.items()
              if isinstance(status, int) and status < 400]
    if len(models) != 1 or not hasattr(models[0], "model_fields"):
        return None
    from pydantic import TypeAdapter
    try:
        adapter = TypeAdapter(models[0].model_fields["response"].annotation)
        if not _encodes_as_published(adapter.core_schema):
            return None
        schema = adapter.json_schema(mode="serialization", by_alias=bool(op.by_alias))
    except Exception:
        return None
    return schema if schema.get("type") == "object" else None


# -- one call ---------------------------------------------------------------------

def _text(item) -> str:
    """One argument as a URL or a form carries it."""
    if isinstance(item, bool):
        return "true" if item else "false"
    if isinstance(item, float) and item.is_integer():
        return str(int(item))           # 5.0 is an integer to JSON Schema
    if isinstance(item, (dict, list)):
        return json.dumps(item)
    return str(item)


def _pairs(names, arguments):
    """Arguments as a query string or a form carries them."""
    out = []
    for name in names:
        value = arguments.get(name)
        for item in (value if isinstance(value, (list, tuple)) else [value]):
            if item is not None:
                out.append((name, _text(item)))
    return out


def _converters(template):
    """The URL converter of each path parameter in `template`, as the route
    Ninja gives Django has them."""
    from django.urls import path
    route = template.replace("{", "<").replace("}", ">")
    return path(route, lambda request: None).pattern.converters


def _in_url(converter, value):
    """One path argument as the URL carries it, built as `reverse` builds it
    (the converter's `to_url`); None when the URL would not match the route,
    which is the 404 Django would give. Any other exception from the
    converter is the caller's to log."""
    if isinstance(value, bool):
        value = "true" if value else "false"
    elif isinstance(value, float) and value.is_integer():
        value = int(value)              # 5.0 is an integer to JSON Schema
    try:
        text = str(converter.to_url(value))
    except (ValueError, TypeError):     # what reverse() takes as "no match"
        return None
    return text if re.fullmatch(converter.regex, text) else None


class _Call:
    """What every call of one operation needs, worked out once."""

    def __init__(self, op, path_view, template, routes, converters, auth):
        self.op, self.template, self.routes, self.converters = op, template, routes, converters
        self.path_view = path_view      # the PathView whose view runs the operation
        self.auth = auth                # expose(auth=), for an operation it applies to
        self.in_url = _PATH_PARAM.findall(template)
        # Path parameters the operation declares that are not in its URL:
        # the URL the API is mounted at has them (path("t/<slug:t>/", api.urls)).
        self.mount = [n for n in routes["path"] if n not in self.in_url]
        self.single = routes["single"]
        self.head = op.methods[0].upper() == "HEAD"


def _root(api, kwargs, urlconf) -> str:
    """Where the API is mounted, built with the mount's parameters `kwargs`."""
    from django.urls import NoReverseMatch, get_resolver, reverse
    try:
        return reverse(f"{api.urls_namespace}:api-root", kwargs=kwargs, urlconf=urlconf)
    except NoReverseMatch:
        pass
    if kwargs:
        raise _Refused(f"the URL the API is mounted at cannot be built from the arguments "
                       f"{', '.join(sorted(kwargs))}: it has parameters this operation does "
                       f"not take, or a value does not fit its converter")
    if api.urls_namespace in get_resolver(urlconf).namespace_dict:
        raise _Refused("the API is mounted under a URL with parameters this operation does "
                       "not take, so the URL it would be called at cannot be built")
    raise _Refused("404 Not Found")     # the URLconf does not have the API


def _user(who):
    from django.contrib.auth.models import AnonymousUser
    return who.user if isinstance(who, UserPrincipal) else AnonymousUser()


# -- the stand-in request ---------------------------------------------------------

_STANDIN = {}


def _standin_class(base):
    """A subclass of the request class RequestFactory makes (made once) for
    the stand-in request of a call:

    - the caller (`_WHO` in the instance) is what `request.user`,
      `request.auser()` and the attributes AuthenticationMiddleware reads
      (`_cached_user`, `_acached_user`, in Django 5.2 to 6.1) give, until
      something sets them; reading any of them marks the session accessed,
      as Django's own reading of the user from the session does, so that
      SessionMiddleware adds `Vary: Cookie` to a response that depends on
      the caller;
    - `session` keeps the call's snapshot (`_SNAPSHOT`) when it has one:
      what SessionMiddleware assigns is not kept, and the middleware then
      works on the snapshot (its accessed, modified and empty flags, and a
      save that stores nothing). Without SessionMiddleware there is no
      `session`, as over HTTP."""
    found = _STANDIN.get(base)
    if found is not None:
        return found

    def touch(request):
        # What SessionMiddleware reads to add `Vary: Cookie`; the session
        # itself is not loaded (the snapshot's data is already there, and a
        # new session has none to load).
        session = request.__dict__.get(_SESSION)
        if session is not None:
            try:
                session.accessed = True
            except Exception:           # not a SessionBase: nothing to mark
                pass

    def caller(name):
        def get(self):
            touch(self)
            try:
                return self.__dict__[name] if name in self.__dict__ else self.__dict__[_WHO]
            except KeyError:
                raise AttributeError(name) from None

        def put(self, value):
            self.__dict__[name] = value

        def drop(self):
            self.__dict__.pop(name, None)
        return property(get, put, drop)

    def get_session(self):
        try:
            return self.__dict__[_SESSION]
        except KeyError:
            raise AttributeError("session") from None

    def set_session(self, value):
        snapshot = self.__dict__.get(_SNAPSHOT)
        self.__dict__[_SESSION] = value if snapshot is None else snapshot

    def drop_session(self):
        self.__dict__.pop(_SESSION, None)

    async def auser(self):
        touch(self)
        return self.__dict__[_WHO]

    cls = type(f"_StandIn{base.__name__}", (base,), {
        "__module__": __name__, "__slots__": (),
        "user": caller(_USER), "_cached_user": caller("_micromcp_ninja_cached"),
        "_acached_user": caller("_micromcp_ninja_acached"),
        "session": property(get_session, set_session, drop_session), "auser": auser})
    return _STANDIN.setdefault(base, cls)


_SNAPSHOTS = {}


def _snapshot_class(base):
    """A subclass of the session store class `base` (made once per class)
    that stores nothing: its save, create, delete, flush, cycle_key and
    their async forms change the instance only, and it never reads or
    writes the session's storage (its data is given, not loaded)."""
    found = _SNAPSHOTS.get(base)
    if found is not None:
        return found

    class Snapshot(base):
        def load(self):
            return copy.deepcopy(self._micromcp_data)

        async def aload(self):
            return self.load()

        def exists(self, session_key):
            return False

        async def aexists(self, session_key):
            return False

        def save(self, must_create=False):
            pass

        async def asave(self, must_create=False):
            pass

        def create(self):
            self.modified = True

        async def acreate(self):
            self.create()

        def delete(self, session_key=None):
            pass

        async def adelete(self, session_key=None):
            pass

        def flush(self):
            self.clear()
            self._session_key = None

        async def aflush(self):
            self.flush()

        def cycle_key(self):
            self._get_session()         # what Django's cycle_key reads; the key is kept
            self.modified = True

        async def acycle_key(self):
            self.cycle_key()

    Snapshot.__name__ = Snapshot.__qualname__ = f"_Snapshot{base.__name__}"
    return _SNAPSHOTS.setdefault(base, Snapshot)


def _belongs(data, user) -> bool:
    """Whether session data `data` is `user`'s: the user it logged in is the
    caller (by Django's user model and the key Django's login() writes), or
    it logged in no one and the caller is anonymous."""
    from django.contrib.auth import SESSION_KEY, get_user_model
    uid = data.get(SESSION_KEY)
    if not user.is_authenticated:
        return uid is None
    if uid is None or user._meta.concrete_model is not get_user_model()._meta.concrete_model:
        return False
    return str(uid) == user._meta.pk.value_to_string(user)


def _copy_of(session, key, data, user):
    if not _belongs(data, user):
        return None
    store = _snapshot_class(type(session))(key)
    store._micromcp_data = copy.deepcopy(data)
    store._session_cache = copy.deepcopy(data)
    return store


def _snapshot(real, user):
    """A read-only copy of the MCP request's session when it is the caller's
    (else None: the operation gets a new, empty session)."""
    session = getattr(real, "session", None) if real is not None else None
    if session is None:
        return None
    return _copy_of(session, session.session_key, dict(session.items()), user)


async def _asnapshot(real, user):
    """The same, read with the session's async API (no query on the loop)."""
    session = getattr(real, "session", None) if real is not None else None
    if session is None:
        return None
    return _copy_of(session, session.session_key, dict(await session.aitems()), user)


def _prepare(call, user, arguments, real, snapshot):
    """The request for a call, as an HTTP client would send it to the
    operation's URL. Raises _Refused when no such request would reach it,
    or when the URLconf would route it to anything but this operation."""
    from django.conf import settings
    from django.test import RequestFactory
    from django.urls import Resolver404, get_script_prefix, resolve

    texts = {}
    for name in call.in_url:
        text = _in_url(call.converters[name], arguments[name]) if name in arguments else None
        if text is None:
            raise _Refused("404 Not Found")
        texts[name] = text

    # The URLconf the MCP request was routed with (a middleware may set one
    # per host): the operation's request, on the same host, gets the same.
    urlconf = getattr(real, "urlconf", None) or settings.ROOT_URLCONF
    routes = call.routes
    try:
        root = _root(call.op.api, {n: arguments[n] for n in call.mount if n in arguments},
                     urlconf)
        path = root.rstrip("/") + "/" + _PATH_PARAM.sub(
            lambda m: urllib.parse.quote(texts[m.group(1)], safe=""), call.template)
        extra = {"QUERY_STRING": urllib.parse.urlencode(_pairs(routes["query"], arguments))}
        data, content_type = b"", "application/json"
        if routes["form"]:
            data = urllib.parse.urlencode(_pairs(routes["form"], arguments)).encode()
            content_type = "application/x-www-form-urlencoded"
        elif call.single:
            if call.single in arguments:
                data = json.dumps(arguments[call.single], ensure_ascii=False).encode()
        elif routes["body"]:
            data = json.dumps({k: arguments[k] for k in routes["body"] if k in arguments},
                              ensure_ascii=False).encode()
    except UnicodeError:
        # A lone surrogate, which JSON can spell and UTF-8 cannot carry.
        raise _Refused("400 Bad Request: an argument is not valid Unicode") from None

    # The script prefix (a project served under /app) is the MCP request's
    # SCRIPT_NAME, carried as a server carries it; the path is what the
    # URLconf resolves. reverse() put in front whatever prefix this thread
    # has, which is not always the MCP request's.
    prefix = get_script_prefix()
    if prefix != "/":
        quoted = urllib.parse.quote(prefix, safe="/!$&'()*+,;=~:@")
        for start in (quoted, prefix):
            if path.startswith(start):
                path = "/" + path[len(start):]
                break

    secure = False
    if real is not None:
        secure = real.is_secure()
        extra.update((k, real.META[k]) for k in _COPIED_META if k in real.META)
        if real.path_info and real.path.endswith(real.path_info):
            script = real.path[:len(real.path) - len(real.path_info)]
            if script:
                extra["SCRIPT_NAME"] = script.encode().decode("iso-8859-1")   # as WSGI has it
    # One cookie, of a name no project uses and a value no other request
    # has: never the MCP request's cookies (its session is never the
    # operation's: two SessionStores on one key overwrite each other, and a
    # logout in the operation would end the MCP request's session under it),
    # and never the cookies of another call, so that a cache that varies on
    # Cookie keeps each call's answer to that call (see _standin_class for
    # the Vary).
    names = (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME,
             settings.LANGUAGE_COOKIE_NAME)
    if _COOKIE in names:
        raise RuntimeError(f"the cookie name {_COOKIE!r} is one of the project's own; "
                           f"micromcp.django.ninja uses it for the stand-in request")
    extra["HTTP_COOKIE"] = f"{_COOKIE}={secrets.token_urlsafe(32)}"
    request = RequestFactory().generic(call.op.methods[0], path, data=data,
                                       content_type=content_type, secure=secure, **extra)

    # Only this operation: arguments that make the path resolve to another
    # view (a mount parameter or a {path:} argument that spells an earlier
    # route) or to another operation of the API are refused before anything
    # runs, as the 404 a client of this operation's URL would get; so is a
    # route whose view is not Ninja's own (a project view, or a wrapper of
    # Ninja's view this adapter does not know: what it runs is unknown).
    try:
        match = resolve(request.path_info, urlconf)
    except Resolver404:
        raise _Refused("404 Not Found") from None
    if not _reaches(call, match.func, request.method):
        if _claims(match.func) is call.path_view:
            log.error("the call of Ninja operation %r was refused: its URL routes to %s, "
                      "which wraps the operation's Ninja view in a decorator this adapter "
                      "does not know (only Django's csrf_exempt is looked through)",
                      _name(call.op), _what(match.func))
        raise _Refused("404 Not Found")
    if not _hooked(call.path_view):
        raise RuntimeError("the operation's PathView lost the hook expose() gave it")

    # The caller, and the session (see _standin_class), and the record the
    # hooked PathView reads.
    request.__class__ = _standin_class(type(request))
    request.__dict__[_WHO] = user
    request.__dict__[_SNAPSHOT] = snapshot
    request.__dict__[_RECORD] = _Record(call.op, call.path_view)
    # Ninja's session classes run Django's CSRF check for an unsafe method
    # (CsrfViewMiddleware.process_view, which their check_csrf calls).
    # request._dont_enforce_csrf_checks, Django's own switch for it, is set
    # by the hooked PathView at the moment it hands out this operation,
    # and not before (see _Hooked): no middleware's process_view and no
    # other view sees it.
    return request


def _ran_elsewhere(call, record, request) -> str | None:
    """After the dispatch: what answered instead of the operation, or None
    when the answer may be used. It may when the hooked PathView handed out
    this operation (record.dispatched), and the view Django resolved is
    the operation's own; or when no view ran: a middleware answered before
    the URL was resolved (resolver_match never set), or the URL resolved to
    the operation's own view and a middleware's process_view answered
    before it (the view never called the PathView: neither dispatched nor
    refused). Those are the middleware's answers, as over HTTP. Anything
    else (the PathView refused the request: the method was changed; the URL
    resolved to another view) is reported."""
    match = getattr(request, "resolver_match", None)
    if record.refused:
        return ("its PathView was asked for another operation (the project's middleware "
                "changed the request's method, or its routing)")
    if match is None:
        return None
    if _path_view_of(match.func) is not call.path_view:
        return f"the project's middleware routed it to {_what(match.func)}"
    return None


# -- dispatch ---------------------------------------------------------------------

_HANDLERS = {}


def _handler(is_async):
    """A Django request handler with the project's middleware loaded (sync
    or async), as a server has; built again when the settings it was built
    from change (tests override them)."""
    from django.conf import settings
    from django.core.handlers.base import BaseHandler
    key = (tuple(settings.MIDDLEWARE), settings.ROOT_URLCONF)
    found = _HANDLERS.get(is_async)
    if found is None or found[0] != key:
        handler = BaseHandler()
        handler.load_middleware(is_async=is_async)
        found = _HANDLERS[is_async] = (key, handler)
    return found[1]


def _dispatch(request):
    """The response Django gives `request`: middleware, URL resolution,
    ATOMIC_REQUESTS, the view, and the exception-to-response conversion, as
    for a request from a server. No request_started or request_finished
    signal is sent (see _close), and the thread's URLconf is put back."""
    from django.urls import get_urlconf, set_urlconf
    saved = get_urlconf()
    try:
        return _handler(False).get_response(request)
    finally:
        set_urlconf(saved)


async def _adispatch(request):
    from django.urls import get_urlconf, set_urlconf
    saved = get_urlconf()
    try:
        return await _handler(True).get_response_async(request)
    finally:
        set_urlconf(saved)


def _close(response):
    """Release what the response holds, as `response.close()` does, without
    its request_finished signal: that signal is the MCP request's to send
    when it ends. Sent here, close_old_connections would close a database
    connection the MCP request (or a transaction around it) is still using,
    and the thread's URLconf would be reset under it."""
    for closer in getattr(response, "_resource_closers", ()):
        try:
            closer()
        except Exception:               # as HttpResponseBase.close() does
            pass
    response.closed = True


# -- the answer -------------------------------------------------------------------

def _answer(response, head=False):
    """What the tool returns for the operation's HTTP response (`head`: to
    a HEAD request, whose body no client sees)."""
    if getattr(response, "streaming", False):
        return _failed("the operation answered with a stream, which a tool result does not carry")
    status, raw = response.status_code, b"" if head else response.content
    kind = response.get("Content-Type", "").split(";")[0].strip().lower()
    if status >= 400 and kind == "text/html":
        # Django's own error pages (DEBUG's technical page among them): a
        # page for a browser, and under DEBUG one that shows settings.
        return _failed(f"{status} {response.reason_phrase}")
    if not raw:
        value, text = None, ""
    elif kind == "application/json" or kind.endswith("+json"):
        text = raw.decode(response.charset or "utf-8", "replace")
        try:
            value = json.loads(text, parse_constant=_not_json)
        except ValueError:
            return _failed(f"the operation answered {status} with a body that is not JSON")
        if not isinstance(value, (dict, list, str)):
            value = json.dumps(value)   # null, true, 5: as JSON spells them
    elif kind.startswith("text/"):
        value = text = raw.decode(response.charset or "utf-8", "replace")
    else:
        return _failed(f"the operation answered {status} with {kind or 'an untyped body'}, "
                       f"which a tool result does not carry")
    if status >= 300:
        where = response.get("Location")
        detail = f" to {where}" if where and status < 400 else (f": {text}" if text else "")
        return _failed(f"{status} {response.reason_phrase}{detail}")
    return result([]) if not raw else value


def _not_json(constant):
    raise ValueError(f"{constant} is not JSON")


def _failed(text):
    return result([text_content(text)], is_error=True)


def _raised(name, exc):
    """An exception from this adapter's own work on a call (building the
    request, `expose(auth=)`, reading the answer): what the operation raises
    is Django's to answer, as over HTTP. Logged with its traceback; the
    client is told nothing of it, as Django's 500 page tells nothing."""
    log.error("the call of Ninja operation %r failed", name, exc_info=exc)
    return _failed("500 Internal Server Error")


def _checked(call, record, request, response):
    """The tool's result for `response`, unless something other than the
    operation answered (_ran_elsewhere)."""
    try:
        other = _ran_elsewhere(call, record, request)
        if other is not None:
            log.error("the call of Ninja operation %r did not run it: %s; the answer was "
                      "discarded", _name(call.op), other)
            return _failed("404 Not Found")
        return _answer(response, call.head)
    finally:
        _close(response)


def _forget(request):
    """Take what only this call may use off its request: the record, the
    auth= answer, the CSRF switch, the session snapshot."""
    for name in (_RECORD, _ANSWER, "_dont_enforce_csrf_checks", _SNAPSHOT):
        request.__dict__.pop(name, None)


def _tool(call):
    """The handler for one operation: sync for a sync operation (it runs on
    the server's worker threads, under the app's database scope), async for
    an async one."""
    op, auth = call.op, call.auth
    name = _name(op)

    # The caller's parameter is `_CALLER`, so that an operation's own
    # parameter may have any other name ("who" included).
    if op.is_async:
        async def handler(_mcp_caller: Principal, **arguments):
            try:
                user = _user(_mcp_caller)
                real = views._current_request.get()
                request = _prepare(call, user, arguments, real, await _asnapshot(real, user))
                record = request.__dict__[_RECORD]
                try:
                    if auth is not None:
                        if _is_async_callable(auth):
                            value = auth(user)
                        else:
                            from asgiref.sync import sync_to_async
                            value = await sync_to_async(auth, thread_sensitive=True)(user)
                        if inspect.isawaitable(value):
                            value = await value
                        request.__dict__[_ANSWER] = (op, value, user)
                    response = await _adispatch(request)
                finally:
                    _forget(request)
                return _checked(call, record, request, response)
            except _Refused as why:
                return _failed(str(why))
            except Exception as exc:
                return _raised(name, exc)
    else:
        def handler(_mcp_caller: Principal, **arguments):
            try:
                user = _user(_mcp_caller)
                real = views._current_request.get()
                request = _prepare(call, user, arguments, real, _snapshot(real, user))
                record = request.__dict__[_RECORD]
                try:
                    if auth is not None:
                        value = auth(user)
                        if inspect.isawaitable(value):
                            close = getattr(value, "close", None)
                            if close is not None:
                                close()
                            raise TypeError("auth= returned an awaitable for a sync operation")
                        request.__dict__[_ANSWER] = (op, value, user)
                    response = _dispatch(request)
                finally:
                    _forget(request)
                return _checked(call, record, request, response)
            except _Refused as why:
                return _failed(str(why))
            except Exception as exc:
                return _raised(name, exc)
    return handler


# -- expose -----------------------------------------------------------------------

def _names(value, what):
    if value is None:
        return None
    if isinstance(value, str) or not all(isinstance(v, str) for v in value):
        raise TypeError(f"{what} takes a list of strs")
    return list(value)


def expose(mcp, api, *, tags=None, operations=None, exclude=(), prefix="", guards=(),
           auth=None, output_schemas=False):
    """Register operations of a `NinjaAPI` as tools on `mcp`; returns the
    tool names, in the API's order. Call it once the API has all its routers
    (it fixes the API's set of routers, as serving its first request does).

    tags        operations carrying any of these tags
    operations  operations by name: the `operation_id`, else the function's name
    exclude     names to leave out of what `tags` chose
    prefix      put before each tool name ("reports_")
    guards      guards for every tool exposed, beside those its auth gives
    auth        `(user) -> value`: what `request.auth` is for an operation
                with an auth callback that is not one of Ninja's session
                classes (an API key, a bearer token). Such an operation is
                exposed only with `auth`, and its tool is `login_required`
                (and `guards`). A false value refuses the call (Ninja's
                401). An async function serves async operations only. An
                operation whose callbacks are all session classes is not
                affected: its `request.auth` is the caller's user
    output_schemas
                True publishes an operation's success schema as the tool's
                `outputSchema` where it is safe to (off by default: every
                result of the tool must then be an object of that schema, and
                an operation returning an HttpResponse of its own breaks it)

    One of `tags` and `operations` is required: nothing is exposed by
    default. A tool is named for its operation; its description is the
    operation's, its title the summary, and GET, PUT and DELETE set the
    read-only, idempotent and destructive hints. An operation that was chosen
    but cannot be a tool (a file upload, a stream, a required header, an auth
    callback that is not a session class without `auth`, one Django or Ninja
    never routes a request to) raises ValueError, which says why: leave it
    out with `exclude`. Nothing is registered unless every chosen operation
    is. The PathView of each exposed operation gets the hook that lets a
    call run that operation only (_hooked_class); for every other request
    it behaves as Ninja's."""
    tags, operations = _names(tags, "tags="), _names(operations, "operations=")
    exclude = set(_names(exclude, "exclude="))
    if tags is None and operations is None:
        raise TypeError("expose needs tags= or operations=: say which operations become tools")
    if not isinstance(prefix, str):
        raise TypeError("prefix= takes a str")
    if auth is not None and not callable(auth):
        raise TypeError("auth= takes a callable: (user) -> the value of request.auth")
    guards = tuple(guards)

    chosen, seen, every = [], set(), set()
    routed = {}         # each route, as Django matches it: the PathView it goes to
    for template, path_view, op in _bound_operations(api):
        name = _name(op)
        every.add(name)
        first = routed.setdefault(_PATH_PARAM_FULL.sub(_as_matched, template), path_view)
        named = operations is not None and name in operations
        tagged = tags is not None and bool(set(tags) & set(op.tags or ())) \
            and name not in exclude
        if not (named or tagged):
            continue
        if name in seen:
            raise ValueError(f"two chosen operations are both named {name!r}: give one an "
                             f"operation_id")
        seen.add(name)
        chosen.append((name, template, path_view, op, first))
    unknown = sorted(set(operations or ()) - seen) or sorted(exclude - every)
    if unknown:
        raise ValueError(f"the API has no operation named {unknown[0]!r}")
    _check_api(api)

    # Everything is built and checked first; only then is anything registered.
    planned = []
    for name, template, path_view, op, first in chosen:
        try:
            if getattr(op, "stream_format", None) is not None:
                raise _Skip("it answers with a stream, which a tool result does not carry")
            method = op.methods[0].upper()
            if first is not path_view:
                raise _Skip(f"Django never routes a request to it: the API declares the "
                            f"route {template!r} earlier (on another router, or with other "
                            f"parameter names), and every request for that URL goes there")
            if _dispatched_to(path_view, method) is not op:
                raise _Skip(f"Ninja never runs it for {method} {template!r}: an operation "
                            f"declared before it on that path takes {method}")
            tool_guards, uses_auth = _access(op, guards, auth)
            _hooked_class(type(path_view))      # a RuntimeError for a Ninja it cannot hook
            converters = _converters(template)
            schema, routes = _arguments(op, template, converters)
        except _Skip as why:
            raise ValueError(f"operation {name!r} cannot be a tool: {why}. Leave it out "
                             f"with exclude=[{name!r}]") from None
        if uses_auth and not op.is_async and _is_async_callable(auth):
            raise TypeError(f"auth= is async and operation {name!r} is sync: pass a sync "
                            f"function, or expose the sync operations in another call")
        handler = _tool(_Call(op, path_view, template, routes, converters,
                              auth if uses_auth else None))
        handler.__name__ = handler.__qualname__ = name
        handler.__doc__ = op.description or op.summary or None
        options = dict(name=prefix + name, title=op.summary or None, guards=tool_guards,
                       input_schema=schema, **_HINTS.get(op.methods[0].upper(), {}))
        if prefix + name in mcp.tools:
            raise ValueError(f"operation {name!r}: a tool named {prefix + name!r} is already "
                             f"registered")
        try:
            MCP("check").tool(handler, **options)
        except (ValueError, TypeError) as why:
            text = str(why).replace(" (pass name=... to override)", "")
            raise ValueError(f"operation {name!r} cannot be a tool: {text}. Give it an "
                             f"operation_id that is one, or leave it out with "
                             f"exclude=[{name!r}]") from None
        out = _output_schema(op) if output_schemas else None
        if out is not None:
            try:
                MCP("check").tool(handler, output_schema=out, **options)
            except ValueError:
                out = None              # a rule the server does not check: none at all
        planned.append((op, path_view, uses_auth, handler, out, options))

    registered = []
    try:
        for op, path_view, uses_auth, handler, out, options in planned:
            # Over HTTP the callbacks and the PathView behave as before
            # (_Answering, _hooked_class).
            if uses_auth:
                _answer_for(op)
            _hook(path_view)
            mcp.tool(handler, output_schema=out, **options)
            registered.append(options["name"])
    except BaseException:
        for tool_name in registered:
            mcp.tools.pop(tool_name, None)
        raise
    return registered
