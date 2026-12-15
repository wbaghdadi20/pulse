"""Resending an invite by email (docs/adr/0050): a new token in a new mail round, the
old token dead at once, 7 more days. In Acme, Alice is the owner, Bob an admin and
Carol a member; Dan is invited."""

import itertools
from datetime import timedelta

import pytest
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError

from accounts.models import User
from audit.models import AuditEvent
from core import ratelimit
from orgs import invites
from orgs.models import Invite, Membership
from orgs.policy import SecondFactor
from tests.conftest import membership_of
from tests.orgs.conftest import logged_in
from tests.orgs.test_invite_mail import made, mailed, state
from tests.orgs.test_joining import sign_up

pytestmark = pytest.mark.django_db

ADMIN, MEMBER = Membership.Role.ADMIN, Membership.Role.MEMBER
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
NOT_MAILED = {
    "detail": "Pulse sends no mail: revoke this invite and make a new one to hand "
    "over its token."
}
UNAVAILABLE = {"detail": "Rate limits cannot be counted right now; try again shortly."}

# Seconds into a clock hour: the counts start a fresh window.
HOUR_START = 1_800_000_000.0 - 1_800_000_000.0 % 3600


@pytest.fixture(autouse=True)
def counted_from_an_hours_start(monkeypatch):
    clock = itertools.count(HOUR_START, 1.0)
    monkeypatch.setattr(invites, "counts_clock", lambda: next(clock))


def resend(client, pk):
    return client.post(f"/invites/{pk}/resend/")


def mailed_invite(by: Membership, role=MEMBER) -> Invite:
    invite = made(by, "dan@example.com" if role == MEMBER else "erin@example.com", role)
    mailed(invite)
    return invite


# --- who may resend which ----------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "role", "status"),
    [
        ("alice", "member", 200),
        ("alice", "admin", 200),
        ("bob", "member", 200),
        ("bob", "admin", 403),
        ("carol", "member", 403),
        ("carol", "admin", 403),
    ],
)
def test_who_may_resend_which_invite(mail_on, who, role, status, alice, request):
    caller = request.getfixturevalue(who)
    invite = mailed_invite(alice, Membership.Role(role))

    response = resend(logged_in(caller), invite.pk)

    assert response.status_code == status
    assert state(invite)[:2] == (("queued", 2) if status == 200 else ("sent", 1))


def test_an_admin_invite_needs_a_recent_password_and_a_member_invite_does_not(
    mail_on, alice
):
    stale = logged_in(alice, minutes_since_login=10)
    member = mailed_invite(alice)
    admin = made(alice, "erin@example.com", ADMIN)

    assert resend(stale, member.pk).status_code == 200
    refused = resend(stale, admin.pk)
    assert (refused.status_code, refused.json()) == (403, REAUTH_REQUIRED)
    assert state(admin)[1] == 1


@pytest.mark.parametrize("state_", ["used", "revoked", "expired", "unknown"])
def test_resending_one_that_is_not_pending_is_a_404(mail_on, alice, state_):
    invite = mailed_invite(alice)
    pk = invite.pk
    if state_ == "unknown":
        pk += 1000
    else:
        column = {"used": "used_at", "revoked": "revoked_at", "expired": "expires_at"}
        Invite.objects.filter(pk=pk).update(**{column[state_]: timezone.now()})

    response = resend(logged_in(alice), pk)

    assert (response.status_code, response.json()) == (
        404,
        {"detail": f"Invite {pk} not found."},
    )


def test_another_organizations_invite_is_a_404_and_stays(mail_on, alice, globex):
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    with globex:
        theirs = made(gina)

    assert resend(logged_in(alice), theirs.pk).status_code == 404
    assert state(theirs) == ("queued", 1, None)


def test_an_owner_invitation_cannot_be_resent_by_a_member(mail_on, alice, acme):
    now = timezone.now()
    owner = Invite.objects.create(
        organization=acme,
        email="erin@example.com",
        role="owner",
        token_hash="e" * 64,
        created_at=now,
        expires_at=now + timedelta(days=7),
    )

    assert resend(logged_in(alice), owner.pk).status_code == 404
    assert state(owner) == ("not_sent", 0, "e" * 64)


# --- what a resend does --------------------------------------------------------------


def test_the_old_token_dies_and_the_new_mailed_one_joins(mail_on, alice):
    invite = made(alice)
    old_token = mailed(invite)

    response = resend(logged_in(alice), invite.pk)

    assert response.status_code == 200
    assert state(invite) == ("queued", 2, None)
    assert sign_up(old_token).status_code == 400
    new_token = mailed(invite, mail_round=2)
    assert state(invite) == ("sent", 2, invites.token_hash(new_token))
    assert sign_up(new_token).status_code == 201


