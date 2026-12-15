"""/ready/pipeline's `delivering`: alerts leave Pulse (docs/adr/0058).

Times are set on the rows, relative to the database clock; nothing is sent.
"""

import inspect
import itertools
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from core import pipeline
from core.db import database_clock
from notifications import services, strategies
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationType,
    Reason,
)
from tests.conftest import create_destination

KEYS = (f"report:{n}" for n in itertools.count())


@pytest.fixture(autouse=True)
def forgotten() -> Iterator[None]:
    pipeline.forget()
    yield
    pipeline.forget()


def delivering() -> pipeline.Verdict:
    return pipeline.SIGNALS["delivering"]()


def destination(kind: str = DestinationType.WEBHOOK) -> Destination:
    """Of this kind: only the counts read it, so its address never matters."""
    made = create_destination(name=next(KEYS))
    if kind == DestinationType.EMAIL:
        Destination.objects.filter(pk=made.pk).update(
            type=kind, credentials_ciphertext=None, key_id=""
        )
    else:
        Destination.objects.filter(pk=made.pk).update(type=kind)
    return made


def delivery(
    to: Destination,
    *,
    due_ago_min: float = 0,
    ordering_key: str = "incident:1",
    sequence: int = 1,
    **fields: Any,
) -> Delivery:
    """A pending delivery to `to`, due `due_ago_min` minutes ago (negative: later)."""
    notification = services.notify(
        kind="report.ready",
        payload={"body": {}, "line": "Report ready."},
        destination_ids=[to.pk],
        dedup_key=next(KEYS),
        occurred_at=database_clock(),
        ordering_key=ordering_key,
        sequence=sequence,
    )
    made = Delivery.objects.get(notification=notification)
    Delivery.objects.filter(pk=made.pk).update(
        next_attempt_at=database_clock() - timedelta(minutes=due_ago_min), **fields
    )
    return made


def sent() -> dict[str, Any]:
    return {"status": DeliveryStatus.SENT, "sent_at": database_clock()}


def attempt(
    to: Destination,
    outcome: str | None,
    *,
    ago_min: float = 1,
    error: str = "",
    status_code: int | None = None,
) -> None:
    """An attempt `ago_min` minutes ago, on a delivery of its own that has ended,
    recorded as notifications.strategies records it."""
    of = delivery(to, ordering_key=next(KEYS), **sent())
    DeliveryAttempt.objects.create(
        delivery=of,
        number=1,
        started_at=database_clock() - timedelta(minutes=ago_min),
        finished_at=None if outcome is None else database_clock(),
        outcome=outcome,
        error=error,
        status_code=status_code,
    )


def unreached(to: Destination, times: int, *, ago_min: float = 1) -> None:
    """No answer from the network: refused, unresolved, timed out."""
    errors = itertools.cycle(pipeline.NOT_REACHED)
    for _ in range(times):
        attempt(to, AttemptOutcome.ERROR, error=next(errors), ago_min=ago_min)


def answered(to: Destination, times: int, code: int) -> None:
    for _ in range(times):
        attempt(to, AttemptOutcome.REJECTED, status_code=code, error=str(code))


# --- work nobody serves -----------------------------------------------------------


@pytest.mark.django_db
def test_a_delivery_due_6_minutes_with_no_attempt_since_fails():
    delivery(destination(), due_ago_min=6)

    verdict = delivering()

    assert not verdict.ok
    assert (
        verdict.reason == "deliveries overdue and none attempted for 5 minutes in acme"
    )


@pytest.mark.django_db
def test_a_delivery_due_4_minutes_is_not_overdue_yet():
    delivery(destination(), due_ago_min=4)

    assert delivering().ok


@pytest.mark.django_db
def test_a_delivery_waiting_for_an_earlier_one_of_its_order_is_not_overdue():
    """The earlier one retries later: its follower waits, however long ago it was due."""
    to = destination()
    delivery(to, due_ago_min=-10, sequence=1)
    delivery(to, due_ago_min=20, sequence=2)

    assert delivering().ok


@pytest.mark.django_db
def test_due_deliveries_to_a_busy_destination_are_served_while_attempts_start():
    """One attempt at a time per destination: the queue behind a hanging receiver."""
    to = destination()
    for n in range(10):
        delivery(to, due_ago_min=6, ordering_key=f"incident:{n}")
    attempt(to, None, ago_min=1)

    assert delivering().ok


