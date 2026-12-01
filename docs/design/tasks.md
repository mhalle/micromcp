# Tasks for micromcp: design draft

Status: implemented, 2026-11-30, except the SQLite store of sections 7 and 10,
which was not built. This is the design record, kept as it was written and
decided: later sections supersede earlier ones where they say so (the store
is explicit, section 14; queue runners replace the Django-only design,
section 13). `README.md` is the user documentation.

Target: the Tasks extension `io.modelcontextprotocol/tasks`, as specified in
[ext-tasks](https://github.com/modelcontextprotocol/ext-tasks) v0.2.3
(`specification/2026-07-28/tasks.md`, schema v2), on top of micromcp 0.3.1.

## 1. What the extension asks of a server

- A client declares the extension per request, in
  `_meta["io.modelcontextprotocol/clientCapabilities"].extensions`.
- The server may then answer `tools/call` with a task handle instead of a
  result: `resultType: "task"` plus `taskId`, `status`, `createdAt`,
  `lastUpdatedAt`, `ttlMs`, and optionally `pollIntervalMs` and
  `statusMessage`. The server alone decides, call by call.
- The client polls `tasks/get`, which returns the task with its `result`
  (when `completed`) or `error` (when `failed`) inlined.
- `tasks/cancel` asks for cancellation; it is acknowledged at once and honored
  when the server gets to it.
- `tasks/update` delivers answers to questions the server asked through an
  `input_required` task.
- Optional: `notifications/tasks` pushed on a `subscriptions/listen` stream.
- There is no `tasks/list`. Task IDs must be unguessable, and every task
  request is authorized.

## 2. Scope

In scope for the first version:

- `tools/call` answered as a task, for tools that opt in.
- `tasks/get`, `tasks/cancel`, and `tasks/update` (acknowledged, see 5.5).
- Statuses `working`, `completed`, `failed`, `cancelled`.
- Expiry, an owner check, and cooperative cancellation.
- One process, with an in-memory store. A SQLite store for several workers on
  one host follows as a second step (section 7).

Out of scope:

- `input_required`. It needs elicitation and multi-round-trip requests, which
  the README excludes. A task never enters that status. (Superseded: tasks
  ask through `input_required` since `docs/design/ask.md`.)
- `notifications/tasks`. The spec makes them optional; polling is enough, and
  micromcp sends no other subscription notifications either.
- Resuming a task after its process dies. A handler is ordinary Python, not a
  replayable job; the task is reported as failed instead (section 7).
- Tasks for 2025-era clients. The 2025-11-25 experimental tasks were a
  different protocol. A legacy request to a task tool runs inline, and
  `tasks/*` is an unknown method in that era.

## 3. Public API

### 3.1 Declaring a task tool

```python
from micromcp import MCP, Context

mcp = MCP("render-farm")

@mcp.tool(task=True)
async def render(scene: str, ctx: Context) -> dict:
    for i, frame in enumerate(frames(scene), 1):
        if ctx.cancelled:
            break
        await ctx.report_progress(i, 90, f"frame {i} of 90")
    return {"url": "..."}
```

`task=` takes three values:

| Value | Client declared the extension | Client did not |
| --- | --- | --- |
| `False` (default) | inline result | inline result |
| `True` | task | inline result, as today |
| `"required"` | task | error `-32021` naming the extension |

`True` is the right choice for most tools: old clients still work, they just
wait. `"required"` is for work that cannot finish inside one HTTP request.

### 3.2 The handler's view: `Context` keeps working

A tool does not need a second code path. `Context` behaves as follows when the
call runs as a task:

| `Context` member | Inline call | Task |
| --- | --- | --- |
| `report_progress(p, total, message)` | progress notification on the stream | `message` becomes the task's `statusMessage`; the numbers are dropped |
| `log()`, `info()`, and so on | log notification | dropped (the spec forbids them on tasks) |
| `cancelled` | client hung up | `tasks/cancel` arrived, or the run timeout passed |
| `streaming` | true when a stream is open | false |
| `task_id` (new) | `None` | the task's ID |
| `set_status(message)` (new) | no-op | sets `statusMessage` directly |

Status messages are written to the store at most once per second, so a tight
loop cannot flood it.

### 3.3 Server options

```python
ASGIServer(mcp,
           tasks=None,            # a TaskStore; None means MemoryTaskStore when any tool has task=
           task_timeout=3600.0,   # seconds a task may run before it is cancelled and failed
           task_result_ttl=3600.0,  # seconds a finished task is kept
           task_poll=2.0,         # seconds, sent as pollIntervalMs
           task_workers=8,        # threads for sync task handlers
           max_tasks=64,          # running tasks; one more is refused with 503
           task_owner=None)       # (principal) -> str | None; see 6.2
```

`Server` (WSGI) takes the same options.

## 4. Where the work runs

A task outlives the request that created it, so it cannot run on the request's
own coroutine.

- **ASGI:** `asyncio.create_task` on the server's loop. The core keeps a strong
  reference to each task until it ends.
- **WSGI:** the background loop in `wsgi._Loop` already lives for the whole
  process. The task is scheduled there and the request returns without
  waiting. The WSGI `timeout=` option does not apply to tasks;
  `task_timeout=` does.
- **Sync handlers** run on their own pool (`task_workers`), separate from the
  request pool. Otherwise eight slow jobs could hold every request thread.
- **Limits:** when `max_tasks` are running, a new task call is refused with
  503 "server busy" before any task is created. This matches how a full
  request pool behaves today: refuse, don't queue.
- **Shutdown:** `close()` cancels running tasks and marks them failed in the
  store, so a shared store does not keep them as `working`.

## 5. Wire behavior

### 5.1 Discovery

`server/discover` advertises `capabilities.extensions["io.modelcontextprotocol/tasks"] = {}`
when at least one registered tool has `task=`. The legacy `initialize` answer
does not.

### 5.2 `tools/call` on a task tool

Order of events for a modern request:

1. Everything `prepare()` does today: validation, authentication, guards,
   argument binding. A bad call is answered at once and never becomes a task:
   unknown tool `-32602`, bad arguments an inline `isError` result, 401 and 403
   with their headers.
2. Check the request's capabilities. Not declared: run inline (`task=True`) or
   answer `-32021` (`"required"`).
3. Check `max_tasks`. Full: 503.
4. Create the record in the store, and wait for that write to finish. The spec
   forbids returning a handle that `tasks/get` cannot yet find.
5. Schedule the handler.
6. Answer with the task handle.

Details:

- The answer is always one JSON object. `wants_stream()` must return false for
  a call that will become a task, even if the tool declares `Context` and the
  client accepts SSE.
- `respond()` today adds `resultType: "complete"`, `ttlMs: 0`, and
  `cacheScope: "private"` to every result
  ([core.py:1417](../../src/micromcp/core.py)). On task shapes `ttlMs` means the
  task's lifetime, not a cache hint, so task results must set `resultType` and
  `ttlMs` themselves and skip the cache defaults. A task that inherited
  `ttlMs: 0` would read as already expired.
- The task ID is `secrets.token_urlsafe(32)`: 256 random bits.

### 5.3 How a run ends

| The handler | Task status | Payload |
| --- | --- | --- |
| returns | `completed` | the `CallToolResult`, after the same content and `outputSchema` checks as inline |
| raises an ordinary exception | `completed` | an `isError` result with the exception text, as inline today |
| raises `micromcp.Error` | `failed` | `error: {code, message, data}` |
| is cancelled and unwinds | `cancelled` | none |
| runs past `task_timeout` | `failed` | `-32603`, "task timed out" |

The spec reserves `failed` for JSON-RPC errors; a tool-level error is a
completed task with `isError`. This table follows that.

Two consequences worth documenting for users:

- `Unauthorized` raised inside a running task cannot become an HTTP 401 with
  its challenge. It ends the task as `failed` with error code `401` (or
  `403`; it was `-32001` when this was written). Scope checks
  belong in guards, which run before the task is created.
- To keep both code paths identical, the tail of the `tools/call` branch in
  `_dispatch` (content conversion, `outputSchema` check, exception mapping)
  moves into one function that the inline path and the task runner share.

### 5.4 `tasks/get`

- `params.taskId` must be a string. On a modern request the `Mcp-Name` header
  must equal it; this extends the binding block at
  [core.py:915](../../src/micromcp/core.py) with `tasks/*` and the field
  `taskId`.
- The client must have declared the extension on this request, else `-32021`.
- Unknown, expired, or someone else's task: `-32602` "Task not found". The
  three cases are indistinguishable, like hidden tools and resources.
- Otherwise the task, with `resultType: "complete"`, and `result` or `error`
  inlined for a finished one.

### 5.5 `tasks/cancel` and `tasks/update`

- `tasks/cancel`: same checks as `tasks/get`. It records the request in the
  store and answers with an empty result. The runner then cancels the
  coroutine and sets the stop event that `ctx.cancelled` reads, the same
  machinery `finish()` uses for a dropped stream. If the handler finishes
  first, `completed` stands. A sync handler that never polls `ctx.cancelled`
  runs to its end; its result is discarded and the task ends `cancelled`.
- `tasks/update` (superseded by `docs/design/ask.md`, section 3, which
  delivers answers): no task ever asks for input, so no key is ever outstanding.
  The spec says to ignore answers to keys that are not outstanding. So this
  validates the shape, checks the task exists and belongs to the caller, and
  answers with an empty result.

### 5.6 `subscriptions/listen`

Unchanged: acknowledged and closed. Two additions:

- `notifications.taskIds`, when present, must be a list of strings.
- A request that names `taskIds` without declaring the extension gets
  `-32021`, which the spec requires. The acknowledgment never lists
  `taskIds`, which tells the client to keep polling.

### 5.7 Lifetime and expiry

`ttlMs` counts from `createdAt`, and the spec lets it change over a task's
life. Two server options map onto it:

- While running: `ttlMs = task_timeout + task_result_ttl`.
- Once finished: `ttlMs = (finished - created) + task_result_ttl`, so a result
  is kept for `task_result_ttl` after it lands, however long the run took.

Expired records are hidden from reads at once and deleted by a purge that runs
on task creation and at most every 30 seconds on other task requests. Reads
never delete (an atomdoc lesson: deleting on the read path races writers).

## 6. Security

### 6.1 Checks on every task request

Origin, Host, protocol version, and `authenticate` run as for any request.
Then the owner check below. Tool guards are not re-run on `tasks/get` in this
draft (open question 4).

### 6.2 Owner binding

- No `authenticate=` configured: tasks have no owner, and the 256-bit ID is
  the only credential. The spec allows this.
- With `authenticate=`: each task stores an owner key, and every later request
  must present a principal with the same key.
- The key comes from `task_owner(principal)`. The default takes
  `principal["sub"]`, paired with `principal["claims"]["iss"]` when that is
  present. This fits the principal `contrib.oauth` returns (`sub`,
  `client_id`, `scopes`, `claims`).
- If a principal is present and no key can be derived, task creation fails
  with a logged 500 that says to pass `task_owner=`. Guessing here would
  either lock everyone out or let everyone in.

### 6.3 Other points

- Task IDs, results, and status messages never appear in logs above debug.
- Arguments are not stored. The runner holds them in memory only.
- Stored results count against a size cap (`max_body` by default); a larger
  one ends the task as `failed` with `-32603`.

## 7. The store

A small interface, synchronous, called through the aux pool unless the store
says it never blocks. The caller always passes the time in, so a store never
reads the clock. The full contract is in the docstrings of
`src/micromcp/tasks.py`:

```python
class TaskStore(Protocol):
    blocking: bool
    def create(self, rec: TaskRecord) -> None: ...
    def get(self, task_id: str, now: float) -> TaskRecord | None: ...
    def transition(self, task_id: str, now: float, *, expect: str, status: str,
                   message=None, result=None, error=None, expires=None) -> bool: ...   # compare-and-set on status
    def set_message(self, task_id: str, message: str, now: float) -> bool: ...
    def request_cancel(self, task_id: str, now: float) -> bool: ...
    def heartbeat(self, task_id: str, now: float) -> bool: ...                  # returns cancel_requested
    def purge(self, now: float) -> int: ...
    def close(self) -> None: ...
```

A record holds: ID, owner key, tool name, status, status message, created,
updated, run deadline, expiry, cancel flag, heartbeat time, and the result or
error as JSON.

**`MemoryTaskStore`** (first version): a dict under a lock. One process only.
If the process restarts, its tasks are gone and `tasks/get` answers "not
found". Clients route `tasks/*` by `Mcp-Name`, so a load balancer can pin a
task to its process, but micromcp cannot arrange that itself. When the store
is used in a forked child (`_Fork.gen > 0`, which usually means several
workers), it logs one warning that points at the SQLite store.

**`SqliteTaskStore`** (second step): stdlib `sqlite3`, WAL mode, so micromcp
stays dependency-free. Any worker on the host can answer `tasks/get`.

- The creating process still runs the handler. Its runner writes a heartbeat
  every few seconds and reads the cancel flag on the same call, so a
  `tasks/cancel` that lands on another worker still reaches it.
- A `working` task whose heartbeat is older than the lease (say 30 seconds)
  belongs to a dead process. The next `tasks/get` moves it to `failed` with
  `-32603` "task worker lost", using `transition(expect="working")` so two
  readers cannot both do it.
- Metadata and result bodies live in separate tables, so a heartbeat does not
  rewrite a large result row (another atomdoc lesson).

Both stores run against one conformance suite, as atomdoc's stores do, so a
user-written Redis or Postgres store can be checked the same way.

## 8. Where the code goes

| File | Change |
| --- | --- |
| `src/micromcp/tasks.py` (new) | `TaskStore`, `TaskRecord`, `MemoryTaskStore`, later `SqliteTaskStore`, the runner |
| `core.py` | `tasks/*` dispatch, `Mcp-Name` binding, capability, `-32021`, `wants_stream`, task-shaped results, shared `tools/call` tail, `close()` |
| `registry.py` | `task=` on `tool()`, stored as `_task` on the entry |
| `markers.py` | `Context` task mode, `task_id`, `set_status` |
| `_constants.py` | `TASKS_EXT`, `MISSING_CAPABILITY = -32021` |
| `tests/test_tasks.py`, `tests/store_conformance.py` (new) | see section 9 |
| `README.md`, `CHANGELOG.md` | scope section, a Tasks section |

Unlike `micromcp.apps`, this cannot sit behind the public API: it needs new
methods in dispatch and a different result wrapper. It ships in the core
package, documented as experimental until the extension settles.

## 9. Testing

- Every result shape validated against the ext-tasks v2 `schema.json`, vendored
  into `tests/schemas/`.
- Interop with a real client: the `@modelcontextprotocol/ext-tasks` 0.2.3
  TypeScript package. The repo has no Node harness, so this is a manual run
  for now (see section 11). The Python SDK in the test group (`mcp` 2.2) shows
  no Tasks-extension client; check a newer release before relying on it.
- Behavior tests: each row of the tables in 3.1 and 5.3; owner mismatch is
  indistinguishable from not found; cancel before, during, and after the run;
  timeout; expiry and purge; `max_tasks`; WSGI and ASGI; legacy requests run
  inline.
- Store conformance, including a spawned second process for the SQLite store.

## 10. Phases

1. **Core protocol, one process.** Everything in sections 3 to 6 with
   `MemoryTaskStore`. Rough size: 350 lines of source, a similar amount of
   tests.
2. **`SqliteTaskStore`**, heartbeat and lease, cross-process cancel, the
   conformance suite.
3. **Later, if wanted:** promotion on slow calls (open question 2), then
   `notifications/tasks`. `input_required` waits on a decision about
   elicitation.

## 11. Implementation notes (phase 1, 2026-11-30)

Phase 1 is implemented on branch `tasks-phase1`. Where the code had to choose
beyond this draft:

- **Status messages on finished tasks.** `failed` sets `statusMessage` to the
  error message (the spec says SHOULD). `cancelled` sets "Cancelled".
  `completed` keeps the last message the handler set.
- **The stored result** is the full inline wire result, envelope included
  (`resultType`, `ttlMs: 0`, `cacheScope`, server `_meta`), since the spec says
  `tasks/get` returns exactly what the request would have returned.
- **The task pool queues.** `max_tasks` caps tasks, `task_workers` caps
  threads. A sync task beyond `task_workers` waits for a thread as `working`,
  and its timeout runs meanwhile. One that times out while waiting never runs.
- **`task="required"` from a 2025-era client** runs inline, like any legacy
  call.
- **`tasks/*` are served** when a tool has `task=` or a store was passed;
  otherwise they are unknown methods.
- **`-32021` is HTTP 400.** For `tasks/*` it is checked after authentication
  and before the task lookup, so it reveals nothing about a task.
- **A handler that swallows cancellation** and returns ends `completed`. A
  sync handler's late result is discarded and the task ends `cancelled`.
- **A task created without a principal** has no owner, even on a server with
  `authenticate=`: anyone holding the ID can read it.
- **`subscriptions/listen` naming `taskIds`** without the extension is
  `-32021` whether or not this server serves tasks.

**Interop, 2026-11-30.** The official client, `@modelcontextprotocol/ext-tasks`
0.2.3 (with `@modelcontextprotocol/client` 2.4.0), was run against micromcp
under uvicorn and waitress: 62 of 62 checks. The client chose every request
body and parsed every response with its own V2 schemas; the test supplied
only the HTTP hop. Covered: a task to completion with status messages, a tool
error (`completed` with `isError`), a JSON-RPC error (`failed`), cancel of an
async and a sync task, a second read of a finished task, resuming a task from
a serialized reference in a new session, `task="required"`, a tool without
`task=`, bad arguments, an unknown task, and a client that does not declare
the extension. That script was a one-off and is not in the repo.

Not done in phase 1: Django views with tasks, a real fork test for the worker
warning.

## 12. Task runners, and Django Tasks

Status: implemented (2026-11-30).
Verified against a real queue: `django-tasks-db` 0.13.0 on SQLite, gunicorn
with three web workers, and Django's `db_worker` as a separate process,
including a web restart with a job in flight; and with the official
`@modelcontextprotocol/ext-tasks` 0.2.3 client.

### 12.1 Why

Django 6.0 added a Tasks framework (`django.tasks`): `@task` marks a function,
`.enqueue(...)` hands it to a backend, and a `TaskResult` reports `READY`,
`RUNNING`, `SUCCESSFUL`, or `FAILED` with a return value or errors. Django
itself ships only an immediate and a dummy backend; real queues (database,
RQ) come from packages such as `django-tasks`. Checked against Django 6.1.1.

The two fit well, and the fit removes phase 1's weakest spot. A Django site
usually runs several WSGI workers, which is exactly where in-process tasks
with an in-memory store break. With Django Tasks the web process runs
nothing: `tools/call` enqueues, and `tasks/get` reads the result from
Django's backend, which every worker shares and which survives a restart.

### 12.2 The seam: `TaskRunner`

Phase 1 hardwires "run in this process, record in a `TaskStore`". A tool can
now name a *runner* that does the work somewhere else:

```python
mcp.tool(fn, task=True, runner=some_runner)      # runner=None: this process, as in phase 1
```

```python
class TaskRunner(Protocol):                       # in micromcp/tasks.py
    def start(self, core, tool: str, kwargs: dict, owner: str | None, now: float) -> TaskRecord | None: ...
    def get(self, core, task_id: str, now: float) -> TaskRecord | None: ...
    def cancel(self, core, rec: TaskRecord, now: float) -> None: ...
```

- All three are synchronous and may block. The core always calls them off the
  event loop, on the request pool (a full pool answers 503, as for any sync
  handler).
- `start` hands the call to the runner and returns the task's record, whose
  `task_id` the runner chose (unguessable, at most `MAX_URI` characters, safe
  in an HTTP header). It returns `None` when it cannot make a task for this
  call; the core then runs the tool inline, as for a client without the
  extension.
- `get` returns the record for an ID this runner issued, or `None` for any
  other ID (another runner's, the in-process store's, a forged or expired
  one). It must be cheap for foreign IDs.
- `cancel` asks the runner to stop the task behind `rec`; it may do nothing.
- A record a runner returns is wire-ready: for `completed`, `result` is a
  finished CallToolResult; for `failed`, `error` is a JSON-RPC error object.
  The runner builds results with two public core methods:
  `core.tool_result(tool, value)` turns a tool's return value into the same
  result an inline call would answer (content conversion, `outputSchema`
  check, envelope), and `core.tool_error(text)` builds an `isError` result.
  `tool_result` raises `LookupError` for a tool that is no longer registered.

What the core keeps doing, unchanged, for runner tasks: every check before
the task exists (unknown tool, arguments, auth, guards), the capability
checks and `-32021`, `Mcp-Name` binding, the owner check (`rec.owner` against
the caller, section 6.2), "Task not found" for anything else, and the wire
shape (`ttlMs` from `rec.expires - rec.created`, `pollIntervalMs` from
`task_poll`). `task_timeout`, `max_tasks`, and `task_workers` apply only to
in-process tasks.

`tasks/get`, `tasks/cancel`, and `tasks/update` find a task by asking each
distinct runner registered on a tool, then the in-process store.

A tool with a runner differs from an ordinary tool in two ways, both because
its arguments cross a process boundary:

- Its arguments are passed as the JSON values the client sent, validated
  against the schema but not converted to Python types (a `date` parameter
  receives a string). This holds inline too, so the function sees the same
  values in both modes.
- It may not declare a `Context` parameter (refused at registration). A
  `Principal` parameter is allowed and is passed as is.

`runner=` requires `task=True` or `"required"`, and an object with callable
`start`, `get`, and `cancel` (checked at registration).

The core does not trust a runner:

- A `start` that raises, or returns a record with a bad ID, a different
  owner, or an unknown status, is a logged 500 "Internal error". A runner's
  own `Error` does not choose the answer.
- A `get` that raises, or returns a record for another ID or an expired one,
  is logged and read as "not mine": the next runner or the store is asked.
  Any other answer would let a caller tell IDs apart by how a runner fails.
  The cost is that a runner's outage reads as "Task not found", so a runner
  should handle its own outages (as `DjangoTasks` does, below).
- `cancel` is called only while the record is `working`; the request is
  acknowledged either way.
- With no in-process task tool and no `tasks=` store, an ID no runner claims
  is "Task not found" without a `MemoryTaskStore` ever being made.

### 12.3 `DjangoTasks`

```python
from django.tasks import task
from micromcp import MCP, DjangoTasks

mcp = MCP("reports")
jobs = DjangoTasks()                 # one per MCP; max_age=86400.0, salt="micromcp.tasks"

@jobs.tool(mcp)                      # takes mcp.tool()'s options, plus required=False
@task
def build_report(account: int, fmt: str = "pdf") -> dict:
    ...
```

`jobs.tool(mcp, ...)` registers the Django task's function as a tool (name,
schema, and description from the function, as `mcp.tool` does) with
`task=True` (`"required"` when `required=True`) and `runner=jobs`, and
returns the Django `Task` unchanged, so `build_report.enqueue(...)` still
works elsewhere. A task with `takes_context=True` is refused. Registering two
different tasks under one tool name on the same `DjangoTasks` is refused.

