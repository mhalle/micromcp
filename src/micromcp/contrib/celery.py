"""Celery adapter: Celery as a task runner. Celery is imported lazily, when a
task is registered or a job is enqueued, read, or revoked, so importing
micromcp never imports Celery."""

from __future__ import annotations

from ..tasks import JobState, QueueRunner

# Celery states that are still pending or running, as JobState (state, message).
# Anything not here and not terminal is a custom state (`update_state`), which
# reads as running with the state's name as its message (design 13.5).
_CELERY_PENDING = {"PENDING": ("queued", None), "RECEIVED": ("queued", None),
                   "STARTED": ("running", None), "RETRY": ("running", "retrying")}


def _celery_error_name(exc) -> str | None:
    """The class name of what a FAILURE result holds, or None. Celery hands
    back an exception instance (rebuilt from the backend's record), but a
    backend or serializer that could not rebuild it may leave a dict or
    anything else: only a plain identifier is shown, never a message."""
    if isinstance(exc, BaseException):
        name = type(exc).__name__
    elif isinstance(exc, dict) and isinstance(exc.get("exc_type"), str):
        name = exc["exc_type"]        # Celery's own serialized-exception shape
    else:
        return None
    return name if name.isidentifier() and len(name) <= 100 else None


class CeleryTasks(QueueRunner):
    """Run task tools on Celery: a call from a client that declares the Tasks
    extension is sent to the task's queue with `apply_async`, and `tasks/get`
    reads its `AsyncResult` back from the result backend, so the web process
    runs nothing and any web worker can answer. Experimental; see section
    13.5 of docs/design/tasks.md.

        jobs = CeleryTasks(secret=os.environ["MCP_TASK_SECRET"])   # 32+ bytes

        @jobs.tool(mcp)
        @app.task
        def build_report(account: int, fmt: str = "pdf") -> dict: ...

    secret     signs the task IDs (required: Celery has no secret of its own);
               a str or bytes of at least 32 bytes, or a list to rotate;
               the same on every web worker, so any of them can read an ID
    terminate  `tasks/cancel` revokes with terminate=True, so a job already
               running is killed, not only a queued one dropped
    salt, max_age  as for QueueRunner: the signing salt, and how long a task
               is reachable after it is created (keep it at or below Celery's
               `result_expires`)
    wait       None (the default): a client that cannot take a task gets the
               function run inline, in the web process. A finite number of
               seconds above 0: its call is sent to the queue anyway, and the
               web process waits up to that long for the result (QueueRunner)

    A failed job completes with an `isError` result naming only the exception
    class; its message and traceback stay on the server. One instance serves
    one MCP.
    """

    def __init__(self, *, secret, salt: str = "micromcp.tasks", max_age: float = 86400.0,
                 terminate: bool = False, wait: float | None = None):
        if secret is None:
            # The base would fall back to secrets(), which Celery cannot
            # supply; say so here rather than at the first call.
            raise ValueError("CeleryTasks needs secret=: Celery has no secret of its own")
        if not isinstance(terminate, bool):
            raise TypeError("terminate must be a bool")
        super().__init__(secret=secret, salt=salt, max_age=max_age, wait=wait)
        self.terminate = terminate

    def tool(self, mcp, *, required: bool = False, **options):
        """Register a Celery task as a tool of `mcp`, as `mcp.tool` would
        register its function (name, schema, description), with `task=True`
        (`"required"` when `required=True`) and this runner; other options
        pass through to `mcp.tool`. Returns the task unchanged, so `.delay()`
        and `.apply_async()` work as before. Use it above `@app.task`."""

        def wrap(t):
            from celery.app.task import Task
            # isinstance sees through the PromiseProxy `@app.task` returns
            # before the app is finalized.
            if not isinstance(t, Task):
                raise TypeError("CeleryTasks.tool registers a Celery task: put it above "
                                "@app.task")
            fn = getattr(t, "__wrapped__", None)
            if fn is None:
                raise TypeError(f"Celery task {t.name!r} has no __wrapped__ function: "
                                f"register a task made with @app.task")
            if hasattr(fn, "__self__"):
                # bind=True: the function's first parameter is the Task, which
                # a tool call cannot supply and which would land in the schema.
                raise ValueError(f"Celery task {t.name!r} is bound (bind=True): a tool cannot "
                                 f"supply its `self`")
            self.add(mcp, fn, t, required=required, **options)
            return t
        return wrap

    def same_job(self, a, b) -> bool:
        # Two references to one task (the PromiseProxy and the task it
        # resolves to) wrap the same function.
        return getattr(a, "__wrapped__", a) is getattr(b, "__wrapped__", b)

    # -- QueueRunner hooks --------------------------------------------------
    def enqueue(self, tool, job, kwargs):
        from celery.backends.base import DisabledBackend
        # A job whose result is never stored would read PENDING forever: a
        # task nobody can finish reading. Run those inline. `job.backend` is
        # the app's unless the task names its own.
        if job.ignore_result or isinstance(job.backend, DisabledBackend):
            return None
        return job.apply_async(kwargs=kwargs).id

    def lookup(self, tool, job, job_id):
        # Never None: Celery reads an unknown ID as PENDING, and the signed
        # token is the proof the job was issued. A backend that cannot be read
        # raises here, and the base answers "status unavailable".
        res = job.AsyncResult(job_id)
        state = str(res.state)
        if state in _CELERY_PENDING:
            # Celery sets date_done only on finished jobs, so none here.
            kind, message = _CELERY_PENDING[state]
            return JobState(kind, message=message)
        # A finished state is cached on the AsyncResult when first read, so
        # result and date_done below come from that same read.
        done = res.date_done
        updated = done.timestamp() if hasattr(done, "timestamp") else None
        if state == "SUCCESS":
            return JobState("done", value=res.result, updated=updated)
        if state == "FAILURE":
            return JobState("failed", error=_celery_error_name(res.result), updated=updated)
        if state == "REVOKED":
            return JobState("cancelled", updated=updated)
        return JobState("running", message=state, updated=updated)

    def stop(self, tool, job, job_id):
        # A broadcast to the workers; reply=False (the default) waits for no
        # answer. A queued job is dropped when a worker meets it and then
        # reads REVOKED; a running one stops only with terminate=True.
        job.app.control.revoke(job_id, terminate=self.terminate)
