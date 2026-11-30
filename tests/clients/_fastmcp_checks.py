"""FastMCP's client (with and without the fastmcp-tasks package) against the
"interop" fixture server.

Groups (python_clients.py runs each in its own process, because importing
fastmcp_tasks switches task support on for every FastMCP client in the
process, and "nocap" must run without it):

    core URL LABEL MODE   the non-task surface; MODE "auto" or "legacy"
    tasks URL LABEL       the Tasks extension: transparent call, handle, status
                          messages, cancel, tool error, JSON-RPC failure,
                          required, unknown IDs, timeouts, concurrency
    nocap URL LABEL       a client that does not declare the extension
    ask URL LABEL         a task that asks (answered through tasks/update) and
                          an ordinary call that asks
    mixed URL LABEL [legacy]
                          the mcp SDK client with FastMCP's TasksClientExtension;
                          with "legacy", FastMCP in mode="legacy" too
    busy URL LABEL        a server started with max_tasks=2, task_timeout=2
"""
import asyncio
import base64
import json
import secrets
import sys
import time
import urllib.error
import urllib.request

from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError

import _support
from _support import INSTRUCTIONS, INTEROP_TOOLS, acheck, check

TASKS_EXT = "io.modelcontextprotocol/tasks"


async def core(url, label, mode):
    _support.PREFIX = f"[fastmcp {label} mode={mode}] "
    streams = not label.startswith("wsgi")
    logs = []

    async def log_handler(msg):
        logs.append(msg)

    async with Client(url, mode=mode, log_handler=log_handler) as c:
        pv = getattr(c.session, "protocol_version", None) or ""
        check("negotiated version", pv if mode == "auto" else pv[:4],
              "2026-07-28" if mode == "auto" else "2025")
        check("server instructions", getattr(c.session, "instructions", None), INSTRUCTIONS)

        async def list_tools():
            tools = {x.name: x for x in await c.list_tools()}
            props = tools["slow_square"].input_schema["properties"]
            return (sorted(tools), tools["add"].output_schema is not None, "x" in props,
                    "ctx" in props)
        await acheck("list_tools (+ outputSchema, Context hidden)", list_tools,
                     (INTEROP_TOOLS, True, True, False))

        async def add():
            r = await c.call_tool("add", {"a": 2, "b": 40})
            return r.structured_content, r.data.total
        await acheck("call a typed tool with an output schema", add,
                     ({"total": 42, "label": "2+40"}, 42))

        async def echo():
            r = await c.call_tool("echo", {"text": "ab", "times": 3})
            return r.content[0].text
        await acheck("call a str tool", echo, "ababab")

        async def boom():
            try:
                await c.call_tool("boom", {"msg": "bad thing"})
                raised = None
            except ToolError as e:
                raised = "bad thing" in str(e)
            r = await c.call_tool("boom", {}, raise_on_error=False)
            return raised, r.is_error, r.content[0].text
        await acheck("a tool that raises -> ToolError / isError", boom, (True, True, "kaboom"))

        async def rpc_boom():
            try:
                await c.call_tool("rpc_boom", {})
                return "no error"
            except MCPError as e:
                return e.code, e.data
            except ToolError as e:
                return f"ToolError (code lost): {e}"
        await acheck("a tool raising micromcp.Error -> MCPError", rpc_boom,
                     (-32099, {"why": "testing"}))

        async def picture():
            r = await c.call_tool("picture", {})
            return ([b.type for b in r.content], r.content[0].mime_type,
                    base64.b64decode(r.content[0].data).startswith(b"\x89PNG"))
        await acheck("image + text content", picture, (["image", "text"], "image/png", True))

        async def bad_args():
            r = await c.call_tool("add", {"a": "x", "b": 1}, raise_on_error=False)
            return r.is_error, "Invalid arguments" in r.content[0].text
        await acheck("bad arguments -> isError", bad_args, (True, True))

        async def missing_arg():
            r = await c.call_tool("add", {"a": 1}, raise_on_error=False)
            return r.is_error
        await acheck("missing argument -> isError", missing_arg, True)

        async def unknown_tool():
            try:
                await c.call_tool("nope", {})
                return "no error"
            except (MCPError, ToolError):
                return "error"
        await acheck("unknown tool -> error", unknown_tool, "error")

        async def progress():
            got = []

            async def ph(p, total, msg):
                got.append((p, msg))
            n0 = len(logs)
            r = await c.call_tool("stream_progress", {"n": 3}, progress_handler=ph)
            return [g[0] for g in got], len(logs) - n0, r.structured_content
        await acheck("Context tool: progress + log notifications" +
                     ("" if streams else " (WSGI: none, by design)"), progress,
                     ([1, 2, 3] if streams else [], 3 if streams else 0, {"steps": 3}))

        async def resources():
            rs = await c.list_resources()
            ts = await c.list_resource_templates()
            return sorted(str(r.uri) for r in rs), [x.uri_template for x in ts]
        await acheck("list resources + templates", resources,
                     (["data://blob", "info://about"], ["item://{item_id}"]))

        async def reads():
            a = await c.read_resource("info://about")
            b = await c.read_resource("data://blob")
            t = await c.read_resource("item://5")
            return a[0].text, base64.b64decode(b[0].blob), t[0].text
        await acheck("read text, blob, and templated resources", reads,
                     ("micromcp interop server", b"\x00\x01\x02binary", '{"id": 5}'))

        async def read_errors():
            out = []
            for uri in ("item://abc", "nothing://here"):
                try:
                    await c.read_resource(uri)
                    out.append("no error")
                except Exception:  # noqa: BLE001 - FastMCP wraps it in its own types
                    out.append("error")
            return out
        await acheck("bad template parameter and unknown resource -> error", read_errors,
                     ["error", "error"])

        async def prompts():
            ps = await c.list_prompts()
            r = await c.get_prompt("greet", {"name": "Ann", "times": 2})
            return [p.name for p in ps], r.messages[0].content.text
        await acheck("list + get prompt (a non-str argument)", prompts,
                     (["greet"], "Hello Ann Hello Ann "))

        async def prompt_missing():
            try:
                await c.get_prompt("greet", {})
                return "no error"
            except Exception:  # noqa: BLE001
                return "error"
        await acheck("get prompt with a missing argument -> error", prompt_missing, "error")

        async def ping():
            # ping does not exist in 2026-07-28; FastMCP's Client.ping() still
            # sends it on a modern connection, and micromcp refuses it.
            try:
                return await c.ping()
            except MCPError:
                return "refused"
        await acheck("ping (legacy: answered; modern: refused)", ping,
                     True if mode == "legacy" else "refused")

        async def still_usable():
            return (await c.call_tool("echo", {"text": "ok"})).content[0].text
        await acheck("session still usable after every error above", still_usable, "ok")


