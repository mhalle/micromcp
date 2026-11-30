"""The micromcp.django test site (tests/live/django_app_site) on Modal, for
checking a hosted MCP client, such as a Claude.ai connector, against it: the
site, django-oauth-toolkit as its authorization server, and `manage.py
db_worker` beside it, in one container.

    python examples/django_app_modal.py secret   # once: generates the secret key and two
                                                 # test passwords into a git-ignored file
                                                 # and stores them as a Modal Secret
    modal deploy examples/django_app_modal.py    # prints the public URL; the endpoint is <URL>/mcp
    modal app stop micromcp-django-test          # when the check is done

A throwaway: the database is a SQLite file on the container's own disk, so
registered clients, tokens, and queued jobs last as long as the container
does. One container, kept warm, so the web process and the worker share that
file. The users are `alice` (may use `user_directory`) and `bob`; their
passwords are in examples/.django_app_modal.json after the first step.
"""
import os
import pathlib
import subprocess
import sys

import modal

APP = "micromcp-django-test"
REPO = pathlib.Path(__file__).resolve().parent.parent
SECRETS_FILE = pathlib.Path(__file__).with_name(".django_app_modal.json")

image = (modal.Image.debian_slim(python_version="3.13")
         .pip_install("django>=6.0,<7", "django-tasks-db", "django-oauth-toolkit>=3.4")
         .add_local_dir(REPO / "src" / "micromcp", "/root/lib/micromcp")
         .add_local_dir(REPO / "tests" / "live" / "django_app_site", "/root/site"))
app = modal.App(APP)


@app.function(image=image, secrets=[modal.Secret.from_name(APP)], timeout=900,
              min_containers=1, max_containers=1)
@modal.concurrent(max_inputs=100)
@modal.asgi_app()
def web():
    paths = ["/root/lib", "/root/site"]
    sys.path[:0] = paths
    os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    os.environ["DJANGO_SETTINGS_MODULE"] = "mcpsite.settings"
    os.environ["DJANGO_DB_PATH"] = "/tmp/site.sqlite3"
    if not os.environ.get("SITE_BASE_URL"):
        # The address clients reach this function at: the OAuth documents
        # must name it, and Django accepts no other Host.
        os.environ["SITE_BASE_URL"] = modal.Function.from_name(APP, "web").get_web_url()

    def manage(*args):
        subprocess.run([sys.executable, "/root/site/manage.py", *args], check=True)

    manage("migrate", "-v", "0")
    manage("adduser", "alice", "--password-env", "PASSWORD_ALICE",
           "--permission", "auth.view_user")
    manage("adduser", "bob", "--password-env", "PASSWORD_BOB")
    # The queue worker, as a process of its own: task tools run there.
    subprocess.Popen([sys.executable, "/root/site/manage.py", "db_worker"])

    from mcpsite.asgi import application
    return application


def _secret():
    """Generate the site's secrets once, keep them in a git-ignored file (the
    passwords are needed to sign in), and store them as the Modal Secret."""
    import json
    import secrets
    if not SECRETS_FILE.exists():
        SECRETS_FILE.touch(0o600)
        SECRETS_FILE.write_text(json.dumps({k: secrets.token_urlsafe(n) for k, n in (
            ("DJANGO_SECRET_KEY", 48), ("PASSWORD_ALICE", 18), ("PASSWORD_BOB", 18))}, indent=2))
    subprocess.run(["modal", "secret", "create", APP, "--from-json", str(SECRETS_FILE),
                    "--force"], check=True)
    print(f"stored Modal Secret {APP!r}; the passwords are in {SECRETS_FILE}")


if __name__ == "__main__":
    if sys.argv[1:] == ["secret"]:
        _secret()
    else:
        sys.exit(__doc__)
