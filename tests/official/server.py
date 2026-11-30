"""The fixture server for the official MCP conformance suite.

The suite (modelcontextprotocol/conformance) calls tools, resources, and
prompts by fixed names, the ones its reference everything-server.ts and its
scenario sources define. This server provides each of them, written against
micromcp's public API the way a user would write them, so a failure here is a
failure a user would see too. run.py starts it; to poke at it by hand:

    python tests/official/server.py --port 3001 --transport asgi|wsgi
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys

import micromcp
from micromcp import (MCP, ASGIServer, CannotAsk, Context, Error, MemoryTaskStore, Server,
                      audio_content, embedded_resource, image_content, input_request, question,
                      result, text_content)

# A 1x1 PNG and a one-sample WAV: the scenarios check the type and MIME type,
# not what the picture or the sound is.
IMG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAF"
                       "BQIAX8jx0gAAAABJRU5ErkJggg==")
WAV = base64.b64decode("UklGRiYAAABXQVZFZm10IBAAAAABAAEAQB8AAAB9AAACABAAZGF0YQIAAAA=")

mcp = MCP("mcp-conformance-test-server", version="1.0.0")


# ----- content tools: tools-list, tools-call-* (everything-server.ts) -----
@mcp.tool
def test_simple_text() -> micromcp.Result:
    """Tests simple text content response"""
    return result([text_content("This is a simple text response for testing.")])


@mcp.tool
def test_image_content() -> micromcp.Result:
    """Tests image content response"""
    return result([image_content(IMG, "image/png")])


@mcp.tool
def test_audio_content() -> micromcp.Result:
    """Tests audio content response"""
    return result([audio_content(WAV, "audio/wav")])


@mcp.tool
def test_embedded_resource() -> micromcp.Result:
    """Tests embedded resource content response"""
    return result([embedded_resource("test://embedded-resource", mime_type="text/plain",
                                     text="This is an embedded resource content.")])


@mcp.tool
def test_multiple_content_types() -> micromcp.Result:
    """Tests response with multiple content types (text, image, resource)"""
    return result([
        text_content("Multiple content types test:"),
        image_content(IMG, "image/png"),
        embedded_resource("test://mixed-content-resource", mime_type="application/json",
                          text=json.dumps({"test": "data", "value": 123})),
    ])


@mcp.tool
async def test_tool_with_logging(ctx: Context) -> str:
    """Tests tool that emits log messages during execution"""
    for msg in ("Tool execution started", "Tool processing data", "Tool execution completed"):
        await ctx.info(msg)
        await asyncio.sleep(0.05)
    return "Tool with logging executed successfully"


@mcp.tool
async def test_tool_with_progress(ctx: Context) -> str:
    """Tests tool that reports progress notifications"""
    for p in (0, 50, 100):
        await ctx.report_progress(p, 100, f"Completed step {p} of 100")
        await asyncio.sleep(0.05)
    # The reference server answers with the token it was given.
    return str(ctx.request_meta.get("progressToken", 0))


@mcp.tool
def test_error_handling() -> str:
    """Tests error response handling"""
    raise RuntimeError("This tool intentionally returns an error for testing")


# ----- json-schema-2020-12 (SEP-1613) -----
# The scenario checks that a 2020-12 schema ($defs, $anchor, if/then/else,
# additionalProperties) reaches the client untouched. micromcp builds a tool's
# schema from its signature and has no parameter for a hand-written one, so
# this fixture replaces the published schema in the registry after
# registration; the signature still accepts every property it names.
JSON_SCHEMA_2020_12 = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "$defs": {"address": {"$anchor": "addressDef", "type": "object",
                          "properties": {"street": {"type": "string"},
                                         "city": {"type": "string"}}}},
    "properties": {
        "name": {"type": "string"},
        "address": {"$ref": "#/$defs/address"},
        "contactMethod": {"type": "string", "enum": ["phone", "email"]},
        "phone": {"type": "string"},
        "email": {"type": "string"},
    },
    "allOf": [{"anyOf": [{"required": ["phone"]}, {"required": ["email"]}]}],
    "if": {"properties": {"contactMethod": {"const": "phone"}}, "required": ["contactMethod"]},
    "then": {"required": ["phone"]},
    "else": {"required": ["email"]},
    "additionalProperties": False,
}


@mcp.tool
def json_schema_2020_12_tool(name: str | None = None, address: dict | None = None,
                             contactMethod: str | None = None, phone: str | None = None,
                             email: str | None = None) -> str:
    """Tool with JSON Schema 2020-12 features for conformance testing (SEP-1613)"""
    args = {k: v for k, v in dict(name=name, address=address, contactMethod=contactMethod,
                                  phone=phone, email=email).items() if v is not None}
    return f"JSON Schema 2020-12 tool called with: {json.dumps(args)}"


mcp.tools["json_schema_2020_12_tool"]["inputSchema"] = JSON_SCHEMA_2020_12


# ----- server-stateless -----
@mcp.tool
async def test_logging_tool(ctx: Context) -> str:
    """Logs at info; must stay silent when the request names no logLevel."""
    await ctx.info("test_logging_tool log line")
    await asyncio.sleep(0.05)
    return "logged"


@mcp.tool
async def test_missing_capability(ctx: Context) -> str:
    """Asks the client's model, which needs the sampling capability. Written
    the plain way: when the client did not declare it, the uncaught
    CannotAsk becomes -32021 naming what is missing, which the scenario wants."""
    (resp,) = await ctx.ask_all(input_request("sampling/createMessage", {
        "messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}],
        "maxTokens": 10}))
    return _sampled_text(resp)


@mcp.tool
async def test_streaming_elicitation(ctx: Context) -> str:
    """Streams progress, then asks a question: the input_required result is
    the stream's final frame, and no independent request is ever sent."""
    for p in (1, 2):
        await ctx.report_progress(p, 2, f"step {p}")
        await asyncio.sleep(0.05)
    answer = await ctx.ask("Continue?", {"ok": bool})
    return f"answered: {answer.action}"