| Call | What happens |
| --- | --- |
| client declared the extension | `task.enqueue(**arguments)`; the answer is a task handle |
| client did not (or a 2025-era client) | the function runs inline in the web process (`-32021` when `required=True` and the request is modern) |
| the task's backend cannot report results (`supports_get_result` is false, as for Django's built-in immediate backend) | nothing is enqueued; the function runs inline |

| Django `TaskResult` | MCP task |
| --- | --- |
| `READY` | `working`, `statusMessage` "queued" |
| `RUNNING` | `working`, `statusMessage` "running" |
| `SUCCESSFUL` | `completed`; `result` is `core.tool_result(tool, return_value)` |
| `FAILED` | `completed`; `result` is `core.tool_error("<tool> failed: <ExceptionClass>")`, the class name only (last component of `exception_class_path`); the traceback never leaves the server |
| no such result, or it belongs to another task | not found |

**The task ID is a signed token**, so there is no micromcp store:
`django.core.signing.dumps({"r": result_id, "o": owner, "t": tool, "c": created}, salt=..., compress=True)`.
`get` verifies it with `signing.loads(..., max_age=max_age)`; a bad or expired
signature, a tool this `DjangoTasks` does not hold, or a missing result all
return `None`. The token is signed, not encrypted: its holder can read the
result ID and their own owner key, and nothing else is in it.

