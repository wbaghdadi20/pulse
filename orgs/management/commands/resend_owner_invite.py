from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts.management.commands._operator import add_operator_options
from orgs import onboarding
from orgs.management.commands._onboarding import refusals, who, write_invitation


class Command(BaseCommand):
    help = (
        "A new owner invitation for an organization nobody has joined yet, for the "
        "same email; the last one stops working. Mailed to the owner when Pulse "
        "sends mail, otherwise its token printed, shown once."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("slug")
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        with refusals():
            new = onboarding.reissue_owner_invite(options["slug"], **who(options))
        write_invitation(self.stdout.write, new)
