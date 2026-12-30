"""No entry and no operator event holds a password, an access or refresh token, an
invite token, an API key, a recovery proof, a monitor's or a destination's URL or a
token in it, or a destination's secret, nor any of their sha256s
or its first 8 characters, after every action
the logs record has been done once with known secrets."""

import hashlib
import json
from datetime import timedelta
from io import StringIO
from typing import Any

import pytest
from cryptography.fernet import Fernet
from django.core import mail as django_mail
from django.core.management import call_command
from django.db import connection
from django.utils import timezone
from psycopg import sql
from rest_framework.test import APIClient

from accounts import deactivation, recovery
from accounts import services as accounts
from accounts.models import MfaFactor, User
from audit.actions import Action
from monitors import purge as monitor_purge
from monitors.models import Monitor
from notifications import purge as destination_purge
from notifications import services as notifications
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from notifications.secrets import generate, seal_credentials
from orgs import departures, invite_mail, onboarding
from orgs import purge as organization_purge
from orgs import services as orgs
from orgs.models import Membership, Organization
from orgs.operator_log import OperatorAction
from orgs.policy import SecondFactor
from orgs.purge import Purged
from tests.accounts.test_signup_organization import SIGNUP
from tests.conftest import (
    MONITOR_PAYLOAD,
    TenantClient,
    enrol,
    handed,
    membership_of,
    totp,
)

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

SLUG = SIGNUP["slug"]
PASSWORDS = {
    SIGNUP["email"]: SIGNUP["password"],
    "dan@example.com": "dan's long passphrase",
    "frank@example.com": "frank's long passphrase",
    "ivy@example.com": "ivy's long passphrase",
}
OPS: onboarding.Operator = {"operator": "Ops Carol", "ran_by": "carol"}
# backup.py writes these, in its own tests (backup/test_backup.py).
WRITTEN_BY_BACKUP = {
    OperatorAction.ORGANIZATION_RESTORED_FROM_DUMP,
    OperatorAction.ORGANIZATION_RESTORE_UNDONE,
}


class Secrets:
    """Every secret the run hands out, and a client per person."""

    def __init__(self, anon: APIClient) -> None:
        self.anon = anon
        self.seen: set[str] = set(PASSWORDS.values())
        self.logins: dict[str, int] = {}

    def logged_in(self, email: str) -> TenantClient:
        """Logged in with both steps: owners and admins act only so. Each login of
        an account takes the next step's code, as a code works once."""
        user = User.objects.get(email=email)
        if not MfaFactor.objects.filter(user=user).exists():
            enrol(user)
        self.logins[email] = self.logins.get(email, -1) + 1
        refused = self.anon.post(
            "/login", {"email": email, "password": PASSWORDS[email]}, format="json"
        ).json()
        self.seen.add(refused["challenge"])
        tokens = ok(
            self.anon.post(
                "/login/mfa",
                {
                    "challenge": refused["challenge"],
                    "code": totp(steps=self.logins[email]),
                },
                format="json",
            )
        )
        self.seen |= {tokens["access_token"], tokens["refresh_token"]}
        client = TenantClient(SLUG)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access_token']}")
        return client

    def invite(self, by: TenantClient, email: str, role: str) -> Any:
        made = ok(by.post("/invites/", {"email": email, "role": role}, format="json"))
        self.seen.add(made["token"])
        return made


def ok(response: Any) -> Any:
    assert response.status_code < 300, (response.status_code, response.content)
    return response.json() if response.content else None


def member(email: str) -> int:
    return Membership.objects.get(user__email=email, organization__slug=SLUG).pk


def everything_written(schemas: list[str]) -> list[str]:
    """Every audit entry of these schemas and every operator event, as JSON text."""
    rows = sql.SQL("SELECT row_to_json(e)::text FROM {} e")
    written = []
    with connection.cursor() as cursor:
        for table in [*(sql.Identifier(s, "audit_events") for s in schemas)]:
            cursor.execute(rows.format(table))
            written += [text for (text,) in cursor.fetchall()]
        cursor.execute(rows.format(sql.Identifier("public", "operator_events")))
        written += [text for (text,) in cursor.fetchall()]
    return written


