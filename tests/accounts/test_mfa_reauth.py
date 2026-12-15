"""POST /reauth for an account with a second factor: the password and a code, which
proves the session; and what counts as a recent code (docs/adr/0056)."""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from django.utils import timezone

from accounts import mfa, services, tokens
from accounts.authentication import Access
from accounts.models import AccountEvent, MfaRecoveryCode, Session, User
from orgs.policy import SecondFactor
from tests.conftest import (
    TenantClient,
    enrol,
    session_id_of,
    token_for,
    totp,
)

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only carol knows"


@pytest.fixture
def carol() -> User:
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    enrol(carol)
    return carol


def client_with(token: str) -> TenantClient:
    client = TenantClient(REMOTE_ADDR="203.0.113.7")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def reauth(token: str, **body: str):
    return client_with(token).post(
        "/reauth", {"password": PASSWORD, **body}, format="json"
    )


def last_event(user: User) -> str:
    return str(AccountEvent.objects.filter(user=user).latest("pk").action)


def recovery_code(user: User) -> str:
    return mfa.new_recovery_codes(user.pk, timezone.now())[0]


def test_an_account_with_a_factor_must_send_a_code(carol):
    response = reauth(token_for(carol, factor="enrolled"))

    assert response.status_code == 400
    assert response.json() == {
        "code": ["Required for an account with a second factor."]
    }


def test_a_wrong_password_is_refused_first_whatever_the_code(carol):
    token = token_for(carol, factor="enrolled")

    response = reauth(token, password="not it", code="000000")

    assert response.status_code == 403
    assert response.json()["code"] == "invalid_password"
    assert last_event(carol) == "reauth_failed"


def test_a_wrong_code_is_refused_counted_and_recorded(carol):
    token = token_for(carol, factor="enrolled")

    response = reauth(token, code=totp(steps=5))

    assert response.status_code == 403
    assert response.json() == {"detail": "Wrong code.", "code": "invalid_mfa_code"}
    assert last_event(carol) == "mfa_code_failed"
    assert Session.objects.get(pk=session_id_of(token)).mfa_at is None


def test_the_right_code_proves_the_session_and_counts_as_recent(carol, settings):
    token = token_for(carol, factor="enrolled")

    response = reauth(token, code=totp())

    assert response.status_code == 200
    new = response.json()["access_token"]
    claims = jwt.decode(new, settings.PULSE_JWT_SECRET, algorithms=["HS256"])
    assert claims["mfa_time"] == claims["reauth_time"]
    assert Session.objects.get(pk=session_id_of(token)).mfa_at is not None
    assert last_event(carol) == "reauth"
    assert client_with(new).post("/me/mfa/recovery-codes").status_code == 200


def test_a_code_used_once_is_refused_the_second_time(carol):
    code = totp()
    assert reauth(token_for(carol, factor="enrolled"), code=code).status_code == 200

    replayed = reauth(token_for(carol, factor="enrolled"), code=code)

    assert replayed.status_code == 403
    assert replayed.json()["code"] == "invalid_mfa_code"


def test_a_recovery_code_works_once_whatever_its_case_and_dashes(carol):
    code = recovery_code(carol)
    typed = code.upper().replace("-", " ")

    first = reauth(token_for(carol, factor="enrolled"), code=typed)
    second = reauth(token_for(carol, factor="enrolled"), code=code)

    assert first.status_code == 200
    events = AccountEvent.objects.filter(user=carol).values_list("action", flat=True)
    assert "mfa_recovery_code_used" in events
    assert second.status_code == 403
    assert MfaRecoveryCode.objects.filter(used_at__isnull=False).count() == 1


def test_an_account_without_a_factor_reauths_as_before_and_its_code_is_ignored():
    bob = User.objects.create_user("bob@example.com", PASSWORD)

    response = reauth(token_for(bob, factor="none"), code="123456")

    assert response.status_code == 200
    claims = tokens.verify(response.json()["access_token"])
    assert claims.mfa_time is None
    assert Session.objects.get(user=bob).mfa_at is None


def test_a_session_from_before_enrolment_is_proven_by_reauth_with_a_code():
    bob = User.objects.create_user("bob@example.com", PASSWORD)
    token = token_for(bob, factor="none")
    enrol(bob)

    response = reauth(token, code=totp())

    assert response.status_code == 200
    assert Session.objects.get(user=bob).mfa_at is not None


# ---- What counts as recent ---------------------------------------------------------

AT_LOGIN = datetime.fromtimestamp(1_800_000_000, tz=UTC)
LOGIN = tokens.Claims(7, uuid.uuid4(), 1_800_000_000, "password")


def with_factor(claims: tokens.Claims, factor: SecondFactor) -> Access:
    return Access(claims, None, factor)


CODED = tokens.Claims(
    7, LOGIN.session_id, LOGIN.auth_time, "password", None, 1_800_000_000
)


def test_with_a_factor_a_recent_password_needs_a_code_typed_for_the_token():
    proven = SecondFactor.PROVEN

    assert not services.password_is_recent(with_factor(LOGIN, proven), AT_LOGIN)
    assert services.password_is_recent(with_factor(CODED, proven), AT_LOGIN)


def test_a_code_typed_before_the_factor_was_replaced_counts_for_nothing():
    replaced = with_factor(CODED, SecondFactor.NOT_PROVEN)

    assert not services.password_is_recent(replaced, AT_LOGIN)


def test_a_code_counts_for_five_minutes_like_the_password():
    coded = tokens.Claims(
        7, LOGIN.session_id, LOGIN.auth_time, "password", 1_800_000_200, 1_800_000_000
    )
    proven = with_factor(coded, SecondFactor.PROVEN)

    assert services.password_is_recent(proven, AT_LOGIN + timedelta(seconds=300))
    assert not services.password_is_recent(proven, AT_LOGIN + timedelta(seconds=301))


def test_a_refreshed_token_carries_no_code_and_its_session_stays_as_it_was(carol):
    issued = services.start_session(carol, proven=True)
    refreshed = services.refresh(issued.refresh_token)

    claims = tokens.verify(refreshed.access_token)

    assert claims.mfa_time is None
    assert tokens.verify(issued.access_token).mfa_time is not None
    assert Session.objects.get(pk=claims.session_id).mfa_at is not None


@pytest.mark.parametrize(
    "mfa_time",
    ["1800000000", 1_799_999_999, 1_800_000_061, 1.8e9, True],
    ids=["string", "before the login", "after it was issued", "float", "bool"],
)
def test_a_malformed_mfa_time_makes_the_token_invalid(mfa_time, settings):
    payload = {
        "sub": "7",
        "sid": str(uuid.uuid4()),
        "auth_time": 1_800_000_000,
        "via": "password",
        "iat": 1_800_000_060,
        "exp": 4_000_000_000,
        "mfa_time": mfa_time,
    }
    token = jwt.encode(payload, settings.PULSE_JWT_SECRET, algorithm="HS256")

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token)


def test_a_refresh_token_with_an_mfa_time_is_invalid(settings):
    payload = {
        "sub": "7",
        "sid": str(uuid.uuid4()),
        "auth_time": 1_800_000_000,
        "via": "refresh",
        "iat": 1_800_000_060,
        "exp": 4_000_000_000,
        "mfa_time": 1_800_000_000,
    }
    token = jwt.encode(payload, settings.PULSE_JWT_SECRET, algorithm="HS256")

    with pytest.raises(tokens.InvalidToken):
        tokens.verify(token)
