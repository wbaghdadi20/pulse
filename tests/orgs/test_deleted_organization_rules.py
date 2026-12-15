"""The rules tests/conftest.py checks across schemas hold in a deleted organization
too: it can be restored as it was (docs/adr/0061). Each checker finds a broken row
there."""

import pytest

from accounts.models import User
from monitors.models import Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    api_key_creator_problems,
    contact_problems,
    create_api_key,
    create_team,
    mark_deleted,
    membership_of,
    owner_problems,
    team_member_problems,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def outsider(globex) -> Membership:
    return membership_of(User.objects.create_user("gina@example.com"), globex)


def test_a_contact_of_another_organization(acme, outsider):
    monitor = Monitor.objects.create(contact=outsider, **MONITOR_PAYLOAD)
    mark_deleted(acme)

    assert contact_problems() == [
        f"acme: monitor {monitor.pk} -> membership {outsider.pk}"
    ]


def test_a_team_member_of_another_organization(acme, outsider):
    alice = membership_of(User.objects.create_user("alice@example.com"), acme)
    erp = create_team("ERP", {alice: TeamRole.LEAD, outsider: TeamRole.MEMBER})
    mark_deleted(acme)

    assert team_member_problems() == [
        f"acme: team {erp.pk} -> membership {outsider.pk}"
    ]


def test_a_key_made_by_another_organizations_member(acme, outsider):
    key, _ = create_api_key(created_by=outsider)
    mark_deleted(acme)

    assert api_key_creator_problems() == [
        f"acme: key {key.pk} -> membership {outsider.pk}"
    ]


def test_an_organization_without_an_owner(acme):
    alice = membership_of(User.objects.create_user("alice@example.com"), acme)
    Membership.objects.filter(pk=alice.pk).update(role=Membership.Role.MEMBER)
    mark_deleted(acme)

    assert owner_problems() == ["acme: owners []"]
