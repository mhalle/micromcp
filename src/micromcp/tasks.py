"""Task storage for the Tasks extension (`io.modelcontextprotocol/tasks`).

Experimental. A task is the durable record of one `tools/call` that the server
chose to answer with a handle instead of a result. The server core creates and
advances records; a store only keeps them. Design: docs/design/tasks.md.

All times are seconds since the epoch, as `time.time()` returns them, and are
always passed in by the caller: a store never reads the clock itself, so its
behavior is testable.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
from typing import Protocol, runtime_checkable

from ._constants import log
from .schema import _fname

TASK_STATUSES = ("working", "input_required", "completed", "failed", "cancelled")
TASK_TERMINAL = ("completed", "failed", "cancelled")
# The statuses of a task that has not ended: it may still be cancelled, take
# a status message, and say it is alive. `input_required` is a pause in the
# run (the handler waits for answers), not an end.
_TASK_RUNNING = ("working", "input_required")


@dataclasses.dataclass
class TaskRecord:
    """One task, as a store keeps it.

    task_id           unguessable, chosen by the server core
    owner             the key of the principal that created it; None when the
                      server has no authentication
    tool              the tool's name (for logs; never used for dispatch)
    status            one of TASK_STATUSES; `input_required` while the handler
                      waits for the client to answer questions
    created           when it was created
    updated           when its status or message last changed; a heartbeat
                      does not change it
    deadline          the run is cancelled and failed after this time
    expires           the record is hidden from `get` from this time on
    message           the wire `statusMessage`, when set
    cancel_requested  a `tasks/cancel` arrived
    heartbeat         when the process running it last said it was alive
    result            completed: the CallToolResult. Treat as read-only.
    error             failed: {"code", "message"[, "data"]}. Treat as read-only.
    input_requests    input_required: the outstanding questions, key to request
                      (the wire `inputRequests`); None in every other status.
                      Treat as read-only.
    """

    task_id: str
    owner: str | None
    tool: str
    status: str
    created: float
    updated: float
    deadline: float
    expires: float
    message: str | None = None
    cancel_requested: bool = False
    heartbeat: float = 0.0
    result: dict | None = None
    error: dict | None = None
    input_requests: dict | None = None


@runtime_checkable
class TaskStore(Protocol):
    """What the server core needs from a task store.

    Every method is synchronous and must be safe to call from several threads
    at once. `blocking` says whether a call may wait on I/O: the core runs a
    blocking store's calls off the event loop, and calls a non-blocking one
    directly.

    A record whose `expires` is at or before `now` is *expired*: every method
    below treats it exactly like a record that does not exist. Only `purge`
    deletes; a read never does.
    """

    blocking: bool

    def create(self, rec: TaskRecord) -> None:
        """Keep a copy of `rec`. When this returns, `get` finds it. Raises
        ValueError if a record with this `task_id` is already kept (expired or
        not)."""

    def get(self, task_id: str, now: float) -> TaskRecord | None:
        """A copy of the record, or None when it is unknown or expired.
        Changing the returned record does not change the stored one."""

    def transition(self, task_id: str, now: float, *, expect: str | tuple[str, ...],
                   status: str, message: str | None = None, result: dict | None = None,
                   error: dict | None = None, expires: float | None = None,
                   input_requests: dict | None = None) -> bool:
        """Move a task from status `expect` to `status`, atomically.

        `expect` is one status or a tuple of them. If the record exists, is
        not expired, and its status is `expect` (or one of them): set `status`
        and `updated = now`; set `message`, `result`, `error`, and `expires`
        where the argument is not None; when `status` is `input_required`, set
        `input_requests` where the argument is not None, and on any other
        status clear it to None; return True. Otherwise change nothing and
        return False. The check and the change are one atomic step: of
        concurrent calls that each move the task out of every status the
        others expect, exactly one returns True. `status` must be one of
        TASK_STATUSES (ValueError otherwise)."""

    def set_message(self, task_id: str, message: str, now: float) -> bool:
        """Set the status message of a `working` or `input_required` task and
        `updated = now`. Returns False, changing nothing, for any other task."""

    def request_cancel(self, task_id: str, now: float) -> bool:
        """Record that cancellation was asked for. Returns True when the task
        is `working` or `input_required` (the flag is now set, whether or not
        it already was); False, changing nothing, otherwise."""

    def heartbeat(self, task_id: str, now: float) -> bool:
        """Set `heartbeat = now` on a `working` or `input_required` task.
        Returns the task's `cancel_requested`; False for any other task."""

    def purge(self, now: float) -> int:
        """Delete every expired record. Returns how many were deleted."""

    def close(self) -> None:
        """Release what the store holds. Idempotent."""


