"""The Celery app and the MCP server's tools, shared by the web processes and
the worker: both import this module, so both see the same tasks and the same
broker. Two task tools run on the queue; `explode` always fails, to show that
a failure reaches the client as its exception class only.

Configured from the environment, as a deployment would be:
  CELERY_SPOOL     a directory for the file broker and result backend
  MCP_TASK_SECRET  32+ bytes; every web process must have the same one, or a
                   task ID issued by one process reads as unknown in another
"""
import os
import pathlib
import tempfile
import time

from celery import Celery
from celery.backends.filesystem import FilesystemBackend

from micromcp import MCP, CeleryTasks

SPOOL = pathlib.Path(os.environ["CELERY_SPOOL"])
for sub in ("queue", "control", "results"):
    (SPOOL / sub).mkdir(parents=True, exist_ok=True)


class AtomicFileBackend(FilesystemBackend):
    """Celery's file result backend, writing each result in one step.

    The stock one rewrites a result file in place, so a reader can catch it
    empty, which reads as PENDING: a job would show "running", then "queued",
    then its result. Redis and the database backends replace a result
    atomically; this one does too, by writing a temporary file and renaming
    it over the old one."""

    def set(self, key, value):
        path = self._filename(key)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=b".tmp" if isinstance(path, bytes) else ".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(value if isinstance(value, bytes) else value.encode())
        os.replace(tmp, path)


# A real broker and result backend with no service to run: files in one
# directory, shared by every process on this machine. In production these
# would be redis:// or amqp:// URLs (and the class above would go); nothing
# else here would change. "class+url" names a backend class and its URL.
app = Celery("jobs", broker="filesystem://",
             backend=f"{__name__}:AtomicFileBackend+file://{SPOOL / 'results'}")
app.conf.broker_transport_options = {
    "data_folder_in": str(SPOOL / "queue"),
    "data_folder_out": str(SPOOL / "queue"),
    # Control messages (revoke, ping) are broadcasts; the file transport
    # needs a folder of its own for them, or tasks/cancel reaches no worker.
    "control_folder": str(SPOOL / "control"),
}
app.conf.broker_connection_retry_on_startup = True
# Without this a job reads "queued" until it finishes: Celery records STARTED
# only when asked to, and STARTED is what micromcp reports as "running".
app.conf.task_track_started = True
# Take one job at a time, so a job waiting behind a busy worker is still in
# the broker, where a revoke drops it, rather than reserved by the worker.
app.conf.worker_prefetch_multiplier = 1
# A finished job reads as queued again once its result expires, so results
# must outlive the task IDs that point at them (CeleryTasks' max_age, a day).
app.conf.result_expires = 86400

mcp = MCP("celery-live", "0.0.1")
jobs = CeleryTasks(secret=os.environ["MCP_TASK_SECRET"])


@jobs.tool(mcp)
@app.task
def build_report(account: int, fmt: str = "pdf", seconds: float = 1.0) -> dict:
    """Build a report for an account."""
    time.sleep(seconds)
    # The process ID lets the suite show where the job ran.
    return {"url": f"/reports/{account}.{fmt}", "pid": os.getpid()}


@jobs.tool(mcp)
@app.task
def explode(why: str) -> dict:
    """Always fails."""
    raise RuntimeError(f"SECRET-MARKER {why}")
