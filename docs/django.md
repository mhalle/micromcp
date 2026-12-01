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
  evaluated on a thread.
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
| `permission_required("app.codename", ...)` | a logged-in caller with every permission named (`user.ahas_perms`) |
| `db_guard(fn)` | what the sync guard `fn(who)` allows; it may query the database: it runs through `sync_to_async`, truth is taken on that thread, and an awaitable it returns is awaited (an `async def`, async generator, or generator function, or an object whose `__call__` is one, also inside a `functools.partial`, is refused with `TypeError`; a returned generator or async generator denies, logged). It relies on Django's request handling to close its connection: on a server driven outside a Django view (mounted raw) it runs on asgiref's one shared thread, whose connection is never closed, so write an `async def` guard there |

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

## Django Ninja operations as tools

If the project has a [Django Ninja](https://django-ninja.dev/) API, chosen
operations of it can be tools with no code per operation. Needs django-ninja
1.6 or later (tested with 1.6 to 1.8).

```python
# reports/mcp.py
from micromcp.django import mcp
from micromcp.django.ninja import expose
from .api import api

expose(mcp, api, tags=["reports"])
```

Every operation tagged `reports` is now a tool, named for the operation (its
`operation_id`, else the function's name), described by its docstring, and
taking the operation's parameters as arguments:

```python
@router.get("/reports/{int:report_id}", response=ReportOut, auth=django_auth)
def get_report(request, report_id: int, verbose: bool = False):
    """One of the caller's reports."""
    return get_object_or_404(Report, pk=report_id, owner=request.user)
```

is the tool `get_report(report_id, verbose=False)`. A call builds the
request an HTTP client would send to the operation's URL and hands it to
Django's request handling, as a server does: the project's middleware, the
URLconf, `ATOMIC_REQUESTS`, Ninja's dispatch, the operation's decorators
(`add_decorator` in either mode included), throttles and auth callbacks,
the API's exception handlers, and Django's conversion of exceptions into
responses (`PermissionDenied` is a 403, `BadRequest` a 400) all apply. So
the request goes through the middleware and the URLconf twice: once as the
MCP request, once as the operation's request. The API over HTTP is
unchanged.

One rule governs what a call may do: **a tool call never gives the caller
more than the same person gets over HTTP, and a tool only ever runs the one
operation it is named for.** Routing enforces the second half: the call is
refused before anything runs unless its URL resolves to this operation's own
Ninja view, and Ninja hands the call's request to this operation only
(below). Identity enforces the first: the request carries the caller as
`request.user` and no credential (no cookie of the MCP request, no
`Authorization` header), Ninja's session classes run on that `request.user`
exactly as over HTTP, and any other auth callback answers only with what
`auth=` says, only for this call's own request.

**A call acts as the same person, not with the same credential.** A caller
who reached the MCP endpoint with a narrow credential (an OAuth token with
only the `mcp` scope, a token your `AUTHENTICATE` accepts) gets, on every
exposed operation, what that user's browser session gets: `django_auth`
lets them in as it lets the logged-in user in. So exposing an operation
grants it to every MCP caller who is that user, however they authenticated
to the endpoint. Nothing per operation reads the token's scopes: which
operations you expose, and `guards=` (a guard sees the caller), are where a
narrower rule goes.

- **Choosing.** `tags=[...]` or `operations=[names]`; one is required, so
  nothing is exposed by accident. `exclude=[names]` drops some of what the
  tags chose, and `prefix="reports_"` goes before each tool name. A name in
  `operations=` or `exclude=` that the API does not have is a `ValueError`.
  `expose` checks every chosen operation before it registers any: when it
  raises, nothing was registered.
- **The caller.** `request.user` is the MCP caller (`AnonymousUser` when
  there is none): `AuthenticationMiddleware` gives that user without a
  session lookup, and `await request.auser()` gives it too. Reading it marks
  the session accessed, as Django's own reading does, so a response that
  depends on the caller gets `Vary: Cookie` from `SessionMiddleware`
  (see Caching). A middleware of the project may still set `request.user`
  to someone else, or to `AnonymousUser` (a suspended account, a missing
  second factor), as it may over HTTP, and what it sets is what the
  operation and its session classes see.
- **Ninja's session classes.** `django_auth`, `django_auth_is_staff` and
  `django_auth_superuser` (those exact classes) become the tool's guards:
  `login_required`; staff or superuser (as `django_auth_is_staff` lets in
  over HTTP); `superuser_required`. With several, a caller any of them lets
  in may call. A caller the guard refuses does not see the tool. In the
  call they run as over HTTP, on `request.user`: `request.auth` is
  `request.user`, and a user a middleware de-authenticated gets Ninja's
  `401`, as over HTTP. Their CSRF check for unsafe methods does not apply:
  Django's `_dont_enforce_csrf_checks` is set on the request at the moment
  Ninja hands it this operation, and not before, so no middleware's
  `process_view` and no other view ever sees it; the only check it skips
  is the one Ninja's session classes make inside this operation. That is
  sound because the MCP endpoint has its own `Origin` rule for the browser
  case CSRF protects against.
- **Other auth.** An operation with any other callback (an `HttpBearer`, an
  API key, your own class, a subclass of a session class) reads a
  credential a tool call does not carry. It is a `ValueError` from `expose`
  unless you pass `auth=`: a function from the user to the value your
  handlers read from `request.auth`. Its tool is `login_required` (and
  `guards=`). In the call those callbacks answer with that value, but only
  while `request.user` is still the caller: if a middleware of the project
  made it `AnonymousUser` (a suspended account, a missing second factor) or
  another user, they do not answer, and the call is Ninja's 401, as for a
  session class. So when the call runs, `request.user` is the caller and
  `request.auth` the `auth=` value; a false value refuses the call (Ninja's
  401, an error result). A list that mixes a session class with another
  callback is such an operation too (`login_required`): each callback acts
  by its kind, in the list's order, and the first that authenticates gives
  `request.auth`, as in Ninja. With `auth=[django_auth, ApiKey()]` the
  session class authenticates the caller first, so `request.auth` is the
  user; a caller a middleware de-authenticated or replaced is refused by
  both (401). `guards=` alone does not
  expose such an operation, and `auth=` does not change `request.auth` of
  an operation whose callbacks are all session classes. `auth=` may be an
  async function only when every operation it applies to is async. A
  callback that is not callable (`NinjaAPI(auth=[])`) is a `ValueError`.
  `guards=` are added to every tool exposed.
- **How the callbacks answer.** `expose(auth=)` puts each auth callback of
  an operation that is not a session class behind a stand-in that has all
  the callback's attributes (the OpenAPI document still names its security
  scheme). The stand-in answers with the `auth=` value only when it is
  called with the request a tool call of that same operation built (the
  value travels on that request object) and that request's `request.user`
  is still the caller; on that request it never runs the callback, which
  would find no credential. For any other request it runs the callback: over HTTP, a request the operation itself makes in process, a
  request a task it started makes after the call. The stand-in is equal to
  the callback and hashes as it does; a copy, a deep copy or a pickle of it
  is the callback alone. Session classes are never wrapped.
- **The request.** It is at the operation's URL under the API's mount
  point and the MCP request's script prefix, on the MCP request's host,
  scheme and client address (`Host`, `X-Forwarded-For`, `-Host`, `-Proto`
  and `-Port` are copied).
  It carries no cookie of the MCP request and no `Authorization` header;
  it carries one cookie of its own, `micromcp_ninja_call`, with a new
  random value for every call (see Caching). A middleware that requires
  its own header or credential on API paths refuses tool calls.
- **The session.** When the MCP request's session is the caller's (it
  logged in that user, or no one and the caller is anonymous), the
  operation gets a read-only copy of it: the same key, the same contents.
  So a restriction a middleware keeps in the session (a password that must
  be changed, a second factor still pending) refuses the call as it
  refuses the browser. What the operation writes to that copy is not kept;
  `save()`, `cycle_key()`, `flush()` and a `logout()` change the copy only,
  never the caller's session. When the caller has no session (a token) or
  the session is someone else's, the operation gets a new, empty one, as a
  client without the cookie does. Without `SessionMiddleware` there is no
  `request.session`, as over HTTP.
- **Arguments.** Path, query and form parameters keep their HTTP names (a
  `Query[Filters]` parameter becomes its fields); body parameters keep the
  function's names, so `def create(request, item: ItemIn)` takes
  `{"item": {...}}`. A path parameter of a router prefix that the operation
  does not declare (`add_router("/org/{int:org}", ...)`) is an argument too,
  so the URL is complete; the operation does not receive it, as over HTTP.
  Header and cookie parameters are not arguments: an optional one takes
  its default, except a header the request carries (above). A path
  argument is put in the URL by its converter's `to_url`, as `reverse()`
  does; the operation receives what URL resolution gives it. A value the
  route would not match (a `/` or nothing in a `str`, a sign on an
  `{int:...}`) is `404 Not Found`, and the operation does not run.
- **Routing: this operation only.** Before the request is dispatched, its
  path is resolved against the URLconf the MCP request was routed with. The
  call is `404 Not Found`, and nothing runs, unless the match is this
  operation's own Ninja view and that view would run this operation for
  the method: so a project route listed before the API, a mount parameter
  or a `{path:...}` argument that spells another route (`org="admin"` for
  an API at `path("<slug:org>/", api.urls)`), and a path an earlier Ninja
  route matches (`/files/me` before `/files/{name}`) are each a 404. Over
  HTTP the same URL reaches that other view, but that is not the
  operation the tool is named for. "Its own Ninja view" is the function
  Ninja made for the operation's path, or that function wrapped by
  Django's `csrf_exempt`; any other wrapper is refused, and an error is
  logged naming it, even one that calls through: a function's
  `__wrapped__` says what it claims to wrap, not what it runs. A project
  that wraps its API's URL patterns in a decorator of its own
  (`decorator_include`, a per-pattern decorator) cannot call those
  operations as tools.
  Then, during the dispatch, Ninja hands the call's request this operation
  and no other: `expose` gives the operation's PathView a hook, and a
  call's request carries a record of its call, so the PathView hands it
  this operation only when Ninja itself picks it for the request's method
  at that moment. The answer is the result only if that happened. If a
  middleware changed the method (an override middleware that turns a
  `GET` into a `DELETE`), the other operation of the path does not run;
  if a middleware routed the request to another view (`request.urlconf`
  per host), that view's answer is discarded. Either way the result is
  `404 Not Found`, and an error is logged on `micromcp.django`. A
  middleware that answers before the view (a refusal, a redirect, from
  `process_request` or `process_view`) answers as over HTTP, and that
  answer is the result. An API the URLconf does not include is `404 Not
  Found`.
- **Caching.** Each call's request has a cookie no other request has, and
  a response that depends on the caller has `Vary: Cookie` (above). So a
  cache that varies on Cookie (Django's site-wide cache middleware,
  `cache_page` with `vary_on_cookie`) never serves one call's answer to
  another caller or to a browser, and never serves a browser's answer to a
  call. A response without `Vary: Cookie` (an operation that never reads
  the user or the session) is shared as it is over HTTP among clients
  without cookies. Each such call adds an entry to the cache that only it
  can read, as a client sending random cookies does.
- **A mount with parameters.** For an API included as
  `path("t/<slug:tenant>/api/", api.urls)`, an operation that declares
  `tenant: str = Path(...)` takes it as an argument, and it builds the
  mount's part of the URL. An operation that does not take the mount's
  parameters answers every call with an error result saying so.
- **Results.** A JSON response is the result; an empty one is an empty
  result. An error response is an error result the model can read:
  `404 Not Found: {"detail": "..."}`, a `422` with Ninja's detail, a `429`
  from a throttle, a redirect with where it points (`302 Found to
  /accounts/login/?next=...` from `LoginRequiredMiddleware`). An error
  answered with an HTML page (Django's own 400, 403, 404 and 500 pages, or
  the `DEBUG` technical page) is only its status: `403 Forbidden`. An
  exception the operation raises is Django's to answer and to log
  (`django.request`, `django.security`), as over HTTP. An exception in the
  adapter's own work (building the request, the function given as `auth=`,
  reading the answer) is `500 Internal Server Error`, logged with its
  traceback on `micromcp.django`.
