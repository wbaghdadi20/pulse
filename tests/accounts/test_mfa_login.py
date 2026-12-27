"""The two-step login of an account with a second factor: /login answers a
challenge for the right password, /login/mfa takes it with a code and answers the
tokens of a proven session (docs/adr/0056-mfa.md)."""

import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from django.core.cache import caches
from django.db.models.functions import Now
from django.utils import timezone

from accounts import challenge, enrolment, mfa, password_reset, recovery
from accounts.models import AccountEvent, MfaFactor, RecoveryProof, Session, User
from core.db import database_clock
from orgs.policy import SecondFactor
from tests.conftest import TenantClient, enrol, totp

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only carol knows"
EXPIRED = {
    "detail": "This login has expired: log in again.",
    "code": "mfa_challenge_expired",
}
WRONG = {"detail": "Wrong code.", "code": "invalid_mfa_code"}


@pytest.fixture
def carol(settings) -> User:
    # The address limits apart: this file is about the steps.
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    enrol(carol)
    return carol


def client() -> TenantClient:
    return TenantClient(REMOTE_ADDR="203.0.113.7")


def log_in(user: User, password: str = PASSWORD, **more: str):
    return client().post(
        "/login", {"email": user.email, "password": password, **more}, format="json"
    )


def challenge_of(user: User, **more: str) -> str:
    response = log_in(user, **more)
    assert response.json()["code"] == "mfa_code_required", response.json()
    return str(response.json()["challenge"])


def second_step(token: str, code: str):
    return client().post(
        "/login/mfa", {"challenge": token, "code": code}, format="json"
    )


def actions_of(user: User) -> list[str]:
    """What the person did: an operator's proof issued for them left out."""
    return [
        str(a)
        for a in AccountEvent.objects.filter(user=user)
        .exclude(action=AccountEvent.Action.RECOVERY_ISSUED)
        .values_list("action", flat=True)
        .order_by("pk")
    ]


def claims_of(access_token: str) -> dict[str, Any]:
    return jwt.decode(access_token, options={"verify_signature": False})


# ---- The first step --------------------------------------------------------------


def test_the_right_password_answers_a_challenge_and_no_tokens(carol):
    response = log_in(carol)

    assert response.status_code == 401
    body = response.json()
    assert body["detail"] == "Enter the code from your authenticator app."
    assert body["code"] == "mfa_code_required"
    assert len(body["challenge"]) >= 43
    assert response["Cache-Control"] == "no-store"
    assert not Session.objects.filter(user=carol).exists()
    assert actions_of(carol) == ["mfa_code_required"]


def test_a_wrong_password_answers_as_for_any_account_and_makes_no_challenge(carol):
    response = log_in(carol, password="not it")

    assert (response.status_code, response.json()) == (
        401,
        {"detail": "Invalid email or password."},
    )
    assert actions_of(carol) == ["login_failed"]


def test_an_account_whose_factor_waits_for_its_first_code_logs_in_with_its_password():
    bob = User.objects.create_user("bob@example.com", PASSWORD)
    mfa.new_pending_factor(bob.pk, bob.email, timezone.now())

    response = log_in(bob)

    assert response.status_code == 200
    assert "mfa_time" not in claims_of(response.json()["access_token"])


# ---- The second step -------------------------------------------------------------


def test_the_challenge_and_the_right_code_answer_the_tokens_of_a_proven_session(carol):
    response = second_step(challenge_of(carol), totp())

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    claims = claims_of(response.json()["access_token"])
    assert claims["mfa_time"] == claims["auth_time"]
    session = Session.objects.get(pk=claims["sid"])
    assert session.mfa_at is not None
    assert mfa.state(
        MfaFactor.objects.get(user=carol).confirmed_at, session.mfa_at
    ) is (SecondFactor.PROVEN)
    assert actions_of(carol) == ["mfa_code_required", "login"]


@pytest.fixture
def now(monkeypatch) -> datetime:
    """The moment the server judges codes at. On the real clock, a step of 30 s can end
    between the app's reading and the server's."""
    moment = timezone.now()
    monkeypatch.setattr(mfa, "database_clock", lambda: moment)
    return moment


def test_a_code_of_the_next_step_works_and_two_steps_away_does_not(carol, now):
    two_away, next_one = totp(steps=2, now=now), totp(steps=1, now=now)

    assert second_step(challenge_of(carol), two_away).status_code == 401
    assert second_step(challenge_of(carol), next_one).status_code == 200


def test_a_code_of_the_step_before_works_and_two_steps_before_does_not(carol, now):
    """A phone whose clock runs behind."""
    two_before, one_before = totp(steps=-2, now=now), totp(steps=-1, now=now)

    assert second_step(challenge_of(carol), two_before).status_code == 401
    assert second_step(challenge_of(carol), one_before).status_code == 200


def test_a_wrong_code_is_refused_recorded_and_leaves_the_challenge_usable(carol):
    token = challenge_of(carol)

    response = second_step(token, "000000" if totp() != "000000" else "111111")

    assert (response.status_code, response.json()) == (401, WRONG)
    assert actions_of(carol) == ["mfa_code_required", "mfa_code_failed"]
    assert second_step(token, totp()).status_code == 200


def test_a_challenge_works_once(carol):
    token = challenge_of(carol)
    assert second_step(token, totp()).status_code == 200

    response = second_step(token, totp(steps=1))

    assert (response.status_code, response.json()) == (401, EXPIRED)


def test_a_code_used_at_one_login_is_refused_at_the_next(carol):
    code = totp()
    assert second_step(challenge_of(carol), code).status_code == 200

    response = second_step(challenge_of(carol), code)

    assert (response.status_code, response.json()) == (401, WRONG)


