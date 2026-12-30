"""The role table (orgs/policy.py), written out here a second time so a change to it
has to be made in both places: one test per cell, organization role × the caller's
place in the team acted on × action. Then how an Actor reads its team roles, and
how Allows orders a role's 403."""

import dataclasses
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from accounts.errors import ReauthRequired
from accounts.models import User
from accounts.permissions import RecentPassword, sensitive
from orgs import policy
from orgs.errors import KeyNotAllowed, RoleNotAllowed
from orgs.limits import Limits
from orgs.models import Membership
from orgs.permissions import Allows, _Allows
from orgs.policy import Action, Actor, KeyKind, Scope, SecondFactor, Use
from teams.models import TeamRole
from tests.conftest import (
    create_api_key,
    create_team,
    membership_of,
    schema_of,
    token_for,
)

pytestmark = pytest.mark.django_db

OWNER, ADMIN, MEMBER = "owner", "admin", "member"
LEAD, IN_TEAM, NOT_IN_TEAM = "lead", "team member", "not in the team"
TEAM, OTHER_TEAM = 3, 4

# Who may do what (design 4.3 and 4.4): the organization roles, and the team roles
# of the team acted on. An organization member not in that team is in no column.
EVERY_MONITOR_CHANGE = {OWNER, ADMIN, LEAD, IN_TEAM}
LEADS_AND_ABOVE = {OWNER, ADMIN, LEAD}
OWNER_AND_ADMIN = {OWNER, ADMIN}
EXPECTED: dict[Action, set[str]] = {
    Action.CREATE_TEAM: OWNER_AND_ADMIN,
    Action.DELETE_TEAM: OWNER_AND_ADMIN,
    Action.SET_TEAM_LEAD: OWNER_AND_ADMIN,
    Action.MOVE_MONITOR: OWNER_AND_ADMIN,
    Action.CHANGE_TEAM: LEADS_AND_ABOVE,
    Action.ADD_TEAM_MEMBER: LEADS_AND_ABOVE,
    Action.REMOVE_TEAM_MEMBER: LEADS_AND_ABOVE,
    Action.CREATE_MONITOR: EVERY_MONITOR_CHANGE,
    Action.CHANGE_MONITOR: EVERY_MONITOR_CHANGE,
    Action.CHECK_MONITOR: EVERY_MONITOR_CHANGE,
    Action.OPEN_INCIDENT: EVERY_MONITOR_CHANGE,
    Action.PUBLISH_MONITOR: LEADS_AND_ABOVE,
    Action.DELETE_MONITOR: LEADS_AND_ABOVE,
    Action.SET_CONTACT: LEADS_AND_ABOVE,
    Action.NAME_CONTACT_BY_ID: OWNER_AND_ADMIN,
    Action.LONG_MAINTENANCE: LEADS_AND_ABOVE,
    Action.SEE_MEMBERS: OWNER_AND_ADMIN,
    Action.INVITE_MEMBER: OWNER_AND_ADMIN,
    Action.INVITE_ADMIN: {OWNER},
    Action.SET_ADMIN: {OWNER},
    Action.REMOVE_MEMBER: OWNER_AND_ADMIN,
    Action.REMOVE_ADMIN: {OWNER},
    Action.TRANSFER_OWNERSHIP: {OWNER},
    Action.MANAGE_API_KEYS: OWNER_AND_ADMIN,
    Action.MANAGE_DESTINATIONS: OWNER_AND_ADMIN,
    Action.DELETE_ORGANIZATION: {OWNER},
}
ORGANIZATION_ACTIONS = {
    Action.CREATE_TEAM,
    Action.DELETE_TEAM,
    Action.SET_TEAM_LEAD,
    Action.MOVE_MONITOR,
    Action.SEE_MEMBERS,
    Action.INVITE_MEMBER,
    Action.INVITE_ADMIN,
    Action.SET_ADMIN,
    Action.REMOVE_MEMBER,
    Action.REMOVE_ADMIN,
    Action.TRANSFER_OWNERSHIP,
    Action.NAME_CONTACT_BY_ID,
    Action.MANAGE_API_KEYS,
    Action.MANAGE_DESTINATIONS,
    Action.DELETE_ORGANIZATION,
}

