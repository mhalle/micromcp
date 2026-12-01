"""Type hints -> JSON Schema, JSON -> typed values, and the validator between."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import fractions
import functools
import heapq
import inspect
import json
import pathlib
import re
import sys
import types
import typing
import urllib.parse

from ._constants import MAX_DEPTH, log
from .docstrings import _parse_doc
from .markers import _MARKERS, Context, Principal

_PRIM = {int: "integer", float: "number", str: "string", bool: "boolean",
         list: "array", dict: "object"}
_FORMATS = {datetime.datetime: "date-time", datetime.date: "date", datetime.time: "time"}
_FORMAT_PARSERS = {"date-time": datetime.datetime.fromisoformat,
                   "date": datetime.date.fromisoformat, "time": datetime.time.fromisoformat}
_STRINGISH = (bytes, bytearray, datetime.date, datetime.datetime, datetime.time,
              pathlib.PurePath)
_MISSING = object()


# ---------------------------------------------------------------- hint resolution
def _target(fn):
    """The function whose annotations describe `fn`'s parameters."""
    if isinstance(fn, functools.partial):
        return _target(fn.func)
    if inspect.isfunction(fn) or inspect.ismethod(fn):
        return fn
    call = getattr(fn, "__call__", None)  # noqa: B004  (we want the bound method)
    return call if inspect.ismethod(call) else fn


def _globals(obj) -> dict:
    g = getattr(obj, "__globals__", None)
    if g is None:
        mod = sys.modules.get(getattr(obj, "__module__", ""))
        g = vars(mod) if mod else {}
    return g


def _raw_annotations(obj) -> dict:
    try:
        return dict(inspect.get_annotations(obj))
    except Exception:
        pass
    try:  # 3.14+: deferred annotations that fail to evaluate eagerly
        import annotationlib
        return dict(annotationlib.get_annotations(obj, format=annotationlib.Format.STRING))
    except Exception:
        return {}


def _hints(obj) -> dict:
    """Resolved type hints, tolerating `from __future__ import annotations`.

    If the whole signature cannot be resolved (one TYPE_CHECKING-only import is
    enough), fall back to resolving each annotation on its own, so a single bad
    name degrades only that one parameter's schema and nothing else.
    """
    obj = _target(obj) if callable(obj) and not isinstance(obj, type) else obj
    try:
        return typing.get_type_hints(obj, include_extras=True)
    except Exception:
        pass
    out, g = {}, _globals(obj)
    for k, v in _raw_annotations(obj).items():
        if isinstance(v, str):
            try:
                v = eval(v, dict(g))  # developer-authored source, not client input
            except Exception:
                continue
        out[k] = v
    return out


def _fname(f) -> str:
    return getattr(f, "__name__", None) or getattr(getattr(f, "func", None), "__name__", None) \
        or type(f).__name__


# ---------------------------------------------------------------- markers
_WRAP_RE = re.compile(r"^(?:[\w.]+\.)?(Optional|Union|Annotated)\[(.*)\]$", re.S)


def _split_top(s: str) -> list[str]:
    """Split on commas at bracket depth 0."""
    out, depth, cur = [], 0, []
    for ch in s:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur).strip())
    return [p for p in out if p]


def _string_marker(ann: str) -> str | None:
    """If an UNRESOLVED string annotation names `Principal`/`Context` — bare,
    dotted, or wrapped in Optional[], Union[...], `| ...`, or Annotated[..] —
    return the marker name. `list[Principal]` or `PrincipalLike` is not a
    marker: no injection could satisfy them, so they are an app's own type."""
    s = ann.strip()
    m = _WRAP_RE.match(s)
    if m:
        inner = _split_top(m.group(2))
        for p in (inner[:1] if m.group(1) == "Annotated" else inner):
            hit = _string_marker(p)
            if hit:
                return hit
        return None
    for p in (q.strip() for q in s.split("|")):
        if _WRAP_RE.match(p):
            hit = _string_marker(p)
            if hit:
                return hit
        elif re.fullmatch(r"[\w.]+", p) and p.rsplit(".", 1)[-1] in ("Principal", "Context"):
            return p.rsplit(".", 1)[-1]
    return None


# A TypedDict's per-key markers: they say whether the key is required (the
# class's `__required_keys__` has that), not what its value is.
_KEY_MARKERS = tuple(m for m in (getattr(typing, "Required", None),
                                 getattr(typing, "NotRequired", None),
                                 getattr(typing, "ReadOnly", None)) if m is not None)


def _unwrap(ann):
    """Strip Annotated[], a TypedDict key's Required[]/NotRequired[]/ReadOnly[],
    and PEP 695 `type` aliases down to the real annotation."""
    while True:
        if typing.get_origin(ann) is typing.Annotated or typing.get_origin(ann) in _KEY_MARKERS:
            ann = typing.get_args(ann)[0]
        elif type(ann).__name__ == "TypeAliasType" and hasattr(ann, "__value__"):
            ann = ann.__value__
        else:
            return ann


def _is_marker(ann, marker) -> bool:
    """True when a RESOLVED annotation is `marker`, also through
    Optional/Union/Annotated/type-alias wrappers."""
    ann = _unwrap(ann)
    if ann is marker:
        return True
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        return any(_is_marker(a, marker) for a in typing.get_args(ann))
    return False


def _marker_subclass(ann):
    """A RESOLVED annotation that is a strict subclass of a marker (also through
    wrappers). Such a parameter is neither injected nor safely exposable."""
    ann = _unwrap(ann)
    if isinstance(ann, type) and ann not in _MARKERS and issubclass(ann, _MARKERS):
        return ann
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        for a in typing.get_args(ann):
            hit = _marker_subclass(a)
            if hit:
                return hit
    return None


# ---------------------------------------------------------------- hints -> schema
class _Derive:
    """One derivation's state. `open`: the TypedDicts and dataclasses being
    expanded, each with the `$defs` name it is published under once a field
    refers back to it (None until then). `patterns`: the id()s of the nodes
    whose `pattern` came from a pydantic model, which pydantic enforces when
    the argument is converted (see `_input_schema`). `names`: the `$defs`
    name of each class that has one, one per class object: two classes
    named alike (`a.Node` and `b.Node`) once shared one, and the references
    of one went to the other. `output`: an output schema (a dataclass's
    InitVars are constructor arguments, not part of what it returns)."""

    def __init__(self, output=False):
        self.open: dict = {}
        self.names: dict = {}
        self.output = output
        self.patterns: set = set()
        self.keep: list = []          # the models' schemas, so no id() is reused meanwhile

    def name(self, cls) -> str:
        if cls not in self.names:
            base = getattr(cls, "__name__", None) or "Self"
            n, i, taken = base, 2, set(self.names.values())
            while n in taken:
                n, i = f"{base}_{i}", i + 1
            self.names[cls] = n
        return self.names[cls]

    def copied(self, old, new):
        """`new` replaces `old` in the schema being derived."""
        if id(old) in self.patterns:
            self.keep.append(old)
            self.patterns.add(id(new))
        return new


def _close(node):
    """additionalProperties:false on an object schema. Never beside a `$ref`
    or on a schema that is not an object's: keywords beside a `$ref` apply
    too, so a closed `{"$ref": ..., "additionalProperties": false}` allowed
    no property at all (every call to a tool taking a recursive pydantic
    model was refused, in the 2026-12 rewrite)."""
    if isinstance(node, dict) and node.get("type") == "object" and "$ref" not in node:
        node.setdefault("additionalProperties", False)


