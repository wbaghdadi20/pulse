"""The tenancy test. Every tenant route, with every method it allows, is called as an
active member of acme, as a member of globex only, and as a person in no
organization: only the member gets anything but 404, and the status API answers all
three. A fourth caller, a member of acme in no team, reads what the member reads but
READER_MAY_NOT_READ and gets 403 on every unsafe method but those in
READER_MAY_CHANGE (docs/adr/0036).
Every public route is called by the same callers, and no answer shows another
organization's slug, name, members or monitors. Every call comes from a page on
another website, and only the status API answers it with CORS headers.

The routes come from the URL configuration and the methods from what the member is
not refused (405), so a route or method without a case below fails the test, naming
it. A new endpoint follows the response contract (tests/orgs/test_response_contract.py)
and gets its case here. A fifth caller, an `admin` API key of globex, gets the bad
token's 401 on every acme route but the status API's."""

import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.db import connection, transaction
from django.http import HttpRequest
from django.test import override_settings
from django.urls import (
    NoReverseMatch,
    URLPattern,
    URLResolver,
    get_resolver,
    resolve,
    reverse,
)
from django.utils import timezone
from django.utils.http import urlencode
from rest_framework.test import APIClient
from rest_framework.views import APIView

from accounts import services as accounts
from accounts.models import Session, User
from apikeys.models import ApiKey
from core.openapi import PulseSchemaGenerator
from monitors.models import Incident, Monitor
from notifications import ping
from notifications import services as notifications
from notifications.models import (
    Delivery,
    DeliveryStatus,
    Destination,
    DestinationType,
    Reason,
    Scope,
)
from notifications.secrets import seal_previous
from orgs import invites, middleware
from orgs.limits import Limits
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor, role_needs_second_factor
from orgs.services import create_organization
from orgs.tenancy import current_schema, request_schema
from teams.models import Team, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    create_api_key,
    create_destination,
    create_monitor,
    create_team,
    enrol,
    handed,
    membership_of,
    postgres_schema,
    schema_of,
)

pytestmark = pytest.mark.django_db

METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
UNSAFE = {"post", "put", "patch", "delete"}
# Unsafe tenant routes a member in no team may call, each added by the work that
# builds it, with its route. Stepping down as a monitor's contact: the reader is the
# contact of the monitor in the paths. Leaving a team needs being in one: the reader
# in no team gets 403 for someone else's place (tests/teams/test_team_members.py).
# Leaving the organization: anyone in it but its owner.
READER_MAY_CHANGE: set[tuple[str, str]] = {
    ("monitor-contact", "delete"),
    ("organization-leave", "post"),
}
# Safe tenant routes a member in no team may not call: the organization's people,
# keys and destinations, the owner's and admins' to see.
READER_MAY_NOT_READ = {
    ("invite-list", "get"),
    ("invite-list", "head"),
    ("member-list", "get"),
    ("member-list", "head"),
    ("api-key-list", "get"),
    ("api-key-list", "head"),
    ("destination-list", "get"),
    ("destination-list", "head"),
    ("destination-deleted-list", "get"),
    ("destination-deleted-list", "head"),
    ("destination-detail", "get"),
    ("destination-detail", "head"),
    ("delivery-list", "get"),
    ("delivery-list", "head"),
    ("delivery-detail", "get"),
    ("delivery-detail", "head"),
}
REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}
NOT_FOUND = {"detail": "Not found."}
INVALID = {"detail": "Invalid or expired token."}
OTHER_KEY = "globex key"
PASSWORD = "a long passphrase for the tenancy test"
# Every caller sends it, as a script on another website would.
ORIGIN = "https://elsewhere.example"
# The only routes that may answer with CORS headers.
CORS_ROUTES = {"status-page"}


@dataclass(frozen=True)
class Case:
    """What an active member of acme gets; `public`: everyone gets it. In `body`,
    "{caller}" becomes the caller's name, for bodies that must differ per caller,
    "{refresh}" their refresh token, "{invite}" the token of an invite for them and
    "{admin}" the membership id of an admin of acme who is no caller.
    `docs`: the API's documentation, whose examples are in acme's names; it holds
    no data, so instead of no other organization's secrets every caller gets the
    same bytes. `unenrolled`: on a public route, what a caller without a second
    factor gets when it differs (the member and other, owners, have one). `reader`:
    what a member in no team gets when it differs from the member, the owner."""

    member: int
    body: dict[str, Any] | None = None
    public: bool = False
    docs: bool = False
    unenrolled: int | None = None
    reader: int | None = None


