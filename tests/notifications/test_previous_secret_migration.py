"""notifications 0010 on two organizations and the template: the previous release's
insert works on the new columns, a rotated destination does not stop the migration
from undoing, and it applies again."""

from datetime import timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from notifications.models import Destination
from notifications.secrets import seal_previous
from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import create_destination

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("notifications", "0009_no_url_fingerprint")
NEW = {"previous_secret_ciphertext", "previous_key_id", "previous_secret_valid_until"}


def columns(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'destinations'",
            [schema],
        )
        return {name for (name,) in cursor.fetchall()}


def previous_releases_destinations() -> Any:
    then = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    return then.get_model("notifications", "Destination").objects


def test_the_previous_releases_insert_and_purge_work_on_the_new_columns(acme):
    with acme:
        previous_releases_destinations().create(
            scope="organization", name="mail", type="email", config={"to": "a@b.test"}
        )
        rotated = create_destination(deleted=True)
        seal_previous(rotated, "whsec_old", timezone.now() + timedelta(hours=24))
        rotated.save()
        previous_releases_destinations().filter(pk=rotated.pk).update(
            credentials_ciphertext=None,
            key_id="",
            secret_created_at=None,
            config={},
            purged_at=timezone.now(),
        )

        mail = Destination.objects.get(name="mail")
        assert mail.previous_secret_ciphertext is None
        assert (mail.previous_key_id, mail.previous_secret_valid_until) == ("", None)
        rotated.refresh_from_db()
        assert rotated.purged_at is not None


def test_it_undoes_with_a_rotated_destination_and_applies_again(acme, globex):
    every = [TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name]
    assert all(columns(schema) >= NEW for schema in every)
    with acme:
        rotated = create_destination()
        seal_previous(rotated, "whsec_old", timezone.now() + timedelta(hours=24))
        rotated.save()

    for schema in every:
        call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)
        assert not NEW & columns(schema)
    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(columns(schema) >= NEW for schema in every)
    with acme:
        assert Destination.objects.get().previous_secret_ciphertext is None
