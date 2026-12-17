from datetime import UTC
from typing import Any

from django.core.management.base import BaseCommand

from orgs import slug_holds


class Command(BaseCommand):
    help = (
        "Every slug held and not released: slug, public id, state (active, deleted, "
        "purged), and until when. Changes nothing."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        held = slug_holds.holds()
        if not held:
            self.stdout.write("No slug is held.")
        for hold in held:
            until = (
                "for ever"
                if hold.for_ever
                else f"until {hold.until.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
            )
            self.stdout.write(f"{hold.slug} {hold.public_id} {hold.state} {until}")