TENANT_CASES: dict[tuple[str, str], Case] = {
    ("organization", "get"): Case(200),
    ("organization", "head"): Case(200),
    ("organization", "options"): Case(200),
    ("organization", "delete"): Case(202),
    ("invite-list", "get"): Case(200),
    ("invite-list", "head"): Case(200),
    ("invite-list", "options"): Case(200),
    ("invite-list", "post"): Case(201, {"email": "new@example.com", "role": "admin"}),
    ("invite-detail", "delete"): Case(204),
    ("invite-detail", "options"): Case(200),
    # Pulse sends no mail in these tests: nothing to resend (docs/adr/0050).
    ("invite-resend", "post"): Case(409),
    ("invite-resend", "options"): Case(200),
    ("member-list", "get"): Case(200),
    ("member-list", "head"): Case(200),
    ("member-list", "options"): Case(200),
    ("member-detail", "patch"): Case(200, {"role": "admin"}),
    ("member-detail", "delete"): Case(204),
    ("member-detail", "options"): Case(200),
    # The owner leaves last.
    ("organization-leave", "post"): Case(409, reader=204),
    ("organization-leave", "options"): Case(200),
    ("ownership", "post"): Case(200, {"membership_id": "{admin}"}),
    ("ownership", "options"): Case(200),
    ("monitor-list", "get"): Case(200),
    ("monitor-list", "head"): Case(200),
    ("monitor-list", "options"): Case(200),
    ("monitor-list", "post"): Case(201, {**MONITOR_PAYLOAD, "name": "added"}),
    ("monitor-detail", "get"): Case(200),
    ("monitor-detail", "head"): Case(200),
    ("monitor-detail", "options"): Case(200),
    ("monitor-detail", "patch"): Case(200, {"name": "renamed"}),
    ("monitor-detail", "delete"): Case(204),
    ("monitor-deleted-list", "get"): Case(200),
    ("monitor-deleted-list", "head"): Case(200),
    ("monitor-deleted-list", "options"): Case(200),
    ("monitor-restore", "post"): Case(200),
    ("monitor-restore", "options"): Case(200),
    ("monitor-team", "put"): Case(200, {"team_id": None}),
    ("monitor-team", "options"): Case(200),
    ("monitor-contact", "put"): Case(200, {"contact_id": None}),
    ("monitor-contact", "delete"): Case(204),
    ("monitor-contact", "options"): Case(200),
    ("monitor-check", "options"): Case(200),
    ("monitor-check", "post"): Case(200),
    ("monitor-uptime", "get"): Case(200),
    ("monitor-uptime", "head"): Case(200),
    ("monitor-uptime", "options"): Case(200),
    ("monitor-breakdown", "get"): Case(200),
    ("monitor-breakdown", "head"): Case(200),
    ("monitor-breakdown", "options"): Case(200),
    ("reliability", "get"): Case(200),
    ("reliability", "head"): Case(200),
    ("reliability", "options"): Case(200),
    ("reliability-teams", "get"): Case(200),
    ("reliability-teams", "head"): Case(200),
    ("reliability-teams", "options"): Case(200),
    ("reliability-monitors", "get"): Case(200),
    ("reliability-monitors", "head"): Case(200),
    ("reliability-monitors", "options"): Case(200),
    ("monitor-incidents", "options"): Case(200),
    ("monitor-incidents", "post"): Case(201, {"cause": "planned"}),
    ("monitor-alerts", "get"): Case(200),
    ("monitor-alerts", "head"): Case(200),
    ("monitor-alerts", "options"): Case(200),
    ("team-list", "get"): Case(200),
    ("team-list", "head"): Case(200),
    ("team-list", "options"): Case(200),
    ("team-list", "post"): Case(201, {"name": "added"}),
    ("team-detail", "get"): Case(200),
    ("team-detail", "head"): Case(200),
    ("team-detail", "options"): Case(200),
    ("team-detail", "patch"): Case(200, {"name": "renamed"}),
    # acme-web is in the team: the member gets as far as the rule that keeps it.
    ("team-detail", "delete"): Case(409),
    ("team-member-list", "options"): Case(200),
    (
        "team-member-list",
        "post",
    ): Case(201, {"email": "acme-colleague@example.com", "role": "member"}),
    ("team-member-detail", "options"): Case(200),
    ("team-member-detail", "patch"): Case(200, {"role": "lead"}),
    ("team-member-detail", "delete"): Case(204),
    ("api-key-list", "get"): Case(200),
    ("api-key-list", "head"): Case(200),
    ("api-key-list", "options"): Case(200),
    (
        "api-key-list",
        "post",
    ): Case(
        201, {"name": "deploy", "team_id": None, "role": "member", "expires_in_days": 1}
    ),
    ("api-key-detail", "delete"): Case(204),
    ("api-key-detail", "options"): Case(200),
    ("destination-list", "get"): Case(200),
    ("destination-list", "head"): Case(200),
    ("destination-list", "options"): Case(200),
    (
        "destination-list",
        "post",
    ): Case(201, {"name": "added", "type": "webhook", "url": "https://h.example/x"}),
    ("destination-deleted-list", "get"): Case(200),
    ("destination-deleted-list", "head"): Case(200),
    ("destination-deleted-list", "options"): Case(200),
    ("destination-detail", "get"): Case(200),
    ("destination-detail", "head"): Case(200),
    ("destination-detail", "options"): Case(200),
    ("destination-detail", "patch"): Case(200, {"name": "renamed"}),
    ("destination-detail", "delete"): Case(204),
    ("destination-restore", "post"): Case(200),
    ("destination-restore", "options"): Case(200),
    ("destination-rotate", "post"): Case(200, {"mode": "immediate"}),
    ("destination-rotate", "options"): Case(200),
    ("destination-previous-secret", "delete"): Case(204),
    ("destination-previous-secret", "options"): Case(200),
    ("destination-ping", "post"): Case(202),
    ("destination-ping", "options"): Case(200),
    ("delivery-list", "get"): Case(200),
    ("delivery-list", "head"): Case(200),
    ("delivery-list", "options"): Case(200),
    ("delivery-detail", "get"): Case(200),
    ("delivery-detail", "head"): Case(200),
    ("delivery-detail", "options"): Case(200),
    ("delivery-retry", "post"): Case(202),
    ("delivery-retry", "options"): Case(200),
    ("status-page", "get"): Case(200, public=True),
    ("status-page", "head"): Case(200, public=True),
    ("status-page", "options"): Case(204, public=True),
    ("status-live", "get"): Case(200, public=True),
}

# Outside /t/: about the person or the process, the same answer whoever calls.
SIGNUP = {
    "email": "{caller}-signs-up@example.com",
    "password": PASSWORD,
    "organization_name": "New",
    "slug": "{caller}-new",
}
PUBLIC_CASES: dict[tuple[str, str], Case] = {
    ("health", "get"): Case(200, public=True),
    ("health", "head"): Case(200, public=True),
    ("health", "options"): Case(200, public=True),
    ("ready", "get"): Case(200, public=True),
    ("ready", "head"): Case(200, public=True),
    ("ready", "options"): Case(200, public=True),
    ("ready_pipeline", "get"): Case(200, public=True),
    ("ready_pipeline", "head"): Case(200, public=True),
    ("ready_pipeline", "options"): Case(200, public=True),
    ("signup", "post"): Case(201, SIGNUP, public=True),
    ("signup", "options"): Case(200, public=True),
    # An account without a second factor: the others' answer is the code step's.
    ("login", "post"): Case(
        200, {"email": "nobody@example.com", "password": PASSWORD}, public=True
    ),
    ("login", "options"): Case(200, public=True),
    ("login-mfa", "post"): Case(
        400, {"challenge": "not-a-challenge", "code": "not a code"}, public=True
    ),
    ("login-mfa", "options"): Case(200, public=True),
    ("token-refresh", "post"): Case(200, {"refresh_token": "{refresh}"}, public=True),
    ("token-refresh", "options"): Case(200, public=True),
    ("reauth", "post"): Case(400, {"password": PASSWORD}, public=True, unenrolled=200),
    ("reauth", "options"): Case(200, public=True),
    # Pulse sends no mail here, so these routes do not exist.
    ("password-reset", "post"): Case(
        404, {"email": "{caller}@example.com"}, public=True
    ),
    ("password-reset", "options"): Case(200, public=True),
    ("password-reset-confirm", "post"): Case(
        404, {"token": "t", "password": PASSWORD}, public=True
    ),
    ("password-reset-confirm", "options"): Case(200, public=True),
    ("logout", "post"): Case(204, public=True),
    ("logout", "options"): Case(200, public=True),
    ("logout-all", "post"): Case(204, public=True),
    ("logout-all", "options"): Case(200, public=True),
    ("my-sessions", "get"): Case(200, public=True),
    ("my-sessions", "head"): Case(200, public=True),
    ("my-sessions", "options"): Case(200, public=True),
    # The member's own session; to the others it is someone else's: 404.
    ("my-session", "delete"): Case(204),
    ("my-session", "options"): Case(200, public=True),
    ("my-activity", "get"): Case(200, public=True),
    ("my-activity", "head"): Case(200, public=True),
    ("my-activity", "options"): Case(200, public=True),
    # No caller has a second factor: removing one and new codes find none.
    ("my-mfa", "delete"): Case(409, public=True, unenrolled=404),
    ("my-mfa", "options"): Case(200, public=True),
    ("my-mfa", "post"): Case(201, public=True),
    ("my-mfa-confirm", "post"): Case(400, {"code": "not a code"}, public=True),
    ("my-mfa-confirm", "options"): Case(200, public=True),
    ("my-mfa-recovery-codes", "post"): Case(200, public=True, unenrolled=404),
    ("my-mfa-recovery-codes", "options"): Case(200, public=True),
    ("my-organizations", "get"): Case(200, public=True),
    ("my-organizations", "head"): Case(200, public=True),
    ("my-organizations", "options"): Case(200, public=True),
    # acme is not deleted: everyone gets the unknown slug's 404.
    ("organization-restore", "post"): Case(404, public=True),
    ("organization-restore", "options"): Case(200, public=True),
    # Each caller's own invite, into initech: no caller is a member there.
    ("invite-accept", "post"): Case(201, {"token": "{invite}"}, public=True),
    ("invite-accept", "options"): Case(200, public=True),
    ("schema", "get"): Case(200, public=True, docs=True),
    ("schema", "head"): Case(200, public=True, docs=True),
    ("schema", "options"): Case(200, public=True, docs=True),
    ("docs", "get"): Case(200, public=True, docs=True),
    ("docs", "head"): Case(200, public=True, docs=True),
    ("docs", "options"): Case(200, public=True, docs=True),
}


