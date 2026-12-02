"""docs/django.md, "Tools beside an existing API (Django Ninja)": the three
files as printed, in a project with a real django-ninja.

The code is read out of the page, not copied: the `shop/services.py`,
`shop/api.py` and `shop/mcp.py` blocks are written to a temporary app as
they are. What the test adds is what a project adds: the `Order` model the
page's code imports, settings (the quick start's, without `LOGIN_REQUIRED`,
so the tools' own guards are what is checked), a URLconf mounting the API
at `/api/` and the MCP endpoint, and a database.

What is checked is what the section says: a Ninja `Schema` and
`ModelSchema` are a tool's arguments and results unchanged, their
constraints are published and enforced, JSON types are not coerced, the
guard is the tool's access rule, and the HTTP API answers from the same
function. Every check runs under both of Django's handlers.

Skips (exit 0, with the reason): Django missing or older than 5.2; micromcp
being the one-file bundle (no `micromcp.django`); django-ninja missing or
older than 1.6 (`pip install -e . --group test` installs it).
"""
import asyncio
import importlib.metadata
import importlib.util
import json
import logging
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import traceback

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
if importlib.util.find_spec("ninja") is None:
    print("  SKIP  django-ninja is not installed: the Ninja section of "
          "docs/django.md is not checked (pip install 'django-ninja>=1.6')")
    sys.exit(0)
NINJA_VERSION = importlib.metadata.version("django-ninja")
if tuple(int(p) for p in re.findall(r"\d+", NINJA_VERSION)[:2]) < (1, 6):
    print(f"  SKIP  the section needs django-ninja 1.6+; found {NINJA_VERSION}")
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


# ── the section's files, read from the page ──────────────────────────────────
SECTION = DOC.read_text().split("## Tools beside an existing API (Django Ninja)", 1)[1]
SECTION = SECTION.split("\n## ", 1)[0]
BLOCKS = re.findall(r"```python\n(.*?)```", SECTION, re.S)


def block(first_line):
    found = [b for b in BLOCKS if b.startswith(first_line)]
    if len(found) != 1:
        raise SystemExit(f"docs/django.md: {len(found)} python blocks start with "
                         f"{first_line!r} in the Ninja section; this suite expects one")
    return found[0]


TMP = tempfile.mkdtemp(prefix="micromcp-django-ninja-tools-")
sys.path.insert(0, TMP)


def write(rel, text):
    path = os.path.join(TMP, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


write("shop/__init__.py", "")
write("shop/services.py", block("# shop/services.py"))
write("shop/api.py", block("# shop/api.py"))
write("shop/mcp.py", block("# shop/mcp.py"))
write("shop/models.py", '''
from django.db import models


class Order(models.Model):
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    item = models.CharField(max_length=50)
    quantity = models.PositiveIntegerField(default=1)
''')
write("mysite/__init__.py", "")
write("mysite/urls.py", '''
from django.urls import include, path

from shop.api import api

urlpatterns = [path("api/", api.urls), path("", include("micromcp.django.urls"))]
''')

from django.conf import settings

settings.configure(
    DEBUG=False,
    SECRET_KEY="test-django-ninja-tools-" + "k" * 40,
    ALLOWED_HOSTS=["testserver"],
    USE_TZ=True,
    ROOT_URLCONF="mysite.urls",
    INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes",
                    "django.contrib.sessions", "shop", "micromcp.django"],
    MIDDLEWARE=["django.contrib.sessions.middleware.SessionMiddleware",
                "django.contrib.auth.middleware.AuthenticationMiddleware"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                           "NAME": os.path.join(TMP, "db.sqlite3")}},
    DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    MICROMCP={"MCP": {"name": "shop", "version": "1.0.0"}},
)
django.setup()

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import AsyncClient, Client

# The 401s are the point; a 500 still logs (ERROR) and fails its check.
logging.getLogger("django.request").setLevel(logging.ERROR)
call_command("migrate", verbosity=0, run_syncdb=True)

User = get_user_model()
alice = User.objects.create_user("alice", password="alice-pw")
bob = User.objects.create_user("bob", password="bob-pw")


class Caller:
    """One transport's test client, with its own cookies."""

    def __init__(self, kind, user=None):
        self.kind = kind
        self.c = (Client if kind == "WSGI" else AsyncClient)(raise_request_exception=False)
        if user is not None:
            if kind == "WSGI":
                self.c.force_login(user)
            else:
                asyncio.run(self.c.aforce_login(user))

    def _do(self, resp):
        return resp if self.kind == "WSGI" else asyncio.run(resp)

    def rpc(self, method, params=None):
        """(status, the JSON-RPC result or error)."""
        params = {**(params or {}), "_meta": {META_VER: PROTOCOL, META_CAPS: {}}}
        headers = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL,
                   "Mcp-Method": method}
        if "name" in params:
            headers["Mcp-Name"] = params["name"]
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        r = self._do(self.c.generic("POST", "/mcp", data=body,
                                    content_type="application/json", headers=headers))
        reply = json.loads(r.content)
        return r.status_code, reply.get("result") or reply.get("error")

    def call(self, tool, arguments=None):
        """A tool's answer: its structured content, else its text parsed as
        JSON; "refused: <text>" for an isError result; else the status."""
        status, result = self.rpc("tools/call", {"name": tool, "arguments": arguments or {}})
        if status != 200 or "content" not in result:
            return f"{status} {result.get('message')}"
        text = result["content"][0]["text"]
        if result.get("isError"):
            return f"refused: {text}"
        return result.get("structuredContent", json.loads(text))

    def get(self, path):
        r = self._do(self.c.get(path))
        return r.status_code, json.loads(r.content)


