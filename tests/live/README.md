# Live queue suites

Two opt-in suites that run micromcp's queue runners against real processes:
web servers and queue workers started as separate programs, talking over
HTTP and a real queue, the way they would in a deployment. The fixture
projects double as deployment examples.

| Suite | What runs | Takes |
|---|---|---|
| `celery_queue.py` | `CeleryTasks`: uvicorn with 2 web processes (`celery_app/server.py`) and a `celery worker` process, sharing a file-based broker and result backend (`celery_app/jobs.py`) | about 20 s |
| `django_queue.py` | `DjangoTasks`, twice: micromcp mounted in a Django site under gunicorn with 3 workers (`django_site/urls.py`, `wsgi.py`), then served by uvicorn directly with Django only configured, 2 workers (`django_site/standalone.py`); each with `manage.py db_worker` and django-tasks-db on SQLite | about 15 s |

## What they prove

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

## What they need

Both: micromcp itself, `uvicorn`, and `httpx`.
`celery_queue.py`: `celery` (5.3 or later; no Redis or RabbitMQ).
`django_queue.py`: `django` 6.0 or later, `django-tasks-db`, and `gunicorn`.

The `test` dependency group has all of these except `django-tasks-db`, and it
allows a Django older than 6.0. The `live` group has everything (Python 3.12
or later, which Django 6.0 needs):

```sh
uv pip install -e . --group live      # or: pip install -e . --group live
```

## How to run them

From the repo root, with the environment's Python:

```sh
python tests/live/celery_queue.py
python tests/live/django_queue.py
```

`pytest -m live` runs both, with `MICROMCP_REQUIRE=1` unless the environment
sets it otherwise; a plain `pytest` leaves them out, and so does CI.

Each prints `PASS` / `FAIL` per check and "N passed, M failed", and exits 1
on a failure. Missing prerequisites print `SKIP` lines and exit 0; set
`MICROMCP_REQUIRE=1` to make them a failure instead (for an environment that
is meant to have them, such as CI).

Everything a run writes (the broker spool, the SQLite databases, a log per
process) goes in a fresh temporary directory, removed at the end. It is kept,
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
`tests/test_django_tasks.py`, and the wire suites) cover the same behavior
in one process and run in seconds; these confirm it holds across real
process boundaries.

Two things in the fixtures are there only for the suites: the `X-Served-By`
header (`celery_app/server.py`, `django_site/served_by.py`), and the Celery
app's `AtomicFileBackend`, which makes the file result backend replace a
result in one step, as Redis does; Celery's own rewrites the file in place,
so a reader can catch it empty and briefly read a running job as queued.
