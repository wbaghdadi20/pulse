"""The purge of a deleted destination (notifications/purge.py, docs/adr/0059): its
deliveries and their attempts stay, stripped of their text; the notifications they
belong to are not touched, other destinations share them. The row is deleted when
no delivery names it, else emptied of its secret and configuration and kept as a
name for the delivery log until none does."""

import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import IntegrityError, connection, transaction

from audit.models import AuditEvent
from core.db import database_clock
from monitors import purge as monitor_purge
from monitors import services as monitor_services
from notifications import deliveries, history, purge, services
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationType,
    Notification,
    Scope,
)
from notifications.strategies import Outcome
from orgs import purge as run
from orgs import sealed
from orgs.models import Organization
from orgs.purge import DELIVERIES_IN_FLIGHT, Gone, Purged, Waiting
from orgs.tenancy import current_schema
from tests.conftest import create_destination, create_monitor
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_purge_history import (
    alerted,
    attempt_facts,
    outcomes,
    owner_actor,
    send_all,
    text_of,
)
from tests.notifications import conftest as delivering
from tests.notifications.conftest import webhook

pytestmark = pytest.mark.django_db

URL = "https://hooks.example.com/T0/abc123"
GONE, OK, FLAKY = "gone.client-x.example", "ok.example", "flaky.example"
RELAY_ERROR = "550 5.1.1 <ceo@client-x.example>: mailbox unknown"
SHOWN = "https://gone.client-x.example/…"


def past_purge_after(destination: Destination, due: bool = True) -> Destination:
    clock = database_clock()
    Destination.objects.filter(pk=destination.pk).update(
        deleted_at=clock - timedelta(days=10),
        purge_after=clock + timedelta(minutes=-1 if due else 1),
    )
    return Destination.objects.get(pk=destination.pk)


def delivery_to(
    destination: Destination,
    status: str = "sent",
    group: str = "",
    lease: timedelta = timedelta(0),
) -> Delivery:
    """`lease`: how long a `sending` one's lease still holds, from now."""
    at = database_clock()
    note = Notification.objects.create(
        kind="incident.opened",
        payload={},
        dedup_key=f"alert:{uuid.uuid4()}",
        ordering_key=f"incident:{uuid.uuid4()}",
        sequence=1,
        closes=False,
        group_key=group,
        occurred_at=at,
    )
    fields: dict[str, Any] = {"status": status}
    if status == "sent":
        fields["sent_at"] = at
    if status == "failed":
        fields["reason"] = "receiver_refused"
    if status == "sending":
        fields |= {"lease_token": uuid.uuid4(), "lease_expires_at": at + lease}
    return Delivery.objects.create(
        notification=note,
        destination=destination,
        ordering_key=note.ordering_key,
        sequence=1,
        next_attempt_at=at,
        age_from=at,
        **fields,
    )


def with_text(delivery: Delivery, *, open_attempt: bool = False) -> DeliveryAttempt:
    """A relay's words in its last error and its attempts'; a new attempt, open or
    finished, when it has none or `open_attempt`."""
    Delivery.objects.filter(pk=delivery.pk).update(last_error=RELAY_ERROR)
    attempts = DeliveryAttempt.objects.filter(delivery=delivery)
    attempts.update(error=RELAY_ERROR)
    if attempts.exists() and not open_attempt:
        return attempts.latest("number")
    return DeliveryAttempt.objects.create(
        delivery=delivery,
        number=attempts.count() + 1,
        started_at=database_clock(),
        finished_at=None if open_attempt else database_clock(),
        outcome=None if open_attempt else AttemptOutcome.REJECTED,
        error="" if open_attempt else RELAY_ERROR,
        target_shown=SHOWN,
    )


def notify(destinations: list[Destination], **fields: Any) -> Notification:
    """Occurred now: the delivery machine runs on the real clock here."""
    made: Notification = delivering.notify(
        destinations, occurred_at=database_clock(), **fields
    )
    return made


def emptied(destination: Destination) -> tuple[Any, ...]:
    row = Destination.objects.get(pk=destination.pk)
    return (
        row.credentials_ciphertext,
        row.key_id,
        row.secret_created_at,
        row.config,
        row.purged_at is not None,
    )


def whole(destination: Destination) -> tuple[Any, ...]:
    """Its secret, configuration and its deliveries' text."""
    row = Destination.objects.get(pk=destination.pk)
    return (
        bytes(row.credentials_ciphertext or b""),
        row.config,
        text_of_deliveries_to(destination),
    )


