"""The delivery log: GET /t/<slug>/deliveries/ and its detail. Deliveries are made and
sent through the real machine (`send_delivery`) against the fake receiver, on the
pinned database clock. Who may read it: here and in tests/orgs/test_every_route.py."""

import json
import logging
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from notifications.models import (
    Delivery,
    DeliveryStatus,
    Destination,
    DestinationStatus,
)
from orgs.models import Membership
from tests.conftest import client_with_key, create_api_key
from tests.notifications.conftest import START, due, notify, webhook
from tests.notifications.test_channels import email_destination, slack_destination
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.example"
OTHER = "other.acme.example"
KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


def made(destination: Destination, n: int = 1, **fields) -> Delivery:
    (delivery,) = notify(
        [destination], dedup_key=f"report:{n}", **fields
    ).deliveries.all()
    assert isinstance(delivery, Delivery)
    return delivery


def log(api, **query: Any) -> dict[str, Any]:
    response = api.get("/deliveries/", query)
    assert response.status_code == 200, response.content
    assert response["Cache-Control"] == "no-store"
    answer: dict[str, Any] = response.json()
    return answer


def ids(answer: dict[str, Any]) -> list[int]:
    return [item["id"] for item in answer["results"]]


# --- what an item says ---------------------------------------------------------------


def test_a_delivery_waiting_after_a_failure_says_when_it_is_tried_again(
    api, hook, receiver, clock, send, settings
):
    receiver.answer(HOST, httpx.Response(503))
    delivery = made(hook)
    send(delivery)

    (item,) = log(api)["results"]

    assert item == {
        "id": delivery.pk,
        "delivery_id": str(delivery.public_id),
        "event_id": str(delivery.notification.public_id),
        "notification_id": delivery.notification_id,
        "kind": "report.ready",
        "monitor_id": None,
        "destination": {
            "id": hook.pk,
            "name": "On-call",
            "layer": "organization",
            "type": "webhook",
        },
        "status": "pending",
        "reason": "",
        "attempts": 1,
        "last_status_code": 503,
        "last_error": "503",
        "created_at": item["created_at"],
        "sent_at": None,
        "confirmed_by": None,
        "next_attempt_at": delivery.next_attempt_at.isoformat().replace("+00:00", "Z"),
        "retry_until": (
            START + timedelta(minutes=settings.PULSE_DELIVERY_RETRY_MINUTES)
        )
        .isoformat()
        .replace("+00:00", "Z"),
        "expires_at": (
            delivery.age_from + timedelta(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS)
        )
        .isoformat()
        .replace("+00:00", "Z"),
        "fallback": False,
        "content_purged_at": None,
    }


def test_a_delivery_made_by_the_fallback_says_so_in_the_list_and_the_detail(api, hook):
    delivery = made(hook)
    Delivery.objects.filter(pk=delivery.pk).update(fallback=True)

    (item,) = log(api)["results"]

    assert item["fallback"] is True
    assert api.get(f"/deliveries/{delivery.pk}/").json()["fallback"] is True


def test_a_delivery_never_tried_has_no_retry_window_yet(api, hook):
    made(hook)

    (item,) = log(api)["results"]

    assert item["status"] == "pending"
    assert item["retry_until"] is None
    assert item["next_attempt_at"] is not None
    assert item["expires_at"] is not None


def test_a_sent_webhook_was_confirmed_by_its_receiver_and_waits_for_nothing(
    api, hook, receiver, clock, send
):
    send(made(hook))

    (item,) = log(api)["results"]

    assert item["status"] == "sent"
    assert item["sent_at"] is not None
    assert item["confirmed_by"] == "receiver"
    assert (item["next_attempt_at"], item["retry_until"], item["expires_at"]) == (
        None,
        None,
        None,
    )


def test_a_sent_slack_message_was_confirmed_by_slack(api, acme, receiver, clock, send):
    send(made(slack_destination()))

    assert log(api)["results"][0]["confirmed_by"] == "receiver"


def test_a_sent_email_was_confirmed_by_the_relay_only(api, acme, mail_on, clock, send):
    mailbox = email_destination()
    send(made(mailbox, payload={"subject": "[Pulse] report", "text": "Report 7."}))

    (item,) = log(api)["results"]

    assert (item["status"], item["confirmed_by"]) == ("sent", "relay")
    assert item["destination"]["type"] == "email"


def test_a_failed_delivery_says_why(api, hook, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(410))
    send(made(hook))

    (item,) = log(api)["results"]

    assert (item["status"], item["reason"], item["last_status_code"]) == (
        "failed",
        "receiver_refused",
        410,
    )
    assert item["confirmed_by"] is None
    assert item["next_attempt_at"] is None


def test_a_delivery_past_its_age_limit_expired(api, hook, receiver, clock, send):
    delivery = made(hook)
    clock.to(START + timedelta(hours=48))
    send(delivery)

    (item,) = log(api)["results"]

    assert (item["status"], item["reason"], item["attempts"]) == (
        "expired",
        "not_sent_in_time",
        0,
    )
    assert receiver.requests == []