# What an API key never does, whatever its role (docs/adr/0039): people, keys, and
# what asks for a recent password. Every other action a key may do as a person with
# its roles would, so a new action is placed in one of the two.
KEY_NEVER = {
    Action.SEE_MEMBERS,
    Action.INVITE_MEMBER,
    Action.INVITE_ADMIN,
    Action.SET_ADMIN,
    Action.REMOVE_MEMBER,
    Action.REMOVE_ADMIN,
    Action.SET_TEAM_LEAD,
    Action.ADD_TEAM_MEMBER,
    Action.REMOVE_TEAM_MEMBER,
    Action.MANAGE_API_KEYS,
    Action.TRANSFER_OWNERSHIP,
    Action.NAME_CONTACT_BY_ID,
    Action.MANAGE_DESTINATIONS,
    Action.DELETE_ORGANIZATION,
}
KEYS_MAY = {
    Action.CREATE_TEAM,
    Action.DELETE_TEAM,
    Action.MOVE_MONITOR,
    Action.CHANGE_TEAM,
    Action.CREATE_MONITOR,
    Action.CHANGE_MONITOR,
    Action.CHECK_MONITOR,
    Action.OPEN_INCIDENT,
    Action.PUBLISH_MONITOR,
    Action.DELETE_MONITOR,
    Action.SET_CONTACT,
    Action.LONG_MAINTENANCE,
}

# What needs a password typed in the last 5 minutes, and for which uses; a new action
# is placed here or in NO_RECENT_PASSWORD.
RECENT_PASSWORD = {
    Action.INVITE_ADMIN: {Use.CREATE, Use.RESEND},
    Action.SET_ADMIN: {Use.CHANGE},
    Action.REMOVE_MEMBER: {Use.DELETE},
    Action.REMOVE_ADMIN: {Use.DELETE},
    Action.TRANSFER_OWNERSHIP: {Use.CHANGE},
    Action.MANAGE_DESTINATIONS: {
        Use.CREATE,
        Use.CHANGE_TARGET,
        Use.SWITCH_ON,
        Use.DELETE,
        Use.RESTORE,
        Use.ROTATE,
    },
    Action.DELETE_ORGANIZATION: {Use.DELETE, Use.RESTORE},
}
NO_RECENT_PASSWORD = {
    Action.CREATE_TEAM,
    Action.DELETE_TEAM,
    Action.SET_TEAM_LEAD,
    Action.MOVE_MONITOR,
    Action.CHANGE_TEAM,
    Action.ADD_TEAM_MEMBER,
    Action.REMOVE_TEAM_MEMBER,
    Action.CREATE_MONITOR,
    Action.CHANGE_MONITOR,
    Action.CHECK_MONITOR,
    Action.OPEN_INCIDENT,
    Action.PUBLISH_MONITOR,
    Action.DELETE_MONITOR,
    Action.SET_CONTACT,
    Action.NAME_CONTACT_BY_ID,
    Action.LONG_MAINTENANCE,
    Action.SEE_MEMBERS,
    Action.INVITE_MEMBER,
    Action.MANAGE_API_KEYS,
}
# Routes that change something under an action of RECENT_PASSWORD without asking for
# it in their permissions.
NOT_ASKED_BY_THE_ROUTE = {
    "member-detail delete": "the service asks, after the lookup and an admin's role",
    "destination-detail patch": "the service asks, for a new target or switching on",
    "destination-ping post": "sends a test to a destination that exists",
    "destination-previous-secret delete": "stops a signature, and gives nothing away",
    "delivery-retry post": "sends again to a destination that exists",
}

