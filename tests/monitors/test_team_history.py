"""Every write of a monitor's team leaves one open period with that team, whatever
the code that writes it: the services, team deletion, the previous release, a
hand-written UPDATE (docs/adr/0055). Moving through the API: test_moving_monitors.py."""

from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from core.db import database_clock, violated_constraint
from monitors.models import Monitor, MonitorTeamPeriod
from orgs import services as orgs
from tests.conftest import create_monitor, create_team

pytestmark = pytest.mark.django_db


def periods(monitor: Monitor) -> list[tuple[int | None, bool]]:
    """(team id, still open) of each period of the monitor, oldest first."""
    return [
        (p.team_id, p.until is None)
        for p in MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).order_by(
            "since", "pk"
        )
    ]


def test_a_new_monitor_opens_a_period_in_its_team(team):
    before = database_clock()

    monitor = create_monitor(team=team)

    (period,) = MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk)
    assert (period.team_id, period.until) == (team.pk, None)
    assert before <= period.since <= database_clock()


def test_a_monitor_at_organization_level_has_a_period_with_no_team():
    monitor = create_monitor()

    assert periods(monitor) == [(None, True)]


def test_moving_closes_the_period_and_opens_the_next_at_the_same_moment(api, team):
    monitor = create_monitor(team=team)

    api.put(f"/monitors/{monitor.pk}/team/", {"team_id": None}, format="json")

    assert periods(monitor) == [(team.pk, False), (None, True)]
    closed, opened = MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).order_by(
        "since"
    )
    assert closed.until == opened.since


def test_moving_twice_keeps_every_period_in_order(api, team):
    payroll = create_team("Payroll")
    monitor = create_monitor()

    for team_id in (team.pk, payroll.pk, None):
        api.put(f"/monitors/{monitor.pk}/team/", {"team_id": team_id}, format="json")

    assert periods(monitor) == [
        (None, False),
        (team.pk, False),
        (payroll.pk, False),
        (None, True),
    ]


def test_the_same_team_again_writes_no_period(api, team):
    monitor = create_monitor(team=team)

    api.put(f"/monitors/{monitor.pk}/team/", {"team_id": team.pk}, format="json")
    Monitor.objects.filter(pk=monitor.pk).update(team=team, name="renamed")

    assert periods(monitor) == [(team.pk, True)]


def test_other_changes_to_the_monitor_write_no_period(api, team):
    monitor = create_monitor(team=team)

    api.patch(f"/monitors/{monitor.pk}/", {"interval_s": 120}, format="json")
    api.delete(f"/monitors/{monitor.pk}/")

    assert periods(monitor) == [(team.pk, True)]


def test_deleting_a_team_moves_its_deleted_monitors_out_with_a_period_each(api, team):
    monitor = create_monitor(team=team)
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7)
    )

    assert api.delete(f"/teams/{team.pk}/").status_code == 204

    assert periods(monitor) == [(team.pk, False), (None, True)]


def test_a_write_outside_the_services_is_recorded_too(team):
    """As the previous release writes, or anyone at a psql prompt."""
    monitor = create_monitor()

    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE monitors SET team_id = %s WHERE id = %s", [team.pk, monitor.pk]
        )

    assert periods(monitor) == [(None, False), (team.pk, True)]


def test_a_second_open_period_is_refused_by_name(team):
    monitor = create_monitor(team=team)

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        MonitorTeamPeriod.objects.create(
            monitor_id=monitor.pk, team_id=None, since=timezone.now()
        )

    assert violated_constraint(refused.value) == "uq_monitor_team_open"


def test_a_period_cannot_end_before_it_starts():
    now = timezone.now()

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        MonitorTeamPeriod.objects.create(
            monitor_id=1, since=now, until=now - timedelta(seconds=1)
        )

    assert violated_constraint(refused.value) == "ck_monitor_team_period"


def test_periods_outlive_the_monitor_row(team):
    """The purge (docs/adr/0048) deletes the row; the history of its team stays."""
    monitor = create_monitor(team=team)
    pk = monitor.pk

    Monitor.all_objects.filter(pk=pk).delete()

    assert MonitorTeamPeriod.objects.filter(monitor_id=pk).count() == 1


def test_a_new_organization_records_periods_too():
    """Its schema is cloned from the template: the trigger comes with it."""
    org = orgs.create_organization("Initech", "initech", by="test")

    with org:
        team = create_team("Ops")
        monitor = create_monitor(contact=None, team=team)
        Monitor.objects.filter(pk=monitor.pk).update(team=None)

        assert periods(monitor) == [(team.pk, False), (None, True)]
