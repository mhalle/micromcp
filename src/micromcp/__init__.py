"""micromcp — a minimum-viable MCP server for the stateless 2026-07-28 revision.

Pure stdlib. No dependencies. No framework. Two transports over one core:
`Server` is a WSGI app (Django, Flask, gunicorn, waitress, wsgiref) and
`ASGIServer` is a native ASGI app (Starlette, FastAPI, Litestar, uvicorn).
Handlers may be sync or `async def` on either; sync handlers run on a
per-server thread pool so they never block the event loop.

Scope: tools, resources, prompts, SSE progress/logging on ASGI, the OAuth
challenge handoff (`Unauthorized`, `resource_metadata=`), opt-in per-request
serving of 2025-era clients (`legacy="stateless"`), and, experimentally, tools
answered as tasks (`task=`, the Tasks extension) in one process
or on a task runner such as Django Tasks, and asking the user a question
(`ctx.ask`: elicitation carried by Multi Round-Trip Requests, or by a task).
Out of scope (deliberately): subscriptions, being an OAuth authorization
server, pagination, sessions.

SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

# Protocol constants, error codes, and tunable defaults: importable from here
# (`from micromcp import PROTOCOL, MAX_BODY`), documented in the README's
# "Constants" section, and left out of `__all__`, which is the everyday API.
from ._constants import (  # noqa: F401
    ASK_TTL, CANCEL_GRACE, CORS_HEADERS, DIRECTORY_MIME, FORBIDDEN, HANDSHAKE_METHODS,
    HEADER_MISMATCH, INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, KEEPALIVE, LEGACY_VERSIONS,
    LIST_METHODS, LOG_LEVELS, MAX_BODY, MAX_DEPTH, MAX_TASKS, MAX_URI, META_CAPS, META_CLIENT,
    META_LOG, META_SERVER, META_SUB, META_VER, METHOD_NOT_FOUND, MISSING_CAPABILITY, OFFLOAD_BYTES,
    PARSE_ERROR, PROTOCOL, QUEUE_SIZE, ROUTING_HEADERS, SERVER_CARD, SERVER_CARD_MIME,
    SERVER_CARD_SCHEMA, SINGLETON_HEADERS, SKILLS_EXT, SKILL_MAX_BYTES, SKILL_MAX_FILES,
    STREAM_BUDGET, TASKS_EXT, TASK_POLL, TASK_RESULT_TTL, TASK_TIMEOUT, TASK_WORKERS, UNAUTHORIZED,
    UNSUPPORTED_VERSION, WELL_KNOWN, WORKERS, log,
)
from .asgi import ASGIServer
from .core import (  # noqa: F401
    MCP_APP_MIME, Result, _Core, _Fork, _Pool, _decode_hdr, _encode, audio_content,
    embedded_resource, image_content, resource_link, result, text_content,
)
from .docstrings import _parse_doc  # noqa: F401
from .errors import Error, Unauthorized
from .markers import Answer, CannotAsk, Context, Principal, question, url_question
# Importable, not everyday: sampling and roots requests the spec deprecates.
from .markers import input_request  # noqa: F401
from .registry import MCP, _coerce  # noqa: F401
from .schema import _check, _converts_by_check  # noqa: F401
from .skills import FrontmatterError, parse_frontmatter  # noqa: F401
from .tasks import (  # noqa: F401
    JOB_STATES, TASK_STATUSES, TASK_TERMINAL, JobState, MemoryTaskStore, QueueRunner,
    TaskRecord, TaskRunner, TaskStore, TaskTokens, _cli, new_secret,
)
# Imports no Django itself: that waits until a task is registered or read.
from .contrib.celery import CeleryTasks  # noqa: F401
from .contrib.django import DjangoTasks  # noqa: F401
from .wsgi import Server, _Loop  # noqa: F401

__version__ = "0.6.0"

__all__ = [
    "MCP", "Server", "ASGIServer", "Context", "Principal", "Error", "Unauthorized",
    "result", "Result", "text_content", "image_content", "audio_content", "resource_link",
    "embedded_resource", "MCP_APP_MIME", "Answer", "CannotAsk", "question", "url_question",
    "new_secret",
    "django_view", "django_async_view", "__version__",
]


def django_view(server):
    """See `micromcp.contrib.django.django_view`."""
    from .contrib.django import django_view as _v
    return _v(server)


def django_async_view(server):
    """See `micromcp.contrib.django.django_async_view`."""
    from .contrib.django import django_async_view as _v
    return _v(server)
