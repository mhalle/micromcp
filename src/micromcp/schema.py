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
import warnings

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
    """One derivation's state. `defs`: the `$defs` of the schema being
    derived, shared with `_localize`, so a class's name and a pydantic
    model's inner names never collide. `open`: the TypedDicts and
    dataclasses being expanded. `inlined`: each one expanded once already,
    with the dict it was expanded into; reached again, that dict becomes a
    `$ref` and its content moves to `$defs` (every use was expanded again,
    so a class shared at each level doubled the schema per level: 16 levels,
    8 MB). `names`: the `$defs` name of each class that has one, one per
    class object (two classes named alike, `a.Node` and `b.Node`, once
    shared one). `made`: those names, in order. `output`: an output schema
    (a dataclass's InitVars are constructor arguments, not part of what it
    returns). `who` and `path` say where an error is."""

    def __init__(self, who="", output=False):
        self.defs: dict = {}
        self.open: set = set()
        self.inlined: dict = {}
        self.names: dict = {}
        self.made: list = []
        self.output, self.who, self.path = output, who, []

    def name(self, cls) -> str:
        if cls not in self.names:
            base = getattr(cls, "__name__", None) or "Self"
            n, i = base, 2
            while n in self.defs:
                n, i = f"{base}_{i}", i + 1
            self.names[cls] = n
            self.defs[n] = {}            # reserved; filled when known
            self.made.append(n)
        return self.names[cls]

    def where(self) -> str:
        if self.output:
            what = "the return type" + (f", field {'.'.join(self.path)}" if self.path else "")
        elif self.path:
            what = f"parameter {self.path[0]!r}" + (
                f", field {'.'.join(self.path[1:])}" if self.path[1:] else "")
        else:
            what = "a type"
        return f"{self.who}: {what}" if self.who else what

    def finish(self):
        """Pull the `$defs` of pydantic models inside the classes moved to
        `$defs` up to the root, as `_localize` does for everything else."""
        for n in list(self.made):
            self.defs[n] = _localize(self.defs[n], f"{n}__", self.defs)


def _close(node):
    """additionalProperties:false on an object schema. Never beside a `$ref`
    or on a schema that is not an object's: keywords beside a `$ref` apply
    too, so a closed `{"$ref": ..., "additionalProperties": false}` allowed
    no property at all."""
    if isinstance(node, dict) and node.get("type") == "object" and "$ref" not in node:
        node.setdefault("additionalProperties", False)


def _schema(ann, closed=False, ctx=None) -> dict:
    """Map a type annotation to a JSON Schema fragment. `closed` adds
    additionalProperties:false to nested objects (used for inputs)."""
    ctx = ctx if ctx is not None else _Derive()
    while True:
        origin = typing.get_origin(ann)
        if origin is typing.Annotated:
            return _annotated_schema(ann, closed, ctx)
        if origin in _KEY_MARKERS:
            ann = typing.get_args(ann)[0]
        elif type(ann).__name__ == "TypeAliasType" and hasattr(ann, "__value__"):
            ann = ann.__value__
        else:
            break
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


# ---------------------------------------------------------------- Annotated[] metadata
# What an Annotated[] carries from pydantic or annotated-types, recognized by
# class name (neither package is imported). A constraint JSON Schema can say
# is published and enforced by the check; one that cannot be said is refused
# at registration; one that changes nothing about which JSON is valid
# (Strict, AllowInfNan: JSON has no inf or nan) is accepted as it is.
_META_PACKAGES = ("pydantic", "pydantic_core", "annotated_types")
_BOUNDS = {"Gt": ("gt", "exclusiveMinimum"), "Ge": ("ge", "minimum"),
           "Lt": ("lt", "exclusiveMaximum"), "Le": ("le", "maximum")}
_NO_EFFECT = frozenset({"Strict", "AllowInfNan"})
_GENERAL_OK = frozenset({"strict", "allow_inf_nan"})     # a Field()'s other settings
_KNOWN_META = frozenset({*_BOUNDS, *_NO_EFFECT, "Interval", "MultipleOf", "MinLen", "MaxLen",
                         "Len", "StringConstraints", "_PydanticGeneralMetadata", "FieldInfo"})


def _has_bytes(ann) -> bool:
    """True when `ann` is bytes or bytearray, also as a Union member."""
    ann = _unwrap(ann)
    if hasattr(ann, "__supertype__"):              # a NewType over bytes
        return _has_bytes(ann.__supertype__)
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        return any(_has_bytes(a) for a in typing.get_args(ann))
    return isinstance(ann, type) and issubclass(ann, (bytes, bytearray))


class _Unsaid(Exception):
    """An Annotated[] metadata object this library cannot express."""


def _constraints(m, name) -> list:
    """(kind, value) pairs for one metadata object, kind one of "min",
    "max", "xmin", "xmax", "multipleOf", "minLen", "maxLen", "pattern", or
    raises _Unsaid with the reason. `name` is that of its class, or of the
    first class it inherits from pydantic or annotated-types."""
    if name in _BOUNDS:
        attr, key = _BOUNDS[name]
        return [(key, getattr(m, attr, None))]
    if name == "Interval":
        return [(key, getattr(m, attr)) for attr, key in _BOUNDS.values()
                if getattr(m, attr, None) is not None]
    if name == "MultipleOf":
        return [("multipleOf", m.multiple_of)]
    if name in ("MinLen", "MaxLen", "Len"):
        out = []
        if getattr(m, "min_length", None) is not None:
            out.append(("minLen", m.min_length))
        if getattr(m, "max_length", None) is not None:
            out.append(("maxLen", m.max_length))
        return out
    if name in _NO_EFFECT:
        return []
    if name == "StringConstraints":
        changes = [k for k in ("strip_whitespace", "to_upper", "to_lower", "ascii_only")
                   if getattr(m, k, None)]
        if changes:
            raise _Unsaid(f"{', '.join(changes)} changes or restricts the value in a way "
                          f"JSON Schema cannot say")
        return [(k, v) for k, v in (("minLen", m.min_length), ("maxLen", m.max_length),
                                    ("pattern", m.pattern)) if v is not None]
    if name == "_PydanticGeneralMetadata":
        out = []
        for k, v in vars(m).items():
            if k == "pattern":
                out.append(("pattern", v))
            elif k not in _GENERAL_OK:
                raise _Unsaid(f"{k}= is not a constraint JSON Schema can express")
        return out
    raise _Unsaid("it is not a constraint JSON Schema can express")


