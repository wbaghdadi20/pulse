"""The installation's and each organization's mail limits: exact, on the database's
clock, with any number of workers sending at once."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from typing import Any

import pytest
from django.core import mail as django_mail
from django.db import connection, transaction

from core import mail
from core.db import database_clock, statements_timed_out
from core.mail import MailRateLimited, MailUnavailable
from core.models import OutgoingMail
from orgs import template
from orgs.limits import Limits
from orgs.management.commands.migrate_all import MIGRATE_ALL_LOCK
from orgs.models import Organization
from tests.orgs.test_backup_shared_tables import backup_tool

Result = OutgoingMail.Result


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    return settings


@pytest.fixture
def per_hour(monkeypatch) -> Callable[[int], None]:
    def limit(emails: int) -> None:
        monkeypatch.setattr(
            mail, "limits_of", lambda org: Limits(emails_per_hour=emails)
        )

    return limit


def send(organization: Organization | None) -> mail.SentMail:
    return mail.send(
        "bob@globex.test",
        "Down: shop",
        "Failed.",
        kind=OutgoingMail.Kind.ALERT,
        organization=organization,
        timeout=5,
    )


def results() -> list[str]:
    return list(OutgoingMail.objects.order_by("id").values_list("result", flat=True))


def recorded_ago(seconds: float, organization: Organization | None = None) -> None:
    OutgoingMail.objects.create(
        created_at=database_clock() - timedelta(seconds=seconds),
        kind=OutgoingMail.Kind.ALERT,
        organization=organization,
        recipient_domain="globex.test",
        result=Result.SENT,
    )


def test_over_the_installations_limit_a_message_waits_for_the_next_slot(mail_on, acme):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 3
    for _ in range(3):
        send(acme)

    with pytest.raises(MailRateLimited) as fourth:
        send(acme)
    with pytest.raises(MailRateLimited):
        send(acme)

    assert timedelta(0) < fourth.value.retry_after <= timedelta(minutes=1)
    assert len(django_mail.outbox) == 3
    assert results() == [Result.SENT] * 3 + [Result.RATE_LIMITED] * 2


def test_the_installations_limit_counts_every_organization_and_none(
    mail_on, acme, globex
):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 2
    recorded_ago(5, globex)
    recorded_ago(5, None)

    with pytest.raises(MailRateLimited):
        send(acme)


def test_held_back_messages_never_count(mail_on, acme):
    """Callers retrying while the limit holds cannot keep it closed."""
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 1
    for _ in range(5):
        OutgoingMail.objects.create(
            kind=OutgoingMail.Kind.ALERT,
            organization=acme,
            recipient_domain="globex.test",
            result=Result.RATE_LIMITED,
        )

    send(acme)


@pytest.mark.parametrize(
    "result",
    [
        Result.SENDING,
        Result.REFUSED_PERMANENT,
        Result.REFUSED_TEMPORARY,
        Result.UNAVAILABLE,
    ],
)
def test_every_message_handed_to_the_relay_counts(mail_on, acme, result):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 1
    OutgoingMail.objects.create(
        kind=OutgoingMail.Kind.ALERT,
        organization=acme,
        recipient_domain="globex.test",
        result=result,
    )

    with pytest.raises(MailRateLimited):
        send(acme)


def test_messages_older_than_a_minute_leave_the_installations_count(mail_on, acme):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 2
    recorded_ago(61, acme)
    recorded_ago(61, acme)

    send(acme)


def test_a_slot_freeing_in_a_moment_is_still_at_least_a_second_away(mail_on, acme):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 1
    recorded_ago(59.9)

    with pytest.raises(MailRateLimited) as refused:
        send(acme)

    assert refused.value.retry_after == timedelta(seconds=1)


def test_the_wait_is_until_the_oldest_counted_message_leaves_the_window(mail_on, acme):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 2
    recorded_ago(40)
    recorded_ago(10)

    with pytest.raises(MailRateLimited) as refused:
        send(acme)

    assert timedelta(seconds=19) < refused.value.retry_after <= timedelta(seconds=20)


def test_an_organization_over_its_hourly_limit_does_not_stop_another(
    mail_on, acme, globex, per_hour
):
    per_hour(2)
    send(acme)
    send(acme)

    with pytest.raises(MailRateLimited) as third:
        send(acme)
    with globex:
        send(globex)

    assert timedelta(minutes=59) < third.value.retry_after <= timedelta(hours=1)
    assert results() == [Result.SENT, Result.SENT, Result.RATE_LIMITED, Result.SENT]


def test_messages_older_than_an_hour_leave_the_organizations_count(
    mail_on, acme, per_hour
):
    per_hour(1)
    recorded_ago(3601, acme)

    send(acme)


def test_an_organization_allowed_no_mail_is_held_back(mail_on, acme, per_hour):
    per_hour(0)

    with pytest.raises(MailRateLimited) as refused:
        send(acme)

    assert refused.value.retry_after == timedelta(hours=1)
    assert results() == [Result.RATE_LIMITED]


def test_with_both_limits_reached_the_longer_wait_is_given(mail_on, acme, per_hour):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 1
    per_hour(1)
    recorded_ago(30, acme)

    with pytest.raises(MailRateLimited) as refused:
        send(acme)

    assert refused.value.retry_after > timedelta(minutes=59)


def test_the_mail_lock_is_no_other_lock():
    others = {
        template.TEMPLATE_LOCK,
        template.CLONE_LOCK,
        MIGRATE_ALL_LOCK,
        backup_tool().CLONE_LOCK,
    }
    assert mail.MAIL_LOCK not in others


# --- Two workers at once, on two real connections ---


@pytest.fixture
def mail_rows(committed) -> Iterator[Organization]:
    """committed, and the outgoing mail its test wrote in public deleted after it."""
    try:
        yield committed
    finally:
        OutgoingMail.objects.all().delete()


class Worker(threading.Thread):
    """Runs `work` in `org`, on a connection of its own; keeps what it returned or
    raised."""

    def __init__(self, org: Organization, work: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self.org, self.work = org, work
        self.outcome: Any = None

    def run(self) -> None:
        try:
            with self.org:
                self.outcome = self.work()
        except Exception as exc:
            self.outcome = exc
        finally:
            connection.close()

    def result(self) -> Any:
        self.join(timeout=10)
        assert not self.is_alive()
        return self.outcome


@pytest.fixture
def first_holds_the_lock(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """The first send to read the clock waits there, the mail lock held, until
    released: (holding, release)."""
    holding, release = threading.Event(), threading.Event()
    real_clock = database_clock
    turns = iter(range(1_000_000))
    order = threading.Lock()

    def clock() -> Any:
        with order:
            first = next(turns) == 0
        if first:
            holding.set()
            assert release.wait(10)
        return real_clock()

    monkeypatch.setattr(mail, "database_clock", clock)
    return holding, release


def test_two_workers_with_one_slot_left_send_one_message(
    mail_on, mail_rows, first_holds_the_lock
):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 1
    holding, release = first_holds_the_lock
    first = Worker(mail_rows, lambda: send(mail_rows))
    first.start()
    assert holding.wait(5)

    second = Worker(mail_rows, lambda: send(mail_rows))
    second.start()
    wait_for_the_mail_lock(waiting=1)
    release.set()

    assert isinstance(first.result(), mail.SentMail)
    assert isinstance(second.result(), MailRateLimited)
    assert sorted(results()) == [Result.RATE_LIMITED, Result.SENT]


def test_two_workers_of_one_organization_send_one_message_and_another_still_sends(
    mail_on, mail_rows, first_holds_the_lock, per_hour
):
    per_hour(1)
    globex = Organization.objects.get(slug="globex")
    holding, release = first_holds_the_lock
    first = Worker(mail_rows, lambda: send(mail_rows))
    first.start()
    assert holding.wait(5)

    second = Worker(mail_rows, lambda: send(mail_rows))
    other = Worker(globex, lambda: send(globex))
    second.start()
    other.start()
    wait_for_the_mail_lock(waiting=2)
    release.set()

    assert isinstance(first.result(), mail.SentMail)
    assert isinstance(second.result(), MailRateLimited)
    assert isinstance(other.result(), mail.SentMail)
    rows = OutgoingMail.objects.values_list("organization__slug", "result")
    assert sorted(rows) == [
        ("acme", Result.RATE_LIMITED),
        ("acme", Result.SENT),
        ("globex", Result.SENT),
    ]


def test_a_lock_held_too_long_makes_the_relay_unavailable_for_now(
    mail_on, mail_rows, monkeypatch
):
    monkeypatch.setattr(mail, "LOCK_WAIT_MS", 200)

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [mail.MAIL_LOCK])
        waiting = Worker(mail_rows, lambda: send(mail_rows))
        waiting.start()
        outcome = waiting.result()

    assert isinstance(outcome, MailUnavailable)
    assert not OutgoingMail.objects.exists()
    assert django_mail.outbox == []


def test_a_worker_frozen_with_the_lock_loses_it_and_the_others_send(
    mail_on, mail_rows, first_holds_the_lock, monkeypatch
):
    """Postgres ends its idle transaction. Awake again it is told to retry, since the
    relay was never asked, and its connection works again."""
    monkeypatch.setattr(mail, "LOCK_IDLE_MS", 200)
    holding, release = first_holds_the_lock

    def send_twice() -> tuple[Any, Any]:
        with pytest.raises(mail.MailLimitsBusy) as lost:
            send(mail_rows)
        return lost.value, send(mail_rows)

    frozen = Worker(mail_rows, send_twice)
    frozen.start()
    assert holding.wait(5)
    other = Worker(mail_rows, lambda: send(mail_rows))
    other.start()

    assert isinstance(other.result(), mail.SentMail)

    release.set()
    lost, again = frozen.result()
    assert isinstance(lost, MailUnavailable)
    assert isinstance(again, mail.SentMail)
    assert results() == [Result.SENT, Result.SENT]


def wait_for_the_mail_lock(*, waiting: int) -> None:
    """Until `waiting` connections wait for the mail lock."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE NOT granted"
                " AND locktype = 'advisory' AND objid = %s",
                [mail.MAIL_LOCK],
            )
            if cursor.fetchone()[0] >= waiting:
                return
        time.sleep(0.01)
    raise AssertionError("nothing waited")


