"""The delivery machine through `send_delivery`, on one connection: what a receiver
gets, and how each delivery ends. A notification of a made-up kind, `report.ready`,
shows the machine needs nothing of monitors. Times are the database's clock,
pinned (`clock`); jitter is seeded. Races on two connections:
test_delivery_races.py."""

import json
import logging
import uuid
from contextlib import contextmanager
from datetime import timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from config.celery import app
from core.system_checks import MAX_DELIVERY_RETRY_MINUTES
from notifications import deliveries, messages, services, tasks
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    DestinationStatus,
    Notification,
    Reason,
)
from notifications.strategies import Outcome
from orgs import limits
from orgs.limits import Limits
from tests.conftest import as_the_worker, schema_of
from tests.notifications.conftest import (
    START,
    due,
    notify,
    secret_of,
    verifies,
    webhook,
)

pytestmark = pytest.mark.django_db

GENERAL = "general.example"
ONCALL = "oncall.example"


@pytest.fixture
def general(acme):
    return webhook("general", GENERAL)


@pytest.fixture
def oncall(acme):
    return webhook("on-call", ONCALL)


def only(notification: Notification) -> Delivery:
    (delivery,) = notification.deliveries.all()
    return delivery


def attempts_of(delivery: Delivery) -> list[DeliveryAttempt]:
    return list(DeliveryAttempt.objects.filter(delivery=delivery).order_by("number"))


def send_until_it_ends(delivery, send, clock) -> list[timedelta]:
    """Every attempt, each when due; the waits between them."""
    waits = []
    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        before = clock.now
        due(delivery, clock)
        waits.append(clock.now - before)
        send(delivery)
    return waits


# --- what a receiver gets ----------------------------------------------------------


def test_a_kind_nothing_renders_is_sent_with_its_payload(
    general, receiver, clock, send, caplog
):
    delivery = only(notify([general]))

    with caplog.at_level(logging.INFO, logger="notifications.deliveries"):
        send(delivery)

    (request,) = receiver.to(GENERAL)
    assert request.method == "POST"
    assert json.loads(request.content)["report"] == 7
    assert request.headers["content-type"] == "application/json"
    assert request.headers["webhook-id"] == str(delivery.public_id)
    assert verifies(request, secret_of(general))
    assert delivery.status == DeliveryStatus.SENT
    assert delivery.sent_at == START
    assert (delivery.attempts, delivery.reason, delivery.last_status_code) == (
        1,
        "",
        200,
    )
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.status_code, attempt.finished_at) == (
        AttemptOutcome.SENT,
        200,
        START,
    )
    assert attempt.target_shown == "https://hooks.example.com/…"
    # The line RESTORE.md's rehearsal stops on.
    assert f"delivery_sent: {delivery.pk}" in caplog.messages


def test_the_request_goes_to_the_address_judged_now_under_its_name(
    general, receiver, clock, send, dns
):
    dns[GENERAL] = ["93.184.216.40"]
    delivery = only(notify([general]))

    send(delivery)

    (request,) = receiver.requests
    assert request.url.host == "93.184.216.40"
    assert request.headers["Host"] == GENERAL
    assert request.extensions["sni_hostname"] == GENERAL
    assert request.url.path == "/hook/t0ken"
    assert dns.lookups == [GENERAL]


def test_a_repeated_dedup_key_creates_nothing(general, oncall):
    first = notify([general])
    again = notify([general, oncall], payload={"body": {"other": True}})

    assert again.pk == first.pk
    assert Notification.objects.count() == 1
    assert Delivery.objects.count() == 1


