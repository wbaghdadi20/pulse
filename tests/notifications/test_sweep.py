"""The sweep (docs/adr/0062): every minute, in each organization, a delivery whose
queue message was lost is queued again, and the claim decides what its message does.
Times are the database's clock, pinned (`clock`); a lost message is one published and
never run."""

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import kombu.exceptions
import pytest
from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from monitors import status_page
from monitors.models import Incident
from notifications import deliveries, sweep, tasks
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    DestinationStatus,
    Notification,
    Reason,
)
from orgs.tenancy import current_schema
from tests.conftest import Published, as_the_worker, create_monitor
from tests.notifications.conftest import START, notify, webhook

pytestmark = pytest.mark.django_db

GENERAL = "general.example"
OVERDUE = timedelta(minutes=2, seconds=1)


@pytest.fixture
def general(acme):
    return webhook("general", GENERAL)


def only(notification: Notification) -> Delivery:
    (delivery,) = notification.deliveries.all()
    return delivery


def swept(published: list[Published]) -> list[int]:
    """The deliveries the sweep queued, in order; and forgets every message so far."""
    ids = [m.args[0] for m in published if m.task == tasks.send_delivery.name]
    published.clear()
    return ids


def attempts_of(delivery: Delivery) -> list[DeliveryAttempt]:
    return list(DeliveryAttempt.objects.filter(delivery=delivery).order_by("number"))


@pytest.fixture
def run_queued(
    published, clock, django_capture_on_commit_callbacks
) -> Callable[[], list[int]]:
    """Run every send_delivery message due on the pinned clock, and the due ones they
    queue, as the `deliveries` container would; what was run, in order. A message with
    a countdown or a later eta stays queued: the clock does not move."""

    def due(message: Published) -> bool:
        eta = message.options.get("eta")
        return not message.options.get("countdown") and (eta is None or eta <= clock())

    def run() -> list[int]:
        ran = []
        while ready := [m for m in published if due(m)]:
            message = ready[0]
            published.remove(message)
            if message.task != tasks.send_delivery.name:
                continue
            ran.append(message.args[0])
            with django_capture_on_commit_callbacks(execute=True):
                tasks.send_delivery(*message.args)
        return ran

    return run


def lost(published: list[Published]) -> None:
    """Redis loses every message queued so far."""
    published.clear()


# --- what the sweep picks -----------------------------------------------------------


def test_a_delivery_due_two_minutes_ago_and_never_sent_is_queued_and_sent(
    general, clock, published, receiver, send
):
    delivery = only(notify([general]))
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    assert sweep.sweep() == 1

    (message,) = published
    assert (message.task, message.args) == (tasks.send_delivery.name, (delivery.pk,))
    assert message.options["time_limit"] == deliveries.attempt_time_limit_s("webhook")
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 1)
    assert len(receiver.to(GENERAL)) == 1


def test_a_delivery_due_less_than_two_minutes_ago_is_left_to_its_message(
    general, clock, published
):
    only(notify([general]))
    lost(published)
    clock.advance(minutes=1, seconds=59)

    assert sweep.sweep() == 0
    assert published == []


