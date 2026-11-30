"""The micromcp servers the client suites drive, one per process.

    python fixture_server.py --app interop|tasks --kind asgi|wsgi
                             [--legacy] [--max-tasks N] [--task-timeout S]

It binds 127.0.0.1 on a port the OS picks, prints "READY <port>" on stdout,
and serves /mcp until it is killed. Binding here, rather than taking a port
from the parent, leaves no window in which another process can take the port.

Two registries, because the suites came from two rigs whose tools disagree on
names ("boom", "must_task"):

    interop  everything the Python clients and the mcp 1.x client exercise:
             plain tools, content, progress, resources, prompts, task tools,
             and the ctx.ask tools
    tasks    the tool set the TypeScript Tasks client exercises

Public API only, with today's rules: task tools run here need
tasks=MemoryTaskStore(), and questions in ordinary calls need secret=.
"""
import argparse
import asyncio
import socket
import sys
import time
from typing import TypedDict

from micromcp import (MCP, ASGIServer, Context, Error, MemoryTaskStore, Server, image_content,
                      new_secret, result, text_content)

INSTRUCTIONS = "Test server for client interop."

# ── interop ──────────────────────────────────────────────────────────────────
interop = MCP("interop", "1.0.0", instructions=INSTRUCTIONS)

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c63000100000500010d0a2db40000000049454e44ae426082")


class Sum(TypedDict):
    total: int
    label: str


@interop.tool
def add(a: int, b: int) -> Sum:
    """Add two integers."""
    return {"total": a + b, "label": f"{a}+{b}"}


@interop.tool
def echo(text: str, times: int = 1) -> str:
    """Echo text."""
    return text * times


@interop.tool
def boom(msg: str = "kaboom") -> str:
    """Always raises."""
    raise ValueError(msg)


@interop.tool
def rpc_boom() -> str:
    """Raises micromcp.Error."""
    raise Error(-32099, "custom rpc failure", data={"why": "testing"})


@interop.tool
def picture() -> dict:
    """Returns image and text content."""
    return result([image_content(PNG, "image/png"), text_content("a 1x1 pixel")])


@interop.tool
async def stream_progress(n: int, ctx: Context) -> dict:
    """Streams progress and log notifications (not a task)."""
    for i in range(1, n + 1):
        await ctx.report_progress(i, n, f"step {i}")
        await ctx.info(f"log {i}")
        await asyncio.sleep(0.02)
    return {"steps": n}


@interop.tool(task=True)
async def slow_square(x: int, ctx: Context, steps: int = 5, delay: float = 0.3) -> Sum:
    """Async task with progress messages."""
    for i in range(1, steps + 1):
        await ctx.report_progress(i, steps, f"step {i} of {steps}")
        await asyncio.sleep(delay)
    return {"total": x * x, "label": f"{x}^2"}


@interop.tool(task=True)
def sync_poll(seconds: float, ctx: Context) -> dict:
    """Sync task that polls ctx.cancelled."""
    end = time.time() + seconds
    n = 0
    while time.time() < end:
        if ctx.cancelled:
            return {"cancelled_after": n}
        n += 1
        ctx.set_status(f"tick {n}")
        time.sleep(0.05)
    return {"ticks": n}


@interop.tool(task=True)
async def task_boom(delay: float = 0.1) -> str:
    """Task that raises an ordinary exception."""
    await asyncio.sleep(delay)
    raise RuntimeError("task went boom")


@interop.tool(task=True)
async def task_rpc_error(delay: float = 0.1) -> str:
    """Task that raises micromcp.Error."""
    await asyncio.sleep(delay)
    raise Error(-32050, "task rpc failure", data={"detail": 42})


@interop.tool(task="required")
async def must_task(x: int) -> dict:
    """Task-required tool."""
    await asyncio.sleep(0.1)
    return {"doubled": x * 2}


@interop.tool(task=True)
async def long_running(seconds: float = 30.0) -> dict:
    """Long-running async task for cancel and timeout tests."""
    end = time.time() + seconds
    while time.time() < end:
        await asyncio.sleep(0.05)
    return {"finished": True}


@interop.tool(task=True)
def quick_task(word: str) -> str:
    """Task tool that returns plain text quickly."""
    return word.upper()


# Questions. The counter shows the replay: an ordinary call that asks runs its
# handler once per round.
RUNS = {"cleanup": 0}