Record fields: `created` is the token's `c`; `updated` is the result's
`finished_at`, else `started_at`, else `enqueued_at`, else `created`;
`expires` and `deadline` are `created + max_age`, so `ttlMs` is `max_age` in
milliseconds for the task's whole life.

`cancel` does nothing: Django's framework has no cancellation, and the spec
lets a server acknowledge a cancel without stopping the work. The official
client reports `cancelled` to its caller as soon as the cancel is
acknowledged and stops watching; the job runs on and completes on the server.

If the backend cannot be read for a validly signed token (a database blip),
`get` logs it and returns the task as `working` with `statusMessage` "status
unavailable". "Task not found" would tell the client to give the task up, and
an error would answer before the owner check.

One `DjangoTasks` serves one MCP (a second is refused), since a token names
its tool by name.

Django's database connections are per thread, and these calls run on
micromcp's pool threads, outside Django's request cycle. Each of `start` and
`get` therefore calls `django.db.close_old_connections()` before and after
its work.

Django is imported lazily, as in the rest of `contrib/django.py`: importing
`micromcp` must not import Django. `DjangoTasks` is importable from the root
`micromcp` package (the one-file bundle has no submodules).

### 12.4 Limits, and where this differs from in-process tasks

- No cancellation and no progress messages beyond queued and running. A
  finished task carries no `statusMessage`.
