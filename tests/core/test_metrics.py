"""GET /metrics: Pulse in numbers, for its operator (docs/adr/0066-metrics.md).

Times are set on the rows, relative to the database clock; nothing sleeps.
"""

import fcntl
import itertools
import logging
import re
import socket
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

import pytest
import redis
from django.conf import settings as django_settings
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from core import backup_status, metrics, pipeline
from core.backup_status import BackupStatus, Copies
from core.db import database_clock
from core.models import MailKind, MailResult, OutgoingMail
from monitors.models import Check, CheckOutcome, Incident, Monitor
from monitors.state import State, state_of
from notifications import services
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationType,
    Reason,
)
from orgs import services as services_of_orgs
from orgs.tenancy import current_schema
from tests.conftest import create_destination, create_monitor

pytestmark = pytest.mark.django_db

TOKEN = "m" * 32
read_queues = metrics._queues
real_ping = pipeline.ping
# In the three visits together: scheduler, delivering and the totals.
STATEMENTS_EACH = 15
NAMES = (f"named by a customer {n}" for n in itertools.count())
LINE = re.compile(r"(?P<name>[a-z_]+)(\{(?P<labels>[^}]*)\})? (?P<value>\d+(\.\d+)?)")


@pytest.fixture(autouse=True)
def forgotten(monkeypatch, tmp_path) -> Iterator[None]:
    """Nothing kept by an earlier test, no scrape under way in another process of the
    suite; Redis answers, with nothing queued."""
    monkeypatch.setattr(metrics, "LOCKED", tmp_path / "lock")
    metrics.LOCKED.touch()
    pipeline.forget()
    metrics.forget()
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    monkeypatch.setattr(metrics, "_queues", dict)
    yield
    pipeline.forget()
    metrics.forget()


def figures() -> dict[str, float]:
    """What /metrics says now, computed again: {'name{label="value"}': value}."""
    metrics.forget()
    pipeline.forget()
    read: dict[str, float] = {}
    for line in metrics.exposition().splitlines():
        if line.startswith("#"):
            continue
        assert LINE.fullmatch(line), line
        named, value = line.rsplit(" ", 1)
        assert named not in read, f"{named} twice"
        read[named] = float(value)
    return read


def of(metric: str, read: dict[str, float]) -> dict[str, float]:
    """One metric's series that are not 0, by their labels' values."""
    return {
        "/".join(re.findall(r'"([^"]*)"', named)): value
        for named, value in read.items()
        if named.split("{")[0] == metric and value
    }


def monitor(
    *,
    checked_ago_s: float | None = 10,
    due_in_s: float = 30,
    age_s: float = 86_400,
    interval_s: int = 60,
    **fields: Any,
) -> Monitor:
    now = database_clock()
    made = create_monitor(None, name=next(NAMES), interval_s=interval_s, timeout_s=5)
    Monitor.objects.filter(pk=made.pk).update(
        last_checked_at=None
        if checked_ago_s is None
        else now - timedelta(seconds=checked_ago_s),
        next_check_at=now + timedelta(seconds=due_in_s),
        created_at=now - timedelta(seconds=age_s),
        **fields,
    )
    made.refresh_from_db()
    return made


def destination(kind: str = DestinationType.WEBHOOK) -> Destination:
    """Of this kind, with an address of its own."""
    made = create_destination(name=next(NAMES))
    if kind == DestinationType.EMAIL:
        Destination.objects.filter(pk=made.pk).update(
            type=kind,
            config={"to": "alice@example.com"},
            credentials_ciphertext=None,
            key_id="",
        )
    else:
        Destination.objects.filter(pk=made.pk).update(type=kind)
    return made


