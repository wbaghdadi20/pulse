"""Routes on two connections (docs/adr/0070): an opening reads its monitor as it is
once locked, and two purges that meet at one route neither deadlock nor leave it half
done. The scene and its cleaning up: test_soft_delete_races."""

import pytest

from core.db import database_clock
from monitors import incident_rules
from monitors import purge as monitor_purge
from monitors.models import AlertRoute, Monitor, Severity
from notifications import purge as destination_purge
from notifications.models import Delivery, Destination
from orgs.purge import Purged
from tests.conftest import create_destination, create_route, create_team
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.notifications.test_purge_destinations import past_purge_after
from tests.teams.test_team_delete_race import while_the_first_holds


def test_an_opening_waits_for_a_move_then_goes_to_the_new_team(scene: Scene):  # noqa: F811
    AlertRoute.objects.all().delete()
    new = create_team(name="new")
    create_route(create_destination("old", routed=False), min_severity=30)
    create_route(create_destination("new", routed=False), team=new)

    def move() -> None:
        Monitor.objects.filter(pk=scene.monitor.pk).update(
            team=new, severity=Severity.WARNING
        )

    incident = while_the_first_holds(
        move, scene.in_org(lambda: incident_rules.open_incident_for(scene.monitor))
    )

    assert incident.severity == Severity.WARNING
    assert [d.destination.name for d in Delivery.objects.all()] == ["new"]


@pytest.mark.parametrize("monitor_first", [True, False], ids=["monitor", "destination"])
def test_two_purges_that_meet_at_one_route_both_end(scene: Scene, monitor_first):  # noqa: F811
    days_stored()
    monitor = deleted(scene.monitor)
    destination = past_purge_after(create_destination("erp", routed=False))
    route = create_route(destination, monitor=monitor)
    before = database_clock()

    def of_monitor() -> object:
        return monitor_purge.purge(monitor.pk)

    def of_destination() -> object:
        return destination_purge.purge(destination.pk)

    first, second = (
        (of_monitor, of_destination) if monitor_first else (of_destination, of_monitor)
    )

    assert isinstance(while_the_first_holds(first, scene.in_org(second)), Purged)

    route.refresh_from_db()
    assert (route.monitor_id, route.enabled, route.disabled_reason) == (
        None,
        False,
        "target_purged",
    )
    assert not Monitor.all_objects.filter(pk=monitor.pk).exists()
    emptied = Destination.objects.get(pk=destination.pk)
    assert emptied.purged_at is not None and emptied.purged_at > before
