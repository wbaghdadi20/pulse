"""The line for a full hour (docs/adr/0054) as a model: a seeded run of an outage, with
endings, resends by hand, lost messages, dead workers, switched off and deleted
destinations, dropped sweeps and wake runs, and in some runs no sweep during the whole
outage, in two organizations, their webhooks and their mails under one minute of mail.
What must hold, whatever the order:

- a place that is free is used: none waits for something that cannot happen any more;
- no organization waits for another's backlog of mail;
- the hour's limit is kept, and an ending never goes before its opening;
- once the outage is over everything ends, for a stated reason, within a bound.

A long run: LINE_MODEL_SEEDS=300 pytest -n 6 tests/notifications/test_line_model.py"""

import heapq
import os
import random
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from accounts.models import User
from core import mail
from core.models import OutgoingMail
from notifications import deliveries, marks, resend, services, tasks
from notifications.errors import DestinationGone, RetryRefused
from notifications.models import (
    WAITING,
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    Reason,
)
from orgs.limits import Limits
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from tests.conftest import Published, membership_of
from tests.notifications.conftest import START, Clock, Receiver, notify, webhook
from tests.notifications.test_channels import email_destination, worded

pytestmark = pytest.mark.django_db

SEEDS = range(int(os.environ.get("LINE_MODEL_SEEDS", "4")))
ALLOWED = 8
MAILS_AN_HOUR = 5
MAILS_A_MINUTE = 2
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
# Longer than the hour, so that places come free while messages are still lost.
OUTAGE = timedelta(hours=3)
# From the last message lost: found after 2 minutes, by the sweep after them.
UNUSED_AT_MOST = timedelta(minutes=4)


@dataclass(order=True)
class Event:
    at: datetime
    order: int
    run: Callable[[], None] = field(compare=False)
    message: bool = field(compare=False, default=False)


@dataclass
class World:
    """Celery, beat, the receivers and the people, on one clock."""

    clock: Clock
    rng: random.Random
    published: list[Published]
    commits: Callable[..., AbstractContextManager[Any]]
    orgs: dict[str, Organization]
    # False: the queue is over a minute deep for the whole outage, so no sweep runs; its
    # messages come late, and none is lost.
    sweeps: bool = True
    lasts: timedelta = OUTAGE
    allowed: int = ALLOWED
    late_ms: tuple[int, int] = (5, 50)
    events: list[Event] = field(default_factory=list)
    made: int = 0
    free_since: dict[str, datetime] = field(default_factory=dict)

    @property
    def broken(self) -> bool:
        return self.clock.now < START + self.lasts

    def chance(self, of: float) -> bool:
        return self.broken and self.rng.random() < of

    def after(
        self, wait: timedelta, run: Callable[[], None], message: bool = False
    ) -> None:
        self.made += 1
        heapq.heappush(
            self.events, Event(self.clock.now + wait, self.made, run, message)
        )

    def step(self) -> None:
        event = heapq.heappop(self.events)
        self.clock.to(max(self.clock.now, event.at))
        with self.commits(execute=True):
            event.run()
        self.take()

    def take(self) -> None:
        """What was published, a little late, or lost."""
        for sent in self.published:
            if not sent.task.endswith("send_delivery"):
                continue
            if self.sweeps and self.chance(0.3):
                self.free_since.pop(sent.schema, None)  # the wait starts again
                continue
            wait = timedelta(seconds=sent.options.get("countdown") or 0)
            if eta := sent.options.get("eta"):
                wait = max(eta - self.clock.now, timedelta())
            org = self.orgs[sent.schema]
            self.after(
                wait + timedelta(milliseconds=self.rng.randint(*self.late_ms)),
                lambda org=org, pk=sent.args[0]: self.deliver(org, pk),  # type: ignore[misc]
                message=True,
            )
        self.published.clear()

    def deliver(self, org: Organization, pk: int) -> None:
        """`tasks.send_delivery`, with time between the claim, the request and the answer."""
        with org:
            claimed = deliveries.claim(org, pk)
            if isinstance(claimed, deliveries.Claimed):
                self.check_claim(org, claimed)
                if self.sweeps and self.chance(0.03):
                    return  # the worker dies; the sweep finds its lease
                self.soon(lambda: self.attempt(org, claimed))
            elif claimed in deliveries.AGAIN:
                deliveries.again_soon(pk)
            else:
                deliveries.serve_the_line(org)

    def soon(self, run: Callable[[], None]) -> None:
        self.after(timedelta(milliseconds=self.rng.randint(*self.late_ms)), run)

    def attempt(self, org: Organization, claimed: deliveries.Claimed) -> None:
        with org:
            tried = deliveries.attempt(claimed)

        def answered() -> None:
            with org:
                if tried:
                    deliveries.record(claimed, *tried)
                deliveries.serve_the_line(org)

        self.after(timedelta(milliseconds=self.rng.randint(50, 8000)), answered)

    def check_claim(self, org: Organization, claimed: deliveries.Claimed) -> None:
        started = DeliveryAttempt.objects.filter(started_at__gt=self.clock.now - HOUR)
        assert started.count() <= self.allowed
        mine = Delivery.objects.filter(pk=claimed.delivery.pk)
        assert not mine.filter(deliveries.behind_an_earlier()).exists()
        self.free_since.pop(org.schema_name, None)

    def sweep(self) -> None:
        self.after(MINUTE, self.sweep)
        if self.chance(0.1) or self.broken and not self.sweeps:
            return
        tasks.sweep_deliveries()

    def wake(self) -> None:
        self.after(MINUTE, self.wake)
        if self.chance(0.1):
            self.free_since = {s: at + MINUTE for s, at in self.free_since.items()}
            return
        tasks.wake_the_lines()
        for schema, org in self.orgs.items():
            with org:
                self.check_places(schema, org)

    def check_places(self, schema: str, org: Organization) -> None:
        now = self.clock.now
        in_line = Delivery.objects.filter(status="pending", last_error="no_room")
        mails = OutgoingMail.objects.filter(organization=org)
        if mail.counted_in(mails, HOUR, now).count() >= MAILS_AN_HOUR:
            in_line = in_line.exclude(destination__type="email")
        sending = Delivery.objects.filter(status="sending", lease_expires_at__gt=now)
        if deliveries._room(org, now) < 1 or sending.exists() or not in_line.exists():
            self.free_since.pop(schema, None)
            return
        free = now - self.free_since.setdefault(schema, now)
        assert free <= UNUSED_AT_MOST, list(
            in_line.values("pk", "ordering_key", "sequence", "next_attempt_at")
        )


