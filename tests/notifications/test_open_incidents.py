"""A destination told of incidents that have not ended: a new address or a deletion
answers 409 `open_incidents` unless confirmed; a deletion, 409 `destination_in_use`
while an enabled route names it; switching it off or deleting it skips
what it has not been sent yet."""

import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from audit.models import AuditEvent
from monitors import incident_rules, routes
from monitors.models import AlertRoute, Monitor
from notifications import deliveries, fallback, services
from notifications.models import Delivery, DeliveryStatus, Destination, Reason
from notifications.secrets import credentials_of
from orgs.models import Membership
from tests.conftest import create_destination, create_monitor, create_route
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

AT = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
NEW_URL = {"url": "https://hooks.example.com/new"}


def open_conflict(count: int, uncovered: int = 0) -> dict[str, object]:
    incidents = "open incident" if count == 1 else "open incidents"
    return {
        "detail": f"This destination has {count} {incidents}. Send ?confirm=true to "
        "go ahead.",
        "code": "open_incidents",
        "count": count,
        "routes": 1,
        "fallback_routes": 0,
        "uncovered_monitors": uncovered,
    }


@pytest.fixture
def admin(acme):
    return client_of(person("admin@example.com"))


@pytest.fixture
def stale_admin(acme):
    return client_of(person("stale-admin@example.com"), minutes_since_login=10)


@pytest.fixture
def destination(acme):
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


def in_use(detail: str, routes: int, fallback_routes: int) -> dict[str, object]:
    return {
        "detail": f"{detail} alerts to this destination. Send ?confirm=true to go "
        "ahead.",
        "code": "destination_in_use",
        "count": 0,
        "routes": routes,
        "fallback_routes": fallback_routes,
        "uncovered_monitors": 0,
    }


def test_deleting_one_a_route_names_is_a_409_that_changes_nothing_then_confirmed(
    admin, destination
):
    path = f"/destinations/{destination.pk}/"
    before = admin.get(path).json()

    refused = admin.delete(path)

    assert (refused.status_code, refused.json()) == (
        409,
        in_use("1 route sends", 1, 0),
    )
    assert admin.get(path).json() == before
    assert not AuditEvent.objects.exists()

    assert admin.delete(path + "?confirm=true").status_code == 204
    assert [e.action for e in AuditEvent.objects.all()] == ["destination.deleted"]
    assert AlertRoute.objects.get(destination=destination).enabled


def test_the_409_counts_the_enabled_routes_and_which_are_fallback(admin, destination):
    create_route(destination, min_severity=30)
    create_route(destination, is_fallback=True)
    create_route(destination, is_fallback=True, enabled=False)
    create_route(create_destination("other", routed=False))

    refused = admin.delete(f"/destinations/{destination.pk}/")

    assert refused.json() == in_use("3 routes send", 3, 1)


# --- incidents that may still fall back to it --------------------------------------------


@pytest.fixture
def backup(destination) -> Destination:
    backup = create_destination("backup", routed=False)
    create_route(backup, is_fallback=True)
    return backup


def may_change(admin, destination: Destination) -> bool:
    path = f"/destinations/{destination.pk}/"
    response = admin.patch(path, NEW_URL, format="json")
    if response.status_code == 200:
        return True
    assert response.json()["code"] == "open_incidents"
    assert response.json()["count"] == 1
    return False


def test_a_backup_an_open_incident_may_fall_back_to_asks_before_it_changes(
    admin, backup
):
    incident_rules.open_incident_for(create_monitor())
    path = f"/destinations/{backup.pk}/"

    assert admin.patch(path, NEW_URL, format="json").json() == open_conflict(1) | {
        "fallback_routes": 1
    }
    assert admin.delete(path).json()["code"] == "open_incidents"
    assert admin.patch(path + "?confirm=true", NEW_URL, format="json").status_code == (
        200
    )


def test_an_incident_is_counted_once_when_it_falls_back(admin, backup):
    incident_rules.open_incident_for(create_monitor())
    Delivery.objects.update(status=DeliveryStatus.FAILED, reason=Reason.SEND_FAILED)
    assert fallback.sweep() == 1

    assert not may_change(admin, backup)


def test_once_its_first_destination_got_it_the_backup_changes_freely(admin, backup):
    incident_rules.open_incident_for(create_monitor())
    Delivery.objects.update(status=DeliveryStatus.SENT, sent_at=AT)

    assert may_change(admin, backup)


def test_once_the_fallback_was_decided_without_it_the_backup_changes_freely(
    admin, backup
):
    incident_rules.open_incident_for(create_monitor())
    AlertRoute.objects.filter(destination=backup).update(enabled=False)
    Delivery.objects.update(status=DeliveryStatus.FAILED, reason=Reason.SEND_FAILED)
    assert fallback.sweep() == 1
    assert not Delivery.objects.filter(destination=backup).exists()

    assert may_change(admin, backup)


def test_once_it_ended_the_backup_changes_freely(admin, backup):
    incident_rules.resolve_incident(incident_rules.open_incident_for(create_monitor()))

    assert may_change(admin, backup)


