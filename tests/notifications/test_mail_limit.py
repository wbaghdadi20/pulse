"""Pulse's own limits on mail, the organization's 100 an hour and the installation's 60
a minute, hold an alert back and never end it; what the relay says still ends it at its
retry window. The limits themselves: tests/core/test_mail_limits.py."""

import random
import uuid
from datetime import datetime, timedelta

import pytest
from django.core import mail as django_mail

from core import mail
from core.models import MailKind, MailResult, OutgoingMail
from notifications import deliveries, lines, ping
from notifications import log as delivery_log
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from orgs.limits import Limits
from orgs.models import Organization
from tests.core import test_mail_smtp
from tests.notifications import test_hourly_limit
from tests.notifications.conftest import START, due, webhook
from tests.notifications.test_channels import (
    attempts_of,
    email_destination,
    only,
    worded,
)
from tests.notifications.test_hourly_limit import an_hour, in_order_sent, used

pytestmark = pytest.mark.django_db

relay = test_mail_smtp.relay  # a scripted relay on a local port
run = test_hourly_limit.run  # the queue and beat

HOUR = timedelta(hours=1)
WINDOW = timedelta(minutes=30)


@pytest.fixture
def mailbox(acme, mail_on):
    return email_destination()


def mails_an_hour(monkeypatch, allowed: int) -> None:
    monkeypatch.setattr(mail, "limits_of", lambda org: Limits(emails_per_hour=allowed))


@pytest.fixture(autouse=True)
def one_mail_an_hour(monkeypatch, mails_on_the_clock):
    mails_an_hour(monkeypatch, 1)


@pytest.fixture
def slow_workers(monkeypatch, clock):
    """50 to 300 ms pass between a claim and its mail."""
    late, attempt = random.Random(7), deliveries.attempt

    def later(claimed):
        clock.advance(seconds=late.randint(50, 300) / 1000)
        return attempt(claimed)

    monkeypatch.setattr(deliveries, "attempt", later)


def an_invite_is_mailed(org: Organization, when: datetime) -> None:
    """It takes the hour's one slot."""
    OutgoingMail.objects.create(
        created_at=when,
        kind=MailKind.INVITE,
        organization=org,
        recipient_domain="globex.test",
        result=MailResult.SENT,
    )


def rows_written(delivery: Delivery) -> tuple[int, int]:
    """Its attempts, and the mails recorded as held back."""
    held_back = OutgoingMail.objects.filter(result=MailResult.RATE_LIMITED)
    return len(attempts_of(delivery)), held_back.count()


def send_until_it_ends(delivery: Delivery, send, clock, before_each) -> None:
    before_each()
    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        before_each()
        send(delivery)


# --- held back by Pulse's own limits ----------------------------------------------


def test_a_mail_past_the_hour_waits_without_an_attempt(
    acme, mailbox, clock, send, published, run
):
    an_invite_is_mailed(acme, START)
    delivery = only(worded([mailbox]))
    published.clear()

    send(delivery)

    assert (delivery.status, delivery.last_error) == ("pending", "no_room")
    assert (published, rows_written(delivery)) == ([], (0, 0))

    run([])

    assert START + HOUR <= clock.now <= START + HOUR + timedelta(minutes=2)
    assert rows_written(delivery) == (1, 0)
    assert in_order_sent([delivery]) == [delivery.pk]


def test_a_retry_past_the_hour_waits_past_its_window_and_is_sent(
    acme, mailbox, clock, send, relay, run
):
    relay({"RCPT": "450 4.2.1 Greylisted"})
    delivery = only(worded([mailbox]))
    send(delivery)
    due(delivery, clock)
    send(delivery)
    assert (delivery.status, delivery.last_error) == ("pending", "no_room")

    relay()
    run([])

    delivery.refresh_from_db()
    assert clock.now >= START + HOUR
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_a_mail_whose_place_an_invite_takes_keeps_its_turn(
    acme, mailbox, clock, send, monkeypatch, run
):
    """Taken between the claim and the mail, twice."""
    waiting = [only(worded([mailbox], dedup_key=f"report:{n}")) for n in range(3)]
    invites, attempt = iter(range(2)), deliveries.attempt

    def after_an_invite(claimed):
        if next(invites, None) is not None:
            an_invite_is_mailed(acme, clock.now)
        return attempt(claimed)

    monkeypatch.setattr(deliveries, "attempt", after_an_invite)

    run(waiting)

    assert in_order_sent(waiting) == [d.pk for d in waiting]
    assert sum(len(attempts_of(delivery)) for delivery in waiting) == 3
    assert OutgoingMail.objects.filter(result=MailResult.RATE_LIMITED).count() == 2
    assert clock.now <= START + 4 * HOUR + timedelta(minutes=6)


