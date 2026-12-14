"""The destinations table: in every organization and the template, never in public,
and the rules the database holds for it (docs/adr/0003)."""

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Now

from core.db import violated_constraint
from notifications.models import Destination
from orgs import services as orgs
from orgs import template
from orgs.template import TEMPLATE_SCHEMA

pytestmark = pytest.mark.django_db

CONSTRAINTS = {
    "uq_destination_org_name",
    "uq_destination_personal_name",
    "ck_destination_personal_membership",
    "ck_destination_type",
    "ck_destination_scope",
    "ck_destination_status",
    "ck_destination_credentials",
    "ck_destination_deleted",
    "ck_destination_name_not_blank",
}


def has_table(schema: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{schema}.destinations"])
        return bool(cursor.fetchone() != (None,))


def constraints_of(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(%s)"
            " UNION SELECT indexname FROM pg_indexes WHERE schemaname = %s"
            " AND tablename = 'destinations'",
            [f"{schema}.destinations", schema],
        )
        return {name for (name,) in cursor.fetchall()}


def webhook(**fields) -> Destination:
    values = {
        "scope": "organization",
        "name": "On-call",
        "type": "webhook",
        "config": {"url": "https://hooks.example.com/…"},
        "credentials_ciphertext": b"sealed",
        "key_id": "0123abcd",
        **fields,
    }
    return Destination.objects.create(**values)


def email(**fields) -> Destination:
    values = {
        "scope": "organization",
        "name": "Ops mail",
        "type": "email",
        "config": {"to": "ops@acme.test"},
        **fields,
    }
    return Destination.objects.create(**values)


def refused(make, **fields) -> str | None:
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        make(**fields)
    return violated_constraint(caught.value)


# --- where the table is -------------------------------------------------------------


@pytest.mark.starts_in_public
def test_every_organization_and_the_template_have_the_table_and_public_not(
    acme, globex
):
    for schema in (acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA):
        assert has_table(schema), schema
        assert CONSTRAINTS <= constraints_of(schema), schema
    assert not has_table("public")


@pytest.mark.starts_in_public
def test_a_new_organization_has_the_table():
    org = orgs.create_organization("Initech", "initech", by="test")

    assert has_table(org.schema_name)
    assert CONSTRAINTS <= constraints_of(org.schema_name)


@pytest.mark.starts_in_public
def test_the_table_undoes_and_applies_again(acme, globex):
    schemas = [acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA]

    for schema in schemas:
        call_command(
            "migrate_schemas", "notifications", "zero", schema_name=schema, verbosity=0
        )

    assert not any(has_table(schema) for schema in schemas)

    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(has_table(schema) for schema in schemas)
    assert template.template_is_current()


# --- what the database refuses ------------------------------------------------------


def test_a_live_organization_destination_name_is_taken_once():
    webhook()

    assert refused(webhook) == "uq_destination_org_name"


def test_a_deleted_destinations_name_is_free_again():
    webhook(deleted_at=Now(), purge_after=Now())

    webhook()


def test_a_name_in_acme_is_free_in_globex(globex):
    webhook()

    with globex:
        webhook()


def test_a_personal_destination_name_is_taken_once_per_membership():
    webhook(scope="personal", membership_id=1)
    webhook(scope="personal", membership_id=2)
    webhook()

    assert (
        refused(webhook, scope="personal", membership_id=1)
        == "uq_destination_personal_name"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"scope": "personal", "membership_id": None},
        {"scope": "organization", "membership_id": 1},
        {"scope": "resource", "membership_id": 1},
    ],
)
def test_only_a_personal_destination_names_a_membership(fields):
    assert refused(webhook, **fields) == "ck_destination_personal_membership"


@pytest.mark.parametrize(
    "fields, constraint",
    [
        ({"type": "sms"}, "ck_destination_type"),
        ({"scope": "team"}, "ck_destination_scope"),
        ({"status": "paused"}, "ck_destination_status"),
        ({"name": ""}, "ck_destination_name_not_blank"),
        ({"deleted_at": Now()}, "ck_destination_deleted"),
        ({"purge_after": Now()}, "ck_destination_deleted"),
    ],
)
def test_a_value_outside_its_set_is_refused(fields, constraint):
    assert refused(webhook, **fields) == constraint


@pytest.mark.parametrize(
    "make, fields",
    [
        (email, {"credentials_ciphertext": b"sealed", "key_id": "0123abcd"}),
        (email, {"key_id": "0123abcd"}),
        (webhook, {"credentials_ciphertext": None, "key_id": ""}),
        (webhook, {"key_id": ""}),
        (webhook, {"type": "slack", "credentials_ciphertext": None}),
    ],
    ids=[
        "email with a token",
        "email with a key id",
        "webhook without a token",
        "a token without its key id",
        "slack without a token",
    ],
)
def test_credentials_go_with_their_type_and_key_id(make, fields):
    assert refused(make, **fields) == "ck_destination_credentials"


def test_a_new_destination_is_active_with_no_reason_and_a_creation_time():
    destination = webhook()
    destination.refresh_from_db()

    assert (destination.status, destination.status_reason) == ("active", "")
    assert destination.created_at is not None