@pytest.mark.parametrize("ended", [False, True], ids=["waiting", "ended"])
def test_after_a_restore_the_backup_of_an_incident_from_before_changes_freely(
    admin, backup, ended
):
    """That incident falls back to nobody any more (docs/adr/0061)."""
    incident_rules.open_incident_for(create_monitor())
    if ended:
        Delivery.objects.update(status=DeliveryStatus.FAILED, reason=Reason.SEND_FAILED)

    deliveries.skip_left_by_deletion()

    assert may_change(admin, backup)


def test_a_backup_whose_route_is_disabled_still_asks_as_it_may_be_enabled_again(
    admin, backup
):
    incident_rules.open_incident_for(create_monitor())
    AlertRoute.objects.filter(destination=backup).update(enabled=False)

    assert not may_change(admin, backup)


# --- how many monitors it would leave uncovered -----------------------------------------


@pytest.fixture
def three_monitors(destination) -> None:
    """Of three that this destination hears of, one has another to tell as well. A
    fourth, deleted, alerts nobody."""
    create_monitor(name="web")
    create_monitor(name="shop")
    elsewhere = create_monitor(name="erp")
    create_route(create_destination("erp", routed=False), monitor=elsewhere)
    Monitor.objects.filter(pk=create_monitor(name="old").pk).update(
        deleted_at=AT, purge_after=AT
    )


def uncovered(response: Any) -> int:
    assert response.status_code == 409, response.content
    count: int = response.json()["uncovered_monitors"]
    return count


def test_the_409_says_how_many_monitors_only_this_destination_covers(
    admin, destination, three_monitors
):
    path = f"/destinations/{destination.pk}/"

    assert uncovered(admin.delete(path)) == 2
    opened(destination, 1)
    assert admin.delete(path).json() == open_conflict(1, uncovered=2)


def test_what_it_never_covered_is_not_counted(admin, destination, three_monitors):
    """Switched off already, it leaves nobody uncovered by going; the routes that name
    it still ask."""
    Destination.objects.filter(pk=destination.pk).update(status="inactive")

    assert uncovered(admin.delete(f"/destinations/{destination.pk}/")) == 0


def test_a_backup_that_takes_over_covers_them(admin, destination, three_monitors):
    create_route(create_destination("backup", routed=False), is_fallback=True)

    assert uncovered(admin.delete(f"/destinations/{destination.pk}/")) == 0


def test_a_new_address_leaves_nobody_uncovered_unless_it_is_switched_off_too(
    admin, destination, three_monitors
):
    opened(destination, 1)
    path = f"/destinations/{destination.pk}/"
    off = {**NEW_URL, "status": "inactive"}

    assert uncovered(admin.patch(path, NEW_URL, format="json")) == 0
    assert uncovered(admin.patch(path, off, format="json")) == 2


def test_the_monitors_are_matched_before_anything_is_locked(
    admin, destination, three_monitors, django_assert_max_num_queries
):
    with django_assert_max_num_queries(20) as ran:
        admin.delete(f"/destinations/{destination.pk}/")

    statements = [query["sql"] for query in ran.captured_queries]
    matched = [n for n, sql in enumerate(statements) if 'FROM "monitors"' in sql]
    locked = [n for n, sql in enumerate(statements) if "FOR NO KEY UPDATE" in sql]
    assert matched and locked
    assert max(matched) < min(locked)


def test_a_confirmed_deletion_matches_no_monitor(admin, destination, monkeypatch):
    def called(destination_id: int) -> int:
        raise AssertionError("matched")

    monkeypatch.setattr(routes, "uncovered_without", called)

    path = f"/destinations/{destination.pk}/"
    assert admin.delete(path + "?confirm=true").status_code == 204


def test_one_no_enabled_route_names_is_deleted_without_a_confirmation(
    admin, destination
):
    AlertRoute.objects.update(enabled=False)

    assert admin.delete(f"/destinations/{destination.pk}/").status_code == 204


def test_routes_alone_do_not_hold_up_a_new_url_or_a_switch_off(admin, destination):
    path = f"/destinations/{destination.pk}/"

    assert admin.patch(path, NEW_URL, format="json").status_code == 200
    assert admin.patch(path, {"status": "inactive"}, format="json").status_code == 200


def test_the_role_and_the_password_come_before_the_routes(stale_admin, destination):
    member = client_of(person("member@example.com", Membership.Role.MEMBER))
    path = f"/destinations/{destination.pk}/"

    by_member, stale = member.delete(path), stale_admin.delete(path)

    assert (by_member.status_code, by_member.json()["code"]) == (
        403,
        "role_not_allowed",
    )
    assert (stale.status_code, stale.json()["code"]) == (403, "reauth_required")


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
        theirs = create_destination()
        opened(theirs, 1)
    AlertRoute.objects.filter(destination=destination).delete()

    response = admin.delete(f"/destinations/{destination.pk}/")

    assert response.status_code == 204
