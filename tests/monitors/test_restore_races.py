"""A deleted monitor restored while something else races it, on two connections, in
each order (docs/adr/0048). The first holds its locks until the second waits for
one of them; there is no test transaction: the fixtures clean up."""

from collections.abc import Iterator
from typing import Any

import pytest

from accounts.models import User
from monitors import services
from monitors.models import Monitor
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from teams import services as teams
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_team,
    delete_with_events,
    membership_of,
)
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.teams.test_team_delete_race import while_the_first_holds

LEAD = "race-lead@example.com"


def restore(it: Scene) -> None:
    services.restore_monitor(Actor.of(it.owner, SecondFactor.PROVEN), it.monitor.pk)


def restore_as(user: User | None, monitor: Monitor) -> Any:
    assert user is not None
    return client_for(user).post(f"/monitors/{monitor.pk}/restore/")


@pytest.fixture
def deleted(scene: Scene) -> Scene:  # noqa: F811
    scene.delete()
    return scene


def test_two_restores_restore_once(deleted):
    second = while_the_first_holds(
        lambda: restore(deleted),
        lambda: restore_as(deleted.owner.user, deleted.monitor),
    )

    assert second.status_code == 404
    assert Monitor.objects.filter(pk=deleted.monitor.pk).exists()


def test_a_monitor_created_with_its_name_while_it_is_restored_is_a_409(deleted):
    def create() -> Any:
        assert deleted.owner.user is not None
        return client_for(deleted.owner.user).post(
            "/monitors/", {**MONITOR_PAYLOAD, "name": "erp-login"}, format="json"
        )

    assert while_the_first_holds(lambda: restore(deleted), create).status_code == 409
    assert Monitor.objects.get(name="erp-login").pk == deleted.monitor.pk


def test_a_restore_after_a_monitor_took_its_name_is_a_409(deleted):
    def create() -> None:
        services.create_monitor(
            Actor.of(deleted.owner, SecondFactor.PROVEN),
            {**MONITOR_PAYLOAD, "name": "erp-login"},
        )

    second = while_the_first_holds(
        create, lambda: restore_as(deleted.owner.user, deleted.monitor)
    )

    assert second.status_code == 409
    assert Monitor.all_objects.get(pk=deleted.monitor.pk).deleted_at is not None


# --- its team deleted meanwhile ---------------------------------------------------


@pytest.fixture
def in_team(scene) -> Iterator[tuple[Scene, Team, Membership]]:  # noqa: F811
    user = User.objects.create_user(LEAD)
    try:
        lead = membership_of(user, role=Membership.Role.MEMBER)
        team = create_team("race-team", {lead: TeamRole.LEAD})
        Monitor.objects.filter(pk=scene.monitor.pk).update(team=team)
        scene.delete()
        yield scene, team, lead
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


def test_a_restore_first_keeps_the_team_from_being_deleted(in_team):
    it, team, _ = in_team

    def delete_team() -> Any:
        assert it.owner.user is not None
        return client_for(it.owner.user).delete(f"/teams/{team.pk}/")

    assert while_the_first_holds(lambda: restore(it), delete_team).status_code == 409
    assert Monitor.objects.get(pk=it.monitor.pk).team_id == team.pk


def test_a_team_deleted_first_leaves_the_restore_to_the_owner_and_admins(in_team):
    it, team, lead = in_team

    def delete_team() -> None:
        teams.delete_team(Actor.of(it.owner, SecondFactor.PROVEN), team.pk)

    second = while_the_first_holds(
        delete_team, lambda: restore_as(lead.user, it.monitor)
    )

    assert second.status_code == 403
    restored = Monitor.all_objects.get(pk=it.monitor.pk)
    assert (restored.team_id, restored.deleted_at is not None) == (None, True)
    assert restore_as(it.owner.user, it.monitor).status_code == 200
