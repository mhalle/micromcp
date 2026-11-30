"""A small Django project serving an MCP server with `micromcp.django`, with
django-oauth-toolkit as its own OAuth authorization server: an MCP client
signs the user in through the site's login page once, and every request after
that carries a bearer token that resolves to that Django user.

Configured from the environment, as a deployment would be:
  DJANGO_SECRET_KEY    signs sessions and task IDs: the same in every process
  DJANGO_DB_PATH       the SQLite file shared by the web processes and db_worker
  SITE_BASE_URL        the site's public origin, as clients reach it
                       (https://mcp.example.com; the suite uses
                       http://127.0.0.1:<port>)
  SITE_JOBS_WAIT       optional: MICROMCP["JOBS"]["wait"], seconds (default 20)
  SITE_GATE_DIR        optional: where the progress tool looks for its gate
                       files (the suite's streaming check; see reports/mcp.py)

Everything marked LOOPBACK TEST below is switched on only when SITE_BASE_URL
is plain http on a loopback address, which only a test on one machine uses.
It must not be copied to a production site."""
import os
import pathlib
from urllib.parse import urlsplit

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
BASE_URL = os.environ["SITE_BASE_URL"].rstrip("/")
_base = urlsplit(BASE_URL)
DEBUG = False
ALLOWED_HOSTS = [_base.hostname]
CSRF_TRUSTED_ORIGINS = [BASE_URL]

# LOOPBACK TEST: plain http on this machine only. oauthlib refuses OAuth over
# plain http unless this is set; a production site serves https and never
# sets it.
LOOPBACK_TEST = _base.scheme == "http" and _base.hostname in ("127.0.0.1", "localhost", "::1")
if LOOPBACK_TEST:
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
# Cookies only over https (LOOPBACK TEST: plain http has no secure cookies).
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not LOOPBACK_TEST

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django_tasks_db",
    "oauth2_provider",
    "reports",
    "micromcp.django",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # After AuthenticationMiddleware: a request with a bearer token and no
    # session user becomes the token's user.
    "oauth2_provider.middleware.OAuth2TokenMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

AUTHENTICATION_BACKENDS = [
    "oauth2_provider.backends.OAuth2Backend",       # bearer tokens (the middleware's)
    "django.contrib.auth.backends.ModelBackend",    # the login page's passwords
]

ROOT_URLCONF = "mcpsite.urls"
WSGI_APPLICATION = "mcpsite.wsgi.application"
ASGI_APPLICATION = "mcpsite.asgi.application"
LOGIN_URL = "/accounts/login/"

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ["DJANGO_DB_PATH"],
        "OPTIONS": {
            # Several processes write one SQLite file (see tests/live/django_site).
            "init_command": "PRAGMA journal_mode=WAL;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        },
    }
}

# A queue that stores results, so the web processes can read a job's result
# back; `manage.py db_worker` runs the jobs.
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}

USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
STATIC_URL = "static/"

# ── the authorization server (django-oauth-toolkit) ─────────────────────────
OAUTH2_PROVIDER = {
    "SCOPES": {"mcp": "Use the MCP server's tools"},
    "DEFAULT_SCOPES": ["mcp"],
    "PKCE_REQUIRED": True,
    # A refresh token used twice revokes the whole family (RFC 9700 4.14.2).
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    # MCP clients register themselves: by dynamic registration (RFC 7591),
    # open to anyone, as MCP clients are not known in advance ...
    "DCR_ENABLED": True,
    "DCR_REGISTRATION_PERMISSION_CLASSES": ("oauth2_provider.dcr.AllowAllDCRPermission",),
    # ... or by a Client ID Metadata Document: the client_id is an https URL
    # the server fetches. The fetcher is django-oauth-toolkit's, narrowing a
    # document's grant types to the ones offered here (mcpsite/cimd.py says
    # why: without it Claude.ai's document is refused).
    "CIMD_ENABLED": True,
    "CIMD_METADATA_FETCHER": "mcpsite.cimd.OfferedGrantsFetcher",
    # RFC 9700 (OAuth security best current practice): enforce now what
    # django-oauth-toolkit 4.0 will enforce by default.
    "COMPLIANT_BCP_RFC9700_IMPLICIT_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PASSWORD_GRANT": True,
    "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
    "COMPLIANT_BCP_RFC9700_ACCESS_TOKEN_TRANSPORT": True,
    "COMPLIANT_BCP_RFC9700_AUTHZ_RESPONSE_ISS": True,
    "COMPLIANT_BCP_RFC9700_TOKEN_STORAGE": True,
    "OAUTH2_GRANT_TYPES_SUPPORTED": ["authorization_code", "refresh_token"],
    "OAUTH2_RESPONSE_TYPES_SUPPORTED": ["code"],
    "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": [
        "none", "client_secret_basic", "client_secret_post"],
}
if LOOPBACK_TEST:
    # LOOPBACK TEST: the CIMD fetcher refuses a document on a non-public
    # address (an SSRF guard); this one accepts the suite's document on
    # 127.0.0.1, over https with the suite's own certificate, and is otherwise
    # django-oauth-toolkit's. A production site keeps the default fetcher.
    OAUTH2_PROVIDER["CIMD_METADATA_FETCHER"] = "mcpsite.loopback.LoopbackMetadataFetcher"

# ── the MCP server (micromcp.django) ────────────────────────────────────────
MICROMCP = {
    "MCP": {"name": "reports", "version": "1.0.0"},
    "LOGIN_REQUIRED": True,
    "SERVER": {
        # RFC 9728: where clients find the authorization server for /mcp.
        "resource_metadata": {
            "resource": f"{BASE_URL}/mcp",
            "authorization_servers": [f"{BASE_URL}/o"],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        },
    },
}
if os.environ.get("SITE_JOBS_WAIT"):
    MICROMCP["JOBS"] = {"wait": float(os.environ["SITE_JOBS_WAIT"])}

GATE_DIR = os.environ.get("SITE_GATE_DIR")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    # oauth2_provider at INFO: it says there why it refused a client or a token.
    "loggers": {"micromcp": {"handlers": ["console"], "level": "INFO"},
                "oauth2_provider": {"handlers": ["console"], "level": "INFO"}},
}
