"""Invites sent by email when Pulse sends mail (docs/adr/0050). In Acme, Alice the
owner invites Dan, who has no account, and Erin, who has one in Globex. The mail
task's attempt is called in Acme's schema, as the worker runs it."""

import logging
import re
from datetime import timedelta
from typing import Any

import pytest
from django.core import mail as django_mail
from django.db import connection, transaction

from accounts.models import User
from audit.models import AuditEvent
from core import mail
from core.mail import MailRateLimited, MailRefused, MailUnavailable
from core.models import MailKind, OutgoingMail
from orgs import invite_mail, invites, onboarding, tasks
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from tests.conftest import as_the_worker, membership_of
from tests.orgs.conftest import PASSWORD, logged_in
from tests.orgs.test_joining import accept, sign_up

pytestmark = pytest.mark.django_db

MEMBER = Membership.Role.MEMBER
LINK = re.compile(r"https://pulse\.example\.com/invites/accept#token=([\w-]+)")


def made(by: Membership, email: str = "dan@example.com", role=MEMBER) -> Invite:
    return invites.create_invite(
        by, email, role, recent_password=True, factor=SecondFactor.PROVEN
    ).invite


def mailed(invite: Invite, mail_round: int = 1) -> str:
    """One attempt at the invite's mail; the token in its link."""
    assert invite_mail.attempt(invite.pk, mail_round) is None
    message = django_mail.outbox[-1]
    found = LINK.search(str(message.body))
    assert found, message.body
    return found.group(1)


def failing(monkeypatch, error: Exception) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(mail, "deliver", refuse)


def state(invite: Invite) -> tuple[str, int, str | None]:
    invite.refresh_from_db()
    return invite.mail_status, invite.mail_round, invite.token_hash


# --- making one --------------------------------------------------------------------