def text_of_deliveries_to(destination: Destination) -> list[tuple[str, ...]]:
    return [
        *Delivery.objects.filter(destination=destination).values_list("last_error"),
        *DeliveryAttempt.objects.filter(delivery__destination=destination).values_list(
            "error", "target_shown"
        ),
    ]


# --- what the database holds ---------------------------------------------------------


def test_an_emptied_webhook_destination_is_accepted(acme):
    destination = past_purge_after(create_destination())

    Destination.objects.filter(pk=destination.pk).update(
        credentials_ciphertext=None,
        key_id="",
        config={},
        purged_at=database_clock(),
    )


def test_a_live_webhook_destination_still_needs_its_secret(acme):
    destination = create_destination()

    with pytest.raises(IntegrityError), transaction.atomic():
        Destination.objects.filter(pk=destination.pk).update(
            credentials_ciphertext=None, key_id=""
        )


def test_only_a_deleted_destination_can_be_purged(acme):
    destination = create_destination()

    with pytest.raises(IntegrityError), transaction.atomic():
        Destination.objects.filter(pk=destination.pk).update(purged_at=database_clock())


KEPT = {
    "id",
    "scope",
    "membership_id",
    "name",
    "type",
    "status",
    "status_reason",
    "created_at",
    "deleted_at",
    "purge_after",
    "purged_at",
    "last_ping_at",
    "last_ping_status_code",
    "last_ping_ms",
    "last_ping_error",
    "last_outcome",
    "last_outcome_at",
    "last_outcome_reason",
    "health_since",
    "retries_from",
}


def test_every_destination_column_is_kept_or_emptied():
    with connection.cursor() as cursor:
        columns = {
            column.name
            for column in connection.introspection.get_table_description(
                cursor, Destination._meta.db_table
            )
        }

    assert columns == KEPT | set(purge.EMPTIED)
    assert not KEPT & set(purge.EMPTIED)


# --- deleted, or emptied --------------------------------------------------------------


def test_one_no_delivery_names_is_deleted(acme):
    destination = past_purge_after(create_destination())

    outcome = purge.purge(destination.pk)

    assert outcome == Purged(
        {
            "deliveries_stripped": 0,
            "attempts_stripped": 0,
            "deliveries_ended": 0,
            "deliveries_failed": 0,
            "deliveries_expired": 0,
        },
        "deleted",
    )
    assert not Destination.objects.filter(pk=destination.pk).exists()


def test_one_deliveries_name_is_emptied_and_still_named_by_them(acme):
    destination = past_purge_after(create_destination(url=URL))
    sent = delivery_to(destination)

    outcome = purge.purge(destination.pk)

    assert isinstance(outcome, Purged) and outcome.what == "emptied"
    assert outcome.counts["deliveries_stripped"] == 1
    assert emptied(destination) == (None, "", None, {}, True)
    row = Destination.objects.get(pk=destination.pk)
    assert (row.name, row.type, row.scope) == ("On-call", "webhook", "organization")
    assert Delivery.objects.get(pk=sent.pk).destination_id == destination.pk


def test_an_email_destination_loses_its_addresses(acme):
    destination = Destination.objects.create(
        scope=Scope.ORGANIZATION,
        name="ops mail",
        type=DestinationType.EMAIL,
        config={"to": "ops@example.com"},
    )
    destination = past_purge_after(destination)
    delivery_to(destination)

    purge.purge(destination.pk)

    assert Destination.objects.get(pk=destination.pk).config == {}


def test_an_emptied_one_is_deleted_by_the_run_after_its_deliveries_are_gone(acme):
    destination = past_purge_after(create_destination())
    delivery = delivery_to(destination)
    assert run.run().purged == {"destination": 1}
    assert emptied(destination)[-1] is True

    # As the deliveries' retention (ticket 61) will remove them.
    Delivery.objects.filter(pk=delivery.pk).delete()
    assert run.run().purged == {"destination": 1}

    assert not Destination.objects.filter(pk=destination.pk).exists()


def test_an_emptied_one_is_not_listed_again(acme):
    destination = past_purge_after(create_destination())
    delivery_to(destination)
    purge.purge(destination.pk)

    assert destination.pk not in purge.due()
    assert purge.purge(destination.pk) == Gone()