def test_the_answer_is_the_invite_queued_with_seven_new_days(mail_on, alice):
    invite = mailed_invite(alice)
    Invite.objects.filter(pk=invite.pk).update(
        expires_at=timezone.now() + timedelta(hours=1)
    )

    response = resend(logged_in(alice), invite.pk)

    assert response["Cache-Control"] == "no-store"
    body = response.json()
    invite.refresh_from_db()
    assert body == {
        "id": invite.pk,
        "email": "dan@example.com",
        "role": "member",
        "created_at": body["created_at"],
        "expires_at": body["expires_at"],
        "created_by": alice.user.email,
        "mail_status": "queued",
    }
    assert invite.expires_at - timezone.now() > timedelta(days=6, hours=23)


def test_one_task_is_queued_for_the_new_round_in_the_organization(
    mail_on, alice, acme, published, django_capture_on_commit_callbacks
):
    invite = mailed_invite(alice)
    published.clear()

    with django_capture_on_commit_callbacks(execute=True):
        resend(logged_in(alice), invite.pk)

    (message,) = published
    assert message.task == "orgs.tasks.send_invite_mail"
    assert (message.args, message.schema) == ((invite.pk, 2), acme.schema_name)


def test_a_resend_is_one_audit_entry_by_the_caller(mail_on, alice, bob):
    invite = mailed_invite(alice)
    before = invite.expires_at
    seen = set(AuditEvent.objects.values_list("pk", flat=True))

    resend(logged_in(bob), invite.pk)

    (entry,) = AuditEvent.objects.exclude(pk__in=seen)
    invite.refresh_from_db()
    assert entry.action == "invite.resent"
    assert (entry.target_type, entry.target_id) == ("invite", invite.pk)
    assert (entry.actor_id, entry.actor_role) == (bob.user_id, "admin")
    assert entry.subject_email == "dan@example.com"
    assert set(entry.changes) == {"expires_at"}
    moved = entry.changes["expires_at"]
    assert moved["before"] == before.isoformat(timespec="milliseconds")[:23] + "Z"
    assert moved["after"] > moved["before"]


def test_a_refused_resend_writes_no_audit_entry(mail_on, alice, bob):
    invite = mailed_invite(alice, ADMIN)
    count = AuditEvent.objects.count()

    assert resend(logged_in(bob), invite.pk).status_code == 403
    assert AuditEvent.objects.count() == count


# --- mail off, counts --------------------------------------------------------------


def test_with_mail_off_there_is_nothing_to_resend(alice):
    invite = invites.create_invite(
        alice,
        "dan@example.com",
        MEMBER,
        recent_password=True,
        factor=SecondFactor.PROVEN,
    ).invite

    response = resend(logged_in(alice), invite.pk)

    assert (response.status_code, response.json()) == (409, NOT_MAILED)
    assert state(invite)[:2] == ("not_sent", 0)


def test_the_fourth_resend_in_a_clock_hour_is_a_429(mail_on, alice):
    invite = mailed_invite(alice)
    client = logged_in(alice)

    assert [resend(client, invite.pk).status_code for _ in range(3)] == [200] * 3
    refused = resend(client, invite.pk)

    wait = int(refused["Retry-After"])
    assert 0 < wait <= 3600
    assert (refused.status_code, refused.json()) == (
        429,
        {
            "detail": f"Request was throttled. Expected available in {wait} seconds.",
            "limit": "invite_resends_per_hour",
        },
    )
    assert state(invite)[1] == 4


def test_a_refused_caller_spends_no_resend(mail_on, alice, bob):
    invite = mailed_invite(alice, ADMIN)
    for _ in range(3):
        assert resend(logged_in(bob), invite.pk).status_code == 403

    assert resend(logged_in(alice), invite.pk).status_code == 200


@pytest.fixture
def redis_down(monkeypatch):
    """Redis failing for the resend count only: the request's own throttle, which
    answers 500 when it cannot count (ticket 42), still lets it in."""
    counted = ratelimit.fixed_window

    def fixed_window(key: str, *args, **kwargs):
        if key.startswith("invite-resend:"):
            raise RedisConnectionError("Connection refused.")
        return counted(key, *args, **kwargs)

    monkeypatch.setattr(ratelimit, "fixed_window", fixed_window)


def test_with_redis_down_a_resend_answers_503_and_changes_nothing(
    mail_on, alice, redis_down
):
    invite = mailed_invite(alice)

    response = resend(logged_in(alice), invite.pk)

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert response["Retry-After"] == "5"
    assert state(invite)[:2] == ("sent", 1)
