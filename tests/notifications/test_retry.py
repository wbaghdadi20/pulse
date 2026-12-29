"""Sending a failed or expired delivery again: POST /t/<slug>/deliveries/<id>/retry/.
Deliveries are made and sent through the real machine (`send_delivery`) against the
fake receiver, on the pinned database clock. Retries racing claims, each other and a
destination's change: test_retry_races.py."""

import json
import logging
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from redis.exceptions import ConnectionError as RedisConnectionError

from accounts.models import User
from audit.models import AuditEvent
from core import ratelimit
from core.db import database_clock
from monitors import alerting, incident_rules
from monitors.models import Alert, Incident, Monitor
from notifications import history, resend
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    Notification,
    Reason,
)
from orgs.limits import Limits
from orgs.models import Membership
from tests.conftest import (
    OWNER_EMAIL,
    client_for,
    client_with_key,
    create_api_key,
    create_monitor,
    membership_of,
)
from tests.notifications.conftest import START, due, notify, webhook
from tests.notifications.test_dead_worker import kills_its_worker, try_until_it_ends
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.example"
SEND = "notifications.tasks.send_delivery"


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


def made(destination: Destination, n: int = 1) -> Delivery:
    (delivery,) = notify([destination], dedup_key=f"report:{n}").deliveries.all()
    assert isinstance(delivery, Delivery)
    return delivery


def failed(destination: Destination, send, receiver, n: int = 1) -> Delivery:
    """Refused for good by its receiver at its first attempt."""
    receiver.answer(HOST, httpx.Response(400))
    delivery = made(destination, n)
    send(delivery)
    assert delivery.status == DeliveryStatus.FAILED
    receiver.answer(HOST, httpx.Response(200))
    return delivery


def retry(api, delivery: Delivery) -> Any:
    response = api.post(f"/deliveries/{delivery.pk}/retry/")
    if response.status_code == 202:
        assert response["Cache-Control"] == "no-store"
    return response


def refused(api, delivery: Delivery) -> tuple[int, str | None]:
    response = retry(api, delivery)
    return response.status_code, response.json().get("code")


def attempt_rows(delivery: Delivery) -> list[tuple[Any, ...]]:
    return list(
        DeliveryAttempt.objects.filter(delivery=delivery)
        .order_by("number")
        .values_list(
            "number",
            "started_at",
            "finished_at",
            "outcome",
            "status_code",
            "error",
            "duration_ms",
            "target_shown",
        )
    )


# --- a new cycle on the same row -------------------------------------------------------