@pytest.mark.django_db
def test_an_attempt_more_than_5_minutes_ago_does_not_serve_overdue_work():
    to = destination()
    delivery(to, due_ago_min=6)
    attempt(to, AttemptOutcome.SENT, ago_min=6)

    assert not delivering().ok


@pytest.mark.django_db
def test_a_lease_expired_6_minutes_ago_with_no_attempt_since_fails():
    """Its process died, and no message came to take it over."""
    delivery(
        destination(),
        due_ago_min=10,
        status=DeliveryStatus.SENDING,
        lease_token=uuid.uuid4(),
        lease_expires_at=database_clock() - timedelta(minutes=6),
    )

    assert not delivering().ok


@pytest.mark.django_db
def test_a_lease_still_running_or_just_expired_is_not_overdue():
    to = destination()
    for expired_ago in (-1, 4):
        delivery(
            to,
            due_ago_min=10,
            ordering_key=next(KEYS),
            status=DeliveryStatus.SENDING,
            lease_token=uuid.uuid4(),
            lease_expires_at=database_clock() - timedelta(minutes=expired_ago),
        )

    assert delivering().ok


@pytest.mark.django_db
def test_a_delivery_rate_limited_until_later_is_not_overdue():
    delivery(destination(), due_ago_min=-30, last_error="rate_limited")

    assert delivering().ok


@pytest.mark.django_db
def test_ended_deliveries_are_never_overdue():
    to = destination()
    delivery(to, due_ago_min=60, ordering_key=next(KEYS), **sent())
    for status in (
        DeliveryStatus.FAILED,
        DeliveryStatus.EXPIRED,
        DeliveryStatus.SKIPPED,
    ):
        delivery(
            to,
            due_ago_min=60,
            ordering_key=next(KEYS),
            status=status,
            reason=Reason.RETRY_WINDOW_ENDED,
        )

    assert delivering().ok


@pytest.mark.django_db
def test_no_delivery_is_ok():
    assert delivering().ok


@pytest.mark.django_db
def test_overdue_work_in_another_organization_fails(globex):
    with globex:
        delivery(destination(), due_ago_min=6)
    attempt(destination(), AttemptOutcome.SENT, ago_min=1)

    verdict = delivering()

    assert not verdict.ok
    assert verdict.reason.endswith("in globex")


# --- a kind of destination failing for a cause no organization produces -----------


@pytest.mark.parametrize("fails", ["answer 500", "refuse connections"])
@pytest.mark.django_db
def test_one_organizations_receivers_failing_never_make_pulse_degraded(
    fails, anon, monkeypatch
):
    """No value an organization can write moves a signal (SECURITY.md 1): its own
    receivers, however many, and nothing sent anywhere."""
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    for _ in range(3):
        to = destination()
        if fails == "answer 500":
            answered(to, 4, 500)
        else:
            unreached(to, 4)

    assert delivering().ok
    assert anon.get("/ready/pipeline").status_code == 200


@pytest.mark.django_db
def test_webhook_receivers_unreached_in_3_organizations_with_none_sent_fail(
    globex, monkeypatch
):
    """Two organizations in the test database: the threshold is lowered to them."""
    monkeypatch.setattr(pipeline, "FAILING_ORGANIZATIONS", 2)
    unreached(destination(), 3)
    with globex:
        unreached(destination(), 2)

    verdict = delivering()

    assert not verdict.ok
    assert verdict.reason == (
        "webhook: 5 attempts reached no receiver in 2 organization(s) in 15 minutes, "
        "none sent"
    )


@pytest.mark.django_db
def test_webhook_receivers_unreached_in_2_organizations_hold(globex):
    unreached(destination(), 3)
    with globex:
        unreached(destination(), 3)

    assert delivering().ok


@pytest.mark.django_db
def test_one_webhook_sent_by_any_organization_holds(globex, monkeypatch):
    monkeypatch.setattr(pipeline, "FAILING_ORGANIZATIONS", 2)
    unreached(destination(), 3)
    with globex:
        unreached(destination(), 3)
        attempt(destination(), AttemptOutcome.SENT)

    assert delivering().ok


@pytest.mark.django_db
def test_slack_unreachable_fails_from_one_destination(anon, monkeypatch):
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    unreached(destination(DestinationType.SLACK), 5)

    assert delivering().reason == (
        "slack: 5 attempts could not reach Slack in 1 organization(s) in 15 minutes, "
        "none sent"
    )
    pipeline.forget()
    assert anon.get("/ready/pipeline").status_code == 503