@dataclass(frozen=True)
class Rows:
    """Acme's rows the paths are filled from, and what would show a leak."""

    monitor: Monitor
    incident: Incident
    team: Team
    invite: Invite
    key: ApiKey
    destination: Destination
    deleted_destination: Destination
    colleague: Membership
    # An admin, whom the organization can be handed to.
    admin: Membership
    # In the team, as a member.
    teammate: Membership
    # The member's session: someone else's to the other callers, so theirs is a 404.
    member_session: uuid.UUID
    # Per caller: the token of an invite into a third organization.
    invite_tokens: dict[str, str]
    # Per organization: strings only its own members may see.
    secrets: dict[str, set[str]]
    # Deleted, in the team: what the restore route takes.
    deleted: Monitor
    # To acme-hook.
    delivery: Delivery
    # To acme-hook, refused by it: what the retry route takes.
    failed: Delivery


# Path parameters, by name, or by route and name where routes give one name
# different meanings: a route taking one not listed here fails the test.
FILLERS: dict[str, Callable[[Rows], Any]] = {
    "pk": lambda rows: rows.monitor.pk,
    "monitor-restore pk": lambda rows: rows.deleted.pk,
    "team-detail pk": lambda rows: rows.team.pk,
    "team-member-list pk": lambda rows: rows.team.pk,
    "team-member-detail pk": lambda rows: rows.team.pk,
    "membership_id": lambda rows: rows.teammate.pk,
    "invite-detail pk": lambda rows: rows.invite.pk,
    "invite-resend pk": lambda rows: rows.invite.pk,
    "member-detail pk": lambda rows: rows.colleague.pk,
    "api-key-detail pk": lambda rows: rows.key.pk,
    "destination-detail pk": lambda rows: rows.destination.pk,
    "destination-restore pk": lambda rows: rows.deleted_destination.pk,
    "destination-rotate pk": lambda rows: rows.destination.pk,
    "destination-previous-secret pk": lambda rows: rows.destination.pk,
    "destination-ping pk": lambda rows: rows.destination.pk,
    "delivery-detail pk": lambda rows: rows.delivery.pk,
    "delivery-retry pk": lambda rows: rows.failed.pk,
    "session_id": lambda rows: rows.member_session,
    "slug": lambda rows: "acme",
}


def filler(route: str, parameter: str) -> Callable[[Rows], Any] | None:
    return FILLERS.get(f"{route} {parameter}", FILLERS.get(parameter))


@dataclass(frozen=True)
class Caller:
    name: str
    client: APIClient
    refresh_token: str
    slugs: set[str | None]  # the organizations they are an active member of
    enrolled: bool = False


def caller(
    name: str, *orgs: Organization, role: Membership.Role = Membership.Role.OWNER
) -> Caller:
    """A person logged in, with `role` in each of `orgs`; an owner or admin with a
    second factor, proven by the session. Each call is rolled back, so their refresh
    token works in every one."""
    user = User.objects.create_user(f"{name}@example.com", password=PASSWORD)
    for org in orgs:
        membership_of(user, org, role=role)
    enrolled = bool(orgs) and role_needs_second_factor(role)
    if enrolled:
        enrol(user)
    issued = accounts.start_session(user, proven=enrolled)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {issued.access_token}", HTTP_ORIGIN=ORIGIN
    )
    return Caller(
        name, client, issued.refresh_token, {org.slug for org in orgs}, enrolled
    )


@pytest.fixture
def callers(acme, globex) -> list[Caller]:
    """The member is acme's owner; the reader a member of acme in no team."""
    return [
        caller("member", acme),
        caller("other", globex),
        caller("nobody"),
        caller("reader", acme, role=Membership.Role.MEMBER),
    ]


