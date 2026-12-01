# The Django app: `micromcp.django`

Status: design, 2026-11-30. Experimental when it ships.

`micromcp.contrib.django` is a set of adapters: a view around a server, and
Django Tasks as a task runner. It leaves identity, threads, and the queue as
micromcp does them. This document specifies the layer above it, a Django app
that does those things the way Django does.

## 1. Goals

1. **The caller is Django's user.** Whoever Django's middleware (or a
   project's own function) says the request is from is the principal that
   guards, handlers, and tasks see.
2. **Handlers run under Django's rules.** Code on a worker thread gets the
   database-connection hygiene a request gets. Async handlers run where
   Django's async ORM expects to run.
3. **Task tools go through the queue.** A job runs in a queue worker, for a
   client that polls and for one that cannot. Running a job in the web
   process is something a project chooses, not a fallback.
4. **A job knows who asked.** The caller crosses the queue as data.
5. **Mistakes show at startup.** System checks report a configuration that
   cannot work, and one that is open to anonymous callers.
6. **It is a Django app.** `INSTALLED_APPS`, one settings entry, an
   autodiscovered `mcp.py` per app, a URL include.

Not goals: models, migrations, an admin, token storage, being an OAuth
authorization server, more than one MCP server per project (use `make_view`
for a second one).

## 2. What a project writes

```python
# settings.py
INSTALLED_APPS = [..., "micromcp.django"]
MICROMCP = {
    "MCP": {"name": "reports", "version": "1.2.0"},
    "LOGIN_REQUIRED": True,
}

# urls.py
urlpatterns = [..., path("", include("micromcp.django.urls"))]   # serves /mcp

# reports/mcp.py            (imported at startup, as admin.py is)
from django.tasks import task
from micromcp import Principal
from micromcp.django import mcp, jobs, get_user, permission_required

@mcp.tool(guards=[permission_required("reports.view_report")])
def list_reports(who: Principal) -> list[dict]:
    return [r.as_dict() for r in Report.objects.filter(owner=who.user)]

@jobs.tool(mcp)
@task
def build_report(account: int, who: Principal) -> dict:
    user = get_user(who)                 # works in the queue worker too
    ...
```

## 3. Package layout

`src/micromcp/django/`, a subpackage shipped in the wheel and left out of the
one-file bundle, as `micromcp.apps` is. It uses micromcp's public API and the
seams of section 10, nothing private.

| module | holds |
|---|---|
| `__init__.py` | the public names (below); `mcp` and `jobs` are built on first access (module `__getattr__`), so importing the package needs configured settings only when one of them is used |
| `apps.py` | `MicromcpConfig`: `name = "micromcp.django"`, `label = "micromcp"`; `ready()` autodiscovers `mcp` modules and registers the checks |
| `conf.py` | reading and validating `settings.MICROMCP` |
| `views.py` | `make_view`, and `view`, the default endpoint |
| `urls.py` | `app_name = "micromcp"`; the endpoint (name `endpoint`) and the documents the server answers |
| `auth.py` | the principal, `get_user`, `aget_user`, the guards |
| `checks.py` | the system checks |
| `ninja.py` | `expose`: Django Ninja operations as tools (section 14); imported only by a project that uses it |

Public names of `micromcp.django`: `mcp`, `jobs`, `view`, `make_view`,
`get_server`, `get_user`, `aget_user`, `login_required`, `staff_required`,
`superuser_required`, `permission_required`, `db_guard`.

Django 5.2 or later. `jobs` needs Django 6.0 (`django.tasks`); on an older
Django, touching `jobs` raises `ImproperlyConfigured` saying so, and
everything else works.

## 4. Settings

One dict, `settings.MICROMCP`; every key is optional.

| key | default | meaning |
|---|---|---|
| `"MCP"` | `{}` | keyword arguments for `MCP(...)`. `name` defaults to the first component of `ROOT_URLCONF` |
| `"SERVER"` | `{}` | keyword arguments for the server (`allowed_origins`, `legacy`, `resource_metadata`, `max_body`, ...). `authenticate`, `thread_scope`, `path`, and `fallback` are set by the app and refused here |
| `"JOBS"` | `{"wait": 20.0}` | keyword arguments for the default `DjangoTasks` (`wait`, `max_age`, `secret`, `salt`); given keys replace the defaults one by one |
| `"LOGIN_REQUIRED"` | `False` | refuse a request with no authenticated user (`401`) |
| `"AUTHENTICATE"` | `None` | a callable, or a dotted path to one, `(request) -> user or None`; replaces `request.user` as the source of the caller |
| `"PATH"` | `"mcp"` | the route `micromcp.django.urls` serves, relative to its include |

An unknown key, a value of the wrong type, or one of the refused `SERVER`
keys is system check `E001`, and the same message is the
`ImproperlyConfigured` raised when the setting is first used
(`get_server()`, `mcp`, `jobs`, a request). Importing
`micromcp.django.urls` never raises for a bad setting (it routes the default
`PATH` then), so `manage.py check` reports the error instead of failing on
the URLconf. In a project whose `mcp.py` modules use `mcp`, that first use
is at startup, so a bad setting stops `django.setup()` with the message
before any check runs; either way the project cannot start unnoticed.

## 5. The registry and autodiscovery

`micromcp.django.mcp` is one `MCP`, built on first access from
`MICROMCP["MCP"]`. `micromcp.django.jobs` is one `DjangoTasks`, built on
first access from `MICROMCP["JOBS"]`. They are real objects, not proxies:
`from micromcp.django import mcp` binds the `MCP` itself. Each is an
instance of a thin subclass, which records what the system checks need
(which entries have guards, which task each tool runs).

`MicromcpConfig.ready()` calls `autodiscover_modules("mcp")`, so each
installed app's `mcp.py` is imported at startup, in `INSTALLED_APPS` order.
An import error in one propagates, as it does for `admin.py`.

`get_server()` returns the app's one server, an `ASGIServer`, built on first
use from `mcp`, `MICROMCP["SERVER"]`, and the app's own options: the
thread scope of section 8, and `path=` as in section 6. `task_owner` is left
at its default, which reads the principal's `sub`. Building is thread-safe
and happens once per process. A project that sets
`MICROMCP["SERVER"]["tasks"]` (an in-process store) gets what it asked for;
the app neither sets nor refuses it. Such tasks need Django's ASGI handler:
under the WSGI handler the request's loop ends with the request, and a task
running on it ends too, as the README says of `django_async_view`.

## 6. The view and the URLs

`make_view(mcp, *, login_required=False, authenticate=None, **server_options)`
returns the view for any `MCP`: an `async def`, CSRF-exempt, that serves the
endpoint with the identity rules of section 7 and the thread scope of
section 8. `view` is `make_view` applied to the app's `mcp` and settings, on
first request.

One code path serves both of Django's handlers. The view drives an
`ASGIServer` through its public step methods (`document`, `prepare`,
`wants_stream`, `begin_stream` / `frames`, `respond`, `extra_headers`,
`stream_headers`), as `django_async_view` does.

- Under Django's ASGI handler, a `Context` tool streams as a
  `StreamingHttpResponse` of SSE frames.
- Under Django's WSGI handler, Django runs the view on a loop that lasts one
  request, with the ORM's thread-sensitive code on the request's own thread.
  A stream arrives as one buffered response. The view applies the server's
  `timeout` with `asyncio.wait_for`: a call still waiting in asyncio when it
  runs out is cancelled (a buffered stream is closed), the error is logged,
  and the answer is `500` / `-32603`. `wait_for` waits for the cancelled
  work to end, so a call inside the async ORM or `sync_to_async` (which
  asgiref cancels only when the function returns), or one that ignores
  cancellation, is answered only when it ends. A sync handler is answered
  at the timeout but keeps its worker thread until it returns, so such
  calls can fill the pool (`503` for the others). The web server's own
  timeout is the real bound. A stronger one is not attempted: a thread
  cannot be stopped from outside. Under the ASGI handler micromcp sets no
  bound on a call.

The view is marked `login_not_required` (Django 5.1's decorator). With
Django's `LoginRequiredMiddleware` installed, an anonymous request would
otherwise be redirected to the login page before the view ran; an MCP client
needs the view's own `401` and challenge instead. Who may call is decided by
`LOGIN_REQUIRED` and the guards, not by that middleware.

A body over `DATA_UPLOAD_MAX_MEMORY_SIZE` (Django raises `RequestDataTooBig`
on reading it) is answered as the server answers any oversized body, before
the Origin and Content-Type checks. Django reads the body before the view
runs (under ASGI it spools it), so the limit that protects the server from a
large body is the web server's or proxy's.

CSRF: the view is exempt, because MCP clients are not browsers with forms.
What protects a logged-in browser session is the server's Origin rule, which
the app leaves on: a request that carries an `Origin` not in
`SERVER["allowed_origins"]` is refused with `403`, and by default none is
allowed. A test must show a cross-origin POST with a valid session cookie
refused.

`micromcp.django.urls` routes, all to `view`:

- `PATH` (default `mcp`), named `micromcp:endpoint`;
- the Server Card and the RFC 9728 protected-resource document, at the paths
  the server derives for that endpoint.

The server's `path=` is the endpoint's URL, `reverse("micromcp:endpoint")`.
A project that routes `view` itself, without the include, gets the endpoint
only, and the server is built with no `path=`.

## 7. Identity

**Who the caller is.** For each request the view resolves a user where the
server authenticates (the view builds the server with `authenticate=` reading
the request being served), so after the Origin, Content-Type and envelope
checks. The request is read only by the server the view is answering with:
the same server driven any other way, including in process from a handler
of another view, has no request (its caller is anonymous, and `401` when its
view requires login); driven again from its own handler, it is the same
request's caller until the view returns. Work the request starts that
outlives the view (an in-process task, a coroutine or thread carrying its
context, and a streamed handler still running while its body is sent under
ASGI) is no caller: the view closes what it put in the context when it
returns, for every response. A streamed body may never be read (a client
that disconnects, a middleware that replaces the response), so tying the
close to the body would leave it open.

1. With `AUTHENTICATE` set: what that callable returns for the request. A
   sync callable runs through `sync_to_async` (thread-sensitive); an async
   one is awaited. If it raises micromcp's `Unauthorized`, or another
   micromcp `Error`, that is the answer. Any other exception is a logged
   `500`.
2. Otherwise the user Django's middleware left on the request, read
   without a sync query on the event loop: `request.user` when a middleware
   has replaced it with a user (a token middleware such as
   django-oauth-toolkit's `OAuth2TokenMiddleware` sets `request.user` and
   `request._cached_user`, which `request.auser()` does not read); the
   value of `AuthenticationMiddleware`'s lazy `request.user` when it is
   already loaded, or `request._cached_user` when set; otherwise
   `await request.auser()`. A lazy `request.user` from another middleware,
   with no `auser`, is loaded through `sync_to_async`. A request with no
   `user` (no `AuthenticationMiddleware`) has none.

The app does not call `django.contrib.auth.authenticate()` itself: that
sends `user_login_failed` on every anonymous request. Token schemes belong
in `AUTHENTICATE`, which for an OAuth access token must check the scope and
the token's RFC 8707 `resource` (docs/django.md, "Logging in with OAuth",
step 5). A token middleware such as django-oauth-toolkit's
`OAuth2TokenMiddleware` checks neither, and its `OAuth2Backend` turns any
bearer token into a login session at Django's login form.

A user counts when it is not None, `user.is_authenticated`,
`getattr(user, "is_active", True)`, and saved (`user.pk` is not None).
Otherwise the caller is anonymous. An unsaved user would make `sub` "None",
one identity for every such user; it is anonymous, with a warning logged
once per process.

**The principal.** For a user that counts, a `dict` subclass holding
`{"sub": str(user.pk)}`, with the user itself as the attribute `.user`. For
an anonymous caller, `None`. So:

- the server's default task binding works unchanged (it reads `sub`);
- a guard or handler in the web process uses `who.user`;
- the principal is JSON, so it crosses a queue (section 9), where it arrives
  as a plain dict without `.user`.

**`LOGIN_REQUIRED`.** When true, an anonymous caller is answered `401` with
the `WWW-Authenticate: Bearer` challenge, exactly as when `authenticate`
raises `Unauthorized` (the challenge names the metadata document when
`SERVER["resource_metadata"]` is set). The refusal happens where the server
would authenticate, so a malformed request is still answered as malformed,
and an `OPTIONS` preflight needs no user.

**Guards.** For `guards=[...]` on tools, resources, and prompts:

- `login_required`: the principal is not None.
- `staff_required`, `superuser_required`: `who.user.is_staff`,
  `who.user.is_superuser` (and logged in).
- `permission_required(*perms)`: an async guard; true when the user has
  every permission (`await user.ahas_perms(perms)` where Django has it, else
  `has_perms` through `sync_to_async`). At least one permission is required,
  each a string; anything else is a `TypeError` at once.
- `db_guard(fn)`: a sync guard that queries the database, run through
  `sync_to_async`; truth is taken on that thread, and an awaitable it returns
  is awaited. An `async def`, async generator, or generator function (or
  an object whose `__call__` is one, through any `functools.partial`) is a
  `TypeError` at once; a returned generator or async generator is closed and
  the guard raises (denies, logged).
  It relies on Django's request handling for connection hygiene: on a
  server driven outside a Django view it runs on asgiref's one shared
  thread, whose connection is never closed; use an async guard there.

**`get_user(who)`** returns the user behind a principal, in the web process
(`who.user`) or in a queue worker (a query by primary key, `who["sub"]`).
`None` for `None`. A user deleted since raises the model's `DoesNotExist`.
`aget_user` is the async form. Neither checks `is_active`: the call was
authorized when it was made, and a job that must check again does so.

## 8. Where handlers run

- **Async handlers** are awaited in the view's own task, so Django's async
  ORM runs as in any async view.
- **Sync handlers** run on the server's worker pool, which Django does not
  manage. The app builds the server with `thread_scope=` (section 10.2) set
  to a scope that calls `django.db.close_old_connections()` on entry and on
  exit, the pattern Channels' `database_sync_to_async` uses. A worker thread
  therefore never serves a call on a connection that is past
  `CONN_MAX_AGE` or broken, and does not keep such a connection afterward.
  A healthy connection within `CONN_MAX_AGE` stays with its thread, as it
  does for a request thread.

Thread-local request state (the active language, the timezone) is not copied
to a worker thread. A handler that needs it activates it.

## 9. Tasks

`jobs.tool(mcp)` is `DjangoTasks.tool`, unchanged: above `@task`, it
registers the task's function as a task tool. What the app changes is the
default `wait` (section 10.3):

| client | what happens |
|---|---|
| declares the Tasks extension | the job is enqueued; the client gets a task handle and polls (as today) |
| does not, or is a 2025-era client | the job is enqueued and the web process waits up to `JOBS["wait"]` seconds for its result, then answers as an inline call would |
| either, `JOBS["wait"]` is `None` | as `contrib.django` behaves today: a client that cannot poll gets the function run in the web process |

A backend that cannot read results back (`supports_get_result` is false, as
for Django's default `ImmediateBackend`) still runs every call inline: that
is what choosing such a backend means, and a system check says so.

**The caller in a job.** A job declares a `Principal` parameter and receives
the principal of section 7. In a queued job it is the plain dict Django's
queue carried (`{"sub": "42"}`), or `None`; `get_user(who)` gives the user
in both places. If Django's argument normalization does not accept the dict
subclass as it is, the app's runner converts it to a plain dict before
enqueueing; a test must show the round trip through a real backend.

## 10. Core seams

Four small additions to the core. Each is general: the Django app is their
first user, not their only one.

### 10.1 A supplied principal

`prepare(http_method, headers, raw, *, principal=<not given>)`, and `handle`
the same. When `principal` is given, the server does not call
`authenticate` for that request; wherever it would have, it uses the given
value exactly as if `authenticate` had returned it:

- an `Error` instance (such as `Unauthorized(...)`) is raised there, and
  answered as it is today;
- an exception instance or class that is not an `Error` is the logged `500`
  it is today;
- `None` is an anonymous caller;
- anything else is the principal.

The app itself no longer uses this seam (section 7): resolving the user
before `prepare` ran a session read or token lookup for requests the server
then refused. Its servers are built with `authenticate=` instead, an async
function that reads the request being served from a context variable. The
seam stays in the core for adapters that have the caller in hand already.

It applies whether or not the server was built with `authenticate=`. The
places that authenticate early (a refused protocol version answers `401`
first) do the same with a given value. For adapters that have already
identified the caller in their framework's own way.

### 10.2 `thread_scope=`

A server option: `None` (the default), or a callable taking no arguments and
returning a context manager. The server enters it on the worker thread
around every callable it runs on its pools (the request pool, the auxiliary
pool, the task pool): sync handlers, the consuming of a sync generator, a
sync `authenticate`, runner and blocking-store calls. Entered and exited on
that same thread, once per callable, also when the callable raises.

- An exception from entering or exiting the scope is the callable's failure:
  what the server does when the callable itself raises. When entering
  fails, the callable does not run.
- Not a callable (and not `None`): `TypeError` at construction.
- It runs on every offloaded call, so it must be cheap.

For per-thread resources a framework manages per request: database
connections, a scoped session.

### 10.3 `QueueRunner(wait=)`

`QueueRunner(*, secret=None, salt=..., max_age=..., wait=None)`;
`DjangoTasks` and `CeleryTasks` take and pass on `wait`. `wait` is `None` or
a finite number greater than zero (seconds); a bool, another type, zero, a
negative, NaN, or infinity is a `ValueError` or `TypeError` at construction.
The runner exposes it as the attribute `wait`. The server reads that
attribute and nothing else, so any `TaskRunner` with a numeric `wait` is
waited for, and one without the attribute behaves as `wait=None`.

With `wait=None` nothing changes. With a number, a `tools/call` for one of
the runner's tools that today would run the function inline because the
client cannot take a task (a 2026-07-28 client that did not declare the
Tasks extension, for a tool that is not `required`; or a 2025-era call) is
handled this way instead:

1. `runner.start(core, tool, kwargs, None, now)`: the job is enqueued. The
   task ID never leaves the server, so it is bound to no owner. If `start`
   returns `None` (the runner made no task), the function runs inline, as
   today.
2. The server polls `runner.get` without holding a worker thread between
   polls: first after 50 ms, then at intervals growing by half, to at most
   one second.
3. It answers with the first of:
   - the task `completed`: its result, which is already the tool result an
     inline call would have produced (a failed job is the same `isError`
     "<tool> failed: <Class>" a polling client reads);
   - the task `cancelled`: an `isError` result, "<tool> was cancelled";
   - `get` returning `None` (the queue lost the job): an `isError` result,
     "<tool> failed", and a logged error;
   - `wait` seconds passing: an `isError` result, "<tool> is still running
     after <wait> seconds; it was not stopped, and this client cannot
     collect its result later", with `<wait>` in its shortest form (`3`,
     `0.5`). The job is not stopped.
   A "status unavailable" reading is not an answer: polling goes on.

A tool with `task="required"` still refuses a 2026-07-28 client that
cannot take a task (`-32021`); a 2025-era call to one, which runs inline
today, is waited for like any other. A client that declares the extension still gets a task
handle. A runner failure in `start` is the logged `500` it is for a task.
`max_tasks` is not consumed.

### 10.4 `input_schema=`

`mcp.tool(..., input_schema=schema)` registers a tool whose `inputSchema` is
`schema` instead of one derived from the handler's signature. It is for a
handler built from another description of its arguments (section 14).

- `schema` is a JSON Schema dict with `"type": "object"` (or `["object"]`),
  or one whose root is a `$ref` to such an object schema (what pydantic
  publishes for a recursive model); anything else, a
  `properties` that is not a dict, a value that is not JSON, or an
  `x-mcp-header` annotation is a `TypeError` at registration. So is a
  property with the name of the handler's injected `Principal` or `Context`
  parameter: the injected value would replace the client's. It is published
  as given.
- A call's arguments are checked against it as any tool's are (a failure is
  the same `isError` "Invalid arguments for tool ..."), then passed to the
  handler by name as the JSON values the client sent, not converted. A
  handler may take `**kwargs`, named parameters, or both.
- It is deep-copied at registration and published as given; `$ref`s resolve
  from its root (`#`, `#/$defs/...`, `#/definitions/...`, any local JSON
  pointer). A `$ref` that does not resolve, an unknown `type`, a keyword
  whose value the checker cannot use, or a subschema that refers to itself
  with no value in between is a `TypeError` at registration, naming the
  keyword.
- Keywords this server does not check are not refused here, as they are for
  `output_schema=`: the handler is where they are enforced. `pattern` is
  among them: it is published but not run, since a schema generated from
  pydantic is written in Rust regex syntax. The keywords enforced are those
  listed in the README's `input_schema=` paragraph.
- `Principal` and `Context` parameters are found in the signature and
  injected as usual. The docstring is still the description.

## 11. System checks

Registered by the app; IDs under `micromcp.`.

| ID | level | when |
|---|---|---|
| `E001` | error | `MICROMCP` is not a dict, has an unknown key, or a value of the wrong type (section 4), including an `MCP` `name` or `version` that is not a str and a `SERVER` `timeout` that is not None or a finite number of seconds |
| `E002` | error | the server cannot be built from the settings and the registered tools; the message is the exception's |
| `E003` | error | a tool is registered on `jobs`, `JOBS` gives no `secret`, and `SECRET_KEY` is empty or not set, shorter than 32 bytes, neither a str nor bytes, or a str UTF-8 cannot encode (the first task request would fail) |
| `E004` | error | `LOGIN_REQUIRED` is true, `AUTHENTICATE` is not set, and `MIDDLEWARE` holds no `AuthenticationMiddleware` (or subclass) and nothing but Django's own middleware: nobody could ever be authenticated |
| `W003` | warning | as `E004`, but `MIDDLEWARE` holds middleware that is not Django's own, which may set `request.user` itself, or an entry the check could not examine (not a str, or its import raised); it names them |
| `W001` | warning, `--deploy` only | `LOGIN_REQUIRED` is false and at least one tool, resource, or prompt has no guard; it names up to five |
| `W002` | warning | a tool on `jobs` uses a backend whose `supports_get_result` is false: its calls run in the web process; it names the tool and the backend |
| `E005` | error | one of these checks could not run: it raised (a setting it reads has a value of an unexpected type); it names the check and the exception class |

`E002` builds the server through `get_server()`, so a project's first
request and its `manage.py check` fail the same way. No check raises: an
exception in one is reported as `E005`.

## 12. Tests

- `tests/test_adapter_seams.py` (default suite, `unit`): section 10, on both
  transports where it applies, with a fake runner for 10.3.
- `tests/test_django_app.py` (default suite, `unit`): sections 4 to 9 and
  11, in one process, with Django configured by the script, a SQLite
  database, `django.contrib.auth`, and Django's test client driving the view
  under both the WSGI and the ASGI handler. Skips without Django 5.2; the
  parts that need `django.tasks` skip without Django 6.0. Skips when
  `micromcp.django` cannot be imported (the one-file bundle).
- `tests/test_django_oauth.py` (default suite, `unit`): the OAuth recipe
  of docs/django.md, its code and settings read from that page, against
  django-oauth-toolkit in process (its own flow mints the tokens) under both
  handlers: scope, RFC 8707 resource, malformed headers and query strings,
  and that Django's login form cannot turn a token into a session. Skips
  without django-oauth-toolkit 3.4, and as the suite above does.
- `tests/test_django_ninja.py` (default suite, `unit`): section 14, on both
  handlers, with the API and the URLconf in the script. Skips without
  django-ninja 1.6.
- `tests/live/django_app.py` with `tests/live/django_app_site/` (opt-in,
  `live`): the app under gunicorn and under uvicorn (Django's ASGI
  application), with `manage.py db_worker`: a logged-in caller's identity
  reaches a job in the worker; a client that cannot poll gets a result that
  was computed in the worker process; `LOGIN_REQUIRED` answers `401`;
  `manage.py check` passes on the site and fails on a broken one.

## 13. Decisions taken here, for review

- **`LOGIN_REQUIRED` defaults to false**, as Django's views and micromcp's
  own server are open by default, with a `--deploy` warning. Django has no
  built-in bearer-token authentication, so a default of true would make a
  new project answer `401` to every MCP client until it adds one.
- **The principal is a dict with `.user`, not the user object,** so it can
  cross the queue and bind tasks with no extra configuration.
- **A queued job is not stopped when a waiting client times out.** Django
  Tasks cannot cancel, and the job's effects may be the point.
- **The app does not call `auth.authenticate()`,** to keep
  `user_login_failed` meaningful.
- **Later, not now:** a management command listing what is registered; a
  token model; per-request language and timezone on worker threads.

## 14. Ninja operations as tools

`micromcp.django.ninja.expose(mcp, api, *, tags=None, operations=None,
exclude=(), prefix="", guards=(), auth=None, output_schemas=False)` registers
operations of a Django Ninja `NinjaAPI` as tools and returns their names in
the API's order. It is optional: nothing imports it, and it needs
django-ninja 1.6 or later.

**The rule.** A tool call never gives the caller more than the same person
gets over HTTP, and a tool only ever runs the one operation it is named
for. Each part below says which half it serves: routing is checked before
the dispatch and Ninja's choice of operation is hooked during it (the one
operation), the request carries the caller as `request.user` and no
credential (no more than HTTP), Ninja's session classes run on that user as
over HTTP, and any other auth callback answers only with what `auth=` says,
only for the call's own request. "The same person" is meant literally: a
call acts as the user, not with the credential the caller presented to the
MCP endpoint. A caller with a narrow token (an OAuth token with only the
`mcp` scope, an `AUTHENTICATE` token) gets what that user's browser session
gets on every exposed operation; nothing per operation reads the token's
scopes, so the choice of operations and `guards=` are where a narrower
rule goes.