def test_a_delivery_waiting_for_its_retry_is_not_queued(
    general, clock, published, receiver, send
):
    receiver.answer(GENERAL, httpx.Response(503))
    delivery = only(notify([general]))
    send(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    lost(published)
    clock.to(delivery.next_attempt_at + timedelta(minutes=1, seconds=59))

    assert sweep.sweep() == 0
    assert published == []


def test_a_delivery_waiting_behind_an_earlier_one_is_not_queued_the_earlier_one_is(
    general, clock, published
):
    first = only(notify([general], ordering_key="incident:1", closes=False))
    notify([general], dedup_key="report:8", ordering_key="incident:1", sequence=2)
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()

    assert swept(published) == [first.pk]


def test_a_delivery_whose_worker_died_is_taken_over_and_sent_once(
    acme, general, clock, published, receiver, send
):
    delivery = only(notify([general]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    lost(published)
    clock.advance(seconds=deliveries.LEASE.total_seconds() - 1)
    assert sweep.sweep() == 0, "its lease is still live"

    clock.advance(seconds=1)
    assert sweep.sweep() == 1

    assert swept(published) == [delivery.pk]
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)
    first, second = attempts_of(delivery)
    assert (first.outcome, second.outcome) == (
        AttemptOutcome.LEASE_LOST,
        AttemptOutcome.SENT,
    )
    assert len(receiver.requests) == 1


def test_a_delivery_whose_worker_died_after_sending_is_sent_twice_with_one_id(
    acme, general, clock, published, receiver, run_queued
):
    delivery = only(notify([general]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    lost(published)
    deliveries.attempt(claimed)  # the receiver has it; the worker dies before record

    clock.advance(seconds=deliveries.LEASE.total_seconds())
    sweep.sweep()
    assert run_queued() == [delivery.pk]

    ids = [r.headers["webhook-id"] for r in receiver.to(GENERAL)]
    assert ids == [str(delivery.public_id)] * 2
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENT
    assert [a.outcome for a in attempts_of(delivery)] == [
        AttemptOutcome.LEASE_LOST,
        AttemptOutcome.SENT,
    ]


def test_overdue_deliveries_come_before_lost_leases_and_each_kind_oldest_first(
    acme, general, clock, published
):
    other = webhook("other", "other.example")
    sending = only(notify([other], dedup_key="report:1"))
    assert isinstance(deliveries.claim(acme, sending.pk), deliveries.Claimed)
    older = only(notify([general], dedup_key="report:2"))
    clock.advance(seconds=1)
    newer = only(notify([general], dedup_key="report:3"))
    lost(published)
    clock.advance(seconds=deliveries.LEASE.total_seconds() + 120)

    sweep.sweep()

    assert swept(published) == [older.pk, newer.pk, sending.pk]


def test_at_most_a_batch_of_each_kind_is_queued_per_run_the_oldest_first(
    general, clock, published, monkeypatch
):
    monkeypatch.setattr(sweep, "BATCH", 2)
    made = []
    for n in range(5):
        made.append(only(notify([general], dedup_key=f"report:{n}")).pk)
        clock.advance(seconds=1)
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()
    assert swept(published) == made[:2]
    sweep.sweep()
    assert swept(published) == made[:2], "not sent yet: queued again"


def test_nothing_ended_or_in_flight_is_queued(
    acme, general, clock, published, receiver, send
):
    sent = only(notify([general], dedup_key="report:1"))
    send(sent)
    in_flight = only(notify([general], dedup_key="report:2"))
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())
    assert isinstance(deliveries.claim(acme, in_flight.pk), deliveries.Claimed)

    assert sweep.sweep() == 0


# --- what the claim makes of a swept message ------------------------------------------


def test_a_delivery_past_the_age_limit_expires_unsent_and_the_next_one_is_sent(
    general, clock, published, receiver, run_queued
):
    old = START - timedelta(hours=49)
    opened = only(
        notify([general], ordering_key="incident:1", closes=False, occurred_at=old)
    )
    resolved = only(
        notify([general], dedup_key="report:8", ordering_key="incident:1", sequence=2)
    )
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()
    assert run_queued() == [opened.pk, resolved.pk]

    opened.refresh_from_db()
    resolved.refresh_from_db()
    assert (opened.status, opened.reason) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
    )
    assert attempts_of(opened) == []
    assert resolved.status == DeliveryStatus.SENT
    assert len(receiver.requests) == 1


def test_a_raised_age_limit_applies_to_deliveries_already_waiting(
    general, clock, published, receiver, settings, send
):
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 72
    delivery = only(notify([general], occurred_at=START - timedelta(hours=50)))
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()

    assert swept(published) == [delivery.pk]
    send(delivery)
    assert delivery.status == DeliveryStatus.SENT


def test_a_delivery_at_a_destination_switched_off_since_is_skipped(
    general, clock, published, send
):
    """Its producer committed after the switch-off skipped the pending ones."""
    delivery = only(notify([general]))
    general.status = DestinationStatus.INACTIVE
    general.save(update_fields=["status"])
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()

    assert swept(published) == [delivery.pk]
    send(delivery)
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_INACTIVE,
    )


def messages_for(published: list[Published], delivery: Delivery) -> list[Published]:
    return [
        m
        for m in published
        if m.task == tasks.send_delivery.name and m.args == (delivery.pk,)
    ]


@pytest.mark.parametrize("held_by", ["its destination", "its organization"])
def test_a_paced_delivery_keeps_one_message_however_many_sweeps(
    acme, general, clock, published, send, held_by
):
    """Refused for pacing, its message comes again every AGAIN_IN_S, and no sweep
    queues a second one beside it."""
    paced = only(notify([general], dedup_key="report:0"))
    clock.advance(minutes=3)
    elsewhere = [webhook(f"d{n}", f"d{n}.example") for n in range(2)]
    busy = [general] if held_by == "its destination" else elsewhere
    for n, destination in enumerate(busy):
        in_flight = only(notify([destination], dedup_key=f"report:{n + 1}"))
        assert isinstance(deliveries.claim(acme, in_flight.pk), deliveries.Claimed)
    published.clear()
    send(paced)

    for _ in range(2):
        sweep.sweep()
        clock.advance(seconds=deliveries.AGAIN_IN_S)
        for message in messages_for(published, paced):
            published.remove(message)
            send(paced)

    assert paced.status == DeliveryStatus.PENDING
    assert len(messages_for(published, paced)) == 1


def test_two_sweeps_queue_twice_and_the_receiver_gets_it_once(
    general, clock, published, receiver, run_queued
):
    delivery = only(notify([general]))
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    sweep.sweep()
    sweep.sweep()
    assert run_queued() == [delivery.pk, delivery.pk]

    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 1)
    assert len(receiver.requests) == 1


