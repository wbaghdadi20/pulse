"""A purged monitor's delivery history: every notification, delivery and attempt
stays, stripped to the allowlist, and is never sent again (docs/adr/0059, "Delivery
history after a purge"). The monitor alerted through the real path: an incident,
its alerts, their notifications and deliveries to two webhooks."""

import json
import re
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import IntegrityError, connection, transaction
from psycopg import sql

from audit.models import AuditEvent
from core.db import database_clock
from monitors import alerting, purge, services
from monitors.alerting import group_key_for_monitor
from monitors.models import Alert, Check, Incident, Monitor
from notifications import deliveries, history, resend, sweep
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Notification,
    Reason,
)
from orgs.models import Organization
from orgs.policy import Actor, SecondFactor
from orgs.purge import DELIVERIES_IN_FLIGHT, Purged, Waiting
from orgs.tenancy import current_schema
from tests.conftest import OWNER_EMAIL, create_monitor, default_owner, membership_of
from tests.monitors.test_purge import days_stored, deleted
from tests.notifications import conftest as delivering
from tests.notifications.conftest import webhook

pytestmark = pytest.mark.django_db

receiver = delivering.receiver
send = delivering.send

NAME = "erp-login-client-x"
URL = "https://erp.client-x.example/health?token=m0n1t0r-t0ken"
PHRASE = "invoice-batch-ok"
CAUSE = f"assertion failed: expected {PHRASE}"
RELAY_ERROR = "550 5.1.1 <oncall@client-x.example>: mailbox unknown"
# Each in the monitor, its incident, the "closed" (who deleted it), a relay's reply,
# an attempt's target, or a destination's sealed URL.
SEEDED = (
    NAME,
    "erp.client-x.example",
    "m0n1t0r-t0ken",
    PHRASE,
    OWNER_EMAIL,
    RELAY_ERROR,
    "oncall@client-x.example",
    "hooks.example.com",
    "s3cret",
)
# What the delivery tables hold of them before the purge.
STORED = (NAME, PHRASE, OWNER_EMAIL, RELAY_ERROR, "hooks.example.com")
TABLES = ("notifications", "deliveries", "delivery_attempts")

GOOD, BAD = "good.client-x.example", "bad.client-x.example"


def owner_actor() -> Actor:
    return Actor.of(membership_of(default_owner()), SecondFactor.PROVEN)


def alerted(monitor: Monitor, cause: str = CAUSE) -> Incident:
    """An incident opened and its alert queued to every destination."""
    incident = Incident.objects.create(
        monitor=monitor,
        cause=cause,
        opened_at=database_clock() - timedelta(hours=1),
    )
    assert alerting.queue_alert(incident, Alert.Kind.OPENED) is not None
    return incident


def send_all(send: Any) -> None:
    for delivery in Delivery.objects.filter(status=DeliveryStatus.PENDING):
        send(delivery)


@pytest.fixture
def due(acme, receiver, send) -> Monitor:
    """Alerted, deleted by its owner (the "closed" names them), every delivery ended,
    a relay's words in the last error, past its purge_after with its days stored."""
    receiver.answer(BAD, httpx.Response(400))
    webhook("good", GOOD)
    webhook("bad", BAD)
    monitor = create_monitor(name=NAME, url=URL, assertions={"status": PHRASE})
    alerted(monitor)
    send_all(send)
    services.delete_monitor(owner_actor(), monitor)
    send_all(send)
    Delivery.objects.filter(destination__name="bad").update(last_error=RELAY_ERROR)
    DeliveryAttempt.objects.filter(delivery__destination__name="bad").update(
        error=RELAY_ERROR
    )
    days_stored()
    return deleted(monitor)


def text_of(tables: tuple[str, ...] = TABLES) -> str:
    """Every row of these tables as JSON: each text and JSON column."""
    found = []
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(
                sql.SQL("SELECT coalesce(json_agg(t)::text, '') FROM {} t").format(
                    sql.Identifier(table)
                )
            )
            found.append(cursor.fetchone()[0])
    return "\n".join(found)