async def tasks(url, label):
    import fastmcp_tasks  # noqa: F401 - registers the client half of the Tasks extension
    from fastmcp_tasks import call_tool_task
    from fastmcp_tasks.client import _send_cancel, _send_get, _send_update
    _support.PREFIX = f"[fastmcp-tasks {label}] "

    async with Client(url) as c:
        caps = getattr(c.session, "server_capabilities", None)
        check("server advertises the Tasks extension",
              TASKS_EXT in ((caps.extensions or {}) if caps is not None else {}), True)

        async def transparent():
            r = await c.call_tool("slow_square", {"x": 7, "steps": 3, "delay": 0.2})
            return r.is_error, r.structured_content, getattr(r.data, "total", None)
        await acheck("transparent call_tool on a task tool -> final result", transparent,
                     (False, {"total": 49, "label": "7^2"}, 49))

        async def transparent_text():
            r = await c.call_tool("quick_task", {"word": "hello"})
            return r.is_error, r.content[0].text if r.content else None
        await acheck("transparent call_tool on a sync text task tool", transparent_text,
                     (False, "HELLO"))

        async def handle():
            t = await call_tool_task(c, "slow_square", {"x": 3, "steps": 5, "delay": 0.4})
            cr = t.create_result
            shape = (cr.status, cr.poll_interval_ms, isinstance(cr.ttl_ms, int),
                     bool(cr.created_at and cr.last_updated_at))
            seen = []
            for _ in range(40):
                s = await t.status()
                if s.status_message and (not seen or seen[-1] != s.status_message):
                    seen.append(s.status_message)
                if s.status != "working":
                    break
                await asyncio.sleep(0.15)
            final = await t.wait(timeout=20)
            res = await t.result()
            return shape, len(seen) >= 2, final.status, getattr(res.data, "total", None)
        await acheck("call_tool_task handle: create shape, status messages, wait, result",
                     handle, (("working", 100, True, True), True, "completed", 9))

        async def await_handle():
            t = await call_tool_task(c, "must_task", {"x": 21})
            return (await t).data
        await acheck("await a ToolTask handle (task='required' tool)", await_handle,
                     {"doubled": 42})

        async def cancel_async():
            t = await call_tool_task(c, "long_running", {"seconds": 30})
            await asyncio.sleep(0.3)
            await t.cancel()
            final = await t.wait(timeout=10)
            try:
                await t.result()
                raised = False
            except ToolError:
                raised = True
            return final.status, raised
        await acheck("cancel an async task -> cancelled; result() raises ToolError",
                     cancel_async, ("cancelled", True))

        async def cancel_sync():
            t = await call_tool_task(c, "sync_poll", {"seconds": 20})
            await asyncio.sleep(0.4)
            before = (await t.status()).status
            await t.cancel()
            return before, (await t.wait(timeout=10)).status
        await acheck("cancel a sync (ctx.cancelled-polling) task -> cancelled", cancel_sync,
                     ("working", "cancelled"))

        async def cancel_finished():
            t = await call_tool_task(c, "quick_task", {"word": "x"})
            await t.wait(timeout=10)
            await t.cancel()
            return (await t.status()).status
        await acheck("cancel a completed task -> acknowledged, stays completed",
                     cancel_finished, "completed")

        async def tool_error():
            r = await c.call_tool("task_boom", {}, raise_on_error=False)
            try:
                await c.call_tool("task_boom", {})
                raised = False
            except ToolError:
                raised = True
            return r.is_error, raised
        await acheck("a task raising an ordinary exception -> isError (ToolError)", tool_error,
                     (True, True))

        async def tool_error_handle():
            t = await call_tool_task(c, "task_boom", {})
            final = await t.wait(timeout=10)
            return final.status, (final.result or {}).get("isError")
        await acheck("  through a handle: status completed, result.isError", tool_error_handle,
                     ("completed", True))

        async def rpc_fail():
            t = await call_tool_task(c, "task_rpc_error", {})
            final = await t.wait(timeout=10)
            try:
                await t.result()
                raised = None
            except ToolError as e:
                raised = "task rpc failure" in str(e)
            err = final.error or {}
            return final.status, err.get("code"), err.get("data"), raised
        await acheck("a task raising micromcp.Error -> failed with the error; result() raises",
                     rpc_fail, ("failed", -32050, {"detail": 42}, True))

        async def rpc_fail_transparent():
            try:
                await c.call_tool("task_rpc_error", {})
                return "no error"
            except ToolError as e:
                return "task rpc failure" in str(e)
        await acheck("  transparent call_tool on the failed task raises ToolError(message)",
                     rpc_fail_transparent, True)

        async def required():
            return (await c.call_tool("must_task", {"x": 5})).data
        await acheck("task='required' tool via transparent call_tool", required, {"doubled": 10})

        async def immediate():
            r = await c.call_tool("add", {"a": 2, "b": 3})
            try:
                await call_tool_task(c, "add", {"a": 1, "b": 1})
                raised = False
            except ToolError:
                raised = True
            return r.structured_content, raised
        await acheck("a tool without task= answers inline; call_tool_task refuses it",
                     immediate, ({"total": 5, "label": "2+3"}, True))

        async def bad_args():
            r = await c.call_tool("slow_square", {"x": "nope"}, raise_on_error=False)
            try:
                await call_tool_task(c, "slow_square", {"x": "nope"})
                raised = False
            except ToolError:
                raised = True
            return r.is_error, "Invalid arguments" in r.content[0].text, raised
        await acheck("bad arguments to a task tool -> immediate isError, no task", bad_args,
                     (True, True, True))

        async def unknown_id():
            tid = secrets.token_urlsafe(32)
            out = {}
            for name, fn, args in (("get", _send_get, ()), ("cancel", _send_cancel, ()),
                                   ("update", _send_update, ({},))):
                try:
                    await fn(c.session, tid, *args)
                    out[name] = "no error"
                except MCPError as e:
                    out[name] = e.code
            return out
        await acheck("unknown taskId -> -32602 on get, cancel, update", unknown_id,
                     {"get": -32602, "cancel": -32602, "update": -32602})

        async def update_ack():
            t = await call_tool_task(c, "long_running", {"seconds": 2})
            await _send_update(c.session, t.task_id, {"nokey": {"action": "accept"}})
            await t.cancel()
            return "acknowledged"
        await acheck("tasks/update with an unknown key on a live task -> empty ack", update_ack,
                     "acknowledged")

        async def with_progress_handler():
            async def ph(p, total, msg):
                pass
            r = await c.call_tool("slow_square", {"x": 2, "steps": 3, "delay": 0.2},
                                  progress_handler=ph)
            return getattr(r.data, "total", None)
        await acheck("a progress_handler on a tasked call does not get in the way",
                     with_progress_handler, 4)

        async def timeout_drive():
            t0 = time.time()
            try:
                await c.call_tool("long_running", {"seconds": 10}, timeout=1)
                return "no timeout"
            except Exception:  # noqa: BLE001 - FastMCP's timeout type varies
                return time.time() - t0 < 5
        await acheck("call_tool(timeout=1) on a long task times out promptly", timeout_drive,
                     True)

        async def concurrent():
            rs = await asyncio.gather(*[c.call_tool("slow_square", {"x": i, "steps": 2,
                                                                    "delay": 0.1})
                                        for i in range(8)])
            return [r.structured_content["total"] for r in rs]
        await acheck("8 concurrent tasked calls", concurrent, [i * i for i in range(8)])