**Why Ninja and not views or REST Framework.** A Ninja operation is a typed
function: its parameters and its response already have schemas, so the tool's
schema is Ninja's own and nothing is guessed. A plain view or a REST
Framework view has no such description of its arguments.

**Which operations.** `tags=` (any of the tags) or `operations=` (by
`operation_id`, else the function's name); one of them is required, so
nothing is exposed by default. `exclude=` removes names from what `tags=`
chose. An operation that was chosen and cannot be a tool is a `ValueError`
that says why and names `exclude=`: a file upload or multipart body, a
streamed response, a required header or cookie, two parameters with one
name, a router prefix's path parameter that the operation does not declare
but has another parameter of that name, an auth callback that is not
callable, an auth callback that is not translated (below) when `auth=` is
not given, the second of two operations declared for one path and method
(Ninja's PathView runs the first operation that declares the method, so the
second is never run over HTTP either), an operation of a route that an
earlier PathView of the API has too (two routers, or two parameter names,
giving the same route with the same converters: Django sends every request
for that URL to the earlier pattern, whatever the method; a route that
merely overlaps an earlier one cannot be decided at registration and is
left to the check before the dispatch), a name that is not a tool name (it also suggests an
`operation_id`), a name already registered on `mcp`. Two chosen operations
with one name, an `operations=` or `exclude=` name the API does not have,
and an API whose `parser` or `renderer` is not Ninja's default class
(`Parser`, `JSONRenderer`: requests are built as the default parser reads
them, and answers are read as JSON) are `ValueError`s too. An async `auth=`
with a chosen sync operation it applies to is a `TypeError`.

`expose` is atomic: every chosen operation is built and checked first,
including what `mcp.tool` would refuse (each tool is registered on a scratch
`MCP` first), and only then are they registered. Should a registration still
fail, the tools this call registered are removed from `mcp.tools` (the
registry has no method for removing a tool; the dict is its public state).
The auth callbacks that `auth=` answers for are wrapped (below), and the
operation's PathView is hooked (Only this operation, below), as the
operation is registered; a rollback leaves both. Over HTTP a wrapper calls
its callback, and it compares, hashes, copies and pickles as the callback,
and a hooked PathView picks every operation as Ninja does, so what a
rollback leaves behind changes nothing outside a call.

**The tool.** Its name is the operation's (after `prefix`), its description
the operation's description (the docstring), its title the summary. `GET`
and `HEAD` set `readOnlyHint`, `PUT` `idempotentHint`, `DELETE`
`destructiveHint` and `idempotentHint`. Its arguments are:

- path, query, and form parameters, flat, under the names an HTTP client
  uses (a `Query[Schema]` parameter is its fields; an alias is the name);
- body parameters under the names the function gives them;
- path parameters of a router prefix that the operation does not declare
  (`add_router("/org/{int:org}", r)`), required: `{"type": "integer",
  "minimum": 0}` for an `int` converter, else `{"type": "string"}`. They
  complete the URL; over HTTP the operation does not receive them, and
  here it does not either.

Each argument's schema is the one Ninja's parameter models produce, so
constraints, defaults and descriptions carry over, and the server refuses a
bad argument before the operation runs. Header and cookie parameters are
not arguments; an optional one takes its default, unless the request
carries it (`Host` and the `X-Forwarded-*` headers come from the MCP
request).

**The outputSchema** is off by default. An outputSchema is a promise every
result is an object of that schema, and the server turns any other success
into an error; an operation may return an `HttpResponse` of its own (text,
an empty body, a list) whatever its `response=`, which is a success over
HTTP. With `output_schemas=True` it is published when the operation has
exactly one success response, it is a JSON object, none of
`exclude_unset`, `exclude_defaults`, `exclude_none` is set, and Ninja's
encoding of a value is what the JSON-mode schema says. Ninja dumps the
response in pydantic's python mode and encodes it with Django's JSON
encoder, so the schema is refused for a custom serializer of any kind (a
`field_serializer` with `when_used="json"` is not applied), an `Enum` that
is not a `str`, `int` or `float`, a `timedelta` (an ISO 8601 duration, not
a number), `bytes`, a set, or any type the check does not know. A schema
with a rule the server does not check (`patternProperties`,
`minProperties`) is not published; the tool is registered without one.

**A call** builds the request an HTTP client would send to the operation's
URL and gives it to Django's request handling, as Django's test client
does: a `BaseHandler` with the project's middleware loaded,
`get_response(request)` for a sync operation (a sync tool, on a worker
thread under the thread scope of section 8) and
`await get_response_async(request)` for an async one (an async tool, with a
handler loaded with `is_async=True`). Each handler is built on first use
and again when `MIDDLEWARE` or `ROOT_URLCONF` changes. Everything a request
from a server meets therefore applies, in Django's order: the middleware
(`LoginRequiredMiddleware`, a tenant check, a path filter), URL resolution
(`request.resolver_match`, path values decoded and converted by the
route), `ATOMIC_REQUESTS` (Django's `make_view_atomic`: a sync view in a
transaction, an async view refused with a 500), Ninja's dispatch to the
operation the path and method select, every decorator (`add_decorator` in
`"operation"` and `"view"` mode, `decorate_view`), throttles, the auth
callbacks, the API's exception handlers, and Django's conversion of
exceptions into responses (`Http404`, `PermissionDenied` 403, `BadRequest`
and `SuspiciousOperation` 400, anything else a 500 logged by
`django.request` with its traceback). The middleware and the URLconf run
twice for one call: once for the MCP request, once for the operation's.

What the test client does and this does not: it sends no
`request_started` and no `request_finished` signal for the operation's
request, and does not call `response.close()`, which sends
`request_finished`; it runs the response's resource closers itself. Those
signals belong to the MCP request, which still gets both from the server.
`request_finished` runs `close_old_connections`: sent from the inner
request it would close the database connection of the thread it runs on,
which for an async operation behind sync middleware is the thread the MCP
request (and a transaction around it) uses, and it would reset that
thread's URLconf. `request_started` would reset `connection.queries` under
the MCP request. The thread's URLconf, which `get_response` sets, is put
back after the call.

The request:

- has the operation's first method, its path under the API's mount point
  (a trailing slash kept), the query string, and a JSON body (UTF-8, not
  `\u` escapes, so it is no larger than the client sent) or a form;
- takes its host, scheme, client address, the `X-Forwarded-*` headers and
  the script prefix (as `SCRIPT_NAME`) from the MCP request being
  answered, so `get_host()` and `build_absolute_uri()` are right,
  `ALLOWED_HOSTS` is satisfied, and the URLconf sees the path a server
  would give it;
- is of a private subclass (made once) of the class `RequestFactory`
  makes, and carries the caller: `request._cached_user` and
  `request._acached_user` (the attributes `AuthenticationMiddleware`'s lazy
  `request.user` and `request.auser()` read, in Django 5.2 and 6.x) are
  properties that give the principal's user, or `AnonymousUser`, so no
  session lookup decides who calls; `request.user` and `request.auser()`
  give it too, for a project without that middleware. Each of them, read,
  marks the session accessed (`session.accessed = True`, what Django's own
  reading of the user from the session does), so `SessionMiddleware` adds
  `Vary: Cookie` to every response that depends on the caller: one the
  operation, Ninja's session classes, the `auth=` stand-in's caller check
  or a middleware read the user for. (Earlier versions set them as plain
  attributes; the session was never touched, the response did not vary on
  Cookie, and a cache served one caller's answer to the next and to a
  browser without cookies);
- carries no cookie of the MCP request, and no `Authorization` header, and
  one cookie of its own: `micromcp_ninja_call`, whose value is
  `secrets.token_urlsafe(32)`, new for every call. A cache that varies on
  Cookie (Django's `UpdateCacheMiddleware`/`FetchFromCacheMiddleware`,
  `cache_page` with `vary_on_cookie`) keys an entry on the whole `Cookie`
  header, so an entry made for one call is never found by another call or
  by an HTTP client, and an entry made for an HTTP client is never found by
  a call. The name is not the session, CSRF or language cookie's (a
  project that gives one of those that name gets a logged 500), and no
  code reads it. What a cache can still share is a response without `Vary:
  Cookie`: one for which nothing read the user or the session. Over HTTP
  that response is shared the same way, among every client whatever its
  cookies, since nothing in it depends on who asked; nothing of the
  caller's can be in it unless the operation found the caller some other
  way than `request.user`, `request.auser()`, `request.auth` or the
  session (the copied client address is one: the same is true over HTTP).
  Each such call leaves an entry only it could read, until it expires, as
  a client sending random cookies does;