def test_one_before_its_purge_after_or_live_is_left(acme):
    not_yet = past_purge_after(create_destination(name="not yet"), due=False)
    live = create_destination(name="live")

    assert purge.purge(not_yet.pk) == Gone()
    assert purge.purge(live.pk) == Gone()
    assert purge.due() == []
    assert emptied(not_yet)[-1] is False and emptied(live)[-1] is False


def test_a_failure_mid_purge_leaves_it_whole(acme, monkeypatch):
    destination = past_purge_after(create_destination())
    with_text(delivery_to(destination, "failed"))
    before = emptied(destination), text_of_deliveries_to(destination), outcomes()

    def fails(*args: Any) -> int:
        raise RuntimeError("stopped mid-purge")

    monkeypatch.setattr(history, "strip_attempts", fails)
    with pytest.raises(RuntimeError):
        purge.purge(destination.pk)

    after = emptied(destination), text_of_deliveries_to(destination), outcomes()
    assert after == before


# --- the notification and the other destinations ------------------------------------


def test_purging_one_destination_leaves_the_notification_and_the_others_sending(
    acme, receiver, send
):
    receiver.answer(GONE, httpx.Response(400))
    receiver.answer(FLAKY, httpx.Response(503), httpx.Response(200))
    gone, ok, flaky = webhook("gone", GONE), webhook("ok", OK), webhook("flaky", FLAKY)
    note = notify([gone, ok, flaky])
    send(Delivery.objects.get(destination=gone))
    with_text(Delivery.objects.get(destination=gone))
    past_purge_after(gone)
    payload = Notification.objects.get(pk=note.pk).payload

    outcome = purge.purge(gone.pk)

    assert isinstance(outcome, Purged) and outcome.what == "emptied"
    assert set(text_of_deliveries_to(gone)) <= {("",), ("", "")}
    send(Delivery.objects.get(destination=ok))
    retried = Delivery.objects.get(destination=flaky)
    send(retried)
    assert (retried.status, retried.attempts) == ("pending", 1)
    Delivery.objects.filter(pk=retried.pk).update(next_attempt_at=database_clock())
    Destination.objects.filter(pk=flaky.pk).update(retries_from=database_clock())
    send(retried)
    assert dict(
        Delivery.objects.filter(destination__in=[ok, flaky]).values_list(
            "destination__name", "status"
        )
    ) == {"ok": "sent", "flaky": "sent"}
    assert (len(receiver.to(OK)), len(receiver.to(FLAKY))) == (1, 2)
    note.refresh_from_db()
    assert (note.payload, note.content_purged_at) == (payload, None)


def test_the_destination_purge_leaves_none_of_its_content(acme, receiver, send):
    """Revision 3.6, the destination's side: its secret, configuration and its
    deliveries' text go; the shared payload and the other destination stay whole."""
    receiver.answer(GONE, httpx.Response(400))
    gone, kept = webhook("CEO pager", GONE), webhook("kept", OK)
    Destination.objects.filter(pk=gone.pk).update(config=gone.config | {"url": SHOWN})
    note = notify(
        [gone, kept],
        payload={"body": {"monitor": "erp-client-x"}, "line": "erp-client-x is down."},
    )
    send_all(send)
    for delivery in Delivery.objects.all():
        with_text(delivery)
    past_purge_after(gone)
    kept_before = whole(kept)
    payload = Notification.objects.get(pk=note.pk).payload

    purge.purge(gone.pk)

    row = Destination.objects.filter(pk=gone.pk).values().get()
    assert (row["credentials_ciphertext"], row["key_id"], row["config"]) == (
        None,
        "",
        {},
    )
    assert row["name"] == "CEO pager"
    assert set(text_of_deliveries_to(gone)) <= {("",), ("", "")}
    theirs = json.dumps(
        list(Delivery.objects.filter(destination=gone).values())
        + list(DeliveryAttempt.objects.filter(delivery__destination=gone).values()),
        default=str,
    ) + json.dumps({k: v for k, v in row.items() if k != "name"}, default=str)
    for value in (GONE, "ceo@client-x.example", RELAY_ERROR, "t0ken", "s3cret"):
        assert value not in theirs, value
    assert Notification.objects.get(pk=note.pk).payload == payload
    assert whole(kept) == kept_before