@pytest.mark.parametrize("code", [403, 404, 410, 429, 500, 503])
@pytest.mark.django_db
def test_answers_from_slack_never_count(code):
    """A revoked token, an archived channel: an organization's own doing."""
    for _ in range(3):
        answered(destination(DestinationType.SLACK), 2, code)

    assert delivering().ok


@pytest.mark.parametrize(
    "failure",
    [
        {"outcome": AttemptOutcome.ERROR, "error": "relay_unavailable"},
        {"outcome": AttemptOutcome.ERROR, "error": "unreadable_reply"},
        {"outcome": AttemptOutcome.REJECTED, "status_code": 421, "error": "421"},
        {"outcome": AttemptOutcome.REJECTED, "status_code": 535, "error": "535"},
        {"outcome": AttemptOutcome.REJECTED, "status_code": 454, "error": "454"},
    ],
)
@pytest.mark.django_db
def test_the_relay_down_or_refusing_pulse_fails_email(failure):
    to = destination(DestinationType.EMAIL)
    for _ in range(5):
        attempt(to, **failure)

    verdict = delivering()

    assert not verdict.ok
    assert verdict.reason.startswith("email: 5 attempts failed at the relay")


@pytest.mark.parametrize(
    "failure",
    [
        {"outcome": AttemptOutcome.REJECTED, "status_code": 550, "error": "550 no"},
        {"outcome": AttemptOutcome.REJECTED, "status_code": 450, "error": "450"},
        {"outcome": AttemptOutcome.REJECTED, "status_code": 552, "error": "552 full"},
        {"outcome": AttemptOutcome.ERROR, "error": "rate_limited"},
        {"outcome": AttemptOutcome.ERROR, "error": "mail_off"},
    ],
)
@pytest.mark.django_db
def test_a_refused_recipient_or_a_limit_never_counts(failure):
    """The address is an organization's to choose; the limits are Pulse's own."""
    for _ in range(3):
        to = destination(DestinationType.EMAIL)
        for _ in range(2):
            attempt(to, **failure)

    assert delivering().ok


@pytest.mark.django_db
def test_one_email_sent_in_the_window_holds(globex):
    for _ in range(5):
        attempt(
            destination(DestinationType.EMAIL),
            AttemptOutcome.ERROR,
            error="relay_unavailable",
        )
    with globex:
        attempt(destination(DestinationType.EMAIL), AttemptOutcome.SENT)

    assert delivering().ok


@pytest.mark.django_db
def test_failures_older_than_15_minutes_are_not_counted():
    unreached(destination(DestinationType.SLACK), 5, ago_min=16)

    assert delivering().ok


@pytest.mark.django_db
def test_four_failures_are_not_enough():
    unreached(destination(DestinationType.SLACK), 4)

    assert delivering().ok


@pytest.mark.django_db
def test_failures_of_different_kinds_are_not_added_up(monkeypatch):
    monkeypatch.setattr(pipeline, "FAILING_ORGANIZATIONS", 1)
    unreached(destination(DestinationType.SLACK), 2)
    unreached(destination(DestinationType.WEBHOOK), 2)
    for _ in range(2):
        attempt(
            destination(DestinationType.EMAIL),
            AttemptOutcome.ERROR,
            error="relay_unavailable",
        )

    assert delivering().ok


@pytest.mark.django_db
def test_blocked_lease_lost_and_unfinished_attempts_are_not_failures():
    """Blocked: one destination's address is refused, its own setting. Lease lost: a
    dead process, which overdue work shows. Unfinished: no outcome yet."""
    for outcome in (AttemptOutcome.BLOCKED, AttemptOutcome.LEASE_LOST, None):
        for _ in range(5):
            attempt(destination(DestinationType.SLACK), outcome)

    assert delivering().ok


def test_each_failure_counted_is_one_the_senders_record():
    """The names are notifications.strategies' own: a renamed one would stop counting."""
    source = inspect.getsource(strategies)
    for name in pipeline.NOT_REACHED + pipeline.RELAY_DOWN:
        assert f'unanswered("{name}")' in source, name


# --- the endpoint -----------------------------------------------------------------


@pytest.mark.django_db
def test_delivering_is_listed_with_the_other_signals(monkeypatch):
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    delivery(destination(), due_ago_min=6)

    assert pipeline.verdicts() == {
        "scheduler": True,
        "checking": True,
        "redis": True,
        "delivering": False,
    }
