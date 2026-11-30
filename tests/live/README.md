# Live suites

Three opt-in suites that run micromcp against real processes: web servers
and queue workers started as separate programs, talking over HTTP and a real
queue, the way they would in a deployment. Two cover the queue runners; the
third covers the Django app, `micromcp.django`, with a real OAuth login. The
fixture projects double as deployment examples.

| Suite | What runs | Takes |
|---|---|---|
| `celery_queue.py` | `CeleryTasks`: uvicorn with 2 web processes (`celery_app/server.py`) and a `celery worker` process, sharing a file-based broker and result backend (`celery_app/jobs.py`) | about 20 s |
| `django_queue.py` | `DjangoTasks`, twice: micromcp mounted in a Django site under gunicorn with 3 workers (`django_site/urls.py`, `wsgi.py`), then served by uvicorn directly with Django only configured, 2 workers (`django_site/standalone.py`); each with `manage.py db_worker` and django-tasks-db on SQLite | about 15 s |
| `django_app.py` | `micromcp.django`, twice: the project in `django_app_site/` (the app, django-oauth-toolkit as its authorization server, Django's login page, django-tasks-db) as Django's WSGI application under gunicorn with 2 workers, then as its ASGI application under uvicorn with 2 workers; each with `manage.py db_worker`. The client is the official `mcp` SDK signing in through its own OAuth client | about 30 s |

## What they prove

### `celery_queue.py` and `django_queue.py`

Each arrangement, through a client that opens a new connection for every
request (so any web process may answer, and the fixture's `X-Served-By`
header says which one did):

- `tools/call` on a task tool answers at once with a task handle while no
  queue worker is running, and every web process reads that task as queued:
  the task ID is a signed token, so no web process needs to have issued it.
- Once a worker starts, the task goes queued, running, completed, exactly in
  that order; the result is the function's return value, computed in the
  worker process; `ttlMs` stays the runner's `max_age`.
- A job that raises is `completed` with `isError` and the text
  "<tool> failed: <ExceptionClass>"; no response ever carries the exception
  message or a traceback (the worker's log does).
- Cancel. Celery: a queued job is revoked, reads `cancelled`, and is dropped
  rather than run; a running job is left to finish (`terminate=False`).
  Django, which cannot cancel: the cancel is acknowledged and the job
  completes.
- A task in flight survives a restart of the web server, and so does an
  earlier task's stored result.
- A client that does not declare the Tasks extension gets the result inline,
  computed in the web process that answered.
- A tampered task ID is "Task not found" (-32602), indistinguishable from an
  unknown one; arguments that fail the schema are refused at once, with no
  task made.

### `django_app.py`

The site is configured from the environment (`DJANGO_SECRET_KEY`,
`DJANGO_DB_PATH`, `SITE_BASE_URL`), and its two users get passwords made for
the run and passed by environment (`manage.py adduser NAME --password-env
VAR`); nothing secret is in the repo. The user's browser is a script: it
follows the authorization URL the SDK hands it, signs in on Django's login
page (session cookie and CSRF token as a browser would), approves
django-oauth-toolkit's consent page, and gives the redirect back to the SDK.
The SDK does discovery, registration, PKCE, the token exchange, and refresh
itself. In each arrangement:

- No token: `tools/list` is `401` with `WWW-Authenticate: Bearer
  resource_metadata="<site>/.well-known/oauth-protected-resource/mcp"`; that
  document names the authorization server (`<site>/o`), whose RFC 8414
  document is served at `/.well-known/oauth-authorization-server/o`.
- Signing in with a Client ID Metadata Document (the client's `client_id` is
  an https URL the authorization server fetches; the suite serves it on
  127.0.0.1 with a certificate it makes for the run): one login page, one
  consent page, and nothing more for later calls. The authorization request
  carries PKCE S256, the RFC 8707 resource, and the `mcp` scope. Dynamic
  registration (RFC 7591) and a client pre-registered with `manage.py
  createapplication` sign in too.
- The signed-in user is the caller: `whoami` reports the user's primary key,
  a tool guarded by `permission_required` is listed (and callable) for the
  user with the permission only, and 16 interleaved calls from two users
  each report their own user.
- Tasks: a client that declares the Tasks extension gets a task handle; the
  job runs in `db_worker` (its process ID is neither web process's), receives
  `{"sub": "<pk>"}`, and `get_user` finds the user there. The SDK client,
  which does not declare the extension, gets the same result inline, also
  computed in `db_worker`. The other user's `tasks/get` on it is "Task not
  found". With the web server restarted with `JOBS["wait"]` of 0.5 s, a
  longer job answers the "still running" text.
- Tokens: a garbage token or another scheme is `401` with the challenge; a
  token revoked at the revocation endpoint is `401`, and the SDK signs the
  user in again; an expired token is refreshed by the SDK with no sign-in,
  the token it replaced is `401`, and replaying the used refresh token is
  refused and revokes the new token too.
- A `Context` tool's progress streams under uvicorn (the first report
  arrives while the call is still open) and arrives in one buffered response
  under gunicorn.
- A session cookie from the login authenticates a request without an
  `Origin`, and the same cookie on a cross-origin POST is `403`.

Once per run: `manage.py check` reports nothing, `check --deploy` reports no
`micromcp` message (it prints what it does report), and a broken setting
(`SITE_JOBS_WAIT=-1`) stops the command with the app's
`ImproperlyConfigured` message. And what refuses a Client ID Metadata
Document over plain http or on a loopback address: the SDK (an http URL) and
django-oauth-toolkit's own fetcher (an http URL, a non-public address). The
site therefore uses a fetcher of its own, only when its base URL is plain
http on a loopback address (`mcpsite/loopback.py`), which drops the address
check and trusts the run's certificate; the same condition turns on
`OAUTHLIB_INSECURE_TRANSPORT` and turns off secure cookies. None of that may
be copied to a production site; `docs/django.md` shows the production
settings.

## What they need

Both: micromcp itself, `uvicorn`, and `httpx`.
`celery_queue.py`: `celery` (5.3 or later; no Redis or RabbitMQ).
`django_queue.py`: `django` 6.0 or later, `django-tasks-db`, and `gunicorn`.
`django_app.py`: those, `django-oauth-toolkit` 3.4 or later, `mcp` 2.3 or
later, and `cryptography`.

The `test` dependency group has all of these except `django-tasks-db` and
`django-oauth-toolkit`, and it allows a Django older than 6.0. The `live` group has everything (Python 3.12
or later, which Django 6.0 needs):

```sh
uv pip install -e . --group live      # or: pip install -e . --group live
```

## How to run them

From the repo root, with the environment's Python:

```sh
python tests/live/celery_queue.py
python tests/live/django_queue.py
python tests/live/django_app.py
```

`pytest -m live` runs all three, with `MICROMCP_REQUIRE=1` unless the environment
sets it otherwise; a plain `pytest` leaves them out, and so does CI.

Each prints `PASS` / `FAIL` per check and "N passed, M failed", and exits 1
on a failure. Missing prerequisites print `SKIP` lines and exit 0; set
`MICROMCP_REQUIRE=1` to make them a failure instead (for an environment that
is meant to have them, such as CI).

Everything a run writes (the broker spool, the SQLite databases, the
certificates, a log per process) goes in a fresh temporary directory, removed at the end. It is kept,
and its path printed, when a check fails or the suite crashes, or when
`--keep` is given: the web and worker logs are how a failure is diagnosed.
Every process is started in its own process group and stopped (SIGTERM, then
SIGKILL) at the end, on a failure, and on Ctrl-C or SIGTERM.

## Why they are not part of the default test run

They start several servers and workers per run, take tens of seconds, and
depend on process scheduling: how quickly a worker starts, and which web
process the operating system hands a connection to. The checks are written
so that timing cannot change their outcome (they poll with generous
timeouts, never sleep for a fixed time, and pause the Celery worker's
consumer rather than race a revoke against a job), but a loaded machine
still makes them slow. The default suites (`tests/test_celery_tasks.py`,
`tests/test_django_tasks.py`, `tests/test_django_app.py`, and the wire
suites) cover the same behavior in one process and run in seconds; these
confirm it holds across real process boundaries, and with a real
authorization server and client.

Two things in the fixtures are there only for the suites: the `X-Served-By`
header (`celery_app/server.py`, `django_site/served_by.py`), and the Celery
app's `AtomicFileBackend`, which makes the file result backend replace a
result in one step, as Redis does; Celery's own rewrites the file in place,
so a reader can catch it empty and briefly read a running job as queued.
In `django_app_site/`, the process IDs in some tool results and the `gate`
argument of `count_up` (the streaming check) are there only for the suite,
and so is everything `mcpsite/settings.py` marks LOOPBACK TEST.