@pytest.mark.parametrize("monitor_first", [True, False], ids=["monitor", "destination"])
def test_both_purges_in_either_order_leave_the_same_rows(
    acme, receiver, send, monitor_first
):
    receiver.answer(GONE, httpx.Response(400))
    gone, kept = webhook("gone", GONE), webhook("kept", OK)
    monitor = create_monitor(name="erp-client-x")
    alerted(monitor)
    send_all(send)
    monitor_services.delete_monitor(owner_actor(), monitor)
    send_all(send)
    for delivery in Delivery.objects.all():
        with_text(delivery)
    days_stored()
    deleted(monitor)
    past_purge_after(gone)
    before = outcomes(), attempt_facts()
    steps = [lambda: monitor_purge.purge(monitor.pk), lambda: purge.purge(gone.pk)]

    for step in steps if monitor_first else reversed(steps):
        assert isinstance(step(), Purged)

    assert (outcomes(), attempt_facts()) == before
    assert {
        json.dumps(payload)
        for payload in Notification.objects.values_list("payload", flat=True)
    } == {"{}"}
    assert all(Notification.objects.values_list("content_purged_at", flat=True)), (
        "every notification marked"
    )
    assert set(Delivery.objects.values_list("last_error", flat=True)) == {""}
    assert set(DeliveryAttempt.objects.values_list("error", "target_shown")) == {
        ("", "")
    }
    assert emptied(gone) == (None, "", None, {}, True)
    assert emptied(kept)[-1] is False and emptied(kept)[0] is not None
    assert "erp-client-x" not in text_of()


# --- work in flight -------------------------------------------------------------------


def test_one_sent_under_a_valid_lease_waits(acme):
    destination = past_purge_after(create_destination())
    with_text(
        delivery_to(destination, "sending", lease=timedelta(minutes=1)),
        open_attempt=True,
    )
    before = emptied(destination), outcomes(), text_of_deliveries_to(destination)

    assert purge.purge(destination.pk) == Waiting(DELIVERIES_IN_FLIGHT)

    assert (
        emptied(destination),
        outcomes(),
        text_of_deliveries_to(destination),
    ) == before


def test_an_attempt_open_at_the_purge_ends_lease_lost_and_its_delivery_skipped(acme):
    destination = past_purge_after(create_destination())
    delivery = delivery_to(destination, "sending", lease=timedelta(seconds=-1))
    attempt = with_text(delivery, open_attempt=True)

    outcome = purge.purge(destination.pk)

    assert isinstance(outcome, Purged) and outcome.counts["deliveries_ended"] == 1
    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason, delivery.lease_token) == (
        "skipped",
        "destination_deleted",
        None,
    )
    attempt.refresh_from_db()
    assert (attempt.outcome, attempt.error, attempt.target_shown) == (
        AttemptOutcome.LEASE_LOST,
        "",
        "",
    )
    assert not DeliveryAttempt.objects.filter(finished_at__isnull=True).exists()


def test_a_pending_delivery_ends_skipped_at_the_purge(acme):
    destination = past_purge_after(create_destination())
    delivery = delivery_to(destination, "pending")

    outcome = purge.purge(destination.pk)

    assert isinstance(outcome, Purged) and outcome.counts["deliveries_ended"] == 1
    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == ("skipped", "destination_deleted")


def claimed_then_purged(gone: Destination) -> deliveries.Claimed:
    """Claimed by a worker that stalled past its lease; the purge ran meanwhile."""
    notify([gone])
    org = Organization.objects.get(schema_name=current_schema())
    claimed = deliveries.claim(org, Delivery.objects.get().pk)
    assert isinstance(claimed, deliveries.Claimed)
    Delivery.objects.update(lease_expires_at=database_clock() - timedelta(seconds=1))
    past_purge_after(gone)
    assert isinstance(purge.purge(gone.pk), Purged)
    return claimed


def test_a_worker_resumed_after_the_purge_sends_and_records_nothing(
    acme, receiver, published
):
    claimed = claimed_then_purged(webhook("gone", GONE))
    after_purge = outcomes(), attempt_facts()

    assert deliveries.attempt(claimed) is None

    assert receiver.requests == []
    assert (outcomes(), attempt_facts()) == after_purge


def test_a_late_result_after_the_purge_changes_nothing(acme, published):
    claimed = claimed_then_purged(webhook("gone", GONE))
    after_purge = outcomes(), attempt_facts(), text_of()

    late = Outcome(AttemptOutcome.REJECTED, status_code=500, error=RELAY_ERROR)
    assert deliveries.record(claimed, late, 40) is None

    assert (outcomes(), attempt_facts(), text_of()) == after_purge
    assert Delivery.objects.get().status == DeliveryStatus.SKIPPED


# --- its secret ----------------------------------------------------------------------


