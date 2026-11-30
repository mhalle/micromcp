"""The MCP server's tools. The web workers enqueue the two task tools and
read their results back; `manage.py db_worker` runs them. `explode` always
fails, to show that a failure reaches the client as its exception class only."""
import os
import time

from django.tasks import task

from micromcp import MCP, DjangoTasks

mcp = MCP("django-live", "0.0.1")
# Signs task IDs with SECRET_KEY (and verifies with SECRET_KEY_FALLBACKS).
jobs = DjangoTasks()


@jobs.tool(mcp)
@task
def build_report(account: int, fmt: str = "pdf", seconds: float = 1.0) -> dict:
    """Build a report for an account."""
    time.sleep(seconds)
    # The process ID lets the suite show where the job ran.
    return {"url": f"/reports/{account}.{fmt}", "pid": os.getpid()}


@jobs.tool(mcp)
@task
def explode(why: str) -> dict:
    """Always fails."""
    raise RuntimeError(f"SECRET-MARKER {why}")
