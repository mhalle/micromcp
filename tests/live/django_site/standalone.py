"""micromcp served by uvicorn directly (`uvicorn standalone:app`), with no
Django views, URLs, or request handling: Django is only configured, so that
its Tasks framework, and the db_worker behind it, can be the queue."""
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
django.setup()      # before importing anything that uses Django's settings or models

from jobs import mcp  # noqa: E402
from served_by import asgi  # noqa: E402

from micromcp import ASGIServer  # noqa: E402

# As in urls.py: no `tasks=` store, and a short poll interval for the suite.
app = asgi(ASGIServer(mcp, task_poll=0.2))