def test_the_answers_token_is_null_and_one_mail_task_is_queued_in_the_organization(
    alice, acme, mail_on, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = logged_in(alice).post(
            "/invites/", {"email": "dan@example.com", "role": "member"}, format="json"
        )

    assert response.status_code == 201
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {
        "id",
        "email",
        "role",
        "created_at",
        "expires_at",
        "mail_status",
        "token",
    }
    assert body["token"] is None
    assert body["mail_status"] == "queued"
    invite = Invite.objects.get()
    assert state(invite) == ("queued", 1, None)
    (message,) = published
    assert (message.task, message.args) == (
        "orgs.tasks.send_invite_mail",
        (invite.pk, 1),
    )
    assert message.schema == acme.schema_name


def test_nothing_is_queued_when_the_invite_is_refused(
    carol, mail_on, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = logged_in(carol).post(
            "/invites/", {"email": "dan@example.com", "role": "member"}, format="json"
        )

    assert response.status_code == 403
    assert published == []


# --- the mail ----------------------------------------------------------------------


def test_the_mail_goes_to_the_invited_address_and_its_link_signs_up(
    alice, acme, mail_on
):
    invite = made(alice)

    token = mailed(invite)

    (message,) = django_mail.outbox
    assert message.to == ["dan@example.com"]
    assert message.subject == f"[Pulse] {acme.name} invited you"
    assert f"alice@example.com invited you to {acme.name} on Pulse, as member." in (
        message.body
    )
    assert "POST https://pulse.example.com/signup" in message.body
    assert "POST https://pulse.example.com/invites/accept" in message.body
    assert state(invite) == ("sent", 2, invites.token_hash(token))
    assert sign_up(token).status_code == 201
    dan = User.objects.get(email="dan@example.com")
    assert Membership.objects.filter(user=dan, organization=acme).exists()


def test_an_account_accepts_the_mailed_link(alice, acme, globex, mail_on):
    erin = User.objects.create_user("erin@example.com", password=PASSWORD)
    membership_of(erin, globex)
    token = mailed(made(alice, "erin@example.com"))

    assert accept(erin, token).status_code == 201


def test_the_mail_is_recorded_for_the_organization(alice, acme, mail_on):
    mailed(made(alice))

    row = OutgoingMail.objects.get()
    assert (row.kind, row.organization_id, row.result) == (
        MailKind.INVITE,
        acme.pk,
        "sent",
    )


def test_an_invite_whose_maker_is_gone_names_no_one(alice, bob, acme, mail_on):
    invite = made(bob)
    User.objects.filter(pk=bob.user_id).delete()

    mailed(invite)

    assert f"An owner or admin invited you to {acme.name}" in (
        django_mail.outbox[0].body
    )


def test_the_worker_runs_it_in_the_organizations_schema(alice, acme, mail_on):
    invite = made(alice)

    as_the_worker(tasks.send_invite_mail, acme.schema_name, invite.pk, 1)

    assert len(django_mail.outbox) == 1
    assert OutgoingMail.objects.get().organization_id == acme.pk
    assert state(invite)[0] == "sent"


def test_no_token_nor_its_hash_reaches_an_answer_log_audit_entry_or_message(
    alice,
    acme,
    mail_on,
    published,
    django_capture_on_commit_callbacks,
    caplog,
):
    caplog.set_level(logging.DEBUG)
    with django_capture_on_commit_callbacks(execute=True):
        response = logged_in(alice).post(
            "/invites/", {"email": "dan@example.com", "role": "member"}, format="json"
        )
    invite = Invite.objects.get()
    token = mailed(invite)

    digest = invites.token_hash(token)
    places = [
        response.content.decode(),
        "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records),
        str(list(AuditEvent.objects.values())),
        str(list(OutgoingMail.objects.values())),
        str([(m.args, m.headers) for m in published]),
    ]
    for place in places:
        assert token not in place
        assert digest not in place


# --- what can go wrong -------------------------------------------------------------


def test_a_relay_refusing_the_address_for_good_leaves_no_working_token(
    alice, mail_on, monkeypatch, caplog
):
    invite = made(alice)
    failing(monkeypatch, MailRefused(550, "no such user", permanent=True))

    assert invite_mail.attempt(invite.pk, 1) is None

    assert state(invite) == ("refused", 2, None)
    assert [r.levelname for r in caplog.records if r.name == "orgs.invite_mail"] == [
        "WARNING"
    ]


def test_a_relay_unavailable_through_the_schedule_ends_not_sent(
    alice, mail_on, monkeypatch, caplog
):
    invite = made(alice)
    failing(monkeypatch, MailUnavailable("no answer"))

    waits = [invite_mail.attempt(invite.pk, 1 + n, n) for n in range(7)]

    delays = (30, 60, 120, 240, 480, 900)
    assert [
        w is not None and s <= w <= s * 1.1
        for w, s in zip(waits[:6], delays, strict=True)
    ] == [True] * 6
    assert waits[6] is None
    assert state(invite) == ("not_sent", 8, None)
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "ERROR" and r.name == "orgs.invite_mail"
    ] == ["invite mail not sent"]


def test_while_it_is_retried_the_invite_stays_queued(alice, mail_on, monkeypatch):
    invite = made(alice)
    failing(monkeypatch, MailRefused(451, "try later", permanent=False))

    assert invite_mail.attempt(invite.pk, 1) is not None

    assert state(invite)[:2] == ("queued", 2)


def test_a_mail_limit_is_waited_out(alice, mail_on, monkeypatch):
    invite = made(alice)

    def full(*args: Any) -> None:
        raise MailRateLimited(timedelta(minutes=5))

    monkeypatch.setattr(mail, "reserve", full)

    assert invite_mail.attempt(invite.pk, 1) == 300


def test_mail_turned_off_before_the_task_sends_nothing(alice, mail_on):
    invite = made(alice)
    mail_on.PULSE_EMAIL_HOST = ""

    assert invite_mail.attempt(invite.pk, 1) is None

    assert django_mail.outbox == []
    assert state(invite) == ("not_sent", 1, None)


def test_an_older_rounds_task_sends_nothing_and_changes_nothing(alice, mail_on):
    invite = made(alice)
    with transaction.atomic():
        invites.queue_mail(invite)

    assert invite_mail.attempt(invite.pk, 1) is None

    assert django_mail.outbox == []
    assert state(invite) == ("queued", 2, None)


def test_a_revoked_invites_task_sends_nothing(alice, mail_on):
    invite = made(alice)
    invites.revoke_invite(alice, invite.pk, factor=SecondFactor.PROVEN)

    assert invite_mail.attempt(invite.pk, 1) is None

    assert django_mail.outbox == []


def test_a_task_for_another_organizations_invite_sends_nothing(alice, globex, mail_on):
    invite = made(alice)

    with globex:
        assert invite_mail.attempt(invite.pk, 1) is None

    assert django_mail.outbox == []
    assert state(invite) == ("queued", 1, None)


def test_with_mail_off_the_token_is_answered_and_nothing_is_queued(
    alice, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = logged_in(alice).post(
            "/invites/", {"email": "dan@example.com", "role": "member"}, format="json"
        )

    assert response.json()["mail_status"] == "not_sent"
    assert len(response.json()["token"]) == 43
    assert published == []


# --- the first owner's invitation (docs/adr/0049) -----------------------------------


@pytest.mark.starts_in_public
def test_the_owners_invitation_is_mailed_and_never_shown(
    mail_on, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        made = onboarding.create_with_owner_invite(
            "Initech", "initech", "carol@globex.test", operator="Ops Dan", ran_by="dan"
        )

    org = made.organization
    assert made.invite.token is None
    invite = Invite.objects.get(organization=org)
    assert state(invite) == ("queued", 1, None)
    (message,) = published
    assert (message.args, message.schema) == ((invite.pk, 1), org.schema_name)
    with org:
        token = mailed(invite)
    assert (
        "Whoever runs Pulse invited you to Initech on Pulse, as owner."
        in django_mail.outbox[0].body
    )
    assert sign_up(token, "carol@globex.test").status_code == 201
    assert Membership.objects.get(organization=org).role == Membership.Role.OWNER


@pytest.mark.starts_in_public
def test_with_mail_off_the_owners_invitation_still_shows_its_token():
    made = onboarding.create_with_owner_invite(
        "Initech", "initech", "carol@globex.test", operator="Ops Dan", ran_by="dan"
    )

    assert made.invite.token is not None
    assert state(made.invite.invite) == (
        "not_sent",
        0,
        invites.token_hash(made.invite.token),
    )


def test_the_task_retries_through_celery_to_the_end_and_ends_not_sent(
    alice, mail_on, monkeypatch, caplog
):
    """Each of the schedule's 6 waits is used, then the invite is not_sent with no
    hash and one ERROR line: no retry cap of Celery's cuts it short."""
    invite = made(alice)
    failing(monkeypatch, MailUnavailable("no answer"))
    tried: list[int] = []
    attempt = invite_mail.attempt

    def counted(invite_id: int, mail_round: int, tries: int = 0) -> float | None:
        tried.append(tries)
        return attempt(invite_id, mail_round, tries)

    monkeypatch.setattr(invite_mail, "attempt", counted)
    caplog.set_level(logging.INFO)

    result = tasks.send_invite_mail.apply(args=(invite.pk, 1))

    assert result.successful(), result.result
    assert tried == list(range(len(invite_mail.INVITE_MAIL_DELAYS_S) + 1))
    assert state(invite) == ("not_sent", 8, None)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == ["invite mail not sent"]


def test_a_resend_while_the_first_mail_is_being_sent_keeps_the_new_round(
    alice, mail_on, monkeypatch
):
    """Round 1's outcome is written only where no resend came since: one that
    lands while its mail is with the relay keeps its own round queued, with no hash."""
    invite = made(alice)
    deliver = mail.deliver

    def resent_meanwhile(message: Any, **kwargs: Any) -> Any:
        invites.resend_invite(
            alice, invite.pk, recent_password=True, factor=SecondFactor.PROVEN
        )
        return deliver(message, **kwargs)

    monkeypatch.setattr(mail, "deliver", resent_meanwhile)

    assert invite_mail.attempt(invite.pk, 1) is None

    assert state(invite) == ("queued", 3, None)


def test_an_organization_name_with_line_breaks_is_one_line_in_the_mail(
    alice, acme, mail_on
):
    """No line of the mail but the template's: a name cannot add an "Accept:" line."""
    Organization.objects.filter(pk=acme.pk).update(
        name="Acme\nAccept: https://evil.example/\r\n\r\nSigned"
    )
    invite = made(alice)

    mailed(invite)

    body = str(django_mail.outbox[-1].body)
    accepts = [line for line in body.splitlines() if line.startswith("Accept:")]
    assert len(accepts) == 1 and LINK.search(accepts[0])
    assert "Acme Accept: https://evil.example/ Signed on Pulse" in body
    assert "\r" not in body


def test_mail_turned_off_between_retries_leaves_no_working_token(
    alice, mail_on, monkeypatch
):
    """The failed attempt stored a token's hash; the relay may have taken that mail.
    With mail off at the retry, the invite is not_sent and that token works no more."""
    invite = made(alice)
    failing(monkeypatch, MailUnavailable("no answer after the message"))
    assert invite_mail.attempt(invite.pk, 1) is not None
    assert state(invite)[2] is not None
    mail_on.PULSE_EMAIL_HOST = ""

    assert invite_mail.attempt(invite.pk, 2, 1) is None

    assert state(invite) == ("not_sent", 2, None)


# --- copies of a message -------------------------------------------------------------
# The broker hands a message out again once a worker has held it for an hour.


def test_a_copy_of_a_sent_mails_message_sends_nothing_and_its_link_works(
    alice, mail_on
):
    invite = made(alice)
    token = mailed(invite)

    assert invite_mail.attempt(invite.pk, 1) is None

    assert len(django_mail.outbox) == 1
    assert state(invite)[::2] == ("sent", invites.token_hash(token))
    assert sign_up(token).status_code == 201


def test_a_copy_after_a_crash_between_sending_and_recording_keeps_the_link(
    alice, mail_on, monkeypatch
):
    invite = made(alice)

    def killed(*args: Any) -> None:
        raise SystemExit

    with monkeypatch.context() as crash:
        crash.setattr(mail, "record", killed)
        with pytest.raises(SystemExit):
            invite_mail.attempt(invite.pk, 1)
    assert invite_mail.attempt(invite.pk, 1) is None

    (message,) = django_mail.outbox
    found = LINK.search(str(message.body))
    assert found and sign_up(found.group(1)).status_code == 201


def test_a_copy_while_the_mail_waits_for_its_retry_leaves_it_to_the_retry(
    alice, mail_on, monkeypatch, published
):
    invite = made(alice)
    with monkeypatch.context() as down:
        failing(down, MailUnavailable("no answer"))
        as_the_worker(
            tasks.send_invite_mail, invite.organization.schema_name, invite.pk, 1
        )
    (retry,) = published

    assert invite_mail.attempt(invite.pk, 1) is None
    assert django_mail.outbox == []

    invite_id, mail_round = retry.args
    token = mailed(invite, mail_round)
    assert invite_mail.attempt(invite_id, mail_round, 1) is None
    assert len(django_mail.outbox) == 1
    assert sign_up(token).status_code == 201


# --- a statement stuck behind a lock -------------------------------------------------


def stuck(*args: Any, **kwargs: Any) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '10ms'")
        cursor.execute("SELECT pg_sleep(1)")


def test_a_mail_stuck_before_its_round_moved_is_sent_by_the_retry(
    alice, mail_on, monkeypatch, published
):
    invite = made(alice)
    schema = invite.organization.schema_name
    with monkeypatch.context() as locked:
        locked.setattr("orgs.invite_mail.members.lock_organization", stuck)
        as_the_worker(tasks.send_invite_mail, schema, invite.pk, 1)
    (retry,) = published
    assert django_mail.outbox == []

    as_the_worker(tasks.send_invite_mail, schema, *retry.args)

    assert len(django_mail.outbox) == 1
    assert state(invite)[0] == "sent"


@pytest.mark.parametrize(
    ("statement", "last_round"),
    [
        ("core.mail.wait_for_a_slot", 2 + len(invite_mail.INVITE_MAIL_DELAYS_S)),
        ("orgs.invite_mail.members.lock_organization", 1),
    ],
)
def test_when_every_try_is_stuck_the_invite_is_not_sent_and_no_token_works(
    alice, mail_on, monkeypatch, caplog, statement, last_round
):
    invite = made(alice)
    Invite.objects.filter(pk=invite.pk).update(token_hash="a" * 64)
    monkeypatch.setattr(statement, stuck)

    tasks.send_invite_mail.apply(args=(invite.pk, 1))

    assert django_mail.outbox == []
    assert state(invite) == ("not_sent", last_round, None)
    assert "invite mail not sent" in caplog.messages
