"""Protocol constants, error codes, and default tunables."""

from __future__ import annotations

import logging
import re

log = logging.getLogger("micromcp")

PROTOCOL = "2026-07-28"
META_VER = "io.modelcontextprotocol/protocolVersion"
META_CAPS = "io.modelcontextprotocol/clientCapabilities"
META_SERVER = "io.modelcontextprotocol/serverInfo"
META_SUB = "io.modelcontextprotocol/subscriptionId"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_LOG = "io.modelcontextprotocol/logLevel"
# RFC 5424 severities, least severe first; a request's logLevel admits its own
# level and everything after it.
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
# Handshake-era revisions served, per request and without sessions, when a
# server is built with legacy="stateless". Newest first: it is the answer to
# an initialize naming a version we do not know. 2025-03-26 is not listed:
# it mandated JSON-RPC batch arrays, which this server refuses.
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18")
WELL_KNOWN = "/.well-known/oauth-protected-resource"   # RFC 9728
# Server Cards (extension io.modelcontextprotocol/server-card): served at the
# MCP endpoint's URL plus this suffix, as this media type, citing this schema.
SERVER_CARD = "/server-card"
SERVER_CARD_MIME = "application/mcp-server-card+json"
SERVER_CARD_SCHEMA = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"

# Skills over MCP: the extension identifier, the MIME type of a directory
# resource, and the per-skill limits every conforming host accepts.
SKILLS_EXT = "io.modelcontextprotocol/skills"
DIRECTORY_MIME = "inode/directory"
SKILL_MAX_FILES = 512
SKILL_MAX_BYTES = 16 * 1024 * 1024

# Tasks (extension io.modelcontextprotocol/tasks, experimental): a tools/call
# answered with a handle the client polls. Declared by `task=` on a tool.
TASKS_EXT = "io.modelcontextprotocol/tasks"

# JSON-RPC / MCP error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602          # also an unknown tool, prompt, or resource (2026-07-28)
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020         # spec-allocated
MISSING_CAPABILITY = -32021      # spec-allocated; data.requiredCapabilities names what is missing
UNSUPPORTED_VERSION = -32022     # spec-allocated; must carry data.supported + data.requested
# Authorization errors are this server's own, so their codes sit outside the
# JSON-RPC reserved range (-32768..-32000), where the spec says to put codes it
# does not define: -32000..-32019 is a legacy band new servers should not use
# (and -32001 is the SDK's request timeout), and -32020..-32099 is the spec's.
# They mirror the HTTP status, so an error that has to travel in-band (a stream
# already open, a failed task) still says which of the two it was.
UNAUTHORIZED = 401               # authentication required, or the token is invalid
FORBIDDEN = 403                  # insufficient_scope

# Methods that exist only in the initialize-handshake era (2024-11-05 .. 2025-11-25).
# Refused precisely by default; answered per request under legacy="stateless".
HANDSHAKE_METHODS = frozenset({"initialize", "notifications/initialized", "ping"})
LIST_METHODS = frozenset({"tools/list", "resources/list", "resources/templates/list",
                          "prompts/list"})
ROUTING_HEADERS = ("mcp-protocol-version", "mcp-method", "mcp-name")
# Headers whose two copies would make this server and a proxy disagree about
# who is asking; rejected outright when they repeat (ASGI sees the raw pairs).
SINGLETON_HEADERS = ROUTING_HEADERS + ("origin", "host", "authorization",
                                       "content-type", "content-length")
CORS_HEADERS = "Content-Type, Accept, Authorization, MCP-Protocol-Version, Mcp-Method, Mcp-Name"

# Defaults for the per-server tunables (all overridable in the constructor).
MAX_BODY = 4 * 1024 * 1024   # request body cap
MAX_URI = 2048               # longest resource URI we will try to match
MAX_DEPTH = 64               # deepest JSON nesting validated or converted
OFFLOAD_BYTES = 64 * 1024    # bodies larger than this are parsed/validated off the loop
QUEUE_SIZE = 64              # SSE frames buffered ahead of the client before the handler blocks
STREAM_BUDGET = 64 * 1024 * 1024   # notification bytes one call may emit
KEEPALIVE = 15.0             # seconds of SSE silence before a comment frame is sent
CANCEL_GRACE = 2.0           # seconds a cancelled handler gets to unwind before we log it
WORKERS = 32                 # thread-pool size for sync handlers
TASK_TIMEOUT = 3600.0        # seconds a task may run before it is cancelled and failed
TASK_RESULT_TTL = 3600.0     # seconds a finished task is kept after it ends
TASK_POLL = 2.0              # seconds, sent to clients as pollIntervalMs
TASK_WORKERS = 8             # thread-pool size for sync task handlers
MAX_TASKS = 64               # tasks running at once; one more is refused with 503
ASK_TTL = 600.0              # seconds a requestState (the answers carried between rounds) is valid
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # the LLM-side tool-name grammar
