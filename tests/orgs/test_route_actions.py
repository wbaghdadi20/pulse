"""Each route that changes something, called by each kind of caller on a monitor of
a team and on one in no team, or once for a route about the organization itself,
against the role table as tests/orgs/test_policy.py writes it out: 2xx where the
table allows every action the use of the route needs, 403 elsewhere. A route
checked for the wrong action (a delete checked as a change) fails here; a route that
changes something and has no use below fails too. The map is the design's
(docs/design/teams-roles-and-signals.md, 4.4). API keys are callers too: each gets the
answer of a person with its roles, except a use that needs an action no key does
(orgs.policy.KEY_NEVER), which is 403 `key_not_allowed`."""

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
from monitors.models import AlertRoute, Monitor, Tag
from notifications import ping
from notifications import services as notifications
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from orgs import invites
from orgs.limits import Limits
from orgs.models import Membership
from orgs.policy import KEY_NEVER, Action, SecondFactor
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    client_with_key,
    create_api_key,
    create_destination,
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
    # What an API key needs instead, where it differs from a person.
    key_actions: frozenset[Action] | None = None
    # Called on the monitor once deleted.
    deleted: bool = False

    def needs(self, caller: str) -> frozenset[Action]:
        if caller in KEY_CALLERS and self.key_actions is not None:
            return self.key_actions
        return self.actions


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
    # Naming anyone but yourself, or nobody, is setting the contact. A key's own
    # monitor has no contact: naming nobody is naming itself.
    Use(
        "monitor-list",
        "post",
        frozenset({C.CREATE_MONITOR, C.SET_CONTACT}),
        201,
        new_monitor(contact_id=None),
        key_actions=frozenset({C.CREATE_MONITOR}),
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
    Use("monitor-tag", "put", frozenset({C.TAG_MONITOR}), 204),
    Use("monitor-tag", "delete", frozenset({C.TAG_MONITOR}), 204),
    Use("monitor-check", "post", frozenset({C.CHECK_MONITOR}), 200),
    Use("monitor-restore", "post", frozenset({C.DELETE_MONITOR}), 200, deleted=True),
    Use(
        "monitor-restore",
        "post",
        frozenset({C.DELETE_MONITOR}),
        200,
        public=True,
        deleted=True,
    ),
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
    query: str = ""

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
    # 409: Pulse sends no mail here, which is checked after the role.
    OrganizationUse(
        "invite-resend",
        "post",
        frozenset({C.INVITE_MEMBER}),
        409,
        path=lambda rows: {"pk": rows.invites[Membership.Role.MEMBER]},
    ),
    OrganizationUse(
        "invite-resend",
        "post",
        frozenset({C.INVITE_MEMBER, C.INVITE_ADMIN}),
        409,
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
    OrganizationUse("organization", "delete", frozenset({C.DELETE_ORGANIZATION}), 202),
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
    # Spare has no monitor and no key: deleting ERP or Payroll would be a 409 for
    # everyone allowed.
    OrganizationUse(
        "team-detail",
        "delete",
        frozenset({C.DELETE_TEAM}),
        204,
        path=lambda rows: {"pk": rows.teams["Spare"]},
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
    OrganizationUse(
        "api-key-list",
        "post",
        frozenset({C.MANAGE_API_KEYS}),
        201,
        {"name": "new", "team_id": None, "role": "member", "expires_in_days": 1},
    ),
    OrganizationUse(
        "api-key-detail",
        "delete",
        frozenset({C.MANAGE_API_KEYS}),
        204,
        path=lambda rows: {"pk": rows.key},
    ),
    OrganizationUse(
        "destination-list",
        "post",
        frozenset({C.MANAGE_DESTINATIONS}),
        201,
        {"name": "new", "type": "webhook", "url": "https://hooks.example.com/x"},
    ),
    OrganizationUse(
        "destination-detail",
        "patch",
        frozenset({C.MANAGE_DESTINATIONS}),
        200,
        {"status": "inactive"},
        path=lambda rows: {"pk": rows.destination},
    ),
    OrganizationUse(
        "destination-detail",
        "delete",
        frozenset({C.MANAGE_DESTINATIONS}),
        204,
        path=lambda rows: {"pk": rows.destination},
        query="?confirm=true",
    ),
    OrganizationUse(
        "destination-restore",
        "post",
        frozenset({C.MANAGE_DESTINATIONS}),
        200,
        path=lambda rows: {"pk": rows.deleted_destination},
    ),
    OrganizationUse(
        "destination-ping",
        "post",
        frozenset({C.MANAGE_DESTINATIONS}),
        202,
        path=lambda rows: {"pk": rows.destination},
    ),
    OrganizationUse(
        "route-list",
        "post",
        frozenset({C.MANAGE_ROUTES}),
        201,
        lambda rows: {"destination_id": rows.destination},
    ),
    OrganizationUse(
        "route-detail",
        "patch",
        frozenset({C.MANAGE_ROUTES}),
        200,
        {"enabled": False},
        path=lambda rows: {"pk": rows.alert_route},
    ),
    OrganizationUse(
        "route-detail",
        "delete",
        frozenset({C.MANAGE_ROUTES}),
        204,
        path=lambda rows: {"pk": rows.alert_route},
    ),
    OrganizationUse(
        "tag-list", "post", frozenset({C.MANAGE_TAGS}), 201, {"name": "new"}
    ),
    OrganizationUse(
        "tag-detail",
        "patch",
        frozenset({C.MANAGE_TAGS}),
        200,
        {"name": "renamed"},
        path=lambda rows: {"pk": rows.tag},
    ),
    OrganizationUse(
        "tag-detail",
        "delete",
        frozenset({C.MANAGE_TAGS}),
        204,
        path=lambda rows: {"pk": rows.tag},
    ),
    OrganizationUse(
        "delivery-retry",
        "post",
        frozenset({C.MANAGE_DESTINATIONS}),
        202,
        path=lambda rows: {"pk": rows.failed_delivery},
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
# Each key caller's role and team, and the person with the same roles.
KEY_CALLERS: dict[str, tuple[str, str | None, str]] = {
    "organization admin key": ("admin", None, "admin"),
    "organization member key": ("member", None, "member in no team"),
    "ERP lead key": ("lead", "ERP", "lead of ERP"),
    "ERP member key": ("member", "ERP", "member of ERP"),
    "Payroll lead key": ("lead", "Payroll", "lead of Payroll"),
}
KEY_REFUSED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
ROLE_REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}


def allowed(caller: str, in_team: bool, actions: frozenset[Action]) -> bool:
    if caller in KEY_CALLERS:
        if actions & KEY_NEVER:
            return False
        caller = KEY_CALLERS[caller][2]
    role, place = CALLERS[caller]
    if role in (OWNER, ADMIN):
        return all(role in EXPECTED[action] for action in actions)
    return in_team and all(place in EXPECTED[action] for action in actions)


def refused_to_keys(
    caller: str, in_team: bool, actions: frozenset[Action], response: Any
) -> bool:
    """A key whose roles allow the rest of what a use needs, refused an action no key
    does, is told so; one its roles refuse anyway may be told that first."""
    if caller not in KEY_CALLERS or not actions & KEY_NEVER:
        return True
    if allowed(KEY_CALLERS[caller][2], in_team, actions - KEY_NEVER):
        return bool(response.json() == KEY_REFUSED)
    return response.json() in (KEY_REFUSED, ROLE_REFUSED)


@pytest.fixture(autouse=True)
def no_rate_limits(settings) -> None:
    """Over a hundred requests from one address. Each key sends fewer than its own
    limit, and all of them fewer than the organization's."""
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 100_000


@dataclass(frozen=True)
class Rows:
    clients: dict[str, APIClient]
    monitors: dict[tuple[bool, bool], Monitor]  # (in ERP, public)
    invites: dict[str, int]  # a pending invite's id, by the role it gives
    targets: dict[str, int]  # a membership no caller holds, by its role
    teams: dict[str, int]  # ERP's, Payroll's and Spare's ids
    in_erp: dict[str, int]  # the membership in ERP of someone who is no caller, by role
    key: int  # a key no caller holds
    destination: int
    deleted_destination: int
    alert_route: int  # to `destination`
    tag: int
    failed_delivery: int  # to `destination`


@pytest.fixture
def rows(acme, fake_check, monkeypatch) -> Rows:
    # Every caller tests the same destination within the minute.
    many = Limits(destination_pings_per_minute=1000, destination_pings_per_hour=1000)
    monkeypatch.setattr(ping, "limits_of", lambda org: many)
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
    spare = create_team("Spare", {})
    teams = {"ERP": erp, "Payroll": payroll}
    for name, (role, team, _) in KEY_CALLERS.items():
        _, secret = create_api_key(role, team=teams[team] if team else None)
        clients[name] = client_with_key(secret)
    other_key, _ = create_api_key("member", name="no caller's")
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
            people["owner"],
            f"invited-{role}@example.com",
            role,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        ).invite.pk
        for role in (Membership.Role.MEMBER, Membership.Role.ADMIN)
    }
    targets = {
        str(role): membership_of(
            User.objects.create_user(f"target-{role}@example.com"), role=role
        ).pk
        for role in (Membership.Role.MEMBER, Membership.Role.ADMIN)
    }
    destination = create_destination("On-call")
    return Rows(
        clients,
        monitors,
        pending,
        targets,
        {"ERP": erp.pk, "Payroll": payroll.pk, "Spare": spare.pk},
        {role: membership.pk for role, membership in in_erp.items()},
        other_key.pk,
        destination.pk,
        create_destination("Old", deleted=True).pk,
        AlertRoute.objects.get(destination=destination).pk,
        Tag.objects.create(name="payments").pk,
        failed_delivery_to(destination),
    )


def failed_delivery_to(destination: Destination) -> int:
    notification = notifications.notify(
        kind="report.ready",
        payload={},
        destination_ids=[destination.pk],
        dedup_key="report:refused",
        occurred_at=timezone.now(),
    )
    failed = notification.deliveries.get()
    Delivery.objects.filter(pk=failed.pk).update(
        status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
    )
    return failed.pk


def call(client: APIClient, use: Use, monitor: Monitor) -> Any:
    """One request, its changes undone afterwards: each call sees the same rows."""
    kwargs = {} if use.route == "monitor-list" else {"pk": monitor.pk}
    if use.route == "monitor-tag":
        kwargs["tag_id"] = Tag.objects.get().pk
    with transaction.atomic():
        if use.deleted:
            now = timezone.now()
            Monitor.objects.filter(pk=monitor.pk).update(
                deleted_at=now, purge_after=now + timedelta(days=7)
            )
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
                needs = use.needs(caller)
                expected = use.everyone_gets or (
                    use.allowed if allowed(caller, in_erp, needs) else 403
                )
                if response.status_code != expected or (
                    expected == 403
                    and not refused_to_keys(caller, in_erp, needs, response)
                ):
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
                    reverse(use.route, kwargs=use.path(rows)) + use.query,
                    use.body_for(rows),
                    format="json",
                )
                transaction.set_rollback(True)
            expected = use.allowed if allowed(caller, use.on_erp, use.actions) else 403
            if response.status_code != expected or (
                expected == 403
                and not refused_to_keys(caller, use.on_erp, use.actions, response)
            ):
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