- has, as its session, a read-only copy of the MCP request's session when
  that session is the caller's: its `SESSION_KEY` is the caller's primary
  key (as Django's `login()` writes it) and the caller is of Django's user
  model, or it has none and the caller is anonymous. The copy is read with
  `session.items()` for a sync operation, `await session.aitems()` for an
  async one (no query on the event loop), and is an instance of a private
  subclass (made once per backend class) of the session's own class: the
  same key, deep copies of the data, and `save`, `create`, `delete`,
  `flush`, `cycle_key`, `load`, `exists` and their async forms that change
  the instance only and never touch the storage. `SessionMiddleware` sets
  `request.session` itself; the stand-in's `session` is a property whose
  setter keeps the copy instead, so the middleware's `process_response`
  runs on the copy (`Vary: Cookie` when accessed; a save that stores
  nothing). So a restriction a middleware keeps in the session (a password
  that must be changed, a pending second factor) refuses the call as it
  refuses the browser; what the operation writes is not kept, and a
  `logout()` or `flush()` in it ends the copy only. Otherwise (a token
  caller with no session, a session that is another user's) the operation
  gets a new, empty session, as a client without the cookie does; without
  `SessionMiddleware` it has no `request.session`, as over HTTP. (Earlier
  versions forwarded the MCP request's session cookie when the session was
  the caller's, which made two `SessionStore`s of one key in one call: with
  `SESSION_SAVE_EVERY_REQUEST` the MCP request's save overwrote what the
  operation wrote, a `logout()` in the operation made the MCP response a
  400 (`SessionInterrupted`), and `RemoteUserMiddleware` logged the
  browser's session out on every call. Then they gave every call a new,
  empty session, which let a call through that a restriction kept in the
  caller's session refuses over HTTP.) A `Set-Cookie` of the operation's
  response does not reach the MCP client. A middleware that wants its own
  credential on API paths refuses tool calls; that is the project's to
  allow;
- carries no remote user (`REMOTE_USER` is not copied, nor the
  `Remote-User` header Django's `RemoteUserMiddleware` reads for an ASGI
  request). Under `RemoteUserMiddleware` the operation's request is
  therefore de-authenticated (the middleware finds no remote user and logs
  the stand-in request out), and the call fails closed: Ninja's 401 for an
  operation with auth, `AnonymousUser` for one without. A project that
  authenticates with `RemoteUserMiddleware` cannot call session-auth
  operations as tools. Copying `REMOTE_USER` was tried and is worse: that
  middleware then reads the login's backend from the session
  (`BACKEND_SESSION_KEY`), which the new session then given to every call
  did not have, and every call was Django's 500 (not tried again with the
  session copy below);
- gets `_dont_enforce_csrf_checks` set by the hooked PathView at the
  moment it hands the request this operation (below), and removed after
  the dispatch: Django's own switch, which `CsrfViewMiddleware.process_view`
  honors and Ninja's `check_csrf` (1.6 to 1.8: the CSRF check of
  `APIKeyCookie`, which the session classes are) goes through. Without it a
  session class refuses every unsafe method (no CSRF cookie or token). It
  helps no other code: every middleware's `process_view` has run before it
  is set (and for Ninja's view, which is `csrf_exempt`, Django's CSRF
  middleware checks nothing anyway), another view is never reached with it
  (the hook sets it only on handing out this operation, on this
  operation's PathView), and Ninja checks CSRF inside `operation.run`, for
  this operation's own callbacks. It is sound for that check: the MCP
  endpoint has its own `Origin` rule for the browser case CSRF protects
  against. (Earlier versions set it when the request was built, so a
  middleware that changed the method ran another operation of the PathView
  with its CSRF check skipped.)

Path arguments are put in the URL as `reverse()` puts them: the text is the
converter's `to_url(value)` (an integral float first made an int), quoted.
A value whose text does not match the converter's pattern, or whose
`to_url` raises `ValueError` or `TypeError` (what `reverse()` takes as no
match), is an `isError` "404 Not Found" before any request is built, the
answer Django's URL resolution would give. The operation receives what URL
resolution gives it, decoded, as over HTTP. An argument a URL or a UTF-8
body cannot carry at all (a lone surrogate) is "400 Bad Request: an
argument is not valid Unicode".

**The mount point** is `reverse("<namespace>:api-root", kwargs=...)` against
the MCP request's URLconf. A path parameter the operation declares that is
not in its own route is a parameter of the URL the API is included at
(`path("t/<slug:tenant>/api/", api.urls)`): its argument goes into `kwargs`,
and the operation receives the value the URLconf resolves it to. When the
mount cannot be built, the call is an `isError` and does not run: with such
arguments, saying they do not build it; without, when the API's namespace is
in the URLconf, saying the API is mounted under a URL with parameters the
operation does not take; an API not in the URLconf at all is "404 Not
Found".

**Only this operation.** Arguments put text into the URL (path arguments,
including `{path:...}`, and the mount's parameters), so a call could spell
the URL of another view: a project route listed before the API, the admin
under `path("<slug:org>/", api.urls)` with `org="admin"`, an earlier Ninja
route (`/files/me` before `/files/{name}`). That view would run as the
caller, and its body would be the result. A middleware of the project may
also change the request between the URLconf and Ninja: route it with
another URLconf, or change its method (an override keyed on a query
parameter), so that Ninja's PathView picks another of its operations.
Three parts prevent it:

- *Before the dispatch*, the request's `path_info` is resolved
  (`django.urls.resolve`) against the URLconf the MCP request was routed
  with (`request.urlconf` if a middleware set one, else `ROOT_URLCONF`).
  A `Resolver404`, or a match that is not this operation, is `isError`
  "404 Not Found", and nothing is dispatched. "This operation" means: the
  match's view function is the one Ninja's `PathView.get_view()` made for
  this operation's PathView (the bound PathView `expose` found the
  operation in; the view is a closure over it, read from its `self` cell),
  and that PathView, for the request's method, runs this operation object
  (the first of its operations whose `methods` has the method, as Ninja's
  `_find_operation` chooses). The view function is recognized by its code
  object, which is read from the installed Ninja (`PathView().get_view()`,
  sync and async) rather than written down; the only wrapper looked
  through is Django's `csrf_exempt` (recognized the same way, by the code
  of the wrapper it makes; its closure's `view_func` is the next
  function), which only calls the view. Any other wrapper is refused, and
  when its `__wrapped__` chain leads to this PathView's view an error is
  logged naming the wrapper's own code (not its `__qualname__`, which
  `functools.wraps` copies). A wrapper's `__wrapped__` says what it claims
  to wrap, not what it runs: a project view given
  `functools.update_wrapper(view, pathview.get_view())` that never calls
  Ninja passed the earlier check (which followed `inspect.unwrap`), ran,
  and its answer was the result. The cost is that a project that wraps
  its API's URL patterns in a decorator of its own (`decorator_include`,
  a login check per pattern), even one that calls through, cannot call
  those operations as tools: the pre-check cannot tell that decorator from
  an impostor, and the hook below cannot undo what it ran. The PathView's
  identity is used rather than the URL name, the route or the namespace,
  which two patterns can share. Over HTTP that URL reaches the other view;
  for the tool it is the 404 the operation's own route would give.
