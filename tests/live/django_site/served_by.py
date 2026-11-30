"""Name the answering process in an `X-Served-By` header, so the suite can
show that any web worker reads any task. A real deployment does not need it."""
import os


def middleware(get_response):
    """The Django middleware (settings.MIDDLEWARE)."""
    def handle(request):
        response = get_response(request)
        response["X-Served-By"] = str(os.getpid())
        return response
    return handle


def asgi(inner):
    """The same, around an ASGI app (standalone.py)."""
    async def app(scope, receive, send):
        async def tagged(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-served-by", b"%d" % os.getpid())]}
            await send(message)
        await inner(scope, receive, tagged)
    return app
