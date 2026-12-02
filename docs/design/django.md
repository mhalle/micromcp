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
seams of section 10, and one private function: `micromcp.tasks._tokens_secret`,
so that `micromcp.E003` asks the same rule that signs the task IDs.

| module | holds |
|---|---|
| `__init__.py` | the public names (below); `mcp` and `jobs` are built on first access (module `__getattr__`), so importing the package needs configured settings only when one of them is used |
| `apps.py` | `MicromcpConfig`: `name = "micromcp.django"`, `label = "micromcp"`; `ready()` autodiscovers `mcp` modules and registers the checks |
| `conf.py` | reading and validating `settings.MICROMCP` |
| `views.py` | `make_view`, and `view`, the default endpoint |
| `urls.py` | `app_name = "micromcp"`; the endpoint (name `endpoint`) and the documents the server answers |
| `auth.py` | the principal, `get_user`, `aget_user`, the guards |
| `checks.py` | the system checks |
| `widgets.py` | `widget_routes`: `micromcp.apps.django.django_routes` on the app's `mcp`, guarded and GET-only by default |

Public names of `micromcp.django`: `mcp`, `jobs`, `view`, `make_view`,
`get_server`, `get_user`, `aget_user`, `login_required`, `staff_required`,
`superuser_required`, `permission_required`, `db_guard`, `widget_routes`.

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
  every permission (`user.has_perms(perms)` through `sync_to_async`; not
  `ahas_perms`, whose async check skips backends without `ahas_perm`). At
  least one permission is required,
  each a string; anything else is a `TypeError` at once.
- `db_guard(fn)`: a sync guard that queries the database, run through
  `sync_to_async`. `fn` returns a bool, or None for no; any other result
  (a QuerySet, an awaitable, a generator) makes the guard raise (denies,
  logged). An `async def`, async generator, or generator function, also
  behind `functools.partial`, is a `TypeError` at once; an object whose
  `__call__` is one is refused when it runs. Refusing every non-bool
  replaced four special cases.
  It relies on Django's request handling for connection hygiene: on a
  server driven outside a Django view it runs on asgiref's one shared
  thread, whose connection nothing closes. The async ORM runs on that
  thread too (it is `sync_to_async`, thread-sensitive), so an async guard
  does not avoid it; serve the server through the app's view.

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
handler built from another description of its arguments, such as an
OpenAPI operation.

- `schema` is a JSON Schema dict with `"type": "object"` (or `["object"]`),
  or one whose root is a `$ref` to such an object schema (what pydantic
  publishes for a recursive model); anything else, a
  `properties` that is not a dict, a value that is not JSON, or an
  `x-mcp-header` annotation is a `TypeError` at registration. So is a name
  it lists (by the rule below) that the handler gets by injection
  (`Principal`, `Context`) or from `functools.partial`: that value would
  replace the client's, or the client's the partial's. It is published
  as given.
- A call's arguments are checked against it as any tool's are (a failure is
  the same `isError` "Invalid arguments for tool ..."), then passed to the
  handler by name as the JSON values the client sent, not converted. A
  handler may take `**kwargs`, named parameters, or both. Without `**kwargs`
  the schema must list only its parameters and every one without a default
  (root `properties` and `required`, and those it composes with
  `allOf`/`anyOf`/`oneOf`/`then`/`else`/`dependentSchemas`/
  `dependentRequired`/`dependencies`, plus the parameters a
  `patternProperties` pattern matches; not a name only under `if` or `not`,
  which test rather than declare, nor a property whose schema is `false`),
  and a call naming anything else is refused, even when the schema is open. That refusal applies the names, not the keywords: a
  name under `then` is allowed whatever `if` says, and the handler judges.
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
request and its `manage.py check` fail the same way. An exception in a
check is reported as `E005`, except a `SystemExit` raised while it imports
a module, which escapes as it does from Django's own import.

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
- `tests/test_django_ninja_tools.py` (default suite, `unit`): the guide's
  "Tools beside an existing API", its three files read from the page and
  run in a project with django-ninja, under both handlers: the schemas as
  arguments and results, their constraints, the guards, and that the HTTP
  API answers from the same function. Skips without django-ninja 1.6.
- `tests/test_django_widgets.py` (default suite, `unit`): `widget_routes`
  under both handlers: the caller as `request.user` and `auser()`, the
  default guard and GET-only default, `methods=`, the sign-in refusals,
  redirects, refused streams, `LoginRequiredMiddleware` and a project
  without `AuthenticationMiddleware`, `W001`, and the Django 5.2 floor.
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
- **No adapter turns an existing API's endpoints into tools.** An adapter
  for Django Ninja was written (branch `ninja-adapter`, not merged). It sent
  each call through Django's whole request handling as an imitation HTTP
  request, to keep one promise: a tool caller never gets more than the same
  person gets over HTTP. Four review rounds each found a layer where the
  imitation differed from a real client (routing, auth callbacks that expect
  a credential, sessions, caches, middleware that rewrites the request), and
  the set of layers is open: it is whatever a project installs. The other
  design, calling the operation without the HTTP path, is small but needs
  three private django-ninja methods (`_get_values`, `_result_to_response`,
  `_get_bound_routers`), silently skips view-mode decorators unless they
  are detected and refused, and leaves the project to know that nothing
  around its API applies. A survey of seven published adapters (2026-12-01,
  source read, not run) found none that keeps the full path for a caller
  whose credential the API never sees: they skip the middleware, forward the
  client's own credential, or require each operation to opt in. The cost
  falls on any reuse of an HTTP endpoint as a tool, not on Ninja. What the
  guide recommends instead costs a few lines per tool and has no such
  surface: the tool and the endpoint share the schema classes and one
  function, and the tool states its own access rule ("Tools beside an
  existing API"). Revisit the direct-call adapter when a project has enough
  operations for that to be a burden.
- **`widget_routes` serves GET only unless `methods=` names more.** App-only
  is a label a host honors (Claude keeps such a tool from the model); a
  client without MCP Apps may list and call it, so a model steered by text
  it read could reach the views as the user. Two other answers were
  weighed. Hiding app-only tools from clients that do not declare MCP Apps
  rests on what the client says about itself, and changes core for every
  app-only tool. Documenting it alone leaves a form's POST open by default.
  A project names `("GET", "POST")` for a form; `django_routes` keeps all
  five methods by default, as before.
- **`permission_required` costs a thread hop per guard.** `has_perms` may
  query, so it runs through `sync_to_async`, about 0.1 ms each: a
  `tools/list` of 500 guarded tools takes about 60 ms where `ahas_perms`
  took about 15. Kept: `ahas_perms` skips a sync-only backend that refuses,
  and a fast path for superusers would copy a rule a custom user model may
  not share.
- **Later, not now:** a management command listing what is registered; a
  token model; per-request language and timezone on worker threads.