- *During the dispatch*, Ninja hands the request this operation and no
  other. `expose` changes the class of the PathView of each operation it
  registers to a private subclass of its class (made once per class, and
  only once per PathView however often the API is exposed) whose
  `_find_operation`, the method both of Ninja's views (`_sync_view`,
  `_async_view`, 1.6 to 1.8) call to pick the operation, first asks
  Ninja's own; for a request that carries a call record (a private object
  on the stand-in request: the operation the call is for, its PathView,
  and two flags), it returns that operation only if Ninja picked exactly
  it, on that PathView, at that moment (the method as the request then
  has it), and then sets the record's `dispatched` flag and the CSRF
  switch; any other pick returns None (Ninja's 405) and sets `refused`.
  A request without a record (HTTP, a request the operation makes in
  process) is answered as Ninja answers it. Copies and deep copies of the
  PathView keep the subclass and behave as Ninja's; `PathView.clone()`
  makes a plain PathView. `expose` refuses (RuntimeError) a Ninja whose
  `_sync_view` or `_async_view` no longer call `_find_operation`: without
  the hook a call could run another operation, and its view would look as
  if it never ran.
- *After the dispatch*, the answer is used when the record says
  `dispatched` and `request.resolver_match` is this operation's own view
  (as above), or when no view ran. "No view ran" is told from "another
  view ran" this way: `resolver_match` is set by Django's handler when it
  resolves the request, after the request middleware and before any
  `process_view`. When it was never set, a middleware answered before the
  URL was resolved (a refusal, a redirect, a cache hit). When it is this
  operation's own view and the record says neither `dispatched` nor
  `refused`, the view was never entered (entering it always asks the
  hooked `_find_operation`, which sets one of the two), so a
  `process_view` answered (`LoginRequiredMiddleware`). Both are the
  middleware's answers, as over HTTP, reported by their status. Anything
  else (`refused`: the method was changed, or the request reached another
  PathView; `resolver_match` another view: a middleware routed it
  elsewhere) is discarded, the result is "404 Not Found", and an error is
  logged on `micromcp.django`. Earlier versions checked the method and
  the view outside the view, before and after, so a middleware that
  changed the method for the view and put it back afterwards passed both
  checks and ran another operation (with Ninja's CSRF check skipped).

The record, the `auth=` answer and the CSRF switch live on the stand-in
request object only, and are removed from it in a `finally` after the
dispatch. What could still fool this: a middleware that hands the rest of
the chain a new request object (not a copy, which shares the record): the
record does not travel, the PathView picks as Ninja does, and with no
`resolver_match` on the stand-in its answer is taken for a middleware's;
a middleware whose `process_view` or `process_response` runs another view
itself and answers with it. Each of those does the same for every HTTP
request of that URL; neither can be told apart from the project's own
intent.

**The caller and auth callbacks.** The tool's guards decide who may call
it. Ninja's own session classes, matched by exact class (a subclass may do
anything), are translated into guards:

| callback | guard |
|---|---|
| `SessionAuth` (`django_auth`) | `login_required` |
| `SessionAuthIsStaff` (`django_auth_is_staff`) | staff or superuser, as the class decides |
| `SessionAuthSuperUser` (`django_auth_superuser`) | `superuser_required` |

With several callbacks that all translate, the guard lets in a caller any
of them lets in, as Ninja accepts the first callback that authenticates.
The guard decides who sees and may call the tool; in the call the session
classes themselves run, unwrapped, exactly as over HTTP. They read
`request.user`, which is the caller unless a middleware of the project set
another user or `AnonymousUser` (a suspended account, a missing second
factor, an address rule): then the operation gets what HTTP gives that
request, `request.auth` that user or Ninja's 401. (Earlier versions
answered for them with the MCP caller without reading `request.user`, so a
de-authenticating middleware refused over HTTP and the tool still ran.)