- Arguments and return values must be JSON; no `Context`.
- Arguments are stored, in Django's queue. Section 6.3's "arguments are not
  stored" holds only for in-process tasks.
- A queued job that fails reports only its exception class. The same function
  run inline (a client without the extension) answers with the exception
  text, as every inline tool does. See open question 6.
- `ttlMs` is `max_age` from creation for the task's whole life; it is not
  extended when the task finishes, unlike section 5.7. Django's signer counts
  age in whole seconds, so a token can outlive `max_age` by up to a second.
- A stored result is not size-capped by `max_body`.
- The backend must support reading results by ID; otherwise calls run inline.
- The token shows its holder the result ID and their own owner key (by
  default their `iss` and `sub`).

### 12.5 Not chosen

A `TaskStore` on Django's cache or ORM would let any worker answer
`tasks/get`, but the work would still run in a web process and die with it.

## 13. Queue runners: a generic base, Django on it, and Celery

Status: implemented (2026-11-30);
see 13.7 for what was verified. This section supersedes two details
of section 12.3: the token is no longer made with `django.core.signing`, and
`DjangoTasks` becomes a subclass of the base below. Its behavior as section
12.3 describes it is otherwise unchanged.

### 13.1 Why

`DjangoTasks` held three things that are not about Django: the signed token
that makes a store unnecessary, the owner and expiry bookkeeping, and the
mapping from "what the queue says" to an MCP task. Kept there, every other
queue adapter would copy them, and the token would depend on Django's
signing module. They move into the core, with the standard library only, so
that an adapter is the two or three calls that are really about its queue.