def test_each_pending_delivery_is_queued_after_the_commit_in_its_organization(
    acme, general, oncall, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks() as after_commit:
        notification = notify([general, oncall])
        assert published == []

    for work in after_commit:
        work()
    ids = sorted(d.pk for d in notification.deliveries.all())
    assert sorted((p.task, p.args[0], p.schema) for p in published) == [
        ("notifications.tasks.send_delivery", pk, acme.schema_name) for pk in ids
    ]


def test_without_an_ordering_key_a_notification_is_its_own_last(general):
    notification = notify([general])

    assert notification.ordering_key == f"notification:{notification.public_id}"
    assert (notification.sequence, notification.closes) == (1, True)


def test_a_failed_publish_ends_the_batch_with_one_line_and_the_deliveries_stay_pending(
    general, oncall, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    tried = []

    def broker_down(*args, **kwargs):
        tried.append(kwargs["args"])
        raise ConnectionError("redis is down")

    monkeypatch.setattr(tasks.send_delivery, "apply_async", broker_down)
    third = webhook("third", "third.example")

    with django_capture_on_commit_callbacks(execute=True):
        notification = notify([general, oncall, third])

    made = sorted(notification.deliveries.values_list("pk", flat=True))
    assert set(notification.deliveries.values_list("status", flat=True)) == {
        DeliveryStatus.PENDING
    }
    assert len(tried) == 1, "the broker is not asked again for the rest"
    (line,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert line.getMessage() == f"delivery_publish_failed: {made[0]}, 3 not queued"
    assert (line.not_queued, line.not_queued_ids) == (3, made)
    assert line.exc_info is not None


def test_a_request_queues_in_batches_and_a_failed_one_ends_it(
    general, monkeypatch, caplog
):
    batches: list[list[int]] = []

    @contextmanager
    def the_second_fails():
        batches.append([])
        yield {}
        if len(batches) == 2:
            raise ConnectionError("redis is down")

    monkeypatch.setattr(type(app), "batch_size", 2)
    monkeypatch.setattr(app, "batch", the_second_fails)
    monkeypatch.setattr(
        tasks.send_delivery,
        "apply_async",
        lambda args, **options: batches[-1].extend(args),
    )

    assert deliveries.queue([1, 2, 3, 4, 5]) == 2

    assert batches == [[1, 2], [3, 4]]
    (line,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert (line.delivery, line.not_queued_ids) == (3, [3, 4, 5])


def test_a_failure_inside_the_producers_transaction_leaves_nothing(general):
    with pytest.raises(RuntimeError), transaction.atomic():
        notify([general])
        raise RuntimeError("the incident's transaction fails after notifying")

    assert not Notification.objects.exists()
    assert not Delivery.objects.exists()


# --- ids ------------------------------------------------------------------------------


def test_every_attempt_carries_the_one_stored_delivery_id(
    general, receiver, clock, send
):
    receiver.answer(
        GENERAL, httpx.Response(500), httpx.Response(500), httpx.Response(200)
    )
    delivery = only(notify([general]))
    stored = delivery.public_id

    send_until_it_ends(delivery, send, clock)

    assert [r.headers["webhook-id"] for r in receiver.requests] == [str(stored)] * 3
    assert delivery.public_id == stored


def test_each_destination_and_each_organization_gets_ids_of_its_own(
    general, oncall, globex, receiver, clock, send
):
    acme_deliveries = list(notify([general, oncall]).deliveries.all())
    with globex:
        their = webhook("general", "globex.example")
        globex_delivery = only(notify([their]))

    ids = {d.public_id for d in acme_deliveries} | {globex_delivery.public_id}
    assert len(ids) == 3


# --- retries ---------------------------------------------------------------------------


def test_a_failing_receiver_does_not_hold_up_another_and_is_retried_for_its_window(
    general, oncall, receiver, clock, send
):
    receiver.answer(ONCALL, httpx.Response(500))
    good, failing = notify([general, oncall]).deliveries.order_by("pk")

    send(good)
    waits = send_until_it_ends(failing, send, clock)

    assert (good.status, good.attempts) == (DeliveryStatus.SENT, 1)
    assert (failing.status, failing.reason) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
    )
    assert failing.last_error == "500"
    ceilings = [15, 30, 60, 120, 240] + [300] * (len(waits) - 5)
    for wait, ceiling in zip(waits[:-1], ceilings, strict=False):
        assert ceiling / 2 <= wait.total_seconds() <= ceiling
    first = attempts_of(failing)[0].started_at
    last = attempts_of(failing)[-1].started_at
    assert last == first + timedelta(minutes=30)
    assert len(attempts_of(failing)) == failing.attempts == len(waits) + 1
    assert {a.outcome for a in attempts_of(failing)} == {AttemptOutcome.REJECTED}


def test_a_retry_run_before_it_is_due_is_queued_again_for_its_time(
    general, receiver, clock, send, published, caplog
):
    """Celery can run an ETA message a few milliseconds early: the message must not be
    the delivery's last."""
    caplog.set_level(logging.INFO, logger="notifications.deliveries")
    receiver.answer(GENERAL, httpx.Response(503), httpx.Response(200))
    delivery = only(notify([general]))
    send(delivery)
    due_at = delivery.next_attempt_at
    published.clear()

    clock.to(due_at - timedelta(milliseconds=10))
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.PENDING, 1)
    (again,) = published
    assert (again.task, again.args, again.schema) == (
        tasks.send_delivery.name,
        (delivery.pk,),
        schema_of("acme"),
    )
    assert again.options["countdown"] == deliveries.AGAIN_IN_S
    assert "eta" not in again.options
    assert f"delivery_not_due: {delivery.pk}" in [
        m.split(" until ")[0] for m in caplog.messages
    ]

    clock.to(due_at)
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_a_worker_whose_clock_is_ahead_waits_the_time_left_instead_of_looping(
    general, receiver, clock, send, published
):
    """Ahead by 30 s, it runs the retry 30 s early on the database's clock: queued
    again in 30 s, one message per run, never one it would run again at once."""
    receiver.answer(GENERAL, httpx.Response(503), httpx.Response(200))
    delivery = only(notify([general]))
    send(delivery)
    due_at = delivery.next_attempt_at
    published.clear()

    clock.to(due_at - timedelta(seconds=30))
    send(delivery)

    (again,) = published
    assert again.options["countdown"] == 30.0
    assert "eta" not in again.options
    assert DeliveryAttempt.objects.filter(delivery=delivery).count() == 1

    clock.to(due_at)
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_a_retry_after_longer_than_the_backoff_is_waited_for(
    general, receiver, clock, send
):
    receiver.answer(
        GENERAL,
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(200),
    )
    delivery = only(notify([general]))

    send(delivery)

    assert delivery.next_attempt_at == START + timedelta(seconds=120)


def test_a_retry_after_past_the_window_is_waited_for_once(
    general, receiver, clock, send
):
    receiver.answer(GENERAL, httpx.Response(503, headers={"Retry-After": "7200"}))
    delivery = only(notify([general]))

    send(delivery)
    assert delivery.next_attempt_at == START + timedelta(minutes=60)
    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
        2,
    )


def test_a_shorter_retry_window_ends_sooner(general, receiver, clock, send, settings):
    settings.PULSE_DELIVERY_RETRY_MINUTES = 5
    receiver.answer(GENERAL, httpx.Response(500))
    delivery = only(notify([general]))

    send_until_it_ends(delivery, send, clock)

    last = attempts_of(delivery)[-1].started_at
    assert last == START + timedelta(minutes=5)
    assert delivery.reason == Reason.RETRY_WINDOW_ENDED


def test_every_attempt_of_the_longest_retry_window_is_recorded(
    general, receiver, clock, send, settings
):
    settings.PULSE_DELIVERY_RETRY_MINUTES = MAX_DELIVERY_RETRY_MINUTES
    receiver.answer(GENERAL, httpx.Response(503))
    delivery = only(notify([general]))

    waits = send_until_it_ends(delivery, send, clock)

    attempts = attempts_of(delivery)
    assert len(attempts) > 72  # one every 5 minutes at the least
    assert {a.outcome for a in attempts} == {AttemptOutcome.REJECTED}
    assert max(waits) <= deliveries.MAX_DELAY
    assert clock.now == START + timedelta(minutes=MAX_DELIVERY_RETRY_MINUTES)
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
    )