def delivery(
    to: Destination,
    *,
    due_ago_s: float = 0,
    created_ago: timedelta = timedelta(0),
    ordering_key: str | None = None,
    sequence: int = 1,
    **fields: Any,
) -> Delivery:
    """A pending delivery, due `due_ago_s` seconds ago."""
    now = database_clock()
    notification = services.notify(
        kind="report.ready",
        payload={"body": {}, "line": "Report ready."},
        destination_ids=[to.pk],
        dedup_key=next(NAMES),
        occurred_at=now,
        ordering_key=ordering_key or next(NAMES),
        sequence=sequence,
    )
    made = Delivery.objects.get(notification=notification)
    Delivery.objects.filter(pk=made.pk).update(
        next_attempt_at=now - timedelta(seconds=due_ago_s),
        created_at=now - created_ago,
        **fields,
    )
    return made


def attempt(
    of_delivery: Delivery, outcome: str | None, *, ago: timedelta, number: int = 1
) -> None:
    started = database_clock() - ago
    DeliveryAttempt.objects.create(
        delivery=of_delivery,
        number=number,
        started_at=started,
        finished_at=None if outcome is None else started,
        outcome=outcome,
    )


def failed(to: Destination, reason: str, *, ago: timedelta) -> None:
    """A delivery that failed at its second attempt, `ago`."""
    ended = delivery(to, status=DeliveryStatus.FAILED, reason=reason, attempts=2)
    attempt(ended, AttemptOutcome.ERROR, ago=ago + timedelta(minutes=5))
    attempt(ended, AttemptOutcome.REJECTED, ago=ago, number=2)


# --- who may read them --------------------------------------------------------------


@pytest.mark.parametrize(
    "sent",
    [
        None,
        "",
        "Bearer",
        "Bearer wrong",
        f"Basic {TOKEN}",
        TOKEN,
        f"Bearer {TOKEN} ",
        "Bearer é",
    ],
)
def test_only_the_metrics_token_opens_them(anon, settings, sent):
    settings.PULSE_METRICS_TOKEN = TOKEN
    if sent is not None:
        anon.credentials(HTTP_AUTHORIZATION=sent)

    response = anon.get("/metrics")

    assert response.status_code == 401
    assert response.json() == {"detail": "Missing or wrong metrics token."}
    assert response["WWW-Authenticate"] == "Bearer"


def test_a_members_own_token_does_not_open_them(api, settings):
    settings.PULSE_METRICS_TOKEN = TOKEN

    assert api.get("/metrics").status_code == 401


def test_with_no_token_set_there_is_no_such_page(anon, settings):
    settings.PULSE_METRICS_TOKEN = ""
    anon.credentials(HTTP_AUTHORIZATION="Bearer ")

    response, unknown = anon.get("/metrics"), anon.get("/no-such-page")

    assert response.status_code == 404
    assert response.content == unknown.content


