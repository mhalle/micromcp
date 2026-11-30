"""The official `mcp` 2.x client against the "interop" fixture server.

Groups (python_clients.py runs each in its own process):

    core URL LABEL MODE   the non-task surface. MODE is "auto" (server/discover),
                          "2026-07-28" (pinned, no probe), or "legacy" (the
                          2025 initialize handshake, for the legacy server)
    ask URL LABEL         ctx.ask rounds driven by the client's elicitation
                          callback, and a client without one

A LABEL starting with "wsgi" expects no progress or log notifications: the
WSGI transport answers Context tools with plain JSON by design.
"""
import base64

import mcp.types as t
from mcp.client.client import Client
from mcp.shared.exceptions import MCPError

import _support
from _support import INSTRUCTIONS, INTEROP_TOOLS, acheck, check


async def core(url, label, mode):
    _support.PREFIX = f"[mcp {label} mode={mode}] "
    streams = not label.startswith("wsgi")
    modern = mode != "legacy"
    logs = []

    async def logging_cb(params):
        logs.append(params)

    async with Client(url, mode=mode, log_level="debug", logging_callback=logging_cb) as c:
        check("negotiated version", c.protocol_version if modern else c.protocol_version[:4],
              "2026-07-28" if modern else "2025")
        sc = c.server_capabilities
        if mode == "2026-07-28":
            # Pinned, no probe: the client synthesizes an empty discover result.
            check("pinned: no capabilities were fetched", sc.tools, None)
        else:
            check("server advertises tools, and its instructions",
                  (sc.tools is not None, c.instructions), (True, INSTRUCTIONS))

        async def list_tools():
            r = await c.list_tools()
            add = next(x for x in r.tools if x.name == "add")
            return sorted(x.name for x in r.tools), add.output_schema is not None
        await acheck("list_tools: every tool, with an output schema", list_tools,
                     (INTEROP_TOOLS, True))

        async def add():
            r = await c.call_tool("add", {"a": 1, "b": 2})
            return r.is_error, r.structured_content
        await acheck("call a tool with an output schema", add,
                     (False, {"total": 3, "label": "1+2"}))

        async def boom():
            r = await c.call_tool("boom", {"msg": "zzz"})
            return r.is_error, r.content[0].text
        await acheck("a tool that raises -> isError", boom, (True, "zzz"))

        async def rpc_boom():
            try:
                await c.call_tool("rpc_boom", {})
                return "no error"
            except MCPError as e:
                return e.code, e.data
        await acheck("a tool raising micromcp.Error -> MCPError with its code and data",
                     rpc_boom, (-32099, {"why": "testing"}))

        async def bad_args():
            r = await c.call_tool("add", {"a": "x", "b": 1})
            return r.is_error, "Invalid arguments" in r.content[0].text
        await acheck("bad arguments -> isError", bad_args, (True, True))

        async def unknown():
            try:
                await c.call_tool("nope", {})
                return "no error"
            except MCPError as e:
                return e.code
        await acheck("unknown tool -> -32602", unknown, -32602)

        async def picture():
            r = await c.call_tool("picture", {})
            return ([b.type for b in r.content],
                    base64.b64decode(r.content[0].data).startswith(b"\x89PNG"))
        await acheck("image + text content", picture, (["image", "text"], True))

        async def progress():
            got = []

            async def pcb(p, total, msg):
                got.append(p)
            n0 = len(logs)
            r = await c.call_tool("stream_progress", {"n": 3}, progress_callback=pcb)
            return got, len(logs) - n0, r.structured_content
        await acheck("Context tool: progress + log notifications" +
                     ("" if streams else " (WSGI: none, by design)"), progress,
                     ([1, 2, 3] if streams else [], 3 if streams else 0, {"steps": 3}))

        async def task_inline():
            # The SDK client declares no Tasks extension, so task=True runs inline.
            r = await c.call_tool("slow_square", {"x": 5, "steps": 1, "delay": 0.01})
            return r.structured_content
        await acheck("task=True tool runs inline for a non-declaring client", task_inline,
                     {"total": 25, "label": "5^2"})

        async def required():
            try:
                r = await c.call_tool("must_task", {"x": 1})
                return r.structured_content
            except MCPError as e:
                return e.code
        # A 2025-era request never gets a task: a required tool runs inline there.
        await acheck("task='required' (modern: -32021; legacy: inline)", required,
                     -32021 if modern else {"doubled": 2})

        async def resources():
            rs = await c.list_resources()
            ts = await c.list_resource_templates()
            r1 = await c.read_resource("info://about")
            r2 = await c.read_resource("data://blob")
            r3 = await c.read_resource("item://9")
            return (sorted(str(r.uri) for r in rs.resources),
                    [x.uri_template for x in ts.resource_templates], r1.contents[0].text,
                    base64.b64decode(r2.contents[0].blob), r3.contents[0].text)
        await acheck("resources: list, templates, read text/blob/template", resources,
                     (["data://blob", "info://about"], ["item://{item_id}"],
                      "micromcp interop server", b"\x00\x01\x02binary", '{"id": 9}'))

        async def resource_errors():
            out = []
            for uri in ("item://abc", "nothing://here"):
                try:
                    await c.read_resource(uri)
                    out.append("no error")
                except MCPError:
                    out.append("MCPError")
            return out
        await acheck("bad template parameter and unknown resource -> MCPError",
                     resource_errors, ["MCPError", "MCPError"])

        async def prompts():
            ps = await c.list_prompts()
            r = await c.get_prompt("greet", {"name": "Bo", "times": "2"})
            return [p.name for p in ps.prompts], r.messages[0].content.text
        await acheck("prompts: list + get (a non-str argument)", prompts,
                     (["greet"], "Hello Bo Hello Bo "))

        async def twice():
            # mcp 2.3 caches cacheable results per ttlMs; micromcp sends ttlMs 0.
            a = await c.list_tools()
            b = await c.list_tools()
            return len(a.tools), len(b.tools)
        await acheck("list_tools twice (the response cache honors ttlMs 0)", twice,
                     (len(INTEROP_TOOLS), len(INTEROP_TOOLS)))

        async def still_usable():
            r = await c.call_tool("echo", {"text": "ok"})
            return r.content[0].text
        await acheck("session still usable after every error above", still_usable, "ok")


