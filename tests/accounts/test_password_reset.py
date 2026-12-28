"""Setting a new password with a reset link: once, within 30 minutes, with sign-up's
rules; then every session of the account ends and a notice is mailed."""

import logging
import re
from datetime import timedelta
from typing import Any

import kombu.exceptions
import pytest
from django.core import mail as django_mail
from django.utils import timezone

from accounts import password_reset, tasks
from accounts.models import AccountEvent, PasswordReset, User
from core.db import database_clock
from tests.conftest import TenantClient

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

EMAIL = "bob@acme.example"
PASSWORD = "a long passphrase only Bob knows"
NEW_PASSWORD = "an even longer passphrase Bob chose"
LINK = re.compile(r"password-reset#token=([\w-]+)")
NOT_VALID = {"token": ["This link is not valid any more."]}


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    return settings


@pytest.fixture
def notices(monkeypatch) -> list[tuple[Any, ...]]:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tasks.send_password_notice, "delay", lambda *args: sent.append(args)
    )
    return sent


@pytest.fixture
def bob() -> User:
    return User.objects.create_user(EMAIL, PASSWORD)


def mailed_token() -> str:
    """A reset link for Bob, as the task mails it."""
    django_mail.outbox.clear()
    tasks.send_password_reset(User.objects.get(email=EMAIL).pk, database_clock())
    (message,) = django_mail.outbox
    found = LINK.search(str(message.body))
    assert found
    return found.group(1)


def confirm(token: str, password: str = NEW_PASSWORD, n: int = 1):
    return TenantClient(REMOTE_ADDR=f"198.51.100.{n}").post(
        "/password-reset/confirm",
        {"token": token, "password": password},
        format="json",
    )


def log_in(password: str):
    return TenantClient().post(
        "/login", {"email": EMAIL, "password": password}, format="json"
    )


def test_with_mail_off_the_route_does_not_exist(bob):
    response = confirm("whatever")

    assert (response.status_code, response.json()) == (404, {"detail": "Not found."})


def test_a_link_sets_a_new_password_once(mail_on, bob, notices):
    token = mailed_token()

    first = confirm(token)
    second = confirm(token, "yet another long passphrase", n=2)

    assert first.status_code == 204
    assert (second.status_code, second.json()) == (400, NOT_VALID)
    assert log_in(PASSWORD).status_code == 401
    assert log_in(NEW_PASSWORD).status_code == 200
    assert not PasswordReset.objects.exists()


def test_a_link_works_for_30_minutes(mail_on, bob, notices):
    token = mailed_token()
    PasswordReset.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

    response = confirm(token)

    assert (response.status_code, response.json()) == (400, NOT_VALID)
    assert log_in(PASSWORD).status_code == 200


def test_only_the_newest_link_works(mail_on, bob, notices):
    older = mailed_token()
    newer = mailed_token()

    assert (confirm(older).status_code, confirm(older).json()) == (400, NOT_VALID)
    assert confirm(newer).status_code == 204


@pytest.mark.parametrize("token", ["", "x" * 129])
def test_a_token_that_cannot_be_one_is_refused_by_its_shape(mail_on, bob, token):
    response = confirm(token)

    assert response.status_code == 400
    assert "token" in response.json()


def test_an_unknown_token_is_refused(mail_on, bob):
    response = confirm("not-a-token-anyone-was-sent")

    assert (response.status_code, response.json()) == (400, NOT_VALID)


def test_a_weak_password_is_refused_with_sign_ups_words_and_the_link_still_works(
    mail_on, bob, notices
):
    token = mailed_token()

    weak = confirm(token, "password")
    close_to_the_email = confirm(token, "bob@acme.example")

    assert (weak.status_code, weak.json()) == (
        400,
        {"password": ["This password is too common."]},
    )
    assert close_to_the_email.status_code == 400
    assert "password" in close_to_the_email.json()
    assert confirm(token).status_code == 204


def test_every_session_of_the_account_ends(mail_on, bob, notices):
    tokens = [log_in(PASSWORD).json() for _ in range(2)]
    token = mailed_token()

    assert confirm(token).status_code == 204

    for issued in tokens:
        refreshed = TenantClient().post(
            "/token/refresh", {"refresh_token": issued["refresh_token"]}, format="json"
        )
        assert refreshed.status_code == 401
        me = TenantClient()
        me.credentials(HTTP_AUTHORIZATION=f"Bearer {issued['access_token']}")
        assert me.get("/me/sessions").status_code == 401