async def nocap(url, label):
    _support.PREFIX = f"[fastmcp-nocap {label}] "
    check("fastmcp_tasks is not imported in this process", "fastmcp_tasks" in sys.modules, False)
    async with Client(url) as c:
        async def inline():
            r = await c.call_tool("slow_square", {"x": 4, "steps": 2, "delay": 0.05})
            return r.structured_content
        await acheck("task=True tool runs inline for a non-declaring client", inline,
                     {"total": 16, "label": "4^2"})

        async def required():
            try:
                await c.call_tool("must_task", {"x": 1})
                return "no error"
            except MCPError as e:
                return e.code, TASKS_EXT in json.dumps(e.data)
            except ToolError as e:
                return f"ToolError (code lost): {e}"
        await acheck("task='required' tool -> -32021 naming the extension", required,
                     (-32021, True))

        async def still_usable():
            return (await c.call_tool("add", {"a": 1, "b": 2})).structured_content["total"]
        await acheck("session usable after -32021", still_usable, 3)

    def raw_get():
        # tasks/get from a client that did not declare the capability.
        body = {"jsonrpc": "2.0", "id": 1, "method": "tasks/get",
                "params": {"taskId": "abc", "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "raw", "version": "1"},
                    "io.modelcontextprotocol/clientCapabilities": {}}}}
        req = urllib.request.Request(url, json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tasks/get",
            "Mcp-Name": "abc"})   # tasks/* routes on the task ID; without it: -32020
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read()).get("error", {}).get("code")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()).get("error", {}).get("code")
    await acheck("raw tasks/get from a non-declaring client -> -32021 (HTTP 400)",
                 lambda: asyncio.to_thread(raw_get), (400, -32021))