@pytest.fixture
def rows(callers, acme, globex, fake_check, monkeypatch) -> Rows:
    # Every caller tests the same destination within the minute.
    many = Limits(destination_pings_per_minute=1000, destination_pings_per_hour=1000)
    monkeypatch.setattr(ping, "limits_of", lambda org: many)
    member = Membership.objects.get(organization=acme, user__email="member@example.com")
    teammate = membership_of(
        User.objects.create_user("acme-teammate@example.com"),
        acme,
        Membership.Role.MEMBER,
    )
    team = create_team("acme-erp", {member: TeamRole.LEAD, teammate: TeamRole.MEMBER})
    reader = Membership.objects.get(organization=acme, user__email="reader@example.com")
    monitor = create_monitor(reader, name="acme-web", is_public=True, team=team)
    incident = Incident.objects.create(
        monitor=monitor, cause="acme-outage", resolved_at=timezone.now()
    )
    deleted = create_monitor(reader, name="acme-retired", team=team)
    Monitor.objects.filter(pk=deleted.pk).update(
        deleted_at=timezone.now(), purge_after=timezone.now() + timedelta(days=7)
    )
    invite = invites.create_invite(
        member,
        "acme-invitee@example.com",
        Membership.Role.MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    ).invite
    colleague = membership_of(
        User.objects.create_user("acme-colleague@example.com"),
        acme,
        Membership.Role.MEMBER,
    )
    admin = membership_of(
        User.objects.create_user("acme-admin@example.com"),
        acme,
        Membership.Role.ADMIN,
    )
    key, _ = create_api_key("member", name="acme-deploy", created_by=member)
    destination = create_destination("acme-hook")
    # In a planned rotation: what the previous-secret route ends.
    seal_previous(destination, "whsec_old", timezone.now() + timedelta(days=1))
    destination.save()
    deleted_destination = create_destination("acme-old-hook", deleted=True)
    (delivery,) = notifications.notify(
        kind="incident.opened",
        payload={},
        destination_ids=[destination.pk],
        dedup_key="acme-alert",
        occurred_at=timezone.now(),
    ).deliveries.all()
    (failed,) = notifications.notify(
        kind="incident.opened",
        payload={},
        destination_ids=[destination.pk],
        dedup_key="acme-refused-alert",
        occurred_at=timezone.now(),
    ).deliveries.all()
    Delivery.objects.filter(pk=failed.pk).update(
        status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
    )
    with globex:
        theirs = Membership.objects.get(organization=globex)
        create_team("globex-payroll", {theirs: TeamRole.LEAD})
        create_monitor(theirs, name="globex-api", is_public=True)
    initech_owner = membership_of(
        User.objects.create_user("initech-owner@example.com"),
        create_organization("Initech", "initech", by="test"),
        Membership.Role.OWNER,
    )
    tokens = {
        caller.name: handed(
            invites.create_invite(
                initech_owner,
                f"{caller.name}@example.com",
                Membership.Role.MEMBER,
                recent_password=True,
                factor=SecondFactor.PROVEN,
            )
        )
        for caller in callers
    }
    return Rows(
        monitor,
        incident,
        team,
        invite,
        key,
        destination,
        deleted_destination,
        colleague,
        admin,
        teammate,
        Session.objects.get(user__email="member@example.com").pk,
        tokens,
        secrets={
            "acme": {
                "acme",
                "Acme",
                "member@example.com",
                "acme-web",
                "acme-outage",
                "acme-erp",
                "acme-invitee@example.com",
                "acme-colleague@example.com",
                "acme-teammate@example.com",
                "acme-admin@example.com",
                "acme-deploy",
                "acme-retired",
                key.prefix,
                "acme-hook",
                "acme-old-hook",
            },
            "globex": {
                "globex",
                "Globex",
                "other@example.com",
                "globex-api",
                "globex-payroll",
            },
        },
        deleted=deleted,
        delivery=delivery,
        failed=failed,
    )


@pytest.fixture(autouse=True)
def no_rate_limits(settings) -> None:
    """Over a hundred requests from one address, a few to /signup and /login, and
    as many with another organization's key."""
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 100_000
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 100_000
    settings.PULSE_WRONG_KEY_LIMIT_PER_MINUTE = 100_000


Seen = list[tuple[str, str | None, str, str]]


class RecordSchemas:
    """Test middleware, last: for a view outside DRF, just before it runs, the
    schema the middleware set for the request, the connection's, and Postgres's own."""

    seen: Seen = []

    def __init__(self, get_response: Callable[[HttpRequest], Any]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> Any:
        return self.get_response(request)

    def process_view(self, request: HttpRequest, view: Any, *args: Any) -> None:
        if not hasattr(view, "cls"):  # DRF's views record after their checks
            self.seen.append(
                (
                    request.path,
                    request_schema(request),
                    current_schema(),
                    postgres_schema(),
                )
            )


@pytest.fixture(autouse=True)
def schemas_seen(settings, monkeypatch) -> Iterator[Seen]:
    """What each view saw: for DRF's, once authentication, permissions and throttles
    have run, the last code before the handler."""
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, f"{__name__}.RecordSchemas"]
    RecordSchemas.seen = []
    real = APIView.initial

    def initial(self, request, *args, **kwargs):
        real(self, request, *args, **kwargs)
        RecordSchemas.seen.append(
            (
                request.path,
                request_schema(request._request),
                current_schema(),
                postgres_schema(),
            )
        )

    monkeypatch.setattr(APIView, "initial", initial)
    yield RecordSchemas.seen
    RecordSchemas.seen = []


def entries(urlconf: str) -> Iterator[URLPattern]:
    def walk(patterns: list[Any]) -> Iterator[URLPattern]:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                yield from walk(entry.url_patterns)
            else:
                yield entry

    return walk(get_resolver(urlconf).url_patterns)


def routes(
    urlconf: str, rows: Rows, prefix: str = ""
) -> tuple[dict[str, str], list[str]]:
    """({route name: its path, filled from `rows`}, problems)."""
    found: dict[str, str] = {}
    problems: list[str] = []
    for entry in entries(urlconf):
        if not entry.name:
            problems.append(f"route {entry.pattern} has no name")
            continue
        if entry.name in found:
            problems.append(f"two routes are named {entry.name}")
            continue
        fillers = {p: filler(entry.name, p) for p in entry.pattern.converters}
        missing = {p for p, fill in fillers.items() if fill is None}
        if missing:
            problems.append(f"{entry.name} takes {missing}, nothing fills it")
            continue
        kwargs = {p: fill(rows) for p, fill in fillers.items() if fill is not None}
        try:
            path = reverse(entry.name, urlconf=urlconf, kwargs=kwargs)
        except NoReverseMatch:
            problems.append(f"{entry.name}: no path could be built for it")
            continue
        found[entry.name] = prefix + path
    return found, problems


def unused(value: Any) -> Any:
    """An id of the same type that no row has, or an address nobody has."""
    if isinstance(value, uuid.UUID):
        return uuid.uuid4()
    return "no-account@example.com" if isinstance(value, str) else 999_999


def call(client: APIClient, method: str, path: str, body: Any = None) -> Any:
    """One request, its changes undone afterwards: each call sees the same rows."""
    with transaction.atomic():
        if method in ("head", "trace"):
            response = client.generic(method.upper(), path)
        else:
            response = getattr(client, method)(path, body, format="json")
        transaction.set_rollback(True)
    return response


def filled(
    body: dict[str, Any] | None, caller: Caller, rows: Rows
) -> dict[str, Any] | None:
    if body is None:
        return None
    values = {
        "caller": caller.name,
        "refresh": caller.refresh_token,
        "invite": rows.invite_tokens.get(caller.name, ""),
        "admin": rows.admin.pk,
    }
    return {k: v.format(**values) if isinstance(v, str) else v for k, v in body.items()}


def tokens_in(response: Any) -> list[str]:
    is_json = response.headers.get("Content-Type") == "application/json"
    data = response.json() if is_json and response.content else None
    if not isinstance(data, dict):
        return []
    return [
        data[key] for key in ("access_token", "refresh_token", "key") if key in data
    ]


def cors_headers(response: Any) -> list[str]:
    return sorted(
        h for h in response.headers if h.lower().startswith("access-control-")
    )


def comparable(response: Any) -> tuple[int, bytes, dict[str, str]]:
    headers = {k: v for k, v in response.headers.items() if k != "X-Request-ID"}
    return response.status_code, response.content, headers