Any other callback (a key or bearer class, a function, a subclass of a
session class) reads a credential the call does not carry, and makes
`expose` raise unless `auth=` is given: `(user) -> value`, the value that
becomes `request.auth`. `guards=` alone does not expose such an operation:
it says who may call, not what `request.auth` is, and before this rule it
let a call through with every callback skipped. The tool is
`login_required` plus `guards=`. A list mixing a session class with another
callback is such an operation too: `login_required`, and `auth=` decides.
`auth=` applies only to these operations; one whose callbacks all
translate keeps the user. For an async operation `auth=` may be async
(awaited) or sync (run with `sync_to_async`); for a sync operation it must
be sync. It runs before the request is dispatched; an exception from it is
a logged 500. The wrapped callbacks answer only while `request.user` is
still the caller (same model, same primary key, the same database when
both users say which, authenticated); a project
middleware that made it `AnonymousUser` or another user gets no answer, so
the call is Ninja's 401, as with a session class. When the operation runs,
then, `request.user` is the caller and `request.auth` the `auth=` value,
unless a session class earlier in the list authenticated first (then
`request.auth` is the user): each callback of a mixed list acts by its kind
(session classes run, the others answer), and Ninja takes the first that
authenticates. A caller a middleware de-authenticated or replaced is
refused by both kinds.

