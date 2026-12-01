# Asking the user: design

Status: implemented, 2026-11-30. Section 6 records what the implementation
chose where this was silent.

A handler can ask the person at the other end a question partway through a
call and get the answer back. This is the 2026-07-28 revision's *elicitation*
(`elicitation/create`), carried two ways:

- **In an ordinary call**, by Multi Round-Trip Requests (MRTR): the server
  answers `resultType: "input_required"`, and the client sends the same
  request again with the answers.
- **In a task**, by the Tasks extension's `input_required` status: the client
  sees the question when it polls and answers with `tasks/update`.

Sources: the specification's `basic/patterns/mrtr`, `client/elicitation`, and
the Tasks extension (see `docs/design/tasks.md`, section 1).

## 1. Handler API

```python
from micromcp import MCP, Context

@mcp.tool(destructive=True)
async def cleanup(folder: str, ctx: Context) -> dict:
    stale = find_stale(folder)                       # no side effects before the ask
    answer = await ctx.ask(f"Delete {len(stale)} files in {folder}?",
                           {"confirm": bool, "keep_logs": bool})
    if not answer.accepted or not answer["confirm"]:
        return {"deleted": 0}
    return {"deleted": delete(stale, keep_logs=answer["keep_logs"])}
```

On `Context`:

| Member | Meaning |
| --- | --- |
| `await ctx.ask(message, fields, *, key=None)` | A form question. Returns an `Answer`. |
| `await ctx.ask_url(message, url, *, key=None)` | A URL-mode question: the user is sent to `url`. Returns an `Answer` with no content. |
| `await ctx.ask_all(*questions)` | Several questions at once, in one round. Returns their answers in order. |
| `ctx.ask_sync(...)`, `ctx.ask_url_sync(...)`, `ctx.ask_all_sync(...)` | The same, for a sync (`def`) handler. |
| `ctx.can_ask` | Whether a form question can reach this caller (see 1.3). |
| `ctx.can_ask_url` | The same for URL mode. |

Module-level builders for `ask_all`:

- `question(message, fields, *, key=None)`
- `url_question(message, url, *, key=None)`
- `input_request(method, params, *, key=None)`: a raw server-to-client request
  for the two other methods MRTR may carry, `sampling/createMessage` and
  `roots/list`. The specification deprecates both; this exists so they are
  possible, not because they are recommended. Its answer is the client's raw
  response, a dict.

### 1.1 `Answer`

| Member | Meaning |
| --- | --- |
| `.action` | `"accept"`, `"decline"`, or `"cancel"` |
| `.accepted`, `.declined`, `.cancelled` | booleans for the three |
| `.content` | the submitted fields (a dict) on accept in form mode, else `None` |
| `answer["name"]`, `answer.get("name", default)` | read a field; `KeyError` / the default when not accepted |

### 1.2 `fields`

What a form asks for. One of:

- a dict of field name to Python type: `{"confirm": bool, "note": str | None}`;
- a `TypedDict` or dataclass class;
- a ready JSON Schema: a dict with `"type": "object"` and `"properties"`.

The specification limits a form to a flat object whose properties are
strings, numbers, booleans, or enums, plus arrays of enums (multi-select).
Allowed Python types: `str`, `int`, `float`, `bool`, `datetime.date` and
`datetime.datetime` (a string with `format`), a string-valued `Enum`, a
`Literal` of strings, `list` of those enums, and `X | None` (the field is
then not required). Anything else, or a nested object, raises `ValueError`
from the ask, as a handler bug.

### 1.3 When a question cannot be asked

`ctx.can_ask` is true only when all of these hold:

- the request is of the 2026-07-28 era (a 2025-era client asked differently,
  over a session this server does not keep);
- the client declared the `elicitation` capability on this request (`{}` or
  `{"form": {}}` means form mode; URL mode needs `{"url": {}}`). The
  specification forbids sending a client a request it did not declare;
- the server can carry the question: inside an in-process task always; in an
  ordinary call only when the server was given `secret=` (section 2.3).