async def ask(url, label):
    import fastmcp_tasks  # noqa: F401 - task support, so a tasked call is polled
    _support.PREFIX = f"[fastmcp ask {label}] "
    asked = []

    async def handler(message, response_type, params, context):
        asked.append(message)
        if "long job" in message:
            return {"go": True}
        if "Delete" in message:
            return {"confirm": True, "note": "from FastMCP"}
        return {}

    async with Client(url, elicitation_handler=handler) as c:
        async def task_asks():
            r = await c.call_tool("long_job", {})
            return r.structured_content, asked[-1:]
        await acheck("a task that asks: polled, answered through tasks/update, result arrives",
                     task_asks, ({"went": True}, ["Continue the long job?"]))

        async def ordinary_asks():
            r = await c.call_tool("cleanup", {"folder": "/data"})
            return r.structured_content.get("deleted"), r.structured_content.get("note")
        await acheck("an ordinary call that asks: FastMCP drove the retry", ordinary_asks,
                     (14, "from FastMCP"))


async def mixed(url, label, legacy=None):
    from fastmcp_tasks.client import TasksClientExtension
    from mcp.client.client import Client as SDKClient
    _support.PREFIX = f"[mixed {label}] "

    async with SDKClient(url, extensions=[TasksClientExtension()]) as c:
        async def sdk_task():
            r = await c.call_tool("slow_square", {"x": 6, "steps": 2, "delay": 0.1})
            return r.structured_content
        await acheck("mcp client + TasksClientExtension: a tasked call resolves", sdk_task,
                     {"total": 36, "label": "6^2"})

        async def sdk_required():
            return (await c.call_tool("must_task", {"x": 4})).structured_content
        await acheck("mcp client + TasksClientExtension: required tool", sdk_required,
                     {"doubled": 8})

        async def sdk_failed():
            r = await c.call_tool("task_rpc_error", {})
            return r.is_error, "task rpc failure" in r.content[0].text
        await acheck("mcp client + TasksClientExtension: failed task -> isError", sdk_failed,
                     (True, True))

    if legacy == "legacy":
        import fastmcp_tasks  # noqa: F401
        from fastmcp_tasks.client import _send_get
        async with Client(url, mode="legacy") as fc:
            async def legacy_inline():
                return (await fc.call_tool("must_task", {"x": 3})).structured_content
            await acheck("FastMCP mode=legacy (tasks imported): a required tool runs inline",
                         legacy_inline, {"doubled": 6})

            async def legacy_tasks_get():
                try:
                    await _send_get(fc.session, "abc")
                    return "no error"
                except MCPError as e:
                    return e.code
            await acheck("tasks/get on a 2025-era connection -> method not found",
                         legacy_tasks_get, -32601)


async def busy(url, label):
    import fastmcp_tasks  # noqa: F401
    from fastmcp_tasks import call_tool_task
    _support.PREFIX = f"[fastmcp busy {label}] "
    async with Client(url) as c:
        async def over_limit():
            a = await call_tool_task(c, "long_running", {"seconds": 30})
            b = await call_tool_task(c, "long_running", {"seconds": 30})
            try:
                await call_tool_task(c, "long_running", {"seconds": 30})
                refused = False
            except Exception:  # noqa: BLE001 - the 503 surfaces as the client's own type
                refused = True
            await a.cancel()
            await b.cancel()
            await asyncio.sleep(0.3)
            r = await c.call_tool("add", {"a": 1, "b": 1})
            return refused, r.structured_content["total"]
        await acheck("max_tasks exceeded -> refused; the session survives", over_limit,
                     (True, 2))

        async def timed_out():
            r = await c.call_tool("long_running", {"seconds": 10}, raise_on_error=False)
            return r.is_error, "timed out" in r.content[0].text
        await acheck("task_timeout -> failed 'task timed out' -> client isError", timed_out,
                     (True, True))


GROUPS = {"core": core, "tasks": tasks, "nocap": nocap, "ask": ask, "mixed": mixed,
          "busy": busy}