The layers, from the protocol down:

1. `TaskRunner` (12.2): all the core knows. Unchanged.
2. `QueueRunner` and `TaskTokens` (this section): a `TaskRunner` for any job
   queue that can look a job up by ID. Standard library only.
3. Adapters in `contrib`, each optional and each importing its library
   lazily: `DjangoTasks`, `CeleryTasks`.

### 13.2 `TaskTokens`

```python
tokens = TaskTokens(secret, salt="micromcp.tasks", max_age=86400.0)
token = tokens.issue({"j": "job-1", "o": owner, "t": "build_report"}, now)
tokens.read(token, now)          # -> (payload, issued) or None
```

- HMAC-SHA256 from the standard library, compared in constant time.
- `secret` is a `str` or `bytes` of at least 32 bytes (16 when this was
  written; raised with `docs/design/ask.md`), or a list of them: the
  first signs, all verify, so a secret can be rotated.
- `salt` separates uses of one secret: a token made under one salt never
  reads under another.
- The token is `<body>.<signature>`, both base64url without padding, so it
  is safe in an HTTP header. The body is JSON holding the payload and the
  issue time. It is signed, not encrypted.
- `read` returns `None` for anything it did not issue, anything altered,
  anything issued `max_age` or more seconds ago, and anything issued more than
  60 seconds in the future. It never raises on a bad token.