Calling `ask` when the client or era cannot be asked raises `CannotAsk`.
A handler checks `can_ask` first, or catches it, to fall back. Uncaught in an
ordinary 2026-07-28 call it is answered `-32021` (`400`) with
`data.requiredCapabilities` naming the capability, for tools, prompts, and
resources alike: the specification requires that of a request that needs a
capability its client did not declare ("the server MUST return a
MissingRequiredClientCapabilityError"). Uncaught in a task or a 2025-era
call, where that answer does not exist, it is the handler's failure like any
other (an `isError` result for a tool). `CannotAsk.required` holds the
capability. (As first written, this section made it an `isError` result
everywhere; the official conformance suite showed that broke the MUST.)
Calling `ask` in an ordinary call on a server with no `secret=` is a
configuration error: a logged `500`.

A tool with a `runner=` (Django, Celery) takes no `Context`, so it cannot ask.

`input_request(...)` is gated on the capability for its method (`sampling`,
`roots`) in the same way.

### 1.4 Keys

Each question has a key that pairs it with its answer. By default it is the
question's position in the call plus a digest of what is asked
(`q1-3fa9c2d1`), so a handler that asks something different at the same
position on a later round is asked again rather than handed a stale answer.
An explicit `key=` must match `[A-Za-z0-9_.-]{1,64}` and be unique in the
call.

## 2. In an ordinary call (MRTR)

Supported on `tools/call`, `prompts/get`, and `resources/read`: the three
requests MRTR allows, and the three whose handlers may take a `Context`.

### 2.1 The rounds

1. The handler runs. At the first `ask` (or `ask_all`) with an unanswered
   question it stops there, and the server answers:

   ```json
   {"resultType": "input_required",
    "inputRequests": {"q1-3fa9c2d1": {"method": "elicitation/create",
        "params": {"mode": "form", "message": "...", "requestedSchema": {...}}}},
    "requestState": "<signed token>"}
   ```

2. The client asks the user and sends the same request again, with a new
   JSON-RPC id, plus `params.inputResponses` (key to response) and
   `params.requestState` echoed exactly.
3. The handler runs again **from the top**. This time `ask` finds its answer
   and returns it. A later `ask` may start another round.

**The rule this imposes:** everything before an `ask` runs once per round.
Code before the last `ask` must have no side effects and must ask the same
questions in the same order given the same answers. The README says so
prominently.

How the handler stops: `ask` raises an internal control-flow exception that
derives from `BaseException`, so a handler's `except Exception` does not
swallow it. `try/finally` blocks run as usual.

### 2.2 What the server checks on a retry

In this order, before the handler runs:

1. `params.requestState`, when present, must be a string that verifies
   (section 2.3). Otherwise `-32602`, HTTP 400, with the fixed message
   "Invalid or expired requestState"; the real reason goes to the log only.
2. `params.inputResponses`, when present, must be an object whose values are
   objects. Otherwise `-32602`.

Then the answers available to the handler are those carried in the state
plus those in `inputResponses`. Keys the handler never asks are ignored. An
elicitation response is usable when its `action` is one of the three and, on
`accept` in form mode, its `content` is an object that conforms to the
schema that was asked. An unusable response counts as no answer: the
question is asked again in a new `input_required` result, not answered with
an error.

`inputResponses` without `requestState` is accepted: the state only carries
answers from earlier rounds.

The result of a round that still needs input has exactly `resultType`,
`inputRequests`, and `requestState` (plus the server `_meta` every result
carries). It is never an `isError` result, and `outputSchema` does not apply
to it. On a streaming call it is the stream's final frame.

### 2.3 `requestState` and the server secret

`requestState` carries the answers gathered so far, so the client need not
resend them and the server keeps nothing between rounds. It is signed with
`TaskTokens` (HMAC-SHA256, standard library) under salt `"micromcp.ask"`,
with a lifetime of `ask_ttl` seconds, and bound to:

- the method and its target (tool name, prompt name, or resource URI);
- a digest of the arguments;
- the caller's owner key, derived as for tasks (`task_owner`, or the
  principal's `iss` and `sub`); a principal with no derivable key is the
  same logged `500` as for tasks.

A state that fails any of these is refused as in 2.2. The state is signed,
not encrypted: the client can read the user's own earlier answers in it.

New server options:

| Option | Meaning |
| --- | --- |
| `secret=None` | A `str` or `bytes` of at least 32 bytes, or a list of them for rotation (the first signs, all verify). Required for questions in ordinary calls. There is no generated default: a per-process key would fail whenever a retry reached another worker. `python -m micromcp secret` prints one to keep (`micromcp.new_secret()` in code); a one-process server can pass `new_secret()` at startup. |
| `ask_ttl=600.0` | Seconds a `requestState` stays valid. |

`TaskTokens` now requires secrets of at least 32 bytes (it was 16), matching
the official SDKs. This also applies to `CeleryTasks(secret=)` and
`DjangoTasks(secret=)`.

## 3. In a task

For an in-process task (`task=True` on the tool, a declaring client, a
`tasks=` store), `ask` does not replay. The handler pauses:

1. The task's status becomes `input_required`, and the record holds the
   outstanding questions.
2. `tasks/get` returns the task with `inputRequests` (key to request).
3. `tasks/update` with `inputResponses` delivers answers. It is acknowledged
   with an empty result at once. Answers to keys that are not outstanding are
   ignored; a partial set leaves the rest outstanding; an unusable response
   (2.2) leaves its question outstanding.
4. When every question of that `ask` is answered, the status returns to
   `working` and the handler resumes.

Details:

- Keys are unique over the task's life (`q1`, `q2`, ...); a question asked
  again gets a new key.
- `can_ask` comes from the capabilities of the `tools/call` that created the
  task.
- `task_timeout` keeps running while a task waits. `tasks/cancel` works in
  `input_required` as in `working`.
- A sync handler's `ask_sync` blocks its pool thread until the answer, the
  cancel, or the timeout.
- No `secret=` is needed: nothing leaves the process.

Store changes (`src/micromcp/tasks.py`):

- `TASK_STATUSES` gains `"input_required"`. It is not terminal.
- `TaskRecord` gains `input_requests: dict | None = None`.
- `transition(...)` gains `input_requests=`; it is stored when the new status
  is `input_required` and cleared on any other transition. `expect` may be a
  status or a tuple of statuses.
- `set_message`, `request_cancel`, and `heartbeat` apply to a task that is
  `working` or `input_required`.

## 4. Not included

- A question asked *before* a call becomes a task (the specification's
  "resolve MRTR synchronously before `CreateTaskResult`"). A task tool called
  by a declaring client asks through the task. The conformance scenario
  `tasks-mrtr-composition` therefore still fails.
- Questions from queue-runner tools (Django, Celery).
- Elicitation for 2025-era clients.
- `notifications/elicitation/complete` for URL mode.

## 5. Conformance target

With a fixture server exposing the tools and prompt the scenarios name
(`test_input_required_result_elicitation`, `..._sampling`, `..._list_roots`,
`..._request_state`, `..._multiple_inputs`, `..._multi_round`,
`..._tampered_state`, `..._capabilities`, the prompt
`test_input_required_result_prompt`, and the task tools `confirm_delete` and
`multi_input`), every `input-required-result-*` scenario and
`tasks-mrtr-input` of the official conformance suite should pass on ASGI and
WSGI.

## 6. Implementation notes (2026-11-30)

- **Answer content** is converted to the declared types, as tool arguments
  are. Fields the form did not ask for are kept. `Answer`'s repr shows field
  names, never values.
- **Order of retry checks.** `requestState` is checked after authentication
  and before the tool is looked up, so a bad state gets the same refusal for
  a hidden, a missing, and a visible tool. A `requestState` is always
  issued, even when it carries no answers yet. The state's answers win over
  a resent answer for the same key.
- **Order of failures.** `CannotAsk` (the client or the era) comes before the
  missing-secret `500`. On a 2025-era request, `requestState` and
  `inputResponses` are ignored.
- **Size.** A `requestState` is at most `max_body // 2` characters, so its
  retry always fits in a request body; answers too large to carry are
  `-32602`.
- **`tasks/update`** is acknowledged after the store shows the new state, so
  a `tasks/get` sent straight after the reply sees it.
- **In a task,** an explicit `key=` may be used once; `ask_sync` from an
  `async` handler is refused rather than block the event loop; a sync
  handler woken by cancel or timeout stops at its `ask_sync`.
- **Raw requests.** The answer to a `sampling/createMessage` or `roots/list`
  request must have the minimal shape of its result (`role`, `model`,
  `content`; a `roots` list of entries with a `uri`), or it is asked again.
- **Django.** A `SECRET_KEY` shorter than 32 bytes fails on first use with a
  logged `500`; Django's generated keys are 50 characters.
- **Known limits.** The argument digest is taken over the re-serialized
  JSON, so a client that resends `1` where it sent `1.0` has its state
  refused. An explicit `key=` reused for a different question on a later
  round can be handed the old answer if it happens to fit the new form;
  default keys carry a digest of the question and avoid this.

## 7. Verification (2026-11-30)

- Two suites: `tests/test_ask.py`, and `tests/test_ask_wire.py`, written from
  this document and the specification without reading the implementation.
  (Merged into `tests/test_ask.py` since: one suite per feature.)
- Official conformance suite (0.2.0-alpha.12), with fixtures written against
  the public API only: all 14 `input-required-result-*` scenarios and
  `tasks-mrtr-input` pass on ASGI and WSGI; `tasks-mrtr-composition` fails by
  design (section 4). No scenario that passed before regressed.
- The official `mcp` 2.3.0 client drives the rounds through its elicitation
  callback; FastMCP 4.2.6's client answers a task's question through
  `tasks/update`. Both on uvicorn and waitress.
