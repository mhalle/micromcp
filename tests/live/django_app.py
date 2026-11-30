"""micromcp.django, the Django app, against real processes, with a real OAuth
login: the project in django_app_site/ (the app, django-oauth-toolkit as its
authorization server, Django's login page, django-tasks-db as the queue)
served twice, by gunicorn (Django's WSGI application, 2 workers) and by
uvicorn (Django's ASGI application, 2 workers), each with `manage.py
db_worker`. The client is the official `mcp` SDK with its own OAuth client
(`OAuthClientProvider`): it discovers the authorization server, registers,
does PKCE and the token exchange itself. The user's browser is a script that
follows the authorization URL, signs in on Django's login page, and approves
the consent page.

Per arrangement: no token is a 401 naming the RFC 9728 document, which names
the authorization server, whose RFC 8414 document is served; signing in with
a Client ID Metadata Document (served over https on 127.0.0.1), and again
with dynamic registration and with a pre-registered client; the signed-in
user is the caller, and two users never see each other's identity, tools, or
tasks; a task tool's job runs in db_worker with `{"sub": pk}`, for a client
that polls and for one that cannot; a small JOBS["wait"] answers "still
running"; a garbage, revoked, or refreshed-away token is 401, and the SDK
refreshes or signs in again; progress streams under uvicorn and arrives
buffered under gunicorn; a cross-origin POST with a session cookie is 403.
Once: `manage.py check` and `check --deploy` report no micromcp problem, a
broken setting stops the site, and what refuses Client ID Metadata Documents
over plain http or on a loopback address.

Run: python tests/live/django_app.py [--keep]
Needs Django 6.0 or later, django-tasks-db, django-oauth-toolkit 3.4 or
later, mcp 2.3 or later, gunicorn, uvicorn, httpx, and cryptography; skips
without them (MICROMCP_REQUIRE=1 makes that a failure). Takes about 30
seconds.
Verified with Python 3.13, Django 6.1.3, django-oauth-toolkit 3.4.1
(oauthlib 4.0.1), mcp 2.3.0, django-tasks-db 0.13.0, gunicorn 27.0.1,
uvicorn 0.55.0."""
import asyncio
import datetime
import http.server
import ipaddress
import importlib.metadata
import json
import os
import pathlib
import re
import secrets
import ssl
import threading
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

from _live import (META_CAPS, META_VER, PROTOCOL, TASKS_EXT, Live, check, finish, free_port, missing,
                   skip_if, until)

reasons = missing("django", "django_tasks_db", "oauth2_provider", "gunicorn", "uvicorn", "httpx",
                  "mcp", "httpx2", "cryptography")
if not reasons:
    import django
    if django.VERSION < (6, 0):
        reasons.append(f"django {django.get_version()} is too old: the Tasks framework is new in 6.0")
    dot = importlib.metadata.version("django-oauth-toolkit")
    if tuple(int(x) for x in re.findall(r"\d+", dot)[:2]) < (3, 4):
        reasons.append(f"django-oauth-toolkit {dot} is too old: dynamic registration, Client ID "
                       f"Metadata Documents, and RFC 8414 metadata are new in 3.4")
    try:
        from mcp.client.auth import OAuthClientProvider  # noqa: F401
    except ImportError:
        reasons.append("mcp has no mcp.client.auth.OAuthClientProvider (mcp 2.3 or later)")
skip_if(reasons)

import httpx  # noqa: E402
import httpx2  # noqa: E402
from mcp import Client  # noqa: E402
from mcp.client.auth import OAuthClientProvider  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.shared.exceptions import MCPError  # noqa: E402
from mcp.shared.auth import (AuthorizationCodeResult, OAuthClientInformationFull,  # noqa: E402
                             OAuthClientMetadata)

SITE = pathlib.Path(__file__).resolve().parent / "django_app_site"
# Every secret is made for this run, held in memory and in the children's
# environment, and never written anywhere.
SECRET_KEY = secrets.token_urlsafe(50)
PASSWORDS = {"alice": secrets.token_urlsafe(18), "bob": secrets.token_urlsafe(18)}
# The client's redirect URI: the browser stops at it and hands the query to
# the SDK, so nothing listens there.
CALLBACK = f"http://127.0.0.1:{free_port()}/callback"
PRE_CLIENT_ID = "live-preregistered-" + secrets.token_hex(8)
GRANTS = ["authorization_code", "refresh_token"]


