from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from accounts import services
from accounts.management.commands._operator import (
    add_operator_options,
    operator,
    ran_by,
)


class Command(BaseCommand):
    help = (
        "End every open session: each token of it answers 401 from its next "
        "request, and everyone logs in again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        add_operator_options(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        login = ran_by(options["ran_by"])
        ended = services.end_every_session(operator(options["operator"], login), login)
        self.stdout.write(f"Sessions ended: {ended}")
