"""Which destinations hear that an incident opened. Every usable destination of the
organization, until routes choose among them. Endings go to those told the opening
(notifications.services.notify_ending), so only the opening is routed here."""

from notifications.models import Destination, Scope

from .models import Incident


def destinations_for(incident: Incident) -> list[int]:
    return list(
        Destination.objects.usable()
        .filter(scope=Scope.ORGANIZATION)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
