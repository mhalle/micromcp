"""The web side: `uvicorn server:app --workers 2`. The web processes only
enqueue jobs and read their results back; the work runs in `celery worker`.

No `tasks=` store: every task tool here runs on the Celery runner, which
keeps nothing in the web process (the task ID is a signed token)."""
import os

from jobs import mcp

from micromcp import ASGIServer


def served_by(inner):
    """Name the answering process in an `X-Served-By` header. Only the suite
    needs this, to show that any web process can read any task."""
    async def app(scope, receive, send):
        async def tagged(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-served-by", b"%d" % os.getpid())]}
            await send(message)
        await inner(scope, receive, tagged)
    return app


# task_poll is the pollIntervalMs clients are told to use; short, for the suite.
app = served_by(ASGIServer(mcp, task_poll=0.2))
