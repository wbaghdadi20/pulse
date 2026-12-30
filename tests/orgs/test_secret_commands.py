"""reencrypt_secrets and check_secrets across public and every organization."""

import logging
from datetime import timedelta
from io import StringIO

import pytest
from cryptography.fernet import Fernet
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import models
from django.utils import timezone

from core import encryption
from notifications import secrets as destination_secrets
from notifications.models import Destination
from orgs.models import OperatorEvent

KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()
KEY_LOST = Fernet.generate_key().decode()


@pytest.fixture
def keys(settings):
    def use(current: str, previous: str = "") -> None:
        settings.PULSE_SECRETS_KEY = current
        settings.PULSE_SECRETS_KEY_PREVIOUS = previous

    return use


def destination(type: str = "webhook", name: str = "On-call", **fields) -> Destination:
    row = Destination(scope="organization", name=name, type=type, **fields)
    if type == "webhook":
        row.config = {"url": "https://hooks.example.com/…"}
        destination_secrets.seal_credentials(
            row, {"url": f"https://hooks.example.com/{name}", "secret": "whsec_x"}
        )
    elif type == "slack":
        row.config = {"url": "https://hooks.slack.com/services/T0/B0/…"}
        destination_secrets.seal_credentials(
            row, {"url": "https://hooks.slack.com/services/T0/B0/abc"}
        )
    else:
        row.config = {"to": "ops@acme.test"}
    row.save()
    return row


def three_types() -> list[Destination]:
    return [
        destination("webhook", "hook"),
        destination("slack", "chat"),
        destination("email", "mail"),
    ]


def run(command: str, **options) -> tuple[str, CommandError | None]:
    out = StringIO()
    try:
        call_command(command, stdout=out, **options)
    except CommandError as exc:
        return out.getvalue(), exc
    return out.getvalue(), None


def key_ids(org=None) -> list[str]:
    if org is None:
        return list(Destination.objects.order_by("pk").values_list("key_id", flat=True))
    with org:
        return key_ids()


pytestmark = pytest.mark.django_db


# --- reencrypt_secrets --------------------------------------------------------------


def test_every_token_moves_to_the_current_key_in_every_organization(keys, acme, globex):
    keys(KEY_A)
    three_types()
    with globex:
        three_types()
    keys(KEY_B, previous=KEY_A)
    b = encryption.key_id_of(KEY_B)

    output, failed = run("reencrypt_secrets")

    assert failed is None
    assert key_ids() == [b, b, ""]
    assert key_ids(globex) == [b, b, ""]
    assert f"{acme.public_id}: reencrypted 2" in output
    assert f"{globex.public_id}: reencrypted 2" in output
    assert output.endswith("remaining under another key: 0\n")
    keys(KEY_B)
    for row in Destination.objects.exclude(type="email"):
        credentials = destination_secrets.credentials_of(row)
        assert credentials is not None
        assert credentials["url"].startswith("https://")


def test_a_key_change_moves_a_previous_secret_too(keys, acme):
    keys(KEY_A)
    row = destination("webhook", "hook")
    until = timezone.now() + timedelta(hours=24)
    destination_secrets.seal_previous(row, "whsec_replaced", until)
    row.save()
    keys(KEY_B, previous=KEY_A)

    output, error = run("reencrypt_secrets")

    assert error is None
    assert f"{acme.public_id}: reencrypted 2" in output
    assert output.endswith("remaining under another key: 0\n")
    (event,) = OperatorEvent.objects.filter(action="secrets.reencrypted")
    assert event.changes["reencrypted"] == 2
    keys(KEY_B)
    row.refresh_from_db()
    current = encryption.key_id_of(KEY_B)
    assert (row.key_id, row.previous_key_id) == (current, current)
    credentials = destination_secrets.credentials_of(row)
    assert credentials is not None
    assert destination_secrets.signing_secrets(row, credentials, timezone.now()) == [
        "whsec_x",
        "whsec_replaced",
    ]
    _, unopened = run("check_secrets")
    assert unopened is None


def test_a_second_run_reencrypts_nothing(keys, acme):
    keys(KEY_A)
    three_types()
    keys(KEY_B, previous=KEY_A)
    run("reencrypt_secrets")

    output, failed = run("reencrypt_secrets")

    assert failed is None
    assert f"{acme.public_id}: reencrypted 0" in output
    assert not OperatorEvent.objects.filter(action="secrets.reencrypted").count() > 1