class MemoryTaskStore:
    """Tasks in a dict, for one process. Records are gone when it exits."""

    blocking = False

    def __init__(self):
        self._recs: dict[str, TaskRecord] = {}
        self._lock = threading.Lock()

    def _live(self, task_id, now):
        # Caller holds the lock. Expired records stay in the dict until purge,
        # so a read never deletes behind a writer's back.
        rec = self._recs.get(task_id)
        return rec if rec is not None and rec.expires > now else None

    def _running(self, task_id, now):
        rec = self._live(task_id, now)
        return rec if rec is not None and rec.status in _TASK_RUNNING else None

    def create(self, rec):
        with self._lock:
            if rec.task_id in self._recs:
                raise ValueError(f"task {rec.task_id!r} already exists")
            # A shallow copy: result and error are read-only by contract, and
            # copying a large result on every poll would cost for nothing.
            self._recs[rec.task_id] = dataclasses.replace(rec)

    def get(self, task_id, now):
        with self._lock:
            rec = self._live(task_id, now)
            return None if rec is None else dataclasses.replace(rec)

    def transition(self, task_id, now, *, expect, status, message=None,
                   result=None, error=None, expires=None, input_requests=None):
        if status not in TASK_STATUSES:
            raise ValueError(f"unknown task status {status!r}")
        expected = expect if isinstance(expect, tuple) else (expect,)
        with self._lock:
            rec = self._live(task_id, now)
            if rec is None or rec.status not in expected:
                return False
            rec.status, rec.updated = status, now
            # The questions belong to the pause: kept only while it lasts, so a
            # task that resumed or ended never shows a stale one.
            if status != "input_required":
                rec.input_requests = None
            elif input_requests is not None:
                rec.input_requests = input_requests
            if message is not None:
                rec.message = message
            if result is not None:
                rec.result = result
            if error is not None:
                rec.error = error
            if expires is not None:
                rec.expires = expires
            return True

    def set_message(self, task_id, message, now):
        with self._lock:
            rec = self._running(task_id, now)
            if rec is None:
                return False
            rec.message, rec.updated = message, now
            return True

    def request_cancel(self, task_id, now):
        with self._lock:
            rec = self._running(task_id, now)
            if rec is None:
                return False
            rec.cancel_requested = True
            return True

    def heartbeat(self, task_id, now):
        with self._lock:
            rec = self._running(task_id, now)
            if rec is None:
                return False
            rec.heartbeat = now
            return rec.cancel_requested

    def purge(self, now):
        with self._lock:
            dead = [k for k, r in self._recs.items() if r.expires <= now]
            for k in dead:
                del self._recs[k]
            return len(dead)

    def close(self):
        with self._lock:
            self._recs.clear()


