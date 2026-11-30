"""`python manage.py migrate`, `python manage.py db_worker`, `python manage.py
adduser ...`: the usual Django commands for this project."""
import os
import sys

from django.core.management import execute_from_command_line

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mcpsite.settings")
execute_from_command_line(sys.argv)