def test_a_password_breaking_several_rules_gets_each_as_sign_up_does(
    mail_on, bob, open_signup
):
    token = mailed_token()
    signup = TenantClient().post(
        "/signup",
        {
            "email": "erin@example.com",
            "password": "1234567",
            "organization_name": "Erins",
            "slug": "erins",
        },
        format="json",
    )

    refused = confirm(token, "1234567")

    assert refused.status_code == signup.status_code == 400
    assert len(refused.json()["password"]) >= 2
    assert refused.json()["password"] == signup.json()["password"]


def test_the_reset_is_in_the_accounts_activity(mail_on, bob, notices):
    confirm(mailed_token(), n=7)

    event = AccountEvent.objects.filter(user=bob).order_by("-at", "-pk").first()
    assert event is not None
    assert (event.action, event.address) == ("password_reset", "198.51.100.7")
    login = log_in(NEW_PASSWORD).json()
    me = TenantClient()
    me.credentials(HTTP_AUTHORIZATION=f"Bearer {login['access_token']}")
    actions = [e["action"] for e in me.get("/me/activity").json()["results"]]
    assert "password_reset" in actions


def test_a_notice_is_queued_after_the_commit_and_mailed(
    mail_on, bob, notices, django_capture_on_commit_callbacks
):
    token = mailed_token()
    with django_capture_on_commit_callbacks(execute=True):
        assert confirm(token).status_code == 204

    assert notices == [(bob.pk,)]
    django_mail.outbox.clear()
    tasks.send_password_notice(bob.pk)
    (message,) = django_mail.outbox
    assert message.to == [EMAIL]
    assert message.subject == "[Pulse] Your password was changed"
    assert "every session of the account was ended" in message.body
    assert "http" not in message.body


@pytest.mark.after_commit_may_fail
def test_the_reset_answers_while_the_broker_is_down(
    mail_on, bob, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    token = mailed_token()

    def broker_down(*args):
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(tasks.send_password_notice, "delay", broker_down)

    with django_capture_on_commit_callbacks(execute=True):
        response = confirm(token)

    assert response.status_code == 204
    assert log_in(NEW_PASSWORD).status_code == 200
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
        "after_commit_failed: accounts.password_reset.reset_password.<locals>.<lambda> OperationalError"
    ]


def test_no_notice_for_a_refused_reset(mail_on, bob, notices):
    confirm("not-a-token")

    assert notices == []


def test_the_token_is_in_no_log_line(mail_on, bob, notices, caplog):
    caplog.set_level(logging.DEBUG)
    token = mailed_token()
    confirm(token)

    everything = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    assert token not in everything
    assert password_reset.token_hash(token) not in everything


def test_the_confirm_route_has_a_limit_per_address(
    mail_on, settings, bob, one_clock_minute
):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2

    answers = [confirm("not-a-token", n=9).status_code for _ in range(3)]

    assert answers == [400, 400, 429]
    assert confirm("not-a-token", n=10).status_code == 400


def test_expired_links_are_deleted_a_day_after_they_expire(bob):
    carol = User.objects.create_user("carol@acme.example", PASSWORD)
    now = timezone.now()
    for user, expired in (
        (bob, timedelta(days=1, seconds=1)),
        (carol, timedelta(hours=23)),
    ):
        PasswordReset.objects.create(
            user=user,
            token_hash=password_reset.token_hash(user.email),
            created_at=now - expired - timedelta(minutes=30),
            expires_at=now - expired,
        )

    assert tasks.delete_expired_password_resets() == 1
    assert list(PasswordReset.objects.values_list("user", flat=True)) == [carol.pk]


def test_a_links_lifetime_is_counted_on_the_databases_clock(
    mail_on, bob, notices, monkeypatch
):
    """The worker writes the expiry, the api reads it: one clock for both."""
    token = mailed_token()
    ahead = timezone.now() + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: ahead)

    assert confirm(token).status_code == 204