The operation that runs is the API's own, so its callbacks run, and the
ones that are not session classes would look for HTTP credentials. At
registration `expose` (with `auth=`) gives such an operation a new list in
which each of those callbacks is wrapped once (exposing the operation again
keeps the wrappers; a wrapper is never wrapped; session classes stay as
they are). The wrapper forwards every attribute to the callback, its class
included (Ninja's OpenAPI generator names a security scheme by
`auth.__class__.__name__` and reads `openapi_security_schema`), and has an
`async def __call__` exactly when Ninja would await the callback
(`is_async_callable`, or an `is_async` attribute), so Ninja's sync and
async `_run_authentication` (1.6 to 1.8) treat it as the callback. The
tool call puts (the operation, the value for `request.auth`, the caller's
user) on the stand-in request it builds, as a private attribute, and
removes it after the dispatch. Called, a wrapper looks at the request it is
given: if that request carries an answer naming the wrapper's own
operation, it reads `request.user` and returns the value when that is
still the caller, else None (a false value, either way, makes Ninja answer
401, which is the error result). On such a request it never calls the
callback: the request carries no credential for it to read. A
`request.user` that raises when read (a lazy user that would query the
database on the event loop) is not the caller. For any other request it
calls the callback. So the answer goes to that one
request object and no other: not over HTTP, not to a request the operation
makes in process (`Client().get(...)`), not to one a task it started
makes after the call, and concurrent calls each have their own request.
(Earlier versions kept the answer in a context variable, which every
request made in the call's context, or in a task copied from it, saw.)

A wrapper is equal to its callback (`==` delegates, so `cb in
op.auth_callbacks` still finds it) and has its hash. `copy.copy`,
`copy.deepcopy` and pickling give the callback alone (a copy of it): a copy
belongs to no exposed operation, so a wrapper around it would never answer.
Its `__getattr__` raises `AttributeError` for its own two slots, so an
instance made without `__init__` (as `copy` and `pickle` make one) does not
recurse.

**The answer.**

| the operation's response | the tool's result |
|---|---|
| 2xx, JSON object or array | the value |
| 2xx, other JSON (`"text"`, `5`, `null`) | the text, as JSON spells it (a string is the string) |
| 2xx, `text/*` | the text |
| 2xx, empty | an empty result (no content) |
| 3xx | `isError`, "<status> <reason> to <Location>" |
| 4xx, 5xx, `text/html` (Django's error pages, the `DEBUG` technical page) | `isError`, "<status> <reason>", no body |
| 4xx, 5xx, other | `isError`, "<status> <reason>: <body>" (Ninja's `422` detail, an `HttpError`'s, an exception handler's) |
| any other content type, a stream (closed), or a JSON body that is not JSON (`NaN`) | `isError`, saying so |
| an exception from the adapter's own work: building the request (a converter's `to_url`, the mount), `auth=`, dispatching, reading the answer (an unknown charset) | `isError`, "500 Internal Server Error", logged on `micromcp.django` with its traceback; nothing of the exception's text reaches the client |

JSON and text bodies are decoded in the response's declared charset (else
UTF-8). A HEAD operation's body is dropped, as a server drops it.

**What differs from HTTP, not fixed.** The operation's request carries
none of the MCP request's cookies (the caller's session only as a
read-only copy, whose writes are dropped) and only the copied headers; a
`Set-Cookie` of its response is lost. A project that wraps its API's URL
patterns in a decorator of its own cannot call those operations as tools
(above). A project that authenticates with
`RemoteUserMiddleware` cannot call session-auth operations as tools; they
answer 401 (above). A URL that over HTTP reaches another view is a 404 for the
tool (above). No `request_started`/`request_finished` for it (above).
An operation with several methods is called with the first. An explicit
`null` for a query or form argument means "use the default", and `null`
items of a list argument are dropped: a query string has no null. The
tool's schema is stricter than Ninja's lax parsing (`"2.5"` for a float,
`"007"` for an int are refused). A `Dict` query parameter cannot be called.
Under `DEBUG` Ninja answers an exception no handler of the API takes
(`PermissionDenied` and `BadRequest` included) with a 500 and a
`text/plain` traceback, which is then the error result's text, as it is the
HTTP body.

**What it depends on.** The operations are read as Ninja's OpenAPI generator
reads them (the API's bound routers, each operation's parameter models and
`auth_callbacks`), and the callbacks are replaced in the bound operations
Ninja dispatches to; the routing checks read the PathView behind a view
function from its closure and choose the operation as Ninja's PathView
does, and the hook replaces `PathView._find_operation` through a subclass
(checked at `expose`: both of Ninja's views must call it). That is not a
documented interface of Ninja. It is the
reason for the version floor, and the suite is run against the oldest and
the newest release supported. The dispatch uses Django's `BaseHandler`
(`load_middleware`, `get_response`, `get_response_async`) and the
response's `_resource_closers`, as Django's test client does. `expose`
fixes the API's set of routers, as its first request does: call it after
the last `add_router`.

**Left out.** Operations as task tools; uploads; streamed responses;
per-operation names and descriptions written for a model (write a tool by
hand for those, calling the same function the operation calls).