# ── the user's browser ───────────────────────────────────────────────────────
class Forms(HTMLParser):
    """The forms on a page: action, the inputs with a name, the submit buttons."""

    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.forms.append({"action": a.get("action"), "fields": {}, "submits": []})
        elif tag == "input" and self.forms:
            if a.get("type") == "submit":
                self.forms[-1]["submits"].append(a)
            elif a.get("name"):
                self.forms[-1]["fields"][a["name"]] = a.get("value") or ""


class Browser:
    """One user's browser: a cookie jar, and what the user saw. `visit`
    follows an authorization URL through Django's login page (when there is
    no session yet) and the consent page, and returns the redirect to the
    client's callback without following it."""

    def __init__(self, username):
        self.username = username
        self.http = httpx.Client(follow_redirects=False, timeout=30)
        self.pages = []         # ("login" | "consent" | "callback", path)

    def _form(self, r, extra):
        forms = Forms(r.text).forms
        if len(forms) != 1:
            raise RuntimeError(f"expected one form at {r.url}, found {len(forms)}: {r.text[:500]}")
        form = forms[0]
        data = {**form["fields"], **extra}
        return self.http.post(urljoin(str(r.url), form["action"] or str(r.url)), data=data,
                              headers={"Referer": str(r.url)})

    def visit(self, url):
        r = self.http.get(url)
        for _ in range(10):
            if r.status_code in (301, 302, 303):
                loc = urljoin(str(r.url), r.headers["location"])
                if loc.startswith(CALLBACK):
                    self.pages.append(("callback", urlsplit(loc).path))
                    return loc
                r = self.http.get(loc)
            elif r.status_code == 200 and r.url.path == "/accounts/login/":
                self.pages.append(("login", r.url.path))
                r = self._form(r, {"username": self.username,
                                   "password": PASSWORDS[self.username]})
            elif r.status_code == 200 and r.url.path == "/o/authorize/":
                self.pages.append(("consent", r.url.path))
                if "authorizationForm" not in r.text:
                    raise RuntimeError(f"the consent page shows an error: {r.text[:800]}")
                r = self._form(r, {"allow": "Authorize"})
            else:
                raise RuntimeError(f"unexpected page {r.status_code} {r.url}: {r.text[:800]}")
        raise RuntimeError("too many steps")


# ── the client ───────────────────────────────────────────────────────────────
class Memory:
    """The SDK's token storage, in memory."""

    def __init__(self, info=None):
        self.tokens, self.info = None, info

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, info):
        self.info = info


class Signin:
    """An SDK OAuth client signing in as one user through `browser`: the
    redirect handler sends the browser to the authorization URL, and the
    callback handler returns what the browser was redirected back with."""

    def __init__(self, base, browser, how, storage=None, metadata_url=None):
        self.browser, self.how = browser, how
        self.authorize_urls, self.callbacks = [], []
        if storage is None:
            info = None
            if how == "pre-registered":
                info = OAuthClientInformationFull(
                    client_id=PRE_CLIENT_ID, redirect_uris=[CALLBACK], grant_types=GRANTS,
                    response_types=["code"], token_endpoint_auth_method="none")
            storage = Memory(info)
        self.storage = storage
        self._back = None
        metadata = OAuthClientMetadata(
            redirect_uris=[CALLBACK], client_name=f"micromcp live suite ({how})",
            grant_types=GRANTS, response_types=["code"], token_endpoint_auth_method="none")
        self.provider = OAuthClientProvider(
            server_url=f"{base}/mcp", client_metadata=metadata, storage=storage,
            redirect_handler=self._redirect, callback_handler=self._callback,
            client_metadata_url=metadata_url)
        self.base = base

    async def _redirect(self, url):
        self.authorize_urls.append(url)
        self._back = await asyncio.to_thread(self.browser.visit, url)
        self.callbacks.append(self._back)

    async def _callback(self):
        q = parse_qs(urlsplit(self._back).query)
        return AuthorizationCodeResult(code=q["code"][0], state=q["state"][0],
                                       iss=q.get("iss", [None])[0])

    def client(self):
        http = httpx2.AsyncClient(auth=self.provider, timeout=60)
        return Client(streamable_http_client(f"{self.base}/mcp", http_client=http))

    @property
    def token(self):
        return self.storage.tokens.access_token


