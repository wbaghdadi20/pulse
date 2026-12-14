"""The reset request's counts: 3 an hour per email by default, known or not, and the login limit
per address, counted apart; over either the answer stays 202 and nothing is queued.
When the counts cannot be made, both reset routes answer 503."""

from typing import Any

import pytest

from accounts import password_reset, tasks
from accounts.models import User
from tests.conftest import TenantClient

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

ASKED = {"detail": "If an account exists, a mail was sent."}
HOUR = 1_800_000_000 // 3600 * 3600


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    return settings


@pytest.fixture
def queued(monkeypatch) -> list[tuple[Any, ...]]:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tasks.send_password_reset, "delay", lambda *args: sent.append(args)
    )
    return sent


@pytest.fixture
def clock(monkeypatch):
    """Pins the counts' clock 10 minutes into an hour; call it to move it."""

    def at(moment: float) -> None:
        monkeypatch.setattr(password_reset, "counts_clock", lambda: moment)

    at(HOUR + 600)
    return at


def ask(email: str, n: int):
    return TenantClient(REMOTE_ADDR=f"198.51.100.{n}").post(
        "/password-reset", {"email": email}, format="json"
    )


@pytest.mark.parametrize("email", ["bob@acme.example", "nobody@acme.example"])
def test_the_fourth_request_for_one_email_in_an_hour_queues_nothing(
    mail_on, queued, clock, email
):
    User.objects.create_user("bob@acme.example", "a long passphrase only Bob knows")

    answers = [ask(email, n) for n in range(1, 5)]

    assert [(a.status_code, a.json()) for a in answers] == [(202, ASKED)] * 4
    assert len(queued) == 3


def test_the_count_per_email_is_a_setting(mail_on, queued, clock):
    mail_on.PULSE_PASSWORD_RESET_PER_EMAIL_PER_HOUR = 1

    for n in range(1, 3):
        ask("bob@acme.example", n)

    assert len(queued) == 1


def test_the_count_per_email_starts_again_the_next_hour(mail_on, queued, clock):
    for n in range(1, 5):
        ask("bob@acme.example", n)
    clock(HOUR + 3600)

    ask("bob@acme.example", 5)

    assert len(queued) == 4


def test_past_the_address_limit_nothing_is_queued_and_the_email_is_not_counted(
    mail_on, settings, queued, clock
):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2

    answers = [ask(f"person{i}@acme.example", 9).status_code for i in range(3)]
    ask("person2@acme.example", 10)

    assert answers == [202, 202, 202]
    assert len(queued) == 3


def test_reset_requests_do_not_spend_the_login_limit(mail_on, settings, queued, clock):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2
    for i in range(3):
        ask(f"person{i}@acme.example", 9)

    login = TenantClient(REMOTE_ADDR="198.51.100.9").post(
        "/login", {"email": "x@acme.example", "password": "whatever"}, format="json"
    )

    assert login.status_code == 401


@pytest.fixture
def redis_down(settings):
    settings.CACHES = {
        **settings.CACHES,
        "ratelimit": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        },
    }


UNAVAILABLE = {"detail": "Rate limits cannot be counted right now; try again shortly."}


def test_with_redis_down_a_request_answers_503(mail_on, queued, redis_down):
    response = ask("bob@acme.example", 1)

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert response.headers["Retry-After"] == "5"
    assert queued == []


def test_with_redis_down_a_confirm_answers_503(mail_on, redis_down):
    response = TenantClient().post(
        "/password-reset/confirm",
        {"token": "whatever", "password": "a long new passphrase"},
        format="json",
    )

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert response.headers["Retry-After"] == "5"