def test_a_failed_delivery_is_sent_again_its_attempts_numbered_on(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    before = attempt_rows(delivery)

    response = retry(api, delivery)

    assert response.status_code == 202
    assert response.json() == {"id": delivery.pk, "status": "pending"}
    send(delivery)
    assert delivery.status == DeliveryStatus.SENT
    assert attempt_rows(delivery)[:1] == before
    assert [row[0] for row in attempt_rows(delivery)] == [1, 2]
    first, second = receiver.to(HOST)
    assert first.headers["webhook-id"] == second.headers["webhook-id"]
    assert first.headers["webhook-id"] == str(delivery.public_id)


def test_one_given_up_after_its_workers_deaths_is_sent_by_hand_with_a_new_count(
    api, hook, receiver, clock
):
    receiver.answer(HOST, kills_its_worker)
    delivery = made(hook)
    try_until_it_ends(delivery, clock)
    assert (delivery.status, delivery.reason) == ("failed", "send_failed")

    assert retry(api, delivery).status_code == 202

    receiver.answer(HOST, *[kills_its_worker] * 19, httpx.Response(200))
    try_until_it_ends(delivery, clock)
    assert delivery.status == DeliveryStatus.SENT
    assert [row[0] for row in attempt_rows(delivery)] == list(range(1, 41))


def test_a_retry_starts_a_new_cycle_and_keeps_what_was_tried(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    clock.advance(minutes=20)

    retry(api, delivery)

    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.PENDING
    assert (delivery.reason, delivery.last_error, delivery.last_status_code) == (
        "",
        "",
        None,
    )
    assert (delivery.cycle_attempts, delivery.cycle_started_at) == (0, None)
    assert delivery.next_attempt_at == delivery.age_from == clock.now
    assert (delivery.attempts, delivery.sent_at) == (1, None)


def test_a_retry_is_queued_after_its_commit_from_its_organization(
    api,
    acme,
    hook,
    receiver,
    clock,
    send,
    published,
    django_capture_on_commit_callbacks,
):
    delivery = failed(hook, send, receiver)
    published.clear()

    with django_capture_on_commit_callbacks(execute=True):
        retry(api, delivery)

    (message,) = [p for p in published if p.task == SEND]
    assert message.args == (delivery.pk,)
    assert message.schema == acme.schema_name


def test_an_expired_delivery_older_than_the_age_limit_is_sent(
    api, hook, receiver, clock, send, settings
):
    delivery = made(hook)
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS + 1)
    send(delivery)
    assert (delivery.status, delivery.reason) == ("expired", Reason.NOT_SENT_IN_TIME)

    assert retry(api, delivery).status_code == 202
    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert len(receiver.to(HOST)) == 1


def until_ended(delivery: Delivery, send, clock) -> None:
    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        send(delivery)


def test_failed_at_the_end_of_its_window_it_is_still_resent_30_days_later(
    api, hook, receiver, clock, send
):
    """The receiver is down for the whole window, then fixed."""
    receiver.answer(HOST, httpx.Response(503))
    delivery = made(hook)
    until_ended(delivery, send, clock)
    assert (delivery.status, delivery.reason) == ("failed", "retry_window_ended")
    tried = delivery.attempts
    first_cycle = attempt_rows(delivery)
    receiver.answer(HOST, httpx.Response(200))
    clock.advance(days=30)

    listed = api.get("/deliveries/", {"status": "failed"}).json()["results"]
    assert [item["id"] for item in listed] == [delivery.pk]
    assert retry(api, delivery).status_code == 202
    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert attempt_rows(delivery)[:tried] == first_cycle
    cycles = api.get(f"/deliveries/{delivery.pk}/").json()["cycles"]
    assert cycles == [
        {
            "first_attempt": 1,
            "last_attempt": tried,
            "ended_status": "failed",
            "reason": "retry_window_ended",
            "error": "503",
            "retried_by": OWNER_EMAIL,
            "retried_at": cycles[0]["retried_at"],
        },
        {
            "first_attempt": tried + 1,
            "last_attempt": tried + 1,
            "ended_status": "sent",
            "reason": "",
            "error": "",
            "retried_by": None,
            "retried_at": None,
        },
    ]
    assert cycles[0]["retried_at"] is not None


def test_an_expired_delivery_never_tried_ends_a_cycle_with_no_attempt(
    api, hook, clock, send, settings
):
    delivery = made(hook)
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS + 1)
    send(delivery)

    retry(api, delivery)

    first, current = api.get(f"/deliveries/{delivery.pk}/").json()["cycles"]
    assert (first["first_attempt"], first["last_attempt"]) == (None, None)
    assert (first["ended_status"], first["reason"]) == ("expired", "not_sent_in_time")
    assert (current["ended_status"], current["first_attempt"]) == (None, None)


def test_a_delivery_retried_twice_has_three_cycles(api, hook, receiver, clock, send):
    delivery = failed(hook, send, receiver)
    receiver.answer(HOST, httpx.Response(400))
    retry(api, delivery)
    send(delivery)
    receiver.answer(HOST, httpx.Response(200))
    retry(api, delivery)
    send(delivery)

    cycles = api.get(f"/deliveries/{delivery.pk}/").json()["cycles"]

    assert [(c["first_attempt"], c["last_attempt"]) for c in cycles] == [
        (1, 1),
        (2, 2),
        (3, 3),
    ]
    assert [c["ended_status"] for c in cycles] == ["failed", "failed", "sent"]


