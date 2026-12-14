import os
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from accounts.management.commands._operator import one_line, ran_by
from orgs import sealed


class Command(BaseCommand):
    help = (
        "Seal again with PULSE_SECRETS_KEY every secret kept under another key, in "
        "public and then every organization, oldest first. Run it after a key change, "
        "with the old key in PULSE_SECRETS_KEY_PREVIOUS; safe to run again."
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
        failing = lock_waits = 0
        for place in sealed.places():
            result = sealed.reencrypt(place, operator=operator, ran_by=login)
            failing += result.failing
            lock_waits += result.lock_waits
            self.stdout.write(f"{place.label}: reencrypted {result.moved}")
        remaining = sealed.remaining_under_another_key()
        self.stdout.write(f"remaining under another key: {remaining}")
        if failing:
            raise CommandError(
                f"{failing} secrets open with no configured key: the log names each. "
                "Set the key they were sealed with in PULSE_SECRETS_KEY_PREVIOUS and "
                "run it again, or enter those destinations again."
            )
        if lock_waits:
            raise CommandError(
                f"{lock_waits} batches waited too long for a row lock: run it again."
            )