def outcomes() -> list[tuple[Any, ...]]:
    return list(
        Delivery.objects.order_by("pk").values_list(
            "pk",
            "status",
            "reason",
            "attempts",
            "cycle_attempts",
            "sent_at",
            "created_at",
            "last_status_code",
        )
    )


def attempt_facts() -> list[tuple[Any, ...]]:
    return list(
        DeliveryAttempt.objects.order_by("pk").values_list(
            "pk",
            "delivery_id",
            "number",
            "started_at",
            "finished_at",
            "outcome",
            "status_code",
            "duration_ms",
        )
    )


def destination_row(destination: Destination) -> tuple[Any, ...]:
    row = Destination.objects.get(pk=destination.pk)
    return (bytes(row.credentials_ciphertext or b""), row.key_id, row.config)


# --- what stays -------------------------------------------------------------------------


def test_finished_deliveries_keep_their_outcome(due):
    before, attempts = outcomes(), attempt_facts()
    assert {status for _, status, *_ in before} == {"sent", "failed"}

    assert isinstance(purge.purge(due.pk), Purged)

    assert outcomes() == before
    assert attempt_facts() == attempts


def test_the_monitor_and_what_only_it_had_are_gone(due):
    purge.purge(due.pk)

    assert not Monitor.all_objects.filter(pk=due.pk).exists()
    assert not Check.objects.filter(monitor_id=due.pk).exists()
    assert not Incident.objects.filter(monitor_id=due.pk).exists()
    assert not Alert.objects.exists()
    assert Notification.objects.count() == 2


def test_the_monitor_purge_leaves_none_of_its_content(due):
    destinations = list(Destination.objects.all())
    kept = {each.pk: destination_row(each) for each in destinations}
    other = create_monitor(name="billing-other")
    alerted(other, "timeout")
    theirs = Notification.objects.get(group_key=group_key_for_monitor(other.pk))
    text = text_of()
    for value in STORED:
        assert value in text, value

    purge.purge(due.pk)

    mine = Notification.objects.filter(group_key=group_key_for_monitor(due.pk))
    assert [n.payload for n in mine] == [{}, {}]
    assert all(n.content_purged_at is not None for n in mine)
    assert set(
        Delivery.objects.filter(notification__in=mine).values_list(
            "last_error", flat=True
        )
    ) == {""}
    assert set(
        DeliveryAttempt.objects.filter(delivery__notification__in=mine).values_list(
            "error", "target_shown"
        )
    ) == {("", "")}
    left = text_of()
    for value in SEEDED:
        assert value not in left, value
    assert Notification.objects.get(pk=theirs.pk).payload == theirs.payload
    assert {each.pk: destination_row(each) for each in destinations} == kept


def test_kept_keys_keep_their_formats(due):
    purge.purge(due.pk)

    notes = Notification.objects.filter(group_key=group_key_for_monitor(due.pk))
    assert (notes.count(), Delivery.objects.count()) == (2, 4)
    for note in notes:
        assert note.kind in alerting.KINDS
        assert re.fullmatch(r"alert:\d+", note.dedup_key)
        assert re.fullmatch(r"incident:\d+", note.ordering_key)
        assert note.group_key == f"monitor:{due.pk}"
    for delivery in Delivery.objects.all():
        assert re.fullmatch(r"incident:\d+", delivery.ordering_key)
        assert delivery.reason in ("", *Reason.values)
        assert (delivery.lease_token, delivery.lease_expires_at) == (None, None)


# --- every column is classified --------------------------------------------------------

KEPT = {
    Notification: {
        "id",
        "public_id",
        "kind",
        "dedup_key",
        "ordering_key",
        "sequence",
        "closes",
        "group_key",
        "occurred_at",
        "created_at",
        "content_purged_at",
        "fallback_at",
        "fallback_reason",
    },
    Delivery: {
        "id",
        "public_id",
        "notification_id",
        "destination_id",
        "ordering_key",
        "sequence",
        "status",
        "reason",
        "attempts",
        "cycle_attempts",
        "cycle_started_at",
        "next_attempt_at",
        "age_from",
        "sent_at",
        "created_at",
        "last_status_code",
        "fallback",
    },
    DeliveryAttempt: {
        "id",
        "delivery_id",
        "number",
        "started_at",
        "finished_at",
        "outcome",
        "status_code",
        "duration_ms",
    },
}
# Null once nothing is being sent, which a purge waits for or ends.
NULL_AFTER = {Delivery: {"lease_token", "lease_expires_at"}}