def forms(secret: str) -> set[str]:
    digest = hashlib.sha256(secret.encode()).hexdigest()
    return {secret, digest, digest[:8]}


@pytest.mark.usefixtures("open_signup")
def test_no_secret_is_ever_recorded(anon, acme, globex, settings):
    run = Secrets(anon)

    # Signing up, inviting, joining by signup and by accepting, revoking.
    ok(anon.post("/signup", SIGNUP, format="json"))
    owner = run.logged_in(SIGNUP["email"])
    dans = run.invite(owner, "dan@example.com", "admin")
    ok(
        anon.post(
            "/signup",
            {
                "email": "dan@example.com",
                "password": PASSWORDS["dan@example.com"],
                "invite_token": dans["token"],
            },
            format="json",
        )
    )
    frank = User.objects.create_user(
        "frank@example.com", PASSWORDS["frank@example.com"]
    )
    membership_of(frank, acme)
    franks = run.invite(owner, "frank@example.com", "member")
    frank_client = run.logged_in("frank@example.com")
    ok(frank_client.post("/invites/accept", {"token": franks["token"]}, format="json"))
    erins = run.invite(owner, "erin@example.com", "member")
    ok(owner.delete(f"/invites/{erins['id']}/"))

    # With mail on: an invite mailed, resent, and mailed again.
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    ivans = ok(
        owner.post(
            "/invites/", {"email": "ivan@example.com", "role": "member"}, format="json"
        )
    )
    with Organization.objects.get(slug=SLUG):
        for mail_round in (1, 3):  # each attempt and each resend moves it on
            invite_mail.attempt(ivans["id"], mail_round)
            run.seen.add(django_mail.outbox[-1].body.split("#token=")[1].split()[0])
            if mail_round == 1:
                ok(owner.post(f"/invites/{ivans['id']}/resend/"))
    settings.PULSE_EMAIL_HOST = ""

    # Roles: a promotion, then a demotion that revokes the invite made meanwhile.
    ok(owner.patch(f"/members/{member('frank@example.com')}/", {"role": "admin"}))
    run.invite(frank_client, "gail@example.com", "member")
    ok(owner.patch(f"/members/{member('frank@example.com')}/", {"role": "member"}))

    # An API key, and a monitor made with it.
    made = ok(
        owner.post(
            "/api-keys/",
            {"name": "deploy", "team_id": None, "role": "admin", "expires_in_days": 30},
            format="json",
        )
    )
    run.seen.add(made["key"])
    with_key = TenantClient(SLUG)
    with_key.credentials(HTTP_AUTHORIZATION=f"Bearer {made['key']}")
    tokens = [generate(), generate()]
    urls = [
        f"https://api.example.com/health?api_key={tokens[0]}",
        f"https://api.example.com/status/{tokens[1]}",
    ]
    run.seen |= {*tokens, *urls}
    monitor = ok(
        with_key.post("/monitors/", {**MONITOR_PAYLOAD, "url": urls[0]}, format="json")
    )["id"]

    # A team and its people.
    team = ok(owner.post("/teams/", {"name": "ERP"}, format="json"))["id"]
    ok(owner.patch(f"/teams/{team}/", {"name": "Billing"}, format="json"))
    for email in ("frank@example.com", "dan@example.com"):
        ok(
            owner.post(
                f"/teams/{team}/members/",
                {"email": email, "role": "member"},
                format="json",
            )
        )
    franks_place = f"/teams/{team}/members/{member('frank@example.com')}/"
    ok(owner.patch(franks_place, {"role": "lead"}, format="json"))
    ok(frank_client.delete(franks_place))
    ok(owner.delete(f"/teams/{team}/members/{member('dan@example.com')}/"))

    # The monitor: an incident, changes, a move, its contact, then gone.
    path = f"/monitors/{monitor}/"
    ok(
        owner.post(
            f"{path}incidents/",
            {"kind": "availability", "cause": "DNS provider down"},
            format="json",
        )
    )
    end = (timezone.now() + timedelta(hours=1)).isoformat()
    ok(owner.patch(path, {"maintenance_until": end}, format="json"))
    ok(owner.patch(path, {"is_public": True}, format="json"))
    ok(owner.patch(path, {"url": urls[1]}, format="json"))
    ok(owner.put(f"{path}team/", {"team_id": team}, format="json"))
    contact = {"contact_id": member("dan@example.com")}
    ok(owner.put(f"{path}contact/", contact, format="json"))
    ok(owner.delete(f"{path}contact/"))
    ok(owner.delete(path))
    ok(owner.post(f"{path}restore/"))
    ok(owner.delete(path))
    ok(owner.delete(f"/teams/{team}/"))
    with Organization.objects.get(slug=SLUG):
        Monitor.all_objects.filter(pk=monitor).update(
            deleted_at=timezone.now() - timedelta(days=500),
            purge_after=timezone.now() - timedelta(days=1),
        )
        assert isinstance(monitor_purge.purge(monitor), Purged)
    ok(owner.delete(f"/api-keys/{made['id']}/"))

    # A webhook destination: made, its URL changed, deleted and restored.
    first, second = (
        "https://hooks.example.com/T0/made123",
        "https://hooks.example.com/T0/new456",
    )
    hook = ok(
        owner.post(
            "/destinations/",
            {"name": "On-call", "type": "webhook", "url": first},
            format="json",
        )
    )
    run.seen |= {first, second, hook["secret"]}
    place = f"/destinations/{hook['id']}/"
    ok(owner.patch(place, {"url": second}, format="json"))
    for mode in ("planned", "immediate"):
        rotated = ok(owner.post(f"{place}rotate/", {"mode": mode}, format="json"))
        run.seen.add(rotated["secret"])
        ok(owner.delete(f"{place}previous-secret/"))
    with Organization.objects.get(slug=SLUG):
        refused = notifications.notify(
            kind="report.ready",
            payload={},
            destination_ids=[hook["id"]],
            dedup_key="report:refused",
            occurred_at=timezone.now(),
        ).deliveries.get()
        Delivery.objects.filter(pk=refused.pk).update(
            status=DeliveryStatus.FAILED,
            reason=Reason.RECEIVER_REFUSED,
            last_status_code=401,
            last_error="401",
        )
    ok(owner.post(f"/deliveries/{refused.pk}/retry/"))
    ok(owner.delete(place))
    ok(owner.post(f"{place}restore/"))
    ok(owner.delete(place))
    with Organization.objects.get(slug=SLUG):
        Destination.objects.filter(pk=hook["id"]).update(
            purge_after=timezone.now() - timedelta(minutes=1)
        )
        assert isinstance(destination_purge.purge(hook["id"]), Purged)

    # The operator's acts.
    issued = recovery.issue(SIGNUP["email"], "Ops Carol", "carol")
    run.seen.add(issued.proof)
    recovery.end(SIGNUP["email"], "Ops Carol", "carol")
    call_command("end_sessions", "--ran-by", "carol", stdout=StringIO())
    enrol(User.objects.create_user("lost-phone@example.com", "a long lost passphrase"))
    call_command(
        "reset_mfa",
        "lost-phone@example.com",
        "--operator",
        "Ops Carol",
        "--ran-by",
        "carol",
        stdout=StringIO(),
    )
    old_key = settings.PULSE_SECRETS_KEY
    hook = {"url": "https://hooks.example.com/T0/abc123", "secret": generate()}
    run.seen |= {hook["url"], hook["secret"]}
    with acme:
        destination = Destination(scope="organization", name="hook", type="webhook")
        seal_credentials(destination, hook)
        destination.save()
    settings.PULSE_SECRETS_KEY = Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY_PREVIOUS = old_key
    call_command("reencrypt_secrets", "--ran-by", "carol", stdout=StringIO())
    call_command(
        "hold_slug",
        SLUG,
        "--reason",
        "impersonation report",
        "--ran-by",
        "carol",
        stdout=StringIO(),
    )

    # Last, as the owner is an admin after it: a transfer that revokes an invite.
    owner = run.logged_in(SIGNUP["email"])
    run.invite(owner, "hank@example.com", "admin")
    ok(
        owner.post(
            "/ownership/", {"membership_id": member("dan@example.com")}, format="json"
        )
    )

    # One person removed, one leaving, one's account closed by the operator.
    new_owner = Membership.objects.get(pk=member("dan@example.com"))
    departures.remove_member(
        new_owner,
        member("frank@example.com"),
        recent_password=True,
        factor=SecondFactor.PROVEN,
    )
    departures.leave(
        Membership.objects.get(pk=member(SIGNUP["email"])),
        recent_password=False,
        factor=SecondFactor.PROVEN,
    )
    jill = User.objects.create_user("jill@example.com")
    membership_of(jill, new_owner.organization, role=Membership.Role.MEMBER)
    deactivation.deactivate("jill@example.com", **OPS)

    # An organization the operator creates, its owner invitation resent and used
    # (through the services: the auth rate limit is spent), then deleted and
    # restored by its owner, then by the operator; another created and dropped.
    umbrella = onboarding.create_with_owner_invite(
        "Umbrella", "umbrella", "ivy@example.com", **OPS
    )
    resent = onboarding.reissue_owner_invite("umbrella", **OPS)
    run.seen |= {handed(umbrella.invite), handed(resent)}
    accounts.signup_by_invite(
        "ivy@example.com", PASSWORDS["ivy@example.com"], handed(resent)
    )
    ivy = Membership.objects.get(
        organization=umbrella.organization, user__email="ivy@example.com"
    )
    assert ivy.user is not None
    orgs.delete_organization(ivy, factor=SecondFactor.PROVEN)
    orgs.restore_organization(
        ivy.user, "umbrella", factor=SecondFactor.PROVEN, recent_password=True
    )
    # Deleted again, restored by the operator, who then runs it once more.
    again = orgs.delete_organization(ivy, factor=SecondFactor.PROVEN)
    assert again.deleted_at is not None
    for _ in range(2):
        call_command(
            "restore_organization",
            str(again.public_id),
            "--confirm",
            "--deleted-at",
            again.deleted_at.isoformat(),
            "--reason",
            "support request 4711",
            "--ran-by",
            "carol",
            stdout=StringIO(),
        )
    hooli = onboarding.create_with_owner_invite(
        "Hooli", "hooli", "jo@example.com", **OPS
    )
    run.seen.add(handed(hooli.invite))
    onboarding.drop_unclaimed("hooli", confirm=True, **OPS)
    # Another, deleted past its grace period and purged.
    vandelay = orgs.create_organization("Vandelay", "vandelay", by="test")
    Organization.objects.filter(pk=vandelay.pk).update(
        deleted_at=timezone.now() - timedelta(days=8),
        purge_after=timezone.now() - timedelta(days=1),
    )
    with connection.cursor() as cursor:  # its checks pending in this transaction
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert isinstance(organization_purge.purge_organization(vandelay.pk), Purged)

    org = Organization.objects.get(slug=SLUG)
    rows = everything_written(
        [
            org.schema_name,
            umbrella.organization.schema_name,
            acme.schema_name,
            globex.schema_name,
        ]
    )
    recorded = [json.loads(row) for row in rows]
    actions = {row["action"] for row in recorded if "target_type" in row}
    operator_actions = {row["action"] for row in recorded if "ran_by" in row}
    assert actions == set(Action), "every audit action is done once"
    assert operator_actions == set(OperatorAction) - WRITTEN_BY_BACKUP
    joins = [row for row in recorded if row["action"] == "member.joined"]
    assert len(joins) == 3, "by signing up, twice, and by accepting"
    written = "\n".join(rows)
    found = {form for secret in run.seen for form in forms(secret) if form in written}
    assert found == set()