def stopped_while_sending(acme, delivery) -> None:
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    result = deliveries.attempt(claimed)
    assert result is not None
    deliveries.record(claimed, *result)
    delivery.refresh_from_db()


@pytest.fixture(params=["the hour is full", "the limits' lock is busy"])
def stopped(request, acme, clock, monkeypatch):
    """Send one, claimed while there was room, that Pulse itself stops."""

    def stop(delivery) -> None:
        with monkeypatch.context() as patch:
            real = mail.reserve

            def reserve(*args, **kwargs):
                if request.param == "the limits' lock is busy":
                    raise mail.MailLimitsBusy
                an_invite_is_mailed(acme, clock.now)
                return real(*args, **kwargs)

            patch.setattr(mail, "reserve", reserve)
            stopped_while_sending(acme, delivery)

    return stop


def test_a_mail_that_pulse_stops_while_sending_was_never_tried(
    acme, mailbox, clock, stopped
):
    """So nobody counts as told, the mailbox is not shown failing, and the hour's 600
    keep their place."""
    delivery = only(worded([mailbox]))

    stopped(delivery)

    assert (delivery.status, delivery.last_error) == ("pending", "no_room")
    assert (delivery.attempts, delivery.cycle_attempts) == (0, 0)
    assert delivery.cycle_started_at is None
    assert attempts_of(delivery) == []
    mailbox.refresh_from_db()
    assert (mailbox.last_outcome, mailbox.last_outcome_at) == ("", None)

    clock.advance(hours=48)
    assert deliveries.claim(acme, delivery.pk) == deliveries.Refused.ENDED
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.EXPIRED
    told = Delivery.objects.filter(deliveries.counted(), pk=delivery.pk)
    assert not told.exists()


def test_a_mail_that_pulse_stops_after_a_failure_keeps_its_window_and_its_delay(
    acme, mailbox, clock, send, relay, stopped
):
    delivery = only(worded([mailbox]))
    relay({"RCPT": "450 4.2.1 Greylisted"})
    send(delivery)
    began = delivery.cycle_started_at

    for _ in range(6):
        due(delivery, clock)
        OutgoingMail.objects.all().delete()
        stopped(delivery)
    assert (delivery.attempts, delivery.cycle_started_at) == (1, began)
    assert delivery.last_status_code == 450

    OutgoingMail.objects.all().delete()
    Delivery.objects.update(next_attempt_at=clock.now, cycle_started_at=clock.now)
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.PENDING, 2)
    wait = delivery.next_attempt_at - clock.now
    assert timedelta(seconds=14) <= wait <= timedelta(seconds=30), "the second delay"


