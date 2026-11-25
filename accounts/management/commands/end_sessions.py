from typing import Any

from django.core.management.base import BaseCommand

from accounts import services


class Command(BaseCommand):
    help = (
        "End every open session: each token of it answers 401 from its next "
        "request, and everyone logs in again."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        ended = services.end_every_session()
        self.stdout.write(f"Sessions ended: {ended}")
