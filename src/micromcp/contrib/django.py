"""Django adapters: views, and Django Tasks as a task runner.

These are low-level adapters, not a Django app. There is nothing to add to
INSTALLED_APPS: no models or migrations, no settings, no URL include, no
system checks. They connect a micromcp server to Django's request handling
and task queue, and everything else stays micromcp's:

- The caller is whoever the server's `auth=` says it is. Django's
  `request.user`, sessions, and permissions are not consulted.
- A task tool runs in the web process, not on the queue, for a client that
  does not declare the Tasks extension, and for every client when the task's
  backend cannot read results back (Django's default backend cannot).
- A queued job receives the tool's JSON arguments and nothing about the
  caller.

The Django app built on these is `micromcp.django` (see docs/django.md).

Django is imported lazily, when a view is built or a task is registered or
read, so importing micromcp never imports Django."""

from __future__ import annotations

import io

from ..asgi import ASGIServer
from ..core import _encode
from ..tasks import JobState, QueueRunner
from ..wsgi import Server


def django_view(server: Server):
    """Wrap a Server as a Django view (sync). Works on WSGI and ASGI alike."""
    from django.http import HttpResponse
    from django.views.decorators.csrf import csrf_exempt

    @csrf_exempt
    def view(request):
        box = {}
        environ = dict(request.META)
        environ["REQUEST_METHOD"] = request.method
        environ["wsgi.input"] = io.BytesIO(request.body)
        environ["CONTENT_LENGTH"] = str(len(request.body))
        chunks = server(environ, lambda s, h: box.update(status=s, headers=h))
        body = b"".join(chunks)
        ctype = next((v for k, v in box["headers"] if k.lower() == "content-type"), None)
        resp = HttpResponse(body, status=int(box["status"].split()[0]), content_type=ctype)
        if ctype is None:                       # an empty 304 or 202: not Django's text/html
            del resp["Content-Type"]
        for k, v in box["headers"]:
            if k.lower() not in ("content-type", "content-length"):
                resp[k] = v
        return resp

    return view


def django_async_view(server: ASGIServer):
    """Wrap an ASGIServer as an async Django view, awaiting handlers natively.

    Context tools stream: the view returns a StreamingHttpResponse of SSE
    frames, and Django closing the response (client gone) cancels the handler.
    Streaming needs Django's ASGI handler, which also holds the response up to
    a second for the first frame, so an `Error` a tool raises at its start
    keeps its status; under Django's WSGI handler the frames are delivered in
    one buffered response.
    """
    from django.core.handlers.asgi import ASGIRequest
    from django.http import HttpResponse, StreamingHttpResponse
    from django.views.decorators.csrf import csrf_exempt

    @csrf_exempt
    async def view(request):
        headers = {k[5:].replace("_", "-").lower(): v
                   for k, v in request.META.items() if k.startswith("HTTP_")}
        for k in ("CONTENT_TYPE", "CONTENT_LENGTH"):
            if request.META.get(k):
                headers[k.replace("_", "-").lower()] = request.META[k]
        early = server.document(request.method, request.path, headers)
        if early is None:
            early, req = await server.prepare(request.method, headers, request.body)
        else:
            req = None
        if early is None and server.wants_stream(req, headers):
            if isinstance(request, ASGIRequest):    # iterated on this view's event loop
                early, chunks = await server.begin_stream(req, headers)
            else:
                chunks = server.frames(req, headers)
            if chunks is not None:
                resp = StreamingHttpResponse(chunks, content_type="text/event-stream")
                resp["Cache-Control"] = "no-cache"
                resp["X-Accel-Buffering"] = "no"
                for k, v in server.stream_headers(req, headers):
                    resp[k] = v
                return resp
        out = early if early is not None else await server.respond(req, headers=headers)
        status, payload = out
        status, body = _encode(status, payload)
        resp = HttpResponse(b"" if request.method == "HEAD" else body, status=status,
                            content_type="application/json" if body else None)
        if request.method == "HEAD":
            resp["Content-Length"] = str(len(body))
        for k, v in server.extra_headers(request.method, headers, status,
                                         getattr(out, "headers", ())):
            resp[k] = v
        return resp

    return view


def _usable(key) -> bool:
    """A fallback key TaskTokens can verify with: a str or bytes of the 32
    bytes a signing secret needs."""
    if isinstance(key, str):
        try:
            key = key.encode("utf-8")
        except UnicodeError:
            return False
    return isinstance(key, (bytes, bytearray)) and len(key) >= 32


# Django `TaskResultStatus` values, as JobState states.
_DJANGO_STATES = {"READY": "queued", "RUNNING": "running", "SUCCESSFUL": "done",
                  "FAILED": "failed"}


