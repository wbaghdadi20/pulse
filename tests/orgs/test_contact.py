"""A monitor's contact: a membership id with no database constraint behind it, so
the services keep it valid (docs/adr/0026)."""

import pytest

from accounts.models import User
from monitors import services
from monitors.models import Monitor
from orgs.errors import KeyNotAllowed, NotAnActiveMember, RoleNotAllowed
from orgs.members import require_active_member
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    contact_problems,
    create_api_key,
    create_monitor,
    create_team,
    membership_of,
    use_public,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def alice(acme) -> Membership:
    return membership_of(User.objects.create_user("alice@example.com"), acme)


@pytest.fixture
def gina(globex) -> Membership:
    return membership_of(User.objects.create_user("gina@example.com"), globex)


def test_the_contact_can_be_an_active_member_of_its_organization(alice):
    monitor = services.create_monitor(
        Actor.of(alice, SecondFactor.PROVEN), {**MONITOR_PAYLOAD}
    )

    assert monitor.contact == alice
    assert contact_problems() == []


def test_the_contact_is_the_same_in_a_team_or_in_none(alice, team):
    by_alice = Actor.of(alice, SecondFactor.PROVEN)
    in_team = services.create_monitor(by_alice, {**MONITOR_PAYLOAD, "team_id": team.pk})
    in_none = services.create_monitor(by_alice, {**MONITOR_PAYLOAD, "name": "own"})

    assert (in_team.team, in_team.contact) == (team, alice)
    assert (in_none.team, in_none.contact) == (None, alice)
    assert contact_problems() == []


def test_a_monitor_created_with_a_key_has_no_contact(db):
    key = key_actor(Membership.Role.ADMIN, {})

    assert services.create_monitor(key, {**MONITOR_PAYLOAD}).contact is None
    assert contact_problems() == []


def test_a_member_of_another_organization_cannot_be_the_contact(gina):
    with pytest.raises(NotAnActiveMember):
        services.create_monitor(
            Actor.of(gina, SecondFactor.PROVEN), {**MONITOR_PAYLOAD}
        )
    assert not Monitor.objects.exists()


def test_the_contact_cannot_become_a_member_of_another_organization(alice, gina):
    monitor = services.create_monitor(
        Actor.of(alice, SecondFactor.PROVEN), {**MONITOR_PAYLOAD}
    )

    with pytest.raises(NotAnActiveMember) as refused:
        services.set_contact(
            Actor.of(alice, SecondFactor.PROVEN), monitor, contact_id=gina.pk
        )
    monitor.refresh_from_db()
    assert monitor.contact == alice
    assert refused.value.field == "contact_id"
    assert contact_problems() == []


def test_a_change_of_the_monitor_never_changes_its_contact(alice, acme):
    """Only PUT .../contact/ does; update_monitor writes the fields it is given."""
    monitor = services.create_monitor(
        Actor.of(alice, SecondFactor.PROVEN), {**MONITOR_PAYLOAD}
    )
    other = membership_of(User.objects.create_user("other@example.com"), acme)

    services.update_monitor(
        Actor.of(alice, SecondFactor.PROVEN), monitor, {"name": "renamed"}
    )

    assert Monitor.objects.get().contact == alice
    assert not other.monitors.exists()


def key_actor(role: str, team_roles: dict[int, str]) -> Actor:
    """A saved key, which an audit entry names: of the organization with `role`, or
    of the one team in `team_roles` with its role there."""
    if team_roles:
        ((team_id, team_role),) = team_roles.items()
        key, _ = create_api_key(team_role, team=Team.objects.get(pk=team_id))
    else:
        key, _ = create_api_key(role)
    return Actor.of_key(key)


def test_a_member_role_key_may_not_name_a_contact(alice, acme, team):
    key = key_actor(Membership.Role.MEMBER, {team.pk: TeamRole.MEMBER})

    with pytest.raises(RoleNotAllowed):
        services.create_monitor(
            key, {**MONITOR_PAYLOAD, "team_id": team.pk, "contact_id": alice.pk}
        )
    assert not Monitor.objects.exists()