@runtime_checkable
class TaskRunner(Protocol):
    """Runs a tool's tasks somewhere other than this process: a job queue, a
    worker pool, another service. Named per tool with `mcp.tool(task=...,
    runner=...)`; tools without one run here, recorded in the server's
    TaskStore. See section 12 of docs/design/tasks.md.

    Every method is synchronous and may block: the core always calls them on
    its request pool, never on the event loop. `core` is the server handling
    the request; a runner builds the results it reports with
    `core.tool_result(tool, value)` and `core.tool_error(text)`, so they are
    exactly what an inline call would have answered.

    A record a runner returns is wire-ready: for `completed`, `result` is a
    finished CallToolResult; for `failed`, `error` is a JSON-RPC error object.
    The core still does everything around it: the checks before a task exists,
    the owner check against `rec.owner`, "Task not found" for anything else,
    and the wire shape (`ttlMs` from `rec.expires - rec.created`).
    """

    def start(self, core, tool: str, kwargs: dict, owner: str | None,
              now: float) -> TaskRecord | None:
        """Hand one call of `tool` to the runner and return its task's record,
        with `owner` as given and a `task_id` the runner chose: unguessable,
        at most MAX_URI characters, printable ASCII without spaces (it travels
        in the Mcp-Name header). `kwargs` are the JSON values the client sent,
        validated against the tool's schema but not converted. Return None
        when no task can be made for this call: the core then runs the tool
        inline, as for a client without the extension. An exception is logged
        and answered with a 500 that reveals nothing."""

    def get(self, core, task_id: str, now: float) -> TaskRecord | None:
        """The record for an ID this runner issued, or None for any other ID
        (another runner's, the in-process store's, a forged or expired one).
        Called for every task request until a runner claims the ID, so it must
        be cheap for foreign IDs. An exception is logged and read as None."""

    def cancel(self, core, rec: TaskRecord, now: float) -> None:
        """Ask the runner to stop the task behind `rec`, which `get` returned
        and the caller owns. It may do nothing: the spec lets a server
        acknowledge a cancel without stopping the work."""

    # Optional, not part of the protocol check: `wait`, None or a finite
    # number of seconds above 0. With a number, a call from a client that
    # cannot take a task is started here anyway (owner None) and the core
    # polls `get` for up to that long, answering as an inline call would
    # (section 10.3 of docs/design/django.md). A runner without the attribute,
    # or with any other value, behaves as None.


# ------------------------------------------------------------------ queue runners
# A TaskRunner for any job queue that can look a job up by its ID, with the
# standard library only. Contract: section 13 of docs/design/tasks.md.

JOB_STATES = ("queued", "running", "done", "failed", "cancelled")


@dataclasses.dataclass
class JobState:
    """What a queue knows about one job, as `QueueRunner.lookup` reports it.

    state    one of JOB_STATES
    value    done: what the job's function returned
    error    failed: a short text that is safe to show the caller, by
             convention the exception's class name; never a message or a
             traceback, which can carry anything the server knows
    message  queued or running: shown as the status message instead of the
             default ("queued", "running")
    updated  when the job last changed state, in epoch seconds, if the queue
             knows
    """

    state: str
    value: object = None
    error: str | None = None
    message: str | None = None
    updated: float | None = None


# A token is at most this long to be read at all: the core refuses task IDs
# over MAX_URI (2048) anyway, and this bounds the work an anonymous caller can
# make `read` do before the signature is even checked.
_TOKEN_MAX = 4096
_TOKEN_PART = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN_SKEW = 60.0          # seconds a token may be "from the future" (clock skew)
_TOKEN_DUMP = {"separators": (",", ":"), "ensure_ascii": False, "allow_nan": False}


def _tokens_secret(s) -> bytes:
    if isinstance(s, str):
        try:
            s = s.encode("utf-8")
        except UnicodeError:
            raise ValueError("a secret must be valid UTF-8 text or bytes") from None
    elif not isinstance(s, (bytes, bytearray)):
        raise ValueError(f"a secret must be a str or bytes, not {type(s).__name__}")
    if len(s) < 32:
        # 256 bits, the HMAC-SHA256 key size, as the official SDKs require.
        raise ValueError("a secret must be at least 32 bytes; make one with "
                         "`python -m micromcp secret`")
    return bytes(s)


def _tokens_age(max_age) -> float:
    # bool is an int; True seconds is surely a mistake.
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) \
            or not math.isfinite(max_age) or max_age <= 0:
        raise ValueError("max_age must be a finite number of seconds above 0")
    return float(max_age)