class DjangoTasks(QueueRunner):
    """Run task tools on Django Tasks (`django.tasks`, Django 6.0+): a call from
    a client that declares the Tasks extension is enqueued on the task's
    backend, and `tasks/get` reads its `TaskResult` back, so the web process
    runs nothing and any worker can answer. A `QueueRunner`; experimental, see
    sections 12.3 and 13.4 of docs/design/tasks.md.

        jobs = DjangoTasks()

        @jobs.tool(mcp)
        @task
        def build_report(account: int, fmt: str = "pdf") -> dict: ...

    The task ID is a `TaskTokens` token holding the result ID, the owner key,
    and the tool, so there is no store to keep. It is signed, not encrypted:
    its holder can read those, and nothing else is in it.

    secret    the signing secret(s), as for TaskTokens; None (the default)
              signs with Django's SECRET_KEY and also verifies with
              SECRET_KEY_FALLBACKS, read when first needed, so rotating the
              key the Django way keeps issued tasks readable. SECRET_KEY must
              be at least 32 bytes (Django's generated keys are 50): a shorter
              one fails the first task request with a logged 500. A shorter
              fallback is skipped: no task ID was ever signed with it
    max_age   seconds a task is reachable after it is created (its `ttlMs`)
    salt      separates these tokens from other uses of the secret; change it
              to invalidate every token issued
    wait      None (the default): a client that cannot take a task gets the
              function run inline, in the web process. A finite number of
              seconds above 0: its call is enqueued anyway, and the web
              process waits up to that long for the result (QueueRunner)

    Django Tasks cannot cancel, so `tasks/cancel` is acknowledged and the work
    goes on. A failed task completes with an `isError` result naming only the
    exception class; the traceback stays on the server. A backend that cannot
    be read for a valid token reads as `working`, "status unavailable". One
    instance serves one MCP.
    """

    def __init__(self, *, secret=None, max_age: float = 86400.0, salt: str = "micromcp.tasks",
                 wait: float | None = None):
        super().__init__(secret=secret, salt=salt, max_age=max_age, wait=wait)

    def secrets(self):
        from django.conf import settings
        # A fallback that could not have signed a task ID (under 32 bytes,
        # or not a str or bytes) is left out, not refused: nothing verifies
        # under it, and refusing it would fail every task call while a
        # legacy key is rotated out. A short SECRET_KEY still fails (system
        # check micromcp.E003).
        return [settings.SECRET_KEY, *(k for k in getattr(settings, "SECRET_KEY_FALLBACKS", ())
                                       if _usable(k))]

    def same_job(self, a, b) -> bool:
        # A module reloaded, or `replace=True` with the same decorated
        # function: two Task objects, one function.
        return a.func is b.func

    def tool(self, mcp, *, required: bool = False, **options):
        """Register a Django task as a tool of `mcp`, as `mcp.tool` would
        register its function (name, schema, description), with `task=True`
        (`"required"` when `required=True`) and this runner; other options
        pass through to `mcp.tool`. Returns the task unchanged, so
        `.enqueue()` works as before. Use it above `@task`."""
        # The decorator's own arguments are refused at once, before any task.
        if self._mcp is not None and self._mcp is not mcp:
            raise ValueError("this DjangoTasks already serves another MCP; make one per MCP")
        for key in ("task", "runner"):
            if key in options:
                raise TypeError(f"DjangoTasks.tool sets {key}= itself")
        if not isinstance(required, bool):
            raise TypeError("required must be a bool")

        def wrap(t):
            from django.tasks import Task
            if not isinstance(t, Task):
                raise TypeError("DjangoTasks.tool registers a django.tasks Task: put it above "
                                "@task")
            if t.takes_context:
                raise ValueError(f"task {t.name!r} takes a context: a tool cannot supply "
                                 f"Django's TaskContext")
            return self.add(mcp, t.func, t, required=required, **options)
        return wrap

    # -- QueueRunner hooks --------------------------------------------------
    # Both run on micromcp's pool threads, outside Django's request cycle, so
    # stale or broken connections are closed here, as a request would, before
    # and after.
    def enqueue(self, tool, job, kwargs):
        if not job.get_backend().supports_get_result:
            # A backend that cannot report results (Django's own immediate
            # one, say) would issue a task nobody can ever read: run inline.
            return None
        from django.db import close_old_connections
        close_old_connections()
        try:
            return job.enqueue(**kwargs).id
        finally:
            close_old_connections()

    def lookup(self, tool, job, job_id):
        from django.db import close_old_connections
        from django.tasks.exceptions import TaskResultDoesNotExist, TaskResultMismatch
        close_old_connections()
        try:
            res = job.get_result(job_id)
        except (TaskResultDoesNotExist, TaskResultMismatch):
            return None
        finally:
            close_old_connections()
        # Any other exception (a database blip) reaches QueueRunner.get, which
        # logs it and answers "status unavailable".
        status = str(getattr(res.status, "value", res.status))
        when = res.finished_at or res.started_at or res.enqueued_at
        updated = when.timestamp() if when else None
        state = _DJANGO_STATES.get(status)
        if state == "done":
            return JobState("done", value=res.return_value, updated=updated)
        if state == "failed":
            # The class name only: a message or traceback can carry anything
            # the server knows, and the caller is not the server's operator.
            path = res.errors[-1].exception_class_path if res.errors else ""
            return JobState("failed", error=path.rsplit(".", 1)[-1] or None, updated=updated)
        if state is None:
            # A status this Django does not have yet: still going, by name.
            return JobState("running", message=status.lower(), updated=updated)
        return JobState(state, updated=updated)
