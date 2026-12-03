"""The organization roles in the database: owner, admin or member, and at most one
owner per organization, from any writer. owner_problems() checks the other half,
at least one, which the services keep."""

import pytest
from django.db import IntegrityError, transaction

from accounts.models import User
from core.db import violated_constraint
from orgs.models import Membership, Organization
from tests.conftest import membership_of, owner_problems

pytestmark = pytest.mark.django_db

OWNER, ADMIN, MEMBER = "owner", "admin", "member"


def person(email: str, role: str) -> Membership:
    """A new account with this role in acme."""
    return membership_of(User.objects.create_user(email), role=Membership.Role(role))


def insert_fails(email: str, role: str) -> str | None:
    """The constraint that refused a membership in acme, None if it was saved."""
    try:
        with transaction.atomic():
            Membership.objects.create(
                user=User.objects.create_user(email),
                organization=Organization.objects.get(slug="acme"),
                role=role,
            )
    except IntegrityError as exc:
        return violated_constraint(exc)
    return None


def test_a_second_owner_in_one_organization_is_refused_by_the_database(acme):
    person("alice@example.com", OWNER)

    assert insert_fails("second-owner@example.com", OWNER) == "uq_membership_one_owner"
    assert insert_fails("bob@example.com", ADMIN) is None
    assert insert_fails("another-admin@example.com", ADMIN) is None
    assert insert_fails("carol@example.com", MEMBER) is None
    assert owner_problems() == []


def test_an_owner_of_each_organization_is_allowed(acme, globex):
    alice = User.objects.create_user("alice@example.com")
    membership_of(alice, acme, role=Membership.Role.OWNER)
    membership_of(alice, globex, role=Membership.Role.OWNER)
    membership_of(User.objects.create_user("gina@example.com"), globex)

    assert owner_problems() == []


def test_a_role_outside_the_three_is_refused_by_the_database(acme):
    assert insert_fails("superowner@example.com", "superowner") == "ck_membership_role"
    assert insert_fails("no-role@example.com", "") == "ck_membership_role"
    assert insert_fails("lead@example.com", "lead") == "ck_membership_role"


def test_owner_problems_names_an_organization_without_an_owner_or_its_account(acme):
    alice = person("alice@example.com", OWNER)
    person("bob@example.com", ADMIN)
    Membership.objects.filter(pk=alice.pk).update(role=MEMBER)

    assert owner_problems() == ["acme: owners []"]

    Membership.objects.filter(pk=alice.pk).update(role=OWNER)
    assert alice.user is not None
    alice.user.delete()  # the membership stays, its user SET_NULL

    assert owner_problems() == ["acme: owners ['None']"]
