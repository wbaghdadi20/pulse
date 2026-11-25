"""The role table (orgs/policy.py): one test per cell, written out here a second time
so a change to the table has to be made in both places. Then the database's own
rules on roles, and how Allows and sensitive() order a role's 403."""

from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from accounts.models import User
from accounts.permissions import sensitive
from core.db import violated_constraint
from orgs import policy
from orgs.errors import RoleNotAllowed
from orgs.models import Membership, Organization
from orgs.permissions import Allows, IsMember
from orgs.policy import Action
from orgs.views import OrganizationView
from tests.conftest import membership_of, owner_problems, token_for

pytestmark = pytest.mark.django_db

OWNER, ADMIN, MEMBER = "owner", "admin", "member"
EVERYONE = {OWNER, ADMIN, MEMBER}
OWNER_AND_ADMIN = {OWNER, ADMIN}
OWNER_ONLY = {OWNER}

# Who may do what, from the ticket.
EXPECTED: dict[Action, set[str]] = {
    Action.MANAGE_EVERY_MONITOR: OWNER_AND_ADMIN,
    Action.CREATE_MONITOR_FOR_OTHERS: OWNER_AND_ADMIN,
    Action.ASSIGN_MONITOR: OWNER_AND_ADMIN,
    Action.LIST_UNASSIGNED_MONITORS: OWNER_AND_ADMIN,
    Action.RELEASE_OWN_MONITOR: EVERYONE,
    Action.SEE_MEMBERS: OWNER_AND_ADMIN,
    Action.INVITE_MEMBER: OWNER_AND_ADMIN,
    Action.REVOKE_MEMBER_INVITE: OWNER_AND_ADMIN,
    Action.REMOVE_MEMBER: OWNER_AND_ADMIN,
    Action.INVITE_ADMIN: OWNER_ONLY,
    Action.REVOKE_ADMIN_INVITE: OWNER_ONLY,
    Action.PROMOTE_MEMBER: OWNER_ONLY,
    Action.DEMOTE_ADMIN: OWNER_ONLY,
    Action.REMOVE_ADMIN: OWNER_ONLY,
    Action.TRANSFER_OWNERSHIP: OWNER_ONLY,
    Action.DELETE_ORGANIZATION: OWNER_ONLY,
    Action.RESTORE_ORGANIZATION: OWNER_ONLY,
    Action.CHANGE_STATUS_ORIGINS: OWNER_AND_ADMIN,
}
CELLS = [(role, action) for action in Action for role in (OWNER, ADMIN, MEMBER)]


def test_every_action_has_its_row_here():
    assert set(EXPECTED) == set(Action)
    assert set(policy.TABLE) == set(Membership.Role.values) == EVERYONE


@pytest.mark.parametrize(("role", "action"), CELLS, ids=[f"{r}-{a}" for r, a in CELLS])
def test_each_cell(role, action):
    assert policy.allows(role, action) is (role in EXPECTED[action])


def test_an_admin_is_refused_exactly_the_owners_own_actions():
    refused = {action for action in Action if not policy.allows(ADMIN, action)}

    assert refused == {a for a, roles in EXPECTED.items() if roles == OWNER_ONLY}


@pytest.mark.parametrize("role", ["", "Owner", "superowner", "owner "])
def test_a_role_not_in_the_table_may_do_nothing(role):
    assert not any(policy.allows(role, action) for action in Action)


def person(email: str, role: str) -> User:
    """A new account with this role in acme."""
    user = User.objects.create_user(email)
    membership_of(user, role=Membership.Role(role))
    return user


def test_require_refuses_with_a_403_that_names_the_role_and_allows_silently(acme):
    member = membership_of(person("carol@example.com", MEMBER))

    with pytest.raises(RoleNotAllowed) as refused:
        policy.require(member, Action.CHANGE_STATUS_ORIGINS)
    assert (str(refused.value), refused.value.code) == (
        "Your role in this organization does not allow this.",
        "role_not_allowed",
    )
    policy.require(member, Action.RELEASE_OWN_MONITOR)  # allowed: nothing raised


# The database's rules.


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

    assert insert_fails("mallory@example.com", OWNER) == "uq_membership_one_owner"
    assert insert_fails("bob@example.com", ADMIN) is None
    assert insert_fails("dave@example.com", ADMIN) is None
    assert insert_fails("carol@example.com", MEMBER) is None
    assert owner_problems() == []


def test_an_owner_of_each_organization_is_allowed(acme, globex):
    alice = person("alice@example.com", OWNER)
    membership_of(alice, globex, role=Membership.Role.OWNER)
    membership_of(User.objects.create_user("gina@example.com"), globex)  # a member

    assert owner_problems() == []


def test_a_role_outside_the_three_is_refused_by_the_database(acme):
    person("alice@example.com", OWNER)

    assert insert_fails("mallory@example.com", "superowner") == "ck_membership_role"
    assert insert_fails("eve@example.com", "") == "ck_membership_role"


def test_owner_problems_names_an_organization_without_an_owner_or_its_account(acme):
    alice = person("alice@example.com", OWNER)
    person("bob@example.com", ADMIN)
    Membership.objects.filter(user=alice).update(role=MEMBER)

    assert owner_problems() == ["acme: owners []"]

    Membership.objects.filter(user=alice).update(role=OWNER)
    alice.delete()  # the membership stays, its user SET_NULL

    assert owner_problems() == ["acme: owners ['None']"]


# The permission.


class DeleteOrganization(APIView):
    """A stand-in for an owner-only action that also needs a recent password."""

    permission_classes = sensitive(Allows(Action.DELETE_ORGANIZATION))

    def post(self, request):
        return Response(status=204)


def ask(user: User, minutes_since_login: int = 0):
    login = timezone.now() - timedelta(minutes=minutes_since_login)
    request = APIRequestFactory().post(
        "/t/acme/delete", HTTP_AUTHORIZATION=f"Bearer {token_for(user, now=login)}"
    )
    request.tenant_schema = "org_acme"  # type: ignore[attr-defined]  # as the middleware
    return DeleteOrganization.as_view()(request)


def test_the_role_is_refused_before_the_password_is_asked_for(acme):
    alice = person("alice@example.com", OWNER)
    bob = person("bob@example.com", ADMIN)

    refused = ask(bob)
    assert refused.status_code == 403
    assert refused.data == {
        "detail": "Your role in this organization does not allow this.",
        "code": "role_not_allowed",
    }
    assert ask(bob, minutes_since_login=10).data["code"] == "role_not_allowed"
    assert ask(alice, minutes_since_login=10).data["code"] == "reauth_required"
    assert ask(alice).status_code == 204


def test_allows_is_one_class_per_action():
    assert Allows(Action.SEE_MEMBERS) is Allows(Action.SEE_MEMBERS)
    assert Allows(Action.SEE_MEMBERS) is not Allows(Action.REMOVE_MEMBER)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "PATCH"])
def test_the_organization_endpoint_checks_the_role_for_patch_only_after_the_defaults(
    method,
):
    """What get_permissions picks per method, which a walk of permission_classes
    cannot see."""
    view = OrganizationView()
    view.request = Request(APIRequestFactory().generic(method, "/t/acme/"))

    classes = [type(permission) for permission in view.get_permissions()]

    defaults = [IsAuthenticated, IsMember]
    roles = [Allows(Action.CHANGE_STATUS_ORIGINS)] if method == "PATCH" else []
    assert classes == defaults + roles
