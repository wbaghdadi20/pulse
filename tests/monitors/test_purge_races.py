"""A monitor purged while something else holds or wants it, on two connections, in
each order (docs/adr/0059). The first holds its locks until the second waits for
one of them, or has ended; there is no test transaction: the fixtures clean up."""

import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from core.db import database_clock
from monitors import purge, services
from monitors.models import Monitor, PurgedMonitor
from orgs.policy import Actor, SecondFactor
from orgs.purge import Gone, Purged
from teams import services as teams
from teams.models import Team
from tests.conftest import client_for, create_team
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.teams.test_team_delete_race import while_the_first_holds


@pytest.fixture
def due(scene: Scene) -> Scene:  # noqa: F811
    days_stored()
    scene.delete()
    deleted(scene.monitor)
    return scene


def restore_as_owner(it: Scene) -> Any:
    assert it.owner.user is not None
    return client_for(it.owner.user).post(f"/monitors/{it.monitor.pk}/restore/")


def test_a_restore_during_the_purge_is_a_404(due):
    second = while_the_first_holds(
        lambda: purge.purge(due.monitor.pk),
        lambda: restore_as_owner(due),
        second_waits=False,
    )

    assert second.status_code == 404
    assert not Monitor.all_objects.filter(pk=due.monitor.pk).exists()


def test_a_monitor_someone_holds_is_skipped_without_waiting_then_purged(due):
    def hold() -> None:
        Monitor.all_objects.select_for_update(no_key=True).get(pk=due.monitor.pk)

    second = while_the_first_holds(
        hold, due.in_org(lambda: purge.purge(due.monitor.pk)), second_waits=False
    )

    assert second == Gone()
    assert isinstance(purge.purge(due.monitor.pk), Purged)


def test_a_restore_that_locked_it_before_purge_after_keeps_it(scene):  # noqa: F811
    """The boundary: the restore locks it just before purge_after, the purge comes
    just after, while the restore's transaction is still open."""
    days_stored()
    scene.delete()
    Monitor.all_objects.filter(pk=scene.monitor.pk).update(
        purge_after=database_clock() + timedelta(seconds=1)
    )

    def restore_then_hold_past_purge_after() -> None:
        services.restore_monitor(
            Actor.of(scene.owner, SecondFactor.PROVEN), scene.monitor.pk
        )
        time.sleep(1.2)

    second = while_the_first_holds(
        restore_then_hold_past_purge_after,
        scene.in_org(lambda: purge.purge(scene.monitor.pk)),
        second_waits=False,
    )

    assert second == Gone()
    assert purge.purge(scene.monitor.pk) == Gone()
    assert Monitor.objects.filter(pk=scene.monitor.pk).exists()


def test_two_purges_at_once_purge_it_once(due):
    second = while_the_first_holds(
        lambda: purge.purge(due.monitor.pk),
        due.in_org(lambda: purge.purge(due.monitor.pk)),
        second_waits=False,
    )

    assert second == Gone()
    assert PurgedMonitor.objects.filter(pk=due.monitor.pk).count() == 1


@pytest.fixture
def due_in_team(scene: Scene) -> Iterator[tuple[Scene, Team]]:  # noqa: F811
    team = create_team("race-team")
    Monitor.objects.filter(pk=scene.monitor.pk).update(team=team)
    days_stored()
    scene.delete()
    deleted(scene.monitor)
    yield scene, team


def test_a_team_deleted_during_the_purge_waits_then_finds_it_gone(due_in_team):
    it, team = due_in_team

    def delete_team() -> None:
        teams.delete_team(Actor.of(it.owner, SecondFactor.PROVEN), team.pk)

    while_the_first_holds(lambda: purge.purge(it.monitor.pk), it.in_org(delete_team))

    assert not Team.objects.filter(pk=team.pk).exists()
    assert PurgedMonitor.objects.get(pk=it.monitor.pk).team_id == team.pk


def test_a_purge_during_a_team_deletion_skips_it_then_purges_it(due_in_team):
    it, team = due_in_team

    second = while_the_first_holds(
        lambda: teams.delete_team(Actor.of(it.owner, SecondFactor.PROVEN), team.pk),
        it.in_org(lambda: purge.purge(it.monitor.pk)),
        second_waits=False,
    )

    assert second == Gone()
    assert isinstance(purge.purge(it.monitor.pk), Purged)
    assert PurgedMonitor.objects.get(pk=it.monitor.pk).team_id is None
