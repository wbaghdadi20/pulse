"""Pulse's own mail limits (`emails_per_hour`, PULSE_EMAIL_MAX_PER_MINUTE) delay an
alert and never end it: a mail over one waits, untried, for its place (ADR 0054)."""

import heapq
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import kombu.exceptions
import pytest
from django.db.models.signals import pre_save

from core import mail
from core.models import MailKind, MailResult, OutgoingMail
from notifications import deliveries, sweep, tasks
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Reason,
)
from orgs.limits import Limits
from orgs.models import Organization
from tests.notifications.conftest import START, Clock, due, notify, webhook
from tests.notifications.test_channels import attempts_of, email_destination, only

pytestmark = pytest.mark.django_db

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
SENT = mail.SentMail("<x@pulse.test>", 250, "ok")


@pytest.fixture
def mail_clock(mail_on, clock, monkeypatch) -> Iterator[Clock]:
    """The mail limits on the deliveries' pinned clock, their rows' times too."""
    monkeypatch.setattr(mail, "database_clock", clock)

    def stamped(instance: OutgoingMail, **kwargs: Any) -> None:
        if instance._state.adding:
            instance.created_at = clock.now

    pre_save.connect(stamped, sender=OutgoingMail)
    yield clock
    pre_save.disconnect(stamped, sender=OutgoingMail)


@pytest.fixture
def mailbox(acme, mail_clock):
    return email_destination()


@pytest.fixture
def per_hour(monkeypatch) -> Callable[[int], None]:
    def allow(emails: int) -> None:
        monkeypatch.setattr(
            mail, "limits_of", lambda org: Limits(emails_per_hour=emails)
        )

    return allow


def mailed(org: Organization, clock: Clock, *ago: timedelta) -> None:
    """Mail of `org` handed to the relay that long ago."""
    now = clock.now
    for age in ago:
        clock.to(now - age)
        OutgoingMail.objects.create(
            kind=MailKind.ALERT,
            organization=org,
            recipient_domain="acme.test",
            result=MailResult.SENT,
        )
    clock.to(now)


def alert(destination, n: int) -> Delivery:
    return only(notify([destination], dedup_key=f"report:{n}"))


# --- one delivery -------------------------------------------------------------------


def test_a_mail_over_a_limit_waits_untried_for_its_place(
    mailbox, acme, clock, send, published, per_hour, mailoutbox
):
    per_hour(1)
    mailed(acme, clock, 20 * MINUTE)
    delivery = alert(mailbox, 1)

    send(delivery)

    place = START + 40 * MINUTE
    assert (delivery.status, delivery.last_error, delivery.next_attempt_at) == (
        DeliveryStatus.PENDING,
        "rate_limited",
        place,
    )
    assert (delivery.attempts, delivery.cycle_started_at) == (0, None)
    assert not DeliveryAttempt.objects.exists()
    assert (published[-1].args, published[-1].options["eta"]) == ((delivery.pk,), place)

    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 1)
    assert len(mailoutbox) == 1


def test_each_waiting_mail_waits_for_a_place_of_its_own(
    mailbox, acme, clock, send, per_hour
):
    per_hour(3)
    mailed(acme, clock, 50 * MINUTE, 40 * MINUTE, 30 * MINUTE)
    waiting = [alert(mailbox, n) for n in range(5)]

    for delivery in waiting:
        send(delivery)

    assert [d.next_attempt_at - START for d in waiting] == [
        10 * MINUTE,
        20 * MINUTE,
        30 * MINUTE,
        HOUR,  # 70 and 80 minutes away: looked at again after an hour
        HOUR,
    ]


def test_a_full_minute_already_counts_the_places_left_in_the_hour(
    mailbox, acme, clock, send, per_hour, mail_on
):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 2
    per_hour(3)
    mailed(acme, clock, timedelta(seconds=20), timedelta(seconds=10))
    waiting = [alert(mailbox, n) for n in range(2)]

    for delivery in waiting:
        send(delivery)

    assert [d.next_attempt_at - START for d in waiting] == [
        timedelta(seconds=40),
        HOUR - timedelta(seconds=20),
    ]