@pytest.mark.parametrize(
    ("value", "wait"),
    [
        ("120", timedelta(seconds=120)),
        ("Mon, 14 Dec 2026 10:02:00 GMT", timedelta(minutes=2)),
        ("0", None),
        ("-5", None),
        ("soon", None),
        ("Mon, 14 Dec 2026 09:00:00 GMT", None),
        (None, None),
        ("\u00b2", None),  # a digit to str.isdigit, not to int()
        ("\u0663", None),  # Arabic-Indic three
        ("9" * 12, timedelta(seconds=10**12 - 1)),
        ("9" * 13, None),  # longer than any wait means
        ("9" * 5000, None),  # past what int() reads
    ],
)
def test_a_retry_after_is_seconds_or_a_date_to_come(value, wait):
    from notifications.strategies import retry_after

    assert retry_after(value, now=START) == wait


# --- answers that end at once, and those retried -----------------------------------


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (302, Reason.REDIRECT_REFUSED),
        (400, Reason.RECEIVER_REFUSED),
        (405, Reason.RECEIVER_REFUSED),
        (410, Reason.RECEIVER_REFUSED),
        (413, Reason.RECEIVER_REFUSED),
        (415, Reason.RECEIVER_REFUSED),
        (422, Reason.RECEIVER_REFUSED),
    ],
)
def test_an_answer_retrying_cannot_change_fails_at_once(
    general, receiver, clock, send, status, reason
):
    receiver.answer(
        GENERAL,
        httpx.Response(status, headers={"Location": "https://elsewhere.example/"}),
    )
    delivery = only(notify([general]))

    send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.FAILED,
        reason,
        1,
    )
    assert [r.headers["Host"] for r in receiver.requests] == [GENERAL]


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (httpx.Response(401), "401"),
        (httpx.Response(403), "403"),
        (httpx.Response(404), "404"),
        (httpx.Response(408), "408"),
        (httpx.Response(425), "425"),
        (httpx.Response(429), "429"),
        (httpx.Response(500), "500"),
        (httpx.Response(503), "503"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "connection_refused"),
        (httpx.RemoteProtocolError("cut"), "connection_error"),
    ],
)
def test_other_answers_and_no_answer_are_retried(
    general, receiver, clock, send, answer, error
):
    receiver.answer(GENERAL, answer, httpx.Response(200))
    delivery = only(notify([general]))

    send(delivery)
    assert (delivery.status, delivery.last_error) == (DeliveryStatus.PENDING, error)
    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_a_name_that_does_not_resolve_is_retried(general, receiver, clock, send, dns):
    dns[GENERAL] = []
    delivery = only(notify([general]))

    send(delivery)

    assert (delivery.status, delivery.last_error) == (
        DeliveryStatus.PENDING,
        "name_not_resolved",
    )
    assert receiver.requests == []


