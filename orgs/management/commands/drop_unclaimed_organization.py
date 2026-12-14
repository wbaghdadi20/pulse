from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts.management.commands._operator import add_operator_options
from orgs import onboarding
from orgs.management.commands._onboarding import refusals, who


class Command(BaseCommand):
    help = (
        "What dropping an organization nobody ever joined removes: its schema, its "
        "invitations and its row. With --confirm, drops it."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("slug")
        parser.add_argument("--confirm", action="store_true", help="Drop it.")
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        with refusals():
            plan = onboarding.drop_unclaimed(
                options["slug"], confirm=options["confirm"], **who(options)
            )
        if plan.dropped:
            self.stdout.write(
                f"Dropped {plan.slug}. Wait 5 minutes before creating it again "
                "under the same slug."
            )
            return
        self.stdout.write(
            f"Would drop {plan.slug} (public id {plan.public_id}), its schema "
            f"{plan.schema_name} and {plan.invites} invitations."
        )