@pytest.mark.parametrize("model", list(KEPT), ids=lambda m: m._meta.db_table)
def test_every_column_is_kept_or_cleared(model):
    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor, model._meta.db_table
            )
        }

    cleared = set(history.CLEARED[model])
    assert columns == KEPT[model] | NULL_AFTER.get(model, set()) | cleared
    assert not KEPT[model] & cleared


# --- what the database refuses ----------------------------------------------------------


def test_the_database_refuses_content_on_a_purged_notification(due):
    purge.purge(due.pk)
    note = Notification.objects.filter(group_key=group_key_for_monitor(due.pk))

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        note.update(payload={"body": {"monitor": NAME}})

    assert "ck_notification_content_purged" in str(refused.value)


def test_the_database_refuses_a_reason_that_is_no_code(due):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        Delivery.objects.update(reason="the relay said: oncall@client-x.example")

    assert "ck_delivery_reason_code" in str(refused.value)


# --- never sent again -------------------------------------------------------------------


def a_waiting_delivery_of_a_purged_notification(due: Monitor) -> Delivery:
    """A state the purge never leaves: what the claim and the sweep must still refuse."""
    purge.purge(due.pk)
    delivery = Delivery.objects.filter(destination__name="good").first()
    assert delivery is not None
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.PENDING,
        reason="",
        sent_at=None,
        next_attempt_at=database_clock() - timedelta(hours=1),
    )
    return delivery


def test_a_stale_message_after_the_purge_sends_nothing(due, receiver, send):
    purge.purge(due.pk)
    sent_before = len(receiver.requests)

    for delivery in Delivery.objects.all():
        send(delivery)

    assert len(receiver.requests) == sent_before


def test_the_claim_ends_a_waiting_delivery_of_a_purged_notification(
    due, receiver, send
):
    delivery = a_waiting_delivery_of_a_purged_notification(due)
    sent_before = len(receiver.requests)

    send(delivery)

    assert len(receiver.requests) == sent_before
    assert (delivery.status, delivery.reason) == ("skipped", "monitor_deleted")


def test_the_sweep_leaves_a_waiting_delivery_of_a_purged_notification(due):
    a_waiting_delivery_of_a_purged_notification(due)

    assert sweep.overdue_heads(database_clock()) == []


# --- work in flight ---------------------------------------------------------------------


def sending(delivery: Delivery, lease: timedelta) -> None:
    """Claimed by a worker that has not recorded, its lease ending `lease` from now."""
    at = database_clock()
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.SENDING,
        reason="",
        sent_at=None,
        lease_token=uuid.uuid4(),
        lease_expires_at=at + lease,
    )
    DeliveryAttempt.objects.create(
        delivery=delivery,
        number=delivery.attempts + 1,
        started_at=at,
        target_shown="https://hooks.example.com/…",
    )


def test_a_delivery_sent_under_a_valid_lease_holds_the_purge(due):
    delivery = Delivery.objects.filter(destination__name="good").first()
    assert delivery is not None
    sending(delivery, timedelta(minutes=1))
    before = outcomes(), text_of()

    assert purge.purge(due.pk) == Waiting(DELIVERIES_IN_FLIGHT)

    assert (outcomes(), text_of()) == before
    assert Monitor.all_objects.filter(pk=due.pk).exists()


