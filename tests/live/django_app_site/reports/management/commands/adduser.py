"""`manage.py adduser NAME --password-env VAR [--permission app.codename ...]`:
create a user (or reset its password) whose password is read from an
environment variable, so it never appears on a command line or in a file.
Prints the user's primary key."""
import os

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create a user whose password is read from an environment variable."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--password-env", required=True,
                            help="the environment variable holding the password")
        parser.add_argument("--permission", action="append", default=[],
                            help="app_label.codename; repeatable")

    def handle(self, username, password_env, permission, **options):
        password = os.environ.get(password_env)
        if not password:
            raise CommandError(f"${password_env} is not set")
        User = get_user_model()
        user, _ = User.objects.get_or_create(username=username)
        user.set_password(password)
        user.save()
        for name in permission:
            app_label, _, codename = name.partition(".")
            try:
                user.user_permissions.add(Permission.objects.get(
                    content_type__app_label=app_label, codename=codename))
            except Permission.DoesNotExist:
                raise CommandError(f"no permission {name!r}") from None
        self.stdout.write(str(user.pk))
