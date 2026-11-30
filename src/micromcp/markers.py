"""The two parameter annotations the server fills in itself."""

from __future__ import annotations

from ._constants import LOG_LEVELS


class Context:
    """Injected handler parameter for streaming progress and log messages.

        @mcp.tool
        async def segment(volume: str, ctx: Context) -> dict:
            for i, step in enumerate(steps, 1):
                await ctx.report_progress(i, len(steps), step.name)
            await ctx.info("done")

    Declaring this parameter is what makes a tool stream: the ASGI transport
    answers such a call with an SSE stream instead of a single JSON object,
    provided the client's Accept header admits text/event-stream. Like
    Principal it is filled server-side and hidden from the input schema.

    Under WSGI — which has no portable way to detect a client hang-up, and so
    cannot honor the spec's cancellation rule — notifications are dropped and
    the call still returns its normal JSON result.

    Log messages go out only when the request asked for them: a 2026-07-28
    request names `io.modelcontextprotocol/logLevel` in its `_meta`, and
    messages below that level are dropped (`ctx.log_level` is None when it
    asked for none). A 2025-era request, which has no such field, gets them all.

    Notification payloads must be JSON-serializable; a bad one raises inside
    the handler (surfacing as an in-band isError) rather than tearing the
    stream down. A sync (`def`) handler cannot be interrupted by cancellation;
    poll `ctx.cancelled` from long loops to stop cooperatively.

    When the call runs as a task (a tool registered with `task=`, called by a
    client that declared the Tasks extension), the same handler works
    unchanged: `report_progress`'s message becomes the task's status message
    (the numbers are dropped), log messages are dropped (the extension does
    not carry them), `streaming` is False, and `cancelled` turns true on
    `tasks/cancel` or when the task's run time is up. `task_id` tells the two
    modes apart, and `set_status` sets the status message directly.
    """

    def __init__(self, emit=None, progress_token=None, stop=None, meta=None, log_level=None,
                 task_id=None, status=None):
        self._emit = emit
        self._token = progress_token
        self._stop = stop
        self._meta = dict(meta or {})
        self._level = log_level
        self._task_id = task_id
        self._status = status       # (message) -> None, thread-safe; set only for a task

    @property
    def log_level(self) -> str | None:
        """The least severe level the client wants log messages at, or None
        when it asked for none; check it before building a costly message."""
        return self._level

    @property
    def request_meta(self) -> dict:
        """The request's `_meta` as sent by the client (a copy)."""
        return dict(self._meta)

    @property
    def client_capabilities(self) -> dict:
        """`_meta["io.modelcontextprotocol/clientCapabilities"]`, e.g. to check for
        `extensions["io.modelcontextprotocol/ui"]` and degrade to a text-only result."""
        caps = self._meta.get("io.modelcontextprotocol/clientCapabilities")
        return dict(caps) if isinstance(caps, dict) else {}

    @property
    def client_info(self) -> dict:
        """`_meta["io.modelcontextprotocol/clientInfo"]` (name/version), when the
        client sent it; empty for a 2025-era client, whose identity travelled in
        an initialize this stateless server did not keep."""
        info = self._meta.get("io.modelcontextprotocol/clientInfo")
        return dict(info) if isinstance(info, dict) else {}

    @property
    def streaming(self) -> bool:
        """False when nothing is listening (WSGI, or a client sending no token)."""
        return self._emit is not None

    @property
    def cancelled(self) -> bool:
        """True once the client has gone away (for a task: once `tasks/cancel`
        arrived or its run time is up). Sync handlers should poll this."""
        return self._stop is not None and self._stop.is_set()

    @property
    def task_id(self) -> str | None:
        """The task's ID when this call runs as a task, else None."""
        return self._task_id

    def set_status(self, message: str) -> None:
        """Set the task's status message, which `tasks/get` shows the client.
        A no-op for an inline call. Plain `def` on purpose: a sync handler on
        a worker thread calls it as is. Writes to the task store are spaced at
        least a second apart; the latest message always lands."""
        if not isinstance(message, str):
            raise TypeError("set_status: message must be a str")
        if self._status is not None:
            self._status(message)

    async def report_progress(self, progress, total=None, message=None):
        if self._status is not None:
            # A task has no stream: progress travels as its status message,
            # which is all the extension can carry.
            if message is not None:
                self._status(str(message))
            return
        # No token means the client did not opt in; there is nothing to
        # correlate the notification to, so dropping it is the correct behavior.
        if self._emit is None or self._token is None:
            return
        params = {"progressToken": self._token, "progress": float(progress)}
        if total is not None:
            params["total"] = float(total)
        if message is not None:
            params["message"] = message
        await self._emit("notifications/progress", params)

    async def log(self, level, data, logger=None):
        # An unknown level is the handler's bug, so it raises whether or not
        # this client is listening.
        if level not in LOG_LEVELS:
            raise ValueError(f"unknown log level {level!r}; use one of {', '.join(LOG_LEVELS)}")
        if (self._emit is None or self._level is None
                or LOG_LEVELS.index(level) < LOG_LEVELS.index(self._level)):
            return
        params = {"level": level, "data": data}
        if logger:
            params["logger"] = logger
        await self._emit("notifications/message", params)

    async def debug(self, data, **k): await self.log("debug", data, **k)
    async def info(self, data, **k): await self.log("info", data, **k)
    async def warning(self, data, **k): await self.log("warning", data, **k)
    async def error(self, data, **k): await self.log("error", data, **k)


class Principal:
    """Marker annotation: this parameter receives the authenticated principal.

        @mcp.tool
        def whoami(who: Principal) -> dict:
            return {"sub": who["sub"] if who else None}

    Parameters annotated this way are filled server-side and are excluded from
    the input schema, so the model never sees them and cannot supply them.
    Detection works through Optional, Union, Annotated, and PEP 695 aliases,
    and through an otherwise-unresolvable signature (PEP 563 / 649) as long as
    `micromcp.Principal` itself is importable at runtime. An annotation that
    merely *reads* `Principal` but does not resolve to this class, or a
    subclass of it, is refused at registration rather than guessed at.
    """


_MARKERS = (Principal, Context)