def test_after_redis_loses_every_message_the_sweep_recovers_all_the_work(
    acme, general, clock, published, receiver, run_queued
):
    waiting = [only(notify([general], dedup_key=f"report:{n}")) for n in range(3)]
    other = webhook("other", "other.example")
    oncall = webhook("on-call", "oncall.example")
    mid_attempt = [
        only(notify([d], dedup_key=f"report:{d.name}")) for d in (other, oncall)
    ]
    for delivery in mid_attempt:
        assert isinstance(deliveries.claim(acme, delivery.pk), deliveries.Claimed)
    lost(published)
    clock.advance(seconds=deliveries.LEASE.total_seconds() + 120)

    sweep.sweep()
    run_queued()

    for delivery in waiting + mid_attempt:
        delivery.refresh_from_db()
        assert delivery.status == DeliveryStatus.SENT, delivery.pk
    for delivery in mid_attempt:
        assert attempts_of(delivery)[0].outcome == AttemptOutcome.LEASE_LOST
    ids = [r.headers["webhook-id"] for r in receiver.requests]
    assert len(ids) == len(set(ids)) == 5


# --- an outage of the broker --------------------------------------------------------


@pytest.fixture
def broker(monkeypatch) -> Callable[[bool], None]:
    """broker(False): every publish of a delivery raises, as kombu does when Redis
    refuses; broker(True): back."""
    real = tasks.send_delivery.apply_async

    def down(*args: Any, **kwargs: Any) -> None:
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    def switch(up: bool) -> None:
        monkeypatch.setattr(tasks.send_delivery, "apply_async", real if up else down)

    return switch


def test_an_incident_opened_while_the_broker_is_down_answers_and_the_sweep_sends_after(
    api,
    clock,
    broker,
    published,
    receiver,
    run_queued,
    caplog,
    django_capture_on_commit_callbacks,
):
    clock.to(timezone.now())
    webhook("general", GENERAL)
    monitor = create_monitor(is_public=True)
    cache.set(status_page.cache_key(), "the page before the incident")
    broker(False)

    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(f"/monitors/{monitor.pk}/incidents/", {}, format="json")

    assert response.status_code == 201
    assert Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).exists()
    delivery = Delivery.objects.get()
    assert delivery.status == DeliveryStatus.PENDING
    assert published == []
    assert cache.get(status_page.cache_key()) is None
    assert [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("delivery_publish_failed")
    ] == [f"delivery_publish_failed: {delivery.pk}, 1 not queued"]

    broker(True)
    clock.advance(seconds=OVERDUE.total_seconds())
    assert sweep.sweep() == 1
    run_queued()

    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.SENT
    assert len(receiver.to(GENERAL)) == 1


