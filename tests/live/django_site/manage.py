"""`python manage.py migrate` creates the queue's tables; `python manage.py
db_worker` runs the queued jobs."""
import os
import sys

from django.core.management import execute_from_command_line

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "settings")
execute_from_command_line(sys.argv)
