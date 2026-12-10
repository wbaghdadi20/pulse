"""Each route that changes something, called by each kind of caller on a monitor of
a team and on one in no team, or once for a route about the organization itself,
against the role table as tests/orgs/test_policy.py writes it out: 2xx where the
table allows every action the use of the route needs, 403 elsewhere. A route
checked for the wrong action (a delete checked as a change) fails here; a route that
changes something and has no use below fails too. The map is the design's
(docs/design/teams-roles-and-signals.md, 4.4)."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.db import transaction
from django.urls import URLResolver, get_resolver, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from monitors.models import Monitor
from orgs import invites
from orgs.models import Membership
from orgs.policy import Action
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)
from tests.orgs.test_every_route import READER_MAY_CHANGE, UNSAFE
from tests.orgs.test_policy import ADMIN, EXPECTED, IN_TEAM, LEAD, OWNER

pytestmark = pytest.mark.django_db

C = Action


@dataclass(frozen=True)
class Use:
    """One way to call a route: on a public monitor or a private one, with what body,
    needing which actions, answering `allowed` when they are."""

    route: str
    method: str
    actions: frozenset[Action]
    allowed: int
    body: Callable[[Monitor], dict[str, Any] | None] = field(
        default=lambda monitor: None
    )
    public: bool = False
    # A body every caller gets this answer to, before any role is asked.
    everyone_gets: int | None = None


def sends(body: dict[str, Any]) -> Callable[[Monitor], dict[str, Any]]:
    return lambda monitor: body


def maintenance(**ahead: float) -> Callable[[Monitor], dict[str, Any]]:
    """A window from now, ending `ahead`; the monitor has none open."""
    return lambda monitor: {
        "maintenance_until": (timezone.now() + timedelta(**ahead)).isoformat()
    }


def new_monitor(**fields: Any) -> Callable[[Monitor], dict[str, Any]]:
    """In the team of the monitor the use is called on, or in none."""
    return lambda monitor: {
        **MONITOR_PAYLOAD,
        "name": "new",
        "team_id": monitor.team_id,
        **fields,
    }


def erp_member_id() -> int:
    """A member of ERP who is no caller."""
    return Membership.objects.get(user__email="erp-member@example.com").pk


def moved_elsewhere(monitor: Monitor) -> dict[str, Any]:
    """An ERP monitor to organization level; one in no team into ERP."""
    erp = Team.objects.get(name="ERP").pk
    return {"team_id": None if monitor.team_id else erp}


USES = [
    Use("monitor-list", "post", frozenset({C.CREATE_MONITOR}), 201, new_monitor()),
    Use(
        "monitor-list",
        "post",
        frozenset({C.CREATE_MONITOR, C.PUBLISH_MONITOR}),
        201,
        new_monitor(is_public=True),
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR}),
        200,
        sends({"interval_s": 60}),
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR}),
        200,
        sends({"name": "renamed"}),
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR}),
        200,
        sends({"interval_s": 60}),
        public=True,
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR, C.PUBLISH_MONITOR}),
        200,
        sends({"is_public": True}),
    ),
    # A public monitor sent back as it is: nothing on the page changes.
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR}),
        200,
        lambda monitor: {"is_public": True, "name": monitor.name, "interval_s": 60},
        public=True,
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR, C.PUBLISH_MONITOR}),
        200,
        sends({"is_public": False}),
        public=True,
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR, C.PUBLISH_MONITOR}),
        200,
        sends({"name": "renamed"}),
        public=True,
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR}),
        200,
        maintenance(hours=2),
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset({C.CHANGE_MONITOR, C.LONG_MAINTENANCE}),
        200,
        maintenance(days=3),
    ),
    Use(
        "monitor-detail",
        "patch",
        frozenset(),
        400,
        maintenance(days=100),
        everyone_gets=400,
    ),
    Use(
        "monitor-list",
        "post",
        frozenset({C.CREATE_MONITOR, C.LONG_MAINTENANCE}),
        201,
        lambda monitor: {**new_monitor()(monitor), **maintenance(days=3)(monitor)},
    ),
    Use("monitor-detail", "delete", frozenset({C.DELETE_MONITOR}), 204),
    Use("monitor-team", "put", frozenset({C.MOVE_MONITOR}), 200, moved_elsewhere),
    Use(
        "monitor-team",
        "put",
        frozenset({C.MOVE_MONITOR}),
        200,
        lambda monitor: {"team_id": monitor.team_id},
    ),
    # Naming anyone but yourself, or nobody, is setting the contact.
    Use(
        "monitor-list",
        "post",
        frozenset({C.CREATE_MONITOR, C.SET_CONTACT}),
        201,
        new_monitor(contact_id=None),
    ),
    # By id, someone else: only the organization's roles that read the member list.
    Use(
        "monitor-list",
        "post",
        frozenset({C.CREATE_MONITOR, C.SET_CONTACT, C.NAME_CONTACT_BY_ID}),
        201,
        lambda monitor: new_monitor(contact_id=erp_member_id())(monitor),
    ),
    # The owner, who may anyway, is the monitors' contact; no other caller is.
    Use(
        "monitor-contact",
        "put",
        frozenset({C.SET_CONTACT}),
        200,
        sends({"contact_id": None}),
    ),
    Use(
        "monitor-contact",
        "put",
        frozenset({C.SET_CONTACT}),
        200,
        sends({"email": "erp-member@example.com"}),
    ),
    Use(
        "monitor-contact",
        "put",
        frozenset({C.SET_CONTACT, C.NAME_CONTACT_BY_ID}),
        200,
        lambda monitor: {"contact_id": erp_member_id()},
    ),
    Use("monitor-contact", "delete", frozenset({C.SET_CONTACT}), 204),
    Use("monitor-check", "post", frozenset({C.CHECK_MONITOR}), 200),
    Use(
        "monitor-incidents",
        "post",
        frozenset({C.OPEN_INCIDENT}),
        201,
        sends({"cause": "planned"}),
    ),
    Use(
        "monitor-incidents",
        "post",
        frozenset({C.OPEN_INCIDENT, C.PUBLISH_MONITOR}),
        201,
        sends({"cause": "planned"}),
        public=True,
    ),
]


@dataclass(frozen=True)
class OrganizationUse:
    """One way to call a route about the organization itself, its people or its
    teams say: called once per caller. `on_erp`: the actions are checked on ERP."""

    route: str
    method: str
    actions: frozenset[Action]
    allowed: int
    body: dict[str, Any] | Callable[[Rows], dict[str, Any]] | None = None
    path: Callable[[Rows], dict[str, Any]] = field(default=lambda rows: {})
    on_erp: bool = False

    def body_for(self, rows: Rows) -> dict[str, Any] | None:
        return self.body(rows) if callable(self.body) else self.body


ORGANIZATION_USES = [
    OrganizationUse(
        "invite-list",
        "post",
        frozenset({C.INVITE_MEMBER}),
        201,
        {"email": "new@example.com", "role": "member"},
    ),
    OrganizationUse(
        "invite-list",
        "post",
        frozenset({C.INVITE_MEMBER, C.INVITE_ADMIN}),
        201,
        {"email": "new@example.com", "role": "admin"},
    ),
    OrganizationUse(
        "invite-detail",
        "delete",
        frozenset({C.INVITE_MEMBER}),
        204,
        path=lambda rows: {"pk": rows.invites[Membership.Role.MEMBER]},
    ),
    OrganizationUse(
        "invite-detail",
        "delete",
        frozenset({C.INVITE_MEMBER, C.INVITE_ADMIN}),
        204,
        path=lambda rows: {"pk": rows.invites[Membership.Role.ADMIN]},
    ),
    OrganizationUse(
        "member-detail",
        "patch",
        frozenset({C.SET_ADMIN}),
        200,
        {"role": "admin"},
        path=lambda rows: {"pk": rows.targets[Membership.Role.MEMBER]},
    ),
    OrganizationUse(
        "member-detail",
        "patch",
        frozenset({C.SET_ADMIN}),
        200,
        {"role": "member"},
        path=lambda rows: {"pk": rows.targets[Membership.Role.ADMIN]},
    ),
    OrganizationUse(
        "ownership",
        "post",
        frozenset({C.TRANSFER_OWNERSHIP}),
        200,
        lambda rows: {"membership_id": rows.targets[Membership.Role.ADMIN]},
    ),
    OrganizationUse(
        "team-list", "post", frozenset({C.CREATE_TEAM}), 201, {"name": "new"}
    ),
    OrganizationUse(
        "team-detail",
        "patch",
        frozenset({C.CHANGE_TEAM}),
        200,
        {"name": "renamed"},
        path=lambda rows: {"pk": rows.teams["ERP"]},
        on_erp=True,
    ),
    # Payroll has no monitor: deleting ERP would be a 409 for everyone allowed.
    OrganizationUse(
        "team-detail",
        "delete",
        frozenset({C.DELETE_TEAM}),
        204,
        path=lambda rows: {"pk": rows.teams["Payroll"]},
    ),
    OrganizationUse(
        "team-member-list",
        "post",
        frozenset({C.ADD_TEAM_MEMBER}),
        201,
        {"email": "target-member@example.com", "role": "member"},
        path=lambda rows: {"pk": rows.teams["ERP"]},
        on_erp=True,
    ),
    OrganizationUse(
        "team-member-list",
        "post",
        frozenset({C.SET_TEAM_LEAD}),
        201,
        {"email": "target-member@example.com", "role": "lead"},
        path=lambda rows: {"pk": rows.teams["ERP"]},
    ),
    OrganizationUse(
        "team-member-detail",
        "patch",
        frozenset({C.SET_TEAM_LEAD}),
        200,
        {"role": "lead"},
        path=lambda rows: in_erp(rows, TeamRole.MEMBER),
    ),
    OrganizationUse(
        "team-member-detail",
        "patch",
        frozenset({C.SET_TEAM_LEAD}),
        200,
        {"role": "member"},
        path=lambda rows: in_erp(rows, TeamRole.LEAD),
    ),
    OrganizationUse(
        "team-member-detail",
        "delete",
        frozenset({C.REMOVE_TEAM_MEMBER}),
        204,
        path=lambda rows: in_erp(rows, TeamRole.MEMBER),
        on_erp=True,
    ),
    OrganizationUse(
        "team-member-detail",
        "delete",
        frozenset({C.SET_TEAM_LEAD}),
        204,
        path=lambda rows: in_erp(rows, TeamRole.LEAD),
    ),
]


def in_erp(rows: Rows, role: str) -> dict[str, Any]:
    """The place in ERP of someone who is no caller, in this role."""
    return {"pk": rows.teams["ERP"], "membership_id": rows.in_erp[role]}


# Each caller's organization role, and their place in ERP, the team acted on.
CALLERS: dict[str, tuple[str, str | None]] = {
    "owner": (OWNER, None),
    "admin": (ADMIN, None),
    "lead of ERP": ("member", LEAD),
    "member of ERP": ("member", IN_TEAM),
    "lead of Payroll": ("member", None),
    "member in no team": ("member", None),
}


def allowed(caller: str, in_team: bool, actions: frozenset[Action]) -> bool:
    role, place = CALLERS[caller]
    if role in (OWNER, ADMIN):
        return all(role in EXPECTED[action] for action in actions)
    return in_team and all(place in EXPECTED[action] for action in actions)


@pytest.fixture(autouse=True)
def no_rate_limits(settings) -> None:
    """Over a hundred requests from one address."""
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 100_000


@dataclass(frozen=True)
class Rows:
    clients: dict[str, APIClient]
    monitors: dict[tuple[bool, bool], Monitor]  # (in ERP, public)
    invites: dict[str, int]  # a pending invite's id, by the role it gives
    targets: dict[str, int]  # a membership no caller holds, by its role
    teams: dict[str, int]  # ERP's and Payroll's ids
    in_erp: dict[str, int]  # the membership in ERP of someone who is no caller, by role


@pytest.fixture
def rows(acme, fake_check) -> Rows:
    clients, people = {}, {}
    for number, (name, (role, _)) in enumerate(CALLERS.items()):
        user = User.objects.create_user(f"caller-{number}@example.com")
        people[name] = membership_of(user, role=Membership.Role(role))
        clients[name] = client_for(user)
    in_erp = {
        str(role): membership_of(User.objects.create_user(f"erp-{role}@example.com"))
        for role in (TeamRole.LEAD, TeamRole.MEMBER)
    }
    erp = create_team(
        "ERP",
        {
            people["lead of ERP"]: TeamRole.LEAD,
            people["member of ERP"]: TeamRole.MEMBER,
            **{membership: TeamRole(role) for role, membership in in_erp.items()},
        },
    )
    payroll = create_team("Payroll", {people["lead of Payroll"]: TeamRole.LEAD})
    monitors = {
        (in_erp, public): create_monitor(
            people["owner"],
            name=f"{'erp' if in_erp else 'site'}-{'public' if public else 'private'}",
            team=erp if in_erp else None,
            is_public=public,
        )
        for in_erp in (True, False)
        for public in (True, False)
    }
    pending = {
        str(role): invites.create_invite(
            people["owner"], f"invited-{role}@example.com", role, recent_password=True
        ).invite.pk
        for role in (Membership.Role.MEMBER, Membership.Role.ADMIN)
    }
    targets = {
        str(role): membership_of(
            User.objects.create_user(f"target-{role}@example.com"), role=role
        ).pk
        for role in (Membership.Role.MEMBER, Membership.Role.ADMIN)
    }
    return Rows(
        clients,
        monitors,
        pending,
        targets,
        {"ERP": erp.pk, "Payroll": payroll.pk},
        {role: membership.pk for role, membership in in_erp.items()},
    )


def call(client: APIClient, use: Use, monitor: Monitor) -> Any:
    """One request, its changes undone afterwards: each call sees the same rows."""
    kwargs = {} if use.route == "monitor-list" else {"pk": monitor.pk}
    with transaction.atomic():
        response = getattr(client, use.method)(
            reverse(use.route, kwargs=kwargs), use.body(monitor), format="json"
        )
        transaction.set_rollback(True)
    return response


def test_each_use_of_each_route_answers_by_the_role_table(rows):
    problems = []
    for use in USES:
        for in_erp in (True, False):
            monitor = rows.monitors[in_erp, use.public]
            for caller, client in rows.clients.items():
                response = call(client, use, monitor)
                expected = use.everyone_gets or (
                    use.allowed if allowed(caller, in_erp, use.actions) else 403
                )
                if response.status_code != expected:
                    where = "an ERP monitor" if in_erp else "a monitor in no team"
                    public = "public " if use.public else ""
                    problems.append(
                        f"{use.method.upper()} {use.route} {use.body(monitor)} on"
                        f" {public}{where} as {caller}: {response.status_code},"
                        f" not {expected}"
                    )

    assert problems == []


def test_each_use_of_each_organization_route_answers_by_the_role_table(rows):
    problems = []
    for use in ORGANIZATION_USES:
        for caller, client in rows.clients.items():
            with transaction.atomic():
                response = getattr(client, use.method)(
                    reverse(use.route, kwargs=use.path(rows)),
                    use.body_for(rows),
                    format="json",
                )
                transaction.set_rollback(True)
            expected = use.allowed if allowed(caller, use.on_erp, use.actions) else 403
            if response.status_code != expected:
                problems.append(
                    f"{use.method.upper()} {use.route} {use.body_for(rows)} "
                    f"{use.path(rows)}"
                    f" as {caller}: {response.status_code}, not {expected}"
                )

    assert problems == []


def test_every_route_that_changes_something_has_a_use_here():
    changing: set[tuple[str, str]] = set()

    def walk(patterns: list[Any]) -> None:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns)
                continue
            view = getattr(entry.callback, "cls", None)
            changing.update(
                (entry.name, method) for method in UNSAFE if hasattr(view, method)
            )

    walk(get_resolver(django_settings.ROOT_URLCONF).url_patterns)

    uses = {(u.route, u.method) for u in USES}
    uses |= {(u.route, u.method) for u in ORGANIZATION_USES}
    # A route a member in no team may call may still need an action of others.
    assert changing - READER_MAY_CHANGE <= uses <= changing