def test_a_batch_that_moved_secrets_gets_an_operator_log_entry(keys, acme, globex):
    keys(KEY_A)
    three_types()
    keys(KEY_B, previous=KEY_A)

    run("reencrypt_secrets", operator="carol", ran_by="ops")

    (event,) = OperatorEvent.objects.filter(action="secrets.reencrypted")
    assert (event.actor, event.ran_by, event.organization_id) == (
        "carol",
        "ops",
        acme.pk,
    )
    assert event.changes == {
        "reencrypted": 2,
        "key_id": encryption.key_id_of(KEY_B),
    }


def test_a_run_stopped_after_its_first_batch_has_logged_it_and_the_next_finishes(
    keys, acme, monkeypatch
):
    keys(KEY_A)
    rows = []
    for i in range(600):
        row = Destination(scope="organization", name=f"hook {i}", type="webhook")
        destination_secrets.seal_credentials(row, {"url": f"https://x.example/{i}"})
        rows.append(row)
    Destination.objects.bulk_create(rows)
    keys(KEY_B, previous=KEY_A)
    b = encryption.key_id_of(KEY_B)
    real = encryption.reseal
    calls = 0

    def dies_in_the_second_batch(token: bytes) -> encryption.Sealed:
        nonlocal calls
        calls += 1
        if calls > 500:
            raise KeyboardInterrupt
        return real(token)

    monkeypatch.setattr(encryption, "reseal", dies_in_the_second_batch)
    with pytest.raises(KeyboardInterrupt):
        run("reencrypt_secrets")
    assert key_ids().count(b) == 500
    assert reencrypted_counts() == [500]

    monkeypatch.setattr(encryption, "reseal", real)
    output, failed = run("reencrypt_secrets")

    assert failed is None
    assert f"{acme.public_id}: reencrypted 100" in output
    assert set(key_ids()) == {b}
    assert reencrypted_counts() == [500, 100]


def reencrypted_counts() -> list[int]:
    events = OperatorEvent.objects.filter(action="secrets.reencrypted").order_by("id")
    return [event.changes["reencrypted"] for event in events]


def test_a_row_no_key_opens_is_named_the_others_move_and_the_run_fails(
    keys, acme, caplog
):
    keys(KEY_LOST)
    lost = destination("webhook", "lost")
    keys(KEY_A)
    kept = destination("webhook", "kept")
    keys(KEY_B, previous=KEY_A)
    caplog.set_level(logging.ERROR)

    output, failed = run("reencrypt_secrets")

    assert failed is not None
    assert "1 secrets" in str(failed)
    (record,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert str(acme.public_id) in record.getMessage()
    assert f"notifications.Destination {lost.pk}" in record.getMessage()
    kept.refresh_from_db()
    assert kept.key_id == encryption.key_id_of(KEY_B)
    assert f"{acme.public_id}: reencrypted 1" in output
    assert output.endswith("remaining under another key: 1\n")
    assert lost.credentials_ciphertext is not None
    assert bytes(lost.credentials_ciphertext).decode() not in caplog.text


def test_every_model_with_a_ciphertext_column_declares_it():
    """A model that stores a token is covered by both commands only through
    ENCRYPTED: one without it would never be re-encrypted or checked."""
    undeclared = [
        f"{model._meta.label}.{field.name}"
        for model in apps.get_models()
        for field in model._meta.get_fields()
        if isinstance(field, models.BinaryField)
        and field.name.endswith("_ciphertext")
        and field.name
        not in {c.ciphertext for c in encryption.encrypted_columns(model)}
    ]

    assert undeclared == []
    assert Destination in encryption.encrypted_models().tenant


# --- check_secrets ------------------------------------------------------------------


def test_check_passes_when_every_secret_opens(keys, acme, globex):
    keys(KEY_A)
    three_types()
    with globex:
        destination("slack", "chat")

    output, failed = run("check_secrets")

    assert failed is None
    assert f"{acme.public_id}: ok 2, failing 0" in output
    assert f"{globex.public_id}: ok 1, failing 0" in output
    assert output.endswith("total: ok 3, failing 0\n")


def test_check_fails_naming_the_count_under_a_wrong_key(keys, acme):
    keys(KEY_A)
    row = destination("webhook", "hook")
    keys(KEY_B)

    output, failed = run("check_secrets")

    assert failed is not None
    assert "1 secrets" in str(failed)
    assert f"{acme.public_id}: failing notifications.Destination {row.pk}" in output
    assert output.endswith("total: ok 0, failing 1\n")


def test_check_opens_with_the_previous_key_during_a_change(keys, acme):
    keys(KEY_A)
    destination("webhook", "hook")
    keys(KEY_B, previous=KEY_A)

    assert run("check_secrets")[1] is None
