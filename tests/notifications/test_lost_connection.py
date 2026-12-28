"""A worker that loses its connection to Postgres between a claim and its recorded
result ends no alert (ADR 0054). The connection is really lost: ended by Postgres, as
a restart does, or its socket shut, as a cut network leaves it. Each delivery is past
its retry window, where any try could be its last."""

import os
import socket
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import timedelta
from typing import Any

import pytest
from django.core import mail as django_mail
from django.db import OperationalError, connection, transaction

from core.db import again_if_lost, database_clock
from core.models import MailResult, OutgoingMail
from monitors.models import Incident
from notifications import deliveries, messages, tasks
from notifications.models import Delivery, DeliveryStatus
from orgs.models import Organization
from tests.conftest import create_destination
from tests.monitors.test_claim import on_another_connection
from tests.notifications.test_channels import email_destination
from tests.notifications.test_delivery_races import pending

CLAIMED = 'INSERT INTO "delivery_attempts"'
RESERVE_FIRST = "set_config('lock_timeout'"
RESERVE_LOCKED = 'INSERT INTO "outgoing_mail"'
RENDER = 'FROM "incidents"'
STILL_HOLDS = '"content_purged_at" IS NULL'
MAIL_RESULT = 'UPDATE "outgoing_mail"'
RESULT = "FOR NO KEY UPDATE"

LostAt = Callable[..., AbstractContextManager[list[str]]]


def restarted(org: Organization) -> None:
    pid = connection.connection.info.backend_pid

    def end() -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])
            assert cursor.fetchone()[0]

    on_another_connection(org, end)


def cut(org: Organization) -> None:
    with socket.socket(fileno=os.dup(connection.connection.fileno())) as wire:
        wire.shutdown(socket.SHUT_RDWR)


@pytest.fixture(params=[restarted, cut])
def lost_at(request, committed) -> Iterator[LostAt]:
    """Within the block the connection is lost once, at the first statement after the
    claim that holds `sql`: before it runs, or right after."""

    @contextmanager
    def losing(sql: str, *, after: bool = False) -> Iterator[list[str]]:
        lost: list[str] = []
        claimed: list[str] = []

        def execute(run: Any, statement: Any, *rest: Any) -> Any:
            if CLAIMED in str(statement):
                claimed.append(CLAIMED)
            if lost or not claimed or sql not in str(statement):
                return run(statement, *rest)
            lost.append(sql)
            if after:
                result = run(statement, *rest)
                request.param(committed)
                return result
            request.param(committed)
            return run(statement, *rest)

        with connection.execute_wrapper(execute):
            yield lost
        assert lost == [sql]

    yield losing
    if not connection.is_usable():  # a failed test's, for the clean-up
        connection.close()


@pytest.fixture
def mailbox(committed, published, settings) -> Iterator[Any]:
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    try:
        yield email_destination()
    finally:
        OutgoingMail.objects.all().delete()


def past_its_window(destination: Any) -> Delivery:
    delivery = pending(destination)
    Delivery.objects.filter(pk=delivery.pk).update(
        attempts=3,
        cycle_attempts=3,
        cycle_started_at=database_clock() - deliveries.window() - timedelta(minutes=1),
    )
    return delivery


def state(delivery: Delivery) -> tuple[str, int, str]:
    delivery.refresh_from_db()
    return delivery.status, delivery.attempts, delivery.last_error


def run_again(delivery: Delivery) -> None:
    assert delivery.next_attempt_at <= database_clock() + deliveries.MAX_DELAY
    Delivery.objects.filter(pk=delivery.pk).update(next_attempt_at=database_clock())
    tasks.send_delivery(delivery.pk)


@pytest.mark.parametrize(
    ("sql", "after"),
    [(RESERVE_FIRST, False), (RESERVE_LOCKED, False), (RESERVE_LOCKED, True)],
    ids=["first statement", "lock held", "commit"],
)
def test_lost_while_reserving_a_mails_place(mailbox, lost_at, sql, after):
    delivery = past_its_window(mailbox)

    with lost_at(sql, after=after):
        tasks.send_delivery(delivery.pk)

    assert state(delivery) == (DeliveryStatus.PENDING, 4, "relay_unavailable")
    assert django_mail.outbox == []
    assert not OutgoingMail.objects.exists()

    run_again(delivery)
    assert state(delivery) == (DeliveryStatus.SENT, 5, "")
    assert len(django_mail.outbox) == 1


@pytest.mark.parametrize("sql", [RENDER, STILL_HOLDS])
def test_lost_before_the_request(
    lost_at, committed, published, receiver, monkeypatch, sql
):
    def renderer(notification: Any, now: Any) -> messages.Message:
        Incident.objects.first()
        return messages.from_payload(notification, now)

    monkeypatch.setitem(messages.RENDERERS, "report.ready", renderer)
    delivery = past_its_window(create_destination())

    with lost_at(sql):
        tasks.send_delivery(delivery.pk)

    assert state(delivery) == (DeliveryStatus.PENDING, 4, "send_failed")
    assert receiver.requests == []

    run_again(delivery)
    assert state(delivery) == (DeliveryStatus.SENT, 5, "")
    assert len(receiver.requests) == 1


def test_lost_after_the_relay_took_the_mail(mailbox, lost_at):
    delivery = past_its_window(mailbox)

    with lost_at(MAIL_RESULT):
        tasks.send_delivery(delivery.pk)

    assert state(delivery) == (DeliveryStatus.SENT, 4, "")
    assert len(django_mail.outbox) == 1
    assert OutgoingMail.objects.get().result == MailResult.SENT


def test_lost_while_the_result_is_recorded(lost_at, committed, published, receiver):
    delivery = past_its_window(create_destination())

    with lost_at(RESULT):
        tasks.send_delivery(delivery.pk)

    assert state(delivery) == (DeliveryStatus.SENT, 4, "")
    assert len(receiver.requests) == 1


@pytest.fixture
def refusing(monkeypatch) -> Iterator[list[float]]:
    """From the first pause after the loss until the third, Postgres refuses every
    connection, as while it restarts. The pauses, not waited for."""
    port = connection.settings_dict["PORT"]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        connection.settings_dict["PORT"] = "1" if len(waits) < 3 else port

    monkeypatch.setattr("core.db.time.sleep", sleep)
    yield waits
    connection.settings_dict["PORT"] = port


def test_postgres_away_for_a_moment_loses_no_result(
    committed, published, receiver, lost_at, refusing
):
    delivery = past_its_window(create_destination())

    with lost_at(RESULT):
        tasks.send_delivery(delivery.pk)

    assert len(refusing) == 3
    assert state(delivery) == (DeliveryStatus.SENT, 4, "")
    assert len(receiver.requests) == 1


def test_a_mail_whose_own_row_cannot_be_written_is_still_sent(
    mailbox, lost_at, refusing
):
    delivery = past_its_window(mailbox)

    with lost_at(MAIL_RESULT):
        tasks.send_delivery(delivery.pk)

    assert state(delivery) == (DeliveryStatus.SENT, 4, "")
    assert len(django_mail.outbox) == 1
    assert OutgoingMail.objects.get().result == MailResult.SENDING


def test_a_statement_that_fails_on_a_live_connection_is_not_run_again(committed):
    runs: list[int] = []

    def cancelled() -> None:
        runs.append(1)
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = 1")
            cursor.execute("SELECT pg_sleep(1)")

    with pytest.raises(OperationalError):
        again_if_lost(connection, cancelled, [0, 0])

    assert len(runs) == 1