def test_no_key_names_a_contact_by_id_not_even_an_admin_key(alice):
    """An id that answers with its member's email would read the member list, which
    no key does (orgs.policy.KEY_NEVER)."""
    key = key_actor(Membership.Role.ADMIN, {})

    with pytest.raises(KeyNotAllowed):
        services.create_monitor(key, {**MONITOR_PAYLOAD, "contact_id": alice.pk})
    assert not Monitor.objects.exists()


def test_an_admin_key_names_a_contact_by_email(alice):
    key = key_actor(Membership.Role.ADMIN, {})
    monitor = services.create_monitor(key, MONITOR_PAYLOAD)

    services.set_contact(key, monitor, email=alice.user.email)

    assert Monitor.objects.get().contact == alice
    assert contact_problems() == []


def test_a_key_naming_nobody_needs_no_right_to_set_the_contact(team):
    key = key_actor(Membership.Role.MEMBER, {team.pk: TeamRole.MEMBER})

    monitor = services.create_monitor(
        key, {**MONITOR_PAYLOAD, "team_id": team.pk, "contact_id": None}
    )

    assert monitor.contact is None


def test_a_key_never_steps_down_from_a_monitor_without_a_contact(team):
    """With no membership, a key is nobody's contact: clearing needs SET_CONTACT."""
    key = key_actor(Membership.Role.MEMBER, {team.pk: TeamRole.MEMBER})
    monitor = create_monitor(None, team=team)

    with pytest.raises(RoleNotAllowed):
        services.clear_contact(key, monitor)


def test_a_membership_that_does_not_exist_cannot_be_the_contact(db):
    with pytest.raises(NotAnActiveMember):
        require_active_member(10**9)


def test_a_membership_whose_account_is_gone_cannot_be_the_contact(alice):
    assert alice.user
    alice.user.delete()

    with pytest.raises(NotAnActiveMember):
        require_active_member(alice.pk)


def test_nobody_can_be_the_contact_outside_an_organization(alice):
    use_public()

    with pytest.raises(NotAnActiveMember):
        require_active_member(alice.pk)


def test_the_checker_finds_a_monitor_pointing_at_another_organization(gina):
    Monitor.objects.create(contact=gina, **MONITOR_PAYLOAD)  # past the services

    assert contact_problems() == [
        f"acme: monitor {Monitor.objects.get().pk} -> membership {gina.pk}"
    ]


def test_deleting_a_membership_in_public_never_touches_an_organization(alice):
    """No foreign key from a tenant schema: the delete runs without visiting acme."""
    monitor = create_monitor(alice)
    use_public()

    Membership.objects.filter(pk=alice.pk).delete()

    with Organization.objects.get(slug="acme"):
        assert Monitor.objects.get(pk=monitor.pk).contact_id == alice.pk


def test_a_deleted_account_stays_the_contact_and_its_monitors_are_checked(
    monitor, user
):
    """No API call deletes an account: this is what a delete from the shell does
    today. Removing a member, which clears them as contact, comes with "Remove,
    leave, rejoin, deactivate"."""
    membership = Membership.objects.get(user=user)

    user.delete()

    membership.refresh_from_db()
    assert membership.user_id is None
    assert Monitor.objects.get(pk=monitor.pk).contact_id == membership.pk
    assert services.claim_due_monitors() == [(monitor.pk, monitor.interval_s)]


def test_setting_the_contact_is_a_leads_of_the_monitors_team(alice, acme):
    dan, erin = (
        membership_of(User.objects.create_user(f"{name}@example.com"), acme)
        for name in ("dan", "erin")
    )
    erp = create_team("ERP", {dan: TeamRole.MEMBER, erin: TeamRole.LEAD})
    monitor = create_monitor(alice, team=erp)

    with pytest.raises(RoleNotAllowed):
        services.set_contact(
            Actor.of(dan, SecondFactor.PROVEN), monitor, contact_id=dan.pk
        )
    services.set_contact(
        Actor.of(erin, SecondFactor.PROVEN), monitor, email="dan@example.com"
    )

    assert Monitor.objects.get().contact == dan