def but_for(sent: Iterable[Any], response: Any) -> tuple[int, bytes, dict[str, str]]:
    """A refusal may repeat the ids it was sent: "Monitor 7 not found.". In a page a
    small one could be any number."""
    status, content, headers = comparable(response)
    headers.pop("Content-Length", None)
    for value in sent if status >= 400 else ():
        content = re.sub(rb"\b%s\b" % re.escape(str(value).encode()), b"#", content)
    return status, content, headers


def sends_cors(name: str, slug: str | None) -> bool:
    return name in CORS_ROUTES and slug is not None


def expected_by(
    caller: Caller, case: Case, name: str, method: str, slug: str | None
) -> int:
    if case.public and not caller.enrolled and case.unenrolled is not None:
        return case.unenrolled
    if case.public or caller.name == "member":
        return case.member
    if caller.name == OTHER_KEY:
        return 401
    if caller.name != "reader" or slug is None:
        return 404
    if method in UNSAFE and (name, method) not in READER_MAY_CHANGE:
        return 403
    if (name, method) in READER_MAY_NOT_READ:
        return 403
    return case.reader or case.member


def problems_with(
    urlconf: str,
    cases: dict[tuple[str, str], Case],
    callers: list[Caller],
    rows: Rows,
    slug: str | None = None,
) -> list[str]:
    """Every way the routes of `urlconf`, served under /t/<slug>/ if a slug is given,
    break the contract or the cases."""
    paths, problems = routes(urlconf, rows, f"/t/{slug}" if slug else "")
    prober = callers[0].client  # the member: only they reach the views
    allowed = set()
    for name, path in paths.items():
        for method in METHODS:
            response = call(prober, method, path)
            if response.status_code != 405:
                allowed.add((name, method))
            elif (cors := cors_headers(response)) and not sends_cors(name, slug):
                problems.append(f"{name} {method.upper()} refused, sends {cors}")
    problems += [
        f"{n} {m.upper()} has no case" for n, m in sorted(allowed - set(cases))
    ]
    problems += [
        f"{n} {m.upper()} has a case but is not allowed"
        for n, m in sorted(set(cases) - allowed)
    ]
    for name, method in sorted(allowed & set(cases)):
        case = cases[name, method]
        first_body: bytes | None = None
        for caller in callers:
            response = call(
                caller.client, method, paths[name], filled(case.body, caller, rows)
            )
            gets = f"{name} {method.upper()} as {caller.name}"
            expected = expected_by(caller, case, name, method, slug)
            if (cors := cors_headers(response)) and not sends_cors(name, slug):
                problems.append(f"{gets} sends {cors}")
            if response.status_code != expected:
                problems.append(f"{gets}: {response.status_code}, not {expected}")
            elif expected == 403 and method != "head" and response.json() != REFUSED:
                problems.append(f"{gets}: {response.json()}, not {REFUSED}")
            elif expected == 404 and method != "head" and response.json() != NOT_FOUND:
                problems.append(f"{gets}: {response.json()}, not {NOT_FOUND}")
            elif expected == 401 and method != "head" and response.json() != INVALID:
                problems.append(f"{gets}: {response.json()}, not {INVALID}")
            elif expected == 404 and slug:
                nowhere = paths[name].replace(f"/t/{slug}/", "/t/nosuch/", 1)
                unknown = call(
                    caller.client, method, nowhere, filled(case.body, caller, rows)
                )
                if comparable(response) != comparable(unknown):
                    problems.append(f"{gets}: not the same answer as for {nowhere}")
            # The status API shows its own organization to anyone, nothing else.
            if case.docs:
                first_body = first_body or response.content
                if response.content != first_body:
                    problems.append(f"{gets}: not the same bytes as for the member")
                continue
            may_see = caller.slugs | ({slug} if case.public and slug else set())
            # A token is random text, and four letters of it could spell a slug.
            body = response.content.decode()
            for token in tokens_in(response):
                body = body.replace(token, "")
            for owner, secrets in rows.secrets.items():
                shown = sorted(s for s in secrets if s in body)
                if owner not in may_see and shown:
                    problems.append(f"{gets} shows {owner}'s {shown}")
    return problems


def test_every_tenant_route_and_method_follows_the_contract(
    callers, rows, globex, schemas_seen
):
    with globex:
        _, secret = create_api_key("admin", created_by=None)
    other_key = APIClient()
    other_key.credentials(HTTP_AUTHORIZATION=f"Bearer {secret}", HTTP_ORIGIN=ORIGIN)
    with_key = [*callers, Caller(OTHER_KEY, other_key, "", {"globex"})]
    # Called from globex: a request that did not enter acme would see globex's rows.
    with globex:
        problems = problems_with(
            django_settings.ROOT_URLCONF, TENANT_CASES, with_key, rows, slug="acme"
        )

    assert problems == []
    paths, _ = routes(django_settings.ROOT_URLCONF, rows, "/t/acme")
    assert {seen[0] for seen in schemas_seen} == set(paths.values()), "every view ran"
    assert {seen[1:] for seen in schemas_seen} == {(schema_of("acme"),) * 3}


# Open: sign-up's organization-creating path is the one most worth holding here;
# the closed answer is tests/accounts/test_signup_closed.py's.
@pytest.mark.usefixtures("open_signup")
def test_every_public_route_shows_no_other_organization(
    callers, rows, globex, schemas_seen
):
    with globex:
        problems = problems_with(
            django_settings.PUBLIC_SCHEMA_URLCONF, PUBLIC_CASES, callers, rows
        )

    assert problems == []
    assert {seen[1:] for seen in schemas_seen} == {(None, "public", "public")}


def stored(*organizations: Organization) -> dict[str, list[str]]:
    """Every row of `public` and of these organizations' schemas, per table."""
    schemas = ["public", *(org.schema_name for org in organizations)]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT format('%%I.%%I', schemaname, tablename) FROM pg_tables"
            " WHERE schemaname = ANY(%s) ORDER BY 1",
            [schemas],
        )
        tables = [name for (name,) in cursor.fetchall()]
        found = {}
        for table in tables:
            cursor.execute(f"SELECT t::text FROM {table} t ORDER BY 1")
            found[table] = [row for (row,) in cursor.fetchall()]
    return found


@dataclass(frozen=True)
class Own:
    """globex's rows, for its owner's requests at globex's URLs."""

    monitor: Monitor
    team: Team
    # To an email address.
    destination: Destination
    # An admin, in the team.
    admin: Membership