def test_a_mail_that_pulse_stops_for_a_deleted_mailbox_ends(
    acme, mailbox, clock, monkeypatch
):
    delivery = only(worded([mailbox]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    an_invite_is_mailed(acme, clock.now)
    result = deliveries.attempt(claimed)
    assert result is not None
    Destination.objects.update(deleted_at=clock.now, purge_after=clock.now)

    deliveries.record(claimed, *result)

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == ("skipped", "destination_deleted")
    assert delivery.attempts == 0


def test_a_mail_refused_by_the_hour_while_sending_keeps_its_whole_window(
    acme, mailbox, clock, send, relay
):
    """Refused by Pulse, an hour later refused by the relay, then accepted."""
    delivery = only(worded([mailbox]))
    claimed = deliveries.claim(acme, delivery.pk)
    assert isinstance(claimed, deliveries.Claimed)
    an_invite_is_mailed(acme, clock.now)
    result = deliveries.attempt(claimed)
    assert result is not None
    deliveries.record(claimed, *result)
    delivery.refresh_from_db()
    assert (delivery.status, delivery.last_error) == ("pending", "no_room")

    relay({"RCPT": "450 4.2.1 Greylisted"})
    first_answer = delivery.next_attempt_at
    due(delivery, clock)
    send(delivery)
    started_at = delivery.cycle_started_at
    assert (delivery.status, started_at) == (DeliveryStatus.PENDING, first_answer)
    OutgoingMail.objects.all().delete()

    relay()
    due(delivery, clock)
    send(delivery)
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)
    (cycle,) = delivery_log.cycles_of(delivery)
    assert (cycle.first_attempt, cycle.last_attempt) == (1, 2)


def test_waiting_mails_are_sent_in_order_with_two_messages_each(
    acme, mailbox, clock, slow_workers, run, monkeypatch
):
    mails_an_hour(monkeypatch, 30)
    for n in range(30):
        an_invite_is_mailed(acme, START - HOUR + (n + 1) * HOUR / 30)
    waiting = [only(worded([mailbox], dedup_key=f"report:{n}")) for n in range(80)]

    ran = run(waiting)

    assert in_order_sent(waiting) == [d.pk for d in waiting]
    assert len(ran) <= 2 * len(waiting)
    assert clock.now <= START + 80 * HOUR / 30 + timedelta(minutes=3)
    assert not OutgoingMail.objects.filter(result=MailResult.RATE_LIMITED).exists()


@pytest.mark.parametrize("attempts_used", [False, True])
def test_waiting_mails_hold_back_no_webhook(
    acme,
    mailbox,
    receiver,
    clock,
    send,
    slow_workers,
    run,
    monkeypatch,
    attempts_used,
):
    """100 mails wait 10 hours for theirs. The attempts have room at once, or in the
    second minute."""
    general = webhook("general", "general.example")
    an_hour(monkeypatch, 59)
    if attempts_used:
        used(general, 60, send)
    mails_an_hour(monkeypatch, 10)
    for _ in range(10):
        an_invite_is_mailed(acme, START)
    mails = [only(worded([mailbox], dedup_key=f"report:{n}")) for n in range(100)]
    run(mails, until=START + timedelta(seconds=30))
    hook = only(worded([general], dedup_key="report:hook"))
    asked = clock.now

    ran = run([hook], until=asked + timedelta(minutes=3))

    hook.refresh_from_db()
    assert hook.sent_at is not None
    allowed = timedelta(minutes=2) if attempts_used else timedelta(seconds=1)
    assert ran.count(hook.pk) == (2 if attempts_used else 1)
    assert hook.sent_at - asked <= allowed


def test_waiting_mails_take_none_of_the_places_to_send(
    acme, mailbox, receiver, clock, send, monkeypatch, published
):
    """A webhook in line is woken past them when attempts have room again."""
    general = webhook("general", "general.example")
    an_hour(monkeypatch, 1)
    send(only(worded([general], dedup_key="report:0")))
    an_invite_is_mailed(acme, START + timedelta(minutes=50))
    for n in range(3):
        Destination.objects.filter(name="Ops mail").update(name=f"Ops {n}")
        to = email_destination(f"ops{n}@globex.test")
        send(only(worded([to], dedup_key=f"mail:{n}")))
    hook = only(worded([general], dedup_key="report:hook"))
    send(hook)
    clock.to(START + timedelta(minutes=59))
    lines.keep_the_line(clock.now)
    clock.to(START + HOUR)
    published.clear()

    assert deliveries.serve_the_line(acme) == 1
    hook.refresh_from_db()
    assert hook.next_attempt_at == clock.now


def test_a_mail_waits_for_both_hours(
    acme, mailbox, clock, send, receiver, monkeypatch, run
):
    an_hour(monkeypatch, 1)
    send(only(worded([webhook("general", "general.example")])))
    an_invite_is_mailed(acme, START + timedelta(minutes=10))
    delivery = only(worded([mailbox], dedup_key="report:mail"))

    ran = run([delivery])

    delivery.refresh_from_db()
    assert len(ran) == 2
    assert delivery.sent_at is not None
    assert delivery.sent_at >= START + timedelta(minutes=70)


def test_a_mail_that_never_gets_a_place_expires_at_its_age_limit_and_writes_no_row(
    acme, mailbox, clock, run, settings
):
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 3
    for hour in range(4):
        an_invite_is_mailed(acme, START + hour * HOUR)
    delivery = only(worded([mailbox]))

    ran = run([delivery])

    delivery.refresh_from_db()
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
    )
    assert (len(ran), rows_written(delivery)) == (2, (0, 0))


