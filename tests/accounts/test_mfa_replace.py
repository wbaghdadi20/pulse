"""Replacing your own second factor (docs/adr/0056-mfa.md, Q1): with the password and
the current factor or a recovery code. The old factor works until the new one is
confirmed; then it is gone with its recovery codes, and the account's other sessions
prove the new one before acting as an owner or admin or making a sensitive change."""

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from accounts import mfa, tasks
from accounts.models import AccountEvent, MfaFactor, MfaRecoveryCode, User
from orgs.models import Membership
from tests.conftest import (
    MONITOR_PAYLOAD,
    TenantClient,
    enrol,
    membership_of,
    token_for,
    totp,
)

pytestmark = pytest.mark.django_db

EMAIL = "carol@acme.example"
PASSWORD = "a long passphrase only carol knows"
LOGIN = {"email": EMAIL, "password": PASSWORD}


@pytest.fixture
def carol() -> User:
    user = User.objects.create_user(EMAIL, PASSWORD)
    enrol(user)
    membership_of(user, role=Membership.Role.ADMIN)
    return user


@pytest.fixture
def queued(monkeypatch) -> list[tuple[Any, ...]]:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *a: sent.append(a))
    return sent


def client_with(token: str, slug: str | None = None) -> TenantClient:
    client = TenantClient(slug) if slug else TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def replaced(token: str) -> list[str]:
    """The new factor started and confirmed from this session: its recovery codes."""
    client = client_with(token)
    secret = client.post("/me/mfa").json()["secret"]
    confirmed = client.post("/me/mfa/confirm", {"code": totp(secret)}, format="json")
    assert confirmed.status_code == 200, confirmed.content
    codes: list[str] = confirmed.json()["recovery_codes"]
    return codes


def acts_as_admin(token: str) -> Any:
    return client_with(token, "acme").post("/monitors/", MONITOR_PAYLOAD, format="json")


def test_a_proven_session_starts_a_new_factor_and_the_old_one_stays(carol):
    old = MfaFactor.objects.get(user=carol)

    response = client_with(token_for(carol)).post("/me/mfa")

    assert response.status_code == 201
    assert "no-store" in response["Cache-Control"]
    assert set(response.json()) == {"secret", "otpauth_uri"}
    assert mfa.confirmed_factor(carol.pk).get() == old
    assert mfa.pending_factor(carol.pk).count() == 1


def test_until_the_new_one_is_confirmed_the_old_one_logs_in(carol, queued):
    assert client_with(token_for(carol)).post("/me/mfa").status_code == 201
    anyone = TenantClient()
    challenge = anyone.post("/login", LOGIN, format="json").json()["challenge"]

    logged_in = anyone.post(
        "/login/mfa", {"challenge": challenge, "code": totp()}, format="json"
    )

    assert logged_in.status_code == 200


def test_confirming_it_replaces_the_old_factor_and_its_codes(
    carol, queued, django_capture_on_commit_callbacks
):
    old_codes = mfa.new_recovery_codes(carol.pk, timezone.now())
    token = token_for(carol)

    with django_capture_on_commit_callbacks(execute=True):
        codes = replaced(token)

    assert len(codes) == 10
    (factor,) = MfaFactor.objects.filter(user=carol)
    assert factor.confirmed_at is not None
    assert MfaRecoveryCode.objects.filter(user=carol).count() == 10
    unproven = client_with(token_for(carol, factor="enrolled"))
    for code in (totp(), old_codes[0]):
        refused = unproven.post(
            "/reauth", {"password": PASSWORD, "code": code}, format="json"
        )
        assert refused.status_code == 403, code
        assert refused.json()["code"] == "invalid_mfa_code"
    assert acts_as_admin(token).status_code == 201, "this session proved the new one"


