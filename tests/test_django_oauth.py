"""docs/django.md, "Logging in with OAuth (django-oauth-toolkit)": the recipe
as printed, against a real django-oauth-toolkit in this process.

The code is read out of the page, not copied: the `reports/auth.py` block
(step 5) is written to a temporary app as is, the `urls.py` block (step 3)
becomes the URLconf, and the settings blocks (`INSTALLED_APPS`, `MIDDLEWARE`
and `AUTHENTICATION_BACKENDS`, `OAUTH2_PROVIDER`, `MICROMCP`) are executed
and used. What the test adds is what a deployment adds: a secret key, a
database (SQLite in a temporary directory), the host, templates, and an
`mcp.py` with one tool that answers with the caller's username. Requests
are https with `Host: mcp.example.com`, the page's `BASE_URL`, since
django-oauth-toolkit compares a token's resource with the request's URL.

Tokens come from django-oauth-toolkit's own flow (dynamic registration,
`/o/authorize/` with PKCE S256 and the consent form, `/o/token/`) where it
matters how django-oauth-toolkit records the resource a client asked for,
and as database rows for the other cases. Every check runs under both of
Django's handlers: `django.test.Client` (WSGI) and `django.test.AsyncClient`
(ASGI).

The checks exist because the recipe was wrong (review round 5, 2026-12-01):
it accepted tokens issued with no resource or for the site root, fell back
to the session for a malformed header, answered 500 for a malformed query
string, and its settings let Django's login form turn any token into a
session. Each check names the defect it guards.

Skips (exit 0, with the reason): Django missing or older than 5.2; micromcp
being the one-file bundle (no `micromcp.django`); django-oauth-toolkit
missing or older than 3.4 (`pip install -e . --group test` installs it).
"""
import asyncio
import datetime
import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import sys
import tempfile
import time
import traceback
from base64 import urlsafe_b64encode
from urllib.parse import parse_qs, urlencode, urlsplit

try:
    import django
except ImportError:
    print("  SKIP  django is not installed")
    sys.exit(0)
if django.VERSION < (5, 2):
    print(f"  SKIP  micromcp.django needs Django 5.2+; found {django.get_version()}")
    sys.exit(0)

import micromcp

if not hasattr(micromcp, "__path__"):
    # The single-file bundle carries only the core: micromcp.django is not in it.
    print("  SKIP  micromcp.django is not part of the single-file bundle")
    sys.exit(0)
if importlib.util.find_spec("oauth2_provider") is None:
    print("  SKIP  django-oauth-toolkit is not installed: the OAuth recipe in "
          "docs/django.md is not checked (pip install 'django-oauth-toolkit>=3.4')")
    sys.exit(0)
DOT_VERSION = importlib.metadata.version("django-oauth-toolkit")
if tuple(int(p) for p in re.findall(r"\d+", DOT_VERSION)[:2]) < (3, 4):
    print(f"  SKIP  the recipe needs django-oauth-toolkit 3.4+; found {DOT_VERSION}")
    sys.exit(0)

from micromcp import META_CAPS, META_VER, PROTOCOL

HERE = pathlib.Path(__file__).resolve()
DOC = HERE.parent.parent / "docs" / "django.md"
OK = FAIL = 0


def check(label, got, want):
    global OK, FAIL
    good = got == want
    OK, FAIL = OK + good, FAIL + (not good)
    print(f"  {'PASS' if good else 'FAIL'}  {label}")
    if not good:
        print(f"        got  {got!r}\n        want {want!r}")
    return good


# ── the recipe, read from the page ───────────────────────────────────────────
SECTION = DOC.read_text().split("## Logging in with OAuth (django-oauth-toolkit)", 1)[1]
SECTION = SECTION.split("\n## ", 1)[0]
OAUTH_BLOCKS = re.findall(r"```python\n(.*?)```", SECTION, re.S)


def block(*needles):
    """The one python block of the OAuth section that holds every needle."""
    found = [b for b in OAUTH_BLOCKS if all(n in b for n in needles)]
    if len(found) != 1:
        raise SystemExit(f"docs/django.md: {len(found)} python blocks hold {needles!r} "
                         "in the OAuth section; this suite expects exactly one")
    return found[0]


def settings_from(*needles):
    ns = {}
    exec(block(*needles), ns)   # noqa: S102 - the page's own settings code
    return ns


