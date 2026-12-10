import getpass
from datetime import UTC
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from accounts import recovery
from accounts.errors import NoAccountToRecover
from accounts.models import RECOVERY_PROOF_ATTEMPTS, User

NAME_MAX_LENGTH = 100


class Command(BaseCommand):
    help = (
        "For a person kept out of /login by wrong passwords on their email, once "
        "verified: prints a proof that, with their password, logs them in once "
        "within 15 minutes. With --end, ends their live proof instead."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("email")
        parser.add_argument(
            "--operator", required=True, help="Your name, for the log line."
        )
        parser.add_argument(
            "--ran-by", help="The login that ran it; by default this process's user."
        )
        parser.add_argument(
            "--end", action="store_true", help="End the live proof; issue none."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        operator = _one_line("--operator", options["operator"])
        ran_by = options["ran_by"]
        ran_by = _one_line("--ran-by", getpass.getuser() if ran_by is None else ran_by)
        email = User.objects.normalize_email(options["email"])
        try:
            if options["end"]:
                ended = recovery.end(email, operator, ran_by)
                self.stdout.write(f"Recovery proofs ended: {ended}")
                return
            issued = recovery.issue(email, operator, ran_by)
        except NoAccountToRecover as exc:
            raise CommandError(str(exc)) from exc
        until = issued.expires_at.astimezone(UTC)
        self.stdout.write(
            f"Recovery proof for {email}, valid until {until:%Y-%m-%d %H:%M} UTC, "
            f"for one login and at most {RECOVERY_PROOF_ATTEMPTS} passwords:\n"
            f"{issued.proof}"
        )


def _one_line(option: str, value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= NAME_MAX_LENGTH or not value.isprintable():
        raise CommandError(f"{option}: 1 to {NAME_MAX_LENGTH} characters, on one line.")
    return value