def test_a_saved_url_whose_host_no_longer_decodes_does_not_resolve(
    receiver, clock, send, caplog
):
    """Accepted when it was saved: a later idna refuses more names."""
    delivery = only(notify([webhook("general", "xn--99999999999.example")]))

    send(delivery)

    assert (delivery.status, delivery.last_error) == (
        DeliveryStatus.PENDING,
        "name_not_resolved",
    )
    assert receiver.requests == []
    assert "delivery_send_failed" not in caplog.text


def test_a_receiver_refusing_its_secret_for_the_whole_window_ends_as_such(
    general, receiver, clock, send
):
    receiver.answer(GENERAL, httpx.Response(401))
    delivery = only(notify([general]))

    send_until_it_ends(delivery, send, clock)

    assert delivery.reason == Reason.RECEIVER_AUTH_REFUSED
    assert attempts_of(delivery)[-1].started_at == START + timedelta(minutes=30)


def test_a_receiver_refusing_its_secret_while_it_changes_then_takes_it(
    general, receiver, clock, send
):
    delivery = only(notify([general]))
    receiver.answer(GENERAL, httpx.Response(401))
    send(delivery)
    while clock.now < START + timedelta(minutes=10):
        due(delivery, clock)
        send(delivery)
    receiver.answer(GENERAL, httpx.Response(200))
    due(delivery, clock)

    send(delivery)

    assert delivery.status == DeliveryStatus.SENT


# --- addresses ---------------------------------------------------------------------------


def test_a_name_that_now_resolves_privately_is_blocked_and_never_called(
    general, receiver, clock, send, dns
):
    dns[GENERAL] = ["10.0.0.1"]
    delivery = only(notify([general]))

    send(delivery)

    assert receiver.requests == []
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.BLOCKED_ADDRESS,
    )
    (attempt,) = attempts_of(delivery)
    assert attempt.outcome == AttemptOutcome.BLOCKED


def test_credentials_no_key_opens_fail_at_once_and_nothing_is_sent(
    general, receiver, clock, send, published, settings, caplog
):
    """As after a restore under another PULSE_SECRETS_KEY."""
    delivery = only(notify([general]))
    settings.PULSE_SECRETS_KEY = Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""
    published.clear()

    with caplog.at_level(logging.INFO, logger="notifications.deliveries"):
        send(delivery)

    assert receiver.requests == []
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.CANNOT_DECRYPT,
    )
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.error) == (AttemptOutcome.ERROR, "cannot_decrypt")
    assert published == []
    # What RESTORE.md's rehearsal expects for each alert, never delivery_sent.
    assert f"delivery_failed: {delivery.pk}, cannot_decrypt" in caplog.messages
    assert not any(m.startswith("delivery_sent") for m in caplog.messages)


def test_a_retry_after_pulse_cannot_read_is_retried_as_without_one(
    general, receiver, clock, send
):
    receiver.answer(
        GENERAL,
        httpx.Response(503, headers=[(b"Retry-After", b"\xb2")]),
        httpx.Response(200),
    )
    delivery = only(notify([general]))

    send(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.error) == (AttemptOutcome.REJECTED, "503")


def test_a_send_that_raises_ends_the_delivery_failed_and_says_nothing_of_why(
    general, receiver, clock, send, published, monkeypatch, caplog
):
    """A bug in Pulse, not the receiver: no attempt is left `sending`."""

    def broken(*args, **kwargs):
        raise RuntimeError(f"https://{GENERAL}/hook/t0ken?key=s3cret")

    monkeypatch.setattr(messages, "render", broken)
    delivery = only(notify([general]))
    published.clear()

    send(delivery)

    assert receiver.requests == []
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.SEND_FAILED,
    )
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.error) == (AttemptOutcome.ERROR, "send_failed")
    assert attempt.finished_at is not None
    assert published == []
    assert "s3cret" not in caplog.text and "t0ken" not in caplog.text
    assert "delivery_send_failed" in caplog.text


