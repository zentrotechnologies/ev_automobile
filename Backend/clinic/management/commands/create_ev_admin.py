from getpass import getpass

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from User.serializers import Member


class Command(BaseCommand):
    help = "Create a dealership API administrator using a hidden password prompt"

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("mobileNumber")
        parser.add_argument("Username")

    def handle(self, *args, **options):
        password = getpass("Password: ")
        if password != getpass("Confirm password: "):
            raise CommandError("Passwords did not match")
        try:
            validate_password(password)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages))
        form = Member(data={**options, "password": password, "userRole": "admin"})
        if not form.is_valid():
            raise CommandError(str(form.errors))
        form.save()
        self.stdout.write("Administrator created")