def test_a_mail_refused_by_the_relay_waits_past_its_window_for_a_last_try(
    mailbox, acme, clock, send, per_hour, monkeypatch
):
    """The relay's refusal keeps its meaning: an attempt, and past the window the end."""
    per_hour(1)

    def refuses(*args: Any, **kwargs: Any) -> mail.SentMail:
        raise mail.MailRefused(451, "4.7.1 try later", permanent=False)

    monkeypatch.setattr(mail, "deliver", refuses)
    delivery = alert(mailbox, 1)
    send(delivery)
    assert (delivery.attempts, delivery.last_error) == (1, "relay_refused")
    due(delivery, clock)
    send(delivery)
    assert (delivery.status, delivery.attempts, delivery.next_attempt_at) == (
        DeliveryStatus.PENDING,
        1,
        START + HOUR,
    )

    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.FAILED,
        Reason.RETRY_WINDOW_ENDED,
        2,
    )


@pytest.mark.parametrize("allowed", [0, 1])
def test_a_mail_that_never_gets_a_place_expires_at_its_age_limit(
    mailbox, acme, clock, send, per_hour, settings, allowed
):
    settings.PULSE_DELIVERY_MAX_AGE_HOURS = 3
    per_hour(allowed)
    delivery = alert(mailbox, 1)
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        mailed(acme, clock, *[timedelta(0)] * allowed)
        send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.EXPIRED,
        Reason.NOT_SENT_IN_TIME,
        0,
    )
    limit = START + timedelta(hours=3)
    assert limit <= clock.now <= limit + HOUR


def test_with_mail_off_a_delivery_is_tried_and_says_so(mailbox, send, settings):
    settings.PULSE_EMAIL_HOST = ""
    delivery = alert(mailbox, 1)

    send(delivery)

    assert (delivery.attempts, delivery.last_error) == (1, "mail_off")


def test_a_full_mail_hour_holds_back_no_webhook_and_uses_none_of_its_attempts(
    mailbox, acme, clock, send, receiver, per_hour, monkeypatch
):
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=1)
    )
    per_hour(1)
    mailed(acme, clock, MINUTE)
    for n in range(3):
        send(alert(mailbox, n))

    to_webhook = alert(webhook("general", "general.test"), 9)
    send(to_webhook)

    assert (to_webhook.status, to_webhook.sent_at) == (DeliveryStatus.SENT, START)


# --- the last place, taken between the claim and the send ----------------------------


def test_a_mail_that_loses_the_last_place_after_its_claim_was_never_tried(
    mailbox, acme, clock, send, published, per_hour, monkeypatch
):
    per_hour(1)
    delivery = alert(mailbox, 1)
    real = deliveries.attempt

    def beaten(claimed: deliveries.Claimed) -> Any:
        mailed(acme, clock, timedelta(0))
        return real(claimed)

    monkeypatch.setattr(deliveries, "attempt", beaten)
    send(delivery)

    assert (
        delivery.status,
        delivery.attempts,
        delivery.cycle_attempts,
        delivery.cycle_started_at,
        delivery.lease_token,
        delivery.last_error,
        delivery.next_attempt_at,
    ) == (DeliveryStatus.PENDING, 0, 0, None, None, "rate_limited", START + HOUR)
    assert not DeliveryAttempt.objects.exists()
    assert published[-1].options["eta"] == START + HOUR
    mailbox.refresh_from_db()
    assert mailbox.last_outcome == ""