def test_the_detail_reads_as_many_queries_after_two_retries_as_before(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    with CaptureQueriesContext(connection) as before:
        api.get(f"/deliveries/{delivery.pk}/")
    receiver.answer(HOST, httpx.Response(400))
    for _ in range(2):
        retry(api, delivery)
        send(delivery)

    with CaptureQueriesContext(connection) as after:
        detail = api.get(f"/deliveries/{delivery.pk}/").json()

    assert len(detail["cycles"]) == 3
    assert len(after.captured_queries) == len(before.captured_queries)


# --- refusals, in their order ----------------------------------------------------------


def test_an_unknown_delivery_is_404(api, acme):
    assert api.post("/deliveries/999999/retry/").status_code == 404


def test_another_organizations_delivery_is_404(api, acme, globex):
    with globex:
        theirs = made(webhook("Theirs", "theirs.example"))
    assert not Delivery.objects.filter(pk=theirs.pk).exists()

    assert api.post(f"/deliveries/{theirs.pk}/retry/").status_code == 404


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (DeliveryStatus.PENDING, "in_progress"),
        (DeliveryStatus.SENDING, "in_progress"),
        (DeliveryStatus.SENT, "already_sent"),
        (DeliveryStatus.SKIPPED, "not_retryable"),
    ],
)
def test_only_failed_and_expired_deliveries_are_retried(
    api, hook, receiver, clock, send, status, code
):
    delivery = failed(hook, send, receiver)
    Delivery.objects.filter(pk=delivery.pk).update(
        status=status,
        reason=Reason.DESTINATION_INACTIVE if status == DeliveryStatus.SKIPPED else "",
        lease_token=delivery.public_id if status == DeliveryStatus.SENDING else None,
        lease_expires_at=clock.now if status == DeliveryStatus.SENDING else None,
        sent_at=clock.now if status == DeliveryStatus.SENT else None,
    )

    assert refused(api, delivery) == (409, code)


def test_a_delivery_to_an_inactive_destination_is_refused(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)

    assert refused(api, delivery) == (409, "destination_inactive")


def test_a_delivery_to_a_deleted_destination_is_404_before_any_409(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.SKIPPED, reason=Reason.DESTINATION_DELETED
    )
    Destination.objects.filter(pk=hook.pk).update(
        deleted_at=clock.now, purge_after=clock.now + timedelta(days=30)
    )

    response = retry(api, delivery)

    assert response.status_code == 404
    assert response.json() == {
        "detail": f"Delivery {delivery.pk} went to destination {hook.pk}, which was "
        "deleted."
    }


def test_a_delivery_to_a_purged_destination_is_404(api, hook, receiver, clock, send):
    delivery = failed(hook, send, receiver)
    Destination.objects.filter(pk=hook.pk).update(
        deleted_at=clock.now - timedelta(days=31),
        purge_after=clock.now - timedelta(days=1),
        purged_at=clock.now,
        credentials_ciphertext=None,
        key_id="",
        config={},
    )

    assert retry(api, delivery).status_code == 404


def purged_content(delivery: Delivery) -> None:
    history.strip_notifications(
        Notification.objects.filter(pk=delivery.notification_id), database_clock()
    )


def test_a_delivery_whose_content_a_purge_removed_is_refused(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    purged_content(delivery)

    assert refused(api, delivery) == (409, "content_purged")


def test_a_skipped_delivery_of_purged_content_is_not_retryable_first(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.SKIPPED, reason=Reason.MONITOR_DELETED
    )
    purged_content(delivery)

    assert refused(api, delivery) == (409, "not_retryable")


def test_purged_content_comes_before_an_inactive_destination(
    api, hook, receiver, clock, send
):
    delivery = failed(hook, send, receiver)
    purged_content(delivery)
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)

    assert refused(api, delivery) == (409, "content_purged")


def test_a_refused_retry_changes_nothing_and_records_nothing(
    api, hook, receiver, clock, send, published
):
    delivery = failed(hook, send, receiver)
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)
    published.clear()
    row = Delivery.objects.filter(pk=delivery.pk).values().get()

    retry(api, delivery)

    assert Delivery.objects.filter(pk=delivery.pk).values().get() == row
    assert not AuditEvent.objects.filter(action="delivery.retried").exists()
    assert published == []


# --- an incident's opening and its ending ----------------------------------------------


