"""The mails that tell a person their second factor changed (docs/adr/0056-mfa.md,
D9): set up, removed, a recovery code used, reset by the operator. Queued after the
change commits, never holding a code, a secret or a link."""

import logging
from typing import Any

import kombu.exceptions
import pytest
from django.core import mail as django_mail
from django.utils import timezone

from accounts import enrolment, mailing, mfa, mfa_notices, tasks
from accounts.models import AccountEvent, User
from core.mail import MailUnavailable
from tests.conftest import MFA_SECRET, TenantClient, enrol, token_for, totp

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

EMAIL = "bob@acme.example"
PASSWORD = "a long passphrase only Bob knows"
NOT_YOU = "If it was not you, contact whoever runs Pulse for you.\n"


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    return settings


@pytest.fixture
def bob() -> User:
    return User.objects.create_user(EMAIL, PASSWORD)


@pytest.fixture
def queued(monkeypatch) -> list[tuple[Any, ...]]:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *a: sent.append(a))
    return sent


def event(user: User, action: AccountEvent.Action) -> AccountEvent:
    return AccountEvent.objects.create(user=user, action=action, at=timezone.now())


def bobs_client(bob: User) -> TenantClient:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(bob, factor='none')}")
    return client


# ---- Queued by each change, after it commits ---------------------------------------


def test_setting_one_up_queues_its_notice(
    bob, queued, django_capture_on_commit_callbacks
):
    client = bobs_client(bob)
    secret = client.post("/me/mfa").json()["secret"]

    with django_capture_on_commit_callbacks(execute=True):
        confirmed = client.post(
            "/me/mfa/confirm", {"code": totp(secret)}, format="json"
        )

    assert confirmed.status_code == 200
    done = AccountEvent.objects.get(user=bob, action=AccountEvent.Action.MFA_ENROLLED)
    assert queued == [(done.pk,)]


def test_removing_it_queues_its_notice(bob, queued, django_capture_on_commit_callbacks):
    enrol(bob)
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(bob)}")

    with django_capture_on_commit_callbacks(execute=True):
        assert client.delete("/me/mfa").status_code == 204

    done = AccountEvent.objects.get(user=bob, action=AccountEvent.Action.MFA_REMOVED)
    assert queued == [(done.pk,)]


def test_a_login_with_a_recovery_code_queues_its_notice(
    bob, queued, django_capture_on_commit_callbacks
):
    enrol(bob)
    (code, *_) = mfa.new_recovery_codes(bob.pk, timezone.now())
    waiting = TenantClient().post(
        "/login", {"email": EMAIL, "password": PASSWORD}, format="json"
    )

    with django_capture_on_commit_callbacks(execute=True):
        finished = TenantClient().post(
            "/login/mfa",
            {"challenge": waiting.json()["challenge"], "code": code},
            format="json",
        )

    assert finished.status_code == 200
    used = AccountEvent.objects.get(
        user=bob, action=AccountEvent.Action.MFA_RECOVERY_CODE_USED
    )
    assert queued == [(used.pk,)]


@pytest.mark.after_commit_may_fail
def test_a_login_with_a_recovery_code_answers_while_the_broker_is_down(
    bob, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    enrol(bob)
    (code, *_) = mfa.new_recovery_codes(bob.pk, timezone.now())
    waiting = TenantClient().post(
        "/login", {"email": EMAIL, "password": PASSWORD}, format="json"
    )

    def broker_down(*args):
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(tasks.send_mfa_notice, "delay", broker_down)

    with django_capture_on_commit_callbacks(execute=True):
        finished = TenantClient().post(
            "/login/mfa",
            {"challenge": waiting.json()["challenge"], "code": code},
            format="json",
        )

    assert finished.status_code == 200
    assert AccountEvent.objects.filter(
        user=bob, action=AccountEvent.Action.MFA_RECOVERY_CODE_USED
    ).exists()
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
        "after_commit_failed: accounts.mfa_notices.queue.<locals>.<lambda> OperationalError"
    ]


def test_reauth_with_a_recovery_code_queues_its_notice(
    bob, queued, django_capture_on_commit_callbacks
):
    enrol(bob)
    (code, *_) = mfa.new_recovery_codes(bob.pk, timezone.now())
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(bob)}")

    with django_capture_on_commit_callbacks(execute=True):
        answer = client.post(
            "/reauth", {"password": PASSWORD, "code": code}, format="json"
        )

    assert answer.status_code == 200
    used = AccountEvent.objects.get(
        user=bob, action=AccountEvent.Action.MFA_RECOVERY_CODE_USED
    )
    assert queued == [(used.pk,)]