def test_a_retry_that_loses_the_last_place_keeps_its_cycle_and_goes_on(
    mailbox, acme, clock, send, monkeypatch
):
    answers: list[mail.SentMail | Exception] = [
        mail.MailUnavailable("no answer"),
        mail.MailRateLimited(HOUR),
        SENT,
    ]

    def relay(*args: Any, **kwargs: Any) -> mail.SentMail:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(mail, "send", relay)
    delivery = alert(mailbox, 1)
    send(delivery)
    due(delivery, clock)
    send(delivery)

    assert (delivery.status, delivery.attempts, delivery.cycle_attempts) == (
        DeliveryStatus.PENDING,
        1,
        1,
    )
    assert delivery.cycle_started_at == START

    due(delivery, clock)  # past its window
    send(delivery)

    assert (delivery.status, delivery.attempts) == (DeliveryStatus.SENT, 2)
    assert [(a.number, a.outcome) for a in attempts_of(delivery)] == [
        (1, AttemptOutcome.ERROR),
        (2, AttemptOutcome.SENT),
    ]


def test_a_busy_mail_lock_is_never_the_last_try(mailbox, clock, send, monkeypatch):
    """Retried like a relay that does not answer, past the window too."""
    answers: list[mail.SentMail | Exception] = [
        mail.MailUnavailable("no answer"),
        mail.MailLimitsBusy("the mail limits' lock was busy"),
        SENT,
    ]

    def relay(*args: Any, **kwargs: Any) -> mail.SentMail:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(mail, "send", relay)
    delivery = alert(mailbox, 1)
    send(delivery)
    clock.to(START + HOUR)
    send(delivery)

    assert (delivery.status, delivery.attempts, delivery.last_error) == (
        DeliveryStatus.PENDING,
        2,
        "relay_unavailable",
    )
    assert clock.now < delivery.next_attempt_at <= clock.now + deliveries.MAX_DELAY

    due(delivery, clock)
    send(delivery)
    assert delivery.status == DeliveryStatus.SENT


def test_a_mail_lock_busy_for_hours_ends_no_alert(mailbox, clock, send, monkeypatch):
    """Past 43 tries, whose doubled delay no timedelta holds, the alert still waits."""

    def busy(*args: Any, **kwargs: Any) -> mail.SentMail:
        raise mail.MailLimitsBusy("the mail limits' lock was busy")

    monkeypatch.setattr(mail, "send", busy)
    delivery = alert(mailbox, 1)
    for _ in range(60):
        due(delivery, clock)
        send(delivery)

    assert (delivery.status, delivery.attempts, delivery.last_error) == (
        DeliveryStatus.PENDING,
        60,
        "relay_unavailable",
    )
    assert clock.now < delivery.next_attempt_at <= clock.now + deliveries.MAX_DELAY


@pytest.mark.parametrize(
    "gone, reason",
    [
        ({"status": "inactive"}, Reason.DESTINATION_INACTIVE),
        ({"deleted_at": START}, Reason.DESTINATION_DELETED),
    ],
)
def test_a_mail_that_loses_its_place_to_a_destination_now_gone_is_skipped(
    mailbox, send, monkeypatch, published, gone, reason
):
    """Left waiting, it would be sent by the destination's return."""

    def full(*args: Any, **kwargs: Any) -> mail.SentMail:
        if "deleted_at" in gone:
            gone["purge_after"] = START + timedelta(days=30)
        Destination.objects.filter(pk=mailbox.pk).update(**gone)
        raise mail.MailRateLimited(HOUR)

    monkeypatch.setattr(mail, "send", full)
    delivery = alert(mailbox, 1)
    published.clear()

    send(delivery)

    assert (delivery.status, delivery.reason, delivery.attempts) == (
        DeliveryStatus.SKIPPED,
        reason,
        0,
    )
    assert not DeliveryAttempt.objects.exists()
    assert published == []


def test_a_second_copy_of_a_waiting_mails_message_ends_there(
    mailbox, acme, clock, send, published, per_hour
):
    """The broker hands a message out again when it was held for an hour, and the
    sweep queues one that is 2 minutes late: each copy would live as long as the
    mail waits."""
    per_hour(0)
    delivery = alert(mailbox, 1)
    for _ in range(3):
        due(delivery, clock)
        published.clear()

        send(delivery)
        send(delivery)

        assert [m.args for m in published] == [(delivery.pk,)]


