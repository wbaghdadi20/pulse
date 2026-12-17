from typing import Any

from django.core.management.base import BaseCommand, CommandError

from orgs import purge


class Command(BaseCommand):
    help = (
        "Purge now what was deleted and is past its purge_after, organizations "
        "first, and release the slugs whose hold is over, as the daily job does. "
        "No undo: restore from a backup."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        summary = purge.run()
        self.stdout.write(summary.line())
        if summary.failed:
            raise CommandError(f"purge failed for {'; '.join(summary.failed)}")