@pytest.fixture
def own(rows, globex) -> Own:
    """Ids count from 1 in each schema: globex's are above any of acme's and above
    `unused`, so none is equal and a page of `?after=` shows the same rows for both."""
    with globex:
        Monitor.objects.all().delete()
        Team.objects.all().delete()
        owner = Membership.objects.get(organization=globex)
        admin = membership_of(
            User.objects.create_user("globex-admin@example.com"),
            globex,
            Membership.Role.ADMIN,
        )
        # In no team.
        membership_of(
            User.objects.create_user("globex-newcomer@example.com"),
            globex,
            Membership.Role.MEMBER,
        )
        team = create_team("globex-erp", {admin: TeamRole.MEMBER}, pk=1_000_000)
        monitor = create_monitor(owner, name="globex-web", team=team, pk=1_000_000)
        destination = Destination.objects.create(
            pk=1_000_000,
            scope=Scope.ORGANIZATION,
            name="globex-mail",
            type=DestinationType.EMAIL,
            config={"to": "oncall@globex.example"},
        )
    return Own(monitor, team, destination, admin)


# As FILLERS, with globex's rows, by route and name: for the ids that must be the
# caller's own before another one is looked up.
OWN_FILLERS: dict[str, Callable[[Own], Any]] = {
    "monitor-team pk": lambda own: own.monitor.pk,
    "monitor-contact pk": lambda own: own.monitor.pk,
    "monitor-alerts pk": lambda own: own.monitor.pk,
    "team-member-list pk": lambda own: own.team.pk,
    "team-member-detail pk": lambda own: own.team.pk,
    "team-member-detail membership_id": lambda own: own.admin.pk,
    "destination-detail pk": lambda own: own.destination.pk,
}


@dataclass(frozen=True)
class Asked:
    """A request, and the ids in it that its answer may repeat."""

    path: str
    body: dict[str, Any] | None
    ids: list[Any]
    # What an answer that grants it holds of this one request: the field itself, the
    # new row's id and times.
    masked: frozenset[str] = frozenset()


def shape(asked: Asked, response: Any) -> Any:
    """What two answers must have in common: all but what `asked` says may differ."""
    status, content, headers = but_for(asked.ids, response)
    if status >= 400 or not asked.masked:
        return status, content, headers
    shown = {
        key: type(value).__name__ if key in asked.masked else value
        for key, value in response.json().items()
    }
    return status, shown, headers


def touched(
    before: dict[str, list[str]], after: dict[str, list[str]], may_add: bool
) -> bool:
    """Whether a row changed or went, or one came: where a request may add its own,
    one in `public` does not count."""
    return any(
        set(rows) - set(after[table])
        or (after[table] != rows and not (may_add and table.startswith("public.")))
        for table, rows in before.items()
    )


def told_apart(
    client: APIClient, method: str, theirs: Asked, nobodys: Asked, acme: Organization
) -> tuple[int, list[str]]:
    """(the status `theirs`, a request with ids of acme's, gets; what tells it from
    `nobodys`, the same with ids no row has, or changes a row of acme's)."""
    problems = []
    before = stored(acme)
    with transaction.atomic():
        found = getattr(client, method)(theirs.path, theirs.body, format="json")
        after = stored(acme)
        transaction.set_rollback(True)
    unknown = call(client, method, nobodys.path, nobodys.body)
    if shape(theirs, found) != shape(nobodys, unknown):
        problems.append("not an unused id's answer")
    if touched(before, after, may_add=bool(theirs.masked)):
        problems.append("changed a row")
    return found.status_code, problems


def test_an_id_of_another_organization_is_not_found_in_ones_own(
    callers, rows, own, acme
):
    """globex's owner, at globex's URLs, with the ids of acme's rows in the path: the
    404 an id nobody has gets. An id behind others is also tried with globex's own
    rows for those, or their 404 would come first. A route that takes a parameter and
    can't be tried fails, naming it."""
    other = callers[1]
    urlconf = django_settings.ROOT_URLCONF
    _, problems = routes(urlconf, rows)  # those it can't build are not tried below

    def asked(name: str, body: dict[str, Any] | None, ids: dict[str, Any]) -> Asked:
        path = "/t/globex" + reverse(name, urlconf=urlconf, kwargs=ids)
        return Asked(path, body, list(ids.values()))

    for entry in entries(urlconf):
        name, parameters = str(entry.name), list(entry.pattern.converters)
        theirs = {p: fill(rows) for p in parameters if (fill := filler(name, p))}
        if not parameters or len(theirs) < len(parameters):
            continue
        # OPTIONS looks nothing up: the same for any id.
        methods = sorted(m for n, m in TENANT_CASES if n == name and m != "options")
        if not methods:
            problems.append(f"{name} has no case")
        mine = {
            p: OWN_FILLERS[f"{name} {p}"](own)
            for p in parameters
            if f"{name} {p}" in OWN_FILLERS
        }
        nested = len(parameters) > 1
        if nested and len(mine) < len(parameters):
            missing = set(parameters) - set(mine)
            problems.append(f"{name} takes {missing}, no row of globex's fills it")
            continue
        for method in methods:
            body = filled(TENANT_CASES[name, method].body, other, rows)
            if nested:
                passes = call(other.client, method, asked(name, body, mine).path, body)
                if passes.status_code >= 400:
                    problems.append(
                        f"{name} {method.upper()}: {passes.status_code} to one's own"
                    )
            for position, parameter in enumerate(parameters):
                outer = {p: mine[p] for p in parameters[:position]}
                inner = {p: theirs[p] for p in parameters[position:]}
                nobodys = {p: unused(value) for p, value in inner.items()}
                status, differences = told_apart(
                    other.client,
                    method,
                    asked(name, body, outer | inner),
                    asked(name, body, outer | nobodys),
                    acme,
                )
                if status != 404:
                    differences.append(f"{status}, not 404")
                problems += [
                    f"{name} {method.upper()}, {parameter}: {d}" for d in differences
                ]

    assert problems == []


@dataclass(frozen=True)
class Given:
    """What a query or a body can name: a row of acme's, and one of globex's."""

    theirs: Callable[[Rows], Any]
    own: Callable[[Own], Any]
    # The rest of the body, where the route's case has another form of it.
    body: dict[str, Any] | None = None
    # Not empty: whose it is makes no difference, it is granted (Asked.masked).
    masked: frozenset[str] = frozenset()


A_TEAM = Given(lambda rows: rows.team.pk, lambda own: own.team.pk)
A_MEMBER = Given(lambda rows: rows.admin.pk, lambda own: own.admin.pk)
A_PERSON = Given(
    lambda rows: "acme-admin@example.com", lambda own: "globex-newcomer@example.com"
)
A_MONITOR = Given(lambda rows: rows.monitor.pk, lambda own: own.monitor.pk)
A_DESTINATION = Given(lambda rows: rows.destination.pk, lambda own: 1)
A_DELIVERY = Given(lambda rows: rows.failed.pk, lambda own: 1)


def an_address(field: str, *new: str, body: dict[str, Any]) -> Given:
    """Anyone's, whatever they belong to: acme's admin's, against nobody's."""
    return Given(
        lambda rows: "acme-admin@example.com",
        lambda own: "nobody@example.com",
        body,
        frozenset({field, *new}),
    )