def test_the_holder_gets_prometheus_text_that_nothing_keeps(anon, settings, caplog):
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    with caplog.at_level(logging.DEBUG):
        response = anon.get("/metrics")

    assert response.status_code == 200
    assert response["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert response["Cache-Control"] == "no-store"
    assert b"pulse_check_lag_seconds 0\n" in response.content
    assert TOKEN not in caplog.text


def test_each_metric_is_introduced_once_before_its_lines():
    lines = metrics.exposition().splitlines()

    assert metrics.exposition().endswith("\n")
    names = [line.split()[2] for line in lines if line.startswith("# TYPE")]
    assert len(names) == len(set(names))
    current = ""
    for line in lines:
        if line.startswith("# TYPE"):
            current = line.split()[2]
            assert line == f"# TYPE {current} gauge"
        elif not line.startswith("#"):
            assert re.split(r"[{ ]", line)[0] == current


def test_nothing_an_organization_wrote_is_in_them(acme, globex):
    """Names, slugs, addresses and hosts stay out, whatever failed."""
    for org in (acme, globex):
        with org:
            monitor(checked_ago_s=900)
            for kind in DestinationType.values:
                failed(destination(kind), Reason.RECEIVER_REFUSED, ago=timedelta(0))
            delivery(destination(), due_ago_s=600)
    OutgoingMail.objects.create(
        kind=MailKind.ALERT,
        organization=acme,
        recipient_domain="customer.example",
        result=MailResult.SENT,
    )

    text = metrics.exposition()

    for written in ("acme", "globex", "org_", "named by", "example", "alice", "hooks"):
        assert written not in text


# --- checks -------------------------------------------------------------------------


def test_with_no_monitor_and_no_delivery_the_totals_are_0():
    read = figures()

    assert read["pulse_scheduler_lag_seconds"] == 0
    assert read["pulse_check_lag_seconds"] == 0
    assert read["pulse_missing_checks"] == 0
    assert read["pulse_oldest_unsent_delivery_seconds"] == 0
    assert read['pulse_monitors{state="unknown"}'] == 0
    assert read['pulse_deliveries{state="failed"}'] == 0
    assert read['pulse_delivery_attempts{type="slack",outcome="failed"}'] == 0


def test_check_lag_is_the_longest_past_a_results_time_in_any_organization(globex):
    """Results stopped for two intervals: due one interval after the last."""
    monitor(checked_ago_s=90, interval_s=60)
    with globex:
        monitor(checked_ago_s=180 + 20, interval_s=60)

    assert figures()["pulse_check_lag_seconds"] == pytest.approx(140, abs=2)


def test_a_stopped_scheduler_raises_both_lags():
    """The monitor is not claimed either: /ready/pipeline's `checking` leaves it out,
    these numbers do not."""
    monitor(checked_ago_s=360, due_in_s=-300, interval_s=60)

    read = figures()

    assert read["pulse_scheduler_lag_seconds"] == pytest.approx(300, abs=2)
    assert read["pulse_check_lag_seconds"] == pytest.approx(300, abs=2)
    assert read["pulse_missing_checks"] == 1


def test_a_monitor_never_checked_is_late_from_one_interval_after_its_start():
    monitor(checked_ago_s=None, age_s=600, interval_s=60)

    read = figures()

    assert read["pulse_check_lag_seconds"] == pytest.approx(540, abs=2)
    assert read["pulse_missing_checks"] == 1


def test_a_restored_monitor_is_late_from_its_restore_not_from_its_deletion():
    now = database_clock()
    monitor(checked_ago_s=864_000, restored_at=now - timedelta(seconds=200))

    assert figures()["pulse_check_lag_seconds"] == pytest.approx(140, abs=2)


def test_monitors_nobody_expects_a_result_from_are_not_late():
    monitor(checked_ago_s=None, age_s=100)
    in_a_window = database_clock() + timedelta(hours=1)
    monitor(checked_ago_s=900, maintenance_until=in_a_window)

    read = figures()

    assert read["pulse_check_lag_seconds"] == 0
    assert read["pulse_missing_checks"] == 0


def test_each_state_is_counted_across_organizations(globex):
    down, slow = monitor(), monitor()
    now = database_clock()
    for of_monitor, kind in (
        (down, Incident.Kind.AVAILABILITY),
        (down, Incident.Kind.LATENCY),
        (slow, Incident.Kind.LATENCY),
    ):
        Incident.objects.create(monitor=of_monitor, kind=kind, opened_at=now)
    monitor(maintenance_until=now + timedelta(hours=1))
    monitor(checked_ago_s=900)
    monitor()
    with globex:
        monitor()

    assert of("pulse_monitors", figures()) == {
        "up": 2,
        "degraded": 1,
        "down": 1,
        "maintenance": 1,
        "unknown": 1,
    }


@pytest.mark.parametrize("checked_ago_s", [None, 10, 179, 181, 900])
@pytest.mark.parametrize("in_maintenance", [False, True])
@pytest.mark.parametrize(
    "kinds",
    [(), (Incident.Kind.AVAILABILITY,), (Incident.Kind.LATENCY,), tuple(Incident.Kind)],
)
def test_the_state_counted_is_the_one_users_see(checked_ago_s, in_maintenance, kinds):
    now = database_clock()
    until = now + timedelta(hours=1) if in_maintenance else None
    made = monitor(checked_ago_s=checked_ago_s, maintenance_until=until)
    for kind in kinds:
        Incident.objects.create(monitor=made, kind=kind, opened_at=now)

    shown = state_of(made, kinds, now).state

    assert of("pulse_monitors", figures()) == {shown: 1}
    assert shown in State.values


def test_a_resolved_incident_no_longer_counts():
    now = database_clock()
    Incident.objects.create(
        monitor=monitor(),
        opened_at=now - timedelta(hours=1),
        resolved_at=now,
    )

    assert of("pulse_monitors", figures()) == {"up": 1}


def test_invalid_checks_of_the_last_15_minutes_are_counted(globex):
    def checked(of_monitor: Monitor, outcome: str, ago_min: float) -> None:
        Check.objects.create(
            monitor=of_monitor,
            outcome=outcome,
            latency_ms=1,
            checked_at=database_clock() - timedelta(minutes=ago_min),
        )

    first, second = monitor(), monitor()
    checked(first, CheckOutcome.INVALID, 1)
    checked(first, CheckOutcome.INVALID, 14)
    checked(first, CheckOutcome.INVALID, 16)
    checked(first, CheckOutcome.DOWN, 1)
    checked(second, CheckOutcome.INVALID, 1)
    with globex:
        checked(monitor(), CheckOutcome.INVALID, 1)

    assert figures()["pulse_invalid_checks"] == 4


# --- alerts and mail ----------------------------------------------------------------


def test_unsent_deliveries_are_counted_by_state_a_day_past_their_age_limit(
    globex, settings
):
    """An alert expires at PULSE_DELIVERY_MAX_AGE_HOURS: a window no longer than that
    would never show one that did."""
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 48
    to = destination()
    delivery(to)
    delivery(to, status=DeliveryStatus.SENT, sent_at=database_clock())
    old: dict[str, Any] = {
        "status": DeliveryStatus.EXPIRED,
        "reason": Reason.NOT_SENT_IN_TIME,
    }
    delivery(to, created_ago=timedelta(hours=49), **old)
    delivery(to, created_ago=timedelta(hours=71), **old)
    delivery(to, created_ago=timedelta(hours=73), **old)
    failed(to, Reason.RECEIVER_REFUSED, ago=timedelta(0))
    with globex:
        delivery(destination())

    assert of("pulse_deliveries", figures()) == {
        "pending": 2,
        "failed": 1,
        "expired": 2,
    }


def test_the_oldest_unsent_delivery_counts_from_when_it_was_due(globex):
    """Not from its creation: one sent again by hand days later is not days late."""
    delivery(destination(), due_ago_s=60, created_ago=timedelta(days=3))
    delivery(destination(), due_ago_s=-600)
    with globex:
        delivery(destination(), due_ago_s=400)

    read = figures()["pulse_oldest_unsent_delivery_seconds"]

    assert read == pytest.approx(400, abs=2)


def test_a_delivery_waiting_behind_a_retrying_one_is_not_overdue():
    to = destination()
    delivery(to, due_ago_s=-120, ordering_key="incident:1", sequence=1)
    delivery(to, due_ago_s=900, ordering_key="incident:1", sequence=2)

    assert figures()["pulse_oldest_unsent_delivery_seconds"] == 0


def test_a_delivery_whose_process_died_is_due_again_from_its_leases_end():
    now = database_clock()
    delivery(
        destination(),
        due_ago_s=900,
        status=DeliveryStatus.SENDING,
        lease_token=uuid.uuid4(),
        lease_expires_at=now - timedelta(seconds=90),
    )
    delivery(
        destination(),
        due_ago_s=900,
        status=DeliveryStatus.SENDING,
        lease_token=uuid.uuid4(),
        lease_expires_at=now + timedelta(seconds=90),
    )

    read = figures()["pulse_oldest_unsent_delivery_seconds"]

    assert read == pytest.approx(90, abs=2)


def test_failures_of_the_last_hour_are_counted_by_type_and_reason_over_everyone(globex):
    webhook, email = destination(), destination(DestinationType.EMAIL)
    failed(webhook, Reason.RECEIVER_REFUSED, ago=timedelta(minutes=5))
    failed(webhook, Reason.RECEIVER_REFUSED, ago=timedelta(minutes=70))
    failed(email, Reason.EMAIL_REJECTED, ago=timedelta(minutes=55))
    with globex:
        failed(destination(), Reason.RECEIVER_REFUSED, ago=timedelta(minutes=30))

    assert of("pulse_delivery_failures", figures()) == {
        "webhook/receiver_refused": 2,
        "email/email_rejected": 1,
    }


def test_attempts_of_the_last_15_minutes_are_ok_or_failed(globex):
    to = delivery(destination())
    minute = timedelta(minutes=1)
    outcomes = [*AttemptOutcome.values, None]
    for number, outcome in enumerate(outcomes, start=1):
        attempt(to, outcome, ago=minute, number=number)
    attempt(to, AttemptOutcome.SENT, ago=16 * minute, number=99)
    with globex:
        slack = delivery(destination(DestinationType.SLACK))
        attempt(slack, AttemptOutcome.SENT, ago=minute)

    assert of("pulse_delivery_attempts", figures()) == {
        "webhook/ok": 1,
        "webhook/failed": len(AttemptOutcome.values) - 1,
        "slack/ok": 1,
    }


def test_mail_of_the_last_hour_is_counted_by_kind_and_result():
    def mailed(kind: str, result: str, ago_min: float = 1) -> None:
        OutgoingMail.objects.create(
            kind=kind,
            recipient_domain="example.com",
            result=result,
            created_at=database_clock() - timedelta(minutes=ago_min),
        )

    mailed(MailKind.INVITE, MailResult.SENT)
    mailed(MailKind.INVITE, MailResult.SENT, ago_min=59)
    mailed(MailKind.INVITE, MailResult.SENT, ago_min=61)
    mailed(MailKind.PASSWORD_RESET, MailResult.UNAVAILABLE)

    assert of("pulse_outgoing_mail", figures()) == {
        "invite/sent": 2,
        "password_reset/unavailable": 1,
    }


# --- Redis, the signals, backups, sizes ---------------------------------------------


def test_each_queue_has_its_length(redis_db, settings, monkeypatch):
    monkeypatch.setattr(metrics, "_queues", read_queues)
    broker = urlsplit(settings.PULSE_REDIS_URL)._replace(path="/15")
    settings.CELERY_BROKER_URL = broker.geturl()
    redis_db.rpush("celery", "a", "b", "c")
    redis_db.rpush("deliveries", "a")

    read = figures()

    assert read['pulse_queue_length{queue="celery"}'] == 3
    assert read['pulse_queue_length{queue="scheduler"}'] == 0
    assert read['pulse_queue_length{queue="deliveries"}'] == 1


def test_every_queue_tasks_are_sent_to_is_measured():
    routed = {route["queue"] for route in django_settings.CELERY_TASK_ROUTES.values()}

    assert set(metrics.QUEUES) == routed | {"celery"}


def test_without_redis_the_queues_are_absent_and_the_rest_answers(monkeypatch):
    def refused(url: str) -> None:
        raise redis.ConnectionError("Error 111 connecting to redis:6379.")

    monkeypatch.setattr(pipeline, "ping", refused)
    monitor()

    read = figures()

    assert read["pulse_redis_up"] == 0
    assert read['pulse_ready{signal="redis"}'] == 0
    assert not of("pulse_queue_length", read)
    assert of("pulse_monitors", read) == {"up": 1}


def test_each_signal_of_the_pipeline_is_1_or_0():
    monitor(due_in_s=-120)

    read = figures()

    assert {name for name in read if name.startswith("pulse_ready")} == {
        f'pulse_ready{{signal="{name}"}}' for name in pipeline.SIGNALS
    }
    assert read['pulse_ready{signal="scheduler"}'] == 0
    assert read['pulse_ready{signal="delivering"}'] == 1
    assert read["pulse_redis_up"] == 1


def backup_figures(monkeypatch, status: BackupStatus | None) -> dict[str, float]:
    monkeypatch.setattr(backup_status, "read", lambda: status)
    return {
        name.removeprefix("pulse_backup_"): value
        for name, value in figures().items()
        if name.startswith("pulse_backup_")
    }


def test_the_backups_times_come_from_the_status_file(monkeypatch):
    hour_ago = int(time.time()) - 3600
    good = Copies(last_good_at=hour_ago, failing_since=None)
    failing = Copies(last_good_at=hour_ago, failing_since=hour_ago + 60)

    assert backup_figures(monkeypatch, BackupStatus(dumps=good, offsite=failing)) == {
        "last_success_timestamp_seconds": hour_ago,
        "failing": 0,
        "offsite_last_success_timestamp_seconds": hour_ago,
        "offsite_failing": 1,
        "offsite_required": 1,
    }


def test_a_backup_never_made_and_an_off_site_copy_that_is_off_have_no_time(monkeypatch):
    never = BackupStatus(dumps=Copies(None, failing_since=1), offsite=None)

    assert backup_figures(monkeypatch, never) == {"failing": 1, "offsite_required": 1}


def test_an_off_site_copy_decided_against_is_told_from_one_forgotten(
    monkeypatch, settings
):
    settings.PULSE_OFFSITE_BACKUP_REQUIRED = False
    good = Copies(last_good_at=int(time.time()), failing_since=None)

    read = backup_figures(monkeypatch, BackupStatus(dumps=good, offsite=None))

    assert read["offsite_required"] == 0
    assert "offsite_failing" not in read


def test_without_a_status_file_the_backups_are_absent_and_the_rest_answers(monkeypatch):
    assert backup_figures(monkeypatch, None) == {"offsite_required": 1}
    assert figures()["pulse_check_lag_seconds"] == 0


def test_the_sizes_cover_every_organization_and_are_read_every_15_minutes(
    globex, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(metrics, "monotonic", lambda: clock[0])
    sql: list[str] = []

    def counted(execute, statement, params, many, context):
        sql.append(statement)
        return execute(statement, params, many, context)

    with connection.execute_wrapper(counted):
        text = metrics.exposition()
        for later in (15, 899):
            clock[0] = 1000.0 + later
            metrics.exposition()
        assert sum("pg_database_size" in statement for statement in sql) == 1
        clock[0] = 1000.0 + 899 + 15
        metrics.exposition()

    assert sum("pg_database_size" in statement for statement in sql) == 2
    assert "pulse_database_bytes " in text
    for table in metrics.LARGEST_TABLES:
        assert f'pulse_largest_table_bytes{{table="{table}"}} ' in text


# --- kept, bounded, never a 500 -----------------------------------------------------


def test_a_second_call_within_15_s_asks_nothing(monkeypatch, django_assert_num_queries):
    clock = [1000.0]
    monkeypatch.setattr(metrics, "monotonic", lambda: clock[0])
    first = metrics.exposition()
    monitor()
    clock[0] += 14.9

    with django_assert_num_queries(0):
        assert metrics.exposition() == first
    clock[0] += 0.1
    assert 'pulse_monitors{state="up"} 1' in metrics.exposition()


def statements() -> int:
    """How many a computation sends, once the sizes are kept."""
    metrics.exposition()
    metrics._kept = None
    pipeline.forget()
    with CaptureQueriesContext(connection) as sent:
        metrics.exposition()
    return len(sent)


def test_each_organization_costs_a_few_statements_whatever_it_holds(globex):
    """The time of a scrape with 100 organizations is this many round trips each,
    measured in docs/adr/0066-metrics.md."""
    monitor()
    delivery(destination())
    with_little = statements()
    for _ in range(5):
        monitor(checked_ago_s=900)
        failed(destination(), Reason.RECEIVER_REFUSED, ago=timedelta(0))
    assert statements() == with_little

    everyone = services_of_orgs.active_tenants()
    with mock.patch.object(services_of_orgs, "active_tenants", lambda: everyone * 5):
        more = statements()

    assert more - with_little <= 4 * len(everyone) * STATEMENTS_EACH


def test_an_organization_that_cannot_be_read_leaves_its_part_out(
    monkeypatch, caplog, globex
):
    """Never a total without it: a partial one would look like an improvement."""
    real = metrics._here

    def broken(now):
        if current_schema() == globex.schema_name:
            raise DatabaseError("relation monitors does not exist")
        return real(now)

    monkeypatch.setattr(metrics, "_here", broken)

    with caplog.at_level(logging.WARNING, logger="core.metrics"):
        read = figures()

    assert "pulse_check_lag_seconds" not in read
    assert not of("pulse_monitors", read)
    assert read["pulse_redis_up"] == 1
    assert read["pulse_database_bytes"] > 0
    assert "organizations could not be read" in caplog.text


def test_without_postgres_it_still_answers(monkeypatch, anon, settings):
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    def refused() -> None:
        raise DatabaseError("connection refused")

    monkeypatch.setattr(connection, "ensure_connection", refused)

    response = anon.get("/metrics")

    assert response.status_code == 200
    assert b"pulse_redis_up 1" in response.content
    assert b"pulse_backup_failing 0" in response.content
    assert b"pulse_check_lag_seconds" not in response.content


# --- a scrape never holds the api ---------------------------------------------------


def test_one_scrape_at_a_time_is_computed(
    anon, settings, monkeypatch, django_assert_num_queries
):
    """Another one would take a second of api's processes: 2 by default."""
    settings.PULSE_METRICS_TOKEN = TOKEN
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {TOKEN}")

    with metrics.LOCKED.open() as elsewhere:
        fcntl.flock(elsewhere, fcntl.LOCK_EX)
        with django_assert_num_queries(0):
            refused = anon.get("/metrics")
    computed = anon.get("/metrics")
    with metrics.LOCKED.open() as elsewhere:
        fcntl.flock(elsewhere, fcntl.LOCK_EX)
        kept = anon.get("/metrics")

    assert refused.status_code == 429
    assert refused["Retry-After"] == "10"
    assert computed.status_code == 200
    assert kept.content == computed.content


def test_a_page_that_fails_lets_the_next_one_in(monkeypatch):
    with monkeypatch.context() as broken, pytest.raises(ZeroDivisionError):
        broken.setattr(metrics, "_figures", lambda: 1 / 0)
        metrics.exposition()

    assert "pulse_ready" in metrics.exposition()


def test_a_redis_that_hangs_takes_only_the_time_the_page_has_left(
    monkeypatch, settings
):
    settings.PULSE_DEPENDENCY_TIMEOUT_S = 10
    with socket.create_server(("127.0.0.1", 0)) as silent:
        settings.CELERY_BROKER_URL = f"redis://127.0.0.1:{silent.getsockname()[1]}"
        monkeypatch.setattr(pipeline, "ping", real_ping)
        started = time.monotonic()
        with pipeline.within(1.0):
            found = pipeline.redis_answers()

    assert not found.ok
    assert time.monotonic() - started < 5


def test_no_time_left_for_the_cache_does_not_say_that_redis_is_down(monkeypatch):
    """The broker answered, with the page's last second."""
    clock = [0.0]

    def slow(url: str) -> None:
        pipeline.time_for_one_read()
        clock[0] += 5

    monkeypatch.setattr(pipeline, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pipeline, "ping", slow)

    with pipeline.within(1.0):
        assert "redis" not in pipeline.verdicts()
