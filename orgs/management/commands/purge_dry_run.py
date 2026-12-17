from typing import Any

from django.core.management.base import BaseCommand

from orgs import purge


class Command(BaseCommand):
    help = (
        "What the purge would do now, one line per object: deleted organizations, "
        "slugs due for release, and what is due in every organization. Reads only, "
        "takes no lock."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        found = purge.dry_run()
        for line in found.lines:
            self.stdout.write(line)
        self.stdout.write(found.total())
