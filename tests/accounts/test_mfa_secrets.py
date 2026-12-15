"""A second factor's secrets and a login's challenge: sealed at rest, moved by
reencrypt_secrets, and never in a log line, an account event or an error body
(docs/adr/0056)."""

import logging
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts import mfa, tasks
from accounts.models import AccountEvent, MfaFactor, MfaRecoveryCode, User
from core import encryption
from orgs.models import OperatorEvent
from tests.conftest import MFA_SECRET, TenantClient, enrol, token_for, totp

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only carol knows"
KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()


@pytest.fixture
def carol() -> User:
    return User.objects.create_user("carol@example.com", PASSWORD)


def client_with(token: str) -> TenantClient:
    client = TenantClient(REMOTE_ADDR="203.0.113.7")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def test_no_secret_uri_or_code_reaches_a_log_an_event_or_an_error(carol, caplog):
    caplog.set_level(logging.DEBUG)
    client = client_with(token_for(carol, factor="none"))
    started = client.post("/me/mfa").json()
    wrong = client.post(
        "/me/mfa/confirm", {"code": totp(started["secret"], 5)}, format="json"
    )
    codes = client.post(
        "/me/mfa/confirm", {"code": totp(started["secret"])}, format="json"
    ).json()["recovery_codes"]
    proven = client_with(token_for(carol, factor="proven"))
    replaced = proven.post("/me/mfa/recovery-codes").json()["recovery_codes"]
    refused = proven.post(
        "/reauth", {"password": PASSWORD, "code": codes[0]}, format="json"
    )
    reused = proven.post(
        "/reauth", {"password": PASSWORD, "code": codes[0]}, format="json"
    )
    anyone = TenantClient(REMOTE_ADDR="203.0.113.8")
    login = {"email": carol.email, "password": PASSWORD}
    challenge = anyone.post("/login", login, format="json").json()["challenge"]
    second = {"challenge": challenge, "code": "000000"}
    wrong_at_login = anyone.post("/login/mfa", second, format="json")
    second["code"] = replaced[0]
    logged_in = anyone.post("/login/mfa", second, format="json")
    assert logged_in.status_code == 200
    expired = anyone.post("/login/mfa", second, format="json")

    known = [started["secret"], started["otpauth_uri"], *codes, *replaced, challenge]
    known += [code.replace("-", "") for code in [*codes, *replaced]]
    events = repr(list(AccountEvent.objects.filter(user=carol).values()))
    bodies = [wrong.content, refused.content, reused.content]
    bodies += [wrong_at_login.content, expired.content]
    for value in known:
        assert value not in caplog.text
        assert value not in events
        assert all(value.encode() not in body for body in bodies)
    factor = MfaFactor.objects.get(user=carol)
    assert started["secret"].encode() not in bytes(factor.secret_ciphertext)


def test_the_operators_reset_records_no_secret_and_no_recovery_code(
    carol, caplog, monkeypatch, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(tasks.send_mfa_notice, "delay", lambda *a: None)
    factor = enrol(carol)
    codes = mfa.new_recovery_codes(carol.pk, carol.created_at)
    hashes = list(MfaRecoveryCode.objects.values_list("code_hash", flat=True))
    sealed = bytes(factor.secret_ciphertext).decode()
    out = StringIO()

    with django_capture_on_commit_callbacks(execute=True):
        call_command(
            "reset_mfa",
            carol.email,
            "--operator",
            "Ops Dan",
            "--ran-by",
            "dan",
            stdout=out,
        )

    known = [MFA_SECRET, sealed, *codes, *hashes]
    known += [code.replace("-", "") for code in codes]
    recorded = repr(list(OperatorEvent.objects.values_list("changes", flat=True)))
    events = repr(list(AccountEvent.objects.filter(user=carol).values()))
    for value in known:
        assert value not in caplog.text
        assert value not in out.getvalue()
        assert value not in recorded
        assert value not in events


def test_reencrypt_secrets_moves_a_factor_and_its_codes_still_verify(carol, settings):
    settings.PULSE_SECRETS_KEY = KEY_A
    enrol(carol)
    settings.PULSE_SECRETS_KEY, settings.PULSE_SECRETS_KEY_PREVIOUS = KEY_B, KEY_A

    call_command("reencrypt_secrets", stdout=StringIO())

    factor = MfaFactor.objects.get(user=carol)
    assert factor.key_id == encryption.key_id_of(KEY_B)
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""
    token = token_for(carol, factor="enrolled")
    response = client_with(token).post(
        "/reauth", {"password": PASSWORD, "code": totp()}, format="json"
    )
    assert response.status_code == 200


def test_check_secrets_names_a_factor_no_key_opens(carol, settings):
    settings.PULSE_SECRETS_KEY = KEY_A
    factor = enrol(carol)
    settings.PULSE_SECRETS_KEY = KEY_B

    with pytest.raises(CommandError):
        call_command("check_secrets", stdout=StringIO())

    assert MfaFactor.objects.filter(pk=factor.pk).exists()


def test_a_factor_no_key_opens_answers_503_and_never_lets_in(carol, settings, caplog):
    settings.PULSE_SECRETS_KEY = KEY_A
    enrol(carol)
    token = token_for(carol, factor="enrolled")
    settings.PULSE_SECRETS_KEY = KEY_B

    response = client_with(token).post(
        "/reauth", {"password": PASSWORD, "code": totp()}, format="json"
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "The second factor cannot be checked right now."
    }
    (record,) = [r for r in caplog.records if r.getMessage() == "mfa secret unreadable"]
    assert record.user_id == carol.pk
    assert not AccountEvent.objects.filter(user=carol, action="reauth").exists()
