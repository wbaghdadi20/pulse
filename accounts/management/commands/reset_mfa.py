from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from accounts import enrolment
from accounts.errors import NoAccountToRecover, NoSecondFactor
from accounts.management.commands._operator import one_line, ran_by


class Command(BaseCommand):
    help = (
        "For a person who lost their second factor, once acksession has checked it "
        "is them: removes the factor and its recovery codes and ends every session "
        "of the account. They set up a new one at their next change. No undo."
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
            email, ended = enrolment.reset_by_operator(
                options["email"], operator, login
            )
        except NoAccountToRecover as exc:
            raise CommandError(str(exc)) from exc
        except NoSecondFactor as exc:
            raise CommandError("This account has no second factor.") from exc
        self.stdout.write(f"Second factor reset for {email}; sessions ended: {ended}")
