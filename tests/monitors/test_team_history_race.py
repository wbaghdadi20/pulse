"""Two moves of one monitor at once, on two connections, through the API and as raw
UPDATEs: the second waits for the first's row lock, then the trigger closes the
period the first opened. The rows are committed for the other connection to see
them: the fixtures clean up."""

from collections.abc import Iterator

import pytest
from django.db import connection
from rest_framework.test import APIClient

from accounts.models import User
from monitors.models import Monitor, MonitorTeamPeriod
from orgs.models import Membership
from teams.models import Team
from tests.conftest import (
    client_for,
    create_monitor,
    create_team,
    delete_with_events,
    membership_of,
)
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


def periods(monitor: Monitor) -> list[MonitorTeamPeriod]:
    return list(
        MonitorTeamPeriod.objects.filter(monitor_id=monitor.pk).order_by("since", "pk")
    )


@pytest.mark.parametrize("second_team", ["Payroll", "Web"])
def test_two_moves_at_once_close_their_periods_in_turn(two_admins, second_team):
    one, other = two_admins
    teams = {name: create_team(name) for name in ("ERP", "Web", "Payroll")}
    erp = teams["ERP"]
    monitor = create_monitor(contact=None, team=erp)

    def move(client: APIClient, team: Team) -> int:
        response = client.put(
            f"/monitors/{monitor.pk}/team/", {"team_id": team.pk}, format="json"
        )
        return int(response.status_code)

    answer = while_the_first_holds(
        lambda: move(one, teams["Web"]),
        lambda: move(other, teams[second_team]),
    )

    assert answer == 200
    found = periods(monitor)
    expected = [erp.pk, teams["Web"].pk]
    if second_team == "Payroll":
        expected.append(teams["Payroll"].pk)
    assert [p.team_id for p in found] == expected
    assert [p.until is None for p in found] == [False] * (len(found) - 1) + [True]
    for closed, opened in zip(found, found[1:], strict=False):
        assert closed.until == opened.since
        assert closed.since <= closed.until


@pytest.mark.parametrize("second_team", ["Payroll", "Web"])
def test_two_raw_updates_at_once_close_their_periods_in_turn(committed, second_team):
    """Without the services' row lock: the trigger alone, as the previous release or
    an operator's UPDATE would write."""
    teams = {name: create_team(name) for name in ("ERP", "Web", "Payroll")}
    monitor = create_monitor(contact=None, team=teams["ERP"])

    def move(team: Team) -> None:
        with committed, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE monitors SET team_id = %s WHERE id = %s", [team.pk, monitor.pk]
            )

    while_the_first_holds(lambda: move(teams["Web"]), lambda: move(teams[second_team]))

    found = periods(monitor)
    expected = [teams["ERP"].pk, teams["Web"].pk]
    if second_team == "Payroll":
        expected.append(teams["Payroll"].pk)
    assert [p.team_id for p in found] == expected
    assert [p.until is None for p in found] == [False] * (len(found) - 1) + [True]
    for closed, opened in zip(found, found[1:], strict=False):
        assert closed.until == opened.since