def test_a_delivery_to_a_destination_switched_off_was_skipped(
    api, hook, receiver, clock, send
):
    delivery = made(hook)
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)
    send(delivery)

    (item,) = log(api)["results"]

    assert (item["status"], item["reason"]) == ("skipped", "destination_inactive")


def test_a_delivery_to_a_deleted_destination_is_listed_under_its_name(api, hook, clock):
    made(hook)
    Destination.objects.filter(pk=hook.pk).update(
        deleted_at=START, purge_after=START + timedelta(days=7)
    )

    (item,) = log(api)["results"]

    assert item["destination"]["name"] == "On-call"


# --- the detail ----------------------------------------------------------------------


def test_the_detail_lists_each_attempt_in_order_with_where_it_went(
    api, hook, receiver, clock, send
):
    receiver.answer(HOST, httpx.Response(503), httpx.Response(200))
    delivery = made(hook)
    send(delivery)
    due(delivery, clock)
    send(delivery)

    response = api.get(f"/deliveries/{delivery.pk}/")

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    detail = response.json()
    assert detail["status"] == "sent"
    assert detail["attempts"] == 2
    first, second = detail["attempt_list"]
    assert first == {
        "number": 1,
        "started_at": "2026-12-14T10:00:00Z",
        "finished_at": "2026-12-14T10:00:00Z",
        "outcome": "rejected",
        "status_code": 503,
        "error": "503",
        "duration_ms": first["duration_ms"],
        "url": "https://hooks.example.com/…",
        "to": None,
    }
    assert (second["number"], second["outcome"], second["status_code"]) == (
        2,
        "sent",
        200,
    )


def test_an_email_attempt_shows_the_address_it_went_to(api, acme, mail_on, clock, send):
    delivery = made(email_destination("oncall@acme.test"))
    send(delivery)

    (attempt,) = api.get(f"/deliveries/{delivery.pk}/").json()["attempt_list"]

    assert (attempt["url"], attempt["to"]) == (None, "oncall@acme.test")


def test_the_detail_has_the_cycle_running_now(api, hook, receiver, clock, send):
    receiver.answer(HOST, httpx.Response(410))
    delivery = made(hook)
    send(delivery)

    detail = api.get(f"/deliveries/{delivery.pk}/").json()

    assert detail["cycles"] == [
        {
            "first_attempt": 1,
            "last_attempt": 1,
            "ended_status": "failed",
            "reason": "receiver_refused",
            "error": "410",
            "retried_by": None,
            "retried_at": None,
        }
    ]


def test_a_cycle_without_attempts_names_none(api, hook):
    delivery = made(hook)

    (cycle,) = api.get(f"/deliveries/{delivery.pk}/").json()["cycles"]

    assert (cycle["first_attempt"], cycle["last_attempt"], cycle["ended_status"]) == (
        None,
        None,
        None,
    )


def test_an_unknown_delivery_is_404(api, acme):
    response = api.get("/deliveries/999999/")

    assert response.status_code == 404
    assert response.json() == {"detail": "Delivery 999999 not found."}


def test_another_organizations_delivery_is_404(api, acme, globex):
    with globex:
        theirs = made(webhook("Theirs", "globex.example"))

    response = api.get(f"/deliveries/{theirs.pk}/")

    assert response.status_code == 404
    assert theirs.pk not in ids(log(api))


# --- filters and pages ---------------------------------------------------------------


def test_each_filter_lists_only_what_it_names(api, hook, receiver, clock, send):
    other = webhook("Other", OTHER)
    receiver.answer(OTHER, httpx.Response(410))
    sent = made(hook, 1)
    send(sent)
    failed = made(other, 2)
    send(failed)
    started = made(hook, 3, kind="job.started")

    assert ids(log(api, destination=other.pk)) == [failed.pk]
    assert ids(log(api, status="failed")) == [failed.pk]
    assert ids(log(api, status="pending")) == [started.pk]
    assert ids(log(api, kind="job.started")) == [started.pk]
    assert ids(log(api, destination=hook.pk, status="sent")) == [sent.pk]
    assert ids(log(api)) == [started.pk, failed.pk, sent.pk]


def test_from_is_inclusive_and_to_exclusive_on_the_creation_time(api, hook):
    rows = [made(hook, n) for n in range(3)]
    for hours, delivery in enumerate(rows):
        Delivery.objects.filter(pk=delivery.pk).update(
            created_at=START + timedelta(hours=hours)
        )

    answer = log(api, **{"from": "2026-12-14T11:00:00Z", "to": "2026-12-14T12:00:00Z"})
    with_offset = log(api, **{"from": "2026-12-14T12:00:00+01:00"})

    assert ids(answer) == [rows[1].pk]
    assert ids(with_offset) == [rows[2].pk, rows[1].pk]