_KEYWORDS = {"string": {"minLen": "minLength", "maxLen": "maxLength", "pattern": "pattern"},
             "array": {"minLen": "minItems", "maxLen": "maxItems"},
             "integer": {k: k for k in ("minimum", "maximum", "exclusiveMinimum",
                                        "exclusiveMaximum", "multipleOf")}}
_KEYWORDS["number"] = _KEYWORDS["integer"]


def _constrain(s: dict, kind, value) -> dict:
    """`s` with one constraint added (a copy), or raises _Unsaid. Through an
    Optional's anyOf, each non-null member gets it, as pydantic applies it."""
    if "anyOf" in s and "type" not in s:
        members = [m if m == {"type": "null"} else _constrain(m, kind, value)
                   for m in s["anyOf"]]
        if all(m == {"type": "null"} for m in members):
            raise _Unsaid("it has no value to apply to")
        return {**s, "anyOf": members}
    t = s.get("type")
    key = _KEYWORDS.get(t, {}).get(kind) if isinstance(t, str) else None
    if key is None:
        raise _Unsaid(f"it does not apply to {'a ' + t if isinstance(t, str) else 'this'} "
                      f"value in JSON Schema")
    if key == "pattern":
        ok = isinstance(value, str)
    elif key in ("minLength", "maxLength", "minItems", "maxItems"):
        ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    else:
        ok = _is_number(value) and value == value and abs(value) != float("inf") \
            and (key != "multipleOf" or value > 0)
    if not ok:
        raise _Unsaid(f"its value {value!r} is not one JSON Schema's {key} can hold")
    if key in s:
        # A second constraint of one kind: both apply.
        return {**s, "allOf": [*s.get("allOf", ()), {key: value}]}
    return {**s, key: value}


def _annotated_schema(ann, closed, ctx) -> dict:
    """The schema of an Annotated[] type: its type's, with what its metadata
    says. Refused with a TypeError naming where it is: metadata from
    pydantic or annotated-types that changes validation in a way JSON
    Schema cannot express (a validator, a predicate, a UUID version...),
    which the server would otherwise drop silently."""
    s = _schema(typing.get_args(ann)[0], closed, ctx)
    is_bytes = _has_bytes(typing.get_args(ann)[0])
    todo = list(ann.__metadata__)
    while todo:
        m = todo.pop(0)
        if m is None or isinstance(m, str):
            continue
        cls = m if isinstance(m, type) else type(m)
        if cls.__name__ in ("Doc", "DocInfo") \
                and isinstance(getattr(m, "documentation", None), str):
            s = {**s, "description": m.documentation}
            continue
        # Known by the first class in its MRO from those packages: a subclass
        # (SQLModel's Field() returns a FieldInfo subclass) was dropped
        # silently when only its own class was looked at.
        base = next((c for c in cls.__mro__
                     if (getattr(c, "__module__", None) or "").split(".")[0] in _META_PACKAGES),
                    None)
        name = base.__name__ if base is not None else None
        if name not in _KNOWN_META and getattr(m, "__is_annotated_types_grouped_metadata__",
                                               None) is True:
            # annotated-types' GroupedMetadata (its own or anyone's, as
            # pydantic finds it): what it yields is the metadata.
            try:
                todo[:0] = list(m)
            except TypeError:              # the flag without the iteration
                raise _Unsaid(f"{cls.__name__} says it is grouped metadata "
                              "and cannot be iterated") from None
            continue
        if base is None:
            continue                       # someone else's metadata: not a pydantic rule
        if name == "FieldInfo":
            for attr in ("title", "description"):
                if isinstance(getattr(m, attr, None), str):
                    s = {**s, attr: getattr(m, attr)}
            todo[:0] = list(getattr(m, "metadata", None) or ())
            continue
        try:
            for kind, value in _constraints(m, name):
                if kind in ("minLen", "maxLen") and is_bytes:
                    # The JSON string is checked in characters, and the
                    # handler gets its UTF-8 bytes: "é" is 1 and 2.
                    raise _Unsaid("a length on bytes counts bytes, and the JSON string "
                                  "that carries them is checked in characters")
                s = _constrain(s, kind, value)
        except _Unsaid as why:
            raise TypeError(
                f"{ctx.where()}: {ann!r} carries {m!r}, which micromcp cannot apply: {why}. "
                f"Move the parameter into a pydantic model (pydantic then applies it when "
                f"the argument is converted), or check it in the handler") from None
    return s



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
        for k in names:
            # A key's own Required[]/NotRequired[] decides, as the resolved
            # hint has it: under `from __future__ import annotations` the
            # class's __required_keys__ misses them (found by review after
            # 0.6.0). Annotated[] and ReadOnly[] may wrap the marker.
            h = hints.get(k)
            while typing.get_origin(h) not in (None, typing.Required, typing.NotRequired):
                h = typing.get_args(h)[0] if typing.get_origin(h) is typing.Annotated \
                    or typing.get_origin(h) in _KEY_MARKERS else None
            if typing.get_origin(h) is typing.Required:
                optional.discard(k)
            elif typing.get_origin(h) is typing.NotRequired:
                optional.add(k)
    return {k: hints.get(k) for k in names}, optional