# ----- tasks-* extension scenarios (src/scenarios/server/tasks/*.ts) -----
@mcp.tool
def greet(name: str) -> micromcp.Result:
    """Sync-only greeting."""
    return result([text_content(f"Hello, {name}!")])


@mcp.tool(task=True)
async def slow_compute(seconds: float = 0, label: str = "", ctx: Context = None) -> str:
    """Task-supporting: sleeps `seconds`, then returns. Stops when cancelled."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        if ctx is not None and ctx.cancelled:
            raise asyncio.CancelledError()
        await asyncio.sleep(min(0.05, max(0.0, end - loop.time())))
    return f"slow_compute done: {label} after {seconds}s"


@mcp.tool(task="required")
async def failing_job() -> str:
    """Task-required: always ends in a tool execution error after ~1s."""
    await asyncio.sleep(1.0)
    raise RuntimeError("failing_job: intentional tool error")


@mcp.tool(task=True)
async def protocol_error_job() -> str:
    """Task-supporting: fails with a protocol-level (JSON-RPC) error."""
    await asyncio.sleep(0.2)
    raise Error(-32603, "protocol_error_job: intentional internal error", 500)


@mcp.tool(task=True)
async def confirm_delete(filename: str, ctx: Context) -> str:
    """Task-supporting: asks for confirmation, then 'deletes' the file."""
    answer = await ctx.ask(f"Delete {filename}?", {"confirm": bool})
    if answer.accepted and answer["confirm"]:
        return f"deleted {filename}"
    return f"kept {filename} ({answer.action})"


@mcp.tool(task=True)
async def multi_input(ctx: Context) -> str:
    """Task-supporting: asks two questions at once, so two keys are pending."""
    name, ok = await ctx.ask_all(question("Your name?", {"name": str}),
                                 question("Proceed?", {"confirm": bool}))
    return f"name={name.get('name')} confirm={ok.get('confirm')}"


# tasks-mrtr-input and tasks-mrtr-composition. The latter wants the question
# asked inline (MRTR) before the task exists; micromcp asks through the task
# instead, by design (docs/design/ask.md section 4), so that one is a baseline
# failure.
@mcp.tool(task="required")
async def test_tool_with_task(ctx: Context) -> str:
    """taskSupport=required: asks for the user's name, then answers with it."""
    answer = await ctx.ask("What is your name?", {"name": str}, key="user_name")
    return f"Hello, {answer.get('name', 'nobody')}!"