@pytest.fixture
def incident(acme, clock) -> Incident:
    monitor = create_monitor()
    return Incident.objects.create(monitor=monitor, cause="timeout", opened_at=START)


def alert(incident: Incident, kind: Alert.Kind) -> Delivery:
    queued = alerting.queue_alert(incident, kind)
    assert queued is not None and queued.notification_id is not None
    return Delivery.objects.get(notification_id=queued.notification_id)


def resolved(incident: Incident, clock) -> Delivery:
    incident_rules.resolve_incident(incident, now=clock.now)
    return Delivery.objects.get(
        notification__ordering_key=f"incident:{incident.pk}", sequence=2
    )


def bodies(receiver) -> list[tuple[str, str]]:
    return [
        (body["event"], body["incident_state"])
        for body in (json.loads(r.content) for r in receiver.to(HOST))
    ]


def test_a_failed_opening_after_its_ending_was_sent_is_superseded(
    api, hook, incident, receiver, clock, send
):
    receiver.answer(HOST, httpx.Response(400))
    opening = alert(incident, Alert.Kind.OPENED)
    send(opening)
    receiver.answer(HOST, httpx.Response(200))
    clock.advance(minutes=5)
    send(resolved(incident, clock))

    assert refused(api, opening) == (409, "superseded")


def test_a_failed_opening_retried_brings_its_failed_ending_after_it(
    api, hook, incident, receiver, clock, send
):
    receiver.answer(HOST, httpx.Response(400))
    opening = alert(incident, Alert.Kind.OPENED)
    send(opening)
    clock.advance(minutes=5)
    ending = resolved(incident, clock)
    send(ending)
    assert ending.status == DeliveryStatus.FAILED
    receiver.answer(HOST, httpx.Response(200))
    receiver.requests.clear()

    assert retry(api, opening).status_code == 202
    ending.refresh_from_db()
    assert ending.status == DeliveryStatus.PENDING
    send(ending)
    assert ending.status == DeliveryStatus.PENDING, "it waits for the opening"
    send(opening)
    send(ending)

    assert bodies(receiver) == [
        ("incident.opened", "resolved"),
        ("incident.resolved", "resolved"),
    ]
    entries = AuditEvent.objects.filter(action="delivery.retried").order_by("pk")
    assert [(e.target_id, e.actor_email) for e in entries] == [
        (opening.pk, OWNER_EMAIL),
        (ending.pk, "system"),
    ]
    assert entries[0].changes["endings_rearmed"] == {"after": [ending.pk]}


def test_an_opening_that_expired_untried_gets_its_ending_made_when_retried(
    api, hook, incident, receiver, clock, send, settings
):
    """Never tried, it was owed no ending, so the ending has no delivery to it."""
    opening = alert(incident, Alert.Kind.OPENED)
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS + 1)
    send(opening)
    assert opening.status == DeliveryStatus.EXPIRED
    incident_rules.resolve_incident(incident, now=clock.now)
    assert Delivery.objects.count() == 1

    assert retry(api, opening).status_code == 202
    ending = Delivery.objects.exclude(pk=opening.pk).get()
    assert (ending.status, ending.sequence) == (DeliveryStatus.PENDING, 2)
    assert ending.age_from == ending.next_attempt_at == clock.now
    send(opening)
    send(ending)

    assert bodies(receiver) == [
        ("incident.opened", "resolved"),
        ("incident.resolved", "resolved"),
    ]
    (entry,) = AuditEvent.objects.filter(action="delivery.retried")
    assert entry.changes["ending_made"] == {"after": ending.pk}


def test_a_skipped_ending_stays_skipped(api, hook, incident, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(400))
    opening = alert(incident, Alert.Kind.OPENED)
    send(opening)
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)
    ending = resolved(incident, clock)
    assert ending.status == DeliveryStatus.SKIPPED
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.ACTIVE)
    receiver.answer(HOST, httpx.Response(200))
    receiver.requests.clear()

    assert retry(api, opening).status_code == 202
    send(opening)

    ending.refresh_from_db()
    assert ending.status == DeliveryStatus.SKIPPED
    assert bodies(receiver) == [("incident.opened", "resolved")]