def _object_schema(ann, closed=False, ctx=None) -> dict:
    """Build an object schema from a TypedDict or dataclass. One reached
    again in the same derivation (it refers to itself, or two fields share
    it) is published once in `$defs` and referred to with a `$ref`: the
    dict its first use was expanded into becomes that `$ref`."""
    ctx = ctx if ctx is not None else _Derive()
    if ann in ctx.open or ann in ctx.names:
        return {"$ref": "#/$defs/" + ctx.name(ann)}
    first = ctx.inlined.get(ann)
    if first is not None:
        n = ctx.name(ann)
        ctx.defs[n] = dict(first)
        first.clear()
        first["$ref"] = "#/$defs/" + n
        return {"$ref": "#/$defs/" + n}
    ctx.open.add(ann)
    try:
        fields, optional = _fields(ann, initvars=not ctx.output)
        props = {}
        for k, v in fields.items():
            ctx.path.append(k)
            try:
                props[k] = _schema(v, closed, ctx)
            finally:
                ctx.path.pop()
    finally:
        ctx.open.discard(ann)
    out = {"type": "object", "properties": props}
    required = [k for k in fields if k not in optional]
    if required:
        out["required"] = required
    if closed:
        out["additionalProperties"] = False
    if ann in ctx.names:
        # It referred to itself while it was expanded: as pydantic publishes
        # a recursive model, its uses are `$ref`s (registration raised
        # RecursionError up to 0.5.2).
        ctx.defs[ctx.names[ann]] = out
        return {"$ref": "#/$defs/" + ctx.names[ann]}
    ctx.inlined[ann] = out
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
            # A block nested in another sees the outer block's names too.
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