def test_a_place_lost_after_a_takeover_changes_nothing(
    mailbox, clock, acme, monkeypatch
):
    def full(*args: Any, **kwargs: Any) -> mail.SentMail:
        raise mail.MailRateLimited(HOUR)

    monkeypatch.setattr(mail, "send", full)
    delivery = alert(mailbox, 1)
    late = deliveries.claim(acme, delivery.pk)
    assert isinstance(late, deliveries.Claimed)
    tried = deliveries.attempt(late)
    assert tried is not None
    clock.to(late.now + deliveries.lease_for(deliveries.attempt_time_limit_s("email")))
    newer = deliveries.claim(acme, delivery.pk)
    assert isinstance(newer, deliveries.Claimed)

    assert deliveries.record(late, *tried) is None

    delivery.refresh_from_db()
    assert (delivery.status, delivery.attempts, delivery.lease_token) == (
        DeliveryStatus.SENDING,
        2,
        newer.token,
    )
    assert [a.outcome for a in attempts_of(delivery)] == [
        AttemptOutcome.LEASE_LOST,
        None,
    ]


# --- a storm ------------------------------------------------------------------------


@dataclass
class Storm:
    """One worker on the pinned clock: messages run at their time, a few milliseconds
    late, a sent mail takes `takes_s`, and the sweep runs every minute."""

    clock: Clock
    published: list[Any]
    commits: Any
    takes_s: float = 0.5
    messages: list[tuple[datetime, int, str, int]] = field(default_factory=list)
    claims: Counter[str] = field(default_factory=Counter)
    queued: int = 0

    def open(self, org: Organization, destination, n: int) -> None:
        with org, self.commits(execute=True):
            notify([destination], dedup_key=f"report:{n}", occurred_at=self.clock.now)
        self.take()

    def take(self) -> None:
        for message in self.published:
            self.queued += 1
            at = message.options.get("eta") or self.clock.now + timedelta(
                seconds=message.options.get("countdown") or 0
            )
            late = timedelta(milliseconds=5 + self.queued * 7 % 45)
            schema = message.headers["_schema_name"]
            row = (at + late, self.queued, schema, message.args[0])
            heapq.heappush(self.messages, row)
        self.published.clear()

    def run(self, *orgs: Organization, until: datetime) -> None:
        by_schema = {org.schema_name: org for org in orgs}
        sweep_at = self.clock.now + MINUTE
        while self.waiting(orgs):
            following = min([sweep_at, *(m[0] for m in self.messages[:1])])
            if max(following, self.clock.now) >= until:
                self.clock.to(max(self.clock.now, until))
                return
            if self.messages and self.messages[0][0] <= sweep_at:
                at, _, schema, pk = heapq.heappop(self.messages)
                self.clock.to(max(self.clock.now, at))
                self.claims[schema] += 1
                with by_schema[schema], self.commits(execute=True):
                    tasks.send_delivery(pk)
            else:
                self.clock.to(max(self.clock.now, sweep_at))
                sweep_at = self.clock.now + MINUTE
                for org in orgs:
                    with org, self.commits(execute=True):
                        sweep.sweep()
            self.take()

    def waiting(self, orgs: tuple[Organization, ...]) -> bool:
        for org in orgs:
            with org:
                if Delivery.objects.filter(status=DeliveryStatus.PENDING).exists():
                    return True
        return False


@pytest.fixture
def storm(
    mail_clock, published, django_capture_on_commit_callbacks, monkeypatch
) -> Storm:
    made = Storm(mail_clock, published, django_capture_on_commit_callbacks)

    def relay(*args: Any, **kwargs: Any) -> mail.SentMail:
        mail_clock.advance(seconds=made.takes_s)
        return SENT

    monkeypatch.setattr(mail, "deliver", relay)
    return made


def ended_by_pulses_own_limits() -> int:
    """What the promise allows none of: a delivery that ended unsent with no refusal
    by anyone else."""
    return Delivery.objects.filter(
        status__in=(DeliveryStatus.FAILED, DeliveryStatus.EXPIRED),
        last_error="rate_limited",
    ).count()