# Every field of a tenant route's query or body that names a row.
GIVEN: dict[tuple[str, str, str], Given] = {
    ("invite-list", "post", "email"): an_address(
        "email", "id", "token", "created_at", "expires_at", body={"role": "member"}
    ),
    ("ownership", "post", "membership_id"): A_MEMBER,
    ("monitor-list", "get", "team"): A_TEAM,
    ("monitor-list", "get", "after"): A_MONITOR,
    ("monitor-list", "post", "team_id"): A_TEAM,
    ("monitor-list", "post", "contact_id"): A_MEMBER,
    ("monitor-team", "put", "team_id"): A_TEAM,
    ("monitor-contact", "put", "contact_id"): A_MEMBER,
    ("monitor-contact", "put", "email"): A_PERSON,
    ("monitor-alerts", "get", "before"): A_DELIVERY,
    ("reliability", "get", "team"): A_TEAM,
    ("reliability-teams", "get", "team"): A_TEAM,
    ("reliability-monitors", "get", "team"): A_TEAM,
    ("team-member-list", "post", "email"): A_PERSON,
    ("api-key-list", "post", "team_id"): A_TEAM,
    ("destination-list", "get", "after"): A_DESTINATION,
    ("destination-list", "post", "to"): an_address(
        "to", "id", "created_at", body={"name": "added", "type": "email"}
    ),
    ("destination-detail", "patch", "to"): an_address("to", body={}),
    ("destination-deleted-list", "get", "after"): A_DESTINATION,
    ("delivery-list", "get", "destination"): A_DESTINATION,
    ("delivery-list", "get", "before"): A_DELIVERY,
}

MONITOR_FIELDS = {
    "assertions",
    "codes",
    "degraded_latency_ms",
    "interval_s",
    "name",
    "timeout_s",
    "url",
}
# The fields that name no row, per route; "limit" and "offset" do on none.
NOT_GIVEN: dict[str, set[str]] = {
    "api-key-list": {"expires_in_days", "name"},
    "delivery-list": {"kind"},
    "destination-detail": {"name", "type", "url"},
    "destination-list": {"name", "url"},
    "invite-accept": {"token"},
    "login": {"email", "password", "recovery_proof"},
    "login-mfa": {"challenge", "code"},
    "monitor-detail": MONITOR_FIELDS,
    "monitor-incidents": {"cause"},
    "monitor-list": MONITOR_FIELDS,
    "my-mfa-confirm": {"code"},
    "password-reset": {"email"},
    "password-reset-confirm": {"password", "token"},
    "reauth": {"code", "password"},
    "reliability": {"month"},
    "reliability-monitors": {"month"},
    "reliability-teams": {"month"},
    "signup": {"email", "invite_token", "organization_name", "password", "slug"},
    "team-detail": {"degraded_latency_ms", "name"},
    "team-list": {"name"},
    "token-refresh": {"refresh_token"},
}


def fields_that_could_hold_an_id() -> tuple[
    dict[tuple[str, str, str], str], set[tuple[str, str]]
]:
    """({(route, method, field): "query" or "body"}, every (route, method)), from the
    OpenAPI schema. The fields: each text, number or free object that is no enum, date
    or decimal."""
    schema = PulseSchemaGenerator().get_schema(public=True)
    components = schema["components"]["schemas"]

    def fields(name: str, field: dict[str, Any]) -> Iterator[str]:
        if "$ref" in field:
            field = components[field["$ref"].rpartition("/")[2]]
        parts = [p for key in ("allOf", "oneOf", "anyOf") for p in field.get(key, [])]
        for part in parts:
            yield from fields(name, part)
        for key, part in field.get("properties", {}).items():
            yield from fields(key, part)
        if "items" in field:
            yield from fields(name, field["items"])
        plain = not parts and "properties" not in field and "items" not in field
        if (
            plain
            and "enum" not in field
            and field.get("type") not in ("boolean", "number")
            and field.get("format") not in ("date", "date-time", "decimal")
        ):
            yield name

    found = {}
    documented = set()
    for path, operations in schema["paths"].items():
        tenant = path.startswith("/t/{slug}/")
        urlconf = (
            django_settings.ROOT_URLCONF
            if tenant
            else django_settings.PUBLIC_SCHEMA_URLCONF
        )
        for method, operation in operations.items():
            values = {
                p["name"]: str(uuid.UUID(int=0)) if "format" in p["schema"] else "1"
                for p in operation.get("parameters", [])
                if p["in"] == "path"
            }
            filled_in = path.removeprefix("/t/{slug}").format(**values)
            route = str(resolve(filled_in, urlconf=urlconf).url_name)
            documented.add((route, method))
            for parameter in operation.get("parameters", []):
                if parameter["in"] == "query":
                    for name in fields(parameter["name"], parameter["schema"]):
                        found[route, method, name] = "query"
            for content in operation.get("requestBody", {}).get("content", {}).values():
                for name in fields("the body", content["schema"]):
                    found[route, method, name] = "body"
    return found, documented


def test_an_id_of_another_organization_in_a_query_or_a_body_is_nobodys(
    callers, rows, own, acme, settings
):
    """As above, with acme's ids, or the email of a member of it, in a query or a
    body, and globex's own row in the path. An email that may be anyone's, an invite's
    or a destination's, is taken, with the same answer as nobody's. The fields come from the OpenAPI schema: a new one fails, by name, until it
    is in GIVEN or in NOT_GIVEN."""
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"  # for a destination of type email
    settings.PULSE_EMAIL_FROM = "alerts@pulse.test"
    settings.PULSE_PUBLIC_URL = "https://pulse.example"
    other = callers[1]
    fields, documented = fields_that_could_hold_an_id()
    problems = [
        f"{route} {method.upper()} takes {field}: what does it name?"
        for route, method, field in sorted(fields.keys() - GIVEN.keys())
        if field not in NOT_GIVEN.get(route, set()) | {"limit", "offset"}
    ]
    problems += [f"{key} is not in the schema" for key in GIVEN.keys() - fields.keys()]
    problems += [
        f"{route} {method.upper()} is not in the schema: what can it be given?"
        for (route, method), case in TENANT_CASES.items()
        if method in UNSAFE | {"get"} and not case.public
        if (route, method) not in documented
    ]
    urlconf = django_settings.ROOT_URLCONF
    converters = {e.name: e.pattern.converters for e in entries(urlconf)}

    for (route, method, field), given in GIVEN.items():
        ids = {p: OWN_FILLERS[f"{route} {p}"](own) for p in converters[route]}
        path = "/t/globex" + reverse(route, urlconf=urlconf, kwargs=ids)
        usual = given.body
        if usual is None:
            usual = filled(TENANT_CASES[route, method].body, other, rows) or {}
        if field == "email":  # a contact is named by it or by id, not both
            usual.pop("contact_id", None)
        theirs = given.theirs(rows)
        mine, acmes, nobodys = (
            Asked(f"{path}?{urlencode({field: value})}", None, [value])
            if fields.get((route, method, field)) == "query"
            else Asked(path, usual | {field: value}, [value], given.masked)
            for value in (given.own(own), theirs, unused(theirs))
        )
        passes = call(other.client, method, mine.path, mine.body)
        _, differences = told_apart(other.client, method, acmes, nobodys, acme)
        if passes.status_code >= 400:
            differences.append(f"{passes.status_code} to one's own")
        problems += [f"{route} {method.upper()}, {field}: {d}" for d in differences]

    assert problems == []