- The clock is passed in, as everywhere in `tasks.py`.

### 13.3 `QueueRunner`

A subclass supplies up to four hooks. All are synchronous, may block, and run
on the server's pool threads:

```python
class QueueRunner:
    def __init__(self, *, secret=None, salt="micromcp.tasks", max_age=86400.0,
                 wait=None): ...

    # hooks
    def enqueue(self, tool: str, job, kwargs: dict) -> str | None: ...   # the queue's job ID; None: run inline
    def lookup(self, tool: str, job, job_id: str) -> JobState | None: ...  # None: the queue has no such job
    def stop(self, tool: str, job, job_id: str) -> None: ...             # default: does nothing
    def secrets(self): ...                                               # used when secret=None; default raises

    # provided
    def add(self, mcp, fn, job, *, required=False, **options): ...
    def start(self, core, tool, kwargs, owner, now): ...                 # the TaskRunner protocol
    def get(self, core, task_id, now): ...
    def cancel(self, core, rec, now): ...
```

`job` is whatever the adapter enqueues for a tool (a Django `Task`, a Celery
task); the base only stores it per tool name and hands it back.

`add` registers `fn` with `mcp.tool(fn, task=True or "required", runner=self,
**options)` and remembers `job` under the tool's name. `task=` or `runner=`
in the options are refused. One runner serves one MCP. A name already held
for a different job is refused (`same_job(a, b)`, by default `a is b`).

```python
@dataclasses.dataclass
class JobState:
    state: str                    # "queued", "running", "done", "failed", "cancelled"
    value: object = None          # done: what the job's function returned
    error: str | None = None      # failed: a short text safe to show, by convention the exception's class name
    message: str | None = None    # queued / running: shown instead of the default
    updated: float | None = None  # when the job last changed, if the queue knows
```

| `lookup` | MCP task |
| --- | --- |
| `queued` | `working`, `statusMessage` the state's `message`, else "queued" |
| `running` | `working`, `statusMessage` the state's `message`, else "running" |
| `done` | `completed`; `result` is `core.tool_result(tool, value)` |
| `failed` | `completed`; `result` is `core.tool_error("<tool> failed: <error>")`, or "<tool> failed" with no `error` |
| `cancelled` | `cancelled`, `statusMessage` "Cancelled" |
| returns `None` | not found |
| raises, or an unknown state | logged; `working`, `statusMessage` "status unavailable" |

The last row is what `DjangoTasks` did for a database blip, now for every
queue: the token is valid and the queue could not be read, so the task is
"still working" rather than gone.

The task ID is `tokens.issue({"j": job_id, "o": owner, "t": tool}, now)`.
`get` reads the token, finds the tool's job (a tool this runner does not hold
is not found), and calls `lookup`. Record fields: `created` is the token's
issue time; `expires` and `deadline` are `created + max_age`; `updated` is
the state's `updated` when given, never before `created`, else `created`.
`start` answers with a `working` record, "queued", without calling `lookup`.
`cancel` reads the token and calls `stop`.

`wait` (None, or a finite number of seconds above 0, exposed as the attribute
`wait`; `DjangoTasks` and `CeleryTasks` pass it on) changes what a client
that cannot take a task gets. With None, as above, the function runs inline.
With a number the call is started with owner None and the core polls `get`
for up to `wait` seconds, then answers as an inline call would. The core
reads only the attribute, so any `TaskRunner` can carry one. The full
contract is section 10.3 of `docs/design/django.md`.

### 13.4 `DjangoTasks(QueueRunner)`