def test_it_is_recorded_and_mailed_as_a_replacement(
    carol, queued, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        replaced(token_for(carol))

    done = AccountEvent.objects.get(user=carol, action=AccountEvent.Action.MFA_REPLACED)
    assert not AccountEvent.objects.filter(
        user=carol, action=AccountEvent.Action.MFA_ENROLLED
    ).exists()
    assert queued == [(done.pk,)]


def test_the_accounts_other_sessions_prove_the_new_factor_before_acting(carol, queued):
    other = token_for(carol)
    assert acts_as_admin(other).status_code == 201

    replaced(token_for(carol))

    refused = acts_as_admin(other)
    assert refused.status_code == 403
    assert refused.json()["code"] == "mfa_required"


def test_a_code_of_the_old_factor_opens_no_sensitive_change_after_it(carol, queued):
    other = client_with(token_for(carol))
    assert other.post("/me/mfa/recovery-codes").status_code == 200

    replaced(token_for(carol))

    for path in ("/me/mfa/recovery-codes", "/me/mfa", "/logout/all"):
        refused = other.post(path)
        assert refused.status_code == 403, path
        assert refused.json()["code"] == "reauth_required", path


def test_confirming_a_replacement_needs_a_recent_code(carol, queued):
    secret = client_with(token_for(carol)).post("/me/mfa").json()["secret"]
    stale = token_for(carol, now=timezone.now() - timedelta(minutes=6))

    for token in (token_for(carol, factor="enrolled"), stale):
        refused = client_with(token).post(
            "/me/mfa/confirm", {"code": totp(secret)}, format="json"
        )
        assert refused.status_code == 403
        assert refused.json()["code"] == "reauth_required"
    assert mfa.pending_factor(carol.pk).exists()
    assert not AccountEvent.objects.filter(
        user=carol, action=AccountEvent.Action.MFA_CODE_FAILED
    ).exists()
    assert queued == []


def test_a_login_waiting_for_the_old_factors_code_ends_with_it(carol, queued):
    anyone = TenantClient()
    challenge = anyone.post("/login", LOGIN, format="json").json()["challenge"]

    replaced(token_for(carol))
    finished = anyone.post(
        "/login/mfa", {"challenge": challenge, "code": totp()}, format="json"
    )

    assert finished.status_code == 401
    assert finished.json()["code"] == "mfa_challenge_expired"


def test_with_a_recovery_code_in_place_of_the_phone_each_step_is_mailed(
    carol, queued, django_capture_on_commit_callbacks
):
    code = mfa.new_recovery_codes(carol.pk, timezone.now())[0]
    with django_capture_on_commit_callbacks(execute=True):
        reauthed = client_with(token_for(carol, factor="enrolled")).post(
            "/reauth", {"password": PASSWORD, "code": code}, format="json"
        )
        replaced(reauthed.json()["access_token"])

    used, done = (
        AccountEvent.objects.get(user=carol, action=action)
        for action in (
            AccountEvent.Action.MFA_RECOVERY_CODE_USED,
            AccountEvent.Action.MFA_REPLACED,
        )
    )
    assert queued == [(used.pk,), (done.pk,)]


def test_starting_needs_a_code_of_the_current_factor(carol):
    response = client_with(token_for(carol, factor="enrolled")).post("/me/mfa")

    assert response.status_code == 403
    assert response.json()["code"] == "reauth_required"
    assert not mfa.pending_factor(carol.pk).exists()


def test_a_wrong_code_for_the_new_factor_leaves_the_old_one(carol, queued):
    old = MfaFactor.objects.get(user=carol)
    client = client_with(token_for(carol))
    secret = client.post("/me/mfa").json()["secret"]

    refused = client.post("/me/mfa/confirm", {"code": totp(secret, 5)}, format="json")

    assert refused.status_code == 400
    assert mfa.confirmed_factor(carol.pk).get() == old
    assert not AccountEvent.objects.filter(
        user=carol, action=AccountEvent.Action.MFA_REPLACED
    ).exists()
    assert queued == []
