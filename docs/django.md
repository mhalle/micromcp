# The Django app: `micromcp.django` (experimental)

`micromcp.django` serves a micromcp server from a Django project the way
Django does things: the caller is Django's user, handlers run with Django's
database hygiene, task tools go through Django's task queue, and system
checks report a configuration that cannot work.

It is built on `micromcp.contrib.django`, the low-level adapters (a view
around a server, and `DjangoTasks`). Those leave identity, threads, and the
queue as micromcp does them: the caller comes from the server's
`authenticate=`, a client that cannot poll gets a task tool run in the web
process, and nothing goes in `INSTALLED_APPS`. Use the adapters when you want
micromcp's own model inside Django; use the app when you want Django's.

Requires Django 5.2 or later. `jobs` (task tools) needs Django 6.0's
`django.tasks`. The app is in the wheel, not in the one-file bundle. The
design, with the reasons for each choice, is
[design/django.md](design/django.md).

## Quick start

```python
# settings.py
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "reports",
    "micromcp.django",
]
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
]
MICROMCP = {
    "MCP": {"name": "reports", "version": "1.2.0"},
    "LOGIN_REQUIRED": True,
}
```

```python
# urls.py
from django.urls import include, path

urlpatterns = [path("", include("micromcp.django.urls"))]    # serves /mcp
```

```python
# reports/mcp.py: imported at startup, as admin.py is
from django.contrib.auth import get_user_model

from micromcp import Principal
from micromcp.django import mcp, permission_required


@mcp.tool(guards=[permission_required("auth.view_user")])
def list_users(who: Principal) -> list[str]:
    """Usernames this caller may see."""
    users = get_user_model().objects.order_by("username")
    if not who.user.is_staff:
        users = users.filter(pk=who.user.pk)
    return [u.username for u in users]
```

`mcp` is the app's one `MCP`, built on first use from `MICROMCP["MCP"]`;
every installed app's `mcp.py` registers on it. It is a real `MCP`, so
everything in the README applies: resources, prompts, `Context`, skills,
`ctx.ask`.

## Settings

One dict, `settings.MICROMCP`. Every key is optional.

| key | default | meaning |
|---|---|---|
| `"MCP"` | `{}` | keyword arguments for `MCP(...)`; `name` defaults to the first component of `ROOT_URLCONF` |
| `"SERVER"` | `{}` | keyword arguments for the server: `allowed_origins`, `resource_metadata`, `server_card`, `legacy`, `max_body`, `secret`, `tasks`, ... The app sets `authenticate`, `thread_scope`, `path`, and `fallback` itself and refuses them here |
| `"JOBS"` | `{"wait": 20.0}` | keyword arguments for `jobs` (`wait`, `max_age`, `secret`, `salt`); given keys replace the defaults one by one |
| `"LOGIN_REQUIRED"` | `False` | answer a request with no authenticated user `401` |
| `"AUTHENTICATE"` | `None` | a callable, or a dotted path to one, `(request) -> user or None`, used instead of `request.user` |
| `"PATH"` | `"mcp"` | the endpoint's route, relative to the URL include |

A setting that is not a dict, an unknown key, a value of the wrong type, or
a refused `SERVER` key is system check `micromcp.E001`, and the same message
is the `ImproperlyConfigured` raised when the setting is first used (`mcp`,
`jobs`, `get_server()`, a request). Since each app's `mcp.py` uses `mcp` at
startup, a bad setting usually stops `django.setup()` with that message.

`mcp` and `jobs` are built once per process. The server and the view are
too, and are rebuilt when a test changes `MICROMCP` or `ROOT_URLCONF` with
`override_settings`; `PATH` is read when the URLconf is imported.

## Identity

**Who the caller is.** For each request the server asks the view for its
user where it would authenticate: after the Origin, Content-Type and envelope
checks, so a request refused for those costs no session read or token lookup,
and a notification none at all.

- With `AUTHENTICATE` set, the user it returns. A sync callable runs through
  `sync_to_async`, an async one is awaited. Raising micromcp's `Unauthorized`
  (or another micromcp `Error`) makes that the answer; any other exception
  is a logged `500`. It may return `request.user` itself: a lazy user is
  evaluated on a thread, through any lazy objects wrapping it (django-otp's
  middleware wraps it in another).
- Otherwise the user Django's middleware put on the request. When a
  middleware has already set `request.user` to a user (a token middleware
  such as django-oauth-toolkit's `OAuth2TokenMiddleware` does: it sets
  `request.user` and `request._cached_user`, not what `request.auser()`
  reads), that user; when it is `AuthenticationMiddleware`'s lazy object,
  its value if already loaded, else `await request.auser()`. A sync database
  query never runs on the event loop. Without `AuthenticationMiddleware` or
  another middleware setting `request.user` there is none.