# --- order ---------------------------------------------------------------------------------


def opened_and_resolved(destination):
    opened = services.notify(
        kind="job.started",
        payload={},
        destination_ids=[destination.pk],
        dedup_key="alert:1",
        ordering_key="incident:1",
        sequence=1,
        closes=False,
        group_key="monitor:1",
        occurred_at=START,
    )
    resolved = services.notify_ending(
        kind="job.finished",
        payload={},
        dedup_key="alert:2",
        ordering_key="incident:1",
        sequence=2,
        group_key="monitor:1",
        occurred_at=START,
    )
    return only(opened), only(resolved)


def test_the_ending_waits_for_the_opening_then_follows_it_even_failed(
    general, receiver, clock, send, published
):
    receiver.answer(GENERAL, httpx.Response(500))
    opened, resolved = opened_and_resolved(general)
    send(opened)

    send(resolved)
    assert resolved.status == DeliveryStatus.PENDING
    assert resolved.attempts == 0

    receiver.answer(GENERAL, httpx.Response(410), httpx.Response(200))
    due(opened, clock)
    published.clear()
    send(opened)
    assert opened.status == DeliveryStatus.FAILED
    assert [p.args for p in published] == [(resolved.pk,)]
    send(resolved)

    assert resolved.status == DeliveryStatus.SENT
    assert [json.loads(r.content)["event"] for r in receiver.requests] == [
        "job.started",
        "job.started",
        "job.finished",
    ]


def test_a_skipped_opening_does_not_hold_up_the_ending(general, receiver, clock, send):
    opened, resolved = opened_and_resolved(general)
    Delivery.objects.filter(pk=opened.pk).update(
        status=DeliveryStatus.SKIPPED, reason=Reason.MONITOR_DELETED
    )

    send(resolved)

    assert resolved.status == DeliveryStatus.SENT


# --- whom an ending is owed to -------------------------------------------------------------


def ending():
    return services.notify_ending(
        kind="job.finished",
        payload={},
        dedup_key="alert:2",
        ordering_key="incident:1",
        sequence=2,
        occurred_at=START,
    )


def opened_to(destinations):
    return services.notify(
        kind="job.started",
        payload={},
        destination_ids=[d.pk for d in destinations],
        dedup_key="alert:1",
        ordering_key="incident:1",
        sequence=1,
        closes=False,
        occurred_at=START,
    )


def test_an_ending_goes_to_each_destination_told_and_says_why_not_sent(acme):
    told = [webhook(name, f"{name}.example") for name in ("sent", "pending", "deleted")]
    inactive = webhook("inactive", "inactive.example")
    never_tried = webhook("skipped", "skipped.example")
    expired = webhook("expired", "expired.example")
    opened = opened_to([*told, inactive, never_tried, expired])
    by_name = {
        d.destination.name: d for d in opened.deliveries.select_related("destination")
    }
    Delivery.objects.filter(pk=by_name["sent"].pk).update(
        status=DeliveryStatus.SENT, attempts=1, sent_at=START
    )
    Delivery.objects.filter(pk=by_name["inactive"].pk).update(
        status=DeliveryStatus.FAILED, attempts=3, reason=Reason.RETRY_WINDOW_ENDED
    )
    Delivery.objects.filter(pk=by_name["skipped"].pk).update(
        status=DeliveryStatus.SKIPPED, reason=Reason.DESTINATION_INACTIVE
    )
    Delivery.objects.filter(pk=by_name["expired"].pk).update(
        status=DeliveryStatus.EXPIRED, reason=Reason.NOT_SENT_IN_TIME
    )
    told[2].deleted_at = START
    told[2].purge_after = START + timedelta(days=7)
    told[2].save()
    inactive.status = DestinationStatus.INACTIVE
    inactive.save()
    later = webhook("created after", "later.example")

    closing = ending()

    assert {
        d.destination.name: (d.status, d.reason)
        for d in closing.deliveries.select_related("destination")
    } == {
        "sent": (DeliveryStatus.PENDING, ""),
        "pending": (DeliveryStatus.PENDING, ""),
        "deleted": (DeliveryStatus.SKIPPED, Reason.DESTINATION_DELETED),
        "inactive": (DeliveryStatus.SKIPPED, Reason.DESTINATION_INACTIVE),
    }
    assert later.name not in {d.destination.name for d in closing.deliveries.all()}