AUTH_PY = block("# reports/auth.py")
URLS_PY = block("# urls.py")
DOC_APPS = settings_from("INSTALLED_APPS = [")["INSTALLED_APPS"]
_mw = settings_from("MIDDLEWARE = [", "AUTHENTICATION_BACKENDS = [")
DOC_MIDDLEWARE, DOC_BACKENDS = _mw["MIDDLEWARE"], _mw["AUTHENTICATION_BACKENDS"]
DOC_OAUTH2_PROVIDER = settings_from("OAUTH2_PROVIDER = {")["OAUTH2_PROVIDER"]
_mm = settings_from("MICROMCP = {", "BASE_URL =")
BASE_URL, DOC_MICROMCP = _mm["BASE_URL"], _mm["MICROMCP"]
HOST = urlsplit(BASE_URL).hostname
RESOURCE = DOC_MICROMCP["SERVER"]["resource_metadata"]["resource"]

# ── a project made of those blocks ───────────────────────────────────────────
TMP = tempfile.mkdtemp(prefix="micromcp-django-oauth-")
sys.path.insert(0, TMP)


def write(rel, text):
    path = os.path.join(TMP, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


write("reports/__init__.py", "")
write("reports/auth.py", AUTH_PY)
write("reports/mcp.py", '''
from micromcp import Principal
from micromcp.django import login_required, mcp


@mcp.tool(guards=[login_required])
def whoami(who: Principal) -> str:
    return who.user.username
''')
write("reports/templates/registration/login.html",
      "<form method=post>{% csrf_token %}{{ form.as_p }}"
      "<input type=hidden name=next value='{{ next }}'></form>")
write("mysite/__init__.py", "")
write("mysite/urls.py", URLS_PY)

# The page's settings as printed, with two exceptions: an app this test does
# not need and may not have (the jobs queue, django_tasks_db) is left out
# when it cannot be imported, and the Client ID Metadata Document fetcher,
# which names the reader's own module and fetches over the network, is not
# used (no client here registers by document).
oauth2_provider_settings = dict(DOC_OAUTH2_PROVIDER)
oauth2_provider_settings.pop("CIMD_METADATA_FETCHER", None)

from django.conf import settings

settings.configure(
    DEBUG=False,
    SECRET_KEY="test-django-oauth-" + "k" * 40,
    ALLOWED_HOSTS=[HOST],
    USE_TZ=True,
    ROOT_URLCONF="mysite.urls",
    INSTALLED_APPS=[a for a in DOC_APPS if a == "reports" or importlib.util.find_spec(a)],
    MIDDLEWARE=DOC_MIDDLEWARE,
    AUTHENTICATION_BACKENDS=DOC_BACKENDS,
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [],
                "APP_DIRS": True, "OPTIONS": {"context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth"]}}],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                           "NAME": os.path.join(TMP, "db.sqlite3")}},
    DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    OAUTH2_PROVIDER=oauth2_provider_settings,
    MICROMCP=DOC_MICROMCP,
    LOGIN_URL="/accounts/login/",
)
django.setup()

from django.core.management import call_command
from django.test import AsyncClient, Client
from django.test.utils import setup_test_environment
from django.utils import timezone
from oauth2_provider.models import get_access_token_model, get_application_model

setup_test_environment()            # templates' contexts on responses (the consent form)
# The 401s and 403s are the point; a 500 still logs (ERROR) and fails its check.
logging.getLogger("django.request").setLevel(logging.ERROR)
call_command("migrate", verbosity=0, run_syncdb=True)


# ── clients: https, the page's host ──────────────────────────────────────────
class WSGIClient(Client):
    def __init__(self, **k):
        super().__init__(HTTP_HOST=HOST, raise_request_exception=False, **k)

    def generic(self, *a, secure=None, **k):
        return super().generic(*a, secure=True, **k)


class ASGIClient(AsyncClient):
    def __init__(self, **k):
        super().__init__(raise_request_exception=False, **k)

    async def request(self, **req):
        # The factory always sends Host: testserver; the page's host replaces it.
        req["headers"] = [(k, v) for k, v in req["headers"] if k != b"host"] \
            + [(b"host", HOST.encode())]
        return await super().request(**req)

    def generic(self, *a, secure=None, **k):
        return super().generic(*a, secure=True, **k)