@pytest.mark.parametrize(
    "query, errors",
    [
        ({"destination": "x"}, {"destination": ["A valid integer is required."]}),
        (
            {"destination": "0"},
            {"destination": ["Ensure this value is greater than or equal to 1."]},
        ),
        ({"status": "lost"}, {"status": ['"lost" is not a valid choice.']}),
        ({"kind": "Incident Opened"}, {"kind": ["A kind, as `incident.opened`."]}),
        (
            {"from": "yesterday"},
            {"from": ["A time as 2026-12-14T10:00:00Z, with its offset."]},
        ),
        (
            {"to": "2026-12-14T10:00:00"},
            {"to": ["A time as 2026-12-14T10:00:00Z, with its offset."]},
        ),
        (
            {"from": "2026-12-14T10:00:00Z", "to": "2026-12-14T10:00:00Z"},
            {"to": ["Must be later than `from`."]},
        ),
        (
            {"before": "0"},
            {"before": ["Must be the id of the last row seen, from `next`."]},
        ),
    ],
)
def test_a_bad_filter_is_refused_naming_it(api, acme, query, errors):
    response = api.get("/deliveries/", query)

    assert response.status_code == 400
    assert response.json() == errors


def test_pages_of_100_walk_every_delivery_newest_first(api, hook):
    rows = [made(hook, n).pk for n in range(101)]

    first = log(api, limit=101)
    second = api.get(first["next"]).json()

    assert len(first["results"]) == 100
    assert ids(first) + ids(second) == list(reversed(rows))
    assert second["next"] is None


def test_the_log_is_empty_before_anything_is_sent(api, acme):
    assert log(api) == {"next": None, "results": []}


# --- what is never shown -------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500, text="internal t0ken s3cret"), httpx.Response(410)],
)
def test_no_answer_holds_the_url_token_or_secret(
    api, hook, receiver, clock, send, caplog, answer
):
    caplog.set_level(logging.DEBUG)
    receiver.answer(HOST, answer)
    delivery = made(hook)
    send(delivery)
    while delivery.status == DeliveryStatus.PENDING:
        due(delivery, clock)
        send(delivery)

    shown = (
        json.dumps(log(api)) + api.get(f"/deliveries/{delivery.pk}/").content.decode()
    )

    logged = "\n".join(
        f"{r.getMessage()} {vars(r)}" for r in caplog.records if r.name != "httpx"
    )
    for secret in ("t0ken", "s3cret", "whsec_test", "/hook/", "internal"):
        assert secret not in shown
        assert secret not in logged


# --- queries and who may read --------------------------------------------------------


def queries(read: Any) -> int:
    with CaptureQueriesContext(connection) as seen:
        read()
    return len(seen.captured_queries)


def test_the_list_reads_as_many_queries_for_seven_rows_as_for_one(
    api, hook, receiver, clock, send, mail_on
):
    """Every query is counted: a destination or notification read per row would
    show here."""
    receiver.answer(HOST, httpx.Response(503))
    send(made(hook))
    one = queries(lambda: log(api))
    others = [slack_destination("#ops"), email_destination("ops@acme.test"), hook]
    for n, destination in enumerate(others * 2, start=10):
        send(made(destination, n))

    assert len(log(api)["results"]) == 7
    assert queries(lambda: log(api)) == one


def test_the_detail_reads_as_many_queries_for_three_attempts_as_for_one(
    api, hook, receiver, clock, send
):
    receiver.answer(HOST, httpx.Response(503))
    delivery = made(hook)
    send(delivery)
    one = queries(lambda: api.get(f"/deliveries/{delivery.pk}/"))
    for _ in range(2):
        due(delivery, clock)
        send(delivery)

    assert len(api.get(f"/deliveries/{delivery.pk}/").json()["attempt_list"]) == 3
    assert queries(lambda: api.get(f"/deliveries/{delivery.pk}/")) == one


def test_a_member_is_refused_and_an_admin_reads_it(acme, hook):
    delivery = made(hook)
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))
    admin = client_of(person("admin@acme.test", Membership.Role.ADMIN))

    for path in ("/deliveries/", f"/deliveries/{delivery.pk}/"):
        refused = member.get(path)
        assert (refused.status_code, refused.json()) == (403, ROLE_NOT_ALLOWED)
        assert admin.get(path).status_code == 200


def test_an_api_key_is_refused_even_an_admin_one(acme, hook):
    delivery = made(hook)
    _, secret = create_api_key("admin")
    key = client_with_key(secret)

    for path in ("/deliveries/", f"/deliveries/{delivery.pk}/"):
        refused = key.get(path)
        assert (refused.status_code, refused.json()) == (403, KEY_NOT_ALLOWED)


def test_an_unknown_id_is_refused_by_role_before_it_is_looked_up(acme):
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))

    assert member.get("/deliveries/999999/").status_code == 403