Public API as in 12.3, plus `secret=None`. With `secret=None` it signs with
Django's `SECRET_KEY` and also verifies with `SECRET_KEY_FALLBACKS`, read
when first needed.

- `tool(mcp, *, required=False, **options)`: above `@task`; refuses a
  non-`Task` and `takes_context=True`; calls `add(mcp, task.func, task, ...)`;
  `same_job` compares `.func`.
- `enqueue`: `None` when the task's backend has `supports_get_result` false;
  else `task.enqueue(**kwargs).id`.
- `lookup`: `READY` is `queued`, `RUNNING` is `running`, `SUCCESSFUL` is
  `done` with `return_value`, `FAILED` is `failed` with the class name from
  the last error. `TaskResultDoesNotExist` and `TaskResultMismatch` are
  `None`. `updated` is `finished_at`, else `started_at`, else `enqueued_at`.
- Both bracket their work with `django.db.close_old_connections()`.
- `stop` is the default: Django cannot cancel.

### 13.5 `CeleryTasks(QueueRunner)`

```python
from celery import Celery
from micromcp import MCP, CeleryTasks

app = Celery("reports", broker="redis://...", backend="redis://...")
mcp = MCP("reports")
jobs = CeleryTasks(secret="at least 32 bytes of secret ....")   # also max_age=, salt=, terminate=False

@jobs.tool(mcp)                 # mcp.tool()'s options, plus required=False
@app.task
def build_report(account: int, fmt: str = "pdf") -> dict:
    ...
```

In `src/micromcp/contrib/celery.py`, importing Celery only inside methods;
`CeleryTasks` is importable from the root `micromcp` with or without Celery
installed. `secret` is required (Celery has no secret of its own).

- `tool(...)`: above `@app.task`; registers `task.__wrapped__`, the plain
  function; returns the Celery task unchanged. Refuses anything that is not a
  Celery task, and a `bind=True` task (its `__wrapped__` is a bound method).
- `enqueue`: `None` (run inline) when the task's app has no result backend
  (`DisabledBackend`) or the task has `ignore_result`; else
  `task.apply_async(kwargs=kwargs).id`.
- `lookup`, from `task.AsyncResult(job_id)`:

| Celery state | `JobState` |
| --- | --- |
| `PENDING`, `RECEIVED` | `queued` |
| `STARTED` | `running` |
| `RETRY` | `running`, message "retrying" |
| `SUCCESS` | `done`, `value` the result |
| `FAILURE` | `failed`, `error` the exception's class name |
| `REVOKED` | `cancelled` |
| any other (a custom state set with `update_state`) | `running`, message the state's name |

  `updated` is `date_done` when set. It never returns `None`: Celery reads an
  unknown ID as `PENDING`, and the signed token is the proof the job was
  issued.
- `stop`: `task.app.control.revoke(job_id, terminate=self.terminate)`.
  Revoking is Celery's, with its limits (observed on Celery 5.7):
  - A worker that handles the revoke marks a job nobody has started as
    `REVOKED` at once, so the task reads `cancelled` within moments, and the
    job is dropped when a worker receives it.
  - The revoke is a broadcast to workers running at that moment. With no
    worker up, or after a worker restart without `--statedb`, it is lost and
    the job may run.
  - A running job stops only with `terminate=True`.
  - A job a worker has already handed to its pool can still run (the threads
    pool takes several jobs ahead). It then reads `completed` even after
    reading `cancelled`. The adapter keeps no store, so it cannot hide that.

Limits that come from Celery:

- "running" shows only with `task_track_started` on; otherwise a job reads
  "queued" until it finishes.
- Results expire (`result_expires`, a day by default), after which a finished
  job reads as queued again. Keep `max_age` at or below `result_expires`.
- Arguments and results use Celery's JSON serializer, the default.

### 13.6 Packaging

- `pyproject.toml`: an optional extra `celery = ["celery>=5.3"]`, and Celery
  in the test group.
- The Celery and Django suites skip cleanly when their library is missing
  (Django older than 6.0 counts as missing).
- `tools/bundle.py` ORDER gains `contrib/celery`.

### 13.7 Implementation notes and verification (2026-11-30)

Choices the implementation made beyond this section:

- A token's body is compact JSON `[issued_ms, payload]`; the issue time is
  whole milliseconds, truncated, so a task is never created after the moment
  it was enqueued. The signing key is derived from the secret and the salt.
- `secret=None` without a `secrets()` override fails at first use (a logged
  500), not at construction. `CeleryTasks` refuses `secret=None` itself.
- A `JobState` with fields of the wrong type is treated like an unknown
  state: logged, "status unavailable".
- `enqueue` gets only the arguments the client sent; defaults are not filled
  in.
- `CeleryTasks.enqueue` checks the task's own backend, and its failure text
  falls back to "<tool> failed" when Celery's result holds no usable class
  name.

Verified:

- Suites: `test_queue_runner` (308 checks), `test_django_tasks` (214),
  `test_celery_tasks` (223, real in-process worker; 30 runs in a row), and two
  black-box suites written from the spec alone, `test_django_tasks_wire`
  (397) and `test_queues_wire` (456). All 28 suites pass on the package and
  on the one-file bundle. (Each black-box suite has since been merged into
  its feature's suite: `test_tasks`, `test_django_tasks`,
  `test_queue_runner`.)
- Real Celery: a worker process (solo pool), a file-based broker and result
  backend, uvicorn with two web processes: queued, running, completed in the
  worker; failure by class name; a queued job cancelled behind a busy worker;
  a web restart with a job in flight.