@pytest.mark.parametrize(
    ("answer", "tried_at_minute_1", "never_tried"),
    [
        (200, DeliveryStatus.SENT, DeliveryStatus.SENT),
        (503, DeliveryStatus.FAILED, DeliveryStatus.PENDING),
    ],
)
def test_a_broker_down_past_the_retry_window_ends_nothing_without_an_attempt(
    acme,
    clock,
    published,
    receiver,
    run_queued,
    send,
    answer,
    tried_at_minute_1,
    never_tried,
):
    """Down from minute 0 to 45, the window 30 minutes from a cycle's first attempt
    (ADR 0054): the one tried at minute 1 is past it at its next attempt; the one
    never tried starts its window at minute 46."""
    tried, untried, aged = (
        webhook(name, f"{name}.example") for name in ("tried", "untried", "aged")
    )
    receiver.answer("tried.example", httpx.Response(503), httpx.Response(answer))
    receiver.answer("untried.example", httpx.Response(answer))
    clock.advance(minutes=1)
    first = only(notify([tried], dedup_key="report:1"))
    send(first)
    second = only(notify([untried], dedup_key="report:2"))
    third = only(
        notify([aged], dedup_key="report:3", occurred_at=START - timedelta(hours=48))
    )
    lost(published)  # the broker went down before any message was taken

    clock.to(START + timedelta(minutes=46))
    sweep.sweep()
    run_queued()

    for delivery in (first, second, third):
        delivery.refresh_from_db()
    assert first.status == tried_at_minute_1
    if tried_at_minute_1 == DeliveryStatus.FAILED:
        assert first.reason == Reason.RETRY_WINDOW_ENDED
    assert len(attempts_of(first)) == 2
    assert second.status == never_tried
    assert len(attempts_of(second)) == 1
    assert second.cycle_started_at == START + timedelta(minutes=46)
    assert (third.status, third.reason) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
    )
    assert attempts_of(third) == []


def test_a_sweep_whose_publish_fails_counts_only_what_it_queued(
    general, clock, published, monkeypatch
):
    for n in range(3):
        notify([general], dedup_key=f"report:{n}")
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())
    real = tasks.send_delivery.apply_async

    def the_second_fails(*args: Any, **kwargs: Any) -> Any:
        if published:
            raise kombu.exceptions.OperationalError("Error 111 connecting to redis")
        return real(*args, **kwargs)

    monkeypatch.setattr(tasks.send_delivery, "apply_async", the_second_fails)

    assert sweep.sweep() == 1
    assert len(published) == 1


# --- organizations ----------------------------------------------------------------


def overdue_in(org) -> Delivery:
    with org:
        return only(notify([webhook("general", GENERAL)]))


@pytest.mark.starts_in_public
def test_each_organization_is_swept_and_its_messages_name_its_schema(
    acme, globex, clock, published, receiver
):
    in_acme, in_globex = overdue_in(acme), overdue_in(globex)
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())

    result = as_the_worker(tasks.sweep_deliveries, "public")

    assert result.retval == 2
    assert sorted((m.schema, m.args) for m in published) == sorted(
        [(acme.schema_name, (in_acme.pk,)), (globex.schema_name, (in_globex.pk,))]
    )
    (for_globex,) = [m for m in published if m.schema == globex.schema_name]
    as_the_worker(tasks.send_delivery, globex.schema_name, *for_globex.args)
    with globex:
        assert Delivery.objects.get().status == DeliveryStatus.SENT
    with acme:
        assert Delivery.objects.get().status == DeliveryStatus.PENDING
    assert current_schema() == "public"