# The caller's roles in TEAM, the team acted on. Not in it: a lead of another team.
PLACES = {
    LEAD: {TEAM: TeamRole.LEAD},
    IN_TEAM: {TEAM: TeamRole.MEMBER, OTHER_TEAM: TeamRole.LEAD},
    NOT_IN_TEAM: {OTHER_TEAM: TeamRole.LEAD},
}
CELLS = [
    (role, place, action)
    for action in Action
    for role in (OWNER, ADMIN, MEMBER)
    for place in PLACES
]


def actor(role: str | None, team_roles=None) -> Actor:
    return Actor(role, team_roles or {}, membership_id=1, factor=SecondFactor.PROVEN)


def expected(role: str, place: str, action: Action) -> bool:
    if role != MEMBER:
        return role in EXPECTED[action]
    return place in EXPECTED[action]


def test_every_action_has_its_row_here_and_a_scope():
    assert set(EXPECTED) == set(policy.SCOPE) == set(Action)
    assert {a for a, s in policy.SCOPE.items() if s is Scope.ORGANIZATION} == (
        ORGANIZATION_ACTIONS
    )
    assert set(policy.ORGANIZATION_TABLE) == set(Membership.Role.values)
    assert set(policy.TEAM_TABLE) == set(TeamRole.values)


def test_no_team_role_holds_an_organization_action():
    for actions in policy.TEAM_TABLE.values():
        assert not actions & ORGANIZATION_ACTIONS


@pytest.mark.parametrize(
    ("role", "place", "action"), CELLS, ids=[f"{r}-{p}-{a}" for r, p, a in CELLS]
)
def test_each_cell(role, place, action):
    caller = actor(role, PLACES[place])

    assert policy.allows(caller, action, TEAM) is expected(role, place, action)


@pytest.mark.parametrize("action", list(Action))
@pytest.mark.parametrize("role", [OWNER, ADMIN, MEMBER])
def test_with_no_team_the_organization_role_decides(role, action):
    """A monitor in no team, or a team action asked without its team: a lead of
    every team who is a member of the organization is refused."""
    leads_everywhere = actor(role, {TEAM: TeamRole.LEAD, OTHER_TEAM: TeamRole.LEAD})

    assert policy.allows(leads_everywhere, action) is (role in EXPECTED[action])


def test_powers_add_up_across_teams():
    dan = actor(MEMBER, {TEAM: TeamRole.MEMBER, OTHER_TEAM: TeamRole.LEAD})

    assert policy.allows(dan, Action.DELETE_MONITOR, OTHER_TEAM)
    assert not policy.allows(dan, Action.DELETE_MONITOR, TEAM)
    assert policy.allows(dan, Action.CHANGE_MONITOR, TEAM)


@pytest.mark.parametrize("role", ["", "Owner", "superowner", "owner ", "lead", None])
def test_an_organization_role_not_in_the_table_allows_nothing(role):
    assert not any(policy.allows(actor(role), action, TEAM) for action in Action)


@pytest.mark.parametrize("team_role", ["", "Lead", "owner", "admin"])
def test_a_team_role_not_in_the_table_allows_nothing(team_role):
    caller = actor(MEMBER, {TEAM: team_role})

    assert not any(policy.allows(caller, action, TEAM) for action in Action)


def key(role: str | None, team_roles=None) -> Actor:
    return Actor(role, team_roles or {}, None, key_id=7, key_kind=KeyKind.SERVICE)


def test_a_team_key_holds_its_team_role_only():
    """No organization role, one team."""
    erp_key = key(None, {TEAM: TeamRole.MEMBER})

    assert policy.allows(erp_key, Action.CHANGE_MONITOR, TEAM)
    assert not policy.allows(erp_key, Action.CHANGE_MONITOR, OTHER_TEAM)
    assert not policy.allows(erp_key, Action.CHANGE_MONITOR)
    assert not policy.allows(erp_key, Action.DELETE_MONITOR, TEAM)


