import os
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts import services
from accounts.management.commands._operator import one_line, ran_by


class Command(BaseCommand):
    help = (
        "End every open session: each token of it answers 401 from its next "
        "request, and everyone logs in again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--operator",
            help="Your name, for the operator log; by default PULSE_OPERATOR, "
            "else the login.",
        )
        parser.add_argument(
            "--ran-by",
            help="The login that ran it; by default PULSE_RAN_BY, else this "
            "process's user.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        login = ran_by(options["ran_by"])
        operator = options["operator"]
        if operator is None:
            operator = os.environ.get("PULSE_OPERATOR", "").strip() or login
        operator = one_line("--operator", operator)
        ended = services.end_every_session(operator, login)
        self.stdout.write(f"Sessions ended: {ended}")