def test_an_ending_is_retried_alone(api, hook, incident, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(400))
    opening = alert(incident, Alert.Kind.OPENED)
    send(opening)
    ending = resolved(incident, clock)
    send(ending)
    receiver.answer(HOST, httpx.Response(200))
    receiver.requests.clear()

    assert retry(api, ending).status_code == 202
    send(ending)

    opening.refresh_from_db()
    assert opening.status == DeliveryStatus.FAILED
    assert bodies(receiver) == [("incident.resolved", "resolved")]


# --- the hourly count ------------------------------------------------------------------


@pytest.fixture
def two_an_hour(monkeypatch) -> None:
    monkeypatch.setattr(
        resend, "limits_of", lambda org: Limits(manual_retries_per_hour=2)
    )
    # In one hour's window, whatever the hour of the run.
    monkeypatch.setattr(resend, "counts_clock", lambda: 1_800_000_030.0)


def test_past_the_hours_retries_the_next_waits(
    api, hook, receiver, clock, send, two_an_hour
):
    first, second, third = (failed(hook, send, receiver, n) for n in (1, 2, 3))
    assert retry(api, first).status_code == 202
    assert retry(api, second).status_code == 202

    response = retry(api, third)

    assert response.status_code == 429
    assert response.json()["limit"] == "manual_retries_per_hour"
    assert int(response["Retry-After"]) > 0
    third.refresh_from_db()
    assert third.status == DeliveryStatus.FAILED


def test_a_refused_retry_spends_no_count(api, hook, receiver, clock, send, two_an_hour):
    first, second = (failed(hook, send, receiver, n) for n in (1, 2))
    sent = made(hook, 3)
    send(sent)
    for _ in range(3):
        assert refused(api, sent) == (409, "already_sent")

    assert retry(api, first).status_code == 202
    assert retry(api, second).status_code == 202


def test_counts_are_per_organization(
    api, acme, globex, hook, receiver, clock, send, monkeypatch
):
    monkeypatch.setattr(
        resend, "limits_of", lambda org: Limits(manual_retries_per_hour=1)
    )
    assert retry(api, failed(hook, send, receiver)).status_code == 202
    admin = User.objects.create_user("admin@globex.test")
    membership_of(admin, globex, role=Membership.Role.ADMIN)
    with globex:
        receiver.answer(HOST, httpx.Response(400))
        theirs = made(webhook("Theirs", HOST))
        send(theirs)

    response = client_for(admin, "globex").post(f"/deliveries/{theirs.pk}/retry/")

    assert response.status_code == 202


def test_without_redis_a_retry_is_refused_with_503(
    api, hook, receiver, clock, send, monkeypatch
):
    delivery = failed(hook, send, receiver)

    def down(*args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("down")

    monkeypatch.setattr(ratelimit, "fixed_window", down)

    response = retry(api, delivery)

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    delivery.refresh_from_db()
    assert delivery.status == DeliveryStatus.FAILED


# --- who may, and what is recorded -----------------------------------------------------


def test_a_member_and_a_key_are_refused(acme, hook, receiver, clock, send):
    delivery = failed(hook, send, receiver)
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))
    _, secret = create_api_key("admin")

    assert member.post(f"/deliveries/{delivery.pk}/retry/").json()["code"] == (
        "role_not_allowed"
    )
    by_key = client_with_key(secret).post(f"/deliveries/{delivery.pk}/retry/")
    assert by_key.json()["code"] == "key_not_allowed"


def test_the_audit_entry_keeps_the_cycle_that_ended(api, hook, receiver, clock, send):
    delivery = failed(hook, send, receiver)

    retry(api, delivery)

    (entry,) = AuditEvent.objects.filter(action="delivery.retried")
    assert (entry.target_type, entry.target_id) == ("delivery", delivery.pk)
    assert (entry.actor_email, entry.actor_role) == (OWNER_EMAIL, "owner")
    assert entry.changes == {
        "status": {"before": "failed", "after": "pending"},
        "reason": {"before": "receiver_refused", "after": ""},
        "last_status_code": {"before": 400, "after": None},
        "cycle_attempts": {"before": 1, "after": 0},
        "attempts": {"before": 1},
    }