def test_an_emptied_one_holds_no_secret_and_check_secrets_skips_it(acme):
    destination = past_purge_after(create_destination())
    delivery_to(destination)
    before = [sealed.check(place) for place in sealed.places()]

    purge.purge(destination.pk)

    after = [sealed.check(place) for place in sealed.places()]
    assert Destination.objects.get(pk=destination.pk).credentials_ciphertext is None
    assert sum(c.ok for c in before) - sum(c.ok for c in after) == 1
    assert sum(c.failing for c in after) == 0


# --- restore and audit ---------------------------------------------------------------


@pytest.mark.parametrize("named", [False, True])
def test_restore_after_purge_after_is_a_404_before_and_after_the_purge(
    acme, api, named
):
    destination = past_purge_after(create_destination())
    if named:
        delivery_to(destination)
    restore = f"/destinations/{destination.pk}/restore/"

    assert api.post(restore).status_code == 404
    purge.purge(destination.pk)
    assert api.post(restore).status_code == 404


def test_an_emptied_one_is_never_restored_even_with_its_purge_after_ahead(acme, api):
    """What a restore sees when its statement started before purge_after and it
    then waited on the purge's lock: an emptied row its clock still finds in grace."""
    destination = past_purge_after(create_destination())
    delivery_to(destination)
    purge.purge(destination.pk)
    Destination.objects.filter(pk=destination.pk).update(
        purge_after=database_clock() + timedelta(days=1)
    )

    assert api.post(f"/destinations/{destination.pk}/restore/").status_code == 404


@pytest.mark.parametrize(("named", "outcome"), [(False, "deleted"), (True, "emptied")])
def test_one_audit_entry_by_the_system_without_name_or_configuration(
    acme, named, outcome
):
    destination = past_purge_after(create_destination(url=URL))
    if named:
        with_text(delivery_to(destination, "failed"))

    purge.purge(destination.pk)

    (entry,) = AuditEvent.objects.filter(action="destination.purged")
    assert (entry.actor_email, entry.target_type, entry.target_id) == (
        "system",
        "destination",
        destination.pk,
    )
    assert entry.changes["outcome"] == {"after": outcome}
    assert entry.changes["deliveries_failed"] == {"after": int(named)}
    assert set(entry.changes) == {
        "deleted_at",
        "purge_after",
        "purged_at",
        "outcome",
        "deliveries_stripped",
        "attempts_stripped",
        "deliveries_ended",
        "deliveries_failed",
        "deliveries_expired",
    }
    written = str(entry.changes)
    for value in ("On-call", "hooks", RELAY_ERROR, SHOWN):
        assert value not in written


# --- the dry run ----------------------------------------------------------------------


def test_the_dry_run_says_delete_empty_or_wait(acme):
    unused = past_purge_after(create_destination(name="unused"))
    used = past_purge_after(create_destination(name="used"))
    with_text(delivery_to(used, "failed"))
    busy = past_purge_after(create_destination(name="busy"))
    delivery_to(busy, "sending", lease=timedelta(minutes=1))
    before = text_of_deliveries_to(used)

    lines = run.dry_run().lines

    def line_of(destination: Destination) -> str:
        (line,) = [
            each
            for each in lines
            if each.startswith(f"destination {destination.pk} in ")
        ]
        return line

    counts = (
        "deliveries_stripped {}, attempts_stripped {}, deliveries_ended {}, "
        "deliveries_failed {}, deliveries_expired 0"
    )
    assert f"delete; {counts.format(0, 0, 0, 0)}" in line_of(unused)
    assert f"empty; {counts.format(1, 1, 0, 1)}" in line_of(used)
    assert f"wait: {DELIVERIES_IN_FLIGHT}; " in line_of(busy)
    assert text_of_deliveries_to(used) == before
    assert emptied(used)[-1] is False


def test_an_ending_owed_to_an_emptied_destination_is_still_recorded_skipped(acme):
    destination = past_purge_after(create_destination())
    opened = delivery_to(destination)
    Delivery.objects.filter(pk=opened.pk).update(attempts=1)
    purge.purge(destination.pk)

    services.notify_ending(
        kind="incident.resolved",
        payload={},
        dedup_key=f"alert:{uuid.uuid4()}",
        ordering_key=opened.ordering_key,
        sequence=2,
        occurred_at=database_clock(),
    )

    ending = Delivery.objects.get(destination=destination, sequence=2)
    assert (ending.status, ending.reason) == ("skipped", "destination_deleted")