# README, "Which endpoints are idempotent": every unsafe tenant route is in one of the
# two. A read is in neither: the test calls each of them.
IDEMPOTENT = {
    ("organization", "delete"),
    ("invite-detail", "delete"),
    ("member-detail", "patch"),
    ("member-detail", "delete"),
    ("organization-leave", "post"),
    ("ownership", "post"),
    ("monitor-detail", "patch"),
    ("monitor-detail", "delete"),
    ("monitor-restore", "post"),
    ("monitor-team", "put"),
    ("monitor-contact", "put"),
    ("monitor-contact", "delete"),
    ("team-detail", "patch"),
    ("team-detail", "delete"),
    ("team-member-list", "post"),
    ("team-member-detail", "patch"),
    ("team-member-detail", "delete"),
    ("api-key-detail", "delete"),
    ("destination-detail", "patch"),
    ("destination-detail", "delete"),
    ("destination-restore", "post"),
    ("destination-previous-secret", "delete"),
}
NOT_IDEMPOTENT = {
    ("invite-list", "post"),
    ("invite-resend", "post"),
    ("monitor-list", "post"),
    ("monitor-check", "post"),
    ("monitor-incidents", "post"),
    ("team-list", "post"),
    ("api-key-list", "post"),
    ("destination-list", "post"),
    ("destination-ping", "post"),
    ("destination-rotate", "post"),
    ("delivery-retry", "post"),
}


# The same endpoints with what lets them through while incidents are open.
CONFIRMED: list[tuple[str, str, dict[str, Any] | None]] = [
    ("destination-detail", "patch", {"url": "https://h.example/moved"}),
    ("destination-detail", "delete", None),
]


def test_a_repeated_request_leaves_the_rows_as_the_first_did(callers, rows, acme):
    """As the owner. Leaving, which the owner may do only as the last one there: as
    the reader, the contact of monitors, and as the owner once alone."""
    member, reader = callers[0], callers[3]
    paths, problems = routes(django_settings.ROOT_URLCONF, rows, "/t/acme")
    reads = {(n, m) for n, m in TENANT_CASES if m not in UNSAFE}
    leaving = ("organization-leave", "post")
    calls = [
        (
            member,
            name,
            method,
            "",
            filled(TENANT_CASES[name, method].body, member, rows),
        )
        for name, method in sorted(IDEMPOTENT | reads)
    ]
    calls += [(member, n, m, "?confirm=true", body) for n, m, body in CONFIRMED]
    calls.append((reader, *leaving, "", None))
    for who, name, method, query, body in calls:
        path = paths[name] + query
        with transaction.atomic():
            if (name, method) == ("team-detail", "delete"):  # only an empty one goes
                Monitor.objects.update(team=None)
            if who is member and (name, method) == leaving:
                Membership.objects.filter(organization=acme).exclude(
                    user__email="member@example.com"
                ).delete()
            before = stored(acme)
            first = getattr(who.client, method)(path, body, format="json")
            after = stored(acme)
            getattr(who.client, method)(path, body, format="json")
            again = stored(acme)
            transaction.set_rollback(True)
        gets = f"{who.name}: {name} {method.upper()} {query} ({first.status_code})"
        if method in UNSAFE and after == before:
            problems.append(f"{gets}: the first call changed nothing to repeat")
        problems += [f"{gets}: {t} changed" for t in after if again.get(t) != after[t]]

    assert problems == []


def test_every_unsafe_tenant_route_is_said_to_be_idempotent_or_not():
    unsafe = {(name, method) for name, method in TENANT_CASES if method in UNSAFE}

    assert IDEMPOTENT.isdisjoint(NOT_IDEMPOTENT)
    assert unsafe == IDEMPOTENT | NOT_IDEMPOTENT


def test_a_request_field_pulse_does_not_know_is_ignored(
    callers, rows, open_signup, mail_on
):
    """README, "Compatibility": a script written for a later release still works.
    Sign-up open and mail on: closed or off, those routes answer before they read the
    body."""
    member = callers[0]
    tenant, _ = routes(django_settings.ROOT_URLCONF, rows, "/t/acme")
    public, _ = routes(django_settings.PUBLIC_SCHEMA_URLCONF, rows)
    problems = []
    for paths, cases in ((tenant, TENANT_CASES), (public, PUBLIC_CASES)):
        for (name, method), case in cases.items():
            if method not in UNSAFE:
                continue
            body = filled(case.body or {}, member, rows)
            plain = call(member.client, method, paths[name], body)
            extra = {**(body or {}), "from_a_later_release": 1}
            response = call(member.client, method, paths[name], extra)
            if response.status_code != plain.status_code or (
                plain.status_code >= 400 and response.content != plain.content
            ):
                problems.append(f"{name} {method.upper()}: {response.status_code}")

    assert problems == []


# The test itself: a route that forgets IsMember fails it.


@pytest.fixture
def unguarded_urlconf() -> Iterator[str]:
    """acme served with tests/orgs/urls_unguarded.py instead of config/urls.py."""
    name = "tests.orgs.urls_unguarded"
    with override_settings(ROOT_URLCONF=name):
        middleware.forget_for_tests(keep=["globex"])
        yield name
    middleware.forget_for_tests(keep=["globex"])
    middleware.tenant_for("acme")


def test_a_route_without_a_case_fails_it_naming_the_route(
    callers, rows, unguarded_urlconf
):
    problems = problems_with(
        unguarded_urlconf, TENANT_CASES, callers, rows, slug="acme"
    )

    assert problems == [
        "unguarded GET has no case",
        "unguarded HEAD has no case",
        "unguarded OPTIONS has no case",
    ]


def test_a_route_whose_view_sets_no_permission_classes_fails_it(
    callers, rows, unguarded_urlconf
):
    cases = {**TENANT_CASES, ("unguarded", "get"): Case(200)}
    cases |= {("unguarded", "head"): Case(200), ("unguarded", "options"): Case(200)}

    problems = problems_with(unguarded_urlconf, cases, callers, rows, slug="acme")

    assert "unguarded GET as other: 200, not 404" in problems
    assert "unguarded GET as nobody: 200, not 404" in problems
    assert "unguarded GET as other shows acme's ['acme', 'acme-web']" in problems