def _standalone(ann, closed=False, output=False, who="") -> dict:
    """The schema of one type with every `$defs` entry it needs at its root."""
    ctx = _Derive(who, output)
    schema = _localize(_schema(ann, closed, ctx), "", ctx.defs)
    ctx.finish()
    if ctx.defs:
        schema = {**schema, "$defs": ctx.defs}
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
    """Where a given input schema lists its parameters, when its root says
    `"type": "object"`, as MCP requires (the one rule): the root itself, or
    the schema its root `$ref` names (a pydantic recursive model's, with the
    type added beside it), which the root already makes an object. Else None."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return None
    if "$ref" in schema:
        target = _resolve(schema, schema["$ref"])
        return target if isinstance(target, dict) else None
    return schema


def _given_input_schema(fn, given) -> tuple[dict, dict]:
    """An `input_schema=` as it will be published and checked, deep-copied,
    its structure as given, and the object schema at its root. Its `pattern`s
    are published and not enforced (the handler is the validator), so they
    are not compiled."""
    if _object_root(given) is None:
        raise TypeError(f"{_fname(fn)}: input_schema must be a JSON Schema dict whose "
                        f"root says \"type\": \"object\", as MCP requires (beside a root "
                        f"$ref too: add it to a pydantic model's schema)")
    if not isinstance(_object_root(given).get("properties", {}), dict):
        raise TypeError(f"{_fname(fn)}: input_schema 'properties' must be a dict")
    given = _json_copy(given, f"{_fname(fn)}: input_schema", TypeError)
    problem = _vet(given, "input_schema", patterns=False)
    if problem:
        raise TypeError(f"{_fname(fn)}: {problem}")
    return given, _object_root(given)


def _listed_names(given, candidates=()) -> set:
    """Every property name an object value of `given` can carry, as OpenAPI
    writes an operation's parameters: its root's `properties` (less those
    whose schema is `false`, which no value may carry) and `required`, and
    those of what it composes at that level, through `$ref`s: `allOf`,
    `anyOf`, `oneOf`, `then`/`else`, `dependentSchemas`, `dependentRequired`
    and draft-07 `dependencies`. A name under `if` or `not` is a test, not a
    declaration. Of `candidates` (the handler's parameters), those a
    `patternProperties` pattern matches are listed too. Parts of the wrong
    shape list nothing (`_vet` does not reach every keyword)."""
    def strs(v):
        return [k for k in v if isinstance(k, str)] if isinstance(v, list) else []

    def subs(v):
        return v if isinstance(v, list) else ()

    names, seen, todo, patterns = set(), set(), [given], []
    while todo:
        node = todo.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        props = node.get("properties")
        if isinstance(props, dict):
            names.update(k for k, v in props.items() if v is not False)
        names.update(strs(node.get("required")))
        if isinstance(node.get("patternProperties"), dict):
            patterns.extend(node["patternProperties"])
        if "$ref" in node:
            todo.append(_resolve(given, node["$ref"]))
        for key in ("allOf", "anyOf", "oneOf"):
            todo.extend(subs(node.get(key)))
        todo.extend(node.get(key) for key in ("then", "else"))
        for key in ("dependentSchemas", "dependentRequired", "dependencies"):
            deps = node.get(key)
            for v in deps.values() if isinstance(deps, dict) else ():
                names.update(strs(v))           # dependentRequired, dependencies' arrays
                todo.append(v)                  # dependentSchemas, dependencies' schemas
    for pattern in patterns:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                compiled = re.compile(pattern)
            except (re.error, TypeError, OverflowError, RecursionError, ValueError):
                continue    # a pattern Python cannot read lists nothing here
        names.update(k for k in candidates if compiled.search(k))
    return names


def _bound_keywords(fn) -> set:
    """The keywords bound with functools.partial anywhere along `fn`'s chain:
    partials of partials, and through `__wrapped__` (functools.wraps around
    a partial). A client may never set one: a call's keyword replaces it."""
    out, seen = set(), set()
    while fn is not None and id(fn) not in seen:
        seen.add(id(fn))
        if isinstance(fn, functools.partial):
            out.update(fn.keywords)
            fn = fn.func
        else:
            fn = getattr(fn, "__wrapped__", None)
    return out


def _input_schema(fn, given=None, *, derive=True) -> tuple[dict, dict]:
    """Return (inputSchema, inject) where inject records the Principal/Context
    parameter names, the names a client may never pass ("reserved"), and the
    resolved hints used to deserialize arguments. With `given` (the tool's
    `input_schema=`), that schema is the answer: the signature is read only
    for the injected parameters, and there are no hints, so arguments reach
    the handler as the JSON the client sent. Without `derive` (a prompt's or
    a resource template's arguments, which are strings coerced by type), no
    schema is derived: the answer is only `inject`."""
    root = None
    if given is not None:
        given, root = _given_input_schema(fn, given)
    hints = _hints(fn)
    _desc, docs = _parse_doc(inspect.getdoc(fn))
    bound = _bound_keywords(fn)
    props, required = {}, []
    inject = {"principal": None, "context": None, "hints": hints, "names": None}
    takes = {}                     # name -> required, of each parameter a client may set
    ctx = _Derive(_fname(fn))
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
        takes[name] = p.default is inspect.Parameter.empty
        if given is not None or not derive:
            continue
        ctx.path = [name]
        s = _localize(_schema(ann, closed=True, ctx=ctx), f"{name}__", ctx.defs)
        if name in docs:
            s = {**s, "description": docs[name]}
        if type(p.default).__name__ == "FieldInfo" \
                and type(p.default).__module__.startswith("pydantic"):
            # `x: int = Field(default=3, ge=0)` works in pydantic-based
            # servers. Here the handler would receive the FieldInfo object
            # itself when the argument is omitted, so it is refused; the
            # same Field() inside Annotated[] is applied.
            raise TypeError(f"{_fname(fn)}: parameter {name!r} defaults to a pydantic Field(); "
                            f"write it as Annotated[{getattr(ann, '__name__', ann)}, Field(...)] "
                            f"with a plain default")
        if p.default is inspect.Parameter.empty:
            required.append(name)
        else:
            d = _jsonable_default(p.default)
            if d is not _MISSING:
                s = {**s, "default": d}
        props[name] = s
    ctx.path = []
    ctx.finish()
    # Names a client may never pass, whatever the schema allows: a keyword
    # bound with functools.partial (a call-time keyword replaced it, so an
    # open schema let the client choose `db=`), `self`, an injected one.
    inject["reserved"] = frozenset(
        bound | {n for n in sig.parameters if n == "self"}
        | {inject[k] for k in ("principal", "context") if inject[k] is not None})
    defs = ctx.defs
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
        clash = sorted(k for k in _listed_names(given) if k in inject["reserved"])
        if clash:
            # The bound or injected value would silently replace the
            # client's, or the client's would replace a partial's.
            raise TypeError(f"{_fname(fn)}: input_schema has the propert"
                            f"{'y' if len(clash) == 1 else 'ies'} {', '.join(map(repr, clash))}, "
                            f"which the handler gets from functools.partial or by injection, "
                            f"never from a client; rename it")
        if not var_kw:
            # Without **kwargs the handler takes exactly its parameters: the
            # schema must name only those and every one without a default, and
            # a call passes only the names it lists, even when it is open (an
            # unlisted name reached a keyword the schema meant to hide).
            listed = _listed_names(given, takes)
            extra = sorted(k for k in listed if k not in takes)
            if extra:
                raise TypeError(f"{_fname(fn)}: input_schema lists {', '.join(map(repr, extra))}, "
                                f"which the handler does not take; add the parameter or "
                                f"**kwargs")
            missing = sorted(k for k, need in takes.items() if need and k not in listed)
            if missing:
                raise TypeError(f"{_fname(fn)}: parameter {', '.join(map(repr, missing))} has "
                                f"no default and input_schema does not list it (or its "
                                f"schema is false)")
            inject["names"] = frozenset(listed)
        return out, inject
    if required:
        out["required"] = required
    if not var_kw:
        out["additionalProperties"] = False
    if defs:
        out["$defs"] = defs
    problem = _vet(out, "inputSchema", patterns=True)
    if problem:
        # Derived from the handler's own annotations (a pydantic Field's
        # pattern, say): a schema `_check` could not apply would fail calls.
        raise TypeError(f"{_fname(fn)}: {problem}")
    for name, s in props.items():
        # A published default its own schema refuses (`n: int = "five"`, or
        # `s: str = None` without `| None`) tells clients something false.
        if "default" in s:
            one = {"type": "object", "properties": {name: s}, "$defs": out.get("$defs", {})}
            problem = _check({name: json.loads(json.dumps(s["default"]))}, one)   # as published
            if problem:
                raise TypeError(f"{_fname(fn)}: parameter {name!r} defaults to "
                                f"{s['default']!r:.40}, which its annotation refuses ({problem}); "
                                f"fix the default, or annotate `X | None = None` for None")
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
        if not isinstance(explicit, dict):
            # The wire field is a schema object: `True` made tools/list
            # invalid, and `False` was dropped unseen (found by review after
            # 0.6.0). A boolean is still fine anywhere below the root.
            raise ValueError(f"{_fname(fn)}: output_schema must be a JSON Schema object "
                             f"(a dict), not {type(explicit).__name__}")
        explicit = _json_copy(explicit, f"{_fname(fn)}: output_schema", ValueError)
        problem = _vet(explicit, "output_schema", patterns=True, unchecked=True)
        if problem:
            raise ValueError(f"{_fname(fn)}: {problem}")
        return explicit
    ret = _hints(fn).get("return")
    if ret is not None and (typing.is_typeddict(ret) or dataclasses.is_dataclass(ret)):
        out = _standalone(ret, output=True, who=_fname(fn))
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
    becomes an int, as for `int`), or None (anything else). A union is
    "same" only when every member is: any other is converted value by value,
    where the member is chosen as the check chose it (found by review after
    0.6.0: shortcuts for unions with float, int or a constrained member
    handed over the wrong type inside a list or dict)."""
    ann = _unwrap(ann)
    if ann is int:
        return "int"
    if ann in (str, float, bool, list, dict, typing.Any, None, type(None)) \
            or ann is inspect.Parameter.empty or isinstance(ann, str):
        return "same"
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        return "same" if all(_conversion(a) == "same" for a in typing.get_args(ann)) else None
    return None


_PLAIN: dict = {}


def _plain_kind(ann):
    try:
        if ann not in _PLAIN:
            _PLAIN[ann] = _conversion(ann)
        return _PLAIN[ann]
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
        hit = _ALT_SCHEMAS[id(ann)] = (ann, _standalone(ann, closed=True))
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


class _Refusal(ValueError):
    """Arguments refused while they were converted, with a text a client may
    read ("too complex to check", "nested too deeply")."""


def _from_json(v, ann, depth=0, work=None):
    """Inverse of `_schema`: turn validated JSON into what the handler declared
    (dates, paths, enums, sets, tuples, dataclasses, pydantic models).
    `work` is the conversion's budget (`_Budget`), shared by every check a
    Union makes to choose its member; a check over it, or a value nested
    too deeply, raises (`_TooComplex`, `_TooDeep`, or `_Overflow` for an
    inline budget), and never picks a member."""
    if work is None:
        work = _Budget(None, None, limit=CHECK_WORK)
    if depth > MAX_DEPTH:
        raise _TooDeep
    ann = _unwrap(ann)
    if ann is int and isinstance(v, float) and v.is_integer():
        return int(v)                        # 5.0 passed the schema as an integer
    if v is None or ann is None or ann is inspect.Parameter.empty or ann is typing.Any \
            or isinstance(ann, str) or isinstance(ann, type) and ann in _PRIM:
        return v                             # (hashing a Literal hashes every member)
    if hasattr(ann, "__supertype__"):
        return _from_json(v, ann.__supertype__, depth, work)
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
            out = {k: _from_json(x, fields.get(k), depth + 1, work) for k, x in v.items()}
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
            return _from_json(v, alts[0], depth, work)
        failed, plain = None, True
        for a in alts:
            # The first member the value matches, as the check's anyOf found
            # it, chosen as `_choice` says.
            how = _choice(a)
            if how == "type":
                if _CHECKS[_PRIM[a]](v):
                    return _from_json(v, a, depth, work)
                continue
            plain = plain and _unwrap(a) is typing.Any
            if how == "lookup":
                # Any JSON value, arrays and objects too: `_key` keys them all
                # (found by review after 0.6.0: they were skipped, and a
                # member whose value is an object was never found).
                if _key(v) not in _literal_members(a):
                    continue
            else:
                sch = _alt_schema(a)
                if not _may_match(v, sch) or work.check(v, sch, depth) is not None:
                    continue
            try:
                return _from_json(v, a, depth, work)
            except (_TooComplex, _TooDeep, _Overflow, _Refusal):
                raise
            except Exception as exc:          # noqa: BLE001 - the next member may take it
                failed = exc                  # (a pydantic member that refuses it)
        if failed is not None:
            raise failed
        if not plain:
            # No member took it: never hand the handler the raw JSON for a
            # declared class (it did, when every member's check was over
            # its budget).
            raise ValueError("the value matches none of the union's types")
        return v
    if origin is list and args:
        kind = _plain_kind(args[0])
        if kind == "same":
            return v
        if kind == "int":
            return [_plain_value(x) for x in v]
        return [_from_json(x, args[0], depth + 1, work) for x in v]
    if origin in (set, frozenset):
        items = [_from_json(x, args[0], depth + 1, work) if args else x for x in v]
        return origin(_flood_checked(items))
    if origin is tuple:
        if args and args[-1] is not Ellipsis:
            return tuple(_from_json(x, a, depth + 1, work) for x, a in zip(v, args, strict=False))
        return tuple(_from_json(x, args[0], depth + 1, work) if args else x for x in v)
    if origin is dict and len(args) == 2:
        kind = _plain_kind(args[1])
        if kind == "same":
            return v
        if kind == "int":
            return {k: _plain_value(x) for k, x in v.items()}
        return {k: _from_json(x, args[1], depth + 1, work) for k, x in v.items()}
    return v


def _convert(kwargs: dict, hints: dict, schema, *, inline=False) -> dict:
    """A tools/call's checked arguments, converted to the handler's types.
    One budget covers the whole conversion: `CHECK_WORK` plus the value's
    size times the input schema's, or `INLINE_WORK` with `inline` (over it,
    `_Overflow` is raised and the caller runs this again off the event
    loop). Over the budget, or nested too deeply, is a `_Refusal`."""
    work = _Budget(schema, kwargs, inline=inline)
    out = {}
    for k, v in kwargs.items():
        try:
            out[k] = _from_json(v, hints.get(k), 0, work)
        except _TooComplex:
            raise _Refusal(f"{_clip(k)} is too complex to check") from None
        except _TooDeep:
            raise _Refusal(f"{_clip(k)} is nested too deeply") from None
    return out


def _choice(a) -> str:
    """How `_from_json` chooses Union member `a` for a value, the one rule
    that and `_chooses` share: "type" for a bare str, int, float, bool, list
    or dict (by the value's JSON type), "lookup" for a bare Enum or Literal
    (by its members: a 1000-code Literal checked per element cost 250 us),
    and "schema" for anything else, by its own schema under the conversion's
    budget. A member with constraints (Annotated[...]) or behind an alias is
    never bare: its constraints choose it too (found by review after 0.6.0: a
    value only the next member allowed went to the constrained one)."""
    if typing.get_origin(a) is typing.Literal or isinstance(a, type) and issubclass(a, enum.Enum):
        return "lookup"
    if isinstance(a, type) and a in _PRIM:
        return "type"
    return "schema"


def _chooses(ann, seen) -> bool:
    """True when converting a value of `ann` can check a Union member's
    schema to choose it (`_from_json`'s `work.check`): the only conversion
    work a budget counts, so the only way one can go over INLINE_WORK."""
    ann = _unwrap(ann)
    if hasattr(ann, "__supertype__"):
        return _chooses(ann.__supertype__, seen)
    if isinstance(ann, type):
        if issubclass(ann, enum.Enum) or callable(getattr(ann, "model_validate", None)) \
                or not (dataclasses.is_dataclass(ann) or typing.is_typeddict(ann)) \
                or ann in seen:
            return False
        seen.add(ann)
        return any(_chooses(h, seen) for h in _fields(ann, initvars=True)[0].values())
    origin, args = typing.get_origin(ann), typing.get_args(ann)
    if origin in (typing.Union, types.UnionType):
        alts = [a for a in args if a is not type(None)]
        if len(alts) == 1:
            return _chooses(alts[0], seen)
        return any(_choice(a) == "schema" for a in alts)
    if origin in (list, set, frozenset, tuple, dict):
        return any(_chooses(a, seen) for a in args if a is not Ellipsis)
    return False


_CHOOSING: dict = {}


def _converts_by_check(hints: dict) -> bool:
    """True when converting arguments of these hints can check a Union
    member's schema, and so go over INLINE_WORK partway through. Such a
    conversion must start on the worker pool: run again from the start
    there, it ran the constructors and validators it had already run (a
    dataclass's `__post_init__` 3,208 times for 2,192 values). The return
    annotation is no argument: counted, a tool returning a Union answered
    every call from the pool, and 503 when it was full. Kept per hints
    dict, by its id() (the cache holds the dict)."""
    hit = _CHOOSING.get(id(hints))
    if hit is None or hit[0] is not hints:
        try:
            seen: set = set()
            out = any(_chooses(h, seen) for k, h in hints.items() if k != "return")
        except Exception:                    # noqa: BLE001 - when unsure, the pool
            out = True
        if len(_CHOOSING) >= 1024:
            _CHOOSING.clear()
        hit = _CHOOSING[id(hints)] = (hints, out)
    return hit[1]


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
# The work one check may do, counted in node visits (a value part against a
# subschema). A check refuses what is over its budget ("too complex to
# check"): CHECK_WORK plus the value's size times the schema's. A check run
# on the event loop (a body under the server's offload_bytes) gets
# INLINE_WORK instead; over it, the check is abandoned and run again from
# the start on the worker pool with the full budget. A visit is not a unit
# of time: a regex match, the comparisons of enum/const/uniqueItems and
# pydantic's validation count as one visit or none, and they hold the
# interpreter lock on a worker thread too.
CHECK_WORK = 1_000_000
INLINE_WORK = 50_000
# Verdicts kept per check: that of a container value against a `$ref`
# target, when reaching it took at least MEMO_MIN visits (one cheaper to
# reach is as cheap to reach again, and keeping it costs ~200 bytes), and
# while the memo holds fewer than MEMO_CAP entries (each failure kept counts
# one more per step of its path). Past the cap nothing is added; the budget
# decides.
MEMO_MIN = 32
MEMO_CAP = 100_000
_NUMBER_KEYS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
_COUNT_KEYS = ("minLength", "maxLength", "minItems", "maxItems")
_INPLACE = ("anyOf", "oneOf", "allOf")          # subschemas applied to the same value
# Compiled `pattern`s, filled when a schema that enforces them is registered:
# a pattern is compiled once, and one Python's `re` cannot compile is refused
# then, not met by every call.
_PATTERNS: dict = {}


class _TooComplex(Exception):
    pass


class _TooDeep(Exception):
    pass


class _Overflow(Exception):
    """A check or conversion run on the event loop went over INLINE_WORK:
    the caller runs it again on the worker pool."""


def _key(v, depth=0):
    """A hashable key for a JSON value under JSON equality: numbers equal by
    value share one (1, 1.0 and, as numbers, 0 and -0.0), a boolean is never
    a number, and arrays and objects compare member by member. `depth` is
    the value's own depth: past MAX_DEPTH it raises _TooDeep, as the check
    does (a value nested 600 deep in a set raised RecursionError).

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
    if depth > MAX_DEPTH:
        raise _TooDeep
    if isinstance(v, list):
        return (4, tuple(_key(x, depth + 1) for x in v))
    if isinstance(v, dict):
        return (5, frozenset((k, _key(x, depth + 1)) for k, x in v.items()))
    return (6, type(v).__name__, repr(v))   # not JSON: equal only to its own kind


def _same(a, b, depth=0) -> bool:
    """JSON equality, `a` the value and `b` from the schema: numbers compare
    by value (1.0 is 1, as JSON Schema says of `const` and `enum`), a
    boolean is never a number, arrays and objects compare member by member
    and stop at the first difference, and nothing else crosses types."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if _is_number(a) and _is_number(b):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        if depth > MAX_DEPTH:
            raise _TooDeep
        return all(_same(x, y, depth + 1) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return False
        if depth > MAX_DEPTH:
            raise _TooDeep
        return all(_same(a[k], b[k], depth + 1) for k in a)
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if a is None or b is None:
        return a is b
    return type(a) is type(b) and a == b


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


def _vet(schema, where: str, *, patterns: bool, unchecked: bool = False) -> str | None:
    """What would make `_check` fail on every call against `schema`, as
    "<where>.<path>: <problem>", or None. Run when a tool is registered, over
    every subschema `_check` can reach: every `$ref` must resolve, every type
    be known, every keyword `_check` reads have a value it can use, no
    subschema may refer back to itself without a value in between, and no
    run of `$ref`/anyOf/oneOf/allOf without a value in between may be longer
    than MAX_DEPTH (the checker's own limit, so a schema that registers can
    be checked). With `patterns`, each `pattern` is compiled (and kept) now.
    With `unchecked`, a keyword `_check` does not implement is refused too."""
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
            if patterns and p not in _PATTERNS:
                try:
                    _PATTERNS[p] = re.compile(p)
                except (re.error, RecursionError) as e:
                    return (f"{at}.pattern: {p!r} is not a Python regular expression ({e}). "
                            f"This server enforces patterns with Python's re, which does not "
                            f"accept everything pydantic (Rust regex) or ECMAScript does, such "
                            f"as \\p{{L}}: write the pattern in the syntax both accept, or "
                            f"validate the value in the handler")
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


class _Budget:
    """The work a check (or a whole conversion) may do, in visits. `inline`:
    INLINE_WORK, and going over it raises _Overflow. Otherwise CHECK_WORK at
    first; past that, the value's size times the schema's is added once
    (counting both is work, done only for a check that needs it), and going
    over that raises _TooComplex. A given `limit` is final."""

    def __init__(self, root, value, inline=False, limit=None):
        self.root, self.value, self.inline = root, value, inline
        self.visits = 0
        self.sized = inline or limit is not None
        self.limit = limit if limit is not None else INLINE_WORK if inline else CHECK_WORK

    def over(self):
        if self.inline:
            raise _Overflow
        if self.sized:
            raise _TooComplex
        self.sized = True
        self.limit = CHECK_WORK + _tree_size(self.value) * _tree_size(self.root)
        if self.visits > self.limit:
            raise _TooComplex

    def check(self, value, schema, depth=0):
        """`value` against `schema` (another root) under what is left of
        this budget: a `_Fail`, or None."""
        if not self.sized:
            self.sized = True
            self.limit = CHECK_WORK + _tree_size(self.value) * _tree_size(self.root)
        run = _Checking(schema, value, True, self.inline, max(self.limit - self.visits, 0))
        try:
            return run.c(value, schema, depth, 0)
        finally:
            self.visits += run.visits


class _Fail:
    """A failed check, relative to the value it was found in: `steps`, the
    keys and indexes down to the part that failed (a linked list, outermost
    first, `n` of them), and what failed. Its text is written only for the
    failure that is reported: anyOf discards most of them, and a path or an
    `enum`'s repr built per element made a large body quadratic (or 34 GB)
    to check."""
    __slots__ = ("steps", "kind", "arg", "n")

    def __init__(self, kind, arg=None, steps=None, n=0):
        self.kind, self.arg, self.steps, self.n = kind, arg, steps, n

    def under(self, step):
        return _Fail(self.kind, self.arg, (step, self.steps), self.n + 1)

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
            first, count = a
            names = repr([_clip(k) if isinstance(k, str) else k for k in first])
            if count > len(first):
                names = f"{names[:-1]}, and {count - len(first)} more]"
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


def _extra(names) -> _Fail:
    """The unexpected keys, as the first _NAMES_SHOWN of them and their
    count: a kept failure holds no more of the client's names than that."""
    first = heapq.nsmallest(_NAMES_SHOWN, names, key=lambda k: (not isinstance(k, str), str(k)))
    return _Fail("extra", (first, len(names)))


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
    """An `enum`: its scalar members as keys hashed once per check (it was
    scanned, and its repr built, per element: a list of a 1000-code Literal
    took minutes), its arrays and objects compared one by one, so the work
    is bounded by the enum, not by the value."""
    __slots__ = ("keys", "boxes")

    def __init__(self, members):
        self.keys = {_key(m) for m in members if not isinstance(m, (list, dict))}
        self.boxes = [m for m in members if isinstance(m, (list, dict))]

    def has(self, v, depth) -> bool:
        if isinstance(v, (list, dict)):
            return any(_same(v, m, depth) for m in self.boxes)
        return _key(v) in self.keys


class _Checking(_Budget):
    """One top-level `_check`: its budget, its memo of verdicts, and the
    enums and `$ref`s it has looked up.

    Each subschema runs its own cheap keywords first (type, const, enum,
    bounds, lengths, required, the closed-object name check), then the
    subschemas applied to the same value ($ref, anyOf, oneOf, allOf), then
    an object's properties whose values are scalars, and last those whose
    values are arrays or objects. Which part fails first may change what is
    reported, never the verdict. So an anyOf branch whose discriminator
    (a `kind` literal) does not match fails before it descends.

    The memo: anyOf/oneOf try every alternative, and alternatives that
    share a sub-model check the same part of the value against the same
    `$ref` target again. The verdict for (a container value, a `$ref`
    target) is kept when reaching it took at least MEMO_MIN visits; a
    cheaper one is recomputed. The value is not changed while it is
    checked, so `id()` pairs are stable keys. A verdict does not depend on
    the path or the depth: a failure is relative to the part of the value
    it was found in, and passing a depth limit ends the whole check
    (`_TooDeep`), as the work budget does."""

    def __init__(self, root, value, patterns=True, inline=False, limit=None):
        super().__init__(root, value, inline, limit)
        self.patterns = patterns is not False
        self.memo: dict = {}
        self.room = MEMO_CAP
        self.refs: dict = {}
        self.enums: dict = {}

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
        fail = self.own(v, s, depth)
        if fail is not None:
            return fail
        if "$ref" in s:
            fail = self.ref(v, s["$ref"], depth, run)
            if fail is not None:
                return fail
            # (Keywords beside `$ref` apply too, as in JSON Schema 2020-12.)
        if "anyOf" in s:
            for sub in s["anyOf"]:
                if self.c(v, sub, depth, run + 1) is None:
                    break
            else:
                return _ANY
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
        if isinstance(v, list):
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
            if s.get("uniqueItems") and len(v) > 1:
                # After the items: an item nested too deeply is found there.
                # JSON equality, hashed: [1, 1.0] and [[1], [1.0]] repeat an
                # item (compared as json.dumps text, they passed).
                seen = set()
                for x in v:
                    k = _key(x, depth + 1)
                    if k in seen:
                        return _Fail("unique")
                    seen.add(k)
        elif isinstance(v, dict):
            props = s.get("properties", {})
            extra = s.get("additionalProperties")
            if "patternProperties" in s:
                extra = None             # (see `own`)
            if props or extra is not None:
                for boxes in (False, True):      # scalar values first
                    for k, x in v.items():
                        if isinstance(x, (list, dict)) is not boxes:
                            continue
                        sub = props[k] if k in props else extra
                        if sub is None:
                            continue
                        fail = self.c(x, sub, depth + 1, 0)
                        if fail is not None:
                            return fail.under((k,))
        return None

    def ref(self, v, ref, depth, run):
        target = self.refs.get(ref, _MISSING) if isinstance(ref, str) else _MISSING
        if target is _MISSING:
            target = _resolve(self.root, ref)
            if target is _MISSING:
                return _Fail("ref", ref)
            self.refs[ref] = target
        if not isinstance(v, (list, dict)) or not isinstance(target, dict):
            return self.c(v, target, depth, run + 1)
        key = (id(v), id(target))
        fail = self.memo.get(key, _MISSING)
        if fail is _MISSING:
            before = self.visits
            fail = self.c(v, target, depth, run + 1)
            if self.visits - before >= MEMO_MIN and self.room > 0:
                self.memo[key] = fail
                self.room -= 1 if fail is None else 1 + fail.n
        return fail

    def own(self, v, s, depth):
        """The keywords of `s` that read `v` alone, none of its parts."""
        t = s.get("type")
        if t is not None:
            ts = [t] if isinstance(t, str) else t
            if not isinstance(ts, list) or not ts \
                    or any(not isinstance(x, str) or x not in _CHECKS for x in ts):
                return _Fail("typename", t)
            if not any(_CHECKS[x](v) for x in ts):
                return _Fail("type", " or ".join(ts))
        if "const" in s and not _same(v, s["const"], depth):
            return _Fail("const", s["const"])
        if "enum" in s:
            members = self.enums.get(id(s))
            if members is None:
                members = self.enums[id(s)] = _Enum(s["enum"])
            if not members.has(v, depth):
                return _Fail("enum", s["enum"])
        if isinstance(v, str):
            if "minLength" in s and len(v) < s["minLength"]:
                return _Fail("minLength", s["minLength"])
            if "maxLength" in s and len(v) > s["maxLength"]:
                return _Fail("maxLength", s["maxLength"])
            if "pattern" in s and self.patterns:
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
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            for key in _NUMBER_KEYS:
                if key in s:
                    bound = s[key]
                    if not (v >= bound if key == "minimum" else v <= bound
                            if key == "maximum" else v > bound
                            if key == "exclusiveMinimum" else v < bound):
                        return _Fail(key, bound)
            mult = s.get("multipleOf")
            if mult and not _multiple(v, mult):
                return _Fail("multipleOf", mult)
        # Array and object keywords apply to any array or object, whether or
        # not this (sub)schema names the type itself: beside `anyOf`, say.
        elif isinstance(v, list):
            if "minItems" in s and len(v) < s["minItems"]:
                return _Fail("minItems", s["minItems"])
            if "maxItems" in s and len(v) > s["maxItems"]:
                return _Fail("maxItems", s["maxItems"])
        elif isinstance(v, dict):
            for k in s.get("required", ()):
                if k not in v:
                    return _Fail("missing", k)
            # With patternProperties (not enforced here) which properties
            # are "additional" is not known: they are left to the handler.
            if s.get("additionalProperties") is False and "patternProperties" not in s:
                props = s.get("properties", {})
                unknown = [k for k in v if k not in props]
                if unknown:
                    return _extra(unknown)
        return None


def _check(value, schema, path="", *, patterns=True, stats=None, inline=False) -> str | None:
    """Validate `value` against JSON Schema: the subset `_schema` emits plus the
    value constraints pydantic emits. Unknown constructs fail closed.

    Returns a human-readable problem, or None when the value conforms. Never
    raises, but with `inline` (a check on the event loop, INLINE_WORK) it
    raises `_Overflow` when it goes over that, for the caller to run it again
    off the loop. A value the checker cannot finish (over its work budget,
    nested past MAX_DEPTH, or an unexpected failure) is refused.
    `patterns=False` publishes `pattern` but does not enforce it (an
    `input_schema=`, whose handler validates). `stats`, a dict, receives the
    number of node visits as "visits" and of verdicts kept as "memo".
    """
    run = _Checking(schema, value, patterns, inline)
    try:
        problem = run.check(value, schema, path, 0)
    except _Overflow:
        raise
    except _TooComplex:
        problem = f"{path or 'value'} is too complex to check"
    except _TooDeep:
        problem = f"{path or 'value'} is nested too deeply"
    except Exception as e:       # RecursionError included: fail closed, never a 500
        # One line, never a traceback: whatever a client's value can set off
        # here, it must not be able to fill the log (a value nested 600 deep
        # wrote 174 KB of traceback per request).
        log.warning("schema check failed, value refused: %s",
                    _clip(f"{type(e).__name__}: {e}", 200))
        problem = f"{path or 'value'} could not be checked against its schema"
    finally:
        if stats is not None:
            stats["visits"], stats["memo"] = run.visits, len(run.memo)
    return problem if problem is None else _clip(problem, _MESSAGE_CHARS)