# --- age, takeover, pacing --------------------------------------------------------------------


def test_a_delivery_older_than_its_age_limit_expires_unsent(
    general, receiver, clock, send
):
    delivery = only(notify([general]))
    clock.to(START + timedelta(hours=48))

    send(delivery)

    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
    )
    assert attempts_of(delivery) == []
    assert receiver.requests == []


def test_a_destination_switched_off_or_deleted_before_the_claim_is_skipped(
    general, oncall, receiver, clock, send
):
    first, second = notify([general, oncall]).deliveries.order_by("pk")
    general.status = DestinationStatus.INACTIVE
    general.save()
    oncall.deleted_at, oncall.purge_after = START, START + timedelta(days=7)
    oncall.save()

    send(first)
    send(second)

    assert [(d.status, d.reason) for d in (first, second)] == [
        (DeliveryStatus.SKIPPED, Reason.DESTINATION_INACTIVE),
        (DeliveryStatus.SKIPPED, Reason.DESTINATION_DELETED),
    ]
    assert receiver.requests == []


def test_the_claim_locks_the_delivery_row_and_not_its_notification(
    acme, general, clock
):
    """Postgres locks every table a FOR UPDATE reads unless told which: the lock order
    names no notification (docs/adr/0054)."""
    delivery = only(notify([general]))

    with CaptureQueriesContext(connection) as queries:
        deliveries.claim(acme, delivery.pk)

    (locking,) = [
        q["sql"]
        for q in queries.captured_queries
        if '"deliveries"' in q["sql"] and "FOR" in q["sql"]
    ]
    assert locking.endswith('FOR NO KEY UPDATE OF "deliveries"')


def test_a_worker_that_never_recorded_is_taken_over_once_its_lease_runs_out(
    acme, general, receiver, clock, send
):
    delivery = only(notify([general]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)

    clock.advance(seconds=deliveries.LEASE.total_seconds() - 1)
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENDING, 1)
    clock.advance(seconds=1)
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)
    first, second = attempts_of(delivery)
    assert (first.outcome, first.error) == (AttemptOutcome.LEASE_LOST, "lease_lost")
    assert second.outcome == AttemptOutcome.SENT
    assert len(receiver.requests) == 1


def test_a_late_result_after_a_takeover_changes_nothing(
    acme, general, receiver, clock, send
):
    delivery = only(notify([general]))
    late = deliveries.claim(acme, delivery.pk)
    assert isinstance(late, deliveries.Claimed)
    clock.advance(seconds=deliveries.LEASE.total_seconds())
    send(delivery)

    from notifications.strategies import Outcome

    assert (
        deliveries.record(late, Outcome(AttemptOutcome.REJECTED, error="500"), 10)
        is None
    )
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENT
    assert [a.outcome for a in attempts_of(delivery)] == [
        AttemptOutcome.LEASE_LOST,
        AttemptOutcome.SENT,
    ]


# --- right before the request ------------------------------------------------------------