class Caller:
    """One transport's test client, with its own cookies."""

    def __init__(self, kind, user=None):
        self.kind = kind
        self.c = WSGIClient() if kind == "WSGI" else ASGIClient()
        if user is not None:
            if kind == "WSGI":
                self.c.force_login(user)
            else:
                asyncio.run(self.c.aforce_login(user))

    def _do(self, resp):
        return resp if self.kind == "WSGI" else asyncio.run(resp)

    def whoami(self, authorization=None, query=""):
        """tools/call whoami: "200 <username>", or the status with the
        challenge's error and scope."""
        params = {"name": "whoami", "arguments": {},
                  "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}
        headers = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL,
                   "Mcp-Method": "tools/call", "Mcp-Name": "whoami"}
        if authorization is not None:
            headers["Authorization"] = authorization
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": params})
        r = self._do(self.c.generic("POST", "/mcp" + query, data=body,
                                    content_type="application/json", headers=headers))
        if r.status_code == 200:
            result = json.loads(r.content).get("result") or {}
            return f"200 {(result.get('content') or [{}])[0].get('text')}"
        challenge = r.headers.get("WWW-Authenticate", "")
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        return " ".join(str(x) for x in (r.status_code, attrs.get("error"),
                                         attrs.get("scope") and f"scope={attrs['scope']}") if x)

    def post_form(self, path, data, headers):
        return self._do(self.c.post(path, data=data, headers=headers))


# ── users, clients, tokens ───────────────────────────────────────────────────
from django.contrib.auth import get_user_model

User, Application, AccessToken = get_user_model(), get_application_model(), get_access_token_model()
alice = User.objects.create_user("alice", password="alice-pw")
bob = User.objects.create_user("bob", password="bob-pw")
mcp_client = Application.objects.create(
    name="an mcp client", client_type="public", authorization_grant_type="authorization-code",
    redirect_uris="http://127.0.0.1:9999/cb")
other_client = Application.objects.create(
    name="an unrelated API client", client_type="confidential",
    authorization_grant_type="authorization-code", redirect_uris="https://other.example/cb")


def row(token, scope="mcp", resource=(RESOURCE,), expires_in=3600, app=mcp_client):
    AccessToken.objects.create(
        token=token, user=alice, application=app, scope=scope, resource=list(resource),
        expires=timezone.now() + datetime.timedelta(seconds=expires_in))
    return token


def flow_token(resource):
    """An access token from django-oauth-toolkit's own flow, for alice:
    dynamic registration, /o/authorize/ (PKCE S256, consent), /o/token/.
    `resource` None: the client sends no RFC 8707 resource parameter."""
    browser = WSGIClient()
    browser.force_login(alice)
    redirect = "http://127.0.0.1:9999/cb"
    reg = browser.post("/o/register/", content_type="application/json", data=json.dumps({
        "redirect_uris": [redirect], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "client_name": "flow client"}))
    client_id = json.loads(reg.content)["client_id"]
    verifier = secrets.token_urlsafe(48)
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
         "state": "s", "scope": "mcp", "code_challenge_method": "S256",
         "code_challenge": urlsafe_b64encode(
             hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()}
    if resource is not None:
        q["resource"] = resource
    page = browser.get("/o/authorize/?" + urlencode(q))
    form = {k: "" if v is None else v for k, v in page.context["form"].initial.items()}
    back = browser.post("/o/authorize/", data={**form, "allow": "Authorize"})
    code = parse_qs(urlsplit(back.headers["Location"]).query)["code"][0]
    tok = WSGIClient().post("/o/token/", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
        "client_id": client_id, "code_verifier": verifier})
    return json.loads(tok.content)["access_token"]


T = {
    "bound": flow_token(RESOURCE),
    "unbound": flow_token(None),
    "root": row("t-root", resource=(BASE_URL + "/",)),
    "other server": row("t-other-server", resource=("https://other.example/mcp",)),
    "two servers": row("t-two", resource=(RESOURCE, "https://other.example/mcp")),
    "no mcp scope": row("t-read", scope="read"),
    "expired": row("t-expired", expires_in=-60),
    # Any scope, any client, no resource: what an unrelated API's token looks like.
    "foreign": row("t-foreign", scope="read", resource=(), app=other_client),
}


# ── the checks ───────────────────────────────────────────────────────────────
def settings_checks():
    print("\nthe page's settings")
    # Review round 5: the page installed both; with OAuth2Backend, Django's
    # login form signs in whoever sends any valid bearer token (see
    # token_to_session below for the behavior itself).
    check("MIDDLEWARE and AUTHENTICATION_BACKENDS name no django-oauth-toolkit class",
          [x for x in DOC_MIDDLEWARE + DOC_BACKENDS if x.startswith("oauth2_provider")], [])
    check("MIDDLEWARE keeps Django's CSRF check (the login and consent forms)",
          "django.middleware.csrf.CsrfViewMiddleware" in DOC_MIDDLEWARE, True)


