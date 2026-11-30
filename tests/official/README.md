# The official MCP conformance suite

This runs the official conformance suite,
[modelcontextprotocol/conformance](https://github.com/modelcontextprotocol/conformance),
against micromcp on both ASGI (uvicorn) and WSGI (waitress), and checks the
result against a baseline of the failures we expect.

- `server.py` is the fixture server: the tools, resources, prompts, and skill
  the scenarios call by name, written with micromcp's public API.
- `run.py` fetches the suite with `npx`, starts the server on a free port,
  runs every server scenario, prints a table, and compares it with the
  baseline.
- `expected_failures.json` is the baseline.

## Running it

Needs Node 20.18 or later (with `npx`) and the dev dependencies (`uvicorn`,
`waitress`). The first run fetches the suite from npm, about 4 seconds; after
that it comes from the npm cache, offline. A full run takes about 45 to 70
seconds; both transports run at once.

    .venv/bin/python tests/official/run.py                      # everything
    .venv/bin/python tests/official/run.py --transport wsgi     # one transport
    .venv/bin/python tests/official/run.py tools-list caching   # some scenarios
    .venv/bin/python tests/official/run.py --output /tmp/conf   # keep the suite's results

`pytest -m official` runs the same thing, with `MICROMCP_REQUIRE=1` unless
the environment sets it otherwise; a plain `pytest` leaves it out. CI runs it
on every push (the `conformance` job).

It exits 0 when the run matches the baseline and 1 when it does not. Without
`node`/`npx`, the server packages, or the network for the first fetch, it
prints `SKIP` and exits 0, unless `MICROMCP_REQUIRE=1` is set (CI sets it), in
which case a missing prerequisite fails the run.

Core scenarios run at `--spec-version 2026-07-28`, the version micromcp
serves. Extension scenarios (`tasks-*`, `sep-2640-*`, listed as
`[extension]`) run without one: the harness chooses their wire itself.

## Reading the output

One line per scenario and transport:

    PASS  tools-list                    pass      4/4
    PASS  completion-complete           fail      1/2  expected: completion/complete is ...
    SKIP  tasks-status-notifications    skipped   0/1  skipped by the harness
    FAIL  tools-call-error              fail      1/2  unexpected failure: tools-call-error

The first word is the verdict against the baseline; the second is what the
suite said; then the checks passed out of those run. A scenario the baseline
expects to fail shows `PASS` when it fails exactly as recorded.
`tasks-status-notifications` is skipped by the suite itself in this version
(its harness has not caught up with the `subscriptions/listen` channel), so
it is reported and never counted as a failure.

The run fails on:

- a scenario failing that the baseline does not list (a regression);
- a baselined scenario failing on a check the baseline does not list;
- a baseline entry, or one of its checks, that now passes (a stale baseline:
  delete the entry, or the check, and say so in the commit);
- a scenario that errors (crashes, times out, or writes no results), or that
  the suite no longer has;
- a baseline recorded for a different suite version than `SUITE`.

## The baseline

Each entry in `expected_failures.json` is a scenario that fails by design:

| field | meaning |
|---|---|
| `transports` | where it fails: `asgi`, `wsgi`, or both |
| `reason` | one line: why micromcp does not pass it |
| `documented` | where that decision is written down; an entry needs one |
| `checks` | the exact check IDs that fail; any other failing check is a regression |

Today's entries:

- `tasks-mrtr-composition`: a question asked before a call becomes a task is
  not supported; a task tool asks through the task (docs/design/ask.md,
  section 4).
- `completion-complete`: `completion/complete` is out of scope (README,
  Scope).
- `http-custom-header-server-validation`: the scenario needs a tool
  publishing the optional `x-mcp-header` annotation, which micromcp refuses
  at registration, so every check reports "not testable".
- `tools-call-with-progress`, WSGI only: WSGI sends no notifications (README,
  Injected parameters).

Add an entry only for a failure that is a documented decision, never to make
a regression go green. When a feature lands that fixes one, the run fails
until its entry is removed.

## Bumping the suite

1. Change `SUITE` at the top of `run.py` (`npm view
   @modelcontextprotocol/conformance dist-tags` lists the versions).
2. Run it. It fails at once because the baseline's `"suite"` names the old
   version; update that field.
3. Run again and read every `FAIL`: new scenarios need fixtures in
   `server.py` (the suite's `examples/servers/typescript/everything-server.ts`
   and the scenario sources say what they call), real regressions need
   fixing, and new by-design failures need a baseline entry with a reason and
   a reference.
4. Run twice more to check it is stable.
