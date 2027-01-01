# Changelog

Releases up to 0.7.0 were published as micromcp; their entries keep that name.

## Unreleased

**The library is now called halmcp; it was micromcp.** Text goes out as UTF-8 characters, and registration refuses more things that
used to be published or run as if they were fine. **Incompatible:** a
generator handler, and a default its own annotation refuses (often
`s: str = None` written for `s: str | None = None`), now raise `TypeError` at
registration; a lone surrogate is refused in requests and results.

### Renamed: micromcp is now halmcp
**Incompatible**, with no alias for the old name. To move a project:

- Install `halmcp` and import `halmcp`; the repository is
  `github.com/mhalle/halmcp`. Tags up to `v0.7.0` still hold the package
  `micromcp`.
- Django: `INSTALLED_APPS` takes `"halmcp.django"`, the URLs are
  `halmcp.django.urls`, the setting is `HALMCP`, the URL name is
  `halmcp:endpoint`, and system checks are `halmcp.E001` and so on (also in
  `SILENCED_SYSTEM_CHECKS`).
- Loggers are `halmcp`, `halmcp.apps` and `halmcp.django`.
- Task IDs and `ctx.ask` state signed by micromcp are refused, because the
  name is part of the signing salt: let running tasks finish before upgrading.
- The MCP Apps bridge reads `halmcp/http` and `halmcp/context` in `_meta`. A
  page that bundles its own copy of the bridge needs the new one.

### Core
- **A parameter default its schema refuses is a `TypeError` at registration.**
  `n: int = "five"` published `{"type": "integer", "default": "five"}`, telling
  clients something false. The default is checked as published (JSON), so a
  tuple default for a `list` parameter, or `1` for a `float`, still passes. A
  schema given as `input_schema=` is published as written, defaults unchecked.
- **A generator handler is refused at registration**, for tools, resources and
  prompts (sync or async, also a callable whose `__call__` yields): return the
  whole value. Before, its output was collected into a list, which nothing
  documented. A generator returned through a wrapper is an error (in band for
  a tool), not its repr.
- **`_meta` is checked as the copy that is published.** A dict subclass whose
  `items()` differ from its keys could put a reserved key such as
  `io.modelcontextprotocol/serverInfo` on the wire. Non-string keys are
  refused before copying, which would turn `5` into `"5"`.
- **`_meta` keys follow the 2026 MetaObject rules exactly:** a name may be
  empty (`com.example/`, `""`), and a prefix label must start with a letter
  (`1a/x` is refused). Extension identifiers still need a name. A key
  ending in a newline, accepted before, is refused.
- **A name ending in a newline is refused** for tools, prompts, MCP Apps
  channels and the Server Card, as the name rules always said.
- **Responses carry text as UTF-8 characters, not `\uXXXX` escapes.** `é`
  and emoji in tool results, descriptions and errors go out as they are:
  fewer bytes and tokens, and readable in a log. Any JSON parser reads both
  forms the same. The size a task result counts against `max_body` is now
  its UTF-8 bytes.
- **Incompatible:** a lone surrogate (half of a character, such as a
  `\uD83C` escape without its other half) is refused, since UTF-8 cannot
  carry it. In a request body it is a parse error (-32700), where before
  the handler received it; a complete escaped pair is still its character.
  In a tool result it is an `isError` result that says so, where before it
  was sent on as an escape.

## 0.7.0 — 2026-12-10

MCP Apps widgets can now have the host open links and ask for fullscreen or
picture-in-picture. **Incompatible:** a request body that repeats a JSON key
is now refused with a parse error (-32700), where before the last value won.

### Core
From an outside review of a server built on micromcp. Kept to what is
micromcp's own concern; the rest is documented as the handler's.

- **A request body that repeats a key in any object is a parse error.** RFC
  8259 leaves which of two equal keys wins to each parser: Python keeps the
  last, so a gateway or logger in front that reads the first could see a
  different call from the one this server ran. Costs up to about twice the
  parse on bodies made almost entirely of objects.
- README: the 64-level depth limit applies where the schema describes a
  value; an untyped `list`, `dict` or `Any` parameter receives it as parsed.
  Tool results are serialized on the event loop, so handlers should bound
  what they return.

### MCP Apps
- `mcp.openLink(url)` asks the host to open a link (`ui/open-link`). A click
  on an `<a href>` written as an http(s) address that nothing on the page
  handled goes the same way: before, it navigated the sandboxed frame and
  replaced the widget. Links in shadow roots are left to `mcp.openLink`.
- `Widget(display_modes=[...])` declares `fullscreen` and `pip` besides
  `inline`, and `mcp.requestDisplayMode(mode)` asks the host for one
  (`ui/request-display-mode`). The dev host offers `inline` and
  `fullscreen`, and lists the links a widget asks to open.
