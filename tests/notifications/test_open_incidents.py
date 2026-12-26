"""A destination told of incidents that have not ended: a new address or a deletion
answers 409 `open_incidents` unless confirmed; switching it off or deleting it skips
what it has not been sent yet."""

import logging
from datetime import UTC, datetime

import pytest

from notifications import services
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from notifications.secrets import credentials_of
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
NEW_URL = {"url": "https://hooks.example.com/new"}


def open_conflict(count: int) -> dict[str, object]:
    incidents = "open incident" if count == 1 else "open incidents"
    return {
        "detail": f"This destination has {count} {incidents}. Send ?confirm=true to "
        "go ahead.",
        "code": "open_incidents",
        "count": count,
    }


@pytest.fixture
def admin(acme):
    return client_of(person("admin@example.com"))


@pytest.fixture
def stale_admin(acme):
    return client_of(person("stale-admin@example.com"), minutes_since_login=10)


@pytest.fixture
def destination(acme):
    from tests.conftest import create_destination

    return create_destination()


def opened(destination: Destination, incident: int, **delivery: object) -> Delivery:
    notification = services.notify(
        kind="incident.opened",
        payload={},
        destination_ids=[destination.pk],
        dedup_key=f"alert:{incident}:opened",
        ordering_key=f"incident:{incident}",
        sequence=1,
        closes=False,
        occurred_at=AT,
    )
    found = notification.deliveries.get()
    if delivery:
        Delivery.objects.filter(pk=found.pk).update(**delivery)
        found.refresh_from_db()
    return found


def resolved(incident: int) -> None:
    services.notify_ending(
        kind="incident.resolved",
        payload={},
        dedup_key=f"alert:{incident}:resolved",
        ordering_key=f"incident:{incident}",
        sequence=2,
        occurred_at=AT,
    )


def test_a_new_url_while_incidents_are_open_is_a_409_naming_how_many(
    admin, destination
):
    opened(destination, 1)
    opened(
        destination, 2, status=DeliveryStatus.FAILED, attempts=5, reason="send_failed"
    )

    credentials = credentials_of(destination)

    response = admin.patch(f"/destinations/{destination.pk}/", NEW_URL, format="json")

    assert (response.status_code, response.json()) == (409, open_conflict(2))
    assert credentials_of(Destination.objects.get(pk=destination.pk)) == credentials


def test_confirmed_the_new_url_is_taken(admin, destination):
    opened(destination, 1)

    response = admin.patch(
        f"/destinations/{destination.pk}/?confirm=true", NEW_URL, format="json"
    )

    assert response.status_code == 200


def test_an_ended_incident_or_one_never_told_is_not_open(admin, destination):
    opened(destination, 1, status=DeliveryStatus.SENT, attempts=1, sent_at=AT)
    resolved(1)
    opened(destination, 2, status=DeliveryStatus.SKIPPED, reason=Reason.MONITOR_DELETED)

    response = admin.patch(f"/destinations/{destination.pk}/", NEW_URL, format="json")

    assert response.status_code == 200


def test_a_name_or_status_change_needs_no_confirm(admin, destination):
    opened(destination, 1)

    response = admin.patch(
        f"/destinations/{destination.pk}/", {"name": "Pager"}, format="json"
    )

    assert response.status_code == 200


def test_the_order_of_answers_on_a_change(admin, stale_admin, destination):
    opened(destination, 1)
    path = f"/destinations/{destination.pk}/"

    assert admin.patch("/destinations/999/", NEW_URL, format="json").status_code == 404
    assert admin.patch(path, {"url": "ftp://x"}, format="json").status_code == 400
    assert admin.patch(path + "?confirm=maybe", NEW_URL, format="json").json() == {
        "confirm": ["Must be a valid boolean."]
    }
    reauth = stale_admin.patch(path, NEW_URL, format="json")
    assert (reauth.status_code, reauth.json()["code"]) == (403, "reauth_required")
    assert admin.patch(path, NEW_URL, format="json").status_code == 409


def test_deleting_while_incidents_are_open_is_a_409_then_confirmed_skips(
    admin, destination
):
    waiting = opened(destination, 1)

    refused = admin.delete(f"/destinations/{destination.pk}/")
    assert (refused.status_code, refused.json()) == (409, open_conflict(1))
    waiting.refresh_from_db()
    assert waiting.status == DeliveryStatus.PENDING

    response = admin.delete(f"/destinations/{destination.pk}/?confirm=true")

    assert response.status_code == 204
    waiting.refresh_from_db()
    assert (waiting.status, waiting.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_DELETED,
    )


def test_the_order_of_answers_on_a_delete(admin, destination):
    """The house order: the object, then the query, then the conflict."""
    opened(destination, 1)
    path = f"/destinations/{destination.pk}/"

    assert admin.delete("/destinations/999/?confirm=maybe").status_code == 404
    assert admin.delete(path + "?confirm=maybe").json() == {
        "confirm": ["Must be a valid boolean."]
    }
    assert admin.delete(path).status_code == 409


def test_deleting_answers_the_password_before_the_lookup_and_the_conflict(
    stale_admin, destination
):
    opened(destination, 1)

    response = stale_admin.delete(f"/destinations/{destination.pk}/")

    assert (response.status_code, response.json()["code"]) == (403, "reauth_required")


def test_switching_it_off_skips_what_is_pending_and_on_again_brings_nothing_back(
    admin, destination, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.INFO)
    waiting = opened(destination, 1)
    in_flight = opened(destination, 2)
    Delivery.objects.filter(pk=in_flight.pk).update(
        status=DeliveryStatus.SENDING,
        lease_token=waiting.public_id,
        lease_expires_at=AT,
    )
    path = f"/destinations/{destination.pk}/"

    with django_capture_on_commit_callbacks(execute=True):
        off = admin.patch(path, {"status": "inactive"}, format="json")
    on = admin.patch(path, {"status": "active"}, format="json")

    assert (off.status_code, on.status_code) == (200, 200)
    waiting.refresh_from_db()
    in_flight.refresh_from_db()
    assert (waiting.status, waiting.reason) == (
        DeliveryStatus.SKIPPED,
        Reason.DESTINATION_INACTIVE,
    )
    assert in_flight.status == DeliveryStatus.SENDING
    (line,) = [
        r
        for r in caplog.records
        if r.getMessage().startswith("destination_updated")
        and getattr(r, "skipped_deliveries", None)
    ]
    assert line.skipped_deliveries == [waiting.pk]


def test_a_destination_of_another_organization_is_not_counted(
    admin, destination, globex
):
    with globex:
        from tests.conftest import create_destination

        theirs = create_destination()
        opened(theirs, 1)

    response = admin.delete(f"/destinations/{destination.pk}/")

    assert response.status_code == 204
