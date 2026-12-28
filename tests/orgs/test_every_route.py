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
from collections.abc import Callable, Iterator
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
    reverse,
)
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.views import APIView

from accounts import services as accounts
from accounts.models import Session, User
from apikeys.models import ApiKey
from monitors.models import Incident, Monitor
from notifications import ping
from notifications import services as notifications
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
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
    urlconf: str,
    rows: Rows,
    prefix: str = "",
    change: Callable[[Any], Any] = lambda value: value,
) -> tuple[dict[str, str], list[str]]:
    """({route name: its path, filled from `rows`, each value through `change`},
    problems)."""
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
        kwargs = {
            p: change(fill(rows)) for p, fill in fillers.items() if fill is not None
        }
        try:
            path = reverse(entry.name, urlconf=urlconf, kwargs=kwargs)
        except NoReverseMatch:
            problems.append(f"{entry.name}: no path could be built for it")
            continue
        found[entry.name] = prefix + path
    return found, problems


def unused(value: Any) -> Any:
    """An id of the same type that no row has."""
    return uuid.uuid4() if isinstance(value, uuid.UUID) else 999_999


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


def but_for_the_id(response: Any) -> tuple[int, bytes, dict[str, str]]:
    """A 404 repeats the id it was asked for: "Monitor 7 not found."."""
    status, content, headers = comparable(response)
    headers.pop("Content-Length", None)
    return status, re.sub(rb"[0-9a-f-]{36}|\d+", b"#", content), headers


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


def test_an_id_of_another_organization_is_not_found_in_ones_own(
    callers, rows, acme, globex
):
    """globex's owner, at globex's URLs, with the ids of acme's rows: the answer an
    id nobody has gets. globex's own monitor and team go first: ids count from 1 in
    each schema and could be equal. A route that takes a parameter and can't be tried
    fails, naming it."""
    with globex:
        Monitor.objects.all().delete()
        Team.objects.all().delete()
    other = callers[1]
    urlconf = django_settings.ROOT_URLCONF
    paths, problems = routes(urlconf, rows, "/t/globex")
    nowhere, _ = routes(urlconf, rows, "/t/globex", unused)
    with_an_id = {str(e.name) for e in entries(urlconf) if e.pattern.converters}
    tried = {name for name, method in TENANT_CASES if method != "options"}
    problems += [f"{name} has no case" for name in sorted(with_an_id - tried)]
    before = stored(acme)

    for name, method in sorted(TENANT_CASES):
        if name not in with_an_id & set(paths) or method == "options":
            continue  # OPTIONS looks nothing up: the same for any id
        body = filled(TENANT_CASES[name, method].body, other, rows)
        unknown = call(other.client, method, nowhere[name], body)
        with transaction.atomic():
            answer = getattr(other.client, method)(paths[name], body, format="json")
            after = stored(acme)
            transaction.set_rollback(True)
        if answer.status_code != 404:
            problems.append(f"{name} {method.upper()}: {answer.status_code}, not 404")
        elif but_for_the_id(answer) != but_for_the_id(unknown):
            problems.append(f"{name} {method.upper()}: not an unused id's answer")
        if after != before:
            problems.append(f"{name} {method.upper()} changed a row")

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