# ---- An owner or admin acts only from a proven session ---------------------------
# Every route they may use answers 403 to them from a session that has not proven
# their second factor (docs/adr/0056-mfa.md, Q2).

NOT_ENROLLED = {
    "detail": "Set up a second factor first: POST /me/mfa.",
    "code": "mfa_enrollment_required",
}
NOT_PROVEN = {"detail": "Confirm with a code: POST /reauth.", "code": "mfa_required"}


def unproven(rows: Rows) -> dict[str, tuple[str, APIClient, dict[str, str]]]:
    """The owner and the admin of the role table in new sessions not proven, and an
    admin with no second factor: each with the role it acts as, and its answer."""
    owner, admin = (User.objects.get(email=f"caller-{n}@example.com") for n in range(2))
    newcomer = User.objects.create_user("admin-without-a-factor@example.com")
    membership_of(newcomer, role=Membership.Role.ADMIN)
    return {
        "owner, not proven": (OWNER, client_for(owner, factor="enrolled"), NOT_PROVEN),
        "admin, not proven": (ADMIN, client_for(admin, factor="enrolled"), NOT_PROVEN),
        "admin, no factor": (ADMIN, client_for(newcomer, factor="none"), NOT_ENROLLED),
    }


def refused_so(response: Any, refusal: dict[str, str]) -> bool:
    return bool(response.status_code == 403 and response.json() == refusal)