def _runner_wait(wait) -> float | None:
    """A runner's `wait`, checked: None, or a finite number of seconds above
    0, as a float. Anything else raises (TypeError for a bool or a non-number,
    ValueError for a number out of range)."""
    if wait is None:
        return None
    if isinstance(wait, bool) or not isinstance(wait, (int, float)):
        raise TypeError("wait must be None or a number of seconds")
    if not math.isfinite(wait) or wait <= 0:
        raise ValueError("wait must be None or a finite number of seconds above 0")
    return float(wait)


def _tokens_salt(salt) -> bytes:
    if not isinstance(salt, str) or not salt:
        raise ValueError("salt must be a non-empty string")
    try:
        return salt.encode("utf-8")
    except UnicodeError:
        raise ValueError("salt must be valid UTF-8 text") from None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_secret() -> str:
    """A fresh random secret for `Server(secret=...)`, `CeleryTasks(secret=...)`,
    or `TaskTokens`: 64 URL-safe characters holding 384 random bits.

    Make one ONCE and keep it (an environment variable, a secret manager), so
    every worker and every restart signs and verifies with the same value:

        $ python -m micromcp secret

    Calling this at startup instead gives each process its own secret, and
    then a question's retry, or a queue task's poll, that reaches another
    worker is refused. That is only right for a server that is one process,
    where what was in flight is simply lost on restart.
    """
    return secrets.token_urlsafe(48)


def _cli(argv) -> int:
    """`python -m micromcp <command>`. One command so far: `secret`."""
    if list(argv) == ["secret"]:
        print(new_secret())
        return 0
    print("usage: python -m micromcp secret\n\n"
          "  secret   print a fresh random secret for secret= (keep it; give every\n"
          "           worker the same one)")
    return 0 if list(argv) in (["-h"], ["--help"]) else 2


class TaskTokens:
    """Signed task IDs: what lets a runner keep no store of its own. The ID a
    client holds carries what the runner needs (the queue's job ID, the owner
    key, the tool), signed with HMAC-SHA256 so it cannot be forged or altered.
    Signed, not encrypted: its holder can read it.

    secret    a str or bytes of at least 32 bytes, or a list of them: the
              first signs and all verify, so a secret can be rotated
    salt      separates uses of one secret; a token made under one salt never
              reads under another
    max_age   seconds a token is good for after it is issued

    A token is `<body>.<signature>`, both base64url without padding, so it is
    safe in an HTTP header. The body is the compact JSON `[issued_ms,
    payload]`; the issue time is kept in whole milliseconds (the precision of
    the wire's timestamps), so `read` gives back `now` truncated to the
    millisecond. Any bad argument is a ValueError.
    """

    # Tokens longer than this are not read at all (see _TOKEN_MAX). The tokens
    # that carry a requestState's answers set their own, larger cap.
    _limit = _TOKEN_MAX

    def __init__(self, secret, *, salt: str = "micromcp.tasks", max_age: float = 86400.0):
        given = list(secret) if isinstance(secret, (list, tuple)) else [secret]
        if not given:
            raise ValueError("secret must be a secret or a non-empty list of them")
        salt_b = _tokens_salt(salt)
        self.salt, self.max_age = salt, _tokens_age(max_age)
        # One key per secret, derived with the salt, so the salt separates
        # uses without ever being part of what a token carries.
        self._keys = [hmac.new(_tokens_secret(s), b"micromcp.TaskTokens\x00" + salt_b,
                               hashlib.sha256).digest() for s in given]

    def _sign(self, key: bytes, body: str) -> str:
        return _b64(hmac.new(key, body.encode("ascii"), hashlib.sha256).digest())

    def _mint(self, payload: dict, now: float) -> tuple[str, float]:
        """The token, and the issue time exactly as `read` will give it back."""
        if not isinstance(payload, dict):
            raise TypeError("a token's payload must be a dict (a JSON object)")
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("now must be a finite number of seconds")
        # Truncated, never rounded up: a task must not be created after `now`
        # (nor after a job the queue stamps a moment later).
        ms = math.floor(now * 1000)
        body = _b64(json.dumps([ms, payload], **_TOKEN_DUMP).encode("utf-8"))
        return f"{body}.{self._sign(self._keys[0], body)}", ms / 1000

    def issue(self, payload: dict, now: float) -> str:
        """A token carrying `payload` (a JSON object), issued at `now`."""
        return self._mint(payload, now)[0]

    def read(self, token: str, now: float):
        """`(payload, issued)` for a token these secrets issued under this
        salt less than `max_age` seconds before `now`; None for anything else
        (not a token, altered, another secret or salt, expired, or issued
        more than 60 seconds in the future). Never raises on a bad token."""
        try:
            return self._read(token, now)
        except Exception:               # belt and braces: a bad token is never an error
            return None

    def _read(self, token, now):
        if not isinstance(token, str) or len(token) > self._limit or token.count(".") != 1:
            return None
        body, sig = token.split(".")
        if not _TOKEN_PART.fullmatch(body) or not _TOKEN_PART.fullmatch(sig):
            return None
        given = sig.encode("ascii")
        # Every key is tried, each compared in constant time; which one
        # matched says nothing a caller can use.
        if not any(hmac.compare_digest(self._sign(k, body).encode("ascii"), given)
                   for k in self._keys):
            return None
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        text = raw.decode("utf-8")
        data = json.loads(text)
        # Exactly the shape `issue` makes, byte for byte: a signed body that
        # re-encodes differently was not made here (or not by this version).
        if not isinstance(data, list) or len(data) != 2:
            return None
        ms, payload = data
        if type(ms) is not int or not isinstance(payload, dict) \
                or json.dumps(data, **_TOKEN_DUMP) != text:
            return None
        issued = ms / 1000
        if not now - issued < self.max_age or issued - now > _TOKEN_SKEW:
            return None
        return payload, issued