def test_an_attempt_open_at_the_purge_ends_lease_lost_and_its_delivery_skipped(due):
    delivery = Delivery.objects.filter(destination__name="good").first()
    assert delivery is not None
    sending(delivery, timedelta(seconds=-1))

    outcome = purge.purge(due.pk)

    assert isinstance(outcome, Purged)
    assert outcome.counts["deliveries_ended"] == 1
    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason, delivery.lease_token) == (
        "skipped",
        "monitor_deleted",
        None,
    )
    last = DeliveryAttempt.objects.filter(delivery=delivery).latest("number")
    assert (last.outcome, last.error, last.finished_at is not None) == (
        AttemptOutcome.LEASE_LOST,
        "",
        True,
    )
    assert not DeliveryAttempt.objects.filter(finished_at__isnull=True).exists()


def test_a_pending_delivery_ends_skipped_at_the_purge(due):
    delivery = Delivery.objects.filter(destination__name="good").first()
    assert delivery is not None
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.PENDING, reason="", sent_at=None
    )

    outcome = purge.purge(due.pk)

    assert isinstance(outcome, Purged)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == ("skipped", "monitor_deleted")


def test_a_worker_resumed_after_the_purge_sends_and_records_nothing(
    acme, receiver, published
):
    webhook("good", GOOD)
    monitor = create_monitor(name=NAME, url=URL)
    alerted(monitor)
    org = Organization.objects.get(schema_name=current_schema())
    claimed = deliveries.claim(org, Delivery.objects.get().pk)
    assert isinstance(claimed, deliveries.Claimed)
    Delivery.objects.update(lease_expires_at=database_clock() - timedelta(seconds=1))
    services.delete_monitor(owner_actor(), monitor)
    days_stored()
    deleted(monitor)
    assert isinstance(purge.purge(monitor.pk), Purged)
    after_purge = outcomes(), attempt_facts()

    assert deliveries.attempt(claimed) is None

    assert receiver.requests == []
    assert (outcomes(), attempt_facts()) == after_purge


# --- the purge's own record --------------------------------------------------------------


def test_the_counts_say_what_was_stripped_ended_failed_and_expired(due):
    Delivery.objects.filter(destination__name="good", sequence=2).update(
        status=DeliveryStatus.EXPIRED,
        sent_at=None,
        reason=Reason.NOT_SENT_IN_TIME,
    )

    outcome = purge.purge(due.pk)

    assert isinstance(outcome, Purged)
    assert outcome.counts == {
        "alerts": 2,
        "incidents": 1,
        "checks": 0,
        "hours": 0,
        "notifications_stripped": 2,
        "deliveries_stripped": 4,
        "attempts_stripped": 4,
        "deliveries_ended": 0,
        "deliveries_failed": 2,
        "deliveries_expired": 1,
    }


def test_the_audit_entry_and_log_hold_no_content(due, caplog):
    purge.purge(due.pk)

    (entry,) = AuditEvent.objects.filter(action="monitor.purged")
    written = json.dumps(entry.changes) + caplog.text
    for value in SEEDED:
        assert value not in written


def test_a_retried_delivery_leaves_no_error_text_after_the_purge(due, send):
    """The retry's audit entry keeps the cycle that ended, which the purge never
    reads again: only its codes, never its error."""
    opening = Delivery.objects.filter(
        destination__name="bad", status=DeliveryStatus.FAILED
    ).earliest("sequence")
    resend.retry_delivery(owner_actor(), opening.pk)
    send_all(send)

    assert isinstance(purge.purge(due.pk), Purged)

    left = text_of((*TABLES, "audit_events"))
    assert RELAY_ERROR not in left
    assert "oncall@client-x.example" not in left


# --- the delivery log -------------------------------------------------------------------


def test_the_delivery_log_still_lists_them_without_their_text(due, api):
    failed = set(
        Delivery.objects.filter(status=DeliveryStatus.FAILED).values_list(
            "pk", flat=True
        )
    )

    purge.purge(due.pk)

    listed = api.get("/deliveries/", {"status": "failed"})
    assert listed.status_code == 200
    items = listed.json()["results"]
    assert {item["id"] for item in items} == failed
    assert {item["reason"] for item in items} == {"receiver_refused"}
    for pk in failed:
        detail = api.get(f"/deliveries/{pk}/")
        assert detail.status_code == 200
        for value in SEEDED:
            assert value not in detail.content.decode(), value
