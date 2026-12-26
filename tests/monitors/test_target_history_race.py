"""A change of target against another write of the same monitor or team, on two
connections: the second waits for the first's row lock. The rows are committed for
the other connection to see them: the fixtures clean up."""

from collections.abc import Iterator
from datetime import UTC, date, timedelta
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from accounts.models import User
from core.db import database_clock
from monitors import daily
from monitors.models import MonitorTargetVersion
from orgs.models import Membership
from teams.models import TeamTargetVersion
from tests.conftest import (
    client_for,
    create_monitor,
    create_team,
    delete_with_events,
    membership_of,
)
from tests.monitors.test_target_history import MONITOR, TEAM, Kind, each_kind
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


def change(client: APIClient, kind: Kind, pk: int, target: str) -> int:
    response = client.patch(
        f"/{kind.path}/{pk}/", {"availability_target": target}, format="json"
    )
    return int(response.status_code)


def delete(client: APIClient, kind: Kind, pk: int) -> int:
    return int(client.delete(f"/{kind.path}/{pk}/").status_code)


def create(kind: Kind) -> int:
    row = create_monitor(None) if kind is MONITOR else create_team()
    return row.pk


def tomorrow() -> date:
    return database_clock().astimezone(UTC).date() + timedelta(days=1)


@each_kind
def test_of_two_changes_at_once_the_later_one_is_the_only_version(two_admins, kind):
    one, other = two_admins
    pk = create(kind)

    answer = while_the_first_holds(
        lambda: change(one, kind, pk, "99.9"), lambda: change(other, kind, pk, "99.5")
    )

    assert answer == 200
    assert kind.history(pk) == [(tomorrow(), Decimal("99.5"))]


@each_kind
def test_a_change_waiting_for_a_deletion_is_a_404_and_writes_no_version(
    two_admins, kind
):
    one, other = two_admins
    pk = create(kind)

    answer = while_the_first_holds(
        lambda: delete(one, kind, pk), lambda: change(other, kind, pk, "99.9")
    )

    assert answer == 404
    assert kind.history(pk) == []


@each_kind
def test_a_deletion_waiting_for_a_change_leaves_its_version(two_admins, kind):
    one, other = two_admins
    pk = create(kind)

    answer = while_the_first_holds(
        lambda: change(one, kind, pk, "99.9"), lambda: delete(other, kind, pk)
    )

    assert answer == 204
    assert kind.history(pk) == [(tomorrow(), Decimal("99.9"))]


def test_the_hourly_job_does_not_wait_for_a_creation_nor_delete_its_version(committed):
    """It sees neither the new rows nor their versions."""

    def forget() -> None:
        with committed:
            daily.forget_days()

    def create_both() -> None:
        monitor = create_monitor(None)
        MONITOR.keep(monitor.pk, tomorrow(), "99.9")
        TEAM.keep(create_team().pk, tomorrow(), "99.9")

    while_the_first_holds(create_both, forget, second_waits=False)

    assert MonitorTargetVersion.objects.count() == 1
    assert TeamTargetVersion.objects.count() == 1