async def ask(url, label):
    _support.PREFIX = f"[mcp ask {label}] "
    asked = []

    async def answer(ctx, params):
        asked.append(params.message)
        msg = params.message
        if "Delete" in msg:
            return t.ElicitResult(action="accept", content={"confirm": True, "note": "from the SDK"})
        if "name" in msg:
            return t.ElicitResult(action="accept", content={"name": "Ada"})
        if "color" in msg:
            return t.ElicitResult(action="accept", content={"color": "green"})
        if "Proceed" in msg:
            return t.ElicitResult(action="decline")
        return t.ElicitResult(action="cancel")

    async with Client(url, elicitation_callback=answer) as c:
        check("negotiated 2026-07-28", c.protocol_version, "2026-07-28")

        async def cleanup():
            r = await c.call_tool("cleanup", {"folder": "/tmp/x"})
            sc = r.structured_content
            return r.is_error, sc.get("deleted"), sc.get("note"), sc.get("runs", 0) >= 2
        await acheck("cleanup: the client drove the round; the handler ran again (replay)",
                     cleanup, (False, 14, "from the SDK", True))
        check("  the user was asked once", asked, ["Delete 14 files in /tmp/x?"])

        async def two():
            n = len(asked)
            r = await c.call_tool("two_rounds", {})
            return r.structured_content, len(asked) - n
        await acheck("two rounds: both answers arrive", two,
                     ({"name": "Ada", "color": "green"}, 2))

        async def sync_declined():
            r = await c.call_tool("fallback", {})
            return r.content[0].text
        await acheck("sync handler: ask_sync, declined", sync_declined, "asked: decline")

    async with Client(url) as c2:   # no elicitation callback: the capability is not declared
        async def falls_back():
            r = await c2.call_tool("fallback", {})
            return r.content[0].text
        await acheck("a client without elicitation: can_ask is false, the tool falls back",
                     falls_back, "cannot ask: proceeding with defaults")

        async def unguarded():
            try:
                await c2.call_tool("cleanup", {"folder": "/tmp/x"})
                return "no error"
            except MCPError as e:
                return e.code, (e.data or {}).get("requiredCapabilities")
        await acheck("  an unguarded ask -> -32021 naming the capability to declare", unguarded,
                     (-32021, {"elicitation": {}}))
        await acheck("  the session is still usable afterwards", falls_back,
                     "cannot ask: proceeding with defaults")


GROUPS = {"core": core, "ask": ask}