def a_paused_worker(acme, general) -> tuple[Delivery, deliveries.Claimed]:
    delivery = only(notify([general]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    return delivery, claimed


def unchanged(delivery: Delivery) -> tuple[object, ...]:
    delivery.refresh_from_db()
    (attempt,) = attempts_of(delivery)
    return delivery.status, delivery.lease_token, attempt.finished_at, attempt.outcome


def test_a_worker_whose_lease_ran_out_before_the_request_sends_nothing(
    acme, general, receiver, clock, caplog
):
    delivery, claimed = a_paused_worker(acme, general)
    before = unchanged(delivery)
    clock.advance(seconds=deliveries.LEASE.total_seconds())

    assert deliveries.attempt(claimed) is None

    assert receiver.requests == []
    assert unchanged(delivery) == before
    assert f"delivery_not_sent_claim_lost: {delivery.pk} attempt 1" in caplog.text


def test_a_worker_whose_delivery_was_taken_over_sends_nothing(
    acme, general, receiver, clock, send
):
    delivery, claimed = a_paused_worker(acme, general)
    clock.advance(seconds=deliveries.LEASE.total_seconds())
    send(delivery)
    assert len(receiver.requests) == 1

    assert deliveries.attempt(claimed) is None

    assert len(receiver.requests) == 1


def test_the_task_records_nothing_when_the_claim_was_lost_before_the_request(
    acme, general, receiver, clock, monkeypatch
):
    delivery = only(notify([general]))
    monkeypatch.setattr(deliveries, "still_holds", lambda claimed: False)

    tasks.send_delivery(delivery.pk)

    delivery.refresh_from_db()
    (attempt,) = attempts_of(delivery)
    assert (delivery.status, attempt.finished_at) == (DeliveryStatus.SENDING, None)
    assert receiver.requests == []


def test_one_attempt_at_a_time_per_destination(acme, general, clock, send, published):
    first = only(notify([general]))
    second = only(notify([general], dedup_key="report:8"))
    deliveries.claim(acme, first.pk)

    send(second)

    assert second.status == DeliveryStatus.PENDING
    assert [(p.args, p.options.get("countdown")) for p in published] == [
        ((second.pk,), deliveries.AGAIN_IN_S)
    ]


def test_an_organization_sends_two_at_once_and_others_are_not_held_up(
    acme, globex, clock, send, published, receiver
):
    three = [webhook(f"d{n}", f"d{n}.example") for n in range(3)]
    waiting = [only(notify([d], dedup_key=f"report:{d.pk}")) for d in three]

    claims = [deliveries.claim(acme, d.pk) for d in waiting]

    assert [type(c) for c in claims[:2]] == [deliveries.Claimed] * 2
    assert claims[2] == deliveries.Refused.WAIT_PACING
    with globex:
        theirs = only(notify([webhook("general", "globex.example")]))
        send(theirs)
        assert theirs.status == DeliveryStatus.SENT


def test_past_the_hourly_limit_a_delivery_waits_for_a_slot(
    acme, general, clock, send, monkeypatch, receiver
):
    monkeypatch.setattr(limits, "limits_of", lambda org: Limits(deliveries_per_hour=2))
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=2)
    )
    for n in range(2):
        send(only(notify([general], dedup_key=f"report:{n}")))
        clock.advance(minutes=1)
    third = only(notify([general], dedup_key="report:3"))

    send(third)

    assert (third.status, third.attempts, third.last_error) == (
        DeliveryStatus.PENDING,
        0,
        "rate_limited",
    )
    assert third.next_attempt_at == START + timedelta(hours=1)


@pytest.fixture
def two_an_hour(monkeypatch):
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=2)
    )


def a_retry_whose_slot_is_past_its_window(general, oncall, receiver, clock, send):
    """Refused once, then the hour is full until 30 minutes after its window ends."""
    receiver.answer(GENERAL, httpx.Response(503), httpx.Response(200))
    delivery = only(notify([general]))
    send(delivery)
    send(only(notify([oncall], dedup_key="report:8")))
    due(delivery, clock)
    send(delivery)
    return delivery


def test_a_retry_waits_for_its_slot_past_its_window_and_is_sent(
    general, oncall, receiver, clock, send, published, two_an_hour
):
    delivery = a_retry_whose_slot_is_past_its_window(
        general, oncall, receiver, clock, send
    )

    slot = START + timedelta(hours=1)
    assert (delivery.status, delivery.last_error, delivery.next_attempt_at) == (
        DeliveryStatus.PENDING,
        "rate_limited",
        slot,
    )
    assert (published[-1].args, published[-1].options["eta"]) == ((delivery.pk,), slot)

    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_a_retry_refused_at_its_slot_past_its_window_ends(
    general, oncall, receiver, clock, send, two_an_hour
):
    delivery = a_retry_whose_slot_is_past_its_window(
        general, oncall, receiver, clock, send
    )
    receiver.answer(GENERAL, httpx.Response(503))

    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
        2,
    )


@pytest.mark.parametrize("tried_before", [0, 1])
def test_a_delivery_that_never_gets_a_slot_expires_at_its_age_limit(
    general, oncall, receiver, clock, send, two_an_hour, settings, tried_before
):
    """Others take every slot first, for as long as it waits."""
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 3
    receiver.answer(GENERAL, httpx.Response(503))
    delivery = only(notify([general]))
    for _ in range(tried_before):
        send(delivery)
    waited_until = []
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        for n in range(2):
            key = f"other:{clock.now.isoformat()}:{n}"
            send(only(notify([oncall], dedup_key=key, occurred_at=clock.now)))
        send(delivery)
        waited_until.append(clock.now)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
        tried_before,
    )
    limit = START + timedelta(hours=3)
    assert limit <= waited_until[-1] <= limit + timedelta(hours=1)


def test_a_message_for_a_delivery_already_ended_or_in_flight_does_nothing(
    acme, general, receiver, clock, send
):
    delivery = only(notify([general]))
    send(delivery)

    send(delivery)
    assert deliveries.claim(acme, delivery.pk) == deliveries.Refused.ENDED
    assert deliveries.claim(acme, 999_999) == deliveries.Refused.GONE
    assert len(receiver.requests) == 1


