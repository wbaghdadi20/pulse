"""reencrypt_secrets while a destination's credentials change on another connection.
The rows are committed for the other connection to see them, so there is no test
transaction: the `committed` fixture cleans up."""

import threading
from io import StringIO

from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import connection, transaction

from core import encryption
from notifications import secrets as destination_secrets
from notifications.models import Destination
from orgs.models import OperatorEvent
from tests.conftest import delete_with_events
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us

KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()


def test_reencrypt_never_writes_back_an_old_url(committed, settings):
    settings.PULSE_SECRETS_KEY = KEY_A
    row = Destination(scope="organization", name="hook", type="webhook")
    destination_secrets.seal_credentials(row, {"url": "https://old.example/x"})
    row.save()
    settings.PULSE_SECRETS_KEY = KEY_B
    settings.PULSE_SECRETS_KEY_PREVIOUS = KEY_A
    failures: list[BaseException] = []

    def reencrypt() -> None:
        try:
            call_command("reencrypt_secrets", "--ran-by", "test", stdout=StringIO())
        except BaseException as exc:
            failures.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=reencrypt)
    try:
        with transaction.atomic():
            locked = Destination.objects.select_for_update(no_key=True).get(pk=row.pk)
            thread.start()
            wait_until_someone_waits_for_us()
            settings.PULSE_SECRETS_KEY = KEY_A  # sealed as an older process would
            destination_secrets.seal_credentials(
                locked, {"url": "https://new.example/y"}
            )
            settings.PULSE_SECRETS_KEY = KEY_B
            locked.save(update_fields=["credentials_ciphertext", "key_id"])
        thread.join(timeout=10)

        assert not thread.is_alive()
        assert failures == []
        row.refresh_from_db()
        assert row.key_id == encryption.key_id_of(KEY_B)
        assert destination_secrets.credentials_of(row) == {
            "url": "https://new.example/y"
        }
    finally:
        delete_with_events(OperatorEvent.objects.filter(action="secrets.reencrypted"))
