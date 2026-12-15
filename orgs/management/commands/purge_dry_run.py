from typing import Any

from django.core.management.base import BaseCommand

from orgs import purge


class Command(BaseCommand):
    help = (
        "What the purge would do now, one line per object, in every organization. "
        "Reads only, takes no lock."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        lines = purge.dry_run()
        for line in lines:
            self.stdout.write(line)
        self.stdout.write(f"{len(lines)} objects past their purge_after")
