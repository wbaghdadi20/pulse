from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from django.db.models.signals import pre_save

from core import mail, outbound
from core.models import OutgoingMail
from notifications import deliveries, lines, services, sweep, tasks
from notifications.models import Delivery, DeliveryStatus, Destination
from tests.conftest import FakeTransport, create_destination

START = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    return settings


@dataclass
class Clock:
    """The database's clock, as the delivery machine reads it."""

    now: datetime = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def to(self, when: datetime) -> None:
        self.now = when


@pytest.fixture
def clock(monkeypatch) -> Clock:
    pinned = Clock()
    monkeypatch.setattr(deliveries, "database_clock", pinned)
    monkeypatch.setattr(services, "database_clock", pinned)
    monkeypatch.setattr(sweep, "database_clock", pinned)
    monkeypatch.setattr(lines, "database_clock", pinned)
    deliveries._rng.seed(33)
    return pinned


@pytest.fixture
def mails_on_the_clock(monkeypatch, clock) -> Iterator[None]:
    monkeypatch.setattr(mail, "database_clock", clock)

    def on_the_clock(instance: OutgoingMail, **kwargs: Any) -> None:
        if not isinstance(vars(instance)["created_at"], datetime):
            instance.created_at = clock.now

    pre_save.connect(on_the_clock, sender=OutgoingMail)
    yield
    pre_save.disconnect(on_the_clock, sender=OutgoingMail)


Answer = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


@dataclass
class Receiver:
    """Every receiver: answers by the Host a request names, in turn, the last answer
    repeating; 200 when none was given. Keeps every request."""

    answers: dict[str, list[Answer]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def answer(self, host: str, *answers: Answer) -> None:
        self.answers[host] = list(answers)

    def to(self, host: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.headers["Host"] == host]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.answers.get(request.headers["Host"]) or [httpx.Response(200)]
        given = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(given, Exception):
            raise given
        if callable(given):
            return given(request)
        return given


@pytest.fixture
def receiver(monkeypatch) -> Receiver:
    fake = Receiver()
    monkeypatch.setattr(
        outbound,
        "client",
        lambda: httpx.Client(transport=FakeTransport(fake.handle), trust_env=False),
    )
    return fake


def webhook(name: str, host: str, **fields: Any) -> Destination:
    return create_destination(name, f"https://{host}/hook/t0ken?key=s3cret", **fields)


def notify(destinations: list[Destination], **fields: Any):
    """A notification of a kind nothing renders, to these destinations."""
    values: dict[str, Any] = {
        "kind": "report.ready",
        "payload": {"body": {"report": 7}, "line": "Report 7 is ready."},
        "destination_ids": [d.pk for d in destinations],
        "dedup_key": "report:7",
        "occurred_at": START,
    } | fields
    return services.notify(**values)


@pytest.fixture
def send(
    django_capture_on_commit_callbacks, published
) -> Iterator[Callable[[Delivery], None]]:
    """Runs the task for a delivery as a message would, its after-commit work
    included (what it queues lands in `published`); reloads the row."""

    def run(delivery: Delivery) -> None:
        with django_capture_on_commit_callbacks(execute=True):
            tasks.send_delivery(delivery.pk)
        delivery.refresh_from_db()

    yield run


def due(delivery: Delivery, clock: Clock) -> None:
    """Move the clock to when the delivery is due."""
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.PENDING
    clock.to(max(clock.now, delivery.next_attempt_at))
