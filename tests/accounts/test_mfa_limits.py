"""Wrong second-factor codes are counted per account for the hour, by every route
that checks one, and per address on the code routes; without Redis, 503
(docs/adr/0056)."""

import pytest

from accounts import mfa
from accounts.models import User
from core.errors import UnavailableError
from tests.conftest import TenantClient, enrol, token_for, totp

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only carol knows"
HOUR = 1_800_000_000 - 1_800_000_000 % 3600


@pytest.fixture
def clock(monkeypatch):
    def at(moment: float) -> None:
        monkeypatch.setattr(mfa, "attempts_clock", lambda: moment)

    at(HOUR)
    return at


@pytest.fixture
def carol(settings) -> User:
    # The address limit apart: this file is about the account's.
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    enrol(carol)
    return carol


def client_with(token: str, address: str = "203.0.113.7") -> TenantClient:
    client = TenantClient(REMOTE_ADDR=address)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def reauth(user: User, code: str):
    token = token_for(user, factor="enrolled")
    return client_with(token).post(
        "/reauth", {"password": PASSWORD, "code": code}, format="json"
    )


def test_ten_wrong_codes_in_an_hour_refuse_even_the_right_one(carol, clock, settings):
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 10
    for _ in range(10):
        assert reauth(carol, totp(steps=5)).status_code == 403

    over = reauth(carol, totp())

    assert over.status_code == 429
    assert over["Retry-After"] == "3600"
    clock(HOUR + 3600)
    assert reauth(carol, totp()).status_code == 200


def test_wrong_codes_at_confirm_and_at_reauth_add_up(clock, settings):
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 3
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
    bob = User.objects.create_user("bob@example.com", PASSWORD)
    client = client_with(token_for(bob, factor="none"))
    secret = client.post("/me/mfa").json()["secret"]
    wrong = {"code": totp(secret, steps=5)}
    assert client.post("/me/mfa/confirm", wrong, format="json").status_code == 400
    right = {"code": totp(secret)}
    assert client.post("/me/mfa/confirm", right, format="json").status_code == 200
    assert reauth(bob, totp(secret, steps=5)).status_code == 403
    assert reauth(bob, totp(secret, steps=6)).status_code == 403

    assert reauth(bob, totp(secret, steps=1)).status_code == 429


def test_one_accounts_wrong_codes_leave_anothers_count_alone(carol, clock, settings):
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 2
    assert reauth(carol, totp(steps=5)).status_code == 403
    bob = User.objects.create_user("bob@example.com", PASSWORD)
    pending = client_with(token_for(bob, factor="none"))
    pending.post("/me/mfa")
    assert (
        pending.post("/me/mfa/confirm", {"code": "000000"}, format="json").status_code
        == 400
    )

    assert reauth(carol, totp()).status_code == 200


def test_confirms_with_no_factor_waiting_cost_the_account_nothing(
    carol, clock, settings
):
    """Someone holding only a token of an enrolled account cannot spend its count
    through /me/mfa/confirm, which answers 404 with no factor waiting."""
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 10
    holder = client_with(token_for(carol, factor="enrolled"))
    for _ in range(10):
        answer = holder.post("/me/mfa/confirm", {"code": "000000"}, format="json")
        assert answer.status_code == 404

    assert reauth(carol, totp()).status_code == 200


def test_a_confirm_with_no_factor_waiting_answers_404_even_at_the_limit(
    carol, clock, settings
):
    """Nothing waiting is decided before the count: a full count is not touched."""
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 2
    for _ in range(2):
        assert reauth(carol, totp(steps=5)).status_code == 403
    holder = client_with(token_for(carol, factor="enrolled"))

    answer = holder.post("/me/mfa/confirm", {"code": "000000"}, format="json")

    assert answer.status_code == 404


def test_a_right_code_gives_its_count_back(carol, clock, settings):
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 2
    assert reauth(carol, totp(steps=5)).status_code == 403
    assert reauth(carol, totp()).status_code == 200

    assert reauth(carol, totp(steps=6)).status_code == 403


def test_wrong_codes_at_login_count_with_those_at_reauth(carol, clock, settings):
    settings.PULSE_WRONG_MFA_CODE_LIMIT_PER_HOUR = 3
    anyone = TenantClient(REMOTE_ADDR="203.0.113.9")
    login = {"email": carol.email, "password": PASSWORD}
    second = {
        "challenge": anyone.post("/login", login, format="json").json()["challenge"]
    }
    for steps in (5, 6):
        second["code"] = totp(steps=steps)
        assert anyone.post("/login/mfa", second, format="json").status_code == 401
    assert reauth(carol, totp(steps=7)).status_code == 403

    second["code"] = totp()
    over = anyone.post("/login/mfa", second, format="json")

    assert over.status_code == 429
    assert "Retry-After" in over


def test_the_login_code_route_is_limited_per_address(carol, settings, one_clock_minute):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2
    anyone = TenantClient(REMOTE_ADDR="203.0.113.10")
    body = {"challenge": "not-a-challenge", "code": "123456"}

    answers = [anyone.post("/login/mfa", body, format="json") for _ in range(3)]

    assert [a.status_code for a in answers] == [401, 401, 429]


def test_the_confirm_route_is_limited_per_address(settings, one_clock_minute):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 2
    clients = [
        client_with(
            token_for(User.objects.create_user(f"m{n}@example.com"), factor="none")
        )
        for n in range(3)
    ]
    answers = [
        client.post("/me/mfa/confirm", {"code": "123456"}, format="json")
        for client in clients
    ]

    assert [a.status_code for a in answers] == [404, 404, 429]
    assert "Retry-After" in answers[2]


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


def test_with_redis_down_a_confirm_answers_503(redis_down):
    bob = User.objects.create_user("bob@example.com", PASSWORD)

    response = client_with(token_for(bob, factor="none")).post(
        "/me/mfa/confirm", {"code": "123456"}, format="json"
    )

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert response["Retry-After"] == "5"


def test_with_redis_down_a_login_code_answers_503(redis_down):
    response = TenantClient(REMOTE_ADDR="203.0.113.7").post(
        "/login/mfa", {"challenge": "not-a-challenge", "code": "123456"}, format="json"
    )

    assert (response.status_code, response.json()) == (503, UNAVAILABLE)


def test_with_redis_down_no_code_is_checked_uncounted(carol, redis_down):
    with pytest.raises(UnavailableError):
        mfa.count_attempt(carol.pk)