@pytest.mark.starts_in_public
def test_one_organization_failing_does_not_stop_the_others(
    acme, globex, clock, published, monkeypatch, caplog
):
    overdue_in(acme)
    in_globex = overdue_in(globex)
    lost(published)
    clock.advance(seconds=OVERDUE.total_seconds())
    real = sweep.overdue_heads

    def fails_in_acme(now):
        if current_schema() == acme.schema_name:
            raise RuntimeError("acme's sweep fails")
        return real(now)

    monkeypatch.setattr(sweep, "overdue_heads", fails_in_acme)

    result = as_the_worker(tasks.sweep_deliveries, "public")

    assert "sweep_deliveries failed in acme" in str(result.retval.exception)
    assert [(m.schema, m.args) for m in published] == [
        (globex.schema_name, (in_globex.pk,))
    ]
    (line,) = [r for r in caplog.records if r.name == "orgs.tenancy"]
    assert line.getMessage().startswith("sweep_deliveries failed in acme")


# --- its cost and its log -----------------------------------------------------------


@pytest.mark.parametrize("count", [1, 50])
def test_a_sweep_that_finds_work_takes_five_queries_however_much(
    general, published, count, django_assert_num_queries
):
    for n in range(count):
        notify([general], dedup_key=f"report:{n}")
    lost(published)
    Delivery.objects.update(next_attempt_at=F("next_attempt_at") - OVERDUE)

    with django_assert_num_queries(5):
        assert sweep.sweep() == count


def test_a_sweep_that_finds_nothing_takes_four_queries_and_writes_nothing(
    general, published
):
    only(notify([general]))
    lost(published)

    with CaptureQueriesContext(connection) as queries:
        assert sweep.sweep() == 0

    assert len(queries) == 4
    assert all(q["sql"].lstrip().startswith("SELECT") for q in queries)
    assert published == []


def test_queueing_what_was_lost_only_reads(acme, general, clock, published):
    only(notify([general], dedup_key="report:1"))
    sending = only(notify([webhook("other", "other.example")], dedup_key="report:2"))
    assert isinstance(deliveries.claim(acme, sending.pk), deliveries.Claimed)
    lost(published)
    clock.advance(seconds=deliveries.LEASE.total_seconds() + 120)

    with CaptureQueriesContext(connection) as queries:
        assert sweep.sweep() == 2

    assert all(q["sql"].lstrip().startswith("SELECT") for q in queries)


def test_a_sweep_logs_one_line_with_its_counts_and_no_address(
    acme, general, clock, published, caplog
):
    caplog.set_level(logging.INFO, logger="notifications.sweep")
    only(notify([general], dedup_key="report:1"))
    sending = only(notify([webhook("other", "other.example")], dedup_key="report:2"))
    assert isinstance(deliveries.claim(acme, sending.pk), deliveries.Claimed)
    lost(published)
    caplog.clear()
    clock.advance(seconds=deliveries.LEASE.total_seconds() + 120)

    sweep.sweep()

    (line,) = [r for r in caplog.records if r.name == "notifications.sweep"]
    assert line.levelno == logging.INFO
    assert line.getMessage() == "deliveries_swept: 1 overdue, 1 lease expired"
    assert (line.overdue, line.lease_expired) == (1, 1)
    assert isinstance(line.duration_ms, int)
    everything = " ".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    for secret in ("t0ken", "s3cret", GENERAL, "other.example"):
        assert secret not in everything


def test_a_sweep_that_finds_nothing_logs_nothing(general, clock, published, caplog):
    caplog.set_level(logging.DEBUG, logger="notifications.sweep")

    sweep.sweep()

    assert [r for r in caplog.records if r.name == "notifications.sweep"] == []


# --- the schedule -------------------------------------------------------------------


def test_beat_sweeps_every_minute_and_drops_a_sweep_that_waited_a_minute(settings):
    entry = settings.CELERY_BEAT_SCHEDULE["sweep-deliveries"]

    assert entry["task"] == tasks.sweep_deliveries.name
    assert entry["schedule"] == 60.0
    assert entry["options"] == {"expires": 60.0}
    assert tasks.sweep_deliveries.time_limit == sweep.SWEEP_TIME_LIMIT_S == 60
    assert tasks.sweep_deliveries.soft_time_limit is None


def test_the_sweep_runs_on_the_deliveries_queue():
    from config.celery import app

    route = app.amqp.router.route({}, tasks.sweep_deliveries.name)

    assert route["queue"].name == "deliveries"
