"""The MCP server's tools, imported at startup by micromcp.django (as admin.py
is). The process ID in some results lets the live suite show where each one
ran: a web process or `manage.py db_worker`."""
import asyncio
import os
import re
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.tasks import task

from micromcp import Context, Principal
from micromcp.django import aget_user, get_user, jobs, mcp, permission_required


@mcp.tool
def echo(text: str) -> str:
    """Say it back."""
    return text


@mcp.tool(guards=[permission_required("auth.view_user")])
def user_directory() -> dict:
    """Every username; only for users who may view users."""
    users = get_user_model().objects.order_by("username").values_list("username", flat=True)
    return {"usernames": list(users)}


@mcp.tool
async def whoami(who: Principal) -> dict:
    """Who the server says you are."""
    user = await aget_user(who)
    return {"sub": who["sub"], "username": user.username, "pid": os.getpid()}


@jobs.tool(mcp)
@task
def whose_job(note: str, who: Principal) -> dict:
    """Runs in the queue worker and reports who asked."""
    user = get_user(who)          # a query by primary key in the worker
    return {"note": note, "who": dict(who), "who_type": type(who).__name__,
            "user_pk": user.pk, "username": user.username, "pid": os.getpid()}


@jobs.tool(mcp)
@task
def slow_job(seconds: float) -> dict:
    """Takes `seconds` in the queue worker."""
    time.sleep(seconds)
    return {"slept": seconds, "pid": os.getpid()}


@mcp.tool
async def count_up(n: int, ctx: Context, gate: str = "") -> dict:
    """Reports progress n times. With `gate` (the suite's streaming check),
    waits after the first report for a file of that name in
    settings.GATE_DIR, for up to five seconds: a client that receives the
    first report while the call is still open can make the file, so the
    result says whether the report arrived before the call ended."""
    opened = None
    for i in range(n):
        await ctx.report_progress(i + 1, n)
        if i == 0 and gate and settings.GATE_DIR and re.fullmatch(r"[0-9a-f]{32}", gate):
            path = os.path.join(settings.GATE_DIR, gate)
            end = time.monotonic() + 5.0
            opened = False
            while time.monotonic() < end:
                if os.path.exists(path):
                    opened = True
                    break
                await asyncio.sleep(0.05)
    return {"n": n, "gate_opened": opened, "pid": os.getpid()}
