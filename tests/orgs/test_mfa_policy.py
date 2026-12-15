"""Which actions need a second factor (orgs.policy.MFA_ACTIONS): only actions no team
role holds, and every action placed on purpose (docs/adr/0056)."""

import pytest

from orgs.models import MembershipRole
from orgs.policy import (
    MFA_ACTIONS,
    ORGANIZATION_TABLE,
    TEAM_TABLE,
    Action,
    role_needs_second_factor,
)


def test_no_action_needing_a_factor_is_granted_to_a_team_role():
    for role, actions in TEAM_TABLE.items():
        assert not MFA_ACTIONS & actions, role


def test_every_action_either_needs_a_factor_or_is_a_team_roles():
    by_team_roles = frozenset().union(*TEAM_TABLE.values())

    assert set(Action) - MFA_ACTIONS - by_team_roles == set()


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