def outage(world: World, org: Organization, places: list[Destination]) -> None:
    """The events of the outage in one organization, at random times."""
    rng = world.rng
    person = User.objects.create_user(f"alice@{org.slug}.example")
    alice = Actor.of(
        membership_of(person, role=Membership.Role.ADMIN), SecondFactor.PROVEN
    )

    def at_some_time(run: Callable[[], None]) -> None:
        def entered() -> None:
            with org:
                run()

        world.after(OUTAGE * rng.random(), entered)

    def incident(n: int) -> None:
        told = rng.sample(places, rng.randint(1, len(places)))
        words: dict[str, Any] = {
            "payload": dict.fromkeys(("line", "subject", "text"), f"{n}")
            | {"body": {}},
            "ordering_key": f"incident:{n}",
        }
        services.notify(
            kind="report.ready",
            destination_ids=[
                d.pk for d in told if Destination.objects.usable().filter(pk=d.pk)
            ],
            dedup_key=f"open:{n}",
            closes=False,
            occurred_at=world.clock.now,
            **words,
        )

        def end() -> None:
            with org:
                services.notify_ending(
                    kind="report.ready",
                    dedup_key=f"end:{n}",
                    sequence=2,
                    occurred_at=world.clock.now,
                    **words,
                )

        world.after(timedelta(minutes=rng.uniform(0, 10)), end)

    def resend_one() -> None:
        """Rather one whose ending still waits: the two are then on their way at once."""
        ended = Delivery.objects.filter(status="failed").order_by("pk")
        waiting = Delivery.objects.filter(status="pending").values("ordering_key")
        ended = ended.filter(ordering_key__in=waiting) or ended
        if ended:
            try:
                resend.retry_delivery(alice, rng.choice(ended).pk)
            except RetryRefused, DestinationGone:
                pass

    def switch() -> None:
        place = rng.choice(places)
        row = Destination.objects.get(pk=place.pk)
        if row.deleted_at is not None:
            return
        status = "inactive" if row.status == DestinationStatus.ACTIVE else "active"
        services.change_destination(
            alice, row.pk, {"status": status}, recent_password=True
        )

    def delete() -> None:
        if Destination.objects.usable().filter(pk=places[-1].pk).exists():
            services.delete_destination(alice, places[-1].pk, confirm=True)

    for n in range(rng.randint(5, 12)):
        at_some_time(lambda n=n: incident(n))  # type: ignore[misc]
    for _ in range(rng.randint(20, 60)):
        at_some_time(resend_one)
    for _ in range(rng.choice([0, 0, 1, 3])):
        at_some_time(switch)
    if rng.random() < 0.3:
        at_some_time(delete)


def until(world: World, back: datetime) -> Callable[[httpx.Request], httpx.Response]:
    """Down until `back`, and during the outage it refuses some for good."""

    def answer(_: httpx.Request) -> httpx.Response:
        if world.chance(0.4):
            return httpx.Response(400)
        return httpx.Response(503 if world.clock.now < back else 200)

    return answer


def the_broker_is_emptied(world: World) -> None:
    world.events = [event for event in world.events if not event.message]
    heapq.heapify(world.events)