def token_checks(kind):
    print(f"\n[{kind}] tokens")
    c = Caller(kind)
    check(f"[{kind}] a token from the flow, scope mcp, resource = this server: its user",
          c.whoami(f"Bearer {T['bound']}"), "200 alice")
    # Review round 5: django-oauth-toolkit checks a resource only when the token
    # has one, so a client that sent none got a token valid for every server.
    check(f"[{kind}] a token from the flow without a resource: 401 invalid_token",
          c.whoami(f"Bearer {T['unbound']}"), "401 invalid_token")
    # Review round 5: django-oauth-toolkit compares by URL prefix against the
    # request's URL, so a token for https://<site>/ passed.
    check(f"[{kind}] a token for the site root: 401 invalid_token",
          c.whoami(f"Bearer {T['root']}"), "401 invalid_token")
    check(f"[{kind}] a token for another server: 401 invalid_token",
          c.whoami(f"Bearer {T['other server']}"), "401 invalid_token")
    # Review of the round-5 fix: list membership accepted a token the other
    # server also holds, and could replay here.
    check(f"[{kind}] a token for this server and another: 401 invalid_token",
          c.whoami(f"Bearer {T['two servers']}"), "401 invalid_token")
    check(f"[{kind}] a token without the mcp scope: 403 insufficient_scope, naming it",
          c.whoami(f"Bearer {T['no mcp scope']}"), "403 insufficient_scope scope=mcp")
    # Review round 5: these were answered 401 with no error="invalid_token".
    check(f"[{kind}] an expired token: 401 invalid_token",
          c.whoami(f"Bearer {T['expired']}"), "401 invalid_token")
    check(f"[{kind}] an unknown token: 401 invalid_token",
          c.whoami("Bearer no-such-token"), "401 invalid_token")
    # Review round 5: DOT's ValueError for a bad %-escape reached the app as a 500.
    check(f"[{kind}] a malformed query string with a good token: 401, not 500",
          c.whoami(f"Bearer {T['bound']}", query="?a=%zz"), "401 invalid_token")


def session_checks(kind):
    print(f"\n[{kind}] a session and a header on one request")
    c = Caller(kind, user=bob)
    check(f"[{kind}] bob's session, no Authorization header: bob",
          c.whoami(), "200 bob")
    check(f"[{kind}] bob's session with alice's token: alice", c.whoami(f"Bearer {T['bound']}"),
          "200 alice")
    # Review round 5: a header the recipe could not parse fell back to the session.
    check(f"[{kind}] bob's session with 'Bearer a b': 401 invalid_token, not bob",
          c.whoami("Bearer a b"), "401 invalid_token")
    check(f"[{kind}] bob's session with an empty Authorization header: 401, not bob",
          c.whoami(""), "401 invalid_token")
    check(f"[{kind}] bob's session with a Basic header: 401 invalid_token, not bob",
          c.whoami("Basic Ym9iOmJvYi1wdw=="), "401 invalid_token")


def token_to_session(kind):
    print(f"\n[{kind}] a token at the login form")
    # Review round 5: with the page's former AUTHENTICATION_BACKENDS
    # (oauth2_provider.backends.OAuth2Backend first), this POST signed alice
    # in, and /mcp then took the session, after the token was gone too.
    c = Caller(kind)
    login = c.post_form("/accounts/login/", {"username": "nobody", "password": "wrong"},
                        {"Authorization": f"Bearer {T['foreign']}"})
    check(f"[{kind}] login form with any bearer token and wrong credentials: no session, "
          "and /mcp with its cookies is anonymous",
          (login.status_code, c.whoami()), (200, "401"))


SECTIONS = [("-", settings_checks)] + [
    (kind, fn) for kind in ("WSGI", "ASGI")
    for fn in (token_checks, session_checks, token_to_session)]


def main():
    global FAIL
    t0 = time.monotonic()
    print(f"django {django.get_version()}, django-oauth-toolkit {DOT_VERSION}; "
          f"recipe from {DOC.name}")
    for kind, fn in SECTIONS:
        try:
            fn() if kind == "-" else fn(kind)
        except Exception:  # noqa: BLE001 - one broken section must not stop the rest
            FAIL += 1
            print(f"  FAIL  section raised: [{kind}] {fn.__name__}")
            print("        " + traceback.format_exc().strip().replace("\n", "\n        "))
    print(f"\n{OK} passed, {FAIL} failed in {time.monotonic() - t0:.1f}s")
    return FAIL


if __name__ == "__main__":
    try:
        code = 1 if main() else 0
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(code)