@pytest.mark.parametrize(("membership_id", "key_id"), [(None, None), (1, 7)])
def test_an_actor_is_one_membership_or_one_key(membership_id, key_id):
    with pytest.raises(ValueError, match="one membership or one key"):
        Actor(MEMBER, {}, membership_id=membership_id, key_id=key_id)


@pytest.mark.parametrize(
    ("key_id", "key_kind"), [(7, None), (None, KeyKind.SERVICE)], ids=["id", "kind"]
)
def test_a_key_actor_has_both_its_id_and_its_kind(key_id, key_kind):
    with pytest.raises(ValueError, match="A key has an id and a kind"):
        Actor(None, {}, None if key_id else 1, key_id=key_id, key_kind=key_kind)


def test_keys_never_and_keys_may_hold_every_action_once():
    assert policy.KEY_NEVER == KEY_NEVER
    assert KEY_NEVER | KEYS_MAY == set(Action)
    assert not KEY_NEVER & KEYS_MAY


def test_every_action_needs_a_recent_password_or_is_marked_as_needing_none():
    assert policy.RECENT_PASSWORD == RECENT_PASSWORD
    assert set(RECENT_PASSWORD) | NO_RECENT_PASSWORD == set(Action)
    assert not set(RECENT_PASSWORD) & NO_RECENT_PASSWORD


@pytest.mark.parametrize("use", Use)
@pytest.mark.parametrize("action", Action)
def test_a_recent_password_is_required_for_the_listed_uses_only(action, use):
    """An unlisted use of a listed action is an error even with a recent password, so
    the ordinary path of the code that names it fails too."""
    if action in NO_RECENT_PASSWORD:
        policy.require_recent_password(action, use, recent=False)
    elif use in RECENT_PASSWORD[action]:
        policy.require_recent_password(action, use, recent=True)
        with pytest.raises(ReauthRequired):
            policy.require_recent_password(action, use, recent=False)
    else:
        for recent in (True, False):
            with pytest.raises(ValueError, match=f"{action}.*{use}"):
                policy.require_recent_password(action, use, recent=recent)


def test_every_kind_of_key_has_its_rule():
    assert set(policy.KEY_RULES) == set(KeyKind)
    limits = {field.name for field in dataclasses.fields(Limits)}
    for rule in policy.KEY_RULES.values():
        assert rule.rate_limit in limits
        assert rule.created_with in rule.never
        assert rule.never >= KEY_NEVER


KEY_ROLES = {
    "admin key": (ADMIN, {}),
    "member key": (MEMBER, {}),
    "lead key in the team": (None, {TEAM: TeamRole.LEAD}),
    "member key in the team": (None, {TEAM: TeamRole.MEMBER}),
    "lead key of another team": (None, {OTHER_TEAM: TeamRole.LEAD}),
}
KEY_CELLS = [(name, action) for action in Action for name in KEY_ROLES]


@pytest.mark.parametrize(
    ("name", "action"), KEY_CELLS, ids=[f"{n}-{a}" for n, a in KEY_CELLS]
)
def test_a_key_may_what_a_person_with_its_roles_may_except_what_keys_never_do(
    name, action
):
    role, team_roles = KEY_ROLES[name]
    person_like_it = Actor(
        role, team_roles, membership_id=1, factor=SecondFactor.PROVEN
    )

    for team_id in (TEAM, None):
        assert policy.allows(key(role, team_roles), action, team_id) is (
            action not in KEY_NEVER and policy.allows(person_like_it, action, team_id)
        )


@pytest.mark.parametrize("action", sorted(KEY_NEVER))
def test_what_keys_never_do_is_refused_with_its_own_code_even_to_an_admin_key(
    action,
):
    with pytest.raises(KeyNotAllowed) as refused:
        policy.require(key(ADMIN), action, TEAM)

    assert (str(refused.value), refused.value.code) == (
        "An API key cannot do this.",
        "key_not_allowed",
    )


