"""The notifications, deliveries and delivery_attempts tables: in every organization
and the template, and the rules the database holds for them (docs/adr/0003)."""

import uuid
from datetime import UTC, datetime

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction

from core.db import violated_constraint
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Notification,
    Reason,
)
from orgs import services as orgs
from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import create_destination

pytestmark = pytest.mark.django_db

TABLES = ("notifications", "deliveries", "delivery_attempts")
NAMES = {
    "uq_notification_public_id",
    "uq_notification_dedup_key",
    "ck_notification_sequence_positive",
    "ix_notification_group_key",
    "ix_notification_ordering_key",
    "uq_delivery_public_id",
    "uq_delivery_notification_destination",
    "ck_delivery_status",
    "ck_delivery_lease",
    "ck_delivery_sent",
    "ck_delivery_reason",
    "ix_delivery_due",
    "ix_delivery_age",
    "ix_delivery_destination_order",
    "ix_delivery_destination_recent",
    "ix_delivery_sending",
    "uq_attempt_delivery_number",
    "ck_attempt_outcome",
    "ck_attempt_finished",
    "ix_attempt_started_at",
}
AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def has_tables(schema: str) -> bool:
    with connection.cursor() as cursor:
        found = []
        for table in TABLES:
            cursor.execute("SELECT to_regclass(%s)", [f"{schema}.{table}"])
            found.append(cursor.fetchone() != (None,))
    return all(found)


def names_in(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT conname FROM pg_constraint c JOIN pg_namespace n"
            " ON n.oid = c.connamespace WHERE n.nspname = %s"
            " UNION SELECT indexname FROM pg_indexes WHERE schemaname = %s",
            [schema, schema],
        )
        return {name for (name,) in cursor.fetchall()}


@pytest.mark.starts_in_public
def test_every_organization_and_the_template_have_the_tables_and_public_not(
    acme, globex
):
    for schema in (acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA):
        assert has_tables(schema), schema
        assert NAMES <= names_in(schema), schema
    assert not has_tables("public")


@pytest.mark.starts_in_public
def test_a_new_organization_has_the_tables_and_their_names():
    org = orgs.create_organization("Initech", "initech", by="test")

    assert has_tables(org.schema_name)
    assert NAMES <= names_in(org.schema_name)


@pytest.mark.starts_in_public
def test_the_tables_undo_and_apply_again(acme, globex):
    schemas = [acme.schema_name, globex.schema_name, TEMPLATE_SCHEMA]

    for schema in schemas:
        call_command(
            "migrate_schemas", "notifications", "0001", schema_name=schema, verbosity=0
        )
    assert not any(has_tables(schema) for schema in schemas)

    call_command("migrate_all", "--no-input", verbosity=0)

    assert all(has_tables(schema) for schema in schemas)


# --- what the database refuses ----------------------------------------------------------


def notification(**fields) -> Notification:
    values = {
        "kind": "report.ready",
        "payload": {},
        "dedup_key": "report:1",
        "ordering_key": "notification:1",
        "sequence": 1,
        "closes": True,
        "occurred_at": AT,
    } | fields
    return Notification.objects.create(**values)


@pytest.fixture
def made():
    return notification(), create_destination()


def delivery(made, **fields) -> Delivery:
    note, destination = made
    values = {
        "notification": note,
        "destination": destination,
        "ordering_key": note.ordering_key,
        "sequence": 1,
        "next_attempt_at": AT,
        "age_from": AT,
    } | fields
    return Delivery.objects.create(**values)


def refused(make) -> str | None:
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        make()
    return violated_constraint(caught.value)


def test_a_dedup_key_and_a_public_id_are_taken_once(made):
    note, _ = made

    assert refused(lambda: notification()) == "uq_notification_dedup_key"
    assert (
        refused(lambda: notification(dedup_key="x", public_id=note.public_id))
        == "uq_notification_public_id"
    )
    assert refused(lambda: notification(dedup_key="y", sequence=0)) == (
        "ck_notification_sequence_positive"
    )


def test_one_delivery_per_notification_and_destination(made):
    first = delivery(made)

    assert refused(lambda: delivery(made)) == "uq_delivery_notification_destination"
    other = (notification(dedup_key="report:2"), made[1])
    assert (
        refused(lambda: delivery(other, public_id=first.public_id))
        == "uq_delivery_public_id"
    )


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"status": "lost"}, "ck_delivery_status"),
        ({"lease_token": uuid.uuid4()}, "ck_delivery_lease"),
        ({"lease_expires_at": AT}, "ck_delivery_lease"),
        ({"status": DeliveryStatus.SENDING}, "ck_delivery_lease"),
        ({"status": DeliveryStatus.SENT}, "ck_delivery_sent"),
        ({"sent_at": AT}, "ck_delivery_sent"),
        ({"status": DeliveryStatus.FAILED}, "ck_delivery_reason"),
        ({"status": DeliveryStatus.EXPIRED}, "ck_delivery_reason"),
        ({"status": DeliveryStatus.SKIPPED}, "ck_delivery_reason"),
    ],
)
def test_a_delivery_breaking_a_rule_is_refused_naming_it(made, fields, constraint):
    assert refused(lambda: delivery(made, **fields)) == constraint


def test_the_states_the_rules_allow(made):
    delivery(
        made,
        status=DeliveryStatus.SENDING,
        lease_token=uuid.uuid4(),
        lease_expires_at=AT,
    )
    other = (notification(dedup_key="report:2"), made[1])
    delivery(other, status=DeliveryStatus.SKIPPED, reason=Reason.DESTINATION_DELETED)


def test_an_attempt_is_numbered_once_and_finished_with_its_outcome(made):
    sent = delivery(made)
    DeliveryAttempt.objects.create(delivery=sent, number=1, started_at=AT)

    assert (
        refused(
            lambda: DeliveryAttempt.objects.create(
                delivery=sent, number=1, started_at=AT
            )
        )
        == "uq_attempt_delivery_number"
    )
    assert (
        refused(
            lambda: DeliveryAttempt.objects.create(
                delivery=sent, number=2, started_at=AT, outcome="maybe", finished_at=AT
            )
        )
        == "ck_attempt_outcome"
    )
    assert (
        refused(
            lambda: DeliveryAttempt.objects.create(
                delivery=sent, number=3, started_at=AT, finished_at=AT
            )
        )
        == "ck_attempt_finished"
    )


def test_a_destination_with_deliveries_is_never_deleted_with_them(made):
    from django.db.models import ProtectedError

    delivery(made)

    with pytest.raises(ProtectedError):
        made[1].delete()
    assert Delivery.objects.filter(destination=made[1]).exists()
