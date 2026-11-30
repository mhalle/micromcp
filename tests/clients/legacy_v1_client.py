"""The `mcp` 1.x client (the 2025 handshake era) against a legacy="stateless"
micromcp server. legacy_v1.py runs this file in its own isolated environment,
since mcp 1.x cannot be installed beside mcp 2.x: so it imports nothing from
this directory and nothing but the standard library and mcp 1.x.

    python legacy_v1_client.py LABEL=URL [LABEL=URL ...]

This client is what caught errors sent under HTTP 4xx/5xx: it tore its whole
session down on them. Hence the checks that the session still answers after
every kind of error.
"""
import asyncio
import base64
import sys
from importlib.metadata import version

import mcp.types as t
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError

OK = FAIL = 0
PREFIX = ""


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {PREFIX}{label}", flush=True)
    if not good:
        print(f"        got  {got!r}\n        want {want!r}", flush=True)


async def acheck(label, fn, want, timeout=20):
    try:
        got = await asyncio.wait_for(fn(), timeout)
    except Exception as e:  # noqa: BLE001 - reported as the got value
        got = f"raised {type(e).__name__}: {e}".replace("\n", " ")[:400]
    check(label, got, want)


async def code_of(coro):
    """The JSON-RPC error code a request ends with, or "no error"."""
    try:
        await coro
        return "no error"
    except McpError as e:
        return e.error.code


async def run(label, url):
    global PREFIX
    PREFIX = f"[mcp 1.x {label}] "
    streams = not label.startswith("wsgi")
    progress = []

    async def on_progress(p, total, msg):
        progress.append(p)

    async with streamablehttp_client(url) as (read, write, _), \
            ClientSession(read, write) as s:
        init = await asyncio.wait_for(s.initialize(), 20)
        check("initialize: a 2025 protocol version", init.protocolVersion[:4], "2025")
        check("initialize: tools capability and instructions",
              (init.capabilities.tools is not None, init.instructions),
              (True, "Test server for client interop."))

        async def tools():
            return len((await s.list_tools()).tools) > 10
        await acheck("list_tools", tools, True)

        async def add():
            r = await s.call_tool("add", {"a": 1, "b": 2})
            return r.isError, r.structuredContent
        await acheck("call a tool with an output schema", add,
                     (False, {"total": 3, "label": "1+2"}))

        # Each kind of error, then proof the session survived it.
        await acheck("unknown tool -> -32602",
                     lambda: code_of(s.call_tool("nope", {})), -32602)

        async def bad_args():
            r = await s.call_tool("add", {"a": "x"})
            return r.isError
        await acheck("bad arguments -> isError", bad_args, True)
        await acheck("a tool raising micromcp.Error -> its code",
                     lambda: code_of(s.call_tool("rpc_boom", {})), -32099)

        async def boom():
            r = await s.call_tool("boom", {"msg": "zzz"})
            return r.isError, r.content[0].text
        await acheck("a tool that raises -> isError", boom, (True, "zzz"))
        await acheck("unknown resource -> -32002 (resource not found)",
                     lambda: code_of(s.read_resource("nothing://here")), -32002)
        await acheck("prompt with a missing argument -> -32602",
                     lambda: code_of(s.get_prompt("greet", {})), -32602)
        await acheck("session still answers after every error", tools, True)

        async def resources():
            a = await s.read_resource("info://about")
            b = await s.read_resource("data://blob")
            return a.contents[0].text, base64.b64decode(b.contents[0].blob)
        await acheck("read text and blob resources", resources,
                     ("micromcp interop server", b"\x00\x01\x02binary"))

        async def prompt():
            r = await s.get_prompt("greet", {"name": "Bo", "times": "2"})
            return r.messages[0].content.text
        await acheck("get a prompt", prompt, "Hello Bo Hello Bo ")

        async def picture():
            r = await s.call_tool("picture", {})
            return [b.type for b in r.content]
        await acheck("image + text content", picture, ["image", "text"])

        async def required():
            # A 2025-era request never gets a task: a required tool runs inline.
            return (await s.call_tool("must_task", {"x": 1})).structuredContent
        await acheck("task='required' tool runs inline", required, {"doubled": 2})

        async def set_level():
            return isinstance(await s.set_logging_level("info"), t.EmptyResult)
        await acheck("logging/setLevel", set_level, True)

        async def with_progress():
            r = await s.call_tool("stream_progress", {"n": 2}, progress_callback=on_progress)
            return r.structuredContent, progress
        await acheck("Context tool with a progress callback" +
                     ("" if streams else " (WSGI: no notifications, by design)"),
                     with_progress, ({"steps": 2}, [1, 2] if streams else []))

        async def ping():
            return isinstance(await s.send_ping(), t.EmptyResult)
        await acheck("ping", ping, True)
        await acheck("session still answers at the end", tools, True)


async def main():
    print(f"mcp {version('mcp')} on Python {sys.version.split()[0]}", flush=True)
    for arg in sys.argv[1:]:
        label, url = arg.split("=", 1)
        try:
            await run(label, url)
        except Exception as e:  # noqa: BLE001 - a dead session is this suite's failure mode
            check(f"[{label}] the session survived to the end",
                  f"{type(e).__name__}: {e}"[:400], "survived")
    print(f"\n{OK} passed, {FAIL} failed", flush=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