@contextmanager
def outgoing_mail_locked(org: Organization) -> Iterator[None]:
    """Another connection holds the table: nobody writes a row."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("LOCK TABLE outgoing_mail IN SHARE MODE")
            taken.set()
            done.wait(10)

    other = Worker(org, hold)
    other.start()
    try:
        assert taken.wait(5)
        yield
    finally:
        done.set()
        other.result()


def test_a_message_the_relay_took_is_sent_though_its_result_cannot_be_recorded(
    mail_on, mail_rows, monkeypatch
):
    relay = mail.deliver
    with ExitStack() as locks:

        def deliver(*args: Any, **kwargs: Any) -> mail.SentMail:
            locks.enter_context(outgoing_mail_locked(mail_rows))
            return relay(*args, **kwargs)

        monkeypatch.setattr(mail, "deliver", deliver)
        with statements_timed_out(connection, 200):
            sent = send(mail_rows)

    assert isinstance(sent, mail.SentMail)
    assert len(django_mail.outbox) == 1
    assert results() == [Result.SENDING]


def test_a_reservation_stuck_behind_a_lock_is_the_relay_unavailable(mail_on, mail_rows):
    with (
        outgoing_mail_locked(mail_rows),
        statements_timed_out(connection, 200),
        pytest.raises(MailUnavailable),
    ):
        send(mail_rows)

    assert django_mail.outbox == []