def test_nothing_is_sent_for_an_organization_no_longer_served(
    general, receiver, clock, send, monkeypatch
):
    from orgs import lookup

    monkeypatch.setattr(lookup, "serving", lambda schema: None)
    delivery = only(notify([general]))

    send(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    assert receiver.requests == []


# --- what is kept and logged -------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, text="internal t0ken s3cret"),
        httpx.Response(302, headers={"Location": "https://general.example/s3cret"}),
        httpx.ConnectError("could not reach https://general.example/hook/t0ken"),
    ],
)
def test_reasons_errors_and_logs_hold_no_url_token_secret_or_body(
    general, receiver, clock, send, caplog, answer
):
    caplog.set_level(logging.DEBUG)
    receiver.answer(GENERAL, answer)
    delivery = only(notify([general]))

    send_until_it_ends(delivery, send, clock)

    kept = [delivery.reason, delivery.last_error] + [
        a.error for a in attempts_of(delivery)
    ]
    logged = [r.getMessage() for r in caplog.records] + [
        json.dumps({k: str(v) for k, v in vars(r).items()}) for r in caplog.records
    ]
    for text in kept + logged:
        for secret in ("t0ken", "s3cret", "whsec_test", GENERAL, "internal"):
            assert secret not in text, text


def test_every_task_of_notifications_goes_to_the_deliveries_queue():
    route = app.amqp.router.route({}, "notifications.tasks.send_delivery")
    check = app.amqp.router.route({}, "monitors.tasks.run_check")

    assert route["queue"].name == "deliveries"
    assert check["queue"].name == app.conf.task_default_queue


def test_run_as_the_worker_in_globex_it_sends_globexs_only(
    acme, globex, receiver, clock, published, settings
):
    with globex:
        delivery = only(notify([webhook("general", "globex.example")]))
    mine = only(notify([webhook("general", GENERAL)]))

    as_the_worker(tasks.send_delivery, globex.schema_name, delivery.pk)

    assert [r.headers["Host"] for r in receiver.requests] == ["globex.example"]
    mine.refresh_from_db()
    assert mine.status == DeliveryStatus.PENDING


@pytest.mark.parametrize(
    "time_limit, lease_s",
    [
        (None, deliveries.attempt_time_limit_s("webhook") + 5),  # the task's own
        (deliveries.attempt_time_limit_s("email"), 75),  # a type it could not read
    ],
)
def test_the_lease_outlives_the_hard_limit_the_message_carries(
    acme, receiver, clock, monkeypatch, time_limit, lease_s
):
    """The worker kills the attempt at the message's limit, whatever the type says."""
    delivery = only(notify([webhook("general", GENERAL)]))
    leases = []

    def attempt(claimed):
        leases.append(Delivery.objects.get(pk=claimed.delivery.pk).lease_expires_at)
        return Outcome(AttemptOutcome.SENT, status_code=200), 1

    monkeypatch.setattr(deliveries, "attempt", attempt)

    as_the_worker(
        tasks.send_delivery, acme.schema_name, delivery.pk, time_limit=time_limit
    )

    assert leases == [START + timedelta(seconds=lease_s)]
    assert tasks.send_delivery.time_limit == deliveries.attempt_time_limit_s("webhook")


def test_an_attempt_may_take_each_of_its_network_steps_at_the_timeout(settings):
    """A webhook or Slack: connect, then the answer. A mail: 13 reads, each at most
    core.mail's 10 s, and the mail lock's wait."""
    assert deliveries.attempt_time_limit_s("webhook", 5) == 15
    assert deliveries.attempt_time_limit_s("slack", 5) == 15
    assert deliveries.attempt_time_limit_s("email", 5) == 70
    assert deliveries.attempt_time_limit_s("email", 30) == 135


def test_a_delivery_whose_type_cannot_be_read_gets_the_longest_limit(published):
    deliveries.queue([999_999])

    (message,) = published
    assert message.options["time_limit"] == deliveries.attempt_time_limit_s("email")


def test_no_update_of_a_delivery_writes_its_public_id():
    source = open(deliveries.__file__).read()

    assert "public_id=" not in source


def test_socket_errors_are_mapped(general, receiver, clock, send):
    receiver.answer(GENERAL, OSError("network unreachable"))
    delivery = only(notify([general]))

    send(delivery)

    assert delivery.last_error == "connection_error"


def test_ids_are_random(general):
    delivery = only(notify([general]))

    assert delivery.public_id.version == 4
    assert delivery.notification.public_id.version == 4
    assert isinstance(delivery.public_id, uuid.UUID)