- `mcp.hostContext` now takes in each `host-context-changed` update (it kept
  the handshake's copy), and the host's height cap applies only inline.
- A widget that listens for a host notification with `mcp.on(...)` is no
  longer warned about as carrying a second MCP Apps client.
- After a failed handshake, `mcp.say` resolves to `"error: ..."` as its
  type says, instead of rejecting (and leaving `data-mcp-say` buttons with
  an unhandled rejection).

## 0.6.1 — 2026-12-03

Fixes from three rounds of outside review of 0.6.0, each reproduced before
it was fixed and each with a check that fails without it. Upgrade if you use
channels with `async def` guards: they admitted every caller (see Security).
Two narrow behavior changes: an `input_schema=` root must say
`"type": "object"`, and `mcp.fetch` refuses a `Request`.

### Security
- **A channel's `async def` guard was never run.** `Channel(guards=...)`
  judged what each guard returned by its truth, and a coroutine is truthy:
  an async guard (`permission_required` from `micromcp.django` among them)
  admitted every caller, signed in or not. Channel guards are now judged as
  a tool's are: an awaitable is awaited first, a guard that yields refuses,
  and one that raises refuses. Present since channels had guards.

### MCP Apps
- A channel socket closed while it was connecting (`close()`, or the host
  tearing the widget down) opened anyway once `channel_open` answered: a
  close event, then an open one, and a poll left running. It now stays
  closed, and a connection the server opened meanwhile is closed there.
- **Behavior change:** `mcp.fetch` takes a URL and an init object, and
  refuses a `Request` with a `TypeError`: it read only a Request's URL and
  method, and sent the call without its headers and body. Headers given as
  `[name, value]` pairs are now read (the content type and forwarded headers
  were lost); every form goes through `Headers`.
- A channel connection idle past `idle` came back to life when its own
  widget next called: the call refreshed it before any sweep looked, so it
  was never closed and `on_disconnect` never ran. The call now finds it
  closed, and finishes it.
- The bridge now has behavior tests against a fake host
  (`tests/bridge_harness.js`, run by the apps suite when Node is installed).

### Core
- A task cancelled before its first step ran (a `tasks/cancel` that reached
  the loop first, or a `close()` already scheduled) never ran its cleanup:
  its `max_tasks` slot was never given back, so with `max_tasks=1` every
  later task was refused as busy, and after a cancel its record stayed
  `working`. A task's run is now freed by one callback however its asyncio
  task ends, and a task takes its first step before its id is answered.
- A `tasks/cancel` that landed as a task ended, while its end waited for a
  store thread (a blocking store, a busy aux pool), cancelled the write of
  the end itself: the record said `working` until it expired, and the
  result was lost. A store write of something already decided (a task's
  end, every write of its questions) now runs as a task of its own, and a
  cancel ends only the wait for it; a run stays where `close()` finds it
  until its end is written, so a shutdown meanwhile fails it instead of
  leaving it `working`. Present before 0.6.0.
- An `ask` cancelled while its question was being written (an
  `asyncio.wait_for` around it, say) let the next question write go ahead of
  its own, which then landed last: the task showed a question no handler was
  waiting for. Question writes now land in turn. Present before 0.6.0.
- A `tasks/update` whose request went away (a WSGI `timeout=`, a dropped
  ASGI client) while its answers were being recorded never woke the
  handler, and a retry found no question outstanding: the task hung until
  `task_timeout`. The handler is now woken before the answers are recorded.
  Present before 0.6.0.
- A job submitted to the worker pool while it shut down could be queued
  behind the stop markers, and was left with no worker and its future never
  resolved. Jobs are now queued under the pool's lock.
- An enum member whose value is an object or an array (`Shape | str`, or
  `Literal[Shape.BOX]`) was skipped by the member lookup: refused in a union,
  and handed over as the raw value through a `Literal`. Every JSON value is
  now looked up. A regression since 0.5.2.
- **Behavior change:** an `input_schema=` root must say `"type": "object"`,
  as MCP requires, also beside a root `$ref` (add it to a pydantic recursive
  model's schema: `{**Model.model_json_schema(), "type": "object"}`). 0.6.0
  also took a root typed `["object"]` or a bare root `$ref` and published it
  as given, and one such tool made the whole `tools/list` invalid to a
  strict client. Both are now refused at registration. The root's type is
  the one rule: what a root `$ref` names needs no type of its own.
- `output_schema=True` or `False` is refused at registration: the wire field
  is a schema object. `True` was published and broke `tools/list`; `False`
  was dropped unseen. A boolean below the root is still fine. New in 0.6.0.
- Unions inside a list or dict took shortcuts that handed the handler the
  wrong type: `list[float | date]` left dates as strs (a regression since
  0.5.2), and `list[Annotated[int, Gt(10)] | float]` turned `2.0` into `2`.
  The shortcut now applies only to a union whose every member keeps every
  value as it is; any other union is converted value by value, as a single
  argument is.
- A union member with constraints (`Annotated[str, StringConstraints(...)]`,
  `Annotated[SomeEnum, Gt(10)]`, a constrained `Literal`) was chosen by its
  JSON type or by looking the value up among its members, constraints aside:
  a value only a later member allowed was handed to the handler as the
  constrained member. One rule now says how a member is chosen, for the
  conversion and for deciding where it runs: by its JSON type or by lookup
  only when it is bare, otherwise by its own schema, constraints and all.
- A TypedDict in a module with `from __future__ import annotations`: its
  keys' `Required[]`/`NotRequired[]` were read from the class's
  `__required_keys__`, which misses them there, so an omitted `NotRequired`
  key was refused and an omitted `Required` key of a `total=False` class
  reached the handler. Each key's own marker, from the resolved hint, now
  decides. Present before 0.6.0.
- When a tool's output check went over the inline budget, the whole step
  ran again on the worker pool, the result's conversion included: a model's
  serializer ran twice, and the second serialization was the one sent. The
  content is now built once and only the check is run again. New in 0.6.0
  (it was on the hardening list).

### Django
- A user loaded with `.only(...)` or `.defer(...)` (from `AUTHENTICATE`, or
  a middleware) had `is_active` read on the event loop, a query Django
  refuses: a valid caller got a 500. Such a user is now read in a thread; any
  other is read in place, as before. A regression since 0.5.2.
- The `500` for a call over `SERVER["timeout"]` under Django's WSGI handler
  sent `"id": null`, which the schema's request id (a string or an integer)
  does not allow. It now carries no id, as micromcp's own WSGI server
  answers. New in 0.6.0.

## 0.6.0 — 2026-12-02

`input_schema=` on tools, widget views that see the MCP caller as
`request.user`, and the fixes from an adversarial review of the Django app
and the argument checker (several rounds of independent reviewers, each
finding reproduced before it was fixed). Several behavior changes in the
Django app, each marked below; the widest are that an inactive user is not
a caller and that `micromcp.django` needs Django 5.2 or later.

### Django
- **Behavior change:** `permission_required` asks `user.has_perms` (through
  `sync_to_async`), as Django's own decorator does on a sync view, never
  `ahas_perms` (which Django's decorator uses on an async view).
  Django's async check skips an authentication backend with no `ahas_perm`,
  so a sync-only backend that refuses by raising `PermissionDenied` was
  passed over and the next backend granted; it now refuses.
- **Widgets see the caller as `request.user`.** A view that
  `micromcp.apps.django.django_routes` serves to an MCP Apps widget saw
  `request.user` as anonymous under the app (the request carries no session
  cookie), so `@login_required`, `@permission_required`,
  `LoginRequiredMiddleware` and `{{ user }}` never saw the MCP caller. Under
  `micromcp.django` the caller is now `request.user` and what
  `request.auser()` returns. A principal of any other kind leaves it
  anonymous, as before; `request.mcp_principal` is unchanged.
- **New: `micromcp.django.widget_routes(prefixes)`**, the same route tool
  registered on the app's `mcp` and guarded by `login_required` unless
  `guards=` says otherwise; `guards=()` opens it, and `micromcp.W001` names it.
  It serves GET only unless `methods=` names more (`("GET", "POST")`): a
  client without MCP Apps may let its model call an app-only tool.
  `micromcp.apps.django.django_routes` takes the same `methods=` (all five by
  default, as before).
  `docs/django.md` has a new section, "Widgets (MCP Apps)".
- Django's redirect to sign in (to `settings.LOGIN_URL` with `next=`, as
  `login_required`, `permission_required` and `LoginRequiredMiddleware` write
  it, on this host or on LOGIN_URL's own, paths compared percent-decoded)
  is answered `401` for an
  anonymous caller and `403` for a signed-in one, instead of followed
  (usually to a `404`, since the login page is outside the served prefixes).
  Any other redirect to the login page is followed as before, and LOGIN_URL
  is resolved only when a redirect happens.
- `docs/django.md` says what the route lets a caller do: act as the user on
  every view under the prefixes, with the methods it serves and CSRF off,
  from any client that calls it (app-only is a label hosts honor, not a
  check). A streamed response is answered `502`, not read: it could hold a
  worker thread forever. A relative redirect is resolved against the path
  as the caller wrote it, still encoded.
- **Behavior change: Django 5.2 or later.** The `django` extra and the test
  group require `django>=5.2`, the oldest Django still supported, and
  importing `micromcp.django` on an older one raises `ImproperlyConfigured`
  naming the version it needs (it raised `ImportError` for
  `login_not_required` on 4.2 to 5.0, and the async view of
  `micromcp.contrib.django` never worked on 4.2). CI's Python 3.11 leg
  installs Django 5.2 (Django 6 needs Python 3.12), so the Django suites
  run on 5.2 as well as on the newest release, except what needs Django 6's
  tasks framework (all of `test_django_tasks`, and everything on `jobs` in
  `test_django_app`), which skips there.
- The Django Ninja section of `docs/django.md`: its HTTP API now takes the
  same `OrderFilter` schema as the tool (`filters: Query[OrderFilter]`), so
  both refuse a `limit` over 100. As first written, the endpoint took a bare
  `limit` with no bound.
- **Security, in the guide:** the django-oauth-toolkit recipe in
  `docs/django.md`, "Logging in with OAuth", is corrected. Projects that
  followed it should update:
  - Remove `oauth2_provider.middleware.OAuth2TokenMiddleware` and
    `oauth2_provider.backends.OAuth2Backend`. With that backend, Django's
    login form turned any valid bearer token, of any scope, into a session
    that outlived the token.
  - The `AUTHENTICATE` callable now requires the token's RFC 8707 `resource`
    to be `resource_metadata["resource"]` and nothing else. Tokens issued
    with no resource, or for the site root, were accepted. A client that
    does not send `resource` is now refused, and so is a token issued for
    this server and another.
  - The callable answers `error="invalid_token"` for an unknown, expired or
    malformed token, where it gave a bare `401` or fell back to the session
    cookie, and `401` where a malformed query string gave `500`.

  `tests/test_django_oauth.py` (default suite) runs the recipe, read from
  the page, against django-oauth-toolkit in process under WSGI and ASGI;
  django-oauth-toolkit joins the `test` dependency group. What the recipe
  does not cover is listed in `docs/design/hardening.md`.
- **Tools beside an existing API, in the guide.** `docs/django.md` has a new
  section for projects with a Django Ninja API: the tool and the endpoint
  share the schema classes and one function, and the tool states its own
  access rule, with a table from Ninja's auth to guards. No adapter
  registers the operations themselves; `docs/design/django.md`, section 13,
  says why. `tests/test_django_ninja_tools.py` (default suite) runs the
  section's code as printed; django-ninja joins the `test` dependency
  group.
- **Behavior change: an inactive user is not a caller.** A user with
  `is_active` false, resolved from a token issued before the account was
  disabled or returned by `AUTHENTICATE`, was a caller: it passed
  `LOGIN_REQUIRED`, `login_required`, `staff_required` and
  `superuser_required`. It is now anonymous, as Django's own login treats it.
  `get_user` in a queue worker still does not recheck it.
- **`ATOMIC_REQUESTS` no longer makes every request a `500`.** Django refuses
  it on an async view; the endpoint is now marked non-atomic for every
  database. A handler that needs a transaction opens one itself.
- **The caller is looked up after the request's own checks.** `AUTHENTICATE`
  (or the session or token lookup behind `request.user`) ran before the
  Origin, Content-Type and JSON checks, so a request the server refused anyway
  still cost a lookup. The app's servers are now built with `authenticate=`
  reading the request being served, and the lookup happens where the server
  authenticates; notifications need none.
- `AUTHENTICATE` given as an object with `async def __call__` is awaited; it
  was called as a sync function, and every request was a `500`.
- A `SECRET_KEY_FALLBACKS` entry shorter than 32 bytes is skipped when
  verifying task IDs (none was ever signed with it); it made every task call
  a `500`.
- **Behavior change (checks):** `micromcp.E004` accepts a subclass of
  `AuthenticationMiddleware`, and is an error only when `MIDDLEWARE` holds
  nothing but Django's own middleware. With middleware of the project's or a
  third party's, which may set `request.user`, it is the new warning
  `micromcp.W003`, naming them.
- **Behavior change:** a view's server reads only the request that view is
  answering. A handler that drives another view's server in process
  (`.server.handle(...)`, `get_server().handle(...)`, from async or sync
  handlers or in-process tasks) does not lend it its request, rules or
  user: that server sees an anonymous caller, and answers `401` when its
  view requires login. A server mounted outside its view behaves the same.
  The request's own server, called again in process from its handler, is
  that request's caller until the view returns (0.5.2 answered such a call
  as anonymous). Work that outlives the view (an in-process task, a
  coroutine or thread carrying its context) is anonymous when it calls that
  server, as in 0.5.2. Under ASGI a streamed call's view returns once its
  response has started, while the handler is still running: an in-process
  call the handler makes after that point is anonymous, so which one it
  gets depends on when it calls. A streamed body may never be read (a
  disconnect, a middleware replacing the response), so the caller cannot
  last as long as the body.
- **Behavior change:** a user whose `pk` is None (an `AUTHENTICATE`
  returning an unsaved `User(...)`) is anonymous, with a warning on
  `micromcp.django` (once per process, so clients cannot flood the log).
  Every such user had the same identity and could read the others' tasks.
- **Behavior change:** under Django's WSGI handler the server's `timeout`
  (`SERVER["timeout"]`, 300 s by default) ends a call still waiting in
  asyncio when it runs out: the call is cancelled (a buffered stream is
  closed), the error is logged, and the answer is `500`/`-32603`. Nothing
  bounded such a call before. A call inside the async ORM or `sync_to_async`
  is answered only when that code returns, and a sync handler, answered at
  the timeout, keeps its worker thread until it returns: the web server's
  timeout remains the real bound. `JOBS["wait"]` must be below the server's
  `timeout`, or a waiting call is answered `500`. Under ASGI micromcp sets
  no bound on a call.
- Under the WSGI handler, a streamed tool that raises `Unauthorized` before
  its first frame is answered with that status and challenge, as under
  ASGI; it was a `200` stream.
- `AUTHENTICATE` may return `request.user` itself, or lazy objects nested
  up to 8 deep: a lazy user is evaluated on a thread. It was a `500`.
- System checks raise only a `SystemExit` from a module they import (a
  middleware, `AUTHENTICATE`), as Django's own import of it does: a
  MIDDLEWARE entry that is not a str, or a module that raises anything else
  on import, is reported under `W003` as an entry that could not be
  examined. `E003` asks the same rule that signs the task IDs, so it reports
  exactly the `SECRET_KEY`s that cannot sign them: empty or missing, shorter
  than 32 bytes, neither a str nor bytes (an int passed), or a str UTF-8
  cannot encode. Any other exception in a check is the new error
  `micromcp.E005`, naming the check and the exception class. A non-str
  `ROOT_URLCONF` no longer makes the settings checks raise.
- **Behavior change (checks):** `E001` refuses an `MCP` `name` or `version`
  that is not a str, and a `SERVER` `timeout` that is not None or a finite
  number of seconds (`"x"` or `-1` made every request under the WSGI handler
  a `500`).
- `micromcp.django.db_guard(fn)`: a sync guard that queries the database,
  run as Django runs sync code for an async view. Guards run on the event
  loop, where a sync query raises and so denied everyone. `fn` returns a
  bool, or None for no; anything else (a QuerySet, an awaitable, a
  generator) makes the guard raise, so it denies and the server logs it:
  write `.exists()`. A generator function, an async one, or an `async def`
  (also inside `functools.partial`) is a `TypeError` when wrapped; an
  object whose `__call__` is one is refused when it runs.
- A body refused by Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` is answered `413`
  naming that limit, not the server's `max_body`.
- Under the WSGI handler, a streamed (`Context`) reply no longer makes
  Django warn that it must consume an async iterator.

### Core
- `mcp.tool(input_schema=...)`: a tool whose input schema is given instead
  of derived from the signature; its arguments arrive as the JSON the client
  sent. It is deep-copied and published as given, its `$ref`s resolve from
  its root, and its `pattern`s are published but not enforced (its handler
  validates, and such patterns are often Rust or ECMAScript syntax). A
  property named as a parameter the handler gets by injection or from
  `functools.partial` is refused at registration. Its root may also be
  typed `["object"]`, or be a `$ref` to an object schema (a pydantic
  recursive model's). For a handler without `**kwargs` the schema must list
  only the handler's parameters and every one without a default (a
  `TypeError` at registration otherwise), and a call naming anything it does
  not list is refused as "unexpected", even when the schema leaves
  `additionalProperties` open, so a client cannot set a keyword the schema
  left out on purpose. The names listed are those of the root's
  `properties` and `required`, and of what it composes at that level
  (through `$ref`s): `allOf`, `anyOf`, `oneOf`, `then`/`else`,
  `dependentSchemas`, `dependentRequired` and draft-07 `dependencies`; a
  parameter that a `patternProperties` pattern matches is listed too. A
  name under `if` or `not` is a test, not a declaration, and a property
  whose schema is `false` is not listed: no value may carry it.
- The worker pool frees a slot before it resolves the job's future. A
  waiter that submitted again at once (a check that went to the pool, then
  its conversion) found the pool full with nothing running, and the call was
  answered `503` "server busy". After `close()` a job still running no
  longer corrupts the pool's count, and a pool forked while busy no longer
  answers `503` to every call in the child.
- **Behavior change: how much work a check does, and where.** 0.5.2 tried
  every `anyOf`/`oneOf` alternative to the bottom, so two recursive models
  (what pydantic publishes for `Optional[Union[A, B]]`) cost 2^depth: a
  459-byte body took 3.7 million checks, on the event loop. Now each
  subschema runs its cheap keywords first (`type`, `const`, `enum`, bounds,
  lengths, `required`, the closed-object name check), then the subschemas
  for the same value, then an object's scalar properties before its arrays
  and objects, so a union branch whose `kind` does not match fails before it
  descends. A verdict for an array or object against a `$ref` target is kept
  for the rest of the check when it took at least 32 visits to reach (a
  cheaper one is recomputed), up to 100,000 per check. Work is bounded by a
  budget, 1,000,000 visits plus the value's size times the schema's: a
  value over it is refused, "too complex to check" (0.5.2 had no bound). A
  check on the event loop (a body under `offload_bytes`) gets 50,000 visits;
  over that it is run again from the start on the worker pool, so a small
  body can now be answered `503` "server busy" when the pool is full.
  Argument conversion runs on the pool whenever the check did, and when it
  may check a `Union` member's schema to choose it, answering `503` when
  the pool is full (it ran on the event loop for every body in 0.5.2); an
  output check over the inline budget
  waits for a worker thread instead (the handler has already run). The
  budget does not count a `pattern` match, `enum`/`const`/`uniqueItems`
  comparisons or pydantic's validation, and these hold the interpreter lock
  on a worker thread too: the pool does not keep them off the event loop.
  The verdict never depends on the order; which failure is reported can
  differ from 0.5.2's.
- **Behavior change:** a value nested more than 64 levels deep is refused,
  "nested too deeply", wherever the check meets it, including inside an
  array with `uniqueItems`, an `enum` or a `const` (0.5.2 compared those
  with `json.dumps` at any depth); and 64 levels count the value only, no
  longer each `$ref`/`anyOf` on the way. A run of more than 64
  `$ref`/`anyOf`/`oneOf`/`allOf` with no value in between is refused at
  registration.
- **The checker never raises.** A schema `properties: {"x": true}` made
  every call a JSON-RPC 500; anything unexpected inside the checker now
  refuses the value, and is logged in one line, without a traceback.
- Boolean subschemas (`true`, `false`), `"type"` as a list, and `$ref` to
  `"#"` or any local JSON pointer (`#/definitions/...`, percent-decoded
  before it is split, RFC 6901) are supported.
- **Behavior change:** a `false` subschema is enforced (0.5.2 skipped it, so
  a forbidden value reached the handler), and keywords beside a `$ref` apply
  (JSON Schema 2020-12; 0.5.2 ignored them).
- **Behavior change:** a schema the checker could not apply is refused at
  registration (`TypeError`; `ValueError` for `output_schema=`), naming the
  keyword: an unresolvable `$ref`, an unknown type, a keyword value of the
  wrong kind, a self-reference with no value in between (found on any
  path), a run of more than 64 `$ref`/`anyOf`/`oneOf`/`allOf` with no value
  in between, a `$id` on a subschema. Such a schema used to register and
  then fail every call.
- **Behavior change:** every `pattern` of a derived schema (a parameter's,
  a pydantic model's fields included, with or without `runner=`), of a
  derived output schema and of `output_schema=` is compiled with Python's
  `re` at registration, and one it cannot compile (pydantic accepts Rust
  syntax such as `\p{L}`) is a `TypeError` (`ValueError` for
  `output_schema=`) naming where it is; it registered in 0.5.2, and every
  call was a 500. Patterns are enforced with `re.search`, as in 0.5.2.
- **Behavior change:** `output_schema=` is deep-copied at registration and
  published as given. Nested `$defs` are no longer hoisted (hoisting let a
  nested entry replace the root's entry of the same name). It is refused
  when a subschema the checker can reach, through a `$ref` to any pointer
  included, carries a keyword it does not enforce; an unreferenced `$defs`
  entry no longer counts.
- **Behavior change:** `uniqueItems`, `const` and `enum` use JSON equality:
  `[1, 1.0]` and `[[1], [1.0]]` repeat an item (0.5.2 compared `json.dumps`
  text), and `false` is not `0` inside an array or object
  (`{"const": [false, 2]}` accepted `[0, 2]`).
- **Behavior change:** `multipleOf` is exact for an integer multiple:
  `1e20` passed as a multiple of 3, and `1e300` of `10**20`. A float
  multiple is decided by the quotient as jsonschema does (`0.5` is a
  multiple of `0.1`). `minLength`, `maxLength`, `minItems` and `maxItems`
  accept an integral number such as `1.0`.
- An object schema with `patternProperties` (which this server publishes
  and does not enforce) no longer refuses the properties a `false`
  `additionalProperties` beside it would: which ones are additional depends
  on the patterns. 0.5.2 refused them.
- `uniqueItems` and `enum` key numbers by their canonical text, whose hash
  is randomized: 16,000 ints `1 + i * (2**61 - 1)` all collided (seconds,
  quadratic, on the event loop for a 64 KB body).
- A failure's text names at most five unexpected keys ("and N more"), also
  for a name an `input_schema=` does not list or one bound with
  `functools.partial`, cuts a
  name or a path segment at 64 characters, and the whole text at 1000:
  300,000 unknown keys made a 3.6 MB message. A result that fails its
  `outputSchema` names up to five of the handler's own unexpected keys to
  the client.
- **Behavior change: an error result is not held to the tool's
  `outputSchema`.** A tool with an output schema that returned
  `result(..., is_error=True)` had its error replaced by "result does not
  match its outputSchema". The error now reaches the client as returned.
- **Behavior change:** constraints in `Annotated[]` from pydantic or
  annotated-types (`PositiveInt`, `conint()`, `confloat()`, `constr()`,
  `conlist()`, `Field(ge=..., pattern=..., min_length=...)`,
  `Gt`/`Ge`/`Lt`/`Le`, `Interval`, `MultipleOf`, `MinLen`/`MaxLen`/`Len`,
  `StringConstraints`) on a parameter, a dataclass or TypedDict field, and
  through `Optional`, `Union`, `list`, `tuple`, `dict`, `NewType` and `type`
  aliases, and subclasses of these and an annotated-types `GroupedMetadata`
  (by what it yields), are published as JSON Schema keywords and enforced
  by the check;
  0.5.2 dropped them silently, so values they forbid are now refused, in
  input and in derived output schemas. `Strict...` types and `FiniteFloat`
  are accepted with no effect. A `Field()`'s `description` and `title`, and
  a `Doc()`, are published. Metadata that changes validation in a way JSON
  Schema cannot say (validators, `Predicate`, `Timezone`, `UUID4`,
  `FilePath` and the other path types, `Json[...]`, `Base64Str`,
  `WithJsonSchema`, `PlainSerializer`, `strip_whitespace`, `max_digits`, a
  length on a dict or on `bytes`, or metadata whose class is or derives from
  one of those packages' that this library does not know) is a `TypeError`
  at registration naming the parameter (and field)
  and the `Annotated[]` form: in 0.5.2 such a tool registered and the
  metadata was dropped.
- Prompt and resource-template arguments are coerced through `Annotated[]`:
  `Annotated[int, ...]` was passed on as the string. Their constraints are
  not applied, and their parameters' types no longer go through the tool
  schema derivation at registration.
- **Behavior change (security):** a keyword bound with `functools.partial`
  could be replaced by the client: through `prompts/get` (0.5.2 listed it
  as a prompt argument), and through `tools/call` when `**kwargs` or an
  `input_schema=` left the schema open (`partial(handler, db="prod-conn")`
  ran with the client's `db`). Such a keyword, `self`, and an injected
  `Principal`/`Context` parameter are now refused as "unexpected" whatever
  the schema says, for partials of partials and behind `functools.wraps`
  too; a prompt does not list them; and a resource template variable of
  such a name (which the URI's value set, or the injection replaced) is a
  `TypeError` at registration. A callable object that forwards `**kwargs`
  to a partial it holds is not covered.
- **Behavior change:** `Server(timeout=)` must be None or a finite number of
  seconds, 0 or more (0: no limit); `"x"`, `-1`, `True`, infinity and NaN
  are a `ValueError` at construction. They made every request under the WSGI
  handler a 500. A finite value above `threading.TIMEOUT_MAX` (about 292
  years) is still accepted, and still does.
- Derived schemas: a TypedDict or dataclass that refers to itself is
  published once in `$defs` (registration raised `RecursionError`), and so
  is one used in more than one place in a schema (each use was expanded
  again: a dataclass shared by two fields at each of 16 levels made 8 MB of
  schema and took 9 s to register). Two models' same-named inner classes
  keep a definition each (`Inner`, `Inner_2`), and so do two classes of
  one name from two modules (`a.Node` and `b.Node`), in input and output
  schemas; one used to replace the other.
- **Behavior change:** a TypedDict key marked `Required[]`/`NotRequired[]`
  gets its schema and is converted (any value passed before), and a
  dataclass's `InitVar` fields are arguments of an input schema (they were
  left out of a closed schema, so every call failed).
- **Behavior change:** converting a `Union` argument: a member pydantic
  refuses passes the value to the next member (0.5.2 failed the
  conversion), and a value no member takes is refused (0.5.2 handed the
  handler the raw JSON). Members are chosen under the conversion's budget.
- **Behavior change:** a `set`/`frozenset` argument in which more than 32
  members share one Python hash is refused at conversion. Python's hash of
  an int is predictable, and building such a set is quadratic. A set or
  dict inside a pydantic model is built by pydantic and not covered.
- Converting a `list[Literal[...]]` (or a Union with a Literal or Enum
  member) looks each element up in a table built once per type: it compared
  every element with every member (80,000 elements of a 1000-code Literal:
  21 s).
- A ready JSON Schema given to an elicitation form is vetted as a tool's is
  (`"minLength": "3"` is a `ValueError` when the question is made): the
  check failed inside and the question was asked again forever.
- **Behavior change:** a guard that returns a generator (written with
  `yield`, sync or async) denies: a generator is truthy, and it allowed
  everyone.
- Argument conversion that may check a `Union` member's schema to choose it
  starts on the worker pool. Started on the event loop, it could go over the
  inline budget partway through and be run again from the start on the
  pool, so a dataclass's `__post_init__`, a constructor or a pydantic
  validator that had already run ran a second time (3,208 calls for 2,192
  values). Such a call can now be answered `503` when the pool is full.
- `Annotated[]` metadata whose class derives from one of pydantic's or
  annotated-types' (SQLModel's `Field()` returns a `FieldInfo` subclass, or
  a subclass of `Gt`), and a `GroupedMetadata` of the user's own, was
  dropped silently: published as nothing and not enforced. It is now
  applied as the class it derives from, a `GroupedMetadata` by what it
  yields. **Behavior change:** one that derives from a class this library
  does not know (`annotated_types.BaseMetadata`, `Predicate`) is a
  `TypeError` at registration, as that class itself is.
- **Behavior change:** a length on `bytes` (`conbytes(max_length=...)`,
  `Annotated[bytes, MaxLen(...)]`, `Field(min_length=...)`) is a
  `TypeError` at registration. It was published as the JSON string's
  `maxLength` and counted characters, while the handler gets the string's
  UTF-8 bytes: `"é"` passed `max_length=1` as `b"\xc3\xa9"`.


## 0.5.2 — 2026-11-30

One fix to the library, found while making the tests independent of the
machine's speed, and a cleanup of the tests.

### Core
- **A task's slot is free before its end can be read.** An in-process task
  was recorded as ended and only then gave back its `max_tasks` slot, so a
  client that read `completed` (or `failed`, or `cancelled`) and started its
  next task at once could be refused with `503` "server busy" for a task it
  had just been told was over. The slot is now given back first.

### Tests
- More checks that depended on the machine's speed, in the task, ask, and
  queue suites, now wait for the thing they read or hold the moment open
  with an event. The slot fix above has a check that holds the task's final
  write open and starts the next task in that gap.
- **One suite per feature.** Tasks, asking the user, the queue runner, and
  `DjangoTasks` each had two overlapping suites, one by the implementer and
  one written from the design. Each pair is now one suite with each behavior
  checked once: about 10,600 lines of tests became about 6,600, and the
  default suite executes exactly the lines and branches of the library it
  did before (94%). `tests/README.md` says how suites here are written,
  including how they handle time.

## 0.5.1 — 2026-11-30

Tests only: the library is the same as 0.5.0.

### Tests
- **Checks that depended on the machine's speed no longer do.** One check
  in the Django app's suite failed in two of the three CI runs of 0.5.0: an
  in-process task "completed" only when it happened to finish before the
  request that started it returned, because the test gave each request an
  event loop of its own. It now runs on a loop that outlives the request,
  as under a real ASGI server, and the task waits on an event the test
  sets. A search for the same kind of fault, with the suites run on a
  deliberately starved machine, found more in `test_django_app.py`,
  `test_adapter_seams.py`, and `test_queue_runner.py`: upper bounds on
  wall-clock time, short waits a slow machine could outlast, and one token
  read after it had expired. Each is now a statement about order or cause,
  or a lower bound that follows from the code; deadlines that remain only
  guard against hanging. No change to the library.

## 0.5.0 — 2026-11-30

A Django app, and the three additions to the core it is built on.

- **`micromcp.django` (experimental):** micromcp as a Django app. The caller
  is Django's user, task tools run in Django's queue for every client, and
  system checks report a configuration that cannot work. Checked with a real
  OAuth login (django-oauth-toolkit) and a Claude.ai connector.
- **Core:** an adapter can supply the caller it has identified, a per-thread
  scope runs around work on the server's worker threads, and a queue runner
  can wait for a job's result.

From this release on, `main` is the last release and development happens on
the `dev` branch.

### Core
Three small seams for framework adapters (the contract is section 10 of
docs/design/django.md). With none of them used, every answer is unchanged.

- `prepare()` and `handle()` take `principal=`: the caller as an adapter has
  already identified it. `authenticate` is then not called for that request,
  and the value is used exactly as if it had returned it: an `Error` such as
  `Unauthorized(...)` is the answer, any other exception a logged 500, None an
  anonymous caller, anything else the principal. It also answers first for a
  refused protocol version, as `authenticate` does.
- The server option `thread_scope=`: a callable returning a context manager,
  entered and exited on the worker thread around every callable the server
  runs on its pools (sync handlers, sync generators, a sync `authenticate`,
  runner and blocking-store calls), also when the callable raises. For a
  framework's per-thread resources, such as database connections. Not a
  callable: `TypeError`.
- `QueueRunner(wait=)`, passed on by `DjangoTasks` and `CeleryTasks`: a
  client that cannot take a task (no Tasks extension declared, for a tool
  that is not `required`, or a 2025-era call) no longer has to get the
  function run in the web process. With `wait=` seconds its call is enqueued
  and the request polls for the result, answering as an inline call would,
  or with an `isError` result when the job is cancelled, lost, or still
  running after `wait` seconds (it is not stopped). Any `TaskRunner` with a
  `wait` attribute opts in. `wait=None`, the default, keeps today's inline
  run.

### Django app: micromcp.django (experimental)
`micromcp.django` is a Django app built on those seams and on
`micromcp.contrib.django` (docs/django.md; the design is
docs/design/django.md). It ships in the wheel, not in the one-file bundle,
and needs Django 5.2 or later (`jobs` needs 6.0).
- `INSTALLED_APPS = [..., "micromcp.django"]`, one `MICROMCP` setting, an
  `mcp.py` per app imported at startup, and `include("micromcp.django.urls")`
  for the endpoint (and the Server Card and RFC 9728 document when
  configured).
- The caller is Django's user (`request.user`, or a project's
  `AUTHENTICATE` callable): guards and `Principal` parameters get
  `{"sub": str(user.pk)}` with the user as `.user`. `LOGIN_REQUIRED`
  answers `401` with the challenge. Guards `login_required`,
  `staff_required`, `superuser_required`, `permission_required(...)`;
  `get_user` and `aget_user` find the user in the web process and in a
  queue worker.
- Sync handlers run with Django's connection hygiene
  (`close_old_connections()` around each call on a worker thread).
- `jobs` is a `DjangoTasks` with `wait=20.0`, so a client that cannot poll
  still gets a job run in a queue worker; the caller reaches the job as a
  plain dict.
- System checks `micromcp.E001`-`E004`, `W001` (`--deploy`), and `W002`.
- The view is CSRF-exempt (the server's Origin rule protects browser
  sessions) and marked `login_not_required` for `LoginRequiredMiddleware`.
- Checked with a real OAuth login: `tests/live/django_app.py` (opt-in,
  `live`) runs the app under gunicorn and under uvicorn with a queue worker,
  django-oauth-toolkit as the authorization server, and the `mcp` SDK's
  OAuth client; the `live` dependency group gains
  `django-oauth-toolkit>=3.4`. `examples/django_app_modal.py` deploys the
  same site for a hosted client, and a Claude.ai connector was checked
  against it by hand. The guide's OAuth section has the settings, and a
  small fetcher django-oauth-toolkit 3.4 needs to accept Claude.ai's client
  document.

## 0.4.0 — 2026-11-30

Long-running tools and questions to the user, both experimental, and a round
of conformance fixes.

- **Tasks:** a tool can run as a task the client polls, in process or on a
  queue (adapters for Django Tasks and Celery).
- **Asking the user:** a handler can ask a question in the middle of a call.
- **Conformance:** fixes found by running the official conformance suite and
  the `mcp`, FastMCP, and TypeScript clients against micromcp; those checks
  are now in the repository.

Three fixes change what 0.3.1 did, and are marked **Behavior change** below:
the answer to a handshake method sent in a 2026-07-28 envelope, the HTTP
status of errors sent to 2025-era clients, and the JSON-RPC code of
authorization errors (`401`/`403`, was `-32001`).

### Conformance
Found by running the official conformance suite
(`modelcontextprotocol/conformance` 0.2.0-alpha.12) against micromcp, by
differential testing against the Python and TypeScript SDK servers and
clients, and by a review against the 2026-07-28 specification.
`server-stateless` and every Tasks scenario this server's scope covers now
pass on both transports.
- **A handshake method inside a modern envelope is an unknown method.**
  `initialize` or `ping` sent with a well-formed 2026-07-28 envelope is
  answered `404` / `-32601`, as the transport requires of any method a server
  does not implement. It was `400` / `-32022` with a `data` that named the
  requested version as the supported one. A handshake-era client, which sends
  no envelope, is still refused with `-32022` and the version list.
  **Behavior change** for a client that matched on `-32022` here.
- **A `_meta` without the protocol version is `-32602`,** a malformed request,
  not `-32020`: with no body value there is nothing for the header to
  disagree with. The same for a null or non-string version.
- **Errors to 2025-era clients travel under `200`** (`legacy="stateless"`
  only). An unknown tool or method, a missing resource, a handler's own
  `Error`, and an internal error were sent under `400`/`404`/`500`; the 1.x
  Python client raises on any such status and its session dies, and the 1.x
  TypeScript client loses the error code. The reference servers answer that
  era under `200`, and so does this one now. A refused envelope (`400`), an
  authorization challenge (`401`/`403`), and a busy server (`503`) keep their
  status. **Behavior change** for anything that matched on those statuses.
- **Legacy `logging/setLevel` is acknowledged.** The 2025-era `initialize`
  advertises `logging`, and the method that capability includes was `-32601`.
- **`server/discover` lists only `2026-07-28`** with legacy serving on. It
  listed the 2025 versions too, which an enveloped request may not name.
- **An oversized body on WSGI is `413` again under waitress and wsgiref.**
  The reply carried `Connection: close`, a hop-by-hop header PEP 3333 forbids
  an application to send; those servers turned it into a `500`.
- **An error whose `id` could not be read has no `id` member,** instead of
  `"id": null`, which the schema does not allow and the TypeScript SDK does
  not parse as an error response.
- **Origin and Host refusals are `403` / `-32600`.** They carried `-32020`,
  which the schema defines as a `400`.
- **Only a JSON-RPC 2.0 message is accepted.** `{}`, `{"foo": 1}`, and a
  notification whose method is not a string were acknowledged with `202`; a
  request with no `jsonrpc` member, or `"1.0"`, was served. All are now
  `400` / `-32600`, and an empty body is `400` / `-32700`.
- **`prompts/get` checks what the handler returned,** as `tools/call` does: a
  message that is not `{role, content}` with a valid content block is a
  logged `500`, not sent on.
- **An integral float is an integer.** `5.0` for an `int` parameter, a
  `Literal[1]`, or an `IntEnum` was refused, though the published schema
  allows it (JSON Schema, and both SDKs, accept it). The handler receives an
  `int`. Booleans are still never numbers.
- **Schemas this server cannot honor are refused at registration:** an
  `output_schema` using a keyword the validator does not check (`not`,
  `if`, `propertyNames`, `contains`, `dependentRequired`, and others), which
  was silently unenforced; an input schema carrying `x-mcp-header`, which
  would oblige the server to check a header it does not read; and a
  parameter whose default is a pydantic `Field()`, which reached the handler
  as the `FieldInfo` object. Keywords beside `anyOf` are now applied too.
- **Skills frontmatter:** the plain values `<<` and `=`, and a tab inside a
  plain value, are refused (PyYAML refuses them, so a host could not load the
  file); quoted, they are fine.
- **Authorization errors carry `401` or `403` as their JSON-RPC code,**
  the HTTP status again, in place of `-32001` for both. `-32001` sits in the
  band the spec says new servers should not use, and the official SDK reads
  it as a request timeout; the spec says to put a server's own codes outside
  the JSON-RPC reserved range. New constant `FORBIDDEN`; `UNAUTHORIZED` is
  now `401`. The status, the `WWW-Authenticate` challenge, and everything a
  client acts on are unchanged. **Behavior change** for anything that
  matched on `-32001`.
- **`subscriptions/listen` on WSGI sends the acknowledgment.** A client that
  accepts SSE gets a finished `text/event-stream` body, the acknowledgment
  first and then the result, as the spec orders them; it was the JSON result
  alone. A JSON-only client still gets JSON.

### Tasks (experimental)
- **`task=` on `mcp.tool()`**: the Tasks extension
  (`io.modelcontextprotocol/tasks`, ext-tasks v0.2.3). A client that declares
  the extension on its request gets a task handle (`resultType: "task"`) and
  polls `tasks/get`; `tasks/cancel` and `tasks/update` are served too.
  `task=True` runs inline for other clients; `task="required"` refuses them
  with `-32021` under `400`. `server/discover` advertises the extension only
  when a task can be made (a store and an in-process task tool, or a runner
  tool); the legacy `initialize` does not, and 2025-era requests
  always run inline. Bad calls (unknown or hidden tool, bad arguments, auth,
  guards) are answered at once and never become tasks.
- How a run ends: a result, or an ordinary exception as `isError`, completes
  the task (the inline and task paths share one result tail, so they cannot
  answer differently); `micromcp.Error` fails it with that JSON-RPC error;
  `tasks/cancel` cancels it; `task_timeout` fails it with `-32603`.
- `Context` works unchanged in a task: a progress message becomes the task's
  `statusMessage`, log messages are dropped, and `cancelled` follows
  `tasks/cancel`. New: `ctx.task_id` and `ctx.set_status(message)`, safe from
  a sync handler's thread; store writes are spaced a second apart.
- **The task store is explicit**: server option `tasks=` (a `TaskStore`,
  such as `MemoryTaskStore()` for one process) is required when a tool has
  `task=` and no `runner=`; without it the server raises `ValueError` naming
  the tool. Nothing is made by default, so per-process memory under several
  workers is always a stated choice. A task tool registered after the server
  was built with no store makes no tasks: `task=True` runs inline (one error
  logged per tool), `task="required"` answers a declaring client with a
  logged `500`. Runner tools need no store; `tasks/*` are served when a store
  was given or a runner tool exists. Further server options
  `task_timeout=`, `task_result_ttl=`, `task_poll=`, `task_workers=` (a pool
  of its own for sync task handlers), `max_tasks=` (one more is `503`), and
  `task_owner=`. Tasks run on the server's loop (ASGI) or the background loop
  (WSGI, where `timeout=` does not apply); `close()` fails running tasks.
- Security: 256-bit task IDs; with `authenticate=`, a task is bound to its
  creator's `sub` (paired with `claims["iss"]`) or `task_owner(principal)`,
  and an unknown, expired, or another caller's task is one indistinguishable
  `-32602` "Task not found". The task methods bind `Mcp-Name` to
  `params.taskId`. Arguments are not stored, results count against
  `max_body`, and task IDs never reach the log above debug.
- `subscriptions/listen` checks `notifications.taskIds` (a list of strings;
  `-32021` without the extension) and acknowledges none of them.
- New constants `TASKS_EXT`, `MISSING_CAPABILITY`, `TASK_TIMEOUT`,
  `TASK_RESULT_TTL`, `TASK_POLL`, `TASK_WORKERS`, `MAX_TASKS`. Declaring
  `io.modelcontextprotocol/tasks` by hand in `MCP(extensions=...)` is refused.
- **Task runners**: `mcp.tool(task=..., runner=...)` hands a tool's tasks to
  a `TaskRunner` (`start`, `get`, `cancel`, all synchronous, called on the
  request pool) that runs them elsewhere; `start` returning `None` runs the
  call inline. The server keeps every check, the owner binding, and "Task not
  found"; `tasks/*` ask each runner, then the in-process store. A runner's
  tool receives its arguments as validated JSON values, unconverted, inline
  too, and may not take a `Context`. New public `tool_result(tool, value)`
  and `tool_error(text)` on the server build results exactly as an inline
  call would; inline calls, in-process tasks, and `tool_result` share one
  result tail.
- **`QueueRunner`, `TaskTokens`, `JobState`**: a `TaskRunner` for any job
  queue that can look a job up by its ID, in the standard library. A
  subclass supplies `enqueue(tool, job, kwargs)` and `lookup(tool, job,
  job_id) -> JobState | None` (optionally `stop`, `secrets`, `same_job`);
  `add(mcp, fn, job, required=False, **options)` registers the tool. Job
  states `queued`, `running`, `done`, `failed`, and `cancelled` map to MCP
  task states; a `lookup` that raises or answers an unknown state is logged
  and the task reads `working`, "status unavailable". The task ID is a
  `TaskTokens` token (HMAC-SHA256, `<body>.<signature>` in base64url) over
  the job ID, owner key, and tool, so no store is kept: `secret` (32 bytes
  or more, matching the official SDKs, or a list for rotation; the same for
  `DjangoTasks(secret=)`, whose default `SECRET_KEY` must be as long, and
  `CeleryTasks(secret=)`), `salt=`, `max_age=`; read in constant time, and
  never raising on a bad token.
- **`DjangoTasks`** (importable from `micromcp`; Django imported lazily), a
  `QueueRunner`: `@jobs.tool(mcp)` above Django 6.0's `@task` enqueues calls
  on the task's backend and reads results back by a signed task ID, with no
  store. New `secret=`; by default it signs with `SECRET_KEY` and also
  verifies with `SECRET_KEY_FALLBACKS`, read when first needed. A backend
  that cannot read results back runs calls inline. A failed Django task
  completes as `isError` naming only the exception class. It is a low-level
  adapter, as the Django views are, and not a Django app: nothing goes in
  `INSTALLED_APPS`, the caller comes from the server's `auth=` and not from
  `request.user`, and a job receives nothing about the caller.
- **`CeleryTasks`** (importable from `micromcp`; Celery imported lazily; the
  `celery` extra), a `QueueRunner`: `@jobs.tool(mcp)` above `@app.task` sends
  calls to Celery with `apply_async` and reads `AsyncResult` back by a signed
  task ID, with no store. An app with no result backend, or a task with
  `ignore_result`, runs calls inline. `tasks/cancel` revokes the job
  (`terminate=True` to stop a running one). A failed job completes as
  `isError` naming only the exception class.

### Asking the user (elicitation)
Design: `docs/design/ask.md`.
- **A secret generator:** `python -m micromcp secret` prints a fresh secret
  for `Server(secret=...)` or `CeleryTasks(secret=...)`, and
  `micromcp.new_secret()` returns one. Make it once and give every worker the
  same one; a too-short secret's error names the command.
- **`ctx.ask(message, fields)`**, `ctx.ask_url(message, url)`, and
  `ctx.ask_all(*questions)` (with `ask_sync`, `ask_url_sync`, and
  `ask_all_sync` for `def` handlers) put a question to the user and return an
  `Answer` (`action`, `accepted`/`declined`/`cancelled`, `content`,
  `answer["field"]`, `answer.get`). `fields` is a dict of field name to type,
  a `TypedDict` or dataclass, or a ready JSON Schema, limited to the flat form
  the specification allows; anything else is a `ValueError`. Accepted content
  is converted to the declared types. New public names `question`,
  `url_question`, `input_request` (raw `sampling/createMessage` and
  `roots/list` requests, which the specification deprecates), `Answer`, and
  `CannotAsk`.
- **In an ordinary call** (`tools/call`, `prompts/get`, `resources/read`),
  carried by Multi Round-Trip Requests: the server answers `resultType:
  "input_required"` with `inputRequests` and a `requestState`, and the
  handler runs again from the top when the client retries with
  `inputResponses`. **Code before an `ask` must have no side effects.** The
  server keeps nothing between rounds: `requestState` carries the answers,
  signed with `TaskTokens` and bound to the method, the target, a digest of
  the arguments, and the caller. Any state that fails is `-32602` "Invalid or
  expired requestState" under `400` (the reason at debug only); unusable
  answers are asked again. New server options `secret=` (required for
  questions outside a task; no generated default) and `ask_ttl=` (600 s), and
  constant `ASK_TTL`. A `requestState` is capped at `max_body // 2`.
- **In a task**, the handler waits instead: the task is `input_required` with
  its `inputRequests` on `tasks/get` until `tasks/update` answers them
  (partial answers allowed), then `working` again. Keys are unique over the
  task's life; `tasks/cancel` and `task_timeout` apply while it waits; a sync
  handler's thread blocks until the answer, the cancel, or the timeout, and
  is then returned to its pool.
- `ctx.can_ask` / `ctx.can_ask_url` say whether a question can reach the
  caller: a 2026-07-28 request whose client declared `elicitation` (URL mode,
  `sampling`, `roots` as needed), on a server that can carry it. Otherwise
  `ask` raises `CannotAsk`. Uncaught in an ordinary 2026-07-28 call it is
  answered `-32021` (`400`) naming the missing capability, as the
  specification requires; in a task or a 2025-era call it is the handler's
  failure. In an ordinary call on a server without `secret=`, asking is a
  logged `500`.
- **Store interface change** (`TaskStore`): `TASK_STATUSES` gains
  `input_required` (not terminal); `TaskRecord.input_requests`;
  `transition(..., input_requests=)` stores the questions on entering
  `input_required` and clears them on any other transition, and its `expect`
  may be a tuple of statuses; `set_message`, `request_cancel`, and
  `heartbeat` apply to `input_required` tasks too. The store conformance
  suite checks all of it. **Behavior change** for a custom store.
- **`TaskTokens` secrets must be at least 32 bytes** (they were 16).
  **Behavior change.**

### Tests
- **The external checks are part of the repository.** Three opt-in groups,
  left out of a plain `pytest` and each with a README:
  `tests/official` runs the official conformance suite (pinned,
  0.2.0-alpha.12) on ASGI and WSGI against a baseline of the scenarios that
  fail by design, and fails on a regression or on a baseline entry that has
  started to pass; `tests/clients` drives the `mcp` 2.3.0, FastMCP 4.2.6,
  `mcp` 1.30.0 and TypeScript `ext-tasks` 0.2.3 clients against micromcp
  servers; `tests/live` runs `CeleryTasks` and `DjangoTasks` against real web
  and worker processes. CI runs the first two on every push
  (`pytest -m official`, `-m clients`, `-m live`; dependency groups `clients`
  and `live`).

## 0.3.1 — 2026-11-17

Follows a correction to the 2026-07-28 schema: a tool call with bad
arguments is now answered with an `isError` result the model can read and
fix, rather than a `-32602` protocol error. **Behavior change** for clients
that matched on `-32602` for argument errors (see Core).

### Core
- **Behavior change:** a `tools/call` whose arguments fail the tool's schema or
  conversion is answered with a `200` result carrying `isError: true` and a
  message naming the problem (`Invalid arguments for tool add: a must be
  integer`), not a `400` with `-32602`. The 2026-07-28 schema was corrected to
  say so: argument errors are tool execution errors the model can read and
  correct, while `-32602` is for a call that is itself malformed (`arguments`
  not an object), which keeps it. The handler is still not called. A tool the
  caller may not use still answers `Unknown tool` whatever its arguments, and a
  `Context` tool with bad arguments answers one JSON result rather than a
  stream. Conversion failures keep their constant text, so validator detail
  stays in the server log. Legacy (2025-era) requests get the same `isError`.

## 0.3.0 — 2026-11-16

A security release. A November 2026 adversarial review found that an
`async def` guard let every caller in, that `allowed_hosts` accepted a
crafted Host value, and that a guard-hidden resource could shadow a visible
template; these and the review's other findings are fixed below, several
dating to 0.1.0. **Upgrade if you use async guards or `allowed_hosts`.** New
too: server instructions, Server Cards and identity metadata, Skills over
MCP, declared extensions, content-block helpers with annotations, and
`fallback=` for serving another app beside the MCP endpoint. **Behavior
change:** an unknown tool, prompt, or resource is now `400`/`-32602`, as the
spec says, not `404`/`-32601` (see Core).

### Security
- **An `async def` guard always allowed.** A guard's return value was judged
  without being awaited, and a coroutine is truthy, so any tool, resource,
  template, prompt, or skill guarded by a coroutine function was listed and
  callable by everyone. Guards may now be `async def` (or return any
  awaitable) and are awaited. Affects 0.2.0 and earlier.
- A guard-hidden tool that takes a `Context` streamed its answer (a `200`
  event stream) under `django_async_view` on Django's WSGI handler, which told
  it apart from a missing tool (`400`). A tool the caller may not use is never
  streamed.
- `path=` must start with `/`. `path="mcp"` could never match a request, so
  every request was a `404`, or, with `fallback=`, handed to the fallback with
  its bearer token.
- `allowed_hosts` admitted any Host of the form `<allowed>:<anything>`, such as
  `localhost:@evil.test`, and handed that value on (to `fallback=`, among
  others). A listed name now matches only alone or with a numeric port, and a
  Host holding a comma (two copies folded into one by a WSGI server) is never
  admitted; the endpoint, the Server Card, the RFC 9728 document, and the
  fallback all apply the same rule. Affects 0.2.0 and earlier.
- `fallback=` without `allowed_hosts` logs a warning: the endpoint's Origin
  check also shields it from DNS rebinding, but a rebinding page's plain GET
  carries no Origin, so only `allowed_hosts` protects what the fallback
  serves. The README example now sets it.
- Skills (#19): SKILL.md frontmatter could read one way to micromcp and
  another to a host's YAML parser, which hosts compare against the entry and
  bind approvals to. A lone CR (or NEL, U+2028, U+2029) splits a line for YAML
  but not for the server, so a skill could carry an `allowed-tools` or a
  different `name` that its entry did not show. Such characters, control
  characters, non-string keys (`true:`, `1:`), YAML 1.1 underscore numbers
  (`1.0_`, `1_:0`), surrogate escapes, and over-indented blank block lines
  are now refused; only spaces and tabs are trimmed.
- Skills: a frontmatter number too large for a float (it became `inf`)
  answered every `skills/list` with `500`; it is refused at registration.
  Registration no longer backtracks for seconds on long numeric-looking values
  or folds `>` blocks in quadratic time, and frontmatter is capped at 64 KiB.
  Names, prefixes, and file paths no longer accept a trailing newline. Files are
  counted and sized before they are read (a sparse 1 GiB file was read whole).
  A symlink to a dot-file or `__pycache__` inside the skill (which would have
  served, say, `.env`), two files differing only in case, and a path that is
  both a file and a directory are refused.
- In the single-file bundle (`build/micromcp.py`), the frontmatter parser read
  numbers with `registry.py`'s patterns, which share its names and came later
  in the file, so the bundle and the package could disagree about a skill's
  frontmatter. The names are now distinct, and `tools/bundle.py` refuses to
  build when two modules define the same top-level name.
- A guard-hidden resource or template shadowed a visible template matching
  the same URI: a read answered "Resource not found" where the template would
  have served it, which also let a caller map hidden URIs by probing. Reads
  now skip what the caller may not use and take the next match (a skill file,
  the exact resource, then templates by longest prefix); with nothing usable
  the most specific entry's guards still choose the answer, so a `401`
  sign-in challenge is kept. Affects 0.2.0 and earlier.
- A `Result` could set `resultType`, `ttlMs`, and `cacheScope` (an invalid
  negative `ttlMs`, or `cacheScope: public` on per-user data), and hand-written
  blocks were checked only for their required fields. A result now holds
  `content`, `structuredContent`, `isError`, and `_meta` only, and each block is
  checked as its helper builds it: field types, the `image/*` or `audio/*`
  type, valid base64, exactly one of `text` and `blob`, and `_meta` keys. A
  result that is not JSON is an in-band `isError`, as for a plain dict, rather
  than a `-32603`.
- Icons: a `data:` `src` must be a base64 image (`data:text/html` was
  accepted and published, before authentication, on the Server Card),
  `mimeType` must be `image/*`, and `sizes` no longer accept a trailing
  newline. An http(s) URL (`src`, `website_url`) may not carry user info
  (`https://good.example@evil.example` goes to `evil.example`).
- `lastModified` must be RFC 3339 with an offset (`fromisoformat` also took
  week dates and offset-less times JavaScript cannot read or reads as local
  time); a `datetime` without a timezone is refused.
- MCP Apps: an import-map key that is itself a path (`./`), or one only under
  `scopes`, no longer silences the warnings about paths a widget cannot load.
  A page holding a lone surrogate no longer crashes the size check (#22).
- `django_view`'s empty answers (a Server Card `304`) no longer carry Django's
  default `Content-Type: text/html`.
- CI: the workflow token is read-only by default, actions are pinned to
  commits, `twine` is pinned (it runs in the job whose build is published), and
  macOS runs its oldest and newest Python only, since macOS runners were
  starving and cancelling jobs.

### Core
- **Behavior change:** an unknown or guard-hidden tool (`tools/call`), prompt
  (`prompts/get`), or resource (`resources/read`) is answered `400` with
  `-32602`, as 2026-07-28 specifies (`Unknown tool: <name>`, `Unknown prompt:
  <name>`, `Resource not found` with `data.uri`). It used to be `404` with
  `-32601`, which the transport reserves for a method the server does not
  implement and which a client may read as an unsupported method. Hidden and
  missing entries still answer identically. A 2025-era request under
  `legacy="stateless"` gets `-32002` for a missing resource, the code its
  revision defined; unknown methods keep `404`/`-32601`. The dev host's
  unknown-tool reply to widgets matches.
- Log messages follow the request's `io.modelcontextprotocol/logLevel`, as
  2026-07-28 requires. A request without it gets no `notifications/message`
  (they used to go to every streaming call), one with it gets only messages
  at or above that level, and an unknown or null level is `-32602`.
  `Context.log()` raises `ValueError` for a level the spec does not define,
  and `ctx.log_level` reports what the client asked for. 2025-era requests
  under `legacy="stateless"` still get every message. New constants
  `META_LOG` and `LOG_LEVELS`.
- `MCP(..., title=, description=, website_url=, icons=)` publishes the spec's
  optional identity fields in `serverInfo` (every result's `_meta`, and
  `initialize` under `legacy="stateless"`); unset ones are left out.
  `MCP.server_info()` returns the object.
- `icons=` on `@mcp.tool`, `@mcp.resource` (templates too), and `@mcp.prompt`,
  published in listings. Icons are validated where they are defined: known
  keys only, `src` an http(s) URL or a base64 `data:` URI, `sizes` like
  `"48x48"` or `"any"`, `theme` `"light"` or `"dark"`.
- Server Cards (`io.modelcontextprotocol/server-card`):
  `server_card={"url", "name", "repository"}` on `Server` and `ASGIServer`
  serves a card at `<url>/server-card` as `application/mcp-server-card+json`,
  built from the registry (so it matches `serverInfo` and the versions
  served), checked at construction, answered before authentication, readable
  from any origin, cacheable, and revalidated by `ETag` with `304`. The
  Django adapters serve it too. New constants `SERVER_CARD`,
  `SERVER_CARD_MIME`, `SERVER_CARD_SCHEMA`. New suite `tests/test_identity.py`,
  which also validates cards against the extension's published JSON Schema
  (vendored in `tests/schemas/`); `conform.py` now sets every identity field
  and icon.
- Skills over MCP (`io.modelcontextprotocol/skills`): `mcp.skill(path_or_files,
  prefix=, guards=, replace=)` serves an Agent Skill as `skill://` resources
  and answers `skills/list`, `skills/get`, and `resources/directory/read`.
  Entries carry the verbatim frontmatter and a complete manifest with SHA-256
  digests and sizes; files are snapshotted at registration so served bytes
  always match them. Registration enforces the Agent Skills naming rules,
  the per-skill limits (512 files, 16 MiB), URI-safe file names, and no
  symlinks out of the directory. Frontmatter is read by a strict YAML subset
  that refuses constructs it does not support and plain values YAML 1.1 and
  1.2 parsers read differently, so the entry is what a host parses; the test
  suite cross-checks it against PyYAML. New module `micromcp.skills`, new
  constants `SKILLS_EXT`, `DIRECTORY_MIME`, `SKILL_MAX_FILES`,
  `SKILL_MAX_BYTES`, and new suite `tests/test_skills.py`.
- `MCP(..., extensions={identifier: settings})` declares extensions, published
  as `capabilities.extensions` in `server/discover` and in `initialize` under
  `legacy="stateless"`; a registered skill adds its own. MCP Apps widgets do
  not declare `io.modelcontextprotocol/ui` automatically.
- `MCP(name, version, instructions="...")` publishes server instructions:
  in the `server/discover` result, and in `initialize` under
  `legacy="stateless"`. Omitted when unset; a non-string is a `TypeError` at
  construction.
- Content-block helpers `text_content`, `image_content`, `audio_content`,
  and `resource_link`, beside `embedded_resource`. The media helpers take
  raw bytes and base64-encode them. All five take `annotations=`
  (audience, priority, lastModified), which are validated: unknown keys,
  out-of-range priority, and unparseable dates are refused.
- `@mcp.resource(annotations=...)`, published in resource and template
  listings.
- A tool that returns bare `bytes` is now an in-band `isError` naming the
  helpers. It used to send the bytes' Python repr as text.
- `result()` checks hand-written blocks more closely: image/audio `data`
  and `mimeType`, and resource-link `uri` and `name`, must be strings, and
  any `annotations` get the same validation as the helpers'.

- `fallback=` on `Server` (a WSGI app) and `ASGIServer` (an ASGI app) answers
  every path but the endpoint, so one process can serve `/mcp` and the plain
  URLs its tools return, such as rendered images. It requires `path=`. The
  request reaches it untouched; only `allowed_hosts` applies first (a refused
  or repeated Host never reaches it). The Server Card and the RFC 9728
  document stay micromcp's; on ASGI, WebSockets to other paths go to the
  fallback and the lifespan does not. New suite `tests/test_fallback.py`.

### MCP Apps
- A specifier the page's own import map resolves is no longer reported as a
  path a widget cannot load. A bundle that leaves `three` and `three/addons/`
  external, with `imports=` mapping both, drew a warning about
  `three/addons/controls/OrbitControls.js` although the map covers it.
- A widget whose page runs to a few hundred KB is warned about, with its size
  and that of its largest script. A host fetches a widget whole, in one
  `resources/read` result, and caches it per connector, so an inlined
  dependency is paid for in a way an ordinary web page's is not — a namespace
  import of a validation library, for one, can cost several hundred KB where
  named imports cost a few.

## 0.2.0 — 2026-09-16 (tagged; not yet on PyPI)

MCP Apps widgets, an OAuth token-validation helper, and the core fixes that
building them turned up. The core API is unchanged apart from a trimmed
`__all__`; everything new sits beside it. `micromcp.apps` is **experimental**
and may change in a minor release.

### Core
- Requests carrying `NaN`, `Infinity`, or a number that overflows to
  infinity are refused as parse errors (`400`/`-32700`). JSON has no such
  values, but Python's parser accepts them, so they used to reach handlers
  (a `NaN` timeout never expires; a `NaN` comparison is always false).
- `micromcp.__all__` is now the everyday API only: `MCP`, `Server`,
  `ASGIServer`, `Context`, `Principal`, `Error`, `Unauthorized`, `result`,
  `Result`, `embedded_resource`, `MCP_APP_MIME`, `django_view`,
  `django_async_view`. Protocol constants, error codes, tunable defaults, and
  `log` are still importable from `micromcp` by name (only
  `from micromcp import *` no longer brings them in) and are documented in
  the README's new "Constants" section.
- `@mcp.tool(visibility="app" | "model" | [...])` publishes
  `_meta.ui.visibility`; app-only tools are hidden from the model by the host
  and callable by the server's widgets. New suite `tests/test_ui.py`.
- `Unauthorized(error="insufficient_scope")` and the new
  `Unauthorized.insufficient_scope(scope)` answer `403`, as RFC 6750 and the
  MCP authorization spec ask for a token that lacks a scope; the other
  `Unauthorized` forms stay `401`.
- `micromcp.contrib.oauth.OAuth` validates tokens from an identity provider
  (`pip install "micromcp[oauth]"`, PyJWT 2.14+): discovery in the MCP
  clients' URL order with an exact issuer check; signature, issuer,
  audience, expiry, and not-before checks with asymmetric algorithms only;
  an async `authenticate`, so no request waits for a thread unless it needs
  the provider, and fetches from the provider are single-flight and bounded
  by `timeout`; keys refreshed in the background, unknown key ids forcing a
  refresh at most every 30 s; `503` rather than `401` (or `500`) when the
  provider is unreachable, slow, or answers something unusable;
  `requires()` guards and `check()` for the `403` step-up challenge, with
  `implies=` scope hierarchies; opaque tokens by introspection;
  `OAuth.static()` for development; `discover()` warnings for providers MCP
  clients cannot sign in with; and `metadata` for `resource_metadata=`.
  Not in the single-file bundle. New suites `tests/test_oauth.py` and
  `tests/test_oauth_sdk.py` (the official SDK client, end to end).
- `Unauthorized.status` is derived from `error`, so it can no longer
  disagree with the challenge; an authentication error answered while
  preparing a 2025-era request names that era in `MCP-Protocol-Version`.
- A streaming (`Context`) tool's response head waits up to a second for its
  first notification, so an `Error` raised at the tool's start, such as a
  `403 insufficient_scope` from a scope check, keeps its status and headers
  instead of travelling in-band. `begin_stream()`
  gives adapters the same; the Django async view uses it under ASGI.
- Several guards on one entry that raise `insufficient_scope` answer with a
  single `403` naming all their scopes, so a client steps up once.
- A request refused for its protocol version (`-32022`) is answered by
  `authenticate` first: an SDK client that falls back to the 2025 handshake
  after a failed modern probe sees the `401` or `503`, not a version error.

### MCP Apps: `micromcp.apps` (experimental)
- A subpackage imported only on request (`from micromcp.apps import ...`),
  built only on micromcp's public API (a test enforces this), and left out of
  `micromcp.__all__` and the single-file bundle.
- `Widget(name, body= | html=, scripts=, modules=, styles=, imports=, route=,
  fetch=, csp=, border=)` declares a widget once (`imports=` writes an import
  map, e.g. for three.js from a CDN). `@widget.tool(mcp, ...)` registers a
  tool that shows it, naming it in the tool's `_meta` (`ui.resourceUri` and
  the legacy `ui/resourceUri`) and publishing its `ui://` resource on first
  use; `widget.register(mcp)` and `widget.tool_meta` serve tools registered
  by hand. Assets are source text, `pathlib.Path`s (inlined), or https URLs
  (their origins declared in `csp.resourceDomains` automatically); scripts
  follow the body.
- `page()` builds a widget document with `BRIDGE_JS` inlined (MCP Apps
  2026-01-26 handshake, ping/teardown, theme, resize, `mcp.callTool`, and
  `mcp.fetch`, a `fetch()`-shaped tool-call transport wired into htmx 4 and
  fixi); `fragment(html, status=, context=)` returns HTML for the widget to
  swap in. The bridge ships as `bridge.js` in the package.
- HTML arguments (`fragment()`, `page()`, and `Widget`'s `body=`, `head=`,
  `html=`) take a str or any object whose class defines `__html__`, the
  markupsafe protocol (`SupportsHTML`): FastHTML components, htpy elements,
  `markupsafe.Markup`. Those escape text and attribute values, so a widget
  needs no hand-escaped f-strings. As in markupsafe, `__html__` wins over a
  str's own value. Output is normalized to an exact str, so a `Markup` body
  no longer escapes the page built around it.
- `tool_url(name, **args)` builds a `tool:` URL with percent-encoded
  arguments, so user text in a value can neither add arguments nor change
  others (an f-string URL lets `milk&role=admin` add one).
- Bundled widgets: `Widget(html=Path(...))` reads a complete page from a file
  (`body=` takes a path too), and `bridge=True` puts the bridge first in its
  head, with `route=`/`fetch=`, ahead of anything the page runs and carrying
  its own charset. A page that loads a relative URL, which a widget cannot
  fetch, is refused when the widget is built (`src`/`href`/`srcset`/
  `background` on loading elements, `srcdoc` and `<template>` content,
  `url()`/`image-set()`/`@import` in styles, import maps, preloads and
  prefetches); loads after a valid https `<base href>` pass, and `page()` is
  checked like `Widget`. A module whose own static `import` names a relative
  path or a bare specifier is refused too: with no origin and no bundler it
  would never run. Warnings, not refusals: relative paths inside a classic
  script (Vite 8's backtick strings included), a bundler's leftovers beside an
  `html=`/`body=`/`modules=` path (a hashed file or one in `assets/`), and
  another MCP Apps client beside micromcp's bridge. `escape_scripts=True`
  rewrites `</script` in inlined scripts and closes a `<!--` ... `<script`
  sequence with `//-->`, which makes Vue 3's development build usable; a page
  whose script would swallow the rest of it is refused. `BRIDGE_TYPES`
  declares `window.mcp` for TypeScript. `docs/apps.md` covers Vite (checked
  with 8.3), workers and WASM, vendored CSS that loads fonts, and Bun
  (checked with 1.4.0).
- Documentation, after agents reproduced it from scratch: `docs/apps.md` now
  carries a runnable server that shows a widget in the dev host (the dev host
  is a browser client, so it needs the server's `allowed_origins=`; without
  that every call failed with `-32020` and the section could not be
  followed), states the bridge API and that `await mcp.ready` comes first,
  gives the checks as a table of what is refused, what is warned about, and
  what to do, documents `csp=` as the dict of origin buckets it is (its
  previous example strings were all refused), and adds an esbuild recipe
  (checked with 0.28). Two claims were wrong and are corrected: fonts
  inlined as `data:` URLs are blocked by the default policy's `font-src`, so
  a vendored stylesheet belongs on its CDN, and Leaflet needs
  `L.Icon.Default.imagePath = ""` before its icons are pointed at data URLs.
- `Channel.broadcast(text, exclude=)` and `broadcast_json(value, exclude=)`
  leave one connection out, and a widget knows its own as
  `mcp.channel(name).id`. Without it, an action that both answered with a
  fragment and broadcast made the acting widget swap twice; the kanban example
  now swaps once and the other open boards still update.
- A widget whose `route=` names no tool on the server it is registered with is
  warned about when the host reads the widget — the first moment it can be
  known, since tools may be registered after the widget is built. It used to
  surface only as an `mcp-route` error in the frame.
- Four new examples, each a shape the docs describe and none of which existed:
  `mcp_app_bundled.py` (a Vite build plugged in), `mcp_app_charts.py` (a charting
  library from a CDN, an app-only tool for data, live events over a channel),
  `mcp_app_map.py` (Leaflet, a tile origin declared by hand, the model dropping
  markers into an open map), and `mcp_app_board.py` (no bundler at all: every
  click a tool call answered with `fragment()`, two boards kept in step). A test
  imports every example and fails if one stops building or starts warning.
- `examples/mcp_app_bundled.py`: the bundling recipe as a runnable file. Its
  `examples/bundled_ui/` is an ordinary Vite project whose build writes the two
  files the widget takes, with the logo inlined as a `data:` URL in both the
  module and the stylesheet; the build is committed, so the example runs
  without node installed. There was no bundled-widget example before, which is
  what readers of that section kept having to invent.
- Three example apps were built against the docs — a charts dashboard, a
  Leaflet map, and a server-rendered kanban board — and fixed what they hit.
  `mcp.callTool` forwards a `fragment(context=...)` update, which until now
  reached the model only when the widget went through `mcp.fetch`, so a
  bundled app got nothing. The dev host names a tool it cannot find instead
  of blaming `visibility=`. A word ending in `.js` is no longer read as a
  path (ECharts' `"Node.js"` drew a warning), and the paths in a warning are
  quoted, so a list of them reads as a list. `docs/apps.md` gains what the
  three apps had to discover for themselves: that `callTool` rejects when the
  call cannot be made and resolves with `isError` when the tool ran and
  failed, that a tool with no `visibility=` is callable by the widget too and
  that hiding one from the model is the host's doing rather than the wire's,
  that `csp=` takes an origin and never a URL template, that a sandboxed
  frame will not submit a `<form>` or evaluate an `hx-trigger` filter, how to
  swap pushed HTML so its `hx-*` attributes stay wired, that context updates
  from either path share one debounce, that a widget holding a channel is
  never "network idle", and how to call your own server from a script.
- A second pass of the same exercise, against the revised page: a font
  inlined as a `data:` URL is warned about (a host's `font-src` refuses it,
  which the docs knew and the library did not check), a run-time `import()`
  is told apart from an asset string so each carries its own remedy, an asset
  path without a leading `./` is seen, another vendor's MCP Apps client is
  recognised so its page is not told to add a second bridge, a build folder
  beside a server module is scanned again, and a refused relative URL names
  the remedy that fits: a split build, a vendored stylesheet, or an asset.
- A widget whose page carries no MCP Apps client at all is now warned about,
  since `window.mcp` would be undefined; a bundler's leftovers are also
  recognised when the hash holds no digit (Vite 8 writes `lazy-DuOUKcfe.js`)
  or the file is named like a worker; `Widget` with neither `body=` nor
  `html=` says so rather than complaining about both; and a relative URL in
  a stylesheet points at the CDN remedy that works.
- Model context: `fragment(context=)` and `mcp.setContext()` send
  `ui/update-model-context` (text plus data as a labeled JSON block);
  `mcp.say()` and `data-mcp-say` send `ui/message`.
- Channels: `Channel(mcp, name, guards=, wait=, idle=, max_queue=)` is a
  WebSocket-style channel between widgets and server code (`on_connect`,
  `on_message`, `on_disconnect`; `Connection.send`/`send_json`/`close`;
  `broadcast`/`broadcast_json`, thread-safe). In the widget,
  `mcp.channel(name)` and `mcp.WebSocket` follow the WebSocket API. Four
  shared app-only tools carry it, `channel_recv` being a long poll (20 s by
  default, verified in Claude); connections are bound to their principal,
  dropped when idle, and closed when too far behind.
- Django: `micromcp.apps.django.django_routes(mcp, prefixes=)` serves Django
  views to widgets in process (prefix-confined, redirects followed,
  hypermedia headers forwarded, JSON bodies); `set_mcp_context(response,
  text, data)`.
- `DEVHOST_HTML`, a development MCP Apps host page.
- Hardening from adversarial tests: channels cap queued bytes per connection
  (`max_bytes`, 16 MiB) and open connections per channel (`max_connections`,
  1000), sweep idle connections at most every second, ignore non-finite
  `wait` values, and close a connection whose `on_message` raises (logged,
  never echoed to the client). `Widget` refuses near-miss URLs instead of
  inlining them as source, URLs with credentials, and `csp=` entries that are
  not plain origins. `django_routes` refuses control characters and invalid
  UTF-8 in paths. The README warns against swapping user-authored HTML into a
  widget.
- Examples: `mcp_app_3d.py` (a shared three.js scene the model builds and
  the user selects in), `mcp_app_hypermedia.py` (todo widget rendered with
  FastHTML components by tools, and by Django views), `toolkit_lab.py` (nine
  self-testing toolkit variants and a model-context counter). Suite
  `tests/test_apps.py`.

## 0.1.0 — 2026-09-14 (tagged; not yet on PyPI)

First packaged release. Same public API as the original single file:
`from micromcp import MCP, Server, ASGIServer, Context, Principal`.

### Packaging
- `src/` layout, nine modules, hatchling build, Apache-2.0, Python 3.11+.
- Django adapters live in `micromcp.contrib.django` (still re-exported from
  `micromcp` for existing code).
- `tools/bundle.py` regenerates a single vendorable `micromcp.py`; CI
  regenerates it and runs every suite against it.
- The per-server tunables (`keepalive`, `cancel_grace`, `queue_size`,
  `offload_bytes`, `stream_budget`, `workers`, `timeout`, `max_body`) are
  constructor options; the module constants are only their defaults.

### Interop
- `subscriptions/listen` is accepted and closed gracefully (acknowledgment
  with an empty honored set, then a completion result carrying the
  subscription id) instead of answering 404 / `-32601`, which Go SDK 1.7
  clients treated as a failed connection.
- `legacy="stateless"` (off by default) serves 2025-era clients per request
  and without sessions, the posture the official SDKs call stateless legacy
  serving: `initialize` answered from the registry, initialized `202`,
  `ping`, unstamped results stamped with the era served, GET/DELETE `405`.
  `server/discover` and the `-32022` refusal then list both eras. Routing
  headers sent by a legacy client must agree with the body. Verified against
  the TypeScript SDK 2.0.0 client's default mode and the Python client's
  `mode="legacy"`. `2025-03-26` is not served (it mandated batch arrays).
- A posted JSON-RPC response is acknowledged with `202`; a null envelope
  claim routes modern; SSE requires an explicit, non-`q=0`
  `text/event-stream` in `Accept` (parsed, not substring-matched); the
  `logging` capability is declared; legacy errors and streams name the era
  served and a legacy `-32601` travels under `200`; the envelope ladder's
  `-32022` lists modern revisions only; a hidden tool answers like an
  unknown one; WSGI-folded duplicates of `Authorization`/`Host`/`Origin` are
  refused.
- `ctx.client_info` exposes the envelope's client identity.

### Auth
- `Unauthorized` (raise from `authenticate` or a handler) answers `401` with
  a sanitized `WWW-Authenticate: Bearer` challenge; `Unauthorized.invalid()`
  is the `error="invalid_token"` form (raise it; an `Error` returned from
  `authenticate` is treated as raised, never as a principal). Guards may raise
  it. `resource_metadata=` serves the RFC 9728 document at
  `/.well-known/oauth-protected-resource[<path>]` (GET/HEAD/OPTIONS, CORS `*`,
  honoring `allowed_hosts`) and supplies the challenge URL, derived from the
  document's `resource` rather than from `Host`, and the document is served
  at exactly that derived path (`well_known_path`; HEAD supported, honest
  `Allow`, CORS on every answer). Challenge parameters and every `Error`
  header are reduced to printable ASCII and refused when over-long;
  exceptions are never mutated; `authenticate` returning an exception class
  is refused. Error replies can carry response headers; a 401 raised after an
  SSE stream opened is delivered in-band and logged.

### UI apps
- `meta=` on tools, resources, templates, and prompts is validated at
  registration (JSON, valid `_meta` keys, no reserved prefixes) and published
  as `_meta`, detached from the caller's dict.
- `result(content, structured=, is_error=, meta=)` is the explicit way to
  return a finished tool result; blocks are checked against the five content
  types and reserved `_meta` keys are refused. Plain dicts are always data.
- `embedded_resource()` validates text/blob and defaults to
  `text/html;profile=mcp-app`; `ui://` resources default to that profile and
  registration warns when they carry guards or template parameters.
- `ctx.request_meta` / `ctx.client_capabilities` expose the request's `_meta`.
- Verified rendering as an MCP App in the Claude desktop chat;
  `examples/mcp_app_modal.py` is a spec-2026-01-26 widget with a sender check,
  DOM-only rendering, error handling, theme, and ResizeObserver sizing.

### Hardening (three rounds of adversarial review, 2026-09-13)
- Principal/Context detection is structural and fail-closed: works through
  Optional, Union, Annotated, PEP 695 aliases, callable instances, partials;
  unresolvable marker-looking annotations and marker subclasses are refused.
- Guards apply to resources, prompts, and listings; denials are not-found.
- Arguments are validated against the published schema (constraints
  included, `$defs` namespaced per parameter) and converted to the declared
  Python types before the handler runs; outputs are validated against
  `outputSchema`. Validation happens before any response byte is committed.
- Transport: envelope validation, notifications acknowledged with 202,
  duplicate-header rejection, body limits with 413-before-read, Content-Type,
  Host, CORS, Accept handling, constant error text outside `tools/call`.
- Runtime: per-server daemon thread pools that are fork-aware and refuse with
  503 when full; a separate lane for `authenticate`; WSGI `timeout`; SSE
  backpressure, keepalives, per-call byte budget, cooperative cancellation
  via `ctx.cancelled`.