def _schema(ann, closed=False, ctx=None) -> dict:
    """Map a type annotation to a JSON Schema fragment. `closed` adds
    additionalProperties:false to nested objects (used for inputs)."""
    ctx = ctx if ctx is not None else _Derive()
    ann = _unwrap(ann)
    if ann is inspect.Parameter.empty or ann is None or ann is typing.Any \
            or isinstance(ann, str):
        return {}
    if ann in _PRIM:
        return {"type": _PRIM[ann]}
    if hasattr(ann, "__supertype__"):                       # NewType
        return _schema(ann.__supertype__, closed, ctx)
    if isinstance(ann, type):
        if issubclass(ann, enum.Enum):
            vals = [m.value for m in ann]
            out = {"enum": vals}
            kinds = {type(v) for v in vals}
            if len(kinds) == 1 and next(iter(kinds)) in _PRIM:
                out["type"] = _PRIM[next(iter(kinds))]
            return out
        if ann in _FORMATS:
            return {"type": "string", "format": _FORMATS[ann]}
        if issubclass(ann, _STRINGISH):
            return {"type": "string"}
        if callable(getattr(ann, "model_json_schema", None)):  # pydantic, no import
            try:
                out = ann.model_json_schema()
            except Exception:
                return {"type": "object"}
            if closed:
                # The root, unless it is a `$ref` (a recursive model's is):
                # its target, in `$defs`, is closed there.
                _close(out)
                defs = out.get("$defs")
                for d in (defs.values() if isinstance(defs, dict) else ()):
                    _close(d)
            ctx.keep.append(out)
            if callable(getattr(ann, "model_validate", None)):
                ctx.patterns.update(id(n) for n in _enforced_nodes(ann, out))
            return out
    if typing.is_typeddict(ann) or dataclasses.is_dataclass(ann):
        return _object_schema(ann, closed, ctx)
    origin = typing.get_origin(ann)
    if origin is typing.Literal:
        vals = [a.value if isinstance(a, enum.Enum) else a for a in typing.get_args(ann)]
        try:
            json.dumps(vals, allow_nan=False)
        except (TypeError, ValueError):
            raise TypeError(f"Literal{list(typing.get_args(ann))!r} has a member "
                            f"that is not JSON") from None
        out = {"enum": vals}
        kinds = {type(v) for v in vals}
        if len(kinds) == 1 and next(iter(kinds)) in _PRIM:
            out["type"] = _PRIM[next(iter(kinds))]
        return out
    if origin in (typing.Union, types.UnionType):
        return {"anyOf": [_schema(a, closed, ctx) if a is not type(None) else {"type": "null"}
                          for a in typing.get_args(ann)]}
    args = typing.get_args(ann)
    if origin is tuple and args and args[-1] is not Ellipsis:
        return {"type": "array", "prefixItems": [_schema(a, closed, ctx) for a in args],
                "minItems": len(args), "maxItems": len(args)}
    if origin in (list, set, tuple, frozenset):
        out = {"type": "array", **({"items": _schema(args[0], closed, ctx)} if args else {})}
        if origin in (set, frozenset):
            out["uniqueItems"] = True
        return out
    if origin is dict:
        return {"type": "object",
                **({"additionalProperties": _schema(args[1], closed, ctx)}
                   if len(args) == 2 else {})}
    return {}


# What pydantic's core schema holds that it does not validate with: a
# `json_schema_extra`, `WithJsonSchema` or `__get_pydantic_json_schema__`
# publishes a pattern from "metadata", which pydantic never runs.
_UNVALIDATED = frozenset({"metadata", "serialization", "json_schema_input_schema"})
_MODEL_KINDS = ("model", "dataclass", "typed-dict")


def _enforced_patterns(model) -> set:
    """(model or dataclass title, field name, pattern) for each `str`
    pattern in `model`'s pydantic core schema: the patterns pydantic runs
    when it validates. A field is named by its name and its alias."""
    out, stack = set(), [(getattr(model, "__pydantic_core_schema__", None), (), ())]
    while stack:
        node, titles, field = stack.pop()
        if isinstance(node, (list, tuple)):             # a union's choices may be pairs
            stack.extend((x, titles, field) for x in node)
            continue
        if not isinstance(node, dict):
            continue
        kind = node.get("type")
        if kind in _MODEL_KINDS and "cls" in node:
            config = node.get("config") if isinstance(node.get("config"), dict) else {}
            own = getattr(node["cls"], "model_config", None) \
                or getattr(node["cls"], "__pydantic_config__", None)
            extra = own.get("json_schema_extra") if isinstance(own, dict) else None
            titles = tuple(t for t in (getattr(node["cls"], "__name__", None), config.get("title"),
                                       extra.get("title") if isinstance(extra, dict) else None)
                           if isinstance(t, str))
            field = ()
        elif kind == "dataclass-field":
            field = _field_names(node.get("name"), node)
        if kind == "str" and isinstance(node.get("pattern"), str):
            out.update((t, f, node["pattern"]) for t in titles for f in field or (None,))
        for k, x in node.items():
            if k in _UNVALIDATED:
                continue
            if k == "fields" and isinstance(x, dict):        # a model's or a TypedDict's
                stack.extend((f, titles, _field_names(name, f)) for name, f in x.items())
            else:
                stack.append((x, titles, field))
    return out


def _field_names(name, field) -> tuple:
    """A field's name and its aliases: a str, or AliasChoices' one-step paths."""
    alias = field.get("validation_alias") if isinstance(field, dict) else None
    choices = alias if isinstance(alias, list) else [alias]
    return tuple(n for n in [name, *(c[0] if isinstance(c, list) and len(c) == 1 else c
                                     for c in choices)] if isinstance(n, str))


def _enforced_nodes(model, published) -> list:
    """The nodes of `model`'s published JSON schema whose `pattern` pydantic
    itself enforces for that field: the same pattern, in the same model (its
    root, or a `$defs` entry, by title), on the same field (the nearest
    property name above it). Any other pattern there (one only published)
    is the check's to run. Every pydantic `pattern` used to be skipped, and
    a `json_schema_extra` one then reached the handler unchecked."""
    enforced = _enforced_patterns(model)
    if not enforced or not isinstance(published, dict):
        return []
    defs = published.get("$defs")
    scopes = [published, *(defs.values() if isinstance(defs, dict) else ())]
    found, titles = [], {t for t, _f, _p in enforced}
    for scope in scopes:
        title = scope.get("title") if isinstance(scope, dict) else None
        if title not in titles:
            # Titled by something the core schema does not hold (a callable
            # json_schema_extra, a title generator): matched by field alone.
            enforced = enforced | {(title, f, p) for _t, f, p in enforced}
        stack = [(scope, None)]
        while stack:
            node, field = stack.pop()
            if isinstance(node, list):
                stack.extend((x, field) for x in node)
                continue
            if not isinstance(node, dict):
                continue
            if isinstance(node.get("pattern"), str) and (title, field, node["pattern"]) in enforced:
                found.append(node)
            for k, x in node.items():
                if k == "properties" and isinstance(x, dict):
                    stack.extend((sub, name) for name, sub in x.items())
                elif k not in ("$defs", "const", "enum", "default", "examples"):
                    stack.append((x, field))
    return found


def _nodes(tree):
    """Every dict and list in a JSON-like tree, the root included."""
    stack = [tree]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            yield x
            stack.extend(x.values())
        elif isinstance(x, list):
            yield x
            stack.extend(x)


def _fields(ann, initvars=False):
    """(name -> hint, optional-name set) for a dataclass or TypedDict,
    excluding dataclass fields the constructor does not accept. With
    `initvars`, a dataclass's InitVar pseudo-fields too, as their types:
    the constructor needs them, and a schema closed without them refused
    every value."""
    hints = _hints(ann)
    if dataclasses.is_dataclass(ann):
        kinds = [getattr(dataclasses, "_FIELD", None)]
        if initvars:
            kinds.append(getattr(dataclasses, "_FIELD_INITVAR", None))
        fs = [f for f in getattr(ann, "__dataclass_fields__", {}).values()
              if f.init and getattr(f, "_field_type", None) in kinds] \
            if kinds[0] is not None else [f for f in dataclasses.fields(ann) if f.init]
        names = [f.name for f in fs]
        for k in names:
            if isinstance(hints.get(k), dataclasses.InitVar):
                hints[k] = hints[k].type
        optional = {f.name for f in fs
                    if f.default is not dataclasses.MISSING
                    or f.default_factory is not dataclasses.MISSING}  # type: ignore[misc]
    else:
        names = list(hints) or list(_raw_annotations(ann))
        optional = set(names) - set(getattr(ann, "__required_keys__", names))
    return {k: hints.get(k) for k in names}, optional


