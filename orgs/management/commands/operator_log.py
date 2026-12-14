import json
from datetime import UTC, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.core.serializers.json import DjangoJSONEncoder

from orgs.models import OperatorEvent


class Command(BaseCommand):
    help = (
        "The operator log, oldest first: organizations created and dropped, owner "
        "invitations issued, recovery proofs issued and ended, every session ended, "
        "organizations restored."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--org", help="Only this organization's slug, also once it is gone."
        )
        parser.add_argument(
            "--since", help="Only events from this day on, 00:00 UTC: YYYY-MM-DD."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        events = OperatorEvent.objects.order_by("at", "id")
        if options["org"] is not None:
            events = events.filter(organization_slug=options["org"])
        if options["since"] is not None:
            events = events.filter(at__gte=_day(options["since"]))
        for event in events:
            self.stdout.write(_line(event))


def _day(given: str) -> datetime:
    try:
        day = datetime.strptime(given, "%Y-%m-%d")
    except ValueError:
        raise CommandError(f"--since {given!r}: a day as YYYY-MM-DD") from None
    return day.replace(tzinfo=UTC)


def _line(event: OperatorEvent) -> str:
    changes = json.dumps(
        event.changes, cls=DjangoJSONEncoder, separators=(",", ":"), sort_keys=True
    )
    return (
        f"{event.at.astimezone(UTC).isoformat()}  {event.action}  "
        f"{event.organization_slug or '-'}  actor={event.actor} "
        f"ran_by={event.ran_by}  request={event.request_id}  {changes}"
    )
