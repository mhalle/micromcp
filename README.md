# micromcp

A minimum-viable MCP server for the stateless `2026-07-28` protocol revision.
Pure standard library — no runtime dependencies, no framework. Apache-2.0.

```
pip install micromcp            # Python 3.11+  (first release pending; until then:
pip install "micromcp[django]"  #  pip install git+https://github.com/mhalle/micromcp)
```

Prefer a single file you can vendor? `python tools/bundle.py` regenerates
`build/micromcp.py` from the package; CI regenerates it and runs every suite
against it.

One core, two transports:

- `Server` — a WSGI app (Django, Flask, gunicorn, waitress, wsgiref)
- `ASGIServer` — a native ASGI app (Starlette, FastAPI, Litestar, uvicorn)

Handlers may be `def` or `async def` on either. Sync handlers run on a thread
pool, so a slow one neither serializes requests nor blocks the event loop.

## Quick start

```python
from micromcp import MCP, ASGIServer

mcp = MCP("newton-civic", "1.0.0")

@mcp.tool
def crash_count(street: str, since: int = 2020) -> dict:
    """Count crashes on a street since a given year."""
    return {"street": street, "count": 11}

app = ASGIServer(mcp)          # uvicorn micromcp_app:app
```

Type hints become JSON Schema, docstrings become tool descriptions, and a
returned `dict` becomes both `content` text and `structuredContent`.

## Tools

```python
@mcp.tool(title="Crash count by street", read_only=True, idempotent=True)
def crash_count(street: str, since: int = 2020) -> CrashCount: ...

@mcp.tool(name="severity-breakdown")     # override the wire name
def _internal(street: str | None = None) -> dict: ...

@mcp.tool(guards=[lambda principal: principal is not None])
def protected(x: int) -> dict: ...
```

`read_only` / `destructive` / `idempotent` become the standard annotation hints
clients use to decide what to auto-approve. `outputSchema` is inferred from a
`TypedDict` or dataclass return annotation, or passed explicitly via
`output_schema=`. `input_schema=` does the same for the input: the tool's
`inputSchema` is the object schema you give instead of one derived from the
signature, and the arguments reach the handler by name as the JSON the client
sent, checked against it but not converted. It is for handlers generated from
another description, such as an OpenAPI operation. A handler without
`**kwargs` takes exactly its parameters, so the schema must list only those
and every one that has no default (a `TypeError` otherwise), and a call is
refused if it names anything the schema does not list, even when the schema
leaves `additionalProperties` open. The names listed are those of the
root's `properties` and `required`, and of what it composes at that level:
`allOf`, `anyOf`, `oneOf`, `then`/`else`, `dependentSchemas`,
`dependentRequired` and draft-07 `dependencies` (through `$ref`s); a
parameter a `patternProperties` pattern matches is listed too. A name under
`if` or `not` is a test, not a declaration, and a property whose schema is
`false` is not listed.

The given schema is published as you wrote it and deep-copied when the tool
is registered; its `$ref`s are resolved from its root (`"#"`, or `"#/"` and a
JSON pointer: `#/$defs/X`, `#/definitions/X`). Its root must say
`"type": "object"`, as MCP requires; beside a root `$ref` to an object schema
too, which pydantic publishes for a recursive model without the type:
`{**Model.model_json_schema(), "type": "object"}`. This server enforces `type` (a
name or a list), `enum`, `const`, `$ref`, `anyOf`, `oneOf`, `allOf`,
`properties`, `required`, `additionalProperties`, `items`, `prefixItems`,
`minItems`, `maxItems`, `uniqueItems`, `minimum`, `maximum`,
`exclusiveMinimum`, `exclusiveMaximum`, `multipleOf`, `minLength`,
`maxLength`, boolean subschemas, and the `date-time`, `date`, and `time`
formats as Python's `fromisoformat` reads them: looser than RFC 3339 in
some ways (`2020-01-01` is a valid `date-time`, and so are a space or no
separators, week dates, and no offset) and stricter in others (a lowercase
`z` and a leap second, `23:59:60`, are refused). OpenAPI 3.0's `nullable` is
not JSON Schema and is ignored: write `"type": ["string", "null"]`.
Everything else is published and left to the handler, which is the
validator: `pattern` (often written for another regex dialect), other
`format`s, `not`, `if`/`then`/`else`, `dependentRequired`,
`dependentSchemas`, `propertyNames`, `patternProperties` (whose presence
also means the properties it does not name are not checked against a
`false` `additionalProperties`), `minProperties`, `maxProperties`,
`contains`, and the `unevaluated*` keywords. A property named as a
parameter the handler gets from `functools.partial` or by injection is a
`TypeError` at registration. A schema the
checker could not apply (a `$ref` that does not resolve, an unknown type, a
keyword with a value of the wrong kind, a subschema that refers to itself with
no value in between, or a run of more than 64 `$ref`/`anyOf`/`oneOf`/`allOf`
with no value in between) is a `TypeError` at registration.

Every other schema's `pattern`s are enforced: a schema derived from the
signature (pydantic models' fields included, with or without `runner=`), a
derived output schema, and `output_schema=`. They are Python regular
expressions, compiled when the tool is registered and applied with
`re.search`; they are not ECMAScript's, and not pydantic's (which uses Rust's
`regex`). So `^[a-z]+$` also matches `"abc\n"` (write `\Z` for the very end),
`\d` and `\w` match non-ASCII digits and letters unless the pattern starts
with `(?a)`, and a pattern Python cannot compile (`\p{L}`, which pydantic
accepts) is a `TypeError` at registration (`ValueError` for
`output_schema=`) naming where it is: write it in the syntax both accept, or
validate that value in the handler. Python's engine backtracks: a pattern
such as `^(a|aa)+$` takes time exponential in the length of a string that
almost matches it, even where pydantic would run the same pattern in linear
time. The patterns your types carry are yours to keep free of that.

Checking does each subschema's cheap keywords first (`type`, `const`,
`enum`, bounds, lengths, `required`, the closed-object name check), then the
subschemas for the same value, then an object's scalar properties before its
arrays and objects, so a union branch whose `kind` literal does not match
fails before it descends. Which failure is reported can depend on that
order; the verdict never does. A verdict for an array or object against a
`$ref` target is kept for the rest of the check when it took at least 32
visits to reach (one cheaper is recomputed), up to 100,000 kept per check.
That keeps unions over shared or recursive models from multiplying the work
until the 100,000 are kept; past that they multiply again. It is no promise
of linear time: the work is bounded by a budget,
1,000,000 visits plus the arguments' size times the schema's, and a value
over it is refused as too complex to check, as is one nested more than 64
levels deep where the schema describes it. Where it does not (a `list`,
`dict` or `Any` parameter), the value is passed on as parsed, bounded only
by `max_body`: a handler that accepts anything checks what it needs. A check
on the event loop (a body under `offload_bytes`) gets 50,000 visits; over that it is abandoned and run again from the start on
the worker pool, with the full budget and the pool's `503` when it is full.
Converting the arguments runs on the pool whenever the check did, and also
when it may check a `Union` member's schema to choose it, so it never runs
twice; an output check over the inline budget waits for a worker thread,
since the handler has already run. The budget counts visits only: a
`pattern` match (one `re.search` over the whole string), the comparisons of
`enum`, `const` and `uniqueItems`, and pydantic's own validation count as
one visit or none. That work holds Python's interpreter lock on a worker
thread too, so it stalls the event loop for as long as it takes wherever it
runs: give a pattern-checked string a `maxLength`.
`multipleOf` is exact for an integer multiple (`1e20` is not a multiple of
3) and, as jsonschema decides it, by the quotient for a float one (`0.5` is
a multiple of `0.1`). `uniqueItems`, `const` and `enum` use JSON equality:
`[1, 1.0]` repeats an item, and `false` is not `0` anywhere in a value.

A tool whose guard denies the caller is left out of `tools/list` and answers a
call exactly as a missing tool does (see Auth below). A handler that raises
returns `isError: true` in-band rather than an HTTP error, which is what lets a
model reason about it.

