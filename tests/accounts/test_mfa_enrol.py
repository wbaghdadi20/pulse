"""Setting up, removing and renewing a second factor: POST /me/mfa, POST
/me/mfa/confirm, DELETE /me/mfa and POST /me/mfa/recovery-codes."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pyotp  # noqa: TID251
import pytest
from django.utils import timezone

from accounts import mfa, services
from accounts.models import AccountEvent, MfaFactor, MfaRecoveryCode, Session, User
from orgs.models import Membership
from orgs.policy import SecondFactor
from tests.conftest import (
    TenantClient,
    enrol,
    mark_deleted,
    membership_of,
    organization,
    session_id_of,
    token_for,
    totp,
)

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only carol knows"


@pytest.fixture
def carol() -> User:
    """A member of acme, in no team: may set up a factor and remove it."""
    carol = User.objects.create_user("carol@example.com", PASSWORD)
    membership_of(carol, organization("acme"), Membership.Role.MEMBER)
    return carol


def client_with(token: str) -> TenantClient:
    client = TenantClient(REMOTE_ADDR="203.0.113.7")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def started(client: TenantClient) -> str:
    response = client.post("/me/mfa")
    assert response.status_code == 201, response.content
    return str(response.json()["secret"])


def events_of(user: User) -> list[str]:
    return list(
        AccountEvent.objects.filter(user=user)
        .order_by("pk")
        .values_list("action", flat=True)
    )


def factor_state(token: str) -> SecondFactor:
    session = mfa.with_second_factor(
        Session.objects.filter(pk=session_id_of(token))
    ).get()
    return mfa.state_of(session)


# ---- Starting -----------------------------------------------------------------------


def test_starting_answers_the_secret_and_its_uri_once_and_never_to_a_cache(carol):
    response = client_with(token_for(carol, factor="none")).post("/me/mfa")

    assert response.status_code == 201
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {"secret", "otpauth_uri"}
    uri = urlsplit(body["otpauth_uri"])
    assert (uri.scheme, uri.netloc) == ("otpauth", "totp")
    assert parse_qs(uri.query) == {"secret": [body["secret"]], "issuer": ["Pulse"]}
    assert "carol%40example.com" in uri.path
    pending = MfaFactor.objects.get(user=carol)
    assert pending.confirmed_at is None
    assert body["secret"].encode() not in bytes(pending.secret_ciphertext)
    assert events_of(carol) == ["login"]


def test_starting_again_replaces_the_waiting_secret(carol):
    client = client_with(token_for(carol, factor="none"))
    first = started(client)

    second = started(client)

    assert first != second
    assert MfaFactor.objects.filter(user=carol).count() == 1
    refused = client.post("/me/mfa/confirm", {"code": totp(first)}, format="json")
    assert refused.status_code == 400


def test_an_account_with_a_confirmed_factor_cannot_start_another(carol):
    response = client_with(token_for(carol, factor="proven")).post("/me/mfa")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "A second factor is already set up for this account.",
        "code": "mfa_already_enrolled",
    }


def test_starting_needs_a_recent_password(carol):
    issued = services.start_session(carol)
    refreshed = services.refresh(issued.refresh_token)

    response = client_with(refreshed.access_token).post("/me/mfa")

    assert response.status_code == 403
    assert response.json()["code"] == "reauth_required"
    assert not MfaFactor.objects.filter(user=carol).exists()


# ---- Confirming ---------------------------------------------------------------------


def test_a_wrong_code_confirms_nothing_and_is_recorded(carol):
    client = client_with(token_for(carol, factor="none"))
    secret = started(client)
    wrong = pyotp.TOTP(pyotp.random_base32()).now()

    response = client.post("/me/mfa/confirm", {"code": wrong}, format="json")

    assert response.status_code == 400
    assert response.json() == {
        "code": ["Wrong code: enter the one your app shows now."]
    }
    assert MfaFactor.objects.get(user=carol).confirmed_at is None
    assert events_of(carol)[-1] == "mfa_code_failed"
    assert secret not in response.content.decode()


def test_the_right_code_confirms_answers_ten_codes_and_proves_this_session(carol):
    token = token_for(carol, factor="none")
    client = client_with(token)
    secret = started(client)

    response = client.post("/me/mfa/confirm", {"code": totp(secret)}, format="json")

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    codes = response.json()["recovery_codes"]
    assert len(set(codes)) == 10
    assert MfaRecoveryCode.objects.filter(user=carol).count() == 10
    assert MfaFactor.objects.get(user=carol).confirmed_at is not None
    assert events_of(carol)[-1] == "mfa_enrolled"
    assert factor_state(token) is SecondFactor.PROVEN


def test_a_code_with_spaces_confirms_and_anything_but_six_digits_is_refused(
    carol, settings
):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 60
    client = client_with(token_for(carol, factor="none"))
    secret = started(client)
    code = totp(secret)

    for refused in ["", "12345", "1234567", "abcdef", "k7m2p-x9qrt"]:
        response = client.post("/me/mfa/confirm", {"code": refused}, format="json")
        assert response.status_code == 400, refused
    spaced = f"{code[:3]} {code[3:]}"
    response = client.post("/me/mfa/confirm", {"code": spaced}, format="json")
    assert response.status_code == 200


def test_confirming_without_a_waiting_secret_is_404(carol):
    response = client_with(token_for(carol, factor="none")).post(
        "/me/mfa/confirm", {"code": "123456"}, format="json"
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Not found."}


def test_the_confirming_token_acts_proven_but_needs_a_code_for_sensitive_actions(
    carol,
):
    token = token_for(carol, factor="none")
    client = client_with(token)
    secret = started(client)
    client.post("/me/mfa/confirm", {"code": totp(secret)}, format="json")

    response = client.post("/me/mfa/recovery-codes")

    assert factor_state(token) is SecondFactor.PROVEN
    assert response.status_code == 403
    assert response.json()["code"] == "reauth_required"


def test_a_waiting_factor_is_no_second_factor(carol):
    token = token_for(carol, factor="none")
    started(client_with(token))

    assert factor_state(token) is SecondFactor.NOT_ENROLLED
    assert not mfa.is_enrolled(carol.pk)
    reauth = client_with(token).post("/reauth", {"password": PASSWORD}, format="json")
    assert reauth.status_code == 200


# ---- Removing -----------------------------------------------------------------------


def test_removing_without_a_factor_is_404(carol):
    response = client_with(token_for(carol, factor="none")).delete("/me/mfa")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not found."}


def test_an_owner_cannot_remove_their_factor(user):
    response = client_with(token_for(user, factor="proven")).delete("/me/mfa")

    assert response.status_code == 409
    assert response.json()["code"] == "mfa_required_for_role"
    assert MfaFactor.objects.filter(user=user).exists()


def test_an_admin_of_another_organization_cannot_remove_their_factor(carol, globex):
    membership_of(carol, globex, Membership.Role.ADMIN)

    response = client_with(token_for(carol, factor="proven")).delete("/me/mfa")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Your role in an organization needs a second factor: it cannot be "
        "removed while you hold it.",
        "code": "mfa_required_for_role",
    }


def test_an_admin_of_a_deleted_organization_cannot_remove_their_factor(carol, globex):
    """Its memberships come back with its restore (docs/adr/0061), and the role
    with them."""
    membership_of(carol, globex, Membership.Role.ADMIN)
    mark_deleted(globex)

    response = client_with(token_for(carol, factor="proven")).delete("/me/mfa")

    assert response.status_code == 409
    assert response.json()["code"] == "mfa_required_for_role"
    assert MfaFactor.objects.filter(user=carol).exists()


def test_a_member_removes_theirs_and_their_other_sessions_end(carol):
    enrol(carol)
    MfaRecoveryCode.objects.create(
        user=carol, code_hash="0" * 64, created_at=timezone.now()
    )
    other = token_for(carol, factor="proven")
    token = token_for(carol, factor="proven")

    response = client_with(token).delete("/me/mfa")

    assert response.status_code == 204
    assert not MfaFactor.objects.filter(user=carol).exists()
    assert not MfaRecoveryCode.objects.filter(user=carol).exists()
    assert Session.objects.get(pk=session_id_of(other)).revoked_at is not None
    this = Session.objects.get(pk=session_id_of(token))
    assert (this.revoked_at, this.mfa_at) == (None, None)
    assert factor_state(token) is SecondFactor.NOT_ENROLLED
    assert events_of(carol)[-1] == "mfa_removed"
    assert client_with(other).get("/me/sessions").status_code == 401


def test_removing_needs_a_recent_code_as_well_as_a_password(carol):
    response = client_with(token_for(carol, factor="enrolled")).delete("/me/mfa")

    assert response.status_code == 403
    assert response.json()["code"] == "reauth_required"
    assert MfaFactor.objects.filter(user=carol).exists()


def test_a_promotion_racing_a_removal_leaves_an_admin_with_no_factor(carol):
    """What the removal reads is the roles that held before the promotion
    committed: the admin is left with no factor, and so not enrolled."""
    token = token_for(carol, factor="proven")
    membership = Membership.objects.get(user=carol)
    client_with(token).delete("/me/mfa")

    Membership.objects.filter(pk=membership.pk).update(role=Membership.Role.ADMIN)

    assert factor_state(token) is SecondFactor.NOT_ENROLLED


# ---- Recovery codes -----------------------------------------------------------------


def test_new_recovery_codes_end_every_old_one(carol):
    token = token_for(carol, factor="none")
    client = client_with(token)
    secret = started(client)
    old = client.post("/me/mfa/confirm", {"code": totp(secret)}, format="json")
    fresh_token = token_for(carol, factor="proven")

    response = client_with(fresh_token).post("/me/mfa/recovery-codes")

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    new = response.json()["recovery_codes"]
    assert len(set(new)) == 10
    assert not set(new) & set(old.json()["recovery_codes"])
    assert events_of(carol)[-1] == "mfa_recovery_codes_replaced"
    first_old = mfa.normalized(old.json()["recovery_codes"][0])
    assert mfa.spend(carol.pk, first_old) is None
    assert mfa.spend(carol.pk, mfa.normalized(new[0])) is mfa.Used.RECOVERY_CODE


def test_new_recovery_codes_without_a_factor_is_404(carol):
    response = client_with(token_for(carol, factor="none")).post(
        "/me/mfa/recovery-codes"
    )

    assert response.status_code == 404


# ---- Proven -------------------------------------------------------------------------


def test_a_factor_confirmed_after_the_sessions_proof_leaves_it_unproven(carol):
    token = token_for(carol, factor="proven")
    proved_at = Session.objects.get(pk=session_id_of(token)).mfa_at
    assert proved_at is not None
    assert factor_state(token) is SecondFactor.PROVEN

    MfaFactor.objects.filter(user=carol).update(
        confirmed_at=proved_at + timedelta(seconds=1)
    )

    assert factor_state(token) is SecondFactor.NOT_PROVEN


@pytest.mark.parametrize(
    ("confirmed", "proved", "expected"),
    [
        (None, None, SecondFactor.NOT_ENROLLED),
        (None, 0, SecondFactor.NOT_ENROLLED),
        (0, None, SecondFactor.NOT_PROVEN),
        (0, -1, SecondFactor.NOT_PROVEN),
        (0, 0, SecondFactor.PROVEN),
        (0, 1, SecondFactor.PROVEN),
    ],
)
def test_where_a_session_stands(confirmed, proved, expected):
    at = timezone.now()

    def moment(offset):
        return None if offset is None else at + timedelta(seconds=offset)

    assert mfa.state(moment(confirmed), moment(proved)) is expected