def test_a_key_refused_by_its_role_gets_role_not_allowed():
    with pytest.raises(RoleNotAllowed):
        policy.require(key(MEMBER), Action.CREATE_TEAM)
    policy.require(key(ADMIN), Action.CREATE_TEAM)


def test_require_refuses_with_role_not_allowed_and_allows_silently():
    with pytest.raises(RoleNotAllowed) as refused:
        policy.require(actor(MEMBER, PLACES[IN_TEAM]), Action.DELETE_MONITOR, TEAM)

    assert (str(refused.value), refused.value.code) == (
        "Your role does not allow this.",
        "role_not_allowed",
    )
    policy.require(actor(MEMBER, PLACES[IN_TEAM]), Action.CHANGE_MONITOR, TEAM)


# A person's Actor.


def person(email: str, role: str) -> Membership:
    """A new account with this role in acme."""
    return membership_of(User.objects.create_user(email), role=Membership.Role(role))


def test_an_actor_reads_its_team_roles_in_one_query_the_first_time(
    acme, django_assert_num_queries
):
    dan = person("dan@example.com", MEMBER)
    erp = create_team("ERP", {dan: TeamRole.MEMBER})
    payroll = create_team("Payroll", {dan: TeamRole.LEAD})
    create_team("Sales")

    with django_assert_num_queries(0):
        caller = Actor.of(dan, SecondFactor.PROVEN)
    with django_assert_num_queries(1):
        assert policy.allows(caller, Action.CHANGE_MONITOR, erp.pk)
    with django_assert_num_queries(0):
        assert policy.allows(caller, Action.DELETE_MONITOR, payroll.pk)
        assert not policy.allows(caller, Action.DELETE_MONITOR, erp.pk)
    assert dict(caller.team_roles) == {erp.pk: "member", payroll.pk: "lead"}


@pytest.mark.parametrize("role", [OWNER, ADMIN])
def test_an_owner_or_an_admin_never_reads_team_roles(
    acme, role, django_assert_num_queries
):
    caller = Actor.of(person(f"{role}@example.com", role), SecondFactor.PROVEN)
    team = create_team("ERP")

    with django_assert_num_queries(0):
        for action in Action:
            assert policy.allows(caller, action, team.pk) is (role in EXPECTED[action])
            assert policy.allows(caller, action) is (role in EXPECTED[action])


def test_an_actor_reads_the_team_roles_of_the_organization_it_is_in(acme, globex):
    """Team ids are per schema: acme's team 1 is not globex's team 1."""
    alice = person("alice@example.com", MEMBER)
    erp = create_team("ERP", {alice: TeamRole.LEAD})
    with globex:
        assert not policy.allows(
            Actor.of(alice, SecondFactor.PROVEN), Action.DELETE_MONITOR, erp.pk
        )
    assert policy.allows(
        Actor.of(alice, SecondFactor.PROVEN), Action.DELETE_MONITOR, erp.pk
    )


# The permission of an organization action.


class CreateTeam(APIView):
    """A stand-in for an organization action."""

    permission_classes = sensitive(Allows(Action.CREATE_TEAM))

    def post(self, request):
        return Response(status=204)


def ask(caller: Membership, minutes_since_login: int = 0):
    user = caller.user
    assert user is not None
    login = timezone.now() - timedelta(minutes=minutes_since_login)
    request = APIRequestFactory().post(
        "/t/acme/teams", HTTP_AUTHORIZATION=f"Bearer {token_for(user, now=login)}"
    )
    request.tenant_schema = schema_of("acme")  # type: ignore[attr-defined]  # as the middleware
    return CreateTeam.as_view()(request)