def run_until_all_ended(world: World) -> None:
    def waiting() -> int:
        n = 0
        for org in world.orgs.values():
            with org:
                n = max(n, Delivery.objects.filter(status__in=WAITING).count())
        return n

    while world.events[0].at < START + OUTAGE + timedelta(minutes=11):
        world.step()
    left = waiting()
    # Each has a try and at most one more; the hour may be used up at the start.
    bound = world.clock.now + (2 * left / MAILS_AN_HOUR + 1) * HOUR + UNUSED_AT_MOST
    while waiting():
        assert world.clock.now <= bound, f"{left} waited, {waiting()} still do"
        world.step()


REASONS: dict[DeliveryStatus, set[str]] = {
    DeliveryStatus.SENT: {""},
    DeliveryStatus.FAILED: {Reason.RECEIVER_REFUSED, Reason.RETRY_WINDOW_ENDED},
    DeliveryStatus.SKIPPED: {Reason.DESTINATION_DELETED, Reason.DESTINATION_INACTIVE},
}


def check_endings() -> None:
    """Ended for a stated reason; one that failed had an answer of its own."""
    for delivery in Delivery.objects.all():
        assert delivery.reason in REASONS[DeliveryStatus(delivery.status)]
        if delivery.status == DeliveryStatus.FAILED:
            last = delivery.attempt_rows.order_by("-number").first()
            assert last is not None and last.outcome != AttemptOutcome.SENT


@pytest.mark.parametrize("seed", SEEDS)
def test_after_any_outage_the_line_empties_and_leaves_no_place_unused(
    acme,
    globex,
    receiver: Receiver,
    clock,
    mail_on,
    mails_on_the_clock,
    published,
    django_capture_on_commit_callbacks,
    monkeypatch,
    seed,
):
    rng = random.Random(seed)
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=ALLOWED)
    )
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = MAILS_A_MINUTE
    monkeypatch.setattr(
        mail, "limits_of", lambda org: Limits(emails_per_hour=MAILS_AN_HOUR)
    )
    monkeypatch.setattr(resend, "_count", lambda: None)
    world = World(
        clock,
        rng,
        published,
        django_capture_on_commit_callbacks,
        {org.schema_name: org for org in (acme, globex)},
    )
    for org in world.orgs.values():
        with org:
            places = []
            for n in range(rng.randint(1, 3)):
                if rng.random() < 0.5:
                    places.append(
                        email_destination(f"{org.slug}{n}@example.com", f"{n}")
                    )
                    continue
                host = f"{org.slug}{n}.example"
                places.append(webhook(f"{org.slug} {n}", host))
                back = START + HOUR * rng.random() * rng.choice([0, 1])
                receiver.answer(host, until(world, back))
            outage(world, org, places)
    world.sweeps = rng.random() < 0.6
    world.after(MINUTE * rng.random(), world.sweep)
    world.after(MINUTE * rng.random(), world.wake)
    for _ in range(rng.randint(0, 2)):
        if world.sweeps:
            world.after(OUTAGE * rng.random(), lambda: the_broker_is_emptied(world))
        world.after(OUTAGE * rng.random(), marks.store.clear)
    published.clear()

    run_until_all_ended(world)

    for org in world.orgs.values():
        with org:
            check_endings()


def test_a_newer_organization_waits_for_its_own_mails_only(
    acme,
    globex,
    clock,
    receiver,
    mail_on,
    mails_on_the_clock,
    published,
    django_capture_on_commit_callbacks,
):
    """acme can fill the minute at every run, its backlog takes it an hour, and each
    of its other alerts wakes its next mail."""
    mail_on.PULSE_EMAIL_MAX_PER_MINUTE = MAILS_A_MINUTE
    orgs = {org.schema_name: org for org in (acme, globex)}
    world = World(
        clock,
        random.Random(1),
        published,
        django_capture_on_commit_callbacks,
        orgs,
        lasts=timedelta(),
        allowed=600,
        late_ms=(5, 5),  # in the queue's order
    )
    for org, mailboxes, each in ((acme, 2, 30), (globex, 1, 5)):
        with org, django_capture_on_commit_callbacks(execute=True):
            places = [
                email_destination(f"{n}@x.test", f"{n}") for n in range(mailboxes)
            ]
            for n in range(each):
                worded(places, dedup_key=f"report:{n}")
        world.take()
    with acme:
        chat = webhook("chat", "chat.example")
    for n in range(90):

        def another(n: int = n) -> None:
            with acme:
                notify([chat], dedup_key=f"other:{n}")

        world.after(timedelta(seconds=10 * n), another)
    world.after(MINUTE, world.wake)

    while clock.now < START + timedelta(minutes=15):
        world.step()

    with globex:
        assert set(Delivery.objects.values_list("status", flat=True)) == {"sent"}
    with acme:
        assert Delivery.objects.filter(
            status="sent", destination__type="email"
        ).exists()