- **Output schemas.** None by default. `output_schemas=True` publishes an
  operation's single object-shaped success schema as the tool's
  `outputSchema`, but only where Ninja's encoding of a value is what the
  schema says (not for a custom serializer, an `Enum` that is not a `str`,
  `int` or `float`, a `timedelta`, `bytes` or a set) and the server can
  check every rule in it. Every success of that tool must then be an
  object of the schema: an operation that returns an `HttpResponse` of its
  own (text, an empty body, a list) has that answer turned into a schema
  error, which is why it is off by default.
- **Hints.** `GET` is marked read-only, `PUT` idempotent, `DELETE`
  destructive.

An operation that cannot be a tool (a file upload, a streamed response, a
required header, an auth callback that is not a session class without
`auth=`, a name that is not a tool name, the second of two operations
declared for one path and method, which Ninja never runs, an operation of
a route an earlier router of the API declares too, which Django never
routes to) raises `ValueError` from `expose`,
saying why; leave it out with `exclude=`. So does an API with its own
`parser=` or `renderer=`: calls are built for Ninja's default parser and
read as JSON. Call `expose` after the API has all its routers.

What differs from HTTP, and is not fixed:

- The operation's request is not the MCP request: none of its cookies, the
  caller's session only as a read-only copy, no `Authorization` header, no
  other header of the MCP request but those copied above. A `Set-Cookie`
  in the operation's response (a new session, a CSRF cookie) does not
  reach the MCP client; what the operation writes to the copy of the
  caller's session is dropped, and a new session it writes is saved by
  `SessionMiddleware` under a new key no one holds, and expires.
