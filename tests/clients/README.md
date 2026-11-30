# Client suites

Other implementations' clients, driven against micromcp servers. Each one
catches what micromcp's own tests cannot: a real client's reading of the wire.
They found real bugs (the worst: errors sent under HTTP 4xx/5xx made the
`mcp` 1.x client tear down its session).

Three entry points, each in the style of the other suites (`PASS`/`FAIL`
lines, a final `N passed, M failed`, exit 1 on any failure):

| Entry point | Client | Checks | Time |
|---|---|---|---|
| `python_clients.py` | `mcp` 2.x and FastMCP (+ `fastmcp-tasks`) | 342 | ~22 s |
| `legacy_v1.py` | `mcp` 1.x, in its own environment | 38 | ~1 s (+ ~2 s first build) |
| `ts_tasks.py` | `@modelcontextprotocol/ext-tasks` + `client` (Node) | 62 | ~4 s (+ npm install) |

Every entry point starts its servers (`fixture_server.py`, one process each,
on a port the OS picks) and stops them when it ends, whatever happened.

## When a prerequisite is missing

A missing client package, `uv`, `node`/`npm`, or the network for a first
install prints a `SKIP` line and exits 0. With `MICROMCP_REQUIRE=1` (CI sets
it) the same thing is a failure: a suite that did not run must not read as
green. `python_clients.py` without FastMCP's tasks package runs its `mcp`
groups and skips the FastMCP ones; under `MICROMCP_REQUIRE=1` it also fails
when an installed client differs from its pin.

## python_clients.py

    .venv/bin/python tests/clients/python_clients.py [-j JOBS]

The official `mcp` 2.x client and FastMCP's client against six servers:
uvicorn (ASGI) and waitress (WSGI), each plain, with `legacy="stateless"`,
and with `max_tasks=2, task_timeout=2`. 28 check groups, each in its own
process (importing `fastmcp_tasks` switches task support on for the whole
process, and one group must run without it), four at a time by default.

- `_mcp_sdk_checks.py`: the core surface (tools, output schemas, errors,
  content, progress and log notifications, resources, prompts, the response
  cache) in `auto`, pinned `2026-07-28`, and `legacy` modes; `ctx.ask` rounds
  driven by the elicitation callback, and a client without one getting
  `-32021` with the session still usable.
- `_fastmcp_checks.py`: the core surface; tasks (transparent call, task
  handle, status messages, cancel async and sync, tool error, JSON-RPC
  failure, `required`, unknown task IDs, `tasks/update`, timeouts, eight
  concurrent tasks); a client that does not declare the extension; a task
  that asks, answered through `tasks/update`, and an ordinary call that asks;
  the `mcp` client with FastMCP's `TasksClientExtension`; FastMCP in
  `mode="legacy"`; `max_tasks` and `task_timeout`.

Needs, in the interpreter that runs it (micromcp installed):

    mcp==2.3.0
    fastmcp[tasks]==4.2.6      # brings fastmcp-tasks 4.2.6
    uvicorn
    waitress

The `clients` dependency group installs all of it
(`uv pip install -e . --group clients`). The pins are `PINS` at the top of
`python_clients.py`. To bump: change them there and in the `clients` group in
`pyproject.toml`, then run the file twice.

## legacy_v1.py

    .venv/bin/python tests/clients/legacy_v1.py [--fresh]

The `mcp` 1.x client (the 2025 handshake era) against `legacy="stateless"`
servers on both transports: initialize, tools, every kind of error followed
by proof the session still answers, resources, prompts, content, a required
task tool running inline, `logging/setLevel`, progress, ping.

`mcp` 1.x cannot share an environment with 2.x, so the client
(`legacy_v1_client.py`, stdlib and `mcp` only) runs in a virtual environment
this file builds with `uv` into `tests/clients/.cache/` (git-ignored) the
first time; `--fresh` rebuilds it. The servers run in the interpreter that
runs `legacy_v1.py` (micromcp, uvicorn, waitress).

Needs `uv` on PATH, and the network (or a warm uv cache) for the first build.
The pin is `MCP_V1` (and `PYTHON`, the environment's interpreter) at the top
of `legacy_v1.py`; the environment's directory name carries both, so a bump
builds a new one. Delete old ones under `.cache/` by hand.

## ts_tasks.py

    .venv/bin/python tests/clients/ts_tasks.py [--reinstall]

The official TypeScript Tasks client against in-process tasks on both
transports (`ts/client.mjs`): discovery, a task with status messages, tool
error vs. failed task, cancel (async and sync), the task controller and a
second read of a result, resuming a task in a new session, `required`, an
immediate tool, unknown tasks, bad arguments, and a client that does not
declare the extension.

The pins are exact versions in `ts/package.json`. When `ts/node_modules` is
missing or holds other versions, the file runs
`npm install --ignore-scripts --no-audit --no-fund` there (`node_modules` and
`package-lock.json` are git-ignored, so the packages' own dependencies, such
as `zod`, float within their ranges). To bump: change both versions in
`ts/package.json` and run the file twice; it reinstalls on its own.

Needs node >= 20 and npm on PATH, and the network for the first install. The
servers run in the interpreter that runs `ts_tasks.py` (micromcp, uvicorn,
waitress).

## pytest and CI

`pytest -m clients` runs all three, with `MICROMCP_REQUIRE=1` unless the
environment sets it otherwise; a plain `pytest` leaves them out. CI's
`clients` job installs the `clients` group, `uv`, and Node 22, and runs:

    MICROMCP_REQUIRE=1 python tests/clients/python_clients.py
    MICROMCP_REQUIRE=1 python tests/clients/legacy_v1.py
    MICROMCP_REQUIRE=1 python tests/clients/ts_tasks.py