def test_an_unknown_challenge_is_expired():
    response = second_step("not-a-challenge", "123456")

    assert (response.status_code, response.json()) == (401, EXPIRED)


@pytest.mark.starts_in_public
def test_a_challenge_expires_after_five_minutes(carol, monkeypatch):
    token = challenge_of(carol)
    assert challenge.pending(token) is not None
    later = time.time() + 300 + 1
    monkeypatch.setattr(
        "django.core.cache.backends.locmem.time", SimpleNamespace(time=lambda: later)
    )

    assert challenge.pending(token) is None


def test_a_password_changed_between_the_steps_makes_the_challenge_dead(carol):
    token = challenge_of(carol)
    carol.set_password("another long passphrase")
    carol.save(update_fields=["password"])

    response = second_step(token, totp())

    assert (response.status_code, response.json()) == (401, EXPIRED)
    assert not Session.objects.filter(user=carol).exists()


def test_a_factor_removed_between_the_steps_makes_the_challenge_dead(carol):
    token = challenge_of(carol)
    mfa.forget(carol.pk)

    response = second_step(token, totp())

    assert (response.status_code, response.json()) == (401, EXPIRED)


def test_a_factor_set_up_again_between_the_steps_makes_the_challenge_dead(carol):
    """A new factor, as a replacement leaves it: the code of the new one does not
    finish a login started with the old one."""
    token = challenge_of(carol)
    mfa.forget(carol.pk)
    another = enrolment.start(carol).secret
    MfaFactor.objects.filter(user=carol).update(confirmed_at=Now())

    response = second_step(token, totp(another))

    assert (response.status_code, response.json()) == (401, EXPIRED)
    assert not Session.objects.filter(user=carol).exists()


def test_a_dead_challenge_spends_no_code_count(carol, monkeypatch):
    counted: list[mfa.Attempt] = []
    given_back: list[mfa.Attempt] = []
    count, give_back = mfa.count_attempt, mfa.not_a_failure

    def counting(user_id: int) -> mfa.Attempt:
        counted.append(count(user_id))
        return counted[-1]

    def giving_back(attempt: mfa.Attempt) -> None:
        given_back.append(attempt)
        give_back(attempt)

    monkeypatch.setattr(mfa, "count_attempt", counting)
    monkeypatch.setattr(mfa, "not_a_failure", giving_back)
    token = challenge_of(carol)
    mfa.forget(carol.pk)

    second_step(token, totp())

    assert counted == given_back


# ---- Recovery codes and proofs ----------------------------------------------------


def test_a_recovery_code_logs_in_once_and_is_recorded(carol):
    code = mfa.new_recovery_codes(carol.pk, timezone.now())[3]

    response = second_step(challenge_of(carol), code.upper())

    assert response.status_code == 200
    assert actions_of(carol) == ["mfa_code_required", "login", "mfa_recovery_code_used"]
    assert second_step(challenge_of(carol), code).json() == WRONG


def test_a_recovery_proof_at_the_first_step_is_spent_by_the_second_once(carol):
    proof = recovery.issue(carol.email, "Ops Carol", "carol").proof
    token = challenge_of(carol, recovery_proof=proof)
    assert RecoveryProof.objects.get(user=carol).used_at is None

    assert second_step(token, totp()).status_code == 200
    assert RecoveryProof.objects.get(user=carol).used_at is not None
    assert actions_of(carol) == ["mfa_code_required", "login", "recovery_login"]


def test_a_proof_spent_between_the_steps_leaves_an_ordinary_login(carol):
    proof = recovery.issue(carol.email, "Ops Carol", "carol").proof
    token = challenge_of(carol, recovery_proof=proof)
    RecoveryProof.objects.filter(user=carol).update(used_at=timezone.now())

    assert second_step(token, totp()).status_code == 200
    assert actions_of(carol) == ["mfa_code_required", "login"]


# ---- A password reset keeps the factor -------------------------------------------


def test_after_a_password_reset_the_next_login_still_asks_for_a_code(carol):
    minted = password_reset._mint(carol.pk, database_clock())
    assert minted is not None
    password_reset.reset_password(minted.token, "a new long passphrase for carol")

    response = log_in(carol, password="a new long passphrase for carol")

    assert response.status_code == 401
    assert response.json()["code"] == "mfa_code_required"
    assert MfaFactor.objects.filter(user=carol, confirmed_at__isnull=False).exists()


@pytest.mark.starts_in_public
def test_the_challenge_is_kept_only_by_its_hash(carol):
    token = challenge_of(carol)

    assert challenge.pending(token) is not None
    assert token not in str(list(caches["default"]._cache))  # type: ignore[attr-defined]


# ---- The challenge's store -------------------------------------------------------

CHALLENGE_STORE_DOWN = {
    "detail": "Logins with a second factor cannot be completed right now; try again "
    "shortly."
}


def challenge_store_down(settings) -> None:
    settings.CACHES = {
        **settings.CACHES,
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
        },
    }


def test_with_the_challenge_store_down_the_right_password_answers_503(carol, settings):
    challenge_store_down(settings)

    response = log_in(carol)

    assert (response.status_code, response.json()) == (503, CHALLENGE_STORE_DOWN)
    assert response["Retry-After"] == "5"
    assert not Session.objects.filter(user=carol).exists()


def test_with_the_challenge_store_down_the_code_step_answers_503(carol, settings):
    token = challenge_of(carol)
    challenge_store_down(settings)

    response = second_step(token, totp())

    assert (response.status_code, response.json()) == (503, CHALLENGE_STORE_DOWN)
    assert not Session.objects.filter(user=carol).exists()