# ----- input-required-result-* (SEP-2322, input-required-result.ts) -----
@mcp.tool
async def test_input_required_result_elicitation(ctx: Context) -> str:
    """Asks the user's name (key user_name), then greets them."""
    answer = await ctx.ask("What is your name?", {"name": str}, key="user_name")
    if not answer.accepted:
        return f"No name given ({answer.action})."
    return f"Hello, {answer['name']}!"


def _sampled_text(resp: dict) -> str:
    """The text of a raw CreateMessageResult (content is one block or a list)."""
    content = resp.get("content")
    blocks = content if isinstance(content, list) else [content]
    return " ".join(b.get("text", "") for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text")


@mcp.tool
async def test_input_required_result_sampling(ctx: Context) -> str:
    """Asks the client's model a question (sampling/createMessage)."""
    (resp,) = await ctx.ask_all(input_request("sampling/createMessage", {
        "messages": [{"role": "user", "content": {
            "type": "text", "text": "What is the capital of France?"}}],
        "maxTokens": 100}, key="capital_question"))
    return f"Model said: {_sampled_text(resp)}"


@mcp.tool
async def test_input_required_result_list_roots(ctx: Context) -> str:
    """Asks the client for its roots (roots/list)."""
    (resp,) = await ctx.ask_all(input_request("roots/list", {}, key="client_roots"))
    roots = [r.get("uri") for r in resp.get("roots", []) if isinstance(r, dict)]
    return f"Client roots: {', '.join(roots) or 'none'}"


@mcp.tool
async def test_input_required_result_request_state(ctx: Context) -> str:
    """Asks for confirmation; the answer comes back through requestState."""
    answer = await ctx.ask("Please confirm", {"ok": bool}, key="confirm")
    return f"state-ok: confirmed={answer.get('ok')}"


@mcp.tool
async def test_input_required_result_multiple_inputs(ctx: Context) -> str:
    """Elicitation, sampling, and roots/list in one round."""
    name, greeting, roots = await ctx.ask_all(
        question("What is your name?", {"name": str}, key="user_name"),
        input_request("sampling/createMessage", {
            "messages": [{"role": "user", "content": {
                "type": "text", "text": "Generate a greeting"}}],
            "maxTokens": 50}, key="greeting"),
        input_request("roots/list", {}, key="client_roots"))
    return (f"{_sampled_text(greeting)} {name.get('name')}; "
            f"{len(roots.get('roots', []))} root(s)")


@mcp.tool
async def test_input_required_result_multi_round(ctx: Context) -> str:
    """Two rounds: the name, then a favorite color."""
    name = await ctx.ask("Step 1: What is your name?", {"name": str}, key="step1")
    color = await ctx.ask("Step 2: What is your favorite color?", {"color": str}, key="step2")
    return f"{name.get('name')} likes {color.get('color')}"


@mcp.tool
async def test_input_required_result_tampered_state(ctx: Context) -> str:
    """Asks for confirmation; micromcp signs requestState, so a tampered one
    is refused before this runs."""
    answer = await ctx.ask("Please confirm", {"ok": bool}, key="confirm")
    return f"confirmed={answer.get('ok')}"


@mcp.tool
async def test_input_required_result_capabilities(ctx: Context) -> str:
    """Asks by elicitation when the client can take it, else falls back to
    asking the client's model (sampling), else gives up."""
    if ctx.can_ask:
        answer = await ctx.ask("Proceed?", {"ok": bool}, key="confirm")
        return f"elicited: {answer.get('ok')}"
    try:
        (resp,) = await ctx.ask_all(input_request("sampling/createMessage", {
            "messages": [{"role": "user", "content": {
                "type": "text", "text": "Should I proceed? Answer yes or no."}}],
            "maxTokens": 10}, key="proceed"))
    except CannotAsk:
        return "cannot ask this client anything"
    return f"sampled: {_sampled_text(resp)}"


# ----- resources: resources-*, sep-2164-resource-not-found -----
@mcp.resource("test://static-text", mime_type="text/plain", title="Static Text Resource")
def static_text() -> str:
    """A static text resource for testing"""
    return "This is the content of the static text resource."


@mcp.resource("test://static-binary", mime_type="image/png", title="Static Binary Resource")
def static_binary() -> bytes:
    """A static binary resource (image) for testing"""
    return IMG


@mcp.resource("test://template/{id}/data", mime_type="application/json",
              title="Resource Template")
def template(id: str) -> str:
    """A resource template with parameter substitution"""
    return json.dumps({"id": id, "templateTest": True, "data": f"Data for ID: {id}"})


@mcp.resource("test://watched-resource", mime_type="text/plain", title="Watched Resource")
def watched() -> str:
    """A resource that auto-updates every 3 seconds"""
    return "Watched resource content"


# ----- prompts: prompts-* -----
@mcp.prompt(title="Simple Test Prompt")
def test_simple_prompt():
    """A simple prompt without arguments"""
    return [{"role": "user", "content": {"type": "text",
                                         "text": "This is a simple prompt for testing."}}]


@mcp.prompt(title="Prompt With Arguments")
def test_prompt_with_arguments(arg1: str, arg2: str):
    """A prompt with required arguments

    Args:
        arg1: First test argument
        arg2: Second test argument
    """
    return [{"role": "user", "content": {
        "type": "text", "text": f"Prompt with arguments: arg1='{arg1}', arg2='{arg2}'"}}]


@mcp.prompt(title="Prompt With Embedded Resource")
def test_prompt_with_embedded_resource(resourceUri: str):
    """A prompt that includes an embedded resource

    Args:
        resourceUri: URI of the resource to embed
    """
    return [
        {"role": "user", "content": {"type": "resource", "resource": {
            "uri": resourceUri, "mimeType": "text/plain",
            "text": "Embedded resource content for testing."}}},
        {"role": "user", "content": {"type": "text",
                                     "text": "Please process the embedded resource above."}},
    ]


@mcp.prompt(title="Prompt With Image")
def test_prompt_with_image():
    """A prompt that includes image content"""
    return [
        {"role": "user", "content": {"type": "image",
                                     "data": base64.b64encode(IMG).decode(),
                                     "mimeType": "image/png"}},
        {"role": "user", "content": {"type": "text", "text": "Please analyze the image above."}},
    ]


# input-required-result-non-tool-request: a question asked from a prompt.
@mcp.prompt(title="Prompt Needing Input")
async def test_input_required_result_prompt(ctx: Context):
    """A prompt that asks the user for context before it is built"""
    answer = await ctx.ask("What context should the prompt use?", {"context": str},
                           key="user_context")
    return [{"role": "user", "content": {
        "type": "text", "text": f"Use this context: {answer.get('context', '(none)')}"}}]


# ----- sep-2640-skills-* extension scenarios -----
mcp.skill({
    "SKILL.md": "---\nname: conformance-demo\ndescription: A demo skill for the MCP "
                "conformance suite.\n---\n\n# Demo\n\nSee references/guide.md.\n",
    "references/guide.md": "# Guide\n\nA reference file.\n",
    "scripts/hello.py": "print('hello')\n",
})


def build(transport: str, port: int):
    hosts = [f"localhost:{port}", f"127.0.0.1:{port}", "localhost", "127.0.0.1"]
    origins = [f"http://localhost:{port}", f"http://127.0.0.1:{port}"]
    common = dict(
        # The tasks-* scenarios need a store; a short poll interval keeps
        # their waits short.
        tasks=MemoryTaskStore(), task_poll=0.1,
        # Signs requestState for the input-required-result-* scenarios. A
        # fresh secret per start is right here: this server is one process.
        secret=micromcp.new_secret(),
        # dns-rebinding-protection wants a foreign Host or Origin refused, and
        # micromcp checks them only when told which ones are allowed.
        allowed_hosts=hosts, allowed_origins=origins, path="/mcp")
    if transport == "asgi":
        return ASGIServer(mcp, **common)
    return Server(mcp, **common)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=3001)
    ap.add_argument("--transport", choices=["asgi", "wsgi"], default="asgi")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    print(f"micromcp from {micromcp.__file__}", file=sys.stderr, flush=True)
    app = build(a.transport, a.port)
    if a.transport == "asgi":
        import uvicorn
        uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
    else:
        import waitress
        waitress.serve(app, host="127.0.0.1", port=a.port, threads=16)


if __name__ == "__main__":
    main()
