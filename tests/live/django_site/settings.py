"""A minimal Django project whose only job is to run micromcp's task tools on
a real queue: Django 6.0's Tasks framework with the database backend from
django-tasks-db, so jobs are rows in the site's database and `manage.py
db_worker` runs them.

Configured from the environment, as a deployment would be:
  DJANGO_SECRET_KEY  DjangoTasks signs task IDs with it, so every web worker
                     must have the same one (32+ bytes; Django's are 50)
  DJANGO_DB_PATH     the SQLite file shared by the web workers and db_worker
"""
import os

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = False
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
ROOT_URLCONF = "urls"
WSGI_APPLICATION = "wsgi.application"

# The queue's tables (and its db_worker command). Nothing else is needed:
# micromcp brings no models, templates, or static files.
INSTALLED_APPS = ["django_tasks_db"]
# Names the answering worker in a header; only the suite needs it.
MIDDLEWARE = ["served_by.middleware"]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ["DJANGO_DB_PATH"],
        "OPTIONS": {
            # Several processes write to one SQLite file: WAL lets readers
            # proceed during a write, IMMEDIATE takes the write lock at the
            # start of a transaction instead of failing to upgrade to it
            # midway, and the timeout waits for a lock rather than raising
            # "database is locked" at once.
            "init_command": "PRAGMA journal_mode=WAL;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        },
    }
}

# A backend that can read a result back by ID, which DjangoTasks needs to
# answer tasks/get; with Django's own immediate backend every call runs inline.
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}

USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