Arguments are validated against the generated `inputSchema` before the handler
runs: a wrong type, a missing key, or an unexpected one is answered with an
`isError` result naming the problem (`Invalid arguments for tool add: a must be
integer`), so the model can read it and retry, as 2026-07-28 specifies; the
handler is not called. The schema closes `additionalProperties`, nested objects
included. A call that is itself malformed, such as `arguments` that is not an
object, is still `-32602`, and so is any call to a tool the caller may not use,
whatever its arguments. Validated JSON is then
converted to what the signature declares — `date`, `Enum`, `set`, `tuple`,
`Path`, dataclass, TypedDict, pydantic model — so the handler receives those
objects rather than strings and lists, except where this says otherwise: a
tool with `input_schema=` or `runner=` gets the JSON values, and so does a
type this library does not model. A `Union` takes the first member the
value matches (a member pydantic refuses passes it to the next), under the
check's budget; a value no member takes is refused. A dataclass's `InitVar`
fields are arguments too. A `set` argument in which more than 32 members
share one Python hash is refused (Python's hash of an int is predictable,
and such a set costs quadratic time to build); a set, frozenset or dict
inside a pydantic model is built by pydantic, which this cap does not
cover, and costs quadratic time there under such a flood. Types
this library does not model (`uuid.UUID`, `Decimal`, `typing.Sequence`,
generic dataclasses, pydantic's `HttpUrl` and other non-model classes)
publish an open schema `{}`, and the handler receives the JSON value as it
came. Dict key types are not constrained or converted:
`dict[Literal["a"], int]` accepts any key, and `int` and `Enum` keys arrive
as `str`. A `float` parameter may receive an `int`. When a tool declares an
`outputSchema`, its `structuredContent` is checked against it and a
mismatch is an in-band `isError` (naming up to five of the result's own
unexpected keys); an `isError` result the handler returns is not held to
it. Dataclass and pydantic return values are converted to dicts first.
Defaults that are not JSON (dates, enums, paths) are rendered as strings.
`Literal`, `Enum`, `tuple[int, str]`, `set[str]`, `dict[str, int]`, `NewType`,
dates, paths, and pydantic models all map to the right schema, and the
validator enforces what those schemas say — including the `minimum`,
`const`, `format`, `pattern`, and `$ref` constraints pydantic emits, with
nested `$defs` namespaced per parameter so two models' inner classes cannot
collide. A TypedDict or dataclass that contains itself, or is used in more
than one place, is published once in `$defs` and referred to by `$ref`. A
conversion error is answered with a constant `isError` text (`Invalid
arguments for tool <name>`); the validator's text stays in the server log.
A Google- or NumPy-style `Args:` section in the docstring becomes
per-parameter `description`s and is removed from the tool description the
model reads.

Constraints in an `Annotated[]` from pydantic or annotated-types are
applied wherever this library derives the schema itself: on a parameter, a
dataclass or TypedDict field, and through `Optional`, `Union`, `list`,
`tuple`, `dict`, `NewType` and `type` aliases. `PositiveInt`,
`NonNegativeInt`, `conint()`, `confloat()`, `constr()`, `conlist()`,
`Field(ge=..., pattern=..., min_length=...)`, `Gt`/`Ge`/`Lt`/`Le`,
`Interval`, `MultipleOf`, `MinLen`/`MaxLen`/`Len` and `StringConstraints`
(and subclasses of these, and an annotated-types `GroupedMetadata`, by what
it yields) are published as `minimum`, `exclusiveMinimum`, `multipleOf`,
`minLength`, `minItems`, `pattern` and so on, and enforced by the check. A
length on `bytes` is a `TypeError` at registration: the JSON string is
checked in characters, and the handler gets its UTF-8 bytes. `Strict...`
types are accepted and change nothing (JSON types are checked as JSON
Schema checks them: a `float` parameter accepts an `int`, and an `int`
parameter, `StrictInt` too, accepts `5.0` and gets `5`), and so is
`FiniteFloat` (JSON has no infinity or NaN). A `Field()`'s `description`
and `title` and a `Doc()` are published; its `default`, `alias`,
`examples`, `json_schema_extra` and `discriminator` are accepted and
ignored. Metadata that would change validation in a way JSON Schema cannot
say (`AfterValidator` and the other validators, `Predicate`, `Timezone`,
`UUID4`'s version, `FilePath` and the path types, `Json[...]`,
`Base64Str`, `WithJsonSchema`, `PlainSerializer`, `strip_whitespace`, a
`max_digits`, a length on a dict, and any other metadata whose class is or
derives from one of those packages' that this library does not know) is a
`TypeError` at registration naming
the parameter (and field) and the `Annotated[]` form: move that parameter
into a pydantic model, whose own validation then runs it. Inside a pydantic
model, pydantic's own rules apply when the argument is converted, after the
check of its published schema. Prompt and resource-template arguments are
strings coerced by type (through `Annotated[]`); constraints on them are not
applied.

Registration is strict where silence would hurt: a duplicate name raises
unless you pass `replace=True`, a name outside `[A-Za-z0-9_-]{1,64}` (the
grammar LLM tool-calling APIs enforce) raises, positional-only parameters
raise, and `*args`/`**kwargs` are left out of the schema. A pydantic
`Field()` as a default raises `TypeError` (write `Annotated[int, Field(...)]`
with a plain default). A keyword bound with `functools.partial` (on the
handler itself, a partial of a partial, or behind `functools.wraps`), and
`self` or an injected parameter, can never be passed by the client, even
when `**kwargs` or an `input_schema=` leaves the schema open: such a call is
answered "unexpected", a prompt does not list it, and a resource template
variable of that name is a `TypeError` at registration. A callable object
that forwards `**kwargs` to a partial it holds is not covered: its bound
keyword is not refused, and when its `__call__` is wrapped with
`functools.wraps(partial)` (or the object is itself wrapped in a partial),
the partial's signature less its first parameter is published, the bound
keyword with its value as the default, and the tool cannot be called.

### Images and other content

A tool that returns anything other than JSON-able data builds its content
blocks with `result()` and the helpers named after the spec's block types:

```python
from micromcp import result, image_content, text_content, resource_link

@mcp.tool
def crash_map(street: str) -> dict:
    """Map of crashes on a street."""
    png = render_map(street)
    return result([
        image_content(png, "image/png", annotations={"audience": ["user"]}),
        text_content(f"{street}: 11 crashes, mostly at the Elm St intersection",
                     annotations={"audience": ["assistant"]}),
        resource_link(f"crash://street/{street}", f"{street} crashes", mime_type="text/csv"),
    ])
```

`image_content` and `audio_content` take raw bytes and base64-encode them;
the MIME type must be `image/*` or `audio/*`. `resource_link` points at a
resource instead of inlining it, and `embedded_resource` inlines one. A tool
that returns bare `bytes` is an in-band `isError` naming these helpers, since
the MIME type cannot be guessed. Every helper takes `annotations`, the spec's
hints for the client: `audience` (`["user"]`, `["assistant"]`, or both),
`priority` (0 to 1), and `lastModified` (RFC 3339 with an offset, such as
`2026-01-12T15:00:58Z`, or a timezone-aware `datetime`). Hosts
may ignore them. Unknown keys are refused, and hand-written blocks passed to
`result()` get the same checks. The helpers also work inside prompt messages:
`{"role": "user", "content": image_content(png, "image/png")}`.

## Resources and prompts

```python
@mcp.resource("schema://crash", mime_type="application/json")
def crash_schema() -> str: ...

@mcp.resource("crash://{crash_id}")      # template; crash_id coerced to int
def one_crash(crash_id: int) -> str: ...

@mcp.prompt
def review(street: str, year: int = 2025) -> list:
    return [{"role": "user", "content": {"type": "text", "text": "..."}}]
```

Exact URIs win over templates; among templates the longest literal prefix
wins. An entry the caller's guards hide is skipped, so the next match serves
the URI exactly as if the hidden one were not registered. Templates are reported via `resources/templates/list`. Placeholders must
be plain identifiers — RFC 6570 operators (`{?q}`, `{+path}`) and duplicate
names are rejected at registration — and matching is linear in the URI length.
`int` and `bool` parameters are coerced strictly (`+12`, ` 12 `, `banana` are
`-32602`, not silently `12` or `False`). A handler returning `bytes` is
delivered as a base64 `blob`. `annotations=` on `@mcp.resource` (audience,
priority, lastModified) is published in `resources/list` and
`resources/templates/list`.

Prompt arguments arrive as strings and are coerced to the handler's `int`,
`float`, or `bool` hints; `Principal` and `Context` parameters are injected
exactly as for tools, and docstring `Args:` become argument descriptions.

## Server instructions

```python
mcp = MCP("newton-civic", "1.0.0",
          instructions="Look up a street with find_street before asking for its crashes.")
```

Guidance for the model on using the server as a whole; clients may put it in
a system prompt. It goes out in the `server/discover` result, and in the
`initialize` result for 2025-era clients under `legacy="stateless"`. Keep it to
what tool descriptions can't say on their own, such as how the tools fit
together. It is one string for every caller: discover is answered before any
tool is called and may be cached by the client.

## Server identity and Server Cards

```python
mcp = MCP("newton-civic", "1.0.0",
          title="Newton civic data",
          description="Crash and permit data for Newton, MA",
          website_url="https://example.com/newton",
          icons=[{"src": "https://example.com/newton.png", "mimeType": "image/png",
                  "sizes": ["48x48"]}])

@mcp.tool(icons=[{"src": "https://example.com/crash.svg", "mimeType": "image/svg+xml",
                  "sizes": ["any"]}])
def crash_count(street: str) -> dict: ...
```

These are how hosts present a server to people: a display name, one sentence on
what it is for, a link, and icons. They go out in `serverInfo` beside `name` and
`version` (in every result's `_meta`, and in `initialize` under
`legacy="stateless"`), and are left out when unset. An icon's `src` is an
http(s) URL without user info or a base64 image `data:` URI
(`data:image/png;base64,...`); `mimeType` (an `image/*` type), `sizes` (`"48x48"`, `"any"`),
and `theme` (`"light"` or `"dark"`) are optional. `icons=` also works on
`@mcp.tool`, `@mcp.resource` (templates included), and `@mcp.prompt`. All of it
is checked when the server or entry is defined: a misspelled key, a size like
`"48"`, or a `javascript:` URL raises there instead of being ignored by a host.

A **Server Card** (the `io.modelcontextprotocol/server-card` extension, Beta)
is a public JSON document that tells a client where and how to connect before
it connects, so a registry or an IDE can index and configure the server:

```python
app = ASGIServer(mcp, path="/mcp",
                 server_card={"url": "https://mcp.example.com/mcp",       # this endpoint, public
                              "name": "com.example/newton-civic",         # reverse-DNS namespace/name
                              "repository": {"url": "https://github.com/example/newton",
                                             "source": "github"}})        # optional
```

The card is served at `<url>/server-card` (here `/mcp/server-card`) as
`application/mcp-server-card+json`. Everything but `url`, `name`, and
`repository` comes from the registry, so the card cannot disagree with what
the server says once connected: version, title, description, website and
icons from `MCP(...)`, and `supportedProtocolVersions` from what the server
serves (both eras under `legacy="stateless"`). `MCP(description=...)` is
required, at most 100 characters, and the version must be one version, not a
range. The card is answered before authentication and guards, since it holds
public metadata only; the `allowed_hosts` check still applies. It is readable
from any origin (`Access-Control-Allow-Origin: *`), cached for an hour, and
carries an `ETag`, so a client revalidating with `If-None-Match` gets an empty
`304`. As with `resource_metadata=`, `url` is the operator's configuration,
never derived from `Host` or a proxy header; a `url` whose path differs from
`path=` is logged as a warning, since the card is served under the `url`'s path.
Primitives (tools, resources, prompts) are deliberately not in a card: clients
still list them after connecting. Domain-wide discovery, an AI Catalog at
`/.well-known/ai-catalog.json` that links to cards, belongs to the site rather
than to one MCP server, and is not served here.

## Skills

```python
mcp.skill(Path("skills/pdf-processing"))              # -> "skill://pdf-processing/SKILL.md"
mcp.skill({"SKILL.md": SKILL_TEXT, "examples/email.md": EMAIL},
          prefix="acme/billing", guards=[is_staff])     # -> "skill://acme/billing/refunds/SKILL.md"
```

An [Agent Skill](https://agentskills.io/specification) is a directory of
workflow instructions for the model, a `SKILL.md` plus any references,
scripts, or assets. `mcp.skill()` serves one under the Skills over MCP
extension (`io.modelcontextprotocol/skills`, Beta): registering one declares
the extension in `capabilities.extensions` (with `directoryRead`), and the
server answers `skills/list` and `skills/get` with each skill's verbatim
frontmatter and a complete manifest of its files (a SHA-256 digest and size
for each), `resources/read` for the files themselves, and
`resources/directory/read` for any directory level under `skill://`. Hosts
use the manifest to verify what they read and to tie a user's approval to the
exact content, so files are read once, at registration: every request serves
those bytes, and a skill changed on disk needs `replace=True` or a restart.
Dot-files and `__pycache__` are left out; a symlink leading out of the
directory, or to one of those, is refused, and so are two files whose names
differ only in case. The 512-file and 16 MiB limits are checked as files are
read, so an oversized file is refused without being read whole.

Registration checks what a host will check. The frontmatter needs a `name`
(lowercase letters, digits, and single hyphens, matching the directory) and a
`description`; `metadata` values must be strings; file names are limited to
letters, digits, `.`, `_`, `~`, and `-`, so each URI is its own spelling; a
skill holds at most 512 files and 16 MiB. Because hosts compare the
frontmatter against their own YAML parser's reading of `SKILL.md`, it is read
by a strict subset — `key: value` lines, a one-level `metadata` map, quoted
strings, and `|`/`>` blocks — that refuses everything else and every plain
value YAML parsers disagree on (`yes`, `on`, `012`, `1e3`, `1_000`, `2024-01-01`):
quote those. Keys must be strings to YAML too (`true:` and `1:` are refused), and
so is any character a YAML parser reads as a line break or does not allow (a
lone CR, NEL, U+2028, control characters), since a host parsing the same bytes
would see different lines. The frontmatter is capped at 64 KiB. `guards=` hide a skill and its files the way they hide resources. Its
`SKILL.md` appears in `resources/list` with the frontmatter's name and
description; the other files are readable but not listed. `prefix=` groups
skills under a path (`acme/billing`); a skill nested inside another may be
registered as well, provided its files are byte-identical.

**Other extensions.** `MCP(..., extensions={...})` declares extensions this
server supports, published as `capabilities.extensions` in `server/discover`
and, under `legacy="stateless"`, in `initialize`:

```python
mcp = MCP("newton-civic", "1.0.0", extensions={"io.modelcontextprotocol/ui": {}})
```

MCP Apps widgets do not declare `io.modelcontextprotocol/ui` automatically:
the MCP Apps specification makes the server's declaration optional, and the
widget verification in Claude above ran without it. Pass it as above if you
want it advertised.

## UI apps (MCP Apps)

A widget is a static HTML page the host renders in a sandboxed iframe next to
the conversation. The core provides the protocol pieces below;
`micromcp.apps`, an experimental subpackage ([docs/apps.md](docs/apps.md)),
builds on them with `Widget`, HTML fragments, hypermedia over tool calls (htmx,
fixi, Django views), model context, links the host opens, display modes,
WebSocket-style channels to open widgets, and a development host.
`import micromcp` does not load it, and it is not part of the single-file
bundle.

A widget is a resource and a pointer to it:

```python
@mcp.resource("ui://crash-widget",         # mime defaults to text/html;profile=mcp-app
              meta={"ui": {"prefersBorder": True}})
def crash_widget() -> str:
    return HTML                            # static: no guards, no templates, no user data

@mcp.tool(meta={"ui": {"resourceUri": "ui://crash-widget"}})   # published as the tool's _meta
def show_crashes(street: str) -> dict:
    by_year = lookup(street)
    if by_year is None:
        return result([text_content(f"no data for {street}")], is_error=True)
    return result([text_content(f"Crashes on {street}")],
                  structured={"street": street, "by_year": by_year})
```

`meta=` on a tool, resource, template, or prompt is validated at registration
(a dict, JSON-serializable, valid `_meta` keys, no reserved
`io.modelcontextprotocol/` prefix) and published as its `_meta`; a resource's
meta also rides on its read contents. `result(content, structured=,
is_error=, meta=)` is the explicit way to return a finished tool result; its
blocks are checked against the five content-block types before they leave
(as strictly as the helpers build them), and its `_meta` is merged under the
server's identity stamp. A result sets `content`, `structuredContent`,
`isError`, and `_meta` only; the protocol fields (`resultType`, `ttlMs`,
`cacheScope`) are the server's. A malformed one becomes an in-band `isError`. A plain dict is
always data and is wrapped as JSON text, so client-derived data can never be
mistaken for a result. `embedded_resource(uri, text=|blob=)` builds the block
that legacy MCP-UI hosts render from the result itself; MCP Apps hosts instead
load the widget from the `ui://` resource the tool's `_meta` names. A declared
`outputSchema` still requires `structured`.

Widgets must be static. Hosts fetch a `ui://` resource under their own
identity, with none of the end user's credentials, and cache it per
connector: a guarded widget is simply never rendered, and a templated one
would interpolate URI text into HTML the host runs. Registration warns about
both. Every piece of per-user data belongs in the guarded tool's result, which
the host delivers to the widget as `ui/notifications/tool-result`. Inside a
tool, `ctx.client_capabilities` exposes what the client declared, so a handler
can check for `extensions["io.modelcontextprotocol/ui"]` and return a
text-only result to hosts without UI. A tool's `_meta.ui.visibility` is
passed through for the host to honor; `guards=` remains the only server-side
enforcement.

Verified 2026-09-14 in the Claude desktop chat via a custom connector
(`examples/mcp_app_modal.py`, deployed on Modal), twice: first with an early
widget, then with the current one, which completes the 2026-01-26 handshake,
answers `ping` and `ui/resource-teardown`, renders only host-delivered
results, and reports its size from a `ResizeObserver`. On a fresh connector
the host prefetches the `ui://` widget before its first `tools/call`, calls
the tool, delivers the result to the iframe as `ui/notifications/tool-result`,
and renders it. Two host behaviors worth knowing: the connector validator negotiates by
sending `initialize`, taking the `-32022` refusal, and retrying with
`server/discover`; and the host caches a connector's widget after its first
fetch, so a changed widget needs a new connector identity to be picked up.
The reference servers still emit the deprecated flat `ui/resourceUri` key
alongside `ui.resourceUri`; the example does the same until hosts drop it.

A tool meant for widgets rather than the model says so:

```python
@mcp.tool(visibility="app")        # hidden from the model by the host, callable by widgets
def crash_rows(street: str) -> dict: ...
```

`visibility=` (`"model"`, `"app"`, or both, the spec's default) is published as
`_meta.ui.visibility` and merged with any `ui` object in `meta=`. An app-only
tool is still an ordinary tool to any other client, so guard it.

## Injected parameters

Two annotations are filled server-side and excluded from the input schema, so
the model never sees them and cannot supply them:

```python
from micromcp import Principal, Context

@mcp.tool
def whoami(who: Principal) -> dict:
    return {"sub": who["sub"] if who else None}

@mcp.tool
async def segment(volume: str, ctx: Context) -> dict:
    for i, step in enumerate(steps, 1):
        await ctx.report_progress(i, len(steps), message=step.name)
    await ctx.info("done")
    return {"labels": 117}
```

`Principal` receives whatever the `authenticate(headers)` callback returned.
Both annotations work on tools, resources, and prompts, on plain functions,
bound methods, callable instances, and `functools.partial`s, and through
`Optional`, `Union`, `Annotated`, and PEP 695 `type` aliases. Detection
survives an otherwise-unresolvable signature (PEP 563 / 649) as long as
`micromcp.Principal` itself is importable at runtime; an annotation that merely
reads `Principal` but does not resolve to this class — your own ACL type under
a `TYPE_CHECKING` import, say — or a subclass of it, is refused at registration
rather than guessed at, because guessing either way is an auth bug.

Declaring `ctx: Context` is what makes a tool **stream**: on `ASGIServer` the
call is answered with a request-scoped SSE stream carrying
`notifications/progress` and `notifications/message` frames, then the final
JSON-RPC response. Client hang-up cancels the handler task.

Behaviors worth knowing:

- Streaming needs the client's `Accept` to admit `text/event-stream`; otherwise
  the call is answered with plain JSON and notifications are dropped.
  Validation, Origin, and authentication all run before the stream is
  committed, so a rejection keeps its real HTTP status. The response head
  also waits up to a second for the handler's first notification, so an
  `Error` a tool raises at its start, such as a `403` from a scope check,
  keeps its status and headers too; once the stream is open, errors travel
  in-band.
- The frame queue is bounded, so a chatty handler paces itself against the
  socket instead of growing memory, and always reaches a cancellation point.
  Cancellation is cooperative: an `async` handler that swallows
  `CancelledError` keeps running and is logged, and a `def` handler cannot be
  interrupted at all — its thread runs until it returns (logged), so long sync
  loops should poll `ctx.cancelled`. A `: keepalive` comment goes out after 15 s of
  silence so proxies keep a long-running call open. Notification payloads must be JSON-serializable; a bad
  one raises inside the handler rather than tearing the stream down.
- Progress requires the client to send a `progressToken`; without one the
  notifications are dropped (there is nothing to correlate them to) while the
  result is still delivered normally.
- Log messages require the client to name a level in
  `_meta["io.modelcontextprotocol/logLevel"]`, as the spec requires: without
  one, `ctx.info()` and the rest send nothing, and with one, only messages at
  or above it go out. An unknown level is `-32602` from the client and a
  `ValueError` from the handler. `ctx.log_level` is the level asked for, or
  `None`, so a handler can skip building a costly message. 2025-era requests
  under `legacy="stateless"` have no such field and get every message. The
  spec has deprecated logging (earliest removal 2027-07-28) in favor of the
  server's own logs or OpenTelemetry.
- Under WSGI, notifications are dropped entirely and the call returns ordinary
  JSON. WSGI has no portable client-disconnect signal, so it cannot honor the
  spec's cancellation rule; shipping a stream that keeps computing after the
  client is gone would be worse than not streaming.

## Asking the user

A handler can stop partway through and ask the person at the other end a
question (the 2026-07-28 revision's *elicitation*):

```python
import os
from micromcp import MCP, Context, Server

@mcp.tool(destructive=True)
async def cleanup(folder: str, ctx: Context) -> dict:
    stale = find_stale(folder)                       # no side effects before the ask
    answer = await ctx.ask(f"Delete {len(stale)} files in {folder}?",
                           {"confirm": bool, "keep_logs": bool})
    if not answer.accepted or not answer["confirm"]:
        return {"deleted": 0}
    return {"deleted": delete(stale, keep_logs=answer["keep_logs"])}

app = Server(mcp, secret=os.environ["MCP_ASK_SECRET"])   # 32+ bytes, the same on every worker
```

> **The replay rule.** In an ordinary call the server answers the first
> unanswered `ask` with `resultType: "input_required"`, and the client sends
> the *same request again* with the answers (Multi Round-Trip Requests). The
> handler then **runs again from the top**, and this time `ask` returns the
> answer. So everything before the last `ask` runs once per round: it must
> have **no side effects**, and it must ask the **same questions in the same
> order** given the same answers. Do the work after the questions, as above.

| On `Context` | |
| --- | --- |
| `await ctx.ask(message, fields, *, key=None)` | A form; returns an `Answer` |
| `await ctx.ask_url(message, url, *, key=None)` | URL mode: the user is sent to `url` (for what must not pass through the client: a credential, a payment); an `Answer` with no content |
| `await ctx.ask_all(*questions)` | Several questions in one round; their answers in order |
| `ctx.ask_sync`, `ctx.ask_url_sync`, `ctx.ask_all_sync` | The same, for a `def` handler |
| `ctx.can_ask`, `ctx.can_ask_url` | Whether such a question can reach this caller |

`ask_all` takes `question(message, fields, *, key=None)`,
`url_question(message, url, *, key=None)`, and
`input_request(method, params, *, key=None)`, a raw `sampling/createMessage`
or `roots/list` request (both deprecated by the specification; possible, not
recommended), whose answer is the client's raw response, a dict, once it has
the shape its result must have (a `role`, `model`, and `content`; a `roots`
list of entries with a `uri`); anything else is asked again.

An `Answer` has `.action` (`"accept"`, `"decline"`, or `"cancel"`),
`.accepted` / `.declined` / `.cancelled`, and `.content`: on accept in form
mode, the submitted fields, each converted to the type it was declared with
(a `date`, an `Enum` member), else `None`. `answer["name"]` reads a field
(`KeyError` when not accepted); `answer.get("name", default)` does not raise.

`fields` is a dict of field name to type (`{"confirm": bool, "note": str |
None}`), a `TypedDict` or dataclass, or a ready JSON Schema (`"type":
"object"` with `"properties"`). The specification allows only a flat form:
`str`, `int`, `float`, `bool`, `datetime.date`, `datetime.datetime`, a string
`Enum`, a `Literal` of strings, a `list` of those enums (multi-select), and
`X | None` (then the field is optional). Anything else, a nested object
included, raises `ValueError` from the ask. A response that is not usable
(an unknown action, content that does not fit the form) counts as no answer:
the question is asked again, never answered with an error. Never ask for a
password or a key in a form; send the user to a page of yours with
`ask_url` instead.

Each question has a key pairing it with its answer: by default its position
in the call plus a digest of what is asked (`q1-3fa9c2d1`), so a handler that
asks something different at the same position on a later round is asked
again. An explicit `key=` must match `[A-Za-z0-9_.-]{1,64}` and be unique in
the call. To ask again after checking an answer yourself (a loop until the
input is acceptable), use the default keys: each pass gets a new one.

**When a question cannot be asked.** `ctx.can_ask` is true when the request
is of the 2026-07-28 era, its client declared `elicitation` (`{}` or
`{"form": {}}`; URL mode needs `{"url": {}}`; `input_request` needs
`sampling` or `roots`), and the server can carry the question: in a task
always, in an ordinary call only with `secret=`. Asking a client that did not
declare the capability, or a 2025-era request, raises `CannotAsk`. Check
`can_ask` first, or catch it, to fall back. Uncaught in an ordinary
2026-07-28 call, it is answered as the specification requires of a request
that needs a capability its client did not declare: `-32021` (`400`) with
`data.requiredCapabilities` naming it, for tools, prompts, and resources
alike. Uncaught in a task or a 2025-era call, where that answer does not
exist, it is the handler's failure like any other. Asking in an ordinary call
on a server built without `secret=` is a configuration error: a logged `500`.
A tool with `runner=` takes no `Context`, so it cannot ask.

**In an ordinary call** (`tools/call`, `prompts/get`, `resources/read`) the
server keeps nothing between rounds: the answers gathered so far travel in
`requestState`, signed with HMAC-SHA256 (`TaskTokens`, salt `micromcp.ask`)
and bound to the method and its target (tool or prompt name, resource URI),
a digest of the arguments, and the caller's owner key (derived as for tasks:
`task_owner`, or the principal's `iss` and `sub`). It is signed, not
encrypted: the client can read the user's own earlier answers in it. A state
that is tampered with, expired (`ask_ttl`, 600 seconds), another tool's or
another caller's, or one sent with other arguments is refused with `-32602`
(`400`) and the one message "Invalid or expired requestState"; the reason
goes to the debug log only. `inputResponses` must be an object of objects
(`-32602` otherwise), and is accepted without a state. A `requestState` is
at most `max_body // 2` characters, so its retry always fits in a request:
answers too large to carry are refused with `-32602`. The `input_required`
result has exactly `resultType`, `inputRequests`, and `requestState` (and
the server `_meta`); it is never an `isError` result, `outputSchema` does not
apply to it, and on a streaming call it is the final frame.

The handler stops at an `ask` by an internal exception that derives from
`BaseException`, so an `except Exception:` around it does not swallow it;
`finally` blocks run as usual. `ask_sync` in an ordinary call never blocks:
it returns the answer or stops the handler.

```python
Server(mcp,
       secret=None,      # str or bytes of 32+ bytes, or a list (first signs, all verify)
       ask_ttl=600.0)    # seconds a requestState stays valid
```

Make the secret once and keep it:

```
$ python -m micromcp secret
GReLB35Mmqs9iQsZLwjaZTYrrjAS5yDmFUSXxCMYHNcqnfV03IVTvSDHKb6VVLFO
```

Put it in an environment variable or a secret manager, and give every worker
the same one (`micromcp.new_secret()` is the same generator, for code). There
is no generated default: a secret made at startup is a different one in each
process, and a retry that reached another worker would be refused. A server
that is a single process can pass `secret=new_secret()` itself; questions in
flight are then lost when it restarts. The same goes for
`CeleryTasks(secret=...)`.

**In a task** (see Tasks) the handler does not replay: it waits. The task
shows `input_required` with its `inputRequests` on `tasks/get`, the client
answers with `tasks/update`, and once every question of that `ask` is
answered the task is `working` again and the handler resumes. A partial
answer leaves the rest outstanding; an unusable one leaves its question
outstanding; answers to keys that are not outstanding, or to a task that is
not waiting here, are acknowledged and ignored. Keys are `q1`, `q2`, ...,
unique over the task's life (a question asked again gets a new key; an
explicit key may be used once per task). What may be asked is decided by the
capabilities of the `tools/call` that created the task, and no `secret=` is
needed: nothing leaves the process. `task_timeout` keeps running while a task
waits, and `tasks/cancel` works on it as on a working one. A `def` handler's
`ask_sync` blocks its pool thread until the answer, the cancel, or the
timeout, and then returns the thread (a cancelled or timed-out wait ends the
handler; its `finally` blocks run). An `async def` handler uses `await
ctx.ask`; its `ask_sync` is refused rather than block the event loop.

Not included: asking *before* a call becomes a task (a task tool called by a
declaring client asks through the task), questions from queue-runner tools,
elicitation for 2025-era clients, and `notifications/elicitation/complete`
for URL mode. Design: [docs/design/ask.md](docs/design/ask.md).

## Auth

```python
def authenticate(headers):                 # lowercase header mapping
    return verify(headers.get("authorization", ""))

app = ASGIServer(mcp, authenticate=authenticate,
                 allowed_origins={"https://app.example.com"},
                 allowed_hosts={"mcp.example.com"},     # DNS-rebinding guard
                 path="/mcp",                           # 404 elsewhere
                 max_body=1_000_000,                    # bytes; default 4 MiB
                 workers=64,                            # handler threads; default 32
                 timeout=120,                           # WSGI request cap, seconds
                 stream_budget=8_000_000,               # notification bytes per call
                 keepalive=15, cancel_grace=2,          # SSE tunables, seconds
                 queue_size=64, offload_bytes=65536)    # frames buffered; parse-off-loop size
```

A tool's result is serialized on the event loop, so a handler should bound
what it returns: a result of many megabytes holds every other request on
that loop while it is encoded. A request body that repeats a key in any
object is a parse error.

Responses are UTF-8 with characters sent as they are (`é`, not `\u00e9`). A
lone surrogate, half of a character that UTF-8 cannot carry, is refused both
ways: a request body with one (a `\uD83C` escape without its other half) is
a parse error, and a tool result with one is an `isError` result saying so.

`authenticate` may be `async def`; a sync one runs on a separate small pool,
so it may block on a token store without competing with handlers. Guards run
inline and must be cheap; a guard may be `async def` (or return any awaitable),
and its result is awaited before it is judged. Handler threads are daemons and the pool knows how
busy it is: when all `workers` are occupied a sync call is refused with `503`
rather than queued behind threads that may never return (a `def` handler
cannot be interrupted, so poll `ctx.cancelled` in long loops). Both pools
rebuild themselves after `fork()`. On WSGI a request that outlives `timeout`
fails with `500` instead of hanging a worker; `timeout=None` or `0` disables
the cap. `stream_budget` caps the notification bytes one streaming call may
emit — the backstop for servers such as daphne whose `send()` never blocks,
where the bounded queue alone cannot apply backpressure.

`thread_scope=` is for per-thread resources a framework manages per request,
such as database connections or a scoped session: a callable taking no
arguments that returns a context manager. Every callable the server runs on
its pools (sync handlers, the consuming of a sync generator, a sync
`authenticate`, task runner calls, blocking task-store calls) runs inside a
fresh one, entered and exited on that worker thread, also when the callable
raises. An exception from entering or exiting it is the callable's failure
(when entering fails, the callable does not run), and a scope cannot swallow
the callable's own exception. It runs on every offloaded call, so keep it
cheap:

```python
@contextlib.contextmanager
def fresh_connections():
    close_old_connections()          # Django's; Channels does the same
    try:
        yield
    finally:
        close_old_connections()

app = ASGIServer(mcp, thread_scope=fresh_connections)
```

`allowed_origins` also drives CORS: preflights from a listed Origin get `204`
with `Access-Control-Allow-*`, other Origins (including an empty one) get
`403`, and no Origin header means a non-browser client. `allowed_hosts` is off
when empty; a listed name matches with or without a numeric port
(`mcp.example.com:8443`), and nothing else after a colon counts as one.
`Content-Type` must be `application/json` when present.

Guards are predicates over the principal only — they cannot see call arguments,
so per-record authorization belongs inside the handler. They apply to tools,
resources, and prompts alike: a guarded tool, resource, or prompt the caller
may not use is indistinguishable from one that does not exist (`400` /
`-32602`: `Unknown tool: <name>`, `Unknown prompt: <name>`, or `Resource not
found` with the URI in `data`, as 2026-07-28 specifies; `404`/`-32601` is kept
for methods the server does not implement), and listings show only what the
caller may use. A guard that
raises denies; a guard that raises `Unauthorized` (or another `Error`) chooses
the answer when the entry is invoked, and hides it in listings.

**OAuth handoff.** Being an authorization server is out of scope, but the
handoff to one is not. Raise `Unauthorized` from `authenticate` (or from a
handler) and the answer is `401` with a `WWW-Authenticate: Bearer` challenge,
which is what makes an OAuth-capable client (Claude.ai, the Inspector, the
SDKs) start its flow. `Unauthorized.insufficient_scope("files:write")` is the
`403` form with `error="insufficient_scope"`: the token is fine but lacks a
scope, and the client may step up to it. Pass `resource_metadata=` to serve the RFC 9728
document at `/.well-known/oauth-protected-resource` (and at the
path-suffixed form when `path=` is set); the challenge then names that
document's URL by default, derived at construction from the document's own
`resource` (its origin plus the well-known path plus its path), never from
`Host` or a proxy header, and the document is served at exactly that path
(`server.well_known_path`), so the challenge always names something this
server answers. If an outer router mounts the server under a prefix, requests
for the well-known path never reach it: give the outer app a route for it, or
run the server at the root with `path=`. A challenge with no URL at all is logged once as a
warning: MCP clients cannot start OAuth from a bare `Bearer`. Guards may
raise `Unauthorized` too, and do so before any byte is committed; when
several guards on one entry raise `insufficient_scope`, the `403` names all
their scopes. A streaming tool may raise it at its start, before any
notification (the head waits up to a second for one); after that it cannot
change the status any more and the error travels in-band. A request refused for its protocol version (`-32022`) is answered
by `authenticate` first, so an SDK client that falls back to the 2025
handshake after a failed probe sees the `401` or `503`, not a version error.

```python
from micromcp import Unauthorized

def authenticate(headers):
    token = headers.get("authorization", "").removeprefix("Bearer ")
    if not token:
        raise Unauthorized(scope="read")                 # start the OAuth flow
    principal = store.lookup(token)
    if principal is None:
        raise Unauthorized.invalid()                     # error="invalid_token"
    return principal

app = ASGIServer(mcp, authenticate=authenticate, path="/mcp",
                 resource_metadata={"resource": "https://mcp.example.com/mcp",
                                    "authorization_servers": ["https://auth.example.com"],
                                    "scopes_supported": ["read"],
                                    "bearer_methods_supported": ["header"]})
```

**Tokens from an identity provider.** `micromcp.contrib.oauth` is the
resource server's side of MCP authorization for tokens that a provider such
as Auth0, WorkOS, Keycloak, or Okta issues (`pip install "micromcp[oauth]"`,
which adds PyJWT for the signature checks):

```python
from micromcp import MCP, ASGIServer, Principal
from micromcp.contrib.oauth import OAuth

auth = OAuth(issuer="https://auth.example.com/",           # exactly as the provider writes it
             resource="https://todos.example.com/mcp",     # this server: the tokens' audience
             scopes=["todos:read"])
app = ASGIServer(mcp, path="/mcp", authenticate=auth, resource_metadata=auth.metadata)

@mcp.tool(guards=[auth.requires("todos:write")])       # hidden without the scope; 403 if called
def todo_add(who: Principal, text: str) -> dict: ...
```

On the first token it fetches the provider's metadata from the URLs MCP
clients try, refusing a document whose `issuer` differs, then checks each
JWT's signature against the provider's published keys, its issuer, its
audience (`resource`, or `audience=`), and its expiry and not-before (with
30 seconds of clock-skew `leeway=`), with asymmetric algorithms only. The
principal is `{"sub", "client_id", "scopes", "claims"}`, a copy per request.
A missing or bad token is `401` with the challenge. A provider that is
unreachable, slower than `timeout=` (10 seconds), or answers something
unusable (an empty key set included) is `503`, so clients do not start a new
sign-in for an outage; after a failed discovery, requests answer `503` for
10 seconds before it is tried again. `auth.discover()` fetches the metadata
at startup instead, and logs a warning for what would stop MCP clients from
signing in: no PKCE `S256`, or neither Client ID Metadata Documents nor
dynamic client registration.

`OAuth` is an async `authenticate`, awaited on the event loop: a request that
needs nothing from the provider (no token, a cached key, a cached
introspection answer) never waits for a thread, and fetches from the
provider run one at a time per document on a few threads of their own. Keys
are refreshed every five minutes in the background, the old ones in use
meanwhile; a token naming an unknown key triggers a refresh at most every 30
seconds.

`auth.requires(...)` is a guard: a tool the token cannot use is left out of
listings, and a direct call is `403 insufficient_scope` naming every scope
the tool needs, which lets the client step up; several `requires()` on one
tool answer with one challenge naming all their scopes. `auth.check(who,
...)` does the same inside a handler, for a tool that should stay listed; in
a streaming (`Context`) tool, call it first thing, before any notification.
`implies=` declares a scope hierarchy (`{"todos:admin": ["todos:write"]}`).
`introspection=(client_id, secret)` validates opaque tokens at the
provider's introspection endpoint instead; answers must name this server in
`aud` and are reused for up to a minute, so a token revoked at the provider
keeps working that long. For development and tests,
`OAuth.static({"dev-token": {"sub": "me", "scope": "todos:write"}})` stands in
for a provider and yields the same principal.

## Tasks (experimental)

A tool that may run longer than one HTTP request can answer with a task: a
handle the client polls with `tasks/get` until the result is there. This is
the Tasks extension (`io.modelcontextprotocol/tasks`, ext-tasks v0.2.3), and
it is experimental here until the extension settles.

```python
from micromcp import ASGIServer, Context, MemoryTaskStore

@mcp.tool(task=True)
async def render(scene: str, ctx: Context) -> dict:
    for i, frame in enumerate(frames(scene), 1):
        if ctx.cancelled:
            break
        await ctx.report_progress(i, 90, f"frame {i} of 90")
    return {"url": "..."}

app = ASGIServer(mcp, tasks=MemoryTaskStore())   # the store is never implicit
```

Tasks that run in this process need a store, and you choose it: building a
server with no `tasks=` over a tool that has `task=` and no `runner=` raises
`ValueError`, naming the tool. `MemoryTaskStore()` keeps tasks in this
process's memory, right for one process (see Limits below); the choice is
explicit so that nobody ends up on per-process memory under several workers
without having said so. Tools with a `runner=` (below) need no store.

| `task=` | Client declared the extension | Client did not |
|---|---|---|
| `False` (default) | inline result | inline result |
| `True` | task | inline result |
| `"required"` | task | `-32021` (`400`), naming the extension |

A client declares the extension per request, in
`_meta["io.modelcontextprotocol/clientCapabilities"].extensions`; the server
advertises it in `server/discover` only when a task can actually be made: a
store was given and a tool has `task=` without a runner, or a tool has a
runner. A tool given `task=` after the server was built, when no store was,
cannot have tasks: a `task=True` one runs inline (one error is logged for the
tool), and a `task="required"` one answers a declaring client with a logged
`500` (`-32021` still for one that did not declare). A bad call never
becomes a task: an unknown or hidden tool, bad arguments, a failed sign-in,
and a guard's refusal are answered at once, as for any call. Otherwise the
record is written, then the handler is scheduled, and the answer is the
handle (`resultType: "task"`, `taskId`, `status: "working"`, `ttlMs`,
`pollIntervalMs`). `tasks/get` returns the task with its result inlined once
`completed` (exactly the result an inline call would have answered), or its
JSON-RPC error once `failed`.

| The handler | Task status |
|---|---|
| returns | `completed`, after the same content and `outputSchema` checks as inline |
| raises an ordinary exception | `completed`, an `isError` result with the exception text |
| raises `micromcp.Error` | `failed`, with `{code, message, data}` |
| is cancelled (`tasks/cancel`) and unwinds | `cancelled` |
| runs past `task_timeout` | `failed`, `-32603` "task timed out" |

The handler needs no second code path. `Context` keeps working: a
`report_progress` message becomes the task's `statusMessage` (the numbers are
dropped), log messages are dropped, `streaming` is false, and `cancelled`
turns true on `tasks/cancel` or at the timeout. `ctx.task_id` is the task's ID
(`None` inline), and `ctx.set_status(message)`, a plain method a sync handler
may call from its thread, sets the status message directly. Status messages
reach the store at most once a second; the latest always lands. A sync
handler cannot be interrupted: one that never polls `ctx.cancelled` runs to
its end, and its result is discarded.

Options, on `Server` and `ASGIServer` alike:

```python
ASGIServer(mcp,
           tasks=MemoryTaskStore(), # a TaskStore; required for task= tools with no runner
           task_timeout=3600.0,     # seconds a task may run
           task_result_ttl=3600.0,  # seconds a finished task is kept
           task_poll=2.0,           # sent as pollIntervalMs
           task_workers=8,          # threads for sync task handlers
           max_tasks=64,            # running tasks; one more is refused with 503
           task_owner=None)         # (principal) -> str; see below
```

Where the work runs: on `ASGIServer`, a task on the server's event loop; on
`Server` (WSGI), the background loop that already runs async handlers, so
the request returns at once and the WSGI `timeout=` does not apply to the
task. Sync handlers run on their own `task_workers` pool, apart from the
request pool; more sync tasks than threads wait for one (their timeout runs
meanwhile). `close()`, which the ASGI lifespan calls, fails the tasks still
running with "server shut down". `django_async_view` needs Django's ASGI
handler for tasks: under its WSGI handler each request runs on a loop of its
own that ends with it; use `django_view` there.

Security. A task ID is 256 random bits. With `authenticate=`, each task is
bound to its creator: the key is the principal's `sub`, paired with
`claims["iss"]` when present (the shape `contrib.oauth` returns), or what
`task_owner(principal)` returns. A principal with no derivable key fails task
creation with a logged `500` rather than guessing. An unknown, expired, or
another caller's task answers `-32602` "Task not found", alike in all three
cases. Tool guards run when the task is created, not again on `tasks/get`, so
`Unauthorized` raised inside a running task cannot become a `401`: it fails
the task with error code `401` (or `403`). Put scope checks in guards. Arguments are never
stored, a stored result counts against `max_body` (a larger one fails the
task with `-32603`), and task IDs and results never reach the log above
debug.

Limits of this first version: `MemoryTaskStore` lives in one process, so under several workers a `tasks/get` must reach the worker that
created the task (route `tasks/*` by `Mcp-Name`; a forked worker logs a
warning once). A finished task is kept `task_result_ttl` seconds, and an
expired one is "not found". A task enters `input_required` while its handler
waits for answers (see Asking the user); `tasks/update` delivers them, and is
acknowledged whether or not the task is waiting. `notifications/tasks` are
not sent (a `subscriptions/listen` naming `taskIds`
is acknowledged without them, which tells the client to poll). A 2025-era
request never gets a task: its tools run inline, `task="required"` ones
included, since that era cannot declare the extension, and `tasks/*` are
unknown methods to it.

### Runners

A tool can name a *runner* that does its work somewhere else, a job queue or
a worker pool, instead of in this process:

```python
mcp.tool(fn, task=True, runner=some_runner)   # runner=None: this process, as above
```

A runner is any object with three synchronous methods (the `TaskRunner`
protocol): `start(core, tool, kwargs, owner, now)` hands a call over and
returns its `TaskRecord` (with an ID the runner chose), or `None` to have the
call run inline; `get(core, task_id, now)` returns the record for an ID it
issued and `None` for any other; `cancel(core, rec, now)` may do nothing. The
server calls them on its request pool, never on the event loop. A runner
reports results through `core.tool_result(tool, value)`, which answers
exactly as an inline call would (content conversion, `outputSchema` check,
envelope), and `core.tool_error(text)`, an `isError` result.

Everything around the runner stays the server's: the checks before a task
exists, `-32021`, the `Mcp-Name` binding, the owner check, and one "Task not
found" for anything a runner does not claim (a runner that raises in `get` is
logged and read as not claiming it; one that raises in `start` is a logged
`500`). `tasks/*` ask each runner, then the in-process store if one was
given. `task_timeout`, `max_tasks`, and `task_workers` apply only to
in-process tasks. Since the
arguments cross a process boundary, a runner's tool receives the JSON values
the client sent, validated but not converted (a `date` parameter gets a
string), inline too, and it may not take a `Context`.

### Queue runners

Most runners are a job queue that can look a job up by its ID. `QueueRunner`
is that runner with the queue left out: subclass it, supply two hooks, and it
does the rest (the task ID, the owner, the expiry, and the mapping to MCP
task states). `DjangoTasks` is one; an adapter for another queue is a page.

```python
from micromcp import JobState, QueueRunner

class MyQueue(QueueRunner):
    def enqueue(self, tool, job, kwargs):        # -> the queue's job ID, or None: run inline
        return job.submit(**kwargs).id

    def lookup(self, tool, job, job_id):         # -> JobState, or None: no such job
        s = job.status(job_id)
        if s is None:
            return None
        if s.finished:
            return JobState("done", value=s.value, updated=s.finished_at)
        return JobState("running" if s.started else "queued")

    def stop(self, tool, job, job_id):           # optional; the default does nothing
        job.revoke(job_id)

runner = MyQueue(secret=os.environ["MCP_TASK_SECRET"])  # 32+ bytes; also salt=, max_age=86400.0
runner.add(mcp, build_report, the_job)                   # mcp.tool()'s options, plus required=False
```

`job` is whatever the adapter enqueues for a tool; `add` registers `fn` as
the tool (`task=True`, or `"required"`, with `runner=` itself) and keeps
`job` under its name. One runner serves one MCP; another job under a name it
already holds is refused (`same_job(a, b)` decides, by identity by default).
The hooks are synchronous and run on the server's pool threads.

| `lookup` returns | MCP task |
|---|---|
| `JobState("queued")`, `("running")` | `working`, the state's `message` or "queued" / "running" |
| `JobState("done", value=...)` | `completed`, `core.tool_result(tool, value)` |
| `JobState("failed", error="KeyError")` | `completed`, `isError` "<tool> failed: KeyError" ("<tool> failed" with no `error`) |
| `JobState("cancelled")` | `cancelled` |
| `None` | "Task not found" |
| raises, or an unknown state | logged; `working`, "status unavailable" |

`error` is shown to the caller: by convention the exception's class name,
never its message or traceback. `updated`, when the queue knows it, becomes
`lastUpdatedAt` (never before creation).

The task ID is a `TaskTokens` token, so a runner keeps no store: HMAC-SHA256
(standard library) over the job ID, the owner key, the tool, and the issue
time, as `<body>.<signature>` in base64url. It is signed, not encrypted: its
holder can read those. `secret` is a `str` or `bytes` of at least 32 bytes,
or a list of them (the first signs, all verify, so a secret can be rotated);
`salt` separates uses of one secret; a token reads for `max_age` seconds,
which is also the task's `ttlMs`. A forged, altered, or expired ID, or one
for a tool this runner does not hold, is "Task not found" without a hook
being called. With `secret=None`, the runner asks its `secrets()` hook once,
on first use (`DjangoTasks` answers with `SECRET_KEY`).

**Clients that cannot take a task.** By default (`wait=None`), a client that
does not declare the Tasks extension (for a tool that is not `required`), and
every 2025-era call, gets the function run inline, in the web process. With
`wait=` a finite number of seconds, such a call is enqueued anyway and the
request waits for it, so the web process runs nothing:

```python
runner = MyQueue(secret=..., wait=30)    # None, or a finite number of seconds above 0
```

The server polls `get` with no thread held in between (first after 50 ms,
then at intervals growing by half, to at most a second) and answers as an
inline call would: the job's result (a failed job is the same `isError`
"<tool> failed: KeyError" a polling client reads), or an `isError` result
when the job was cancelled ("<tool> was cancelled"), was lost by the queue
("<tool> failed", and a logged error), or is still running after `wait`
seconds ("<tool> is still running after 30 seconds; ..."; the job is not
stopped). "Status unavailable" is not an answer: polling goes on. The task
is bound to no owner, since its ID never leaves the server, and `max_tasks`
does not count it. If `enqueue` returns `None`, the function runs inline as
before; a `required` tool still refuses a 2026-07-28 client that cannot take
a task (`-32021`), and a client that declares the extension still gets a
task handle. The server reads only the runner's `wait` attribute, so any
`TaskRunner` can opt in with one. On WSGI the request is still capped by the
server's `timeout=`, so keep `wait` below it.

### Django Tasks

`DjangoTasks` runs task tools on Django 6.0's Tasks framework (`django.tasks`):
`tools/call` enqueues on the task's backend, and `tasks/get` reads the
`TaskResult` back, so the web process runs nothing, any worker can answer,
and a task survives a restart.

**An adapter, not a Django app.** `micromcp.contrib.django` (the views under
[Mounting](#mounting) and `DjangoTasks`) is the low-level layer: there is
nothing to add to `INSTALLED_APPS`, and no models, settings, URL include, or
system checks. It connects a micromcp server to Django's request handling
and task queue, and leaves the rest as micromcp does it. The caller is
whoever the server's `auth=` says it is: Django's `request.user`, sessions,
and permissions are not consulted. A queued job receives the tool's JSON
arguments and nothing about the caller. And a call can still run in the web
process, as described below. The Django app built on it, where the caller is
`request.user` and task tools go through the queue for every client, is
`micromcp.django` ([docs/django.md](docs/django.md), experimental).

```python
from django.tasks import task
from micromcp import MCP, DjangoTasks

mcp = MCP("reports")
jobs = DjangoTasks()                  # one per MCP; secret=None, max_age=86400.0, salt="micromcp.tasks", wait=None

@jobs.tool(mcp)                       # mcp.tool()'s options, plus required=False
@task
def build_report(account: int, fmt: str = "pdf") -> dict:
    ...
```

`jobs.tool` registers the task's function as a tool, with `task=True`
(`"required"` with `required=True`), and returns the Django `Task`
unchanged, so `build_report.enqueue(...)` still works elsewhere. A client
that does not declare the extension gets the function run inline, or, with
`wait=` seconds, enqueued while the request waits for its result (see
[Queue runners](#queue-runners)). Every client gets it run inline when the
task's backend cannot read results back
(`supports_get_result` is false, as for Django's own immediate and dummy
backends): use a queue backend that can, such as the database backend of
the `django-tasks-db` package.

| Django `TaskResult` | MCP task |
|---|---|
| `READY` | `working`, "queued" |
| `RUNNING` | `working`, "running" |
| `SUCCESSFUL` | `completed`, the return value as an inline call would answer it |
| `FAILED` | `completed`, `isError` "<tool> failed: <ExceptionClass>"; no message or traceback |

`DjangoTasks` is a `QueueRunner`, so the task ID is a `TaskTokens` token
holding the result ID, the owner key, and the tool, and there is no store.
With the default `secret=None` it is signed with Django's `SECRET_KEY` and
also verified with `SECRET_KEY_FALLBACKS`, both read when first needed, so
rotating the key the Django way keeps issued tasks readable (`SECRET_KEY` must
be at least 32 bytes, as Django's generated keys of 50 are; a shorter fallback
is skipped, since no task ID was signed with it); pass `secret=` to sign with
a secret of your own instead. It is signed, not encrypted: its
holder can read those. A token is good for `max_age` seconds, which is also
the task's `ttlMs`. Django Tasks cannot cancel, so `tasks/cancel` is acknowledged and the work
goes on; progress messages go no further than queued and running. Arguments
and return values must be JSON, and the arguments are kept in Django's queue.
If the backend cannot be read (a database blip), a valid task reads as still
`working` with "status unavailable" rather than as gone, so the client polls
again. Run inline, a failing function answers with its exception text, as
any tool does; only a queued job's failure is reduced to the class name.
Enqueueing and reading a result close stale database connections before and
after, as a request would.

### Celery

`CeleryTasks` runs task tools on Celery: `tools/call` sends the job to the
task's queue with `apply_async`, and `tasks/get` reads its `AsyncResult` back
from the result backend. The web process runs nothing, any web worker can
answer, and a task survives a restart.

```python
from celery import Celery
from micromcp import MCP, CeleryTasks

app = Celery("reports", broker="redis://...", backend="redis://...")
mcp = MCP("reports")
jobs = CeleryTasks(secret=os.environ["MCP_TASK_SECRET"])  # 32+ bytes; max_age=, salt=, terminate=False, wait=None

@jobs.tool(mcp)                       # mcp.tool()'s options, plus required=False
@app.task
def build_report(account: int, fmt: str = "pdf") -> dict:
    ...
```

`jobs.tool` registers the task's plain function as a tool, with `task=True`
(`"required"` with `required=True`), and returns the Celery task unchanged,
so `build_report.delay(...)` still works elsewhere. A `bind=True` task is
refused. A client that does not declare the extension gets the function run
inline, or, with `wait=` seconds, sent to the queue while the request waits
for its result (see [Queue runners](#queue-runners)). Every client gets it run
inline when the app has no result backend or the task has `ignore_result`,
since nobody could ever read such a job back.

| Celery state | MCP task |
|---|---|
| `PENDING`, `RECEIVED` | `working`, "queued" |
| `STARTED` | `working`, "running" (needs `task_track_started`) |
| `RETRY` | `working`, "retrying" |
| a custom state (`update_state`) | `working`, the state's name |
| `SUCCESS` | `completed`, the return value as an inline call would answer it |
| `FAILURE` | `completed`, `isError` "<tool> failed: <ExceptionClass>"; no message or traceback |
| `REVOKED` | `cancelled` |

The task ID is a token signed with `secret` (HMAC-SHA256; pass a list to
rotate) holding Celery's job ID, the owner key, and the tool, so there is no
store. It is signed, not encrypted: its holder can read those. A token is
good for `max_age` seconds, which is also the task's `ttlMs`. Keep `max_age`
at or below Celery's `result_expires`, since after that a finished job reads
as queued again.

`tasks/cancel` revokes the job. Revoking is Celery's, with its limits: it
reaches only workers running at that moment (unless they keep revokes with
`--statedb`); a job no worker has started is dropped and reads `cancelled`;
a running one stops only with `terminate=True`; and a job a worker has
already handed to its pool (the threads pool takes several ahead) can still
run, and then reads `completed` even after reading `cancelled`.

Arguments and return values must be JSON, and the arguments are kept in the
broker. If the backend cannot be read, a valid task reads as still `working`
with "status unavailable" rather than as gone. Run inline, a failing function
answers with its exception text, as any tool does; only a queued job's
failure is reduced to the class name. Install with the `celery` extra;
importing `micromcp` never imports Celery.

## Mounting

```python
# Flask, alongside ordinary routes
from werkzeug.middleware.dispatcher import DispatcherMiddleware
combined = DispatcherMiddleware(flask_app, {"/mcp": Server(mcp)})

# Starlette / FastAPI, native
from starlette.routing import Mount
routes = [Mount("/mcp", app=ASGIServer(mcp))]

# Django (low-level adapters in micromcp.contrib.django, also re-exported from
# micromcp; not a Django app: nothing goes in INSTALLED_APPS, and the caller
# comes from the server's auth=, not from request.user)
from micromcp.contrib.django import django_view, django_async_view
urlpatterns = [path("mcp", django_async_view(ASGIServer(mcp)))]
```

The Django app `micromcp.django` (experimental) does the same with
`INSTALLED_APPS`, one setting, and `include("micromcp.django.urls")`, the
caller taken from `request.user`: see [docs/django.md](docs/django.md).

**For adapter authors.** An adapter that has already identified the caller
in its framework's own way passes that to `server.handle(http_method,
headers, raw, principal=...)` (or `prepare(..., principal=...)`) instead of
building the server with `authenticate=`. The server then calls no
`authenticate` for that request and uses the value exactly as if
`authenticate` had returned it: an `Error` such as `Unauthorized(...)` is the
answer (a `401` with the challenge), any other exception instance or class is
a logged `500`, `None` is an anonymous caller, and anything else is the
principal that guards and `Principal` parameters see. `thread_scope=` (under
[Auth](#auth)) is the other seam for adapters, for the framework's
per-thread resources.

**Other routes, no framework.** `fallback=` hands every path but the endpoint
to another app of the same kind, so one process serves `/mcp` and the plain
URLs its tools return: rendered images, downloads, reports.

```python
def files(environ, start_response):            # any WSGI app: here, the standard library's own
    blob = RENDERS.get(environ["PATH_INFO"].removeprefix("/r/"))
    if blob is None:
        start_response("404 Not Found", [("Content-Type", "text/plain")])
        return [b"not found"]
    start_response("200 OK", [("Content-Type", "image/png")])
    return [blob]

app = Server(mcp, path="/mcp", fallback=files,  # ASGIServer takes an ASGI app the same way
             allowed_hosts={"localhost", "127.0.0.1"})

from wsgiref.simple_server import make_server
make_server("127.0.0.1", 8000, app).serve_forever()
```

The fallback needs `path=`, since without it every path is the endpoint. It
gets the request as it came, body unread and with no MCP checks, so its own
answers, headers, and CORS are its own. The one guard that still applies is
`allowed_hosts`: a Host it does not admit, or a repeated Host, is refused before
the fallback is called. Set it whenever there is a fallback. The endpoint is
also shielded from DNS rebinding by its Origin check, but a rebinding page's
plain GET carries no Origin, so without `allowed_hosts` it can read whatever
the fallback serves; a server built that way logs a warning. The Server Card and the RFC 9728 document stay micromcp's.
On `ASGIServer`, WebSocket connections to other paths go to the fallback too
(one to the endpoint is still refused), and the lifespan stays micromcp's: the
fallback gets no startup or shutdown events. A WSGI app given to `ASGIServer`,
or an ASGI app given to `Server`, is refused at construction.

Mount at the exact path clients will use: a framework `Mount("/mcp")` typically
307-redirects `/mcp` to `/mcp/`, and some clients (`urllib`, not the `mcp` SDK)
will not replay a POST across a redirect. `django_async_view` streams
Context tools as a `StreamingHttpResponse` of SSE frames; `django_view` (sync)
returns plain JSON.

## Constants

The names above are the everyday API (and `micromcp.__all__`). Protocol
constants and the defaults behind the constructor's tunables are importable
from `micromcp` too, for tests, proxies, and clients that speak the wire
format:

| Group | Names |
|---|---|
| Protocol | `PROTOCOL` (`"2026-07-28"`), `LEGACY_VERSIONS`, `WELL_KNOWN`, `SERVER_CARD`, `SERVER_CARD_MIME`, `SERVER_CARD_SCHEMA` |
| Skills | `SKILLS_EXT`, `DIRECTORY_MIME`, `SKILL_MAX_FILES`, `SKILL_MAX_BYTES` |
| Tasks | `TASKS_EXT`, and the defaults `TASK_TIMEOUT`, `TASK_RESULT_TTL`, `TASK_POLL`, `TASK_WORKERS`, `MAX_TASKS` |
| Asking the user | the default `ASK_TTL` (600 seconds a `requestState` is valid) |
| `_meta` keys | `META_VER`, `META_CAPS`, `META_CLIENT`, `META_SERVER`, `META_SUB`, `META_LOG` (and its `LOG_LEVELS`) |
| Error codes | `PARSE_ERROR`, `INVALID_REQUEST`, `METHOD_NOT_FOUND`, `INVALID_PARAMS`, `INTERNAL_ERROR`, `HEADER_MISMATCH`, `MISSING_CAPABILITY`, `UNSUPPORTED_VERSION`, `UNAUTHORIZED`, `FORBIDDEN` |
| Methods and headers | `HANDSHAKE_METHODS`, `LIST_METHODS`, `ROUTING_HEADERS`, `SINGLETON_HEADERS`, `CORS_HEADERS` |
| Tunable defaults | `MAX_BODY`, `MAX_URI`, `MAX_DEPTH`, `OFFLOAD_BYTES`, `QUEUE_SIZE`, `STREAM_BUDGET`, `KEEPALIVE`, `CANCEL_GRACE`, `WORKERS` |

The tunables are defaults only: change them per server with the constructor
arguments shown under Auth, not by assigning to the module. `log` is the
`"micromcp"` logger (`logging.getLogger("micromcp")` is the same object).

## Scope

Implemented: `server/discover`, `tools/list`, `tools/call`, `resources/list`,
`resources/read`, `resources/templates/list`, `prompts/list`, `prompts/get`,
plus progress and logging notifications; with a skill registered, `skills/list`,
`skills/get`, and `resources/directory/read`; with a tool registered with
`task=` (experimental), `tasks/get`, `tasks/cancel`, and `tasks/update`, in one
process (see Tasks); and asking the user (`ctx.ask`): elicitation in form and
URL mode, plus raw `sampling/createMessage` and `roots/list` requests, carried
by Multi Round-Trip Requests (`input_required` and `requestState`) on
`tools/call`, `prompts/get`, and `resources/read`, and by `input_required`
inside a task (see Asking the user).

Deliberately not implemented: sessions, resumable streams, change
notifications (`subscriptions/listen` is accepted and closed gracefully),
`completion/complete`, elicitation for 2025-era clients (over a session),
pagination cursors, and being an OAuth authorization server. The initialize-handshake era is refused by
default and served per request, without sessions, with `legacy="stateless"`.

Requests without an `id` (JSON-RPC notifications) pass the Origin, Host, and
Content-Type checks, are acknowledged with `202`, and are never dispatched. Bodies that are not a single JSON-RPC 2.0 object, including
batch arrays, `{}`, and a message whose `jsonrpc` is not `"2.0"`, are `400` / `-32600` (an empty body is `-32700`). An error whose
request `id` could not be read carries no `id` member, since the schema has no null id. Origin and Host refusals are `403` / `-32600`. A repeated `Mcp-*` routing header is
`-32020` (`Mcp-Method` is compared verbatim; only `Mcp-Name` carries the
base64 sentinel, decoded exactly as the SDK does), and on WSGI, which folds
duplicates into one comma-joined value, a comma in `MCP-Protocol-Version`,
`Mcp-Method`, `Authorization`, `Host`, or `Origin` is refused for the same
reason; any pagination `cursor` is `-32602` because this server never issues
one. Server identity travels in `result._meta` on every result, as the 2026
revision expects. Handler exceptions outside `tools/call` are logged
server-side and answered with a constant `-32603` message.

**Client compatibility.** This server speaks `2026-07-28`, and refuses
everything else unless told otherwise. Verified
against the Python `mcp` SDK 2.x, FastMCP 4.x, and Claude Code 2.1.258, whose
first request is a `server/discover` probe at `2026-07-28`; it then lists
prompts, resources, and tools, calls tools (a `Context` tool is answered with
an SSE stream carrying its progress and log notifications), and reads
resources. A client that only speaks the initialize-handshake era is refused
with `-32022` and a `data.supported` / `data.requested` pair, which is what a
dual-era client parses as "modern peer, renegotiate".

`subscriptions/listen` is accepted and closed gracefully: the server never
emits change notifications (every `listChanged` it advertises is false), so
it acknowledges with an empty honored set, answers the request with a
completion result carrying the subscription id, and closes the stream. That
matters for Go SDK 1.7 clients such as Crush, which open a listen stream
whenever the host registers a list-changed handler and treat any error as a
failed connection; Go SDK 1.8 gates the request on the advertised capability.

Which clients can reach a server that speaks only this revision, as of
2026-09-14: Claude.ai and Claude desktop connectors, Claude Code 2.1.232+,
GitHub Copilot CLI 1.0.81+, Goose 1.50+, Crush 0.88+, and anything built on
the Python `mcp` 2.x, Go 1.7+, C# 2.x, or Ruby 1.2+ SDK clients, whose
default is to probe `server/discover` first. TypeScript SDK 2.x and Rust
`rmcp` 3.x can, but only when the host opts in (Codex CLI needs its
`mcp_2026_07_28` feature flag; Mastra needs `protocolVersion: 'auto'`).
Hosts still on TypeScript SDK 1.x (VS Code, Cursor as far as is known,
Gemini CLI, Cline, LibreChat, Open WebUI), Zed, ChatGPT connectors, and the
Java, Kotlin, and Swift SDKs cannot, unless the server opts in below.

**Legacy clients, opt-in.** `Server(mcp, legacy="stateless")` (and the same
on `ASGIServer`) serves 2025-era clients the way the official SDKs' stateless
legacy mode does: per request, with no sessions. A request without the
per-request envelope is answered on the 2025 ladder: `initialize` returns the
capabilities and server identity from the registry every time (echoing a
requested `2025-11-25` or `2025-06-18`; anything else, including
`2025-03-26`, whose batch arrays this server refuses, gets `2025-11-25`), the
initialized notification is `202`, `ping` is `{}`, results carry no
`resultType`/`ttlMs`/`cacheScope`, every response (results, errors, and
SSE streams) names the era served in `MCP-Protocol-Version`, an error that
answers the request itself (an unknown tool or method, a missing resource, a
handler's own `Error`, an internal error) travels under `200`, because a
2025-era client reads a JSON-RPC error only from a `200` (the 1.x Python
client drops its session on any `4xx`/`5xx`) and the reference servers answer
that era the same way; a refused envelope keeps its `400`, an authorization
challenge its `401`/`403`, and a busy server its `503`. `logging/setLevel` is
acknowledged (there is no session to keep a level in). A missing resource is that era's `-32002` (unknown tools
and prompts are `-32602` in both eras), and GET and DELETE stay `405`. The envelope and the
`Mcp-Method`/`Mcp-Name` routing headers are not required of such requests,
but when a legacy request does send them they must agree with the body. Note
for gateways that authorize on `Mcp-Name`: a claim-less request carries no
such header at all, so a gateway must deny claim-less POSTs if it relies on
the header rather than the body. A `Context` tool still streams SSE with its
progress notifications, but only to a client whose `Accept` names
`text/event-stream` explicitly. A request that names `2026-07-28` in its
header or envelope (even with a null value) always takes the modern ladder;
`server/discover` lists only `2026-07-28`, the one version an envelope may
name. Verified with the
Python `mcp` 2.x client in both `mode="legacy"` and `mode="auto"` (which
still picks the modern era), the TypeScript SDK 2.0.0 client in its default
legacy mode, and the Go SDK 1.7.0 client. The default stays refuse: turning
the fallback on is a one-word decision, and the README should not make it
for you.

OAuth is the boundary where rolling your own stops being sensible. Bearer tokens
against your own store, the `401` challenge, and the RFC 9728 document are
here; being an OAuth 2.1 authorization server (RFC 8414 / 7591, PKCE) is not
600 lines and is not code to hand-roll.

## Development

`main` is the last release, so installing from git gets a released version.
Development happens on the `dev` branch, and pull requests go there; a
release merges `dev` into `main` and tags it. The changelog's "Unreleased"
section, on `dev`, says what the next release will hold.

## Tests

```
pip install -e . --group test            # or: uv pip install -e . --group test
pytest                                   # every default suite, each in its own process
pytest -m "unit or conform"              # no servers, no optional clients
pytest -m "server or interop"            # uvicorn/waitress/gunicorn + the mcp client
```

Three more groups are opt-in, because each needs more than the test group and,
the first time, the network. A plain `pytest` leaves them out; CI runs the
first two on every push.

```
pytest -m official     # the official MCP conformance suite, both transports (Node 20.18+)
pytest -m clients      # the mcp 2.x, FastMCP, mcp 1.x and TypeScript Tasks clients (--group clients, Node, uv)
pytest -m live         # Celery and Django queue workers as real processes (--group live)
```

`tests/official/`, `tests/clients/`, and `tests/live/` each have a README: what
the suite proves, what it needs, how to bump a pinned version, and, for the
conformance suite, the baseline of scenarios micromcp fails by design. Asked
for by marker, a suite with a missing prerequisite fails instead of skipping.

The suites under `tests/` are self-contained scripts that print `PASS`/`FAIL`
lines and can be run directly (`cd tests && python test_micromcp.py`);
[tests/README.md](tests/README.md) says how they are written, one suite per
feature, and how they handle time;
`test_scripts.py` is the pytest entry point that runs each in its own process
on ephemeral ports. Ports and servers are never shared between suites.

```
test_micromcp.py    29 unit assertions, stdlib only
conform.py          12 checks against the strict mcp-types wire schema
test_identity.py    83 checks: identity fields, icons, the Server Card on both transports
test_guards.py      38 checks: async guards, hidden streaming tools, path=, shadowing, bad arguments
test_fallback.py    42 checks: fallback= on both transports, Host guard, WebSockets, lifespan
test_skills.py      154 checks: skills, directory reads, the frontmatter subset (against PyYAML)
interop.py          end-to-end with the official mcp client, 9 assertions
test_asgi.py        native ASGI under uvicorn and mounted in Starlette
test_progress.py    40 SSE checks: ordering, cancellation, subscriptions/listen, WSGI degradation
test_legacy.py      legacy="stateless" serving, OAuth handoff, two review rounds, both transports
harnesses.py        wsgiref, Flask, Starlette, waitress, gunicorn
ergonomics.py       API tour, 12 assertions
test_hardening.py   248 regression checks from four adversarial reviews + UI apps
test_defender.py    61 checks from the defensive audit (mutation-derived)
```

`conform.py` validates every result and notification against the official
per-version wire schema from `mcp-types` (MIT, 6 packages). It is the cheapest
and most precise check: it names the failing field, and it is versioned against
the spec, so bumping `mcp-types` tells you exactly what a future revision breaks.
Run it on every commit.