class QueueRunner:
    """A TaskRunner for a job queue that can look a job up by its ID: the
    token, the owner, the expiry, and the mapping from a job's state to an MCP
    task are done here, once, so an adapter is only the calls that are about
    its queue. Subclass it and supply the hooks; section 13.3 of the design
    is the full contract.

        class MyQueue(QueueRunner):
            def enqueue(self, tool, job, kwargs):
                return job.submit(**kwargs).id          # None: run inline
            def lookup(self, tool, job, job_id):
                s = job.status(job_id)                  # None if unknown
                return None if s is None else JobState(...)

        runner = MyQueue(secret=os.environ["MCP_TASK_SECRET"])   # 32+ bytes
        runner.add(mcp, plain_function, the_job)

    Hooks (synchronous, may block; they run on the server's pool threads):

        enqueue(tool, job, kwargs) -> str | None
            Hand the call to the queue; return its job ID (a str), or None to
            have the call run inline instead. `kwargs` are the client's JSON
            values, validated but not converted, plus a `Principal` parameter
            as is. An exception is a logged 500 "Internal error".
        lookup(tool, job, job_id) -> JobState | None
            The job's state; None when the queue has no such job ("Task not
            found"). An exception, or a state not in JOB_STATES or with
            fields of the wrong type, is logged and the task reads as
            `working`, "status unavailable": the ID is proven ours by its
            signature, so the queue being unreadable must not tell the client
            to give the task up.
        stop(tool, job, job_id) -> None
            Ask the queue to cancel the job; called by `tasks/cancel` while
            the task is working. The default does nothing, which the spec
            allows: the cancel is acknowledged and the work goes on.
        secrets()
            The signing secret(s), asked for once, on first use, when
            `secret=None` was given; the result is cached. The default
            raises: a subclass with no secret of its own requires `secret=`.
        same_job(a, b) -> bool
            Whether two jobs registered under one tool name are the same one.
            The default is identity.

    `wait` (None, the default, or a finite number of seconds above 0) is for
    clients that cannot take a task (no Tasks extension declared, for a tool
    that is not `required`, or a 2025-era call). With None their calls run the
    function inline, in the web process. With a number the job is enqueued
    anyway and the server polls `get` for up to `wait` seconds, then answers
    as an inline call would: the result, or an `isError` result when the job
    failed, was cancelled, was lost, or is still running (it is not stopped).
    Section 10.3 of docs/design/django.md.

    `job` is whatever the adapter enqueues for a tool; this class only keeps
    it per tool name and hands it back. The task ID is a `TaskTokens` token
    over `{"j": job_id, "o": owner, "t": tool}`; a task is reachable for
    `max_age` seconds from its creation, whatever its state. One runner
    serves one MCP. The provided methods are thread-safe.
    """

    def __init__(self, *, secret=None, salt: str = "micromcp.tasks", max_age: float = 86400.0,
                 wait: float | None = None):
        _tokens_salt(salt)                      # checked now even when the secret comes later
        self.salt, self.max_age = salt, _tokens_age(max_age)
        self.wait = _runner_wait(wait)
        self._lock = threading.Lock()
        self._tok = None if secret is None else TaskTokens(secret, salt=salt, max_age=max_age)
        self._jobs: dict = {}                   # tool name -> job
        self._mcp = None

    # -- hooks ------------------------------------------------------------
    def enqueue(self, tool: str, job, kwargs: dict):
        raise NotImplementedError

    def lookup(self, tool: str, job, job_id: str):
        raise NotImplementedError

    def stop(self, tool: str, job, job_id: str) -> None:
        return None

    def secrets(self):
        raise RuntimeError(f"{type(self).__name__} has no secret of its own: pass secret=")

    def same_job(self, a, b) -> bool:
        return a is b

    # -- provided ---------------------------------------------------------
    def add(self, mcp, fn, job, *, required: bool = False, **options):
        """Register `fn` as a tool of `mcp` run by this runner, and remember
        `job` under the tool's name. `fn` gives the tool its name, schema,
        and description, and is what runs inline; other options pass through
        to `mcp.tool`. Refused, with nothing registered: `task=` or `runner=`
        in the options (TypeError), a non-bool `required` (TypeError), a
        second MCP, or a name this runner holds for a different job
        (ValueError), and anything `mcp.tool` refuses. Returns `job`."""
        for key in ("task", "runner"):
            if key in options:
                raise TypeError(f"{type(self).__name__} sets {key}= itself")
        if not isinstance(required, bool):
            raise TypeError("required must be a bool")
        name = options["name"] if options.get("name") is not None else _fname(fn)
        # Held across mcp.tool so two threads cannot both pass the checks for
        # one name; mcp.tool never calls back into the runner.
        with self._lock:
            if self._mcp is not None and self._mcp is not mcp:
                # Results are built by the serving core from its own registry,
                # and a token names its tool by name: two registries could
                # disagree about what that name is.
                raise ValueError(f"this {type(self).__name__} already serves another MCP; "
                                 f"make one per MCP")
            if name in self._jobs and not self.same_job(self._jobs[name], job):
                raise ValueError(f"tool {name!r} is already registered here for another job")
            mcp.tool(fn, task="required" if required else True, runner=self, **options)
            self._mcp = mcp
            self._jobs[name] = job
        return job

    def _tokens(self) -> TaskTokens:
        tok = self._tok
        if tok is None:
            with self._lock:
                if self._tok is None:
                    # Not cached on failure: a secret that is not configured
                    # yet (settings still loading) is asked for again.
                    self._tok = TaskTokens(self.secrets(), salt=self.salt, max_age=self.max_age)
                tok = self._tok
        return tok

    def _job(self, tool):
        with self._lock:
            return (True, self._jobs[tool]) if tool in self._jobs else (False, None)

    def _claim(self, task_id, now):
        """`(job_id, owner, tool, job, created)` for a token this runner issued
        for a tool it holds, else None. No hook is called."""
        got = self._tokens().read(task_id, now)
        if got is None:
            return None
        p, created = got
        if set(p) != {"j", "o", "t"} or not isinstance(p["j"], str) \
                or not isinstance(p["t"], str) or not (p["o"] is None or isinstance(p["o"], str)):
            return None
        held, job = self._job(p["t"])
        return (p["j"], p["o"], p["t"], job, created) if held else None

    def _record(self, task_id, owner, tool, created, status, *, updated=None, message=None,
                result=None):
        end = created + self.max_age
        return TaskRecord(task_id=task_id, owner=owner, tool=tool, status=status,
                          created=created, updated=created if updated is None else updated,
                          deadline=end, expires=end, message=message, result=result)

    def start(self, core, tool, kwargs, owner, now):
        """TaskRunner.start: `enqueue`, then a `working` "queued" record whose
        ID is a fresh token. No `lookup`: the job was just handed over."""
        held, job = self._job(tool)
        if not held:
            return None
        # The signer first: failing after the enqueue would orphan a job.
        tokens = self._tokens()
        job_id = self.enqueue(tool, job, kwargs)
        if job_id is None:
            return None
        if not isinstance(job_id, str):
            raise TypeError(f"{type(self).__name__}.enqueue must return a str job ID or None, "
                            f"not {type(job_id).__name__}")
        token, created = tokens._mint({"j": job_id, "o": owner, "t": tool}, now)
        return self._record(token, owner, tool, created, "working", message="queued")

    def get(self, core, task_id, now):
        """TaskRunner.get: read the token (None, cheaply, for anything this
        runner did not issue), then `lookup`, mapped as section 13.3's table."""
        claim = self._claim(task_id, now)
        if claim is None:
            return None
        job_id, owner, tool, job, created = claim
        try:
            st = self.lookup(tool, job, job_id)
        except Exception:
            # Never the token in a log line: it is the caller's credential.
            log.exception("%s could not read the state of a job of tool %r",
                          type(self).__name__, tool)
            st = _UNAVAILABLE
        if st is None:
            return None
        if st is not _UNAVAILABLE and not _job_state_ok(st):
            log.error("%s.lookup returned %s for a job of tool %r, not a JobState with a "
                      "state in JOB_STATES and fields of the right types",
                      type(self).__name__, _job_state_desc(st), tool)
            st = _UNAVAILABLE
        if st is _UNAVAILABLE:
            return self._record(task_id, owner, tool, created, "working",
                                message="status unavailable")
        # The queue's clock is not ours: never report a change before creation.
        updated = created if st.updated is None else max(created, float(st.updated))
        if st.state in ("queued", "running"):
            return self._record(task_id, owner, tool, created, "working", updated=updated,
                                message=st.message or st.state)
        if st.state == "done":
            return self._record(task_id, owner, tool, created, "completed", updated=updated,
                                result=core.tool_result(tool, st.value))
        if st.state == "failed":
            text = f"{tool} failed: {st.error}" if st.error else f"{tool} failed"
            return self._record(task_id, owner, tool, created, "completed", updated=updated,
                                result=core.tool_error(text))
        return self._record(task_id, owner, tool, created, "cancelled", updated=updated,
                            message="Cancelled")

    def cancel(self, core, rec, now):
        """TaskRunner.cancel: `stop` the job behind the token."""
        claim = self._claim(rec.task_id, now)
        if claim is not None:
            job_id, _owner, tool, job, _created = claim
            self.stop(tool, job, job_id)


_UNAVAILABLE = object()      # QueueRunner.get: the queue could not say


def _job_state_ok(st) -> bool:
    if not isinstance(st, JobState) or st.state not in JOB_STATES:
        return False
    u = st.updated
    return (st.error is None or isinstance(st.error, str)) \
        and (st.message is None or isinstance(st.message, str)) \
        and (u is None or (not isinstance(u, bool) and isinstance(u, (int, float))
                           and math.isfinite(u)))


def _job_state_desc(st) -> str:
    # The state's name, not its repr: a repr would log the job's value.
    if isinstance(st, JobState):
        return f"a JobState with state {st.state!r}" if isinstance(st.state, str) \
            else "a JobState with a non-str state"
    return type(st).__name__