- A project that authenticates with `RemoteUserMiddleware` cannot call
  session-auth operations as tools: the operation's request carries no
  remote user, so that middleware de-authenticates it, and the tools answer
  401 (an operation without auth runs as `AnonymousUser`). The caller's own
  session is never touched.
- Django's `request_started` and `request_finished` signals are not sent
  for the operation's request: they belong to the MCP request, which sends
  them. (Sent for the inner request, `request_finished` would close
  database connections the MCP request is still using.)
- An operation with several methods (`api_operation(["GET", "POST"], ...)`)
  is called with the first.
- An explicit `null` for a query or form argument means "use the default",
  and `null` items of a list argument are dropped: a query string has no
  null.
- The tool's schema is stricter than Ninja's lax parsing: `"2.5"` is not a
  number and `"007"` not an integer, though Ninja parses both from a URL.
- A `Dict` query parameter cannot be called: a query string has no
  dictionary.
- Under `DEBUG`, Ninja answers an exception no handler of the API takes
  (`PermissionDenied` and `BadRequest` included) with a 500 and its
  traceback as text; that text is the error result, as it is the HTTP body.

The tool's name and description are the API's, written for programmers. For
a tool a model uses often, a hand-written one usually reads better: put the
logic in a function and call it from both the operation and an `@mcp.tool`.