def test_the_hour_of_mail_holds_back_no_other_organization(
    acme, globex, mail_on, clock, send
):
    an_invite_is_mailed(acme, START)
    with globex:
        theirs = only(worded([email_destination()]))
        send(theirs)
        assert theirs.status == DeliveryStatus.SENT


def test_the_installations_minute_ends_no_delivery(
    acme, mailbox, clock, run, settings, monkeypatch
):
    """Other organizations fill it for 40 minutes, longer than the retry window."""
    mails_an_hour(monkeypatch, 100)
    settings.PULSE_EMAIL_MAX_PER_MINUTE = 1
    for minute in range(41):
        OutgoingMail.objects.create(
            created_at=START + minute * timedelta(seconds=59),
            kind=MailKind.ACCOUNT_NOTICE,
            recipient_domain="globex.test",
            result=MailResult.SENT,
        )
    delivery = only(worded([mailbox]))

    ran = run([delivery])

    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts, len(ran)) == (DeliveryStatus.SENT, 1, 2)
    assert clock.now <= START + timedelta(minutes=43)


# --- what the relay says still ends at the window --------------------------------------------


@pytest.mark.parametrize(
    "answers",
    [
        {"RCPT": "450 4.7.1 Rate limit exceeded, try again later"},
        {"MAIL": "421 4.7.0 Too many messages"},
        {"END": "452 4.3.1 Hourly quota exceeded"},
    ],
)
def test_a_relay_that_limits_pulse_ends_the_delivery_at_its_window(
    acme,
    mailbox,
    clock,
    send,
    relay,
    monkeypatch,
    answers,
):
    monkeypatch.setattr(mail, "limits_of", lambda org: Limits())
    delivery = only(worded([mailbox]))

    send_until_it_ends(delivery, send, clock, lambda: relay(answers))

    assert (delivery.status, delivery.reason, clock.now) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
        START + WINDOW,
    )
    assert {a.error for a in attempts_of(delivery)}.isdisjoint({"rate_limited"})


# --- the other mails under the same limit ------------------------------------------------


def test_a_test_send_past_the_hour_fails_at_once_as_before(acme, mailbox, clock):
    an_invite_is_mailed(acme, START)

    ping.run_ping(acme, mailbox.pk, uuid.uuid4())

    mailbox.refresh_from_db()
    assert mailbox.last_outcome_reason == "rate_limited"
    assert django_mail.outbox == []


def test_a_resend_by_hand_past_the_hour_waits_for_room(
    acme, mailbox, clock, send, relay, run
):
    relay({"RCPT": "550 5.1.1 No such user"})
    delivery = only(worded([mailbox]))
    send(delivery)
    assert delivery.status == DeliveryStatus.FAILED

    deliveries.rearm(delivery)
    send(delivery)
    assert (delivery.status, delivery.last_error) == ("pending", "no_room")

    relay()
    run([])
    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)


def test_one_free_place_wakes_one_mail(acme, clock, mail_on, monkeypatch, published):
    mails_an_hour(monkeypatch, 3)
    an_invite_is_mailed(acme, START)
    an_invite_is_mailed(acme, START)
    places = [email_destination(f"{n}@example.com", f"{n}") for n in range(2)]
    waiting = list(worded(places).deliveries.order_by("pk"))
    for delivery in waiting:
        deliveries._join_the_line(delivery, clock.now)

    assert deliveries.serve_the_line(acme) == 0, "the last one is for the run in turn"
    assert deliveries.serve_the_line(acme, in_turn=True) == 1
    assert deliveries.serve_the_line(acme, in_turn=True) == 0
    assert isinstance(deliveries.claim(acme, waiting[0].pk), deliveries.Claimed)
    assert deliveries.serve_the_line(acme, in_turn=True) == 0


def test_turns_go_by_the_last_mail_however_long_ago(acme, globex, clock, mail_on):
    an_invite_is_mailed(acme, clock.now - timedelta(days=2))

    assert mail.longest_unserved_first([acme, globex]) == [globex, acme]

    an_invite_is_mailed(globex, clock.now)

    assert mail.longest_unserved_first([globex, acme]) == [acme, globex]