def _object_schema(ann, closed=False, ctx=None) -> dict:
    """Build an object schema from a TypedDict or dataclass. One that refers
    to itself, through a field at any depth, is published once in `$defs`
    and referred to with a `$ref` (it raised RecursionError at registration,
    up to 0.5.2)."""
    ctx = ctx if ctx is not None else _Derive()
    if ann in ctx.open:
        if ctx.open[ann] is None:
            ctx.open[ann] = ctx.name(ann)
        return {"$ref": "#/$defs/" + ctx.open[ann]}
    ctx.open[ann] = None
    try:
        fields, optional = _fields(ann, initvars=not ctx.output)
        out = {"type": "object",
               "properties": {k: _schema(v, closed, ctx) for k, v in fields.items()}}
    finally:
        name = ctx.open.pop(ann)
    required = [k for k in fields if k not in optional]
    if required:
        out["required"] = required
    if closed:
        out["additionalProperties"] = False
    if name is not None:
        # As pydantic publishes a recursive model: the root is a `$ref`, and
        # `_localize` moves the `$defs` to the schema's root.
        return {"$ref": "#/$defs/" + name, "$defs": {name: out}}
    return out


def _localize(node, prefix: str, defs: dict, scope=None):
    """Pull nested `$defs` (pydantic emits them at each model's root) out of a
    schema the library derived into `defs`, and rewrite the `$ref`s that point
    at them. Each `$defs` block is its own scope: its entries are named
    `prefix` + their name, with a number added when that name is taken, so
    two models' same-named inner classes can never replace each other."""
    if isinstance(node, dict):
        block = node.pop("$defs", None)
        if isinstance(block, dict):
            # A block nested in another sees the outer block's names too
            # (a recursive dataclass inside another refers to both).
            scope = dict(scope or {})
            for k in block:
                n, i = prefix + k, 2
                while n in defs:
                    n, i = f"{prefix}{k}_{i}", i + 1
                scope[k], defs[n] = n, None          # reserved; filled below
            for k, v in block.items():
                defs[scope[k]] = _localize(v, prefix, defs, scope)
        ref = node.get("$ref")
        if scope and isinstance(ref, str) and ref.startswith("#/$defs/") and ref[8:] in scope:
            node["$ref"] = "#/$defs/" + scope[ref[8:]]
        for k in list(node):
            if k != "$ref":
                node[k] = _localize(node[k], prefix, defs, scope)
    elif isinstance(node, list):
        return [_localize(v, prefix, defs, scope) for v in node]
    return node


def _hoist_defs(schema: dict, prefix: str = "") -> dict:
    """A derived schema with every `$defs` block in it gathered at its root."""
    defs: dict = {}
    schema = _localize(schema, prefix, defs)
    if defs:
        schema["$defs"] = defs
    return schema