def test_every_route_an_owner_or_admin_may_use_needs_their_proven_factor(rows):
    problems = []
    callers = unproven(rows)
    for use in USES:
        if use.everyone_gets is not None:
            continue
        for in_erp in (True, False):
            monitor = rows.monitors[in_erp, use.public]
            for name, (role, client, refusal) in callers.items():
                if not allowed(role, in_erp, use.actions):
                    continue
                response = call(client, use, monitor)
                if not refused_so(response, refusal):
                    problems.append(
                        f"{use.method.upper()} {use.route} {use.body(monitor)} as "
                        f"{name}: {response.status_code} {response.content!r}"
                    )

    assert problems == []


def test_every_organization_route_an_owner_or_admin_may_use_needs_it_too(rows):
    problems = []
    for name, (role, client, refusal) in unproven(rows).items():
        for use in ORGANIZATION_USES:
            if not allowed(role, use.on_erp, use.actions):
                continue
            with transaction.atomic():
                response = getattr(client, use.method)(
                    reverse(use.route, kwargs=use.path(rows)) + use.query,
                    use.body_for(rows),
                    format="json",
                )
                transaction.set_rollback(True)
            if not refused_so(response, refusal):
                problems.append(
                    f"{use.method.upper()} {use.route} {use.path(rows)} as {name}: "
                    f"{response.status_code} {response.content!r}"
                )

    assert problems == []


def test_an_admin_without_a_factor_still_reads_what_every_member_reads(rows):
    _, client, _ = unproven(rows)["admin, no factor"]

    assert client.get("/monitors/").status_code == 200
    assert client.get("/teams/").status_code == 200


def test_the_member_list_needs_the_owners_or_admins_proven_factor(rows):
    _, client, refusal = unproven(rows)["admin, not proven"]

    response = client.get("/members/")

    assert (response.status_code, response.json()) == (403, refusal)