@interop.tool(destructive=True)
async def cleanup(folder: str, ctx: Context) -> dict:
    """Ask before deleting."""
    RUNS["cleanup"] += 1
    answer = await ctx.ask(f"Delete 14 files in {folder}?", {"confirm": bool, "note": str | None})
    if not answer.accepted or not answer["confirm"]:
        return {"deleted": 0, "action": answer.action, "runs": RUNS["cleanup"]}
    return {"deleted": 14, "note": answer.get("note"), "runs": RUNS["cleanup"]}


@interop.tool
async def two_rounds(ctx: Context) -> dict:
    """Two questions, one after the other."""
    a = await ctx.ask("Your name?", {"name": str})
    if not a.accepted:
        return {"gave_up": True}
    b = await ctx.ask(f"Favorite color, {a['name']}?", {"color": str})
    return {"name": a["name"], "color": b.get("color")}


@interop.tool
def fallback(ctx: Context) -> str:
    """Asks if it can, else proceeds."""
    if not ctx.can_ask:
        return "cannot ask: proceeding with defaults"
    return "asked: " + ctx.ask_sync("Proceed?", {"ok": bool}).action


@interop.tool(task=True)
async def long_job(ctx: Context) -> dict:
    """A task that pauses for an answer."""
    a = await ctx.ask("Continue the long job?", {"go": bool})
    return {"went": bool(a.accepted and a["go"])}


@interop.resource("info://about", mime_type="text/plain")
def about() -> str:
    return "micromcp interop server"


@interop.resource("data://blob", mime_type="application/octet-stream")
def blob() -> bytes:
    return b"\x00\x01\x02binary"


@interop.resource("item://{item_id}", mime_type="application/json")
def item(item_id: int) -> str:
    return '{"id": %d}' % item_id


@interop.prompt
def greet(name: str, times: int = 1) -> list:
    """Greeting prompt."""
    return [{"role": "user", "content": {"type": "text", "text": f"Hello {name} " * times}}]


# ── tasks (the TypeScript Tasks client) ─────────────────────────────────────
tasks = MCP("tasks-interop", "0.0.1")


@tasks.tool(task=True)
async def render(frames: int, ctx: Context) -> dict:
    """Render frames, reporting each one."""
    for i in range(1, frames + 1):
        await asyncio.sleep(0.05)
        await ctx.report_progress(i, frames, f"frame {i} of {frames}")
    return {"frames": frames, "as_task": ctx.task_id is not None}


@tasks.tool(name="boom", task=True)
async def task_kaboom() -> str:
    """Raises an ordinary exception."""
    await asyncio.sleep(0.05)
    raise ValueError("kaboom")


@tasks.tool(task=True)
async def rpc_fail() -> str:
    """Raises a JSON-RPC error."""
    await asyncio.sleep(0.05)
    raise Error(-32603, "backend unavailable", data={"retry": False})


@tasks.tool(task=True)
async def forever() -> str:
    """Runs until cancelled."""
    await asyncio.sleep(600)
    return "never"


@tasks.tool(task=True)
def crunch(ctx: Context) -> str:
    """A sync handler that polls for cancellation."""
    for _ in range(3000):
        if ctx.cancelled:
            return "stopped"
        time.sleep(0.02)
    return "finished"


@tasks.tool(name="must_task", task="required")
async def must_task_n(n: int) -> dict:
    """Only runs as a task."""
    await asyncio.sleep(0.05)
    return {"n": n * 2}


@tasks.tool
def plain(x: int) -> dict:
    """An ordinary tool."""
    return {"x": x + 1}


APPS = {"interop": interop, "tasks": tasks}


def build(app, kind, *, legacy=False, max_tasks=64, task_timeout=3600.0):
    kw = dict(path="/mcp", tasks=MemoryTaskStore(), task_poll=0.1, secret=new_secret(),
              max_tasks=max_tasks, task_timeout=task_timeout)
    if legacy:
        kw["legacy"] = "stateless"
    return (ASGIServer if kind == "asgi" else Server)(APPS[app], **kw)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--app", choices=sorted(APPS), default="interop")
    p.add_argument("--kind", choices=("asgi", "wsgi"), required=True)
    p.add_argument("--legacy", action="store_true")
    p.add_argument("--max-tasks", type=int, default=64)
    p.add_argument("--task-timeout", type=float, default=3600.0)
    a = p.parse_args()
    app = build(a.app, a.kind, legacy=a.legacy, max_tasks=a.max_tasks,
                task_timeout=a.task_timeout)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    # Connections that arrive before the loop starts wait in the backlog.
    print(f"READY {sock.getsockname()[1]}", flush=True)
    if a.kind == "asgi":
        import uvicorn
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    else:
        import waitress
        waitress.serve(app, sockets=[sock], threads=8, _quiet=True)


if __name__ == "__main__":
    sys.exit(main())