def test_of_300_mails_at_once_to_one_mailbox_none_is_lost(storm, mailbox, acme):
    for n in range(300):
        storm.open(acme, mailbox, n)

    storm.run(acme, until=START + timedelta(hours=47))

    assert ended_by_pulses_own_limits() == 0
    assert Counter(Delivery.objects.values_list("status", flat=True)) == {"sent": 300}
    assert DeliveryAttempt.objects.count() == 300
    last = Delivery.objects.latest("sent_at").sent_at
    assert last is not None and last < START + timedelta(hours=2, minutes=10)
    # One each to send, then one for each hour a mail waits: 240, 140 and 40 of them.
    assert storm.claims[acme.schema_name] <= 750


def test_waiting_mails_do_not_all_wake_for_each_place(storm, mailbox, acme, per_hour):
    """Places that free 3 minutes apart: a claim that finds none, then the one that
    sends. All waking for each would make 210 in vain."""
    per_hour(20)
    mailed(acme, storm.clock, *[MINUTE * 3 * (n + 0.5) for n in range(20)])
    for n in range(20):
        storm.open(acme, mailbox, n)

    storm.run(acme, until=START + 2 * HOUR)

    assert Delivery.objects.filter(status=DeliveryStatus.SENT).count() == 20
    assert storm.claims[acme.schema_name] == 40


def test_another_organizations_first_alert_gets_the_next_place(
    storm, mailbox, acme, globex, mail_on
):
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = 10
    with globex:
        theirs = email_destination("oncall@globex.test")
    for n in range(40):
        storm.open(acme, mailbox, n)
    storm.run(acme, until=START + timedelta(seconds=20))
    storm.open(globex, theirs, 0)

    storm.run(acme, globex, until=START + 2 * HOUR)

    with globex:
        first = Delivery.objects.get()
        assert first.sent_at is not None
        # The minute the storm filled is over at 60 s; a place frees every 0.5 s then.
        assert first.sent_at - START <= timedelta(seconds=65)


def test_mails_behind_those_of_a_deleted_mailbox_go_within_the_hour(
    storm, mailbox, acme, per_hour
):
    """Their places were counted behind mails that then are never sent."""
    per_hour(5)
    other = email_destination("second@acme.test", name="Second")
    for n in range(20):
        storm.open(acme, mailbox, n)
    for n in range(20, 25):
        storm.open(acme, other, n)
    storm.run(acme, until=START + 5 * MINUTE)
    deliveries.skip_pending(mailbox.deliveries.all(), Reason.DESTINATION_DELETED)

    storm.run(acme, until=START + 10 * HOUR)

    behind = other.deliveries.filter(status=DeliveryStatus.SENT)
    assert behind.count() == 5
    last = behind.latest("sent_at").sent_at
    assert last is not None and last <= START + HOUR + 5 * MINUTE


def test_with_redis_down_waiting_mails_are_sent_by_the_sweep(
    storm, mailbox, acme, per_hour, monkeypatch
):
    """The limits are counted in Postgres; only the wake-up message needs Redis."""
    per_hour(2)
    waiting = [alert(mailbox, n) for n in range(4)]
    real = tasks.send_delivery.apply_async

    def down(*args: Any, **kwargs: Any) -> None:
        raise kombu.exceptions.OperationalError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(tasks.send_delivery, "apply_async", down)
    storm.published.clear()
    for delivery in waiting:
        with storm.commits(execute=True):
            tasks.send_delivery(delivery.pk)
    storm.clock.to(START + HOUR)
    monkeypatch.setattr(tasks.send_delivery, "apply_async", real)

    storm.run(acme, until=START + 3 * HOUR)

    assert set(Delivery.objects.values_list("status", "attempts")) == {("sent", 1)}
    last = Delivery.objects.latest("sent_at").sent_at
    assert last is not None and last <= START + HOUR + 4 * MINUTE