def _json_copy(schema, what: str, error):
    """A deep copy of a schema the developer passed, which must be JSON: the
    published and checked schema then shares nothing with the caller's."""
    try:
        return json.loads(json.dumps(schema, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise error(f"{what} is not JSON") from None


def _jsonable_default(v):
    """A JSON-safe rendering of a parameter default, or _MISSING to omit it."""
    if isinstance(v, enum.Enum):
        v = v.value
    elif isinstance(v, (datetime.date, datetime.datetime, datetime.time)):
        v = v.isoformat()
    elif isinstance(v, pathlib.PurePath):
        v = str(v)
    elif dataclasses.is_dataclass(v) and not isinstance(v, type):
        v = dataclasses.asdict(v)
    try:
        json.dumps(v, allow_nan=False)
        return v
    except (TypeError, ValueError):
        return _MISSING


def _has_key(node, key, depth=0) -> bool:
    """Whether `key` appears as a member name anywhere in a JSON-like tree."""
    if depth > MAX_DEPTH:
        return False
    if isinstance(node, dict):
        return key in node or any(_has_key(v, key, depth + 1) for v in node.values())
    if isinstance(node, list):
        return any(_has_key(v, key, depth + 1) for v in node)
    return False


def _object_root(schema):
    """The object schema at the root of a given input schema: the root itself
    when its type is "object" (or ["object"]), or, for a root that is only a
    `$ref` (a pydantic recursive model's), the object schema it names. Else
    None: MCP arguments are passed by name."""
    def is_object(node):
        return isinstance(node, dict) and node.get("type") in ("object", ["object"])
    if is_object(schema):
        return schema
    if isinstance(schema, dict) and "type" not in schema and "$ref" in schema:
        target = _resolve(schema, schema["$ref"])
        return target if is_object(target) else None
    return None


def _given_input_schema(fn, given) -> tuple[dict, dict]:
    """An `input_schema=` as it will be published and checked, deep-copied,
    its structure as given, and the object schema at its root. Its `pattern`s
    are published and not enforced (the handler is the validator), so they
    are not compiled."""
    if _object_root(given) is None:
        raise TypeError(f"{_fname(fn)}: input_schema must be a JSON Schema dict with "
                        f"\"type\": \"object\" (or a root $ref to one): MCP arguments "
                        f"are passed by name")
    if not isinstance(_object_root(given).get("properties", {}), dict):
        raise TypeError(f"{_fname(fn)}: input_schema 'properties' must be a dict")
    given = _json_copy(given, f"{_fname(fn)}: input_schema", TypeError)
    problem = _vet(given, "input_schema", patterns=False)
    if problem:
        raise TypeError(f"{_fname(fn)}: {problem}")
    return given, _object_root(given)


def _unapplied(ann, depth=0):
    """The first pydantic or annotated-types metadata in an Annotated[] of
    `ann` (through Optional, Union, list and the like, not into classes),
    which this library would drop; a pydantic Field() that only describes
    (no constraint: description, title, discriminator) is not one."""
    if depth > MAX_DEPTH:
        return None
    if type(ann).__name__ == "TypeAliasType" and hasattr(ann, "__value__"):
        return _unapplied(ann.__value__, depth + 1)
    if typing.get_origin(ann) is typing.Annotated:
        for m in ann.__metadata__:
            if (type(m).__module__ or "").split(".")[0] in ("pydantic", "annotated_types") \
                    and not (type(m).__name__ == "FieldInfo" and not getattr(m, "metadata", ())):
                return m
        return _unapplied(typing.get_args(ann)[0], depth + 1)
    if typing.get_origin(ann) is typing.Literal:
        return None
    for a in typing.get_args(ann):
        hit = _unapplied(a, depth + 1)
        if hit is not None:
            return hit
    return None


def _input_schema(fn, given=None, *, converted=True) -> tuple[dict, dict]:
    """Return (inputSchema, inject) where inject records the Principal/Context
    parameter names and the resolved hints used to deserialize arguments.
    With `given` (the tool's `input_schema=`), that schema is the answer: the
    signature is read only for the injected parameters, and there are no
    hints, so arguments reach the handler as the JSON the client sent.

    inject["patterns"] is what `_check` is to enforce of the schema's
    `pattern`s: True, or (when `converted`, the arguments being converted
    before the handler runs) the id()s of the nodes whose pattern a pydantic
    model published, which that model enforces itself, in linear time, when
    the argument is converted. Python's `re` backtracks, so running a pattern
    written for pydantic's engine on client input could cost exponential
    time (`^(a|aa)+$`, 37 characters: two seconds)."""
    root = None
    if given is not None:
        given, root = _given_input_schema(fn, given)
    hints = _hints(fn)
    _desc, docs = _parse_doc(inspect.getdoc(fn))
    bound = set(fn.keywords) if isinstance(fn, functools.partial) else set()
    props, required, defs = {}, [], {}
    inject = {"principal": None, "context": None, "hints": hints, "patterns": True}
    ctx = _Derive()
    var_kw = False
    sig = inspect.signature(fn)
    if given is None and sig.parameters and all(
            p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in sig.parameters.values()):
        raise TypeError(f"{_fname(fn)}: signature is only *args/**kwargs, so no schema "
                        f"can be derived (a decorator without functools.wraps?)")
    for name, p in sig.parameters.items():
        if p.kind is p.VAR_KEYWORD:
            var_kw = True
            continue
        if p.kind is p.VAR_POSITIONAL or name == "self" or name in bound:
            continue
        if p.kind is p.POSITIONAL_ONLY:
            raise TypeError(f"{_fname(fn)}: parameter {name!r} is positional-only; "
                            f"MCP arguments are passed by name")
        ann = hints.get(name, p.annotation)
        if _is_marker(ann, Principal):
            inject["principal"] = name    # injected, never exposed to the model
            continue
        if _is_marker(ann, Context):
            inject["context"] = name
            continue
        sub = _marker_subclass(ann)
        if sub:
            raise TypeError(f"{_fname(fn)}: parameter {name!r} is annotated with "
                            f"{sub.__name__}, a subclass of a micromcp marker; annotate "
                            f"with the marker itself (subclasses are neither injected "
                            f"nor exposed)")
        if isinstance(ann, str) and _string_marker(ann):
            # Reads like a marker but does not resolve to micromcp's class: it
            # is either an app's own Principal (must stay a client argument)
            # or ours under a TYPE_CHECKING-only import (must be injected).
            # Guessing either way is a security bug, so refuse.
            raise TypeError(f"{_fname(fn)}: annotation {ann!r} on parameter {name!r} "
                            f"does not resolve at runtime; import micromcp."
                            f"{_string_marker(ann)} normally, or rename your own class")
        if given is not None:
            continue
        meta = _unapplied(ann)
        if meta is not None:
            # As for a Field() default below: the constraint would be
            # published nowhere and enforced by nothing, silently.
            raise TypeError(f"{_fname(fn)}: parameter {name!r} is annotated with {meta!r}, "
                            f"which micromcp does not apply; put the constraint in a "
                            f"pydantic model parameter, or give the tool an input_schema=")
        s = _localize(_schema(ann, closed=True, ctx=ctx), f"{name}__", defs)
        if name in docs:
            s = ctx.copied(s, {**s, "description": docs[name]})
        if type(p.default).__name__ == "FieldInfo" \
                and type(p.default).__module__.startswith("pydantic"):
            # `x: int = Field(default=3, ge=0)` works in pydantic-based
            # servers. Here the handler would receive the FieldInfo object
            # itself when the argument is omitted, and the constraints would
            # be dropped, so it is refused rather than half-honored.
            raise TypeError(f"{_fname(fn)}: parameter {name!r} defaults to a pydantic Field(); "
                            f"give it a plain default (and a pydantic model parameter for "
                            f"constraints)")
        if p.default is inspect.Parameter.empty:
            required.append(name)
        else:
            d = _jsonable_default(p.default)
            if d is not _MISSING:
                s = ctx.copied(s, {**s, "default": d})
        props[name] = s
    # Names a client may never pass, whatever the schema allows: a keyword
    # bound with functools.partial (a call-time keyword replaced it, so an
    # open schema let the client choose `db=`), `self`, an injected one.
    inject["reserved"] = frozenset(
        bound | {n for n in sig.parameters if n == "self"}
        | {inject[k] for k in ("principal", "context") if inject[k] is not None})
    if given is not None:
        inject["hints"] = {}
        props, defs = root.get("properties", {}), {k: v for k, v in given.items()
                                                   if k != "properties"}
    out = given if given is not None else {"type": "object", "properties": props}
    if _has_key(props, "x-mcp-header") or _has_key(defs, "x-mcp-header"):
        # The transport says a server MUST check an `Mcp-Param-*` header
        # against the argument it mirrors. This server does not read those
        # headers, so it must not publish the annotation that makes clients
        # send them (a pydantic `json_schema_extra` can carry one in).
        raise TypeError(f"{_fname(fn)}: the input schema carries 'x-mcp-header', which this "
                        f"server does not validate; remove the annotation")
    if given is not None:
        for kind in ("principal", "context"):
            if inject[kind] is not None and inject[kind] in props:
                # The injected value would silently replace the client's.
                raise TypeError(f"{_fname(fn)}: input_schema has a property "
                                f"{inject[kind]!r}, which is the handler's injected "
                                f"{kind} parameter; rename the parameter")
        return out, inject
    if required:
        out["required"] = required
    if not var_kw:
        out["additionalProperties"] = False
    if defs:
        out["$defs"] = defs
    # Only nodes of the published schema, which lives as long as the tool.
    skip = frozenset(id(n) for n in _nodes(out) if id(n) in ctx.patterns) \
        if converted and ctx.patterns else frozenset()
    problem = _vet(out, "inputSchema", patterns=True, skip=skip)
    if problem:
        # Derived from the handler's own annotations (a pydantic Field's
        # pattern, say): a schema `_check` could not apply would fail calls.
        raise TypeError(f"{_fname(fn)}: {problem}")
    if skip:
        inject["patterns"] = skip
    return out, inject


# Validation keywords `_check` does not implement. A schema the server
# generates never has them; a hand-written `output_schema` might, and a rule
# that is advertised but not enforced would let the server send structured
# content that breaks its own schema, so such a schema is refused when the tool
# is registered: on every subschema `_check` can reach, `$ref` targets
# anywhere in the document included. Annotations (title, description,
# default, x-...) are fine.
_UNCHECKED = frozenset({
    "not", "if", "then", "else", "dependentRequired", "dependentSchemas", "propertyNames",
    "patternProperties", "minProperties", "maxProperties", "contains", "minContains",
    "maxContains", "unevaluatedProperties", "unevaluatedItems", "$dynamicRef",
    "$recursiveRef", "contentEncoding", "contentMediaType", "contentSchema",
})


def _output_schema(fn, explicit):
    if explicit is not None:
        explicit = _json_copy(explicit, f"{_fname(fn)}: output_schema", ValueError)
        problem = _vet(explicit, "output_schema", patterns=True, unchecked=True)
        if problem:
            raise ValueError(f"{_fname(fn)}: {problem}")
        return explicit
    ret = _hints(fn).get("return")
    if ret is not None and (typing.is_typeddict(ret) or dataclasses.is_dataclass(ret)):
        out = _hoist_defs(_object_schema(ret, ctx=_Derive(output=True)))
        if "$ref" in out and "type" not in out:
            # A recursive type: the root is its object schema itself, as an
            # outputSchema's must be.
            out = {**_resolve(out, out["$ref"]), "$defs": out["$defs"]}
        problem = _vet(out, "outputSchema", patterns=True)
        if problem:
            raise TypeError(f"{_fname(fn)}: {problem}")
        return out
    return None          # a bare `-> dict` says nothing worth declaring


# ---------------------------------------------------------------- JSON -> typed values
def _conversion(ann):
    """How `_from_json` converts every valid JSON value of `ann`, when it
    needs no walk: "same" (returned as it is), "int" (an integral float
    becomes an int, as for `int`), or None (anything else)."""
    ann = _unwrap(ann)
    if ann is int:
        return "int"
    if ann in (str, float, bool, list, dict, typing.Any, None, type(None)) \
            or ann is inspect.Parameter.empty or isinstance(ann, str):
        return "same"
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        out = "same"
        for a in typing.get_args(ann):
            kind = _conversion(a)
            if kind is None:
                return None
            if _unwrap(a) is float and out == "same":
                return "same"        # a float member before any int takes 5.0 as it is
            if kind == "int":
                out = "int"
        return out
    return None


_PLAIN: dict = {}


def _plain_kind(ann):
    # Keyed by the repr too: Union[int, float] == Union[float, int], and the
    # order of the members decides what 5.0 becomes.
    try:
        key = (ann, repr(ann))
        if key not in _PLAIN:
            _PLAIN[key] = _conversion(ann)
        return _PLAIN[key]
    except TypeError:                        # an unhashable Annotated[] metadata
        return _conversion(ann)


def _plain_value(x):
    return int(x) if type(x) is float and x.is_integer() else x


_ALT_SCHEMAS: dict = {}


def _alt_schema(ann) -> dict:
    """One Union member's schema, standalone (its `$defs` at its root), for
    choosing the member a value converts to. Derived once per type: a
    pydantic model's `model_json_schema()` per element cost ~85 us."""
    hit = _ALT_SCHEMAS.get(id(ann))          # by id(): hashing a Literal hashes every member
    if hit is None or hit[0] is not ann:
        if len(_ALT_SCHEMAS) >= 1024:
            _ALT_SCHEMAS.clear()
        hit = _ALT_SCHEMAS[id(ann)] = (ann, _hoist_defs(_schema(ann, closed=True)))
    return hit[1]


_LITERALS: dict = {}


def _literal_members(ann) -> dict:
    """A Literal's (or an Enum class's) members by `_key`: a Literal[Enum.X] value maps back to
    the member, and 1.0 to the literal 1 it matched. Built once per type
    object (a scan per element made a list of a 1000-code Literal
    O(n x 1000) to convert), and found by its id(), as hashing a Literal
    hashes all its members; the cache holds the type, so the id() stays
    its own, and is emptied when it reaches 512 types."""
    hit = _LITERALS.get(id(ann))
    if hit is not None and hit[0] is ann:
        return hit[1]
    out, members = {}, list(ann) if isinstance(ann, type) else typing.get_args(ann)
    for a in members:                         # an Enum member first, as it always won
        if isinstance(a, enum.Enum):
            out.setdefault(_key(a.value), a)
    for a in members:
        if not isinstance(a, enum.Enum):
            out.setdefault(_key(a), a)
    if len(_LITERALS) >= 512:
        _LITERALS.clear()
    _LITERALS[id(ann)] = (ann, out)
    return out


def _may_match(v, schema) -> bool:
    """False when `schema`'s own `type` rules `v` out: the cheap test before
    a full check."""
    t = schema.get("type") if isinstance(schema, dict) else None
    if t is None:
        return True
    ts = [t] if isinstance(t, str) else t
    return any(_CHECKS.get(x, lambda _v: True)(v) for x in ts)


_SAME_HASH = 32


def _flood_checked(items: list) -> list:
    """`items`, unless more than _SAME_HASH of them share one hash: Python's
    hash of an int, a float or a tuple is predictable, and a set of n values
    that all hash alike costs n**2 / 2 comparisons to build (16,000 ints
    1 + i * (2**61 - 1): seconds). Counting the hashes in a dict keyed by
    the hash itself costs O(n) whatever they are; values that convert to
    equal objects count alike too, and 32 of those is no real argument."""
    counts: dict = {}
    for x in items:
        h = hash(x)
        counts[h] = n = counts.get(h, 0) + 1
        if n > _SAME_HASH:
            raise ValueError("too many set members share a hash")
    return items


def _from_json(v, ann, depth=0):
    """Inverse of `_schema`: turn validated JSON into what the handler declared
    (dates, paths, enums, sets, tuples, dataclasses, pydantic models)."""
    if depth > MAX_DEPTH:
        raise ValueError("nested too deeply")
    ann = _unwrap(ann)
    if ann is int and isinstance(v, float) and v.is_integer():
        return int(v)                        # 5.0 passed the schema as an integer
    if v is None or ann is None or ann is inspect.Parameter.empty or ann is typing.Any \
            or isinstance(ann, str) or isinstance(ann, type) and ann in _PRIM:
        return v                             # (hashing a Literal hashes every member)
    if hasattr(ann, "__supertype__"):
        return _from_json(v, ann.__supertype__, depth)
    if isinstance(ann, type):
        if issubclass(ann, enum.Enum):
            return ann(v)
        if ann in _FORMATS and isinstance(v, str):
            return ann.fromisoformat(v)
        if issubclass(ann, pathlib.PurePath) and isinstance(v, str):
            return ann(v)
        if issubclass(ann, (bytes, bytearray)) and isinstance(v, str):
            return ann(v.encode())
        if callable(getattr(ann, "model_validate", None)):
            return ann.model_validate(v)
        if (dataclasses.is_dataclass(ann) or typing.is_typeddict(ann)) and isinstance(v, dict):
            fields, _opt = _fields(ann, initvars=True)
            out = {k: _from_json(x, fields.get(k), depth + 1) for k, x in v.items()}
            return ann(**out) if dataclasses.is_dataclass(ann) else out
        return v
    origin, args = typing.get_origin(ann), typing.get_args(ann)
    if origin is typing.Literal:
        return _literal_members(ann).get(_key(v), v)
    if origin in (typing.Union, types.UnionType):
        alts = [a for a in args if a is not type(None)]
        if len(alts) == 1:
            # Optional[X]: the value passed the whole check and is not None,
            # so it is an X; checking it again per element bought nothing.
            return _from_json(v, alts[0], depth)
        failed = None
        for a in alts:
            # The first member the value matches, as the check's anyOf found
            # it. A plain JSON type is decided by its type; anything else by
            # its own schema, patterns aside: a pydantic member enforces its
            # own when it converts, and one that refuses passes the value on.
            u = _unwrap(a)
            if isinstance(u, type) and u in _PRIM:
                if _CHECKS[_PRIM[u]](v):
                    return _from_json(v, u, depth)
                continue
            if typing.get_origin(u) is typing.Literal \
                    or isinstance(u, type) and issubclass(u, enum.Enum):
                # Its schema is an `enum`: looked up, not checked per element
                # (a 1000-code Literal in a Union cost 250 us an element).
                if _key(v) not in _literal_members(u):
                    continue
            else:
                sch = _alt_schema(a)
                if not _may_match(v, sch) or _check(v, sch, patterns=False) is not None:
                    continue
            try:
                return _from_json(v, a, depth)
            except Exception as exc:          # noqa: BLE001 - the next member may take it
                failed = exc
        if failed is not None:
            raise failed
        return v
    if origin is list and args:
        kind = _plain_kind(args[0])
        if kind == "same":
            return v
        if kind == "int":
            return [_plain_value(x) for x in v]
        return [_from_json(x, args[0], depth + 1) for x in v]
    if origin in (set, frozenset):
        items = [_from_json(x, args[0], depth + 1) if args else x for x in v]
        return origin(_flood_checked(items))
    if origin is tuple:
        if args and args[-1] is not Ellipsis:
            return tuple(_from_json(x, a, depth + 1) for x, a in zip(v, args, strict=False))
        return tuple(_from_json(x, args[0], depth + 1) if args else x for x in v)
    if origin is dict and len(args) == 2:
        kind = _plain_kind(args[1])
        if kind == "same":
            return v
        if kind == "int":
            return {k: _plain_value(x) for k, x in v.items()}
        return {k: _from_json(x, args[1], depth + 1) for k, x in v.items()}
    return v


# ---------------------------------------------------------------- validator
_CHECKS = {
    # JSON Schema's integer is any number with no fractional part: 5.0 is one
    # (Python and some models write it that way). `_from_json` hands an `int`
    # parameter the int.
    "integer": lambda v: (isinstance(v, int) and not isinstance(v, bool))
    or (isinstance(v, float) and v.is_integer()),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}
# Work one `_check` may do before it refuses the value: node visits, each a
# (value, subschema) pair, and memoized verdicts. Only a `$ref` can bring the
# checker back to a subschema it has been at, and a verdict reached through
# a `$ref` whose target lies on a cycle of references is memoized, so a value
# of V nodes against a schema of S nodes needs about V*S visits; the budget
# is that plus CHECK_WORK. A schema with no cycle is checked once per path
# to each subschema, which only a hand-built nest of anyOf/oneOf over shared
# `$defs` makes large: the budget refuses that as too complex to check.
CHECK_WORK = 1_000_000
_NUMBER_KEYS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
_COUNT_KEYS = ("minLength", "maxLength", "minItems", "maxItems")
_INPLACE = ("anyOf", "oneOf", "allOf")          # subschemas applied to the same value
# Compiled `pattern`s, filled when a schema that enforces them is registered:
# a pattern is compiled once, and one Python's `re` cannot compile is refused
# then, not met by every call.
_PATTERNS: dict = {}
_SCALARS = (str, int, float, bool, type(None))


def _key(v):
    """A hashable key for a JSON value under JSON equality: numbers equal by
    value share one (1, 1.0 and, as numbers, 0 and -0.0), a boolean is never
    a number, and arrays and objects compare member by member.

    A number is keyed by its canonical text, not by itself: Python's int
    hash is predictable (1 + i * (2**61 - 1) all hash alike), so a set of
    client numbers could be made to collide, and `uniqueItems` over 16,000
    of them took seconds. A str hash is randomized per process."""
    if v is None:
        return (0,)
    if isinstance(v, bool):
        return (1, v)
    if isinstance(v, (int, float)):
        # An integral value as hex (1 and 1.0, 0 and -0.0 alike; no digit
        # limit as str() has), any other float as its repr, never "0x...".
        return (2, hex(int(v)) if isinstance(v, int) or v.is_integer() else repr(v))
    if isinstance(v, str):
        return (3, v)
    if isinstance(v, list):
        return (4, tuple(_key(x) for x in v))
    if isinstance(v, dict):
        return (5, frozenset((k, _key(x)) for k, x in v.items()))
    return (6, type(v).__name__, repr(v))   # not JSON: equal only to its own kind


def _same(a, b) -> bool:
    """JSON equality: numbers compare by value (1.0 is 1, as JSON Schema says
    of `const` and `enum`), a boolean is never a number, arrays and objects
    compare member by member, and nothing else crosses types."""
    ta, tb = type(a), type(b)
    if ta in _SCALARS and tb in _SCALARS:
        if ta is bool or tb is bool:
            return a is b
        if ta in (int, float) and tb in (int, float):
            return a == b
        return ta is tb and a == b
    return _key(a) == _key(b)


@functools.lru_cache(maxsize=256)
def _pattern(p: str):
    """A pattern no registration compiled (an elicitation schema's, say), or
    None when Python's `re` cannot compile it."""
    try:
        return re.compile(p)
    except (re.error, TypeError, RecursionError):
        return None


def _resolve(root, ref):
    """The subschema a local `$ref` names ("#", or "#/" and a JSON pointer
    into the document: "#/$defs/X", "#/definitions/X", ...), or _MISSING.
    The fragment is percent-decoded before it is split (RFC 6901, section 6)."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return _MISSING
    pointer = urllib.parse.unquote(ref[1:])
    if pointer and not pointer.startswith("/"):
        return _MISSING
    node = root
    for part in pointer.split("/")[1:] if pointer else ():
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and re.fullmatch(r"0|[1-9][0-9]*", part) \
                and int(part) < len(node):
            node = node[int(part)]
        else:
            return _MISSING
    return node if isinstance(node, (dict, bool)) else _MISSING


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_count(v) -> bool:
    """A JSON Schema non-negative integer: 3, or 3.0 (an integral number)."""
    return _is_number(v) and v >= 0 and (isinstance(v, int) or v.is_integer())


def _inplace_edges(root, node):
    """(subschema, path suffix) for each subschema applied to the same value
    as `node`: its `$ref` target and its anyOf/oneOf/allOf members."""
    out = []
    if "$ref" in node:
        out.append((_resolve(root, node["$ref"]), ".$ref"))
    for key in _INPLACE:
        subs = node.get(key)
        for i, s in enumerate(subs if isinstance(subs, list) else ()):
            out.append((s, f".{key}[{i}]"))
    return out


_FOLLOWED = ("anyOf", "oneOf", "allOf", "items", "prefixItems", "additionalProperties")
_CYCLES: dict = {}


def _ref_cycles(root) -> frozenset:
    """The id()s of the `$ref` targets in `root` that lie on a cycle of
    references: the only ones `_Checking` memoizes. Found once per schema
    and kept with it (a bounded cache that holds the schema, so its id()s
    stay its own); a schema changed after its first check keeps the answer,
    which costs time at worst, never a wrong verdict."""
    hit = _CYCLES.get(id(root))
    if hit is not None and hit[0] is root:
        return hit[1]

    def refs_under(node):
        """The targets of the `$ref`s `_check` can meet below `node` before
        it meets another target."""
        out, stack, seen = [], [node], set()
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
                continue
            if not isinstance(x, dict) or id(x) in seen:
                continue
            seen.add(id(x))
            if "$ref" in x:
                t = _resolve(root, x["$ref"])
                if isinstance(t, dict):
                    out.append(t)
            stack.extend(x[k] for k in _FOLLOWED if k in x)
            if isinstance(x.get("properties"), dict):
                stack.extend(x["properties"].values())
        return out

    edges, todo = {}, refs_under(root)
    while todo:
        t = todo.pop()
        if id(t) not in edges:
            below = refs_under(t)
            edges[id(t)] = [id(u) for u in below]
            todo.extend(u for u in below if id(u) not in edges)
    cyclic = set()
    for start in edges:
        stack, seen = list(edges[start]), set()
        while stack:
            t = stack.pop()
            if t == start:
                cyclic.add(start)
                break
            if t not in seen:
                seen.add(t)
                stack.extend(edges.get(t, ()))
    cyclic = frozenset(cyclic)
    if len(_CYCLES) >= 1024:
        _CYCLES.clear()
    _CYCLES[id(root)] = (root, cyclic)
    return cyclic


def _multiple(v, mult) -> bool:
    """Whether `v` is a multiple of `mult`, as jsonschema decides it. An
    integer multiple is tested exactly (a float is a rational number):
    (v / mult) % 1 rounded, and accepted 1e20 as a multiple of 3. A float
    multiple by its quotient, so 0.5 is a multiple of 0.1 (exactly, it is
    not: 0.1 is no binary fraction), exactly when the quotient overflows."""
    F = fractions.Fraction
    try:
        if isinstance(mult, int):
            return (v if isinstance(v, int) else F(v)) % mult == 0
        try:
            q = v / mult
            return int(q) == q
        except OverflowError:
            return (F(v) / F(mult)).denominator == 1
    except (OverflowError, ValueError, TypeError, ZeroDivisionError):
        return False             # inf or nan, or a multiple no registration vetted


class _Refused(Exception):
    pass


def _vet(schema, where: str, *, patterns: bool, unchecked: bool = False,
         skip=frozenset()) -> str | None:
    """What would make `_check` fail on every call against `schema`, as
    "<where>.<path>: <problem>", or None. Run when a tool is registered, over
    every subschema `_check` can reach: every `$ref` must resolve, every type
    be known, every keyword `_check` reads have a value it can use, no
    subschema may refer back to itself without a value in between, and no
    run of `$ref`/anyOf/oneOf/allOf without a value in between may be longer
    than MAX_DEPTH (the checker's own limit, so a schema that registers can
    be checked). With `patterns`, each `pattern` is compiled (and kept) now,
    except on the nodes in `skip`, which `_check` will not run. With
    `unchecked`, a keyword `_check` does not implement is refused too."""
    root, seen, reached = schema, set(), []
    todo = [(schema, where)]
    while todo:                       # every reachable subschema, once
        node, at = todo.pop()
        if isinstance(node, bool):
            continue
        if not isinstance(node, dict):
            return f"{at}: a subschema must be an object or a boolean"
        if id(node) in seen:
            continue
        seen.add(id(node))
        reached.append((node, at))
        if "$id" in node and node is not root:
            return f"{at}: '$id' on a subschema is not supported"
        if unchecked:
            for key in node:
                if key in _UNCHECKED:
                    return (f"{at}: {key!r} is a rule this server does not check, so results "
                            f"could break the schema it advertises; remove it, or enforce it "
                            f"in the tool")
        children = []
        if "$ref" in node:
            target = _resolve(root, node["$ref"])
            if target is _MISSING:
                return (f"{at}.$ref: {node['$ref']!r} does not resolve from the schema's "
                        f"root (only local references, '#' or '#/' and a JSON pointer, "
                        f"are supported)")
            children.append((target, f"{at}.$ref"))
        if "type" in node:
            t = node["type"]
            ts = [t] if isinstance(t, str) else t
            if not isinstance(ts, list) or not ts \
                    or any(not isinstance(x, str) or x not in _CHECKS for x in ts):
                return f"{at}.type: unknown type {t!r}"
        if "enum" in node and not isinstance(node["enum"], list):
            return f"{at}.enum: must be a list"
        if "required" in node and (not isinstance(node["required"], list) or any(
                not isinstance(k, str) for k in node["required"])):
            return f"{at}.required: must be a list of names"
        for key in _NUMBER_KEYS:
            if key in node and not _is_number(node[key]):
                return f"{at}.{key}: must be a number"
        if "multipleOf" in node and not (_is_number(node["multipleOf"])
                                         and node["multipleOf"] > 0):
            return f"{at}.multipleOf: must be a number above 0"
        for key in _COUNT_KEYS:
            if key in node and not _is_count(node[key]):
                return f"{at}.{key}: must be a whole number, 0 or more"
        if "uniqueItems" in node and not isinstance(node["uniqueItems"], bool):
            return f"{at}.uniqueItems: must be a boolean"
        if "format" in node and not isinstance(node["format"], str):
            return f"{at}.format: must be a string"
        if "pattern" in node:
            p = node["pattern"]
            if not isinstance(p, str):
                return f"{at}.pattern: must be a string"
            if patterns and id(node) not in skip and p not in _PATTERNS:
                try:
                    _PATTERNS[p] = re.compile(p)
                except (re.error, RecursionError) as e:
                    return (f"{at}.pattern: {p!r} is not a Python regular expression "
                            f"({e}), so it cannot be enforced")
        for key in _INPLACE:
            if key in node:
                subs = node[key]
                if not isinstance(subs, list) or not subs:
                    return f"{at}.{key}: must be a non-empty list of subschemas"
                children.extend((s, f"{at}.{key}[{i}]") for i, s in enumerate(subs))
        if "prefixItems" in node:
            subs = node["prefixItems"]
            if not isinstance(subs, list):
                return f"{at}.prefixItems: must be a list of subschemas"
            children.extend((s, f"{at}.prefixItems[{i}]") for i, s in enumerate(subs))
        for key in ("items", "additionalProperties"):
            if key in node:
                children.append((node[key], f"{at}.{key}"))
        if "properties" in node:
            props = node["properties"]
            if not isinstance(props, dict):
                return f"{at}.properties: must be an object"
            children.extend((s, f"{at}.properties.{k}") for k, s in props.items())
        todo.extend(reversed(children))

    # The subschemas applied to one value: a depth-first search over the
    # edges that consume no value ($ref, anyOf, oneOf, allOf), three colors.
    # A grey node met again is a cycle; a black one has its height (the
    # longest run of such edges below it to a subschema that does anything).
    grey, height = object(), {}

    def run(node, at, d):
        if not isinstance(node, dict) or not node:
            return -1                 # true, false, {}: decided with no work
        h = height.get(id(node))
        if h is grey:
            raise _Refused(f"{at}: refers to itself with no value in between")
        if h is not None:
            return h
        if d > MAX_DEPTH:
            raise _Refused(f"{at}: more than {MAX_DEPTH} $ref/anyOf/oneOf/allOf in a row "
                           f"with no value in between; the checker cannot follow it")
        height[id(node)] = grey
        h = 0
        for sub, suffix in _inplace_edges(root, node):
            h = max(h, 1 + run(sub, at + suffix, d + 1))
        if h > MAX_DEPTH:
            raise _Refused(f"{at}: more than {MAX_DEPTH} $ref/anyOf/oneOf/allOf in a row "
                           f"with no value in between; the checker cannot follow it")
        height[id(node)] = h
        return h

    try:
        for node, at in reached:
            run(node, at, 0)
    except _Refused as e:
        return str(e)
    return None


def _tree_size(tree) -> int:
    """The number of nodes in a JSON-like tree, each container counted once,
    walked without copying the containers."""
    n, stack, seen = 1, [], set()
    if isinstance(tree, (dict, list)):
        seen.add(id(tree))
        stack.append(iter(tree.values() if isinstance(tree, dict) else tree))
    while stack:
        for x in stack[-1]:
            n += 1
            if isinstance(x, (dict, list)) and id(x) not in seen:
                seen.add(id(x))
                stack.append(iter(x.values() if isinstance(x, dict) else x))
                break
        else:
            stack.pop()
    return n


class _TooComplex(Exception):
    pass


class _TooDeep(Exception):
    pass


class _Fail:
    """A failed check, relative to the value it was found in: `steps`, the
    keys and indexes down to the part that failed (a linked list, outermost
    first), and what failed. Its text is written only for the failure that
    is reported: anyOf discards most of them, and a path or an `enum`'s repr
    built per element made a large body quadratic (or 34 GB) to check."""
    __slots__ = ("steps", "kind", "arg")

    def __init__(self, kind, arg=None, steps=None):
        self.kind, self.arg, self.steps = kind, arg, steps

    def under(self, step):
        return _Fail(self.kind, self.arg, (step, self.steps))

    def text(self, path: str) -> str:
        s = self.steps
        while s is not None:
            step, s = s
            if isinstance(step, int):
                path = f"{path or 'value'}[{step}]"
            else:
                path = f"{path}.{_clip(step[0])}" if path else f"{_clip(step[0])}"
        where, prefix = path or "value", f"{path}." if path else ""
        kind, a = self.kind, self.arg
        if isinstance(a, float) and a.is_integer() and kind in _COUNT_KEYS:
            a = int(a)
        if kind == "extra":
            # The client's own names, so a few of them, each cut short.
            first = heapq.nsmallest(_NAMES_SHOWN, a, key=lambda k: (not isinstance(k, str), str(k)))
            names = repr([_clip(k) if isinstance(k, str) else k for k in first])
            if len(a) > _NAMES_SHOWN:
                names = f"{names[:-1]}, and {len(a) - _NAMES_SHOWN} more]"
            return f"unexpected {prefix and prefix[:-1] + ': '}{names}"
        if kind == "missing":
            return f"missing required {prefix}{_clip(a) if isinstance(a, str) else a}"
        return _TEXTS[kind].format(where=where, a=a)


# A failure's text names what the client sent; these bound it (300,000
# unknown keys made a 3.6 MB message, a 3 MB key a 3 MB path).
_NAMES_SHOWN, _NAME_CHARS, _MESSAGE_CHARS = 5, 64, 1000


def _clip(text, limit=_NAME_CHARS):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


_TEXTS = {
    "false": "{where} is not allowed",
    "schema": "{where}: unsupported schema {a!r}",
    "ref": "{where}: unresolvable $ref {a!r}",
    "anyOf": "{where} matches none of the allowed types",
    "oneOf": "{where} must match exactly one alternative (matched {a})",
    "const": "{where} must be {a!r}",
    "enum": "{where} must be one of {a!r}",
    "typename": "{where}: unsupported schema type {a!r}",
    "type": "{where} must be {a}",
    "minimum": "{where} must be >= {a}",
    "maximum": "{where} must be <= {a}",
    "exclusiveMinimum": "{where} must be > {a}",
    "exclusiveMaximum": "{where} must be < {a}",
    "multipleOf": "{where} must be a multiple of {a}",
    "minLength": "{where} must be at least {a} characters",
    "maxLength": "{where} must be at most {a} characters",
    "rx": "{where}: the schema's pattern cannot be checked",
    "pattern": "{where} does not match the required pattern",
    "format": "{where} is not a valid {a}",
    "minItems": "{where} needs at least {a} items",
    "maxItems": "{where} allows at most {a} items",
    "unique": "{where} must not contain duplicates",
}
_FALSE = _Fail("false")
_ANY = _Fail("anyOf")


class _Enum:
    """An `enum`, as keys hashed once per check (it was scanned, and its repr
    built, per element: a list of a 1000-code Literal took minutes)."""
    __slots__ = ("keys", "lists", "dicts")

    def __init__(self, members):
        self.keys = {_key(m) for m in members}
        self.lists = any(isinstance(m, list) for m in members)
        self.dicts = any(isinstance(m, dict) for m in members)

    def has(self, v) -> bool:
        if isinstance(v, list) and not self.lists or isinstance(v, dict) and not self.dicts:
            return False
        return _key(v) in self.keys


class _Checking:
    """One top-level `_check`: the memo of verdicts, and the work it has done.

    anyOf/oneOf try every alternative, and a failing one is followed to the
    bottom, so two alternatives that both recurse (pydantic publishes that
    for `Optional[Union[A, B]]` of two recursive models) cost 2**depth
    without a memo. Only a `$ref` can bring the checker back to a subschema
    for a part of the value it has checked there before (without one, a
    schema is a tree), and only a `$ref` target on a cycle of references
    can be reached again and again as the value goes deeper, so the verdict
    for one part of the value against such a target is decided once, and
    nothing else is remembered (every target was, until a discriminated
    union of 30 models cost 1.7 GB for a 3.75 MB body). The value
    is not changed while it is checked, so `id()` pairs are stable keys. A
    verdict does not depend on the path or the depth: a failure is relative
    to the part of the value it was found in, and passing a depth limit ends
    the whole check (`_TooDeep`), as the work budget does."""

    def __init__(self, root, value, patterns):
        self.root, self.value = root, value
        self.patterns = patterns is not False
        self.skip = patterns if isinstance(patterns, (set, frozenset)) else ()
        self.memo: dict = {}
        self.cyclic = None                   # the root's `_ref_cycles`, on the first `$ref`
        self.refs: dict = {}
        self.enums: dict = {}
        self.visits, self.limit, self.sized = 0, CHECK_WORK, False

    def over(self):
        if self.sized:
            raise _TooComplex
        self.sized = True
        self.limit = CHECK_WORK + _tree_size(self.value) * _tree_size(self.root)
        if self.visits > self.limit:
            raise _TooComplex

    def check(self, value, schema, path="", depth=0):
        """The problem with `value` as text, or None."""
        fail = self.c(value, schema, depth, 0)
        return None if fail is None else fail.text(path)

    def c(self, v, s, depth, run):
        """`v` against subschema `s`: None, or a `_Fail`. `depth` counts the
        parts of the value descended into, `run` the subschemas applied to
        this same part ($ref, anyOf, oneOf, allOf) since the last one."""
        if s is True:
            return None
        if s is False:
            return _FALSE
        if not isinstance(s, dict):
            return _Fail("schema", s)
        if not s:
            return None
        if depth > MAX_DEPTH or run > MAX_DEPTH:
            raise _TooDeep
        self.visits += 1
        if self.visits > self.limit:
            self.over()
        if "$ref" in s:
            ref = s["$ref"]
            target = self.refs.get(ref, _MISSING) if isinstance(ref, str) else _MISSING
            if target is _MISSING:
                target = _resolve(self.root, ref)
                if target is _MISSING:
                    return _Fail("ref", ref)
                self.refs[ref] = target
            if self.cyclic is None:
                self.cyclic = _ref_cycles(self.root)
            if id(target) in self.cyclic:
                key = (id(v), id(target))
                fail = self.memo.get(key, _MISSING)
                if fail is _MISSING:
                    fail = self.c(v, target, depth, run + 1)
                    self.memo[key] = fail
                    self.visits += 1             # a verdict kept is work too
            else:
                fail = self.c(v, target, depth, run + 1)
            if fail is not None:
                return fail
            # (Keywords beside `$ref` apply too, as in JSON Schema 2020-12.)
        if "anyOf" in s:
            for sub in s["anyOf"]:
                if self.c(v, sub, depth, run + 1) is None:
                    break
            else:
                return _ANY
            # (A value that matched goes on: keywords beside `anyOf` apply too.)
        if "oneOf" in s:
            hits = 0
            for sub in s["oneOf"]:
                hits += self.c(v, sub, depth, run + 1) is None
                if hits > 1:
                    break
            if hits != 1:
                return _Fail("oneOf", hits)
        if "allOf" in s:
            for sub in s["allOf"]:
                fail = self.c(v, sub, depth, run + 1)
                if fail is not None:
                    return fail
        if "const" in s and not _same(v, s["const"]):
            return _Fail("const", s["const"])
        if "enum" in s:
            members = self.enums.get(id(s))
            if members is None:
                members = self.enums[id(s)] = _Enum(s["enum"])
            if not members.has(v):
                return _Fail("enum", s["enum"])
        t = s.get("type")
        if t is not None:
            ts = [t] if isinstance(t, str) else t
            if not isinstance(ts, list) or not ts \
                    or any(not isinstance(x, str) or x not in _CHECKS for x in ts):
                return _Fail("typename", t)
            if not any(_CHECKS[x](v) for x in ts):
                return _Fail("type", " or ".join(ts))
        if isinstance(v, str):
            if "minLength" in s and len(v) < s["minLength"]:
                return _Fail("minLength", s["minLength"])
            if "maxLength" in s and len(v) > s["maxLength"]:
                return _Fail("maxLength", s["maxLength"])
            if "pattern" in s and self.patterns and id(s) not in self.skip:
                p = s["pattern"]
                rx = _PATTERNS.get(p) if isinstance(p, str) else None
                rx = rx or _pattern(p)
                if rx is None:
                    return _Fail("rx")
                if not rx.search(v):
                    return _Fail("pattern")
            fmt = s.get("format")
            parser = _FORMAT_PARSERS.get(fmt) if isinstance(fmt, str) else None
            if parser:
                try:
                    parser(v)
                except ValueError:
                    return _Fail("format", fmt)
            return None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            for key in _NUMBER_KEYS:
                if key in s:
                    bound = s[key]
                    if not (v >= bound if key == "minimum" else v <= bound
                            if key == "maximum" else v > bound
                            if key == "exclusiveMinimum" else v < bound):
                        return _Fail(key, bound)
            mult = s.get("multipleOf")
            if mult:
                ok = _multiple(v, mult)
                if not ok:
                    return _Fail("multipleOf", mult)
            return None
        # Array and object keywords apply to any array or object, whether or not
        # this (sub)schema names the type itself: beside `anyOf`, say.
        if isinstance(v, list):
            if "minItems" in s and len(v) < s["minItems"]:
                return _Fail("minItems", s["minItems"])
            if "maxItems" in s and len(v) > s["maxItems"]:
                return _Fail("maxItems", s["maxItems"])
            if s.get("uniqueItems") and len(v) > 1:
                # JSON equality, hashed: [1, 1.0] and [[1], [1.0]] repeat an
                # item (compared as json.dumps text, they passed).
                seen = set()
                for x in v:
                    k = _key(x)
                    if k in seen:
                        return _Fail("unique")
                    seen.add(k)
            pre, items = s.get("prefixItems", ()), s.get("items")
            if pre or items is not None:
                n = len(pre)
                for i, x in enumerate(v):
                    sub = pre[i] if i < n else items
                    if sub is None:
                        break
                    fail = self.c(x, sub, depth + 1, 0)
                    if fail is not None:
                        return fail.under(i)
            return None
        if isinstance(v, dict):
            for k in s.get("required", ()):
                if k not in v:
                    return _Fail("missing", k)
            props = s.get("properties", {})
            extra = s.get("additionalProperties")
            if "patternProperties" in s:
                # Not enforced here, so which other properties are
                # "additional" is not known: they are left to the handler.
                extra = None
            if extra is False:
                unknown = v.keys() - props.keys()
                if unknown:
                    return _Fail("extra", unknown)
            if props or extra is not None:
                for k, x in v.items():
                    sub = props[k] if k in props else extra
                    if sub is None:
                        continue
                    fail = self.c(x, sub, depth + 1, 0)
                    if fail is not None:
                        return fail.under((k,))
        return None


def _check(value, schema, path="", *, patterns=True, stats=None) -> str | None:
    """Validate `value` against JSON Schema: the subset `_schema` emits plus the
    value constraints pydantic emits. Unknown constructs fail closed.

    Returns a human-readable problem, or None when the value conforms. Never
    raises: a value the checker cannot finish (over its work budget, nested
    past MAX_DEPTH, or an unexpected failure) is refused. `patterns=False`
    publishes `pattern` but does not enforce it (an `input_schema=`, whose
    handler validates); a set of node id()s skips those nodes' patterns
    (ones a pydantic model enforces when the argument is converted).
    `stats`, a dict, receives the number of node visits as "visits".
    """
    run = _Checking(schema, value, patterns)
    try:
        problem = run.check(value, schema, path, 0)
    except _TooComplex:
        problem = f"{path or 'value'} is too complex to check"
    except _TooDeep:
        problem = f"{path or 'value'} is nested too deeply"
    except Exception:            # RecursionError included: fail closed, never a 500
        log.warning("schema check failed; refusing the value", exc_info=True)
        problem = f"{path or 'value'} could not be checked against its schema"
    if stats is not None:
        stats["visits"], stats["memo"] = run.visits, len(run.memo)
    return problem if problem is None else _clip(problem, _MESSAGE_CHARS)