def test_the_log_line_names_ids_and_never_the_url(
    api, hook, receiver, clock, send, caplog
):
    delivery = failed(hook, send, receiver)

    with caplog.at_level(logging.INFO, logger="notifications.resend"):
        retry(api, delivery)

    (line,) = [
        r for r in caplog.records if r.msg.startswith("delivery_retry_requested")
    ]
    assert line.delivery == delivery.pk
    assert line.membership_id is not None
    assert HOST not in caplog.text and "t0ken" not in caplog.text


# --- what the log shows of a stripped delivery -----------------------------------------


RELAY_ERROR = "550 5.1.1 <oncall@client-x.example>: mailbox unknown"


def retried_with_a_relay_error(api, hook, receiver, clock, send) -> Delivery:
    delivery = failed(hook, send, receiver)
    Delivery.objects.filter(pk=delivery.pk).update(last_error=RELAY_ERROR)
    DeliveryAttempt.objects.filter(delivery=delivery).update(error=RELAY_ERROR)
    retry(api, delivery)
    receiver.answer(HOST, httpx.Response(400))
    send(delivery)
    return delivery


def test_an_ended_cycle_shows_its_last_attempts_error_and_who_retried(
    api, hook, receiver, clock, send
):
    delivery = retried_with_a_relay_error(api, hook, receiver, clock, send)

    first, current = api.get(f"/deliveries/{delivery.pk}/").json()["cycles"]

    assert (first["error"], first["retried_by"]) == (RELAY_ERROR, OWNER_EMAIL)
    assert (current["first_attempt"], current["error"]) == (2, "400")


def test_a_stripped_deliverys_cycles_show_neither_error_nor_person(
    api, hook, receiver, clock, send
):
    delivery = retried_with_a_relay_error(api, hook, receiver, clock, send)
    purged_content(delivery)
    history.strip_deliveries(Delivery.objects.filter(pk=delivery.pk))
    history.strip_attempts(DeliveryAttempt.objects.filter(delivery=delivery))

    answer = api.get(f"/deliveries/{delivery.pk}/")

    text = answer.content.decode()
    assert RELAY_ERROR not in text and OWNER_EMAIL not in text and HOST not in text
    first, current = answer.json()["cycles"]
    assert (first["ended_status"], first["reason"]) == ("failed", "receiver_refused")
    assert (first["error"], first["retried_by"]) == ("", None)
    assert first["retried_at"] is not None


def test_a_purged_destinations_deliveries_show_neither_error_nor_person(
    api, hook, receiver, clock, send
):
    delivery = retried_with_a_relay_error(api, hook, receiver, clock, send)
    Destination.objects.filter(pk=hook.pk).update(
        deleted_at=clock.now - timedelta(days=31),
        purge_after=clock.now - timedelta(days=1),
        purged_at=clock.now,
        credentials_ciphertext=None,
        key_id="",
        config={},
    )
    history.strip_deliveries(Delivery.objects.filter(pk=delivery.pk))
    history.strip_attempts(DeliveryAttempt.objects.filter(delivery=delivery))

    text = api.get(f"/deliveries/{delivery.pk}/").content.decode()

    assert RELAY_ERROR not in text and OWNER_EMAIL not in text


def test_a_monitors_deliveries_name_it_and_say_when_their_content_was_purged(
    api, hook, incident, receiver, clock, send
):
    opening = alert(incident, Alert.Kind.OPENED)
    monitor: Monitor = incident.monitor
    item = api.get(f"/deliveries/{opening.pk}/").json()
    assert (item["monitor_id"], item["content_purged_at"]) == (monitor.pk, None)

    purged_content(opening)

    (listed,) = api.get("/deliveries/").json()["results"]
    assert listed["monitor_id"] == monitor.pk
    assert listed["content_purged_at"] is not None


def test_a_delivery_about_no_monitor_names_none(api, hook):
    made(hook)

    (item,) = api.get("/deliveries/").json()["results"]

    assert item["monitor_id"] is None