- Real Django queue (`django-tasks-db`, three gunicorn workers, `db_worker`),
  as in section 12.
- The official `@modelcontextprotocol/ext-tasks` 0.2.3 client against the
  in-process runner, the Django server, and the Celery server.

Not verified: Redis or RabbitMQ as the Celery broker, the prefork pool,
`terminate=True` actually killing a job, and result expiry.

## 14. Decided

- **Default store (2026-11-30), superseded the same day by the next entry.**
  A tool with `task=` worked with no store configured: the server used
  `MemoryTaskStore` automatically.
- **The task store is explicit (2026-11-30).** Tasks that run in this process
  need a store the operator chose: `Server(mcp, tasks=MemoryTaskStore())`.
  Nothing is created by default, so nobody ends up on per-process memory
  under several workers without having said so (the forked-worker warning
  cannot see workers that import the app after forking). The rules:
  - **At construction:** a server built with `tasks=None` over a registry
    that already holds a task tool without a runner raises `ValueError`,
    naming the tool and saying to pass `tasks=`.
  - **A task tool registered after the server was built, with no store:** the
    server cannot make a task for it. A `task=True` tool runs inline, and one
    error is logged per tool. A `task="required"` tool answers a declaring
    client with a logged 500; a client that did not declare still gets
    `-32021`.
  - **Runner tools** (`runner=`, `DjangoTasks`, `CeleryTasks`) need no store,
    as before.
  - **Advertising:** `server/discover` lists the extension only when a task
    can actually be made: a runner tool exists, or a store was given and an
    in-process task tool exists.
  - **`tasks/*` are served** when a store was given or a runner tool exists,
    as before.
  - **The forked-worker warning stays** for a `MemoryTaskStore` that was
    passed in.
- **Queues come from adapters (2026-11-30).** micromcp owns the protocol and
  the runner contract and ships the in-process runner; durable execution is
  delegated to queue adapters (`DjangoTasks`, `CeleryTasks`) on a generic
  `QueueRunner`. The phase 2 SQLite store in sections 7 and 10 is not planned:
  it would be micromcp building part of a queue itself.

## 15. Open questions

1. **Handler API.** Reuse `Context` (this draft), or add a separate `Task`
   marker so a handler can tell the two modes apart by its signature?
2. **Promotion on slow calls.** `task=5.0` could mean: run inline for up to
   five seconds, and return a task handle only if the handler is still going.
   Fast calls then cost no polling. It complicates the request path, so it is
   left out of phase 1.
3. **SQLite in the first release,** or ship phase 1 alone and see who asks?
4. **Guards on `tasks/get`.** Re-run the tool's guards on each poll, so
   revoking a scope also hides the result? Cheap to do, but a guard that
   raises `Unauthorized` mid-poll needs a defined answer.
5. **Defaults.** One hour each for `task_timeout` and `task_result_ttl`, a
   two-second poll interval, 64 running tasks.
6. **Failure text for runner tools run inline.** A queued Django job that
   fails answers "<tool> failed: <ExceptionClass>"; the same function run
   inline answers with the exception's message. Make the inline answer match
   (class name only, for runner tools), or leave inline as every other tool
   behaves?


## 16. How others handle Tasks (checked 2026-11-30)

- **Official Python SDK** (`mcp` 2.3.0): does not implement the extension.
  Version 2 removed the earlier experimental tasks; the roadmap lists the
  Tasks extension as deferred (issue 2806), and the conformance suite's
  `tasks-*` scenarios are in its expected-failures list. It has a generic
  server `Extension` API that a tasks runtime could be built on.
- **FastMCP** (4.2.6): implements it in a separate optional package,
  `fastmcp-tasks`, on Docket (`pydocket`), with a `memory://` backend for one
  process and Redis or Valkey for anything larger. Tools opt in with
  `@mcp.tool(task=True)` or `TaskConfig(mode="optional" | "required" |
  "forbidden")`, and the server must also call
  `mcp.add_extension(TasksExtension(...))`. Async functions only, tools
  only, polling only. It supports `input_required` (the tool returns an
  `InputRequiredResult`), progress through a dependency, an embedded worker
  plus extra workers from a CLI, auth-scoped task keys, and an optional
  encryption key for the caller snapshot it stores for workers.
- **Same shape as micromcp:** `task=True`, the optional and required modes,
  inline answers for clients without the extension, tools only, polling only.
- **Different:** FastMCP has one engine and needs Redis beyond one process;
  micromcp has a dependency-free in-process runner and adapters for the queue
  a site already runs. FastMCP requires explicit enablement so nobody ends up
  on the in-memory backend by accident; micromcp defaults to memory with a
  warning. FastMCP supports mid-task input and refuses sync functions;
  micromcp is the reverse on both.
- **Both were then used (2026-11-30).** The official conformance suite
  (`modelcontextprotocol/conformance` 0.2.0-alpha.12): every `tasks-*`
  scenario this design covers passes on ASGI and WSGI (lifecycle, capability
  negotiation, wire fields, request-state removal, request headers, dispatch
  and envelope, required-task error); the two that need `input_required` or
  MRTR fail by design. FastMCP 4.2.6's client and the `mcp` 2.3.0 client:
  326 of 326 checks on both transports and both eras. The suite's core
  scenarios and two reviews of the non-task code found bugs outside Tasks;
  those fixes are in the changelog under "Conformance".