# ── plain HTTP, for what the SDK client does not do (or should not) ──────────
def rpc(base, method, params=None, *, token=None, declare=False, headers=None, cookies=None):
    """One JSON-RPC request on a new connection; returns the httpx response."""
    caps = {"extensions": {TASKS_EXT: {}}} if declare else {}
    params = {**(params or {}), "_meta": {META_VER: PROTOCOL, META_CAPS: caps}}
    h = {"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method, "Connection": "close",
         "Accept": "application/json, text/event-stream"}
    name = params.get("name") or params.get("taskId")
    if name:
        h["Mcp-Name"] = name
    if token:
        h["Authorization"] = f"Bearer {token}"
    h.update(headers or {})
    return httpx.post(f"{base}/mcp", headers=h, cookies=cookies, timeout=60,
                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def body(r):
    try:
        return r.json()
    except ValueError:
        return {}


def result(r):
    return body(r).get("result") or {}


def watch(base, token, tid, timeout=90.0):
    """tasks/get until the task leaves `working`; the last result."""
    end = time.monotonic() + timeout
    while True:
        got = result(rpc(base, "tasks/get", {"taskId": tid}, token=token, declare=True))
        if got.get("status") != "working" or time.monotonic() > end:
            return got
        time.sleep(0.05)


def web_pids(base, token, n, timeout=90.0):
    """Ask whoami on new connections until `n` distinct web processes answered."""
    seen = set()

    def all_up():
        r = rpc(base, "tools/call", {"name": "whoami", "arguments": {}}, token=token)
        pid = (result(r).get("structuredContent") or {}).get("pid")
        if pid:
            seen.add(pid)
        return len(seen) >= n
    until(all_up, timeout, f"{n} web processes to answer", every=0.02)
    return seen


# ── a Client ID Metadata Document, served over https on 127.0.0.1 ───────────
def make_tls(directory):
    """A CA and a certificate for 127.0.0.1 signed by it, made for this run."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.timezone.utc)
    life = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1))
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "micromcp live suite CA")])
    usage = dict(content_commitment=False, key_encipherment=False, data_encipherment=False,
                 key_agreement=False, encipher_only=False, decipher_only=False)
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(life[0]).not_valid_after(life[1])
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(digital_signature=False, key_cert_sign=True, crl_sign=True,
                                       **usage), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
            .issuer_name(ca_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(life[0]).not_valid_after(life[1])
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=False,
                                         crl_sign=False, **usage), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                ca_key.public_key()), False)
            .sign(ca_key, hashes.SHA256()))
    paths = {k: os.path.join(directory, f"{k}.pem") for k in ("ca", "cert", "key")}
    pem = serialization.Encoding.PEM
    for k, data in (("ca", ca.public_bytes(pem)), ("cert", leaf.public_bytes(pem)),
                    ("key", key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))):
        with open(paths[k], "wb") as f:
            f.write(data)
    return paths


class MetadataDocument:
    """The client's metadata document at https://127.0.0.1:<port>/client.json,
    served from a thread of this process; `fetches` counts GETs of it."""

    def __init__(self, tls):
        self.port = free_port()
        self.url = f"https://127.0.0.1:{self.port}/client.json"
        self.fetches = 0
        # A third grant type, as in Claude.ai's document: django-oauth-toolkit
        # 3.4 refuses such a document as it is ("Invalid client_id parameter
        # value" at sign-in), and the site's fetcher narrows the list
        # (django_app_site/mcpsite/cimd.py).
        doc = json.dumps({
            "client_id": self.url, "client_name": "micromcp live suite (CIMD)",
            "redirect_uris": [CALLBACK],
            "grant_types": [*GRANTS, "urn:ietf:params:oauth:grant-type:jwt-bearer"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}).encode()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/client.json":
                    self.send_error(404)
                    return
                outer.fetches += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(doc)))
                self.end_headers()
                self.wfile.write(doc)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tls["cert"], tls["key"])
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# ── the site's processes ─────────────────────────────────────────────────────
def site_env(live, name, port, **extra):
    env = {**os.environ, "DJANGO_SECRET_KEY": SECRET_KEY, "SITE_BASE_URL": f"http://127.0.0.1:{port}",
           "DJANGO_DB_PATH": live.path(name, "db.sqlite3"), "SITE_GATE_DIR": live.path(name, "gates"),
           "SITE_TEST_CA_FILE": live.path("ca.pem"),
           "PASSWORD_ALICE": PASSWORDS["alice"], "PASSWORD_BOB": PASSWORDS["bob"],
           "PYTHONPATH": os.pathsep.join(filter(None, [str(SITE), os.environ.get("PYTHONPATH")]))}
    env.pop("DJANGO_SETTINGS_MODULE", None)
    env.pop("OAUTHLIB_INSECURE_TRANSPORT", None)        # the site decides, from SITE_BASE_URL
    env.update(extra)
    return env


def command(live, label, args, env, timeout=120.0):
    """Run a manage.py command to completion; (exit status, its output)."""
    p = live.start(label, ["manage.py", *args], SITE, env)
    try:
        p.wait(timeout)
    finally:
        live.stop(p)
    with open(live.path(f"{label}.log"), "rb") as f:
        return p.returncode, f.read().decode(errors="replace")


def setup_site(live, name, env):
    os.makedirs(live.path(name, "gates"))
    live.run(f"{name}-migrate", ["manage.py", "migrate", "-v", "0"], SITE, env)
    pks = {}
    for user, perms in (("alice", ["--permission", "auth.view_user"]), ("bob", [])):
        code, out = command(live, f"{name}-adduser-{user}",
                            ["adduser", user, "--password-env", f"PASSWORD_{user.upper()}", *perms], env)
        if code != 0:
            raise RuntimeError(f"adduser {user} failed: {out}")
        pks[user] = out.strip().splitlines()[-1]
    live.run(f"{name}-preregister", ["manage.py", "createapplication", "public", "authorization-code",
                                     "--client-id", PRE_CLIENT_ID, "--redirect-uris", CALLBACK,
                                     "--name", "Pre-registered client"], SITE, env)
    return pks


def start_web(live, name, web_command, port, env, base):
    p = live.start(f"{name}-web", web_command(port), SITE, env)
    until(lambda: _answers(base), 90, "the web server to answer", every=0.05, procs=[p], live=live)
    return p


def _answers(base):
    try:
        return httpx.get(f"{base}/.well-known/oauth-protected-resource/mcp", timeout=5).status_code == 200
    except httpx.TransportError:
        return False


# ── one arrangement ──────────────────────────────────────────────────────────
def arrangement(live, cimd_doc, name, title, workers, web_command, streams):
    print(f"\n== {title}")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = site_env(live, name, port)
    pks = setup_site(live, name, env)
    web = start_web(live, name, web_command, port, env, base)
    worker = live.start(f"{name}-worker", ["manage.py", "db_worker", "--interval", "0.1",
                                           "--no-startup-delay"], SITE, env)

    print("- no token")
    r = rpc(base, "tools/list")
    challenge = r.headers.get("www-authenticate", "")
    prm_url = f"{base}/.well-known/oauth-protected-resource/mcp"
    check("tools/list without a token: 401 with a Bearer challenge naming the RFC 9728 document",
          (r.status_code, challenge), (401, f'Bearer resource_metadata="{prm_url}"'))
    prm = httpx.get(prm_url, timeout=10)
    check("that document is served, for /mcp, naming the site's authorization server",
          (prm.status_code, prm.json().get("resource"), prm.json().get("authorization_servers")),
          (200, f"{base}/mcp", [f"{base}/o"]))
    asm = httpx.get(f"{base}/.well-known/oauth-authorization-server/o", timeout=10)
    meta = asm.json() if asm.status_code == 200 else {}
    check("the authorization server's RFC 8414 document is served, for issuer /o",
          (asm.status_code, meta.get("issuer")), (200, f"{base}/o"))
    check("  it offers PKCE S256, dynamic registration, and Client ID Metadata Documents",
          (meta.get("code_challenge_methods_supported"), meta.get("registration_endpoint"),
           meta.get("client_id_metadata_document_supported")),
          (["S256"], f"{base}/o/register/", True))

    browsers = {u: Browser(u) for u in ("alice", "bob")}
    asyncio.run(signed_in(live, base, pks, browsers, cimd_doc, worker, workers, name, streams))

    print("- JOBS['wait'] of half a second (the web server restarted with SITE_JOBS_WAIT=0.5)")
    live.stop(web)
    web = start_web(live, name, web_command, port, {**env, "SITE_JOBS_WAIT": "0.5"}, base)
    r = rpc(base, "tools/call", {"name": "slow_job", "arguments": {"seconds": 3}},
            token=STATE["alice"].token)
    res = result(r)
    check("a job that outlasts the wait, for a client that cannot poll: the 'still running' text",
          (r.status_code, res.get("isError"), (res.get("content") or [{}])[0].get("text")),
          (200, True, "slow_job is still running after 0.5 seconds; it was not stopped, and this "
                      "client cannot collect its result later"))
    live.stop(web)
    live.stop(worker)


STATE = {}


async def signed_in(live, base, pks, browsers, cimd_doc, worker, workers, name, streams):
    alice_b, bob_b = browsers["alice"], browsers["bob"]

    print("- signing in: the mcp SDK's OAuth client, a Client ID Metadata Document")
    fetches = cimd_doc.fetches
    alice = STATE["alice"] = Signin(base, alice_b, "CIMD", metadata_url=cimd_doc.url)
    async with alice.client() as c:
        check("the session initializes after the sign-in", c.server_info.name, "reports")
        check("the user saw one sign-in: the login page, the consent page, back to the client",
              [k for k, _ in alice_b.pages], ["login", "consent", "callback"])
        q = parse_qs(urlsplit(alice.authorize_urls[0]).query)
        check("the authorization request: the document's URL as client_id, PKCE S256, the "
              "resource, the scope", (q.get("client_id"), q.get("code_challenge_method"),
                                      q.get("resource"), q.get("scope")),
              ([cimd_doc.url], ["S256"], [f"{base}/mcp"], ["mcp"]))
        back = parse_qs(urlsplit(alice.callbacks[0]).query)
        check("the redirect back carries the code, the state, and the issuer (RFC 9207)",
              (bool(back.get("code")), back.get("state") == q.get("state"), back.get("iss")),
              (True, True, [f"{base}/o"]))
        check("the authorization server fetched the client's document",
              cimd_doc.fetches > fetches, True)
        check("the token the SDK holds is for the mcp scope, with a refresh token",
              (alice.storage.tokens.scope, bool(alice.storage.tokens.refresh_token)), ("mcp", True))
        tools = sorted(t.name for t in (await c.list_tools()).tools)
        check("tools/list as alice (auth.view_user): the guarded tool is listed",
              "user_directory" in tools, True)
        r = await c.call_tool("whoami", {})
        check("whoami as alice reports alice's primary key",
              (r.structured_content or {}).get("sub"), pks["alice"])
        r = await c.call_tool("user_directory", {})
        check("alice may call the guarded tool", (r.is_error, r.structured_content),
              (False, {"usernames": ["alice", "bob"]}))
        await c.call_tool("echo", {"text": "again"})
        check("further calls send nobody to sign in", len(alice.authorize_urls), 1)

    bob = STATE["bob"] = Signin(base, bob_b, "CIMD", metadata_url=cimd_doc.url)
    async with bob.client() as c:
        tools = sorted(t.name for t in (await c.list_tools()).tools)
        check("tools/list as bob (no permission): the guarded tool is not listed",
              ("user_directory" in tools, "whoami" in tools), (False, True))
        r = await c.call_tool("whoami", {})
        check("whoami as bob reports bob's primary key",
              (r.structured_content or {}).get("sub"), pks["bob"])
        try:
            await c.call_tool("user_directory", {})
            refused = None
        except MCPError as e:
            refused = e.message
        check("bob calling the guarded tool anyway: refused, as if it did not exist", refused,
              "Unknown tool: user_directory")

    pids = web_pids(base, alice.token, workers)
    check(f"{workers} web processes are answering", len(pids), workers)

    print("- two users at once")
    async with alice.client() as ca, bob.client() as cb:
        calls = [(u, c.call_tool("whoami", {})) for _ in range(8) for u, c in (("alice", ca), ("bob", cb))]
        got = await asyncio.gather(*(call for _, call in calls))
        wrong = [(u, r.structured_content) for (u, _), r in zip(calls, got)
                 if (r.structured_content or {}).get("sub") != pks[u]]
        check("16 interleaved calls, 8 with each user's token: each reports its own user", wrong, [])
        served = {(r.structured_content or {}).get("pid") for r in got}
        check("  answered by the web processes", served <= pids, True)

    print("- the other registration methods")
    dcr = Signin(base, alice_b, "dynamic registration")
    async with dcr.client() as c:
        r = await c.call_tool("whoami", {})
        info = dcr.storage.info
        check("dynamic registration (RFC 7591): the SDK registered a public client and signed in",
              (bool(info.client_id), info.client_id.startswith("https://"),
               info.token_endpoint_auth_method, (r.structured_content or {}).get("sub")),
              (True, False, "none", pks["alice"]))
        check("  alice's browser had a session: only the consent page this time",
              [k for k, _ in alice_b.pages[3:]], ["consent", "callback"])
    pre = Signin(base, bob_b, "pre-registered")
    async with pre.client() as c:
        r = await c.call_tool("whoami", {})
        q = parse_qs(urlsplit(pre.authorize_urls[0]).query)
        check("a pre-registered client (manage.py createapplication): signed in with its ID",
              (q.get("client_id"), (r.structured_content or {}).get("sub")),
              ([PRE_CLIENT_ID], pks["bob"]))

    print("- tasks")
    r = rpc(base, "tools/call", {"name": "whose_job", "arguments": {"note": "polled"}},
            token=alice.token, declare=True)
    h = result(r)
    check("a client that declares the Tasks extension gets a task handle",
          (r.status_code, h.get("resultType"), h.get("status")), (200, "task", "working"))
    done = watch(base, alice.token, h.get("taskId"))
    sc = (done.get("result") or {}).get("structuredContent") or {}
    check("polling completes with the job's result", (done.get("status"), sc.get("note")),
          ("completed", "polled"))
    check("the job ran in db_worker, not a web process",
          (sc.get("pid"), sc.get("pid") in pids), (worker.pid, False))
    check("the job received {'sub': alice's pk}, a plain dict", (sc.get("who"), sc.get("who_type")),
          ({"sub": pks["alice"]}, "dict"))
    check("get_user found alice in the worker", (str(sc.get("user_pk")), sc.get("username")),
          (pks["alice"], "alice"))
    r = rpc(base, "tasks/get", {"taskId": h.get("taskId")}, token=bob.token, declare=True)
    check("bob cannot read alice's task: Task not found",
          (body(r).get("error") or {}).get("message"), "Task not found")
    async with alice.client() as c:
        r = await c.call_tool("whose_job", {"note": "waited"})
        sc = r.structured_content or {}
    check("the SDK client (no Tasks extension): the same result inline",
          (r.is_error, sc.get("note"), sc.get("who")), (False, "waited", {"sub": pks["alice"]}))
    check("  computed in db_worker", sc.get("pid"), worker.pid)

    print("- token lifecycle")
    for label, token in (("a garbage token", "not-a-token"), ("no Bearer scheme", None)):
        r = rpc(base, "tools/list", token=token,
                headers={} if token else {"Authorization": "Basic Zm9vOmJhcg=="})
        check(f"{label}: 401 with the challenge", (r.status_code, r.headers.get("www-authenticate")),
              (401, f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'))
    old = dcr.token
    rv = httpx.post(f"{base}/o/revoke_token/", data={"token": old, "client_id": dcr.storage.info.client_id},
                    timeout=10)
    check("revoking the access token at the revocation endpoint", rv.status_code, 200)
    r = rpc(base, "tools/list", token=old)
    check("  the revoked token is 401 with the challenge", (r.status_code, r.headers.get("www-authenticate")),
          (401, f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'))
    n = len(dcr.authorize_urls)
    async with dcr.client() as c:
        r = await c.call_tool("whoami", {})
    check("the SDK, answered 401, signs in again (it does not try its refresh token) and the "
          "call succeeds", (len(dcr.authorize_urls) - n, (r.structured_content or {}).get("sub"),
                            dcr.token != old), (1, pks["alice"], True))
    old, old_refresh = dcr.token, dcr.storage.tokens.refresh_token
    n = len(dcr.authorize_urls)
    async with dcr.client() as c:
        # What the SDK would compute once expires_in had passed: the token is
        # expired, so it refreshes before sending the request.
        dcr.provider.context.token_expiry_time = 1.0
        r = await c.call_tool("whoami", {})
    check("an expired access token: the SDK refreshes it, nobody signs in, the call succeeds",
          (len(dcr.authorize_urls) - n, (r.structured_content or {}).get("sub"), dcr.token != old,
           dcr.storage.tokens.refresh_token != old_refresh), (0, pks["alice"], True, True))
    check("  the token it replaced is 401", rpc(base, "tools/list", token=old).status_code, 401)
    check("  the new one works", rpc(base, "tools/list", token=dcr.token).status_code, 200)
    replay = httpx.post(f"{base}/o/token/", timeout=10, data={
        "grant_type": "refresh_token", "refresh_token": old_refresh,
        "client_id": dcr.storage.info.client_id})
    check("replaying the used refresh token is refused (invalid_grant)",
          (replay.status_code, body(replay).get("error")), (400, "invalid_grant"))
    check("  and revokes its family: the current access token is 401 (REFRESH_TOKEN_REUSE_PROTECTION)",
          rpc(base, "tools/list", token=dcr.token).status_code, 401)

    print("- progress")
    gate = secrets.token_hex(16)
    arrivals, frames = [], []
    with httpx.stream("POST", f"{base}/mcp", timeout=60, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "count_up", "arguments": {"n": 3, "gate": gate},
                       "_meta": {META_VER: PROTOCOL, META_CAPS: {}, "progressToken": "p1"}}},
            headers={"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/call",
                     "Mcp-Name": "count_up", "Accept": "application/json, text/event-stream",
                     "Authorization": f"Bearer {alice.token}", "Connection": "close"}) as resp:
        ctype = resp.headers.get("content-type", "")
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            frame = json.loads(line[5:].strip())
            frames.append(frame)
            if frame.get("method") == "notifications/progress" and not arrivals:
                # The first report is here: open the gate the tool waits on.
                open(os.path.join(live.path(name, "gates"), gate), "w").close()
                arrivals.append("progress")
    final = next((f for f in frames if "result" in f), {})
    opened = (final.get("result", {}).get("structuredContent") or {}).get("gate_opened")
    progress = [f["params"]["progress"] for f in frames if f.get("method") == "notifications/progress"]
    check("a Context tool answers with server-sent events carrying every progress report",
          (ctype.startswith("text/event-stream"), progress), (True, [1, 2, 3]))
    if streams:
        check("streamed: the first report arrived while the call was still open (the tool saw the "
              "gate opened)", opened, True)
    else:
        check("buffered: nothing arrived until the call had ended (the tool waited out its gate)",
              opened, False)

    print("- a browser's session cookie")
    jar = alice_b.http.cookies
    r = rpc(base, "tools/call", {"name": "whoami", "arguments": {}}, cookies=jar)
    check("alice's session cookie alone, no Origin (not a browser page): served as alice",
          (r.status_code, (result(r).get("structuredContent") or {}).get("sub")), (200, pks["alice"]))
    r = rpc(base, "tools/call", {"name": "whoami", "arguments": {}}, cookies=jar,
            headers={"Origin": "https://evil.example"})
    check("the same cookie on a cross-origin POST: 403", r.status_code, 403)


def checks(live):
    print("\n== manage.py check, and what refuses Client ID Metadata Documents here")
    port = free_port()
    env = site_env(live, "checks", port)
    os.makedirs(live.path("checks"))
    code, out = command(live, "check", ["check"], env)
    check("manage.py check passes, with nothing to report",
          (code, out.strip().splitlines()[-1:]), (0, ["System check identified no issues (0 silenced)."]))
    code, out = command(live, "check-deploy", ["check", "--deploy"], env)
    ids = sorted(set(re.findall(r"\(([\w.]+\.[EW]\d{3})\)", out)))
    check("manage.py check --deploy: no micromcp message", [i for i in ids if i.startswith("micromcp.")], [])
    print(f"        (it reports {', '.join(ids) or 'nothing'})")
    check("  among them oauth2_provider.W008 (http redirect URIs, which loopback clients use), and "
          "no error", ("oauth2_provider.W008" in ids, [i for i in ids if ".E" in i]), (True, []))
    code, out = command(live, "check-broken", ["check"], {**env, "SITE_JOBS_WAIT": "-1"})
    check("a broken setting (SITE_JOBS_WAIT=-1): the command fails, naming the setting",
          (code != 0, "micromcp.E001" in out or "ImproperlyConfigured: settings.MICROMCP['JOBS']: "
           "wait must be None or a finite number" in out), (True, True))
    code, out = command(live, "insecure-transport", ["shell", "-v", "0", "-c", (
        "import os\n"
        "from oauthlib.oauth2.rfc6749.utils import is_secure_transport\n"
        "print('LOOPBACK', is_secure_transport('http://127.0.0.1/o/token/'))\n"
        "os.environ.pop('OAUTHLIB_INSECURE_TRANSPORT')\n"
        "print('WITHOUT', is_secure_transport('http://127.0.0.1/o/token/'))\n")], env)
    check("oauthlib takes plain http as secure only with the site's loopback switch "
          "(OAUTHLIB_INSECURE_TRANSPORT)", re.findall(r"(LOOPBACK|WITHOUT) (\w+)", out),
          [("LOOPBACK", "True"), ("WITHOUT", "False")])
    try:
        OAuthClientProvider(server_url=f"http://127.0.0.1:{port}/mcp",
                            client_metadata=OAuthClientMetadata(redirect_uris=[CALLBACK]),
                            storage=Memory(), client_metadata_url="http://127.0.0.1:9/client.json")
        refused = None
    except ValueError as e:
        refused = str(e)
    check("the mcp SDK refuses a metadata document URL over plain http",
          refused, "client_metadata_url must be a valid HTTPS URL with a non-root pathname, got: "
                   "http://127.0.0.1:9/client.json")
    code, out = command(live, "cimd-default", ["shell", "-v", "0", "-c", (
        "from oauth2_provider.cimd import SafeMetadataFetcher, CIMDError\n"
        "for u in ('http://127.0.0.1:9/client.json', 'https://127.0.0.1:9/client.json'):\n"
        "    try:\n"
        "        SafeMetadataFetcher().fetch(u)\n"
        "    except CIMDError as e:\n"
        "        print('REFUSED', e)\n")], env)
    # The second message's wording differs between releases ("client_id host
    # resolves ..." in 3.4, "host resolves ..." after it): match what both say.
    refused = re.findall(r"REFUSED (.*)", out)
    check("django-oauth-toolkit's own fetcher refuses a document over http, and one on 127.0.0.1",
          (len(refused), "must use the https scheme" in "".join(refused[:1]),
           "resolves to a non-public address (127.0.0.1)" in "".join(refused[1:2])),
          (2, True, True))


with Live("django-app") as live:
    tls = make_tls(live.dir)
    cimd_doc = MetadataDocument(tls)
    try:
        checks(live)
        arrangement(live, cimd_doc, "wsgi", "Django's WSGI application under gunicorn, 2 workers", 2,
                    lambda port: ["-m", "gunicorn", "-w", "2", "-b", f"127.0.0.1:{port}",
                                  "--log-level", "warning", "mcpsite.wsgi:application"],
                    streams=False)
        arrangement(live, cimd_doc, "asgi", "Django's ASGI application under uvicorn, 2 workers", 2,
                    lambda port: ["-m", "uvicorn", "mcpsite.asgi:application", "--host", "127.0.0.1",
                                  "--port", str(port), "--workers", "2", "--log-level", "warning"],
                    streams=True)
    finally:
        cimd_doc.close()

finish()
