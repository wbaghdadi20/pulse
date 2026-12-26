from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from accounts import deactivation
from accounts.errors import NoSuchAccount, OwnsOrganizations
from accounts.management.commands._operator import one_line, ran_by


class Command(BaseCommand):
    help = (
        "Closes a person's account: nobody can log in to it, its sessions end, and "
        "it leaves every organization. Refused while it owns one that is not "
        "deleted. Run again, it finishes what an earlier run left. No undo."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email")
        parser.add_argument(
            "--operator", required=True, help="Your name, for the operator log."
        )
        parser.add_argument(
            "--ran-by", help="The login that ran it; by default this process's user."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        operator = one_line("--operator", options["operator"])
        login = ran_by(options["ran_by"])
        try:
            done = deactivation.deactivate(options["email"], operator, login)
        except (NoSuchAccount, OwnsOrganizations) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"Deactivated {done.email}; sessions ended: {done.sessions_ended}"
            if done.now
            else f"{done.email} was already deactivated"
        )
        self.stdout.write(f"Left: {', '.join(done.left) or 'no organization'}")
