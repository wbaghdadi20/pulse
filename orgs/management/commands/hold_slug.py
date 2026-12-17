from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts.management.commands._operator import add_operator_options, one_line
from orgs import slug_holds
from orgs.management.commands._onboarding import refusals, who


class Command(BaseCommand):
    help = (
        "Hold an organization's slug for ever, whatever state it is in: after its "
        "purge the slug is never released to anyone else."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("slug")
        parser.add_argument(
            "--reason", required=True, help="Why, for the operator log; one line."
        )
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        reason = one_line("--reason", options["reason"])
        with refusals():
            held = slug_holds.hold(options["slug"], reason=reason, **who(options))
        already = "" if held.new else " already"
        self.stdout.write(f"{held.slug} ({held.public_id}) is held for ever{already}.")
