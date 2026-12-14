from typing import Any

from django.core.management.base import BaseCommand, CommandError

from orgs import sealed


class Command(BaseCommand):
    help = (
        "Open every secret kept, in public and every organization, with the "
        "configured keys, and count those that do not open. Reads only."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        ok = failing = 0
        for place in sealed.places():
            result = sealed.check(place)
            ok += result.ok
            failing += result.failing
            self.stdout.write(
                f"{place.label}: ok {result.ok}, failing {result.failing}"
            )
            for failure in result.failures:
                self.stdout.write(f"{place.label}: failing {failure}")
        self.stdout.write(f"total: ok {ok}, failing {failing}")
        if failing:
            raise CommandError(
                f"{failing} secrets open with no configured key. Is PULSE_SECRETS_KEY "
                "the key of this database (docs/RESTORE.md)?"
            )