def schema_checks(kind):
    _, listed = Caller(kind, alice).rpc("tools/list")
    tools = {t["name"]: t for t in listed["tools"]}
    data = tools["create_order"]["inputSchema"]["properties"]["data"]
    check(f"[{kind}] a Ninja Schema argument publishes its fields and constraints",
          ({k: data["properties"]["item"].get(k) for k in ("type", "maxLength")},
           {k: data["properties"]["quantity"].get(k) for k in ("type", "minimum", "maximum")},
           data["required"]),
          ({"type": "string", "maxLength": 50},
           {"type": "integer", "minimum": 1, "maximum": 100}, ["item"]))
    check(f"[{kind}] output_schema= from a ModelSchema is the tool's outputSchema",
          sorted(tools["create_order"]["outputSchema"]["properties"]),
          ["id", "item", "quantity"])
    check(f"[{kind}] a schema argument with a default instance is optional",
          tools["list_orders"]["inputSchema"].get("required", []), [])


def call_checks(kind):
    ann, bo = Caller(kind, alice), Caller(kind, bob)
    made = ann.call("create_order", {"data": {"item": f"tea-{kind}", "quantity": 2}})
    check(f"[{kind}] a tool takes a Schema and returns a ModelSchema of the row it made",
          (sorted(made), made["item"], made["quantity"]),
          (["id", "item", "quantity"], f"tea-{kind}", 2))
    check(f"[{kind}] a field's default applies",
          ann.call("create_order", {"data": {"item": f"cup-{kind}"}})["quantity"], 1)
    check(f"[{kind}] a value below the schema's minimum is refused before the handler",
          ann.call("create_order", {"data": {"item": "tea", "quantity": 0}}),
          "refused: Invalid arguments for tool create_order: data.quantity must be >= 1")
    check(f"[{kind}] a string past max_length is refused",
          ann.call("create_order", {"data": {"item": "x" * 51}}),
          "refused: Invalid arguments for tool create_order: "
          "data.item must be at most 50 characters")
    check(f"[{kind}] JSON types are not coerced: the string \"5\" is not an integer",
          str(ann.call("create_order", {"data": {"item": "tea", "quantity": "5"}}))
          .startswith("refused: Invalid arguments for tool create_order: data.quantity"),
          True)
    mine = [f"tea-{kind}", f"cup-{kind}"]
    check(f"[{kind}] list_orders with no arguments: the caller's rows, as ModelSchemas",
          [o["item"] for o in ann.call("list_orders") if o["item"].endswith(kind)], mine)
    check(f"[{kind}] a schema of filters narrows them",
          ann.call("list_orders", {"filters": {"item": f"cup-{kind}", "limit": 1}}),
          [{"id": made["id"] + 1, "item": f"cup-{kind}", "quantity": 1}])
    check(f"[{kind}] the shared function's own rule holds for another caller",
          bo.call("list_orders"), [])
    check(f"[{kind}] the HTTP API answers from the same function, for the same user",
          ann.get("/api/orders?item=" + f"tea-{kind}"),
          (200, [{"id": made["id"], "item": f"tea-{kind}", "quantity": 2}]))
    # Found after the guide was first written: its API took a bare `limit`,
    # so the endpoint had no bound while the tool refused 500.
    check(f"[{kind}] one filter schema: the API refuses the limit the tool refuses",
          (ann.get("/api/orders?limit=500")[0],
           str(ann.call("list_orders", {"filters": {"limit": 500}})).startswith("refused:")),
          (422, True))


def guard_checks(kind):
    anon = Caller(kind)
    _, listed = anon.rpc("tools/list")
    check(f"[{kind}] the guard is the tool's rule: an anonymous caller is listed nothing",
          listed["tools"], [])
    # Compared with the answer for a name that does not exist: a guarded tool
    # is not distinguishable from an absent one.
    check(f"[{kind}] and a guarded tool answers an anonymous call as an absent one does",
          anon.call("create_order", {"data": {"item": "tea"}}).replace("create_order", "T"),
          anon.call("no_such_tool").replace("no_such_tool", "T"))
    check(f"[{kind}] the API's own auth still refuses an anonymous HTTP request",
          anon.get("/api/orders")[0], 401)


SECTIONS = [(kind, fn) for kind in ("WSGI", "ASGI")
            for fn in (schema_checks, call_checks, guard_checks)]


def main():
    global FAIL
    t0 = time.monotonic()
    print(f"django {django.get_version()}, django-ninja {NINJA_VERSION}; "
          f"section from {DOC.name}")
    for kind, fn in SECTIONS:
        try:
            fn(kind)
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
