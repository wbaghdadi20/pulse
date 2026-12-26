"""Two writes of one monitor at once, on two connections: the second waits for the
first's row lock, then the trigger closes the period the first opened. The rows are
committed for the other connection to see them: the fixtures clean up."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.db import connection, transaction
from rest_framework.test import APIClient

from accounts.models import User
from core.db import database_clock
from monitors import intervals
from monitors.models import Monitor, MonitorIntervalPeriod
from orgs.models import Membership
from tests.conftest import client_for, create_monitor, delete_with_events, membership_of
from tests.monitors.test_interval_history import history, set_interval, shown
from tests.teams.test_team_delete_race import while_the_first_holds


@pytest.fixture
def two_admins(committed) -> Iterator[tuple[APIClient, APIClient]]:
    """An admin's two sessions."""
    user = User.objects.create_user("race-admin@example.com")
    try:
        membership_of(user, role=Membership.Role.ADMIN)
        yield client_for(user), client_for(user)
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


def change(client: APIClient, monitor: Monitor, seconds: int) -> int:
    response = client.patch(
        f"/monitors/{monitor.pk}/", {"interval_s": seconds}, format="json"
    )
    return int(response.status_code)


def delete(client: APIClient, monitor: Monitor) -> int:
    return int(client.delete(f"/monitors/{monitor.pk}/").status_code)


def test_two_interval_changes_at_once_close_their_periods_in_turn(two_admins):
    one, other = two_admins
    monitor = create_monitor(None, interval_s=60)

    answer = while_the_first_holds(
        lambda: change(one, monitor, 300), lambda: change(other, monitor, 600)
    )

    assert answer == 200
    first, second, third = history(monitor.pk)
    assert shown([first, second, third]) == [(60, False), (300, False), (600, True)]
    assert (first.until, second.until) == (second.since, third.since)


def test_two_raw_updates_at_once_close_their_periods_in_turn(committed):
    """Without the services' row lock: the trigger alone, as the previous release or
    an operator's UPDATE would write."""
    monitor = create_monitor(None, interval_s=60)

    def second_update() -> None:
        with committed:
            set_interval(monitor, 600)

    while_the_first_holds(lambda: set_interval(monitor, 300), second_update)

    first, second, third = history(monitor.pk)
    assert shown([first, second, third]) == [(60, False), (300, False), (600, True)]
    assert (first.until, second.until) == (second.since, third.since)


def test_a_deletion_waiting_for_an_interval_change_closes_the_period_it_opened(
    two_admins,
):
    one, other = two_admins
    monitor = create_monitor(None, interval_s=60)

    answer = while_the_first_holds(
        lambda: change(one, monitor, 300), lambda: delete(other, monitor)
    )

    assert answer == 204
    first, second = history(monitor.pk)
    assert shown([first, second]) == [(60, False), (300, False)]
    assert first.until == second.since
    assert second.until == Monitor.all_objects.get(pk=monitor.pk).deleted_at


def test_an_interval_change_waiting_for_a_deletion_is_a_404_and_opens_nothing(
    two_admins,
):
    one, other = two_admins
    monitor = create_monitor(None, interval_s=60)

    answer = while_the_first_holds(
        lambda: delete(one, monitor), lambda: change(other, monitor, 300)
    )

    assert answer == 404
    (period,) = history(monitor.pk)
    assert period.interval_s == 60
    assert period.until == Monitor.all_objects.get(pk=monitor.pk).deleted_at


def test_a_row_removed_while_its_interval_changes_ends_every_period(committed):
    """v0.2.0 removes the row while this release changes it."""
    monitor = create_monitor(None, interval_s=60)

    def remove() -> None:
        with committed, connection.cursor() as cursor:
            cursor.execute("DELETE FROM monitors WHERE id = %s", [monitor.pk])

    while_the_first_holds(lambda: set_interval(monitor, 300), remove)

    first, second = history(monitor.pk)
    assert shown([first, second]) == [(60, False), (300, False)]
    assert first.until == second.since


def restoring_the_organization() -> None:
    """The part of its restore that writes the periods, deleted a day ago."""
    now = database_clock()
    intervals.resume(now - timedelta(days=1), now)


def monitored_for_a_week() -> Monitor:
    monitor = create_monitor(None, interval_s=60)
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(
        since=database_clock() - timedelta(days=7)
    )
    return monitor


def test_a_row_removed_while_its_organization_is_restored_ends_every_period(committed):
    """v0.2.0 knows no deleted organization: it still serves this one."""
    monitor = monitored_for_a_week()

    def remove() -> None:
        with committed, connection.cursor() as cursor:
            cursor.execute("DELETE FROM monitors WHERE id = %s", [monitor.pk])

    while_the_first_holds(restoring_the_organization, remove)

    assert shown(history(monitor.pk)) == [(60, False), (60, False)]


def test_an_interval_changed_while_its_organization_is_restored_is_recorded(committed):
    monitor = monitored_for_a_week()

    def second_update() -> None:
        with committed:
            set_interval(monitor, 300)

    while_the_first_holds(restoring_the_organization, second_update)

    _, second, third = periods = history(monitor.pk)
    assert shown(periods) == [(60, False), (60, False), (300, True)]
    assert second.until == third.since


def test_a_restore_waits_for_an_interval_change_and_splits_the_period_it_opened(
    committed,
):
    monitor = monitored_for_a_week()

    def restore() -> None:
        with committed, transaction.atomic():
            restoring_the_organization()

    while_the_first_holds(lambda: set_interval(monitor, 300), restore)

    before, during, after = periods = history(monitor.pk)
    assert shown(periods) == [(60, False), (300, False), (300, True)]
    assert before.until == during.since == during.until