## System checks

| ID | level | when |
|---|---|---|
| `micromcp.E001` | error | `MICROMCP` is not a dict, has an unknown key, a value of the wrong type (an `MCP` `name` or `version` not a str, a `SERVER` `timeout` not None or a finite number of seconds, ...), a refused `SERVER` key, or an `AUTHENTICATE` path that does not import |
| `micromcp.E002` | error | the server cannot be built from the settings and the registered tools; the message is the exception's |
| `micromcp.E003` | error | a tool is on `jobs`, `JOBS` has no `secret`, and `SECRET_KEY` is empty or not set, shorter than 32 bytes, neither a str nor bytes, or a str UTF-8 cannot encode |
| `micromcp.E004` | error | `LOGIN_REQUIRED` is true, `AUTHENTICATE` is not set, and `MIDDLEWARE` holds no `AuthenticationMiddleware` (or subclass) and nothing but Django's own middleware |
| `micromcp.W003` | warning | as E004, but `MIDDLEWARE` holds middleware of the project's or a third party's, which may set `request.user` itself, or an entry the check could not examine (not a str, or its import raised); it names them. Silence it if one does |
| `micromcp.W001` | warning, `--deploy` only | `LOGIN_REQUIRED` is false and a tool, resource, or prompt has no guard; it names up to five |
| `micromcp.W002` | warning | a tool on `jobs` uses a backend that cannot read results back, so it runs in the web process |
| `micromcp.E005` | error | one of these checks raised (a setting it reads has a value of an unexpected type); it names the check and the exception class, and no check raises out of `manage.py check` |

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
- `micromcp.django.ninja` reads Ninja's operations the way Ninja's own
  OpenAPI generator does, which Ninja does not document as an interface: a
  future Ninja release may need a micromcp release.
- Experimental: names and behavior may change.
