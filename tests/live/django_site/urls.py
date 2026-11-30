"""micromcp mounted in the Django site, at /mcp."""
from django.urls import path
from jobs import mcp

from micromcp import Server, django_view

# No `tasks=` store: every task tool runs on DjangoTasks, which keeps nothing
# in the web worker (the task ID is a signed token). task_poll is the
# pollIntervalMs clients are told to use; short, for the suite.
urlpatterns = [path("mcp", django_view(Server(mcp, task_poll=0.2)))]