def test_a_code_from_the_app_queues_nothing(
    bob, queued, django_capture_on_commit_callbacks
):
    enrol(bob)
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(bob)}")

    with django_capture_on_commit_callbacks(execute=True):
        client.post("/reauth", {"password": PASSWORD, "code": totp()}, format="json")

    assert queued == []


def test_a_refused_change_queues_nothing(
    bob, queued, django_capture_on_commit_callbacks
):
    client = bobs_client(bob)
    client.post("/me/mfa")

    with django_capture_on_commit_callbacks(execute=True):
        wrong = client.post("/me/mfa/confirm", {"code": "000000"}, format="json")

    assert wrong.status_code == 400
    assert queued == []


# ---- The mail ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "subject", "said"),
    [
        (
            AccountEvent.Action.MFA_ENROLLED,
            "[Pulse] A second factor was set up for your account",
            "A second factor was set up for your Pulse account",
        ),
        (
            AccountEvent.Action.MFA_REPLACED,
            "[Pulse] The second factor of your account moved to a new app",
            "The second factor of your Pulse account moved to a new authenticator app",
        ),
        (
            AccountEvent.Action.MFA_REMOVED,
            "[Pulse] The second factor of your account was removed",
            "The second factor of your Pulse account was removed",
        ),
        (
            AccountEvent.Action.MFA_RECOVERY_CODE_USED,
            "[Pulse] A recovery code of your account was used",
            "A recovery code of your Pulse account was used",
        ),
        (
            AccountEvent.Action.MFA_RESET_BY_OPERATOR,
            "[Pulse] The second factor of your account was reset",
            "The second factor of your Pulse account was reset by whoever runs Pulse",
        ),
    ],
)
def test_each_notice_says_what_happened_and_when(mail_on, bob, action, subject, said):
    done = event(bob, action)

    tasks.send_mfa_notice(done.pk)

    (message,) = django_mail.outbox
    assert message.to == [EMAIL]
    assert message.subject == subject
    assert said in message.body
    assert f"{done.at:%Y-%m-%d %H:%M} UTC" in message.body
    assert message.body.endswith(NOT_YOU)


def test_a_notice_holds_no_secret_code_or_link(mail_on, bob):
    enrol(bob)
    codes = mfa.new_recovery_codes(bob.pk, timezone.now())
    for action in mfa_notices.NOTICES:
        tasks.send_mfa_notice(event(bob, action).pk)

    bodies = "\n".join(str(m.body) + m.subject for m in django_mail.outbox)
    assert len(django_mail.outbox) == len(mfa_notices.NOTICES)
    assert MFA_SECRET not in bodies
    assert not any(code in bodies for code in codes)
    assert "http" not in bodies and "otpauth" not in bodies


def test_with_mail_off_nothing_is_sent(bob):
    tasks.send_mfa_notice(event(bob, AccountEvent.Action.MFA_ENROLLED).pk)

    assert django_mail.outbox == []


def test_an_event_that_is_gone_or_of_another_kind_sends_nothing(mail_on, bob):
    tasks.send_mfa_notice(event(bob, AccountEvent.Action.LOGIN).pk)
    tasks.send_mfa_notice(0)

    assert django_mail.outbox == []


def test_the_notice_retries_on_the_notice_schedule_then_gives_up(
    mail_on, bob, monkeypatch, caplog
):
    from core import mail

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise MailUnavailable("no answer")

    monkeypatch.setattr(mail, "deliver", refuse)
    tried: list[int] = []
    send = mfa_notices.send

    def counted(event_id: int, attempt: int = 0) -> float | None:
        tried.append(attempt)
        return send(event_id, attempt)

    monkeypatch.setattr(mfa_notices, "send", counted)
    caplog.set_level(logging.INFO)
    done = event(bob, AccountEvent.Action.MFA_REMOVED)

    result = tasks.send_mfa_notice.apply(args=(done.pk,))

    assert result.successful(), result.result
    assert tried == list(range(len(mailing.NOTICE_MAIL_DELAYS_S) + 1))
    assert "second factor notice not mailed" in [r.getMessage() for r in caplog.records]


def test_the_operators_reset_is_mailed_after_its_change(
    mail_on, bob, django_capture_on_commit_callbacks, monkeypatch
):
    enrol(bob)
    monkeypatch.setattr(
        tasks.send_mfa_notice, "delay", lambda event_id: tasks.send_mfa_notice(event_id)
    )

    with django_capture_on_commit_callbacks(execute=True):
        enrolment.reset_by_operator(EMAIL, "Ops Dan", "dan")

    (message,) = django_mail.outbox
    assert message.subject == "[Pulse] The second factor of your account was reset"
