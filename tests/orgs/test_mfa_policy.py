"""Who must prove a second factor before acting: owners and admins, for every
action, from a proven session; leads, members and keys never (docs/adr/0056)."""

import pytest

from orgs import policy
from orgs.errors import (
    KeyNotAllowed,
    MfaEnrollmentRequired,
    MfaRequired,
    RoleNotAllowed,
)
from orgs.models import MembershipRole
from orgs.policy import (
    MFA_ACTIONS,
    ORGANIZATION_TABLE,
    TEAM_TABLE,
    Action,
    Actor,
    KeyKind,
    SecondFactor,
    role_needs_second_factor,
)
from teams.models import TeamRole


def test_no_action_needing_a_factor_is_granted_to_a_team_role():
    for role, actions in TEAM_TABLE.items():
        assert not MFA_ACTIONS & actions, role


def test_every_action_either_needs_a_factor_or_is_a_team_roles_or_every_members():
    by_team_roles = frozenset().union(*TEAM_TABLE.values())
    every_members = ORGANIZATION_TABLE[MembershipRole.MEMBER]

    assert set(Action) - MFA_ACTIONS - by_team_roles == every_members
    assert not MFA_ACTIONS & every_members


@pytest.mark.parametrize(
    ("role", "needs"),
    [
        (MembershipRole.OWNER, True),
        (MembershipRole.ADMIN, True),
        (MembershipRole.MEMBER, False),
        ("no such role", False),
    ],
)
def test_owners_and_admins_keep_a_factor_members_need_none(role, needs):
    assert role_needs_second_factor(role) is needs


def test_every_role_that_holds_an_action_needing_a_factor_must_keep_one():
    for role, actions in ORGANIZATION_TABLE.items():
        assert role_needs_second_factor(role) is bool(actions & MFA_ACTIONS), role


# ---- The rule: an owner or admin acts only from a proven session ------------------
# The owner's decision, 2026-12-15 (docs/adr/0056-mfa.md, Q2): every action, in a
# team they lead too. Leads, members and keys are not asked.

TEAM = 5


def person(
    role: str, factor: SecondFactor, team_roles: dict[int, str] | None = None
) -> Actor:
    return Actor(role, team_roles or {}, membership_id=1, factor=factor)


def a_key(role: str) -> Actor:
    return Actor(role, {}, None, key_id=7, key_kind=KeyKind.SERVICE)


PRIVILEGED = [MembershipRole.OWNER, MembershipRole.ADMIN]
UNPROVEN = [
    (SecondFactor.NOT_ENROLLED, MfaEnrollmentRequired, "mfa_enrollment_required"),
    (SecondFactor.NOT_PROVEN, MfaRequired, "mfa_required"),
]


ALLOWED = [
    (role, action)
    for role in PRIVILEGED
    for action in sorted(Action)
    if policy.allows(person(role, SecondFactor.PROVEN), action, TEAM)
]


@pytest.mark.parametrize(("role", "action"), ALLOWED)
@pytest.mark.parametrize(("factor", "error", "code"), UNPROVEN)
def test_an_owner_or_admin_not_proven_may_do_nothing_their_role_allows(
    role, action, factor, error, code
):
    unproven = person(role, factor)

    assert not policy.allows(unproven, action, TEAM)
    with pytest.raises(error) as refused:
        policy.require(unproven, action, TEAM)
    assert refused.value.code == code


@pytest.mark.parametrize("role", PRIVILEGED)
@pytest.mark.parametrize("action", sorted(TEAM_TABLE[TeamRole.LEAD]))
def test_an_admin_leading_the_team_still_proves_a_factor_for_a_lead_action(
    role, action
):
    leading = person(role, SecondFactor.NOT_PROVEN, {TEAM: TeamRole.LEAD})

    with pytest.raises(MfaRequired):
        policy.require(leading, action, TEAM)


@pytest.mark.parametrize("action", sorted(Action))
@pytest.mark.parametrize("factor", list(SecondFactor))
@pytest.mark.parametrize("team_role", [None, TeamRole.LEAD, TeamRole.MEMBER])
def test_a_member_is_never_asked_for_a_factor(action, factor, team_role):
    roles = {TEAM: team_role} if team_role else {}
    proven = person(MembershipRole.MEMBER, SecondFactor.PROVEN, roles)
    other = person(MembershipRole.MEMBER, factor, roles)

    assert policy.allows(other, action, TEAM) is policy.allows(proven, action, TEAM)


@pytest.mark.parametrize("factor", [SecondFactor.NOT_ENROLLED, SecondFactor.NOT_PROVEN])
def test_the_role_refuses_before_the_factor_is_asked(factor):
    member = person(MembershipRole.MEMBER, factor)

    with pytest.raises(RoleNotAllowed):
        policy.require(member, Action.INVITE_ADMIN)


def test_a_key_is_refused_for_its_kind_before_any_factor():
    with pytest.raises(KeyNotAllowed):
        policy.require(a_key(MembershipRole.ADMIN), Action.MANAGE_API_KEYS)


@pytest.mark.parametrize("action", sorted(set(Action) - policy.KEY_NEVER))
def test_a_key_acts_without_a_factor(action):
    """A known limit (docs/adr/0056-mfa.md): making the key needed one."""
    assert policy.allows(a_key(MembershipRole.ADMIN), action, TEAM)


def test_a_person_has_a_factor_state_and_a_key_none():
    with pytest.raises(ValueError, match="second factor's state"):
        Actor(MembershipRole.ADMIN, {}, membership_id=1)
    with pytest.raises(ValueError, match="second factor's state"):
        Actor(
            MembershipRole.ADMIN,
            {},
            None,
            key_id=7,
            key_kind=KeyKind.SERVICE,
            factor=SecondFactor.PROVEN,
        )


@pytest.mark.parametrize("role", PRIVILEGED)
@pytest.mark.parametrize(("factor", "error", "code"), UNPROVEN)
def test_a_change_to_ones_own_place_needs_an_owners_or_admins_factor(
    role, factor, error, code
):
    with pytest.raises(error):
        policy.require_own_change(person(role, factor))
    policy.require_own_change(person(role, SecondFactor.PROVEN))


@pytest.mark.parametrize("factor", list(SecondFactor))
def test_a_change_to_ones_own_place_asks_a_member_nothing(factor):
    policy.require_own_change(person(MembershipRole.MEMBER, factor))