def test_the_role_is_refused_with_its_403_before_the_password_is_asked_for(acme):
    bob = person("bob@example.com", ADMIN)
    erin = person("erin@example.com", MEMBER)
    create_team("ERP", {erin: TeamRole.LEAD})

    refused = ask(erin)
    assert refused.status_code == 403
    assert refused.data == {
        "detail": "Your role does not allow this.",
        "code": "role_not_allowed",
    }
    assert ask(erin, minutes_since_login=10).data["code"] == "role_not_allowed"
    assert ask(bob, minutes_since_login=10).data["code"] == "reauth_required"
    assert ask(bob).status_code == 204


def test_allows_is_one_class_per_action():
    assert Allows(Action.CREATE_TEAM) is Allows(Action.CREATE_TEAM)
    assert Allows(Action.CREATE_TEAM) is not Allows(Action.DELETE_TEAM)


# A key's Actor.


def test_an_organization_key_holds_its_role_in_the_organization(acme):
    stored, _ = create_api_key("member")

    caller = Actor.of_key(stored)

    assert (caller.organization_role, dict(caller.team_roles)) == ("member", {})
    assert (caller.membership_id, caller.key_id, caller.key_kind) == (
        None,
        stored.pk,
        KeyKind.SERVICE,
    )


def test_a_team_key_holds_its_role_in_its_team_only(acme):
    erp = create_team("ERP")
    stored, _ = create_api_key("lead", team=erp)

    caller = Actor.of_key(stored)

    assert (caller.organization_role, dict(caller.team_roles)) == (
        None,
        {erp.pk: "lead"},
    )


def permissions_by_route() -> dict[str, list[type]]:
    """Every tenant route and method, with its permission classes in order."""
    found: dict[str, list[type]] = {}

    def walk(patterns: list[Any]) -> None:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns)
                continue
            view = getattr(entry.callback, "cls", None)
            if view is None:
                continue
            for method in ("get", "post", "put", "patch", "delete"):
                if not hasattr(view, method):
                    continue
                instance = view()
                instance.request = APIRequestFactory().generic(method.upper(), "/")
                found[f"{entry.name} {method}"] = [
                    type(p) for p in instance.get_permissions()
                ]

    walk(get_resolver(django_settings.ROOT_URLCONF).url_patterns)
    return found


def actions_of(classes: list[type]) -> set[Action]:
    return {c.action for c in classes if issubclass(c, _Allows)}


def sensitive_routes() -> dict[str, set[Action]]:
    """Every tenant route and method whose permissions ask for a recent password,
    with the actions they check first."""
    return {
        route: actions_of(classes)
        for route, classes in permissions_by_route().items()
        if RecentPassword in classes
    }


def test_every_route_that_asks_for_a_recent_password_checks_an_action_no_key_does():
    """A key has no password: such a route answers it key_not_allowed from the role
    table, before RecentPassword would."""
    routes = sensitive_routes()

    assert routes == {
        "destination-detail delete": {Action.MANAGE_DESTINATIONS},
        "destination-list post": {Action.MANAGE_DESTINATIONS},
        "destination-restore post": {Action.MANAGE_DESTINATIONS},
        "destination-rotate post": {Action.MANAGE_DESTINATIONS},
        "member-detail patch": {Action.SET_ADMIN},
        "organization delete": {Action.DELETE_ORGANIZATION},
        "ownership post": {Action.TRANSFER_OWNERSHIP},
    }
    assert all(actions and actions <= policy.KEY_NEVER for actions in routes.values())


def test_a_route_whose_action_needs_a_recent_password_asks_for_it_last():
    """Its view names the use (ActionsByMethod.uses); one that forgets fails here."""
    unasked = set()
    for route, classes in permissions_by_route().items():
        if route.endswith(" get"):
            assert RecentPassword not in classes, route
        elif RecentPassword in classes:
            assert classes[-1] is RecentPassword, route
        elif actions_of(classes) & set(RECENT_PASSWORD):
            unasked.add(route)

    assert unasked == set(NOT_ASKED_BY_THE_ROUTE)
