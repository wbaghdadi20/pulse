from typing import Any

from django.core.management.base import BaseCommand, CommandError

from notifications import services
from orgs.tenancy import current_organization, tried_in_each_organization


class Command(BaseCommand):
    help = (
        "The organizations with no active destination, whose alerts reach nobody: "
        "slug, public id and how many inactive destinations each has. Deleted "
        "organizations are left out. One that cannot be read is named, and the "
        "command then fails: its list is incomplete. Changes nothing."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        found, unread = tried_in_each_organization("without_destination", _without)
        without = [line for line in found if line is not None]
        for line in without:
            self.stdout.write(line)
        for org in unread:
            self.stdout.write(f"{org.slug} {org.public_id}: could not be read")
        total = len(found) + len(unread)
        summary = f"{len(without)} of {total} organizations have no active destination"
        if unread:
            summary += f", {len(unread)} could not be read"
        self.stdout.write(summary)
        if unread:
            raise CommandError(
                "The list is incomplete: the lines without_destination failed, above, "
                "say why each organization could not be read"
            )


def _without() -> str | None:
    """Never a destination's name, which can be a person's."""
    if services.has_active_destination():
        return None
    org = current_organization()
    inactive = services.list_destinations().count()
    state = f"{inactive} inactive" if inactive else "no destination"
    return f"{org.slug} {org.public_id}: {state}"
