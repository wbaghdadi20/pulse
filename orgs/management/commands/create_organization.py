from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts.management.commands._operator import add_operator_options
from orgs import onboarding
from orgs.management.commands._onboarding import refusals, who, write_invitation


class Command(BaseCommand):
    help = (
        "Create an organization with no member, and its owner's invitation: mailed "
        "to the owner when Pulse sends mail, otherwise its token printed, shown "
        "once: hand it to the owner, who signs up or accepts with it."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("slug", help="In every URL of the organization; fixed.")
        parser.add_argument("--name", required=True, help="The organization's name.")
        parser.add_argument(
            "--owner", required=True, help="The email of its first owner."
        )
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        with refusals():
            made = onboarding.create_with_owner_invite(
                options["name"], options["slug"], options["owner"], **who(options)
            )
        org = made.organization
        self.stdout.write(
            f"Organization {org.slug} created, public id {org.public_id}."
        )
        write_invitation(self.stdout.write, made.invite)