A user counts when it is authenticated, active, and saved: a user with
`is_active` false is anonymous however it was resolved (a token issued before
the account was disabled, an `AUTHENTICATE` callable), as Django's
`ModelBackend` refuses it. This holds also in a project that uses
`AllowAllUsersModelBackend`. A user whose `pk` is `None` (an `AUTHENTICATE`
that builds `User(username=...)` without saving it) is anonymous too, with a
warning logged on `micromcp.django` (once per process): every such user
would share one `sub`, and so one another's tasks.
`get_user` in a queue worker does not recheck it (below). The app
never calls `django.contrib.auth.authenticate()`, so `user_login_failed` is
not sent for every anonymous request. Bearer tokens belong in
`AUTHENTICATE`. For an OAuth access token it must check the scope and that
the token was issued for this server (its RFC 8707 `resource`), as step 5
of [Logging in with OAuth](#logging-in-with-oauth-django-oauth-toolkit)
does; a token middleware such as django-oauth-toolkit's
`OAuth2TokenMiddleware` checks neither. A project's own tokens are looked
up directly:

```python
# reports/tokens.py
from django.contrib.auth import get_user_model

from micromcp import Unauthorized

TOKENS = {"s3cret-token-for-alice": "alice"}      # a real project looks tokens up


def from_token(request):
    header = request.headers.get("Authorization", "")
    if not header:
        return None                                # anonymous
    username = TOKENS.get(header.removeprefix("Bearer "))
    if username is None:
        raise Unauthorized.invalid()               # 401, error="invalid_token"
    return get_user_model().objects.get(username=username)

# settings.py: MICROMCP = {..., "AUTHENTICATE": "reports.tokens.from_token"}
```

**The principal.** Guards and `Principal` parameters receive, for a user,
a `dict` subclass holding `{"sub": str(user.pk)}` with the user as `.user`,
and `None` for an anonymous caller. Task binding reads `sub`, so a task is
bound to the user who started it. In a queued job the principal is a plain
dict without `.user` (see [Tasks](#tasks)).

**`LOGIN_REQUIRED`.** An anonymous caller is answered `401` with a
`WWW-Authenticate: Bearer` challenge, which names the RFC 9728 document when
`SERVER["resource_metadata"]` is set. The refusal comes where the server
would authenticate: a malformed request is still answered as malformed, and
a CORS preflight needs no user. The view is marked `login_not_required`, so
Django's `LoginRequiredMiddleware` lets it answer with that `401` instead of
redirecting an MCP client to a login page; whether a caller may call is
decided by `LOGIN_REQUIRED` and the guards.

**Guards**, for `guards=[...]` on tools, resources, and prompts:

| guard | allows |
|---|---|
| `login_required` | a logged-in caller |
| `staff_required` | a logged-in caller with `is_staff` |
| `superuser_required` | a logged-in caller with `is_superuser` |
| `permission_required("app.codename", ...)` | a logged-in caller with every permission named (`user.has_perms`, through `sync_to_async`, as Django's own `@permission_required` judges it on a sync view: an active superuser has every permission, and a sync-only backend that raises `PermissionDenied` refuses. On an async view Django's decorator asks `ahas_perms`, which skips that backend and consults one that refuses only in `ahas_perm`; this guard does neither) |
| `db_guard(fn)` | what the sync guard `fn(who)` allows; it may query the database: it runs through `sync_to_async`. `fn` returns a bool, or None for no (`.exists()`, not the QuerySet): any other result denies, logged. An `async def`, async generator, or generator function (also behind `functools.partial`) is refused with `TypeError` when the guard is made. It relies on Django's request handling to close its connection: on a server driven outside a Django view (mounted raw) it runs on asgiref's one shared thread, whose connection nothing closes. The async ORM runs on that thread too, so serve the server through the app's view |

A guard that denies hides the entry from the caller, as everywhere in
micromcp.

**`get_user(who)`** returns the user behind a principal: `who.user` in the
web process, a query by primary key in a queue worker, `None` for `None`.
`aget_user` is the async form. A user deleted since raises the model's
`DoesNotExist`. Neither checks `is_active`: the call was authorized when it
was made.

## Logging in with OAuth (django-oauth-toolkit)

An MCP client signs a user in with OAuth. With django-oauth-toolkit as the
project's own authorization server, the user signs in on the project's
Django login page, in a browser, once, when the client first connects; the
client then sends a bearer token with every request, and the app sees the
token's user as the caller, exactly as for a session. It needs
django-oauth-toolkit 3.4 or later (verified with 3.4.0 and 3.4.1).
`tests/test_django_oauth.py` runs the code of step 5, read from this page,
under both of Django's handlers. The live suite `tests/live/django_app.py`
runs the sign-in with the official `mcp` SDK as the client, under gunicorn
and under uvicorn; its project, `tests/live/django_app_site/`, predates
step 5 (see "The test site's differences" below).

**Not secure without step 5.** A login session alone gives an MCP client no
way to sign in, and django-oauth-toolkit's own token check (its
`OAuth2TokenMiddleware` and `OAuth2Backend`, or a bare `verify_request`)
does not meet the MCP authorization requirements: with it, any valid access
token of the authorization server is a caller, whatever its scope,
whichever client it was issued to, and whether or not it was issued for
this server. django-oauth-toolkit checks a token's RFC 8707 `resource` only
when the token has one, and then by URL prefix against the request's URL,
so a token issued with no resource, or for `https://<site>/`, passes. Step
5 is what refuses those tokens; without it, and without that middleware and
backend, no token is a caller at all.

A project adds, in this order:

**1. The app and its tables.** `pip install "django-oauth-toolkit>=3.4"`,
then:

```python
# settings.py
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django_tasks_db",          # the queue, for jobs (see Tasks)
    "oauth2_provider",
    "reports",
    "micromcp.django",
]
```

and `python manage.py migrate`. The middleware and the authentication
backends stay Django's own, with no token middleware and no token backend:

```python
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",    # the login page's passwords
]
```

Do not add django-oauth-toolkit's `OAuth2TokenMiddleware` or
`oauth2_provider.backends.OAuth2Backend`. That backend signs in whoever
sends a valid bearer token, of any scope, so Django's login form turns any
token into a session cookie, and the session keeps working after the token
expires or is revoked. Step 5 checks the token on the MCP endpoint instead.

**2. The authorization server's settings:**

```python
OAUTH2_PROVIDER = {
    "SCOPES": {"mcp": "Use the MCP server's tools"},
    "DEFAULT_SCOPES": ["mcp"],
    "PKCE_REQUIRED": True,
    "REFRESH_TOKEN_REUSE_PROTECTION": True,
    # MCP clients register themselves: dynamic registration, open to anyone ...
    "DCR_ENABLED": True,
    "DCR_REGISTRATION_PERMISSION_CLASSES": ("oauth2_provider.dcr.AllowAllDCRPermission",),
    # ... or a Client ID Metadata Document (an https URL as the client_id).
    "CIMD_ENABLED": True,
    # The project's copy of the test site's fetcher; see "Claude.ai" below.
    "CIMD_METADATA_FETCHER": "mcpsite.cimd.OfferedGrantsFetcher",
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
```

**3. The URLs:** the MCP endpoint, the authorization server under `o/` (its
issuer is then `https://<site>/o`), its RFC 8414 document at the root path
clients look at first, and Django's login views:

```python
# urls.py
from django.urls import include, path
from oauth2_provider.views import OAuthServerMetadataView

urlpatterns = [
    path("", include("micromcp.django.urls")),
    path("o/", include("oauth2_provider.urls")),
    path(".well-known/oauth-authorization-server/o", OAuthServerMetadataView.as_view()),
    path("accounts/", include("django.contrib.auth.urls")),
]
```

Django ships no template for its login view: add
`templates/registration/login.html` to one of the project's apps (the test
site's is `reports/templates/registration/login.html`, a plain form with
`{% csrf_token %}`, `{{ form.as_p }}`, and the `next` field). The consent
page is django-oauth-toolkit's own.

**4. The MCP server's settings:** a login is required, the 401 points
clients at the authorization server through the RFC 9728 document, and the
callable of step 5 decides who the caller is:

```python
BASE_URL = "https://mcp.example.com"          # the site's public origin

MICROMCP = {
    "MCP": {"name": "reports", "version": "1.0.0"},
    "LOGIN_REQUIRED": True,
    "SERVER": {
        "resource_metadata": {
            "resource": f"{BASE_URL}/mcp",
            "authorization_servers": [f"{BASE_URL}/o"],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        },
    },
    "AUTHENTICATE": "reports.auth.mcp_token_user",
}
```

**5. The token check.** The `AUTHENTICATE` callable validates the bearer
token itself. It accepts a token only when it carries the `mcp` scope and
was issued for this server and no other: its RFC 8707 `resource` list is
the `resource` of step 4 and nothing else. A request with no `Authorization`
header is left to the session:

```python
# reports/auth.py
from django.conf import settings
from oauth2_provider.oauth2_backends import get_oauthlib_core
from oauth2_provider.utils import parse_bearer_token

from micromcp import Unauthorized

SCOPE = "mcp"


def mcp_token_user(request):
    """A bearer token's user, only for a token with the mcp scope that was
    issued for this server; without an Authorization header, the session's
    user. Sync: the app runs it on a thread, where it may query."""
    if "Authorization" not in request.headers:
        return request.user                     # a browser session, or anonymous
    if not parse_bearer_token(request.headers["Authorization"]):
        raise Unauthorized.invalid()            # not one well-formed Bearer token
    try:
        valid, r = get_oauthlib_core().verify_request(request, scopes=[SCOPE])
    except ValueError:                          # a malformed query string
        raise Unauthorized.invalid() from None
    if valid:
        # A list of URIs (django-oauth-toolkit 3.4), empty when the client
        # asked for none. A token also issued for another server is one
        # that server holds, and could replay here.
        resource = settings.MICROMCP["SERVER"]["resource_metadata"]["resource"]
        if r.access_token.resource != [resource]:
            raise Unauthorized.invalid("The access token was not issued for this server")
        return r.user
    if (getattr(r, "oauth2_error", None) or {}).get("error") == "insufficient_scope":
        raise Unauthorized.insufficient_scope(SCOPE)    # 403, naming the scope
    raise Unauthorized.invalid()                # unknown, expired, revoked: 401
```

The answers:

- a token with the scope, issued for this server: its user is the caller;
- a token without the scope: `403` with
  `WWW-Authenticate: Bearer ..., scope="mcp", error="insufficient_scope"`,
  so the client can ask for it;
- a token issued for another server, for this server and another, for the
  site root, or with no resource; an unknown, expired or revoked token; an
  `Authorization` header that is not one well-formed Bearer token
  (`Basic ...`, `Bearer a b`, an empty one): `401` with
  `error="invalid_token"`;
- a header, valid or not, takes precedence over a session cookie on the same
  request: a bad token is never answered as the session's user.

A client that does not send the RFC 8707 `resource` parameter when it asks
for a token gets a token with no resource, and is refused. The MCP
authorization spec requires clients to send it, and the `mcp` SDK does;
this has not been checked against every client.

Not covered here: which scopes a client that asks for none receives
(`DEFAULT_SCOPES`) and who may register (open dynamic registration), redirect
URI rules for registration, token lifetimes, running behind a proxy that
terminates TLS (`SECURE_PROXY_SSL_HEADER`), and per-tool scopes (a holder of
an `mcp` token may call every tool its user may).

**What happens.** A client with no token is answered `401` with
`WWW-Authenticate: Bearer resource_metadata="https://<site>/.well-known/oauth-protected-resource/mcp"`.
The client reads that document, then the authorization server's metadata at
`/.well-known/oauth-authorization-server/o`, registers (with a Client ID
Metadata Document, by dynamic registration, or as a client created ahead
with `manage.py createapplication`), and sends the user's browser to
`/o/authorize/` with PKCE (S256), the resource, and the `mcp` scope. The
user sees the login page (unless the browser is already signed in to the
site), then the consent page, and the browser goes back to the client; the
client exchanges the code for a token and a refresh token. From then on:

- the user is the caller: `Principal` parameters, guards (a
  `permission_required` tool is listed only for a user with the permission),
  and jobs in `db_worker` (`{"sub": "<pk>"}`, `get_user` finds the user) all
  see that user, and two users' calls never see each other's identity or
  tasks;
- further calls send nobody to the browser; when the access token expires,
  the client refreshes it without the user, and the replaced token is
  refused (`401`); a refresh token used a second time is refused and revokes
  the token issued from it;
- a revoked or garbage token is `401` with the same challenge, also when the
  request carries a session cookie; the `mcp` SDK then signs the user in
  again (it does not try its refresh token after a `401`).

A browser signed in to the site also counts as the user for a request
without an `Origin` header; the same session cookie on a cross-origin
request is refused with `403` (see Deployment, CSRF and origins).

**The test site's differences.** `tests/live/django_app_site/mcpsite/settings.py`
predates step 5: it installs `OAuth2TokenMiddleware` and `OAuth2Backend`
(step 1 says why a project should not) and sets no `AUTHENTICATE`, so it
accepts any valid token of its own authorization server. Otherwise it is
these settings, read from the environment (`DJANGO_SECRET_KEY`,
`DJANGO_DB_PATH`, and `SITE_BASE_URL` for `BASE_URL`), plus a few lines
marked LOOPBACK TEST that apply only when `SITE_BASE_URL` is plain http on a
loopback address. None of them belongs in a production site, which serves
https:

- `OAUTHLIB_INSECURE_TRANSPORT=1`: without it oauthlib does not take a
  plain-http URL as secure transport, and refuses the request;
- `SESSION_COOKIE_SECURE` and `CSRF_COOKIE_SECURE` false (true in
  production): a browser sends no secure cookie over http;
- `OAUTH2_PROVIDER["CIMD_METADATA_FETCHER"]` set to a fetcher that accepts a
  document on 127.0.0.1 with the run's own certificate.
  django-oauth-toolkit's default fetcher refuses a document over http
  ("client_id URL must use the https scheme") and one on a non-public
  address ("client_id host resolves to a non-public address (127.0.0.1)"),
  and the `mcp` SDK refuses a `client_metadata_url` that is not https. A
  production site keeps a fetcher that fetches as the default one does, for
  clients whose documents are at public https URLs.

**Claude.ai.** django-oauth-toolkit 3.4 refuses a client document that
lists more than one grant type besides `refresh_token`. Claude.ai's document
(`https://claude.ai/oauth/mcp-oauth-client-metadata`) lists three, and its
sign-in then stops, after the login page, with "Invalid client_id parameter
value". The test site's `CIMD_METADATA_FETCHER`
(`tests/live/django_app_site/mcpsite/cimd.py`, about ten lines) is the
default fetcher with the document's `grant_types` narrowed to the grants the
server offers, so such a client is registered for the authorization code
grant alone. Fetching is unchanged: https only, public addresses only.
django-oauth-toolkit has fixed this itself (issue 1855, merged 2026-10-02),
but no release has the fix yet (3.4.1 is the newest as of 2026-11-30): copy
the fetcher until one does. Dynamic registration has the same one-grant
rule, there still unfixed, for a client that registers with a longer list.
The live suite's own client document lists a third grant type for this
reason, and the suite also passes on django-oauth-toolkit's main branch. The
`oauth2_provider` logger at `INFO` says why a client was refused.

Beyond the suite, a Claude.ai connector was checked once by hand, on
2026-11-30, against the test site deployed with
`examples/django_app_modal.py`: sign-in through the site's login and consent
pages, tools as the signed-in user, and task tools completing in the queue
worker. That site had no step 5; Claude.ai has not been checked against it
(whether it sends `resource` decides whether it can connect).

`manage.py check --deploy` on the test site reports no `micromcp` message.
Among its warnings (the others are Django's https settings, which the
loopback test turns off) is `oauth2_provider.W008`: `http` redirect URIs are
allowed. A native client signs in through a loopback redirect
(`http://127.0.0.1:<port>/...`, as the suite's `mcp` SDK client does), so
keep `http` in django-oauth-toolkit's `ALLOWED_REDIRECT_URI_SCHEMES` (it is
in the default) if such clients should connect.

### Other ways to identify the caller (not covered by the live suite)

- **An external identity provider.** When the tokens come from another
  authorization server (Auth0, Keycloak, Entra ID, ...), validate them with
  `micromcp.contrib.oauth` in an `AUTHENTICATE` callable that maps the
  token's subject to a Django user, and point `resource_metadata` at that
  server. See the README's "Auth".
- **A personal token.** A token the project issues and stores itself, looked
  up in an `AUTHENTICATE` callable, as in the `from_token` example under
  [Identity](#identity).

## Where handlers run

- **Async handlers** run in the view's own task: use Django's async ORM
  (`aget`, `acount`, `async for`) as in any async view.
- **Sync handlers** run on the server's worker threads, with
  `django.db.close_old_connections()` before and after each call, as Django
  does around a request. A connection past `CONN_MAX_AGE`, or broken, is
  never used for a call.
- **Guards** run on the event loop, for every listing and call. A sync guard
  must not touch the database: Django raises `SynchronousOnlyOperation`, and
  the guard denies (the entry disappears, with a logged error). Wrap a sync
  guard that queries in `db_guard`, which runs it as Django runs sync code
  for an async view, or write it as `async def` with the async ORM:

  ```python
  async def editors_only(who) -> bool:
      return who is not None and await who.user.groups.filter(name="editors").aexists()

  @mcp.tool(guards=[editors_only])
  def publish(article_id: int) -> str: ...

  @mcp.tool(guards=[db_guard(lambda who: who is not None
                             and who.user.groups.filter(name="editors").exists())])
  def retract(article_id: int) -> str: ...
  ```

  The app's `login_required`, `staff_required` and `superuser_required` read
  attributes only; `permission_required` is async.
- **Transactions.** The endpoint is not atomic, whatever `ATOMIC_REQUESTS`
  says for any database: Django cannot wrap an async view in a transaction,
  and handlers run on other threads anyway. A handler that needs one opens
  it itself with `transaction.atomic()` (sync handlers) or by calling a sync
  function that does, through `sync_to_async` (async handlers).

Thread-local request state, such as the active language and time zone, is
not copied to a worker thread: a handler that needs it activates it.

## Tasks

`jobs` is a `DjangoTasks` (see the README's "Django Tasks"): put
`@jobs.tool(mcp)` above Django's `@task`.

```python
# reports/mcp.py
from django.tasks import task

from micromcp import Principal
from micromcp.django import get_user, jobs, login_required, mcp


@jobs.tool(mcp, guards=[login_required])
@task
def build_report(account: int, who: Principal) -> dict:
    """Build a report; runs in a queue worker."""
    user = get_user(who)                 # a query by primary key in the worker
    return {"account": account, "for": user.username}
```

What happens to a call depends on the client:

| client | what happens |
|---|---|
| declares the Tasks extension | the job is enqueued; the client gets a task handle and polls |
| does not, or is a 2025-era client | the job is enqueued and the web process waits up to `JOBS["wait"]` seconds for its result, then answers as an inline call would |
| either, `JOBS["wait"]` is `None` | a client that cannot poll gets the function run in the web process |

A waiting call that runs out of time is answered with an `isError` result
saying the job is still running; the job is not stopped. A backend that
cannot read results back (Django's default `ImmediateBackend`) runs every
call inline, in the web process; check `W002` names such tools. Use a
backend that stores results, such as django-tasks-db's `DatabaseBackend`,
with a worker (`manage.py db_worker`).

**The caller in a job.** A job's `Principal` parameter is `{"sub": "42"}`
in the worker, and the full principal with `.user` when the job runs inline.
`get_user(who)` gives the user in both. The app hands the queue the plain
dict, whatever the backend does with mappings.

`SERVER["tasks"]` (an in-process `TaskStore`, for tools with `task=True`
that are not on `jobs`) is passed to the server as given. Such tasks run on
the request's event loop, so they need Django's ASGI handler: under the WSGI
handler that loop ends with the request.

## Widgets (MCP Apps)

An [MCP Apps](apps.md) widget can be served by the project's own views and
templates. `widget_routes` registers the app-only tool that widgets send
their requests to, on the app's `mcp`:

```python
# reports/mcp.py
from pathlib import Path

from micromcp.apps import Widget
from micromcp.django import login_required, mcp, widget_routes

HTMX = Path(__file__).parent / "static" / "htmx.min.js"      # inlined into the page
ROUTE = widget_routes(["/app/"])        # registers "django_http": once, then reuse the name

orders = Widget("orders", scripts=[HTMX], route=ROUTE,
                body='<div id="app" hx-get="/app/orders/" hx-trigger="mcp:ready" '
                     'hx-target="#app"></div>')


@orders.tool(mcp, guards=[login_required], read_only=True)
def show_orders() -> str:
    """Open the orders widget."""
    return "Showing your orders."
```

**The caller is `request.user`.** A view under the prefixes sees the MCP
caller as `request.user`, and `await request.auser()` returns it too, so
`@login_required`, `@permission_required`, `LoginRequiredMiddleware`, and
`{{ user }}` in a template work as they do for a browser. The caller is the
one [Identity](#identity) describes, the same as for a tool call.

- **Guarded by default.** The route tool takes `login_required` as its guard,
  so an anonymous MCP client reaches no view. `widget_routes(..., guards=())`
  opens it, and `micromcp.W001` then names it.
- **GET only by default.** Any other method is answered `405` before Django
  sees it, also when a redirect would keep it (`307`, `308`);
  `widget_routes(["/app/"], methods=("GET", "POST"))` serves a form's `POST`
  too. (Of POST, PUT, PATCH and DELETE, name only the ones the views need.)
- **No streamed responses.** A `StreamingHttpResponse` (SSE, a Datastar
  stream) may never end, and would hold a worker thread while it ran: it is
  answered `502` and not read.
- **Django's redirect to sign in** (to `LOGIN_URL`, with `next=`, as
  `login_required`, `permission_required` and `LoginRequiredMiddleware`
  write it) is answered instead of followed, since a widget can't use a login
  page: `401` for an anonymous caller, `403` for a signed-in one of whom the
  page wants more (a permission; with django-otp's `otp_required`, a second
  factor, which a caller signed in by a token never has). Only that redirect
  counts, on this host (or on `LOGIN_URL`'s host, when it names one). A
  decorator with its own `login_url=` or `redirect_field_name=` is not
  recognized: its redirect is followed like any other. The rule cannot tell
  a refusal from a view that did its work and then called
  `redirect_to_login`: that too is answered `401`/`403`.
- **No session.** The request carries no cookies, so each widget request has
  a new, empty session: `django.contrib.messages` and multi-step forms keep
  nothing between requests. Keep state in the database, or in the page. A
  view that writes to that session saves a row no one will read again;
  `clearsessions` removes it once it expires.
- **No CSRF check.** The inner request has no cookies and no token, so
  Django's CSRF middleware is told to skip it. What stands in for it is the
  outer `/mcp` request's: when the MCP caller is a browser session (a
  cookie), the server's Origin rule (see Deployment, CSRF and origins) is
  what keeps another site from posting to `/mcp` as that user, and an origin
  added to `SERVER["allowed_origins"]` can then drive these views too.
- **Host.** The views see `Host: localhost` unless `host=` names another; it
  must pass `ALLOWED_HOSTS`.
- **`RemoteUserMiddleware`** logs the caller out again on the inner request,
  which carries no `REMOTE_USER` header: its sync views see an anonymous
  user, and a `login_required` view is answered `403`. On Django 5.2
  `logout()` does not reset `request.auser()`, so an async view still sees
  the caller there. Don't serve widget routes under it.
- **A user is read once per call.** A redirect chain reuses it, permission
  cache included: a view that revokes a permission and redirects is followed
  as the user was when the call began.
- **Call `widget_routes` once per name.** It registers a tool; a second call
  with the same name raises `ValueError`. Several widgets share one route.

**What the route lets a caller do.** The route tool acts as the caller
against every view under the prefixes, with the methods it serves, and with
CSRF off. It is app-only, but that is a label for hosts: Claude keeps such a
tool from the model, while a client that does not support MCP Apps may list
it and call it. A model there, steered by text it read (prompt injection),
could send any of those methods to those views as the user. That is why only
GET is served unless you name more, and why a view under the prefixes must
not change data on a GET. Serve only views that are safe for that, under a
prefix of their own, and keep the rest outside it.

Each request runs through Django's whole handler, middleware included, in the
web process. `micromcp.apps.django.django_routes` is the same tool on any
`MCP` and with no default guard. The caller is `request.user` whenever the
principal is this app's (on the app's `mcp`, or a server built with
`make_view`); with a principal of any other kind it is only
`request.mcp_principal`, and `request.user` is anonymous.

## System checks

| ID | level | when |
|---|---|---|
| `micromcp.E001` | error | `MICROMCP` is not a dict, has an unknown key, a value of the wrong type (an `MCP` `name` or `version` not a str, a `SERVER` `timeout` not None or a finite number of seconds, ...), a refused `SERVER` key, or an `AUTHENTICATE` path that does not import |
| `micromcp.E002` | error | the server cannot be built from the settings and the registered tools; the message is the exception's |
| `micromcp.E003` | error | a tool is on `jobs`, `JOBS` has no `secret`, and `SECRET_KEY` cannot sign the task IDs: empty or not set, shorter than 32 bytes, neither a str nor bytes, or a str UTF-8 cannot encode |
| `micromcp.E004` | error | `LOGIN_REQUIRED` is true, `AUTHENTICATE` is not set, and `MIDDLEWARE` holds no `AuthenticationMiddleware` (or subclass) and nothing but Django's own middleware |
| `micromcp.W003` | warning | as E004, but `MIDDLEWARE` holds middleware of the project's or a third party's, which may set `request.user` itself, or an entry the check could not examine (not a str, or its import raised); it names them. Silence it if one does |
| `micromcp.W001` | warning, `--deploy` only | `LOGIN_REQUIRED` is false and a tool, resource, or prompt has no guard; it names up to five |
| `micromcp.W002` | warning | a tool on `jobs` uses a backend that cannot read results back, so it runs in the web process |
| `micromcp.E005` | error | one of these checks raised (a setting it reads has a value of an unexpected type); it names the check and the exception class. A `SystemExit` raised while a check imports a module (a middleware, or `AUTHENTICATE`'s) escapes, as it does from Django's own import |

`E002` builds the server through `get_server()`, so `manage.py check` and the
first request fail the same way.

## Deployment

- **Error text.** The message of an exception a handler raises reaches the
  client as the error result's text, with `DEBUG` off too. A database error
  can carry SQL or row values: in handlers that use the ORM, catch the
  exceptions you expect and raise or return a message of your own.
- **The server behind a view.** It answers through that view. Driven any
  other way (mounted as an ASGI app, or `server.handle` called directly) it has
  no Django request to read a user from, so every caller is anonymous, and a
  server whose view requires login answers `401`. That holds also when the
  other way is a handler of another view, calling this server in process:
  the request that view is answering, its rules, and its user are not lent
  to this server. (The same server called again from its own handler is the
  same request's caller until the view returns. Under ASGI a streamed
  call's view returns before its body is sent, so a streamed handler that
  calls the server in process after that point is anonymous, as is work the
  request leaves running after it (an in-process task, a coroutine or a
  thread it started).)
- **WSGI or ASGI.** One view serves both. Under WSGI (gunicorn, uWSGI)
  Django runs the async view on a loop that lasts one request, and a
  `Context` tool's progress arrives in one buffered response at the end.
  Under ASGI (uvicorn, daphne, `get_asgi_application()`) it streams as
  server-sent events.
  Under WSGI the server's `timeout` (`SERVER["timeout"]`, 300 s by default)
  ends a call that is still waiting in asyncio when it runs out: the call is
  cancelled, an error is logged, and the answer is a `500` with JSON-RPC
  `-32603` (a buffered stream is closed). An async handler that is inside
  Django's async ORM or anything else run through `sync_to_async` then, or
  that ignores cancellation, is answered only when that code returns. A sync
  handler is answered at the timeout, but its worker thread stays busy until
  the handler returns: enough such calls fill the server's `workers` pool,
  and other calls get `503`. The web server's own timeout (gunicorn's)
  remains the real bound. Under ASGI micromcp sets no bound on a call at
  all.
- **Request timeouts.** A client that cannot poll holds its request open for
  up to `JOBS["wait"]` seconds. Keep it below the web server's own timeout
  (gunicorn kills a sync worker after 30 s by default; the app's default
  wait is 20 s) and below any proxy's read timeout. Under WSGI keep it below
  `SERVER["timeout"]` as well: a wait that outlasts the timeout is answered
  `500`, not with the "still running" result.
- **One `SECRET_KEY` everywhere.** Task IDs are signed with it (or with
  `JOBS["secret"]`), so every web process must have the same one.
- **CSRF and origins.** The view is CSRF-exempt: MCP clients are not
  browsers posting forms. A logged-in browser is protected instead by the
  server's Origin rule: a request carrying an `Origin` not in
  `SERVER["allowed_origins"]` is refused with `403`, and none is allowed by
  default. Add an origin only for a browser client you trust.
- **Bodies.** Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` (2.5 MB by default)
  applies before the server's `max_body` (4 MB); a larger body is answered
  `413`, before the Origin and Content-Type checks. Django reads the request
  body before the view runs (under ASGI it spools it to memory or disk), so
  the body limit that protects the server is the web server's or proxy's.
- **Behind a prefix.** The include routes the RFC 9728 document at
  `/.well-known/oauth-protected-resource/...` relative to itself, which is
  right only when the include is at the root. Under a prefix, also route
  `micromcp.django.view` at that path in the root URLconf.

## Tools beside an existing API (Django Ninja)

A project that already has an HTTP API does not expose its endpoints as
tools. It writes each tool beside the endpoint, and both call one function.
With Django Ninja the endpoint's schema classes are pydantic models, so the
tool takes and returns the same classes: the validation is written once.

```python
# shop/services.py: what the endpoint and the tool both do
from .models import Order


def place_order(user, item, quantity):
    return Order.objects.create(owner=user, item=item, quantity=quantity)


def orders_for(user, item=None, limit=20):
    rows = Order.objects.filter(owner=user).order_by("pk")
    if item:
        rows = rows.filter(item=item)
    return list(rows[:limit])
```

```python
# shop/api.py: the HTTP API, as it was
from typing import Optional

from ninja import Field, ModelSchema, NinjaAPI, Query, Schema
from ninja.security import django_auth

from . import services
from .models import Order

api = NinjaAPI(auth=django_auth)


class OrderIn(Schema):
    item: str = Field(max_length=50)
    quantity: int = Field(1, ge=1, le=100)


class OrderFilter(Schema):
    item: Optional[str] = None
    limit: int = Field(20, ge=1, le=100)


class OrderOut(ModelSchema):
    class Meta:
        model = Order
        fields = ["id", "item", "quantity"]


@api.post("/orders", response=OrderOut)
def create_order(request, data: OrderIn):
    return services.place_order(request.user, data.item, data.quantity)


@api.get("/orders", response=list[OrderOut])
def list_orders(request, filters: Query[OrderFilter]):
    return services.orders_for(request.user, filters.item, filters.limit)
```

```python
# shop/mcp.py: the tools
from micromcp import Principal
from micromcp.django import login_required, mcp

from . import services
from .api import OrderFilter, OrderIn, OrderOut


@mcp.tool(guards=[login_required], output_schema=OrderOut.model_json_schema())
def create_order(who: Principal, data: OrderIn) -> OrderOut:
    """Place an order for the caller."""
    order = services.place_order(who.user, data.item, data.quantity)
    return OrderOut.from_orm(order)


@mcp.tool(guards=[login_required], read_only=True)
def list_orders(who: Principal, filters: OrderFilter = OrderFilter()) -> list[OrderOut]:
    """The caller's orders."""
    orders = services.orders_for(who.user, filters.item, filters.limit)
    return [OrderOut.from_orm(o) for o in orders]
```

**What the two share.** The schema classes and the function. A `Schema` or
`ModelSchema` parameter becomes that part of the tool's `inputSchema`, with
its constraints (`max_length`, `ge`, `le`), and an argument that breaks one
is refused before the handler runs, as Ninja answers `422`. A schema
instance a tool returns is sent as its JSON form. An
`outputSchema` is not derived from a pydantic return type: pass
`output_schema=` where clients should have one.

**What they do not share: the access rule.** Nothing of the API applies to
a tool call: not its `auth=`, not a decorator on the operation or around
the API's URLs, not its throttles, and not a rule a middleware applies to
the API's paths. A tool is reached through the MCP endpoint, by the caller
the [Identity](#identity) section describes, and is allowed by its
`guards=` and by `LOGIN_REQUIRED`. Write each tool's rule beside it:

| The operation has | The tool takes |
|---|---|
| `auth=django_auth` | `guards=[login_required]` |
| `auth=django_auth_is_staff` | `guards=[staff_required]` |
| `auth=django_auth_superuser` | `guards=[superuser_required]` |
| a `permission_required("shop.add_order")` decorator | `guards=[permission_required("shop.add_order")]` |
| a bearer token or API key of the API's own | no equivalent: the caller is the MCP caller, so say who may call with a guard |
| a check inside the function | the same check, in the shared function |

A rule that both must enforce belongs in the shared function, where
neither can skip it: `orders_for` above only ever reads the user's own
rows.

**Differences to expect.** A tool's arguments are one JSON object, so a
body schema is a named argument (`{"data": {"item": "tea"}}`), and query
parameters are either plain parameters of the tool or one schema, as
`filters` is here. JSON types are not coerced as a query string's are: the
string `"5"` is not an integer. Sync handlers run on worker threads (see
[Where handlers run](#where-handlers-run)), so the function may use the ORM
as it does under Ninja; `ATOMIC_REQUESTS` does not apply, and a function
that needs a transaction opens it.

**Why there is no adapter that registers the operations themselves.** An
operation's protection lives in the HTTP path around it: the middleware,
the URLconf, Ninja's auth callbacks. An adapter must either skip those,
which gives a tool caller more than the same person gets over HTTP unless
every project knows what was skipped, or imitate an HTTP client closely
enough that every one of them behaves, which did not survive review here
(see [design/django.md](design/django.md), section 13). The same holds for
Django REST framework views and for plain Django views: share the
function, not the view.

`tests/test_django_ninja_tools.py` runs the three files above as printed.

## Limits

- One MCP server per project. For another, build a view with
  `make_view(other_mcp, login_required=..., authenticate=..., **server_options)`
  and route it yourself; it has the same identity rules and thread scope.
- No models, migrations, admin, token storage, or OAuth authorization server
  of its own (django-oauth-toolkit can be one; see above).
- A queued job cannot be cancelled (Django Tasks cannot), and is not stopped
  when a waiting client gives up.
- Django views served to a widget through `micromcp.apps.django.django_routes`
  receive the caller as `request.mcp_principal` (here the principal above,
  so `request.mcp_principal.user` is the Django user), not as
  `request.user`. A view behind `@login_required` or a permission check
  therefore treats every such call as anonymous and refuses it. For a model
  to query or change data, write a tool instead of exposing a view.
- Experimental: names and behavior may change.
