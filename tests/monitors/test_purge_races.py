"""A monitor purged while something else holds or wants it, on two connections, in
each order (docs/adr/0059): its delivery history ends whole or stripped, never a
mix. The first holds its locks until the second waits for one of them, or has
ended; there is no test transaction: the fixtures clean up."""

import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from core.db import database_clock
from monitors import alerting, purge, services
from monitors.models import Alert, Incident, Monitor, PurgedMonitor
from notifications import deliveries
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Notification,
)
from notifications.strategies import Outcome
from orgs.policy import Actor, SecondFactor
from orgs.purge import DELIVERIES_IN_FLIGHT, Gone, Purged, Waiting
from teams import services as teams
from teams.models import Team
from tests.conftest import client_for, create_team
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.teams.test_team_delete_race import while_the_first_holds


def alerted(it: Scene) -> Delivery:
    """An incident opened on its monitor, its alert's delivery to on-call."""
    incident = Incident.objects.create(
        monitor=it.monitor,
        cause="timeout",
        opened_at=database_clock() - timedelta(hours=1),
    )
    alerting.queue_alert(incident, Alert.Kind.OPENED)
    return Delivery.objects.get()


def history() -> set[str]:
    """Whole, stripped, or both: what its notifications are."""
    return {
        "stripped" if note.content_purged_at else "whole"
        for note in Notification.objects.all()
    }


@pytest.fixture
def due(scene: Scene) -> Scene:  # noqa: F811
    days_stored()
    alerted(scene)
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
    assert history() == {"stripped"}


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
    alerted(scene)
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
    assert history() == {"whole"}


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


# --- a worker's attempt ------------------------------------------------------------------


@pytest.fixture
def claimed(scene: Scene) -> tuple[Scene, deliveries.Claimed]:  # noqa: F811
    """Its alert's delivery claimed by a worker that has not recorded yet; the
    monitor deleted and past its purge_after."""
    days_stored()
    delivery = alerted(scene)
    taken = deliveries.claim(scene.org, delivery.pk)
    assert isinstance(taken, deliveries.Claimed)
    scene.delete()
    deleted(scene.monitor)
    return scene, taken


SENT = Outcome(AttemptOutcome.SENT, status_code=200)


def test_a_purge_waits_for_a_worker_recording_then_strips_what_it_wrote(claimed):
    it, taken = claimed

    second = while_the_first_holds(
        lambda: deliveries.record(taken, SENT, 40),
        it.in_org(lambda: purge.purge(it.monitor.pk)),
    )

    assert isinstance(second, Purged)
    delivery = Delivery.objects.get(pk=taken.delivery.pk)
    assert (delivery.status, delivery.last_status_code) == ("sent", 200)
    assert history() == {"stripped"}


def test_a_late_result_waits_for_the_purge_then_changes_nothing(claimed):
    it, taken = claimed
    Delivery.objects.filter(pk=taken.delivery.pk).update(
        lease_expires_at=database_clock() - timedelta(seconds=1)
    )

    second = while_the_first_holds(
        lambda: purge.purge(it.monitor.pk),
        it.in_org(lambda: deliveries.record(taken, SENT, 40)),
    )

    assert second is None
    delivery = Delivery.objects.get(pk=taken.delivery.pk)
    assert (delivery.status, delivery.reason, delivery.last_error) == (
        "skipped",
        "monitor_deleted",
        "",
    )
    attempt = DeliveryAttempt.objects.get(delivery=delivery)
    assert (attempt.outcome, attempt.status_code, attempt.error) == (
        AttemptOutcome.LEASE_LOST,
        None,
        "",
    )
    assert history() == {"stripped"}


def test_a_worker_under_its_lease_holds_the_purge(claimed):
    it, taken = claimed

    assert purge.purge(it.monitor.pk) == Waiting(DELIVERIES_IN_FLIGHT)

    assert Delivery.objects.get(pk=taken.delivery.pk).status == DeliveryStatus.SENDING
    assert history() == {"whole"}
