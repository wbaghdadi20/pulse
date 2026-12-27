"""What a purge does with the routes that name what it removes (docs/adr/0070): those
of a monitor are disabled saying why, or go with it, and none is ever widened; those to
a destination stay, but a person's own. First by this release's
purge, then by the statements of the previous one, which knows no route: the triggers
of migrations 0048 and 0049 stand in for it."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection

from audit.models import AuditEvent
from core.db import database_clock, delete_at_once
from monitors import purge as monitor_purge
from monitors import routes as route_rules
from monitors.models import (
    AlertRoute,
    Monitor,
    MonitorDestination,
    MonitorTag,
    RouteTag,
    Severity,
    Tag,
)
from notifications import purge as destination_purge
from notifications.models import Destination, Scope
from orgs import purge as run
from orgs.purge import Gone, Purged, Waiting
from tests.conftest import (
    create_destination,
    create_monitor,
    create_route,
    default_owner,
    membership_of,
)
from tests.monitors.test_purge import days_stored, deleted, notification_about
from tests.notifications.test_purge_destinations import delivery_to, past_purge_after

pytestmark = pytest.mark.django_db


def check_the_references_now() -> None:
    """The foreign keys are deferred to a commit that never comes in a test."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def purge_monitor(monitor: Monitor) -> None:
    assert isinstance(monitor_purge.purge(monitor.pk), Purged)
    check_the_references_now()


def purge_destination(destination: Destination) -> None:
    assert isinstance(destination_purge.purge(destination.pk), Purged)
    check_the_references_now()


def previous_release_deletes_monitor(monitor: Monitor) -> None:
    delete_at_once(Monitor.all_objects.filter(pk=monitor.pk))
    check_the_references_now()


def previous_release_purges_destination(destination: Destination) -> None:
    """Its rule: deleted when no delivery names it, else emptied."""
    rows = Destination.objects.filter(pk=destination.pk)
    if destination.deliveries.exists():
        rows.update(purged_at=database_clock(), **destination_purge.EMPTIED)
    else:
        delete_at_once(rows)
    check_the_references_now()


MONITOR_PURGES = pytest.mark.parametrize(
    "purge",
    [purge_monitor, previous_release_deletes_monitor],
    ids=["this release", "the previous release"],
)
DESTINATION_PURGES = pytest.mark.parametrize(
    "purge",
    [purge_destination, previous_release_purges_destination],
    ids=["this release", "the previous release"],
)


@pytest.fixture
def due(acme) -> Monitor:
    days_stored()
    return deleted(create_monitor(name="erp-client-x"))


def state(route: AlertRoute) -> tuple[Any, ...]:
    route.refresh_from_db()
    return (route.monitor_id, route.enabled, route.disabled_reason)


def recorded(action: str) -> list[tuple[int | None, str, dict[str, Any]]]:
    return list(
        AuditEvent.objects.filter(action=action)
        .order_by("pk")
        .values_list("target_id", "actor_email", "changes")
    )


# --- a purged monitor -------------------------------------------------------------------


@MONITOR_PURGES
def test_a_route_that_named_a_purged_monitor_is_disabled_not_widened(
    due, purge: Callable[[Monitor], None]
):
    route = create_route(create_destination(routed=False), monitor=due)
    pk = due.pk

    purge(due)

    assert state(route) == (None, False, "target_purged")
    assert recorded("route.updated") == [
        (
            route.pk,
            "system",
            {
                "monitor_id": {"before": pk, "after": None},
                "enabled": {"before": True, "after": False},
                "disabled_reason": {"before": "", "after": "target_purged"},
            },
        )
    ]


@MONITOR_PURGES
def test_a_route_already_switched_off_says_why_too(due, purge):
    route = create_route(create_destination(routed=False), monitor=due, enabled=False)

    purge(due)

    assert state(route) == (None, False, "target_purged")
    ((_, _, changes),) = recorded("route.updated")
    assert "enabled" not in changes


@MONITOR_PURGES
def test_the_monitors_own_routes_and_tags_go_with_it(due, purge):
    own = Destination.objects.create(
        scope=Scope.RESOURCE, name="own", type="email", config={"to": "a@example.com"}
    )
    kept = create_monitor(name="kept")
    production = Tag.objects.create(name="production")
    MonitorTag.objects.create(monitor=due, tag=production)
    MonitorTag.objects.create(monitor=kept, tag=production)
    route = create_route(own, "monitor", monitor=due, min_severity=Severity.WARNING)
    RouteTag.objects.create(route=route, tag=production)
    pk = due.pk
    # The triggers that record it for the previous release know no tags.
    tags = {"tag_ids": {"before": [production.pk]}} if purge is purge_monitor else {}

    purge(due)

    assert not AlertRoute.objects.exists()
    assert [link.monitor_id for link in MonitorTag.objects.all()] == [kept.pk]
    assert recorded("route.deleted") == [
        (
            route.pk,
            "system",
            {
                "layer": {"before": "monitor"},
                "destination_id": {"before": own.pk},
                "is_fallback": {"before": False},
                "monitor_id": {"before": pk},
                "team_id": {"before": None},
                "contact_id": {"before": None},
                "incident_kind": {"before": ""},
                "min_severity": {"before": 20},
                "enabled": {"before": True},
                "disabled_reason": {"before": ""},
                **tags,
            },
        )
    ]


@MONITOR_PURGES
def test_the_monitors_own_destinations_are_purged_the_same_night(due, purge):
    """Their credentials are kept no longer than the monitor."""
    own = create_destination("own", routed=False)
    Destination.objects.filter(pk=own.pk).update(scope=Scope.RESOURCE)
    MonitorDestination.objects.create(destination=own, monitor=due)
    create_route(own, "monitor", monitor=due)

    purge(due)

    assert not MonitorDestination.objects.exists()
    assert destination_purge.due() == [own.pk]
    assert isinstance(destination_purge.purge(own.pk), Purged)
    assert not Destination.objects.filter(pk=own.pk).exists()


@MONITOR_PURGES
def test_routes_that_do_not_name_it_are_untouched(due, purge):
    plain = create_route(create_destination("general", routed=False))
    named = create_route(
        create_destination("erp", routed=False), monitor=create_monitor(name="other")
    )
    before = state(plain), state(named)

    purge(due)

    assert (state(plain), state(named)) == before
    assert recorded("route.updated") == recorded("route.deleted") == []


def test_a_monitor_that_must_wait_leaves_its_routes_as_they_are(due):
    route = create_route(create_destination(routed=False), monitor=due)
    notification_about(due, "sending")

    assert isinstance(monitor_purge.purge(due.pk), Waiting)

    assert state(route) == (due.pk, True, "")


# --- a purged destination ---------------------------------------------------------------


@DESTINATION_PURGES
def test_routes_to_an_emptied_destination_stay_enabled(acme, purge):
    destination = past_purge_after(create_destination(routed=False))
    monitor = create_monitor()
    route = create_route(destination, monitor=monitor)
    delivery_to(destination)

    purge(destination)

    destination.refresh_from_db()
    assert destination.purged_at is not None
    assert destination.credentials_ciphertext is None
    assert state(route) == (monitor.pk, True, "")
    assert recorded("route.updated") == recorded("route.deleted") == []


@DESTINATION_PURGES
def test_a_monitors_route_to_its_own_emptied_destination_stays_too(acme, purge):
    monitor = create_monitor()
    own = create_destination("own", routed=False)
    Destination.objects.filter(pk=own.pk).update(scope=Scope.RESOURCE)
    route = create_route(past_purge_after(own), "monitor", monitor=monitor)
    delivery_to(own)

    purge(own)

    assert Destination.objects.get().purged_at is not None
    assert state(route) == (monitor.pk, True, "")
    assert recorded("route.updated") == recorded("route.deleted") == []


@DESTINATION_PURGES
def test_somebodys_routes_go_with_their_destination(acme, purge):
    destination = past_purge_after(
        Destination.objects.create(
            scope=Scope.PERSONAL,
            membership_id=membership_of(default_owner()).pk,
            name="hers",
            type="email",
            config={"to": "alice@example.com"},
        )
    )
    create_route(destination, "personal")
    delivery_to(destination)

    purge(destination)

    assert not AlertRoute.objects.exists()
    assert [target for target, *_ in recorded("route.deleted")] != []
    assert Destination.objects.get().config == {}


def test_a_destination_only_a_route_names_is_emptied_and_kept_for_it(acme):
    destination = past_purge_after(create_destination())
    route = AlertRoute.objects.get()

    outcome = destination_purge.purge(destination.pk)

    assert isinstance(outcome, Purged) and outcome.what == "emptied"
    destination.refresh_from_db()
    assert destination.credentials_ciphertext is None
    assert state(route) == (None, True, "")


def test_it_is_left_alone_until_the_route_goes_then_deleted(acme):
    destination = past_purge_after(create_destination())
    assert run.run().purged == {"destination": 1}

    assert destination_purge.due() == []
    assert destination_purge.purge(destination.pk) == Gone()
    assert run.run().purged == {}
    AlertRoute.objects.all().delete()

    assert run.run().purged == {"destination": 1}
    assert not Destination.objects.exists()
    assert recorded("route.updated") == []


def test_the_dry_run_says_it_would_be_emptied(acme):
    destination = past_purge_after(create_destination())

    preview = destination_purge.preview(destination.pk)

    assert preview is not None and preview.action == "empty"


def test_a_destination_that_must_wait_leaves_its_routes_as_they_are(acme):
    destination = past_purge_after(create_destination())
    delivery_to(destination, "sending", lease=timedelta(minutes=1))

    assert isinstance(destination_purge.purge(destination.pk), Waiting)

    assert state(AlertRoute.objects.get()) == (None, True, "")


def test_the_previous_release_deletes_one_with_its_routes_and_says_so(acme):
    """Kept, its row would be due again, and audited as deleted, every night."""
    destination = past_purge_after(create_destination())
    route = AlertRoute.objects.get()
    RouteTag.objects.create(route=route, tag=Tag.objects.create(name="production"))

    previous_release_purges_destination(destination)

    assert not Destination.objects.exists()
    assert not AlertRoute.objects.exists()
    assert [(pk, by) for pk, by, _ in recorded("route.deleted")] == [
        (route.pk, "system")
    ]


def test_the_triggers_write_the_entry_the_service_writes(acme):
    """Two purges of the same route, one of each release: the same entry."""
    entries = []
    for purge in (purge_destination, previous_release_purges_destination):
        destination = create_destination("hers", routed=False)
        Destination.objects.filter(pk=destination.pk).update(
            scope=Scope.PERSONAL, membership_id=membership_of(default_owner()).pk
        )
        past_purge_after(destination)
        create_route(destination, "personal", incident_kind="latency")
        delivery_to(destination)
        purge(destination)
        (entry,) = (
            AuditEvent.objects.filter(action="route.deleted")
            .order_by("-pk")[:1]
            .values()
        )
        assert entry["changes"].pop("destination_id") == {"before": destination.pk}
        # The triggers know no tags.
        tags = entry["changes"].pop("tag_ids", None)
        assert tags == ({"before": []} if purge is purge_destination else None)
        its_own = {"id", "target_id", "at", "request_id"}
        entries.append({k: v for k, v in entry.items() if k not in its_own})

    assert entries[0] == entries[1]


def test_the_routes_of_a_purge_are_locked_in_id_order(
    due, django_capture_on_commit_callbacks, django_assert_max_num_queries
):
    for name in ("c", "a", "b"):
        create_route(create_destination(name, routed=False), monitor=due)

    with django_assert_max_num_queries(1) as captured:
        route_rules.lock_routes_naming(due)

    (query,) = captured.captured_queries
    assert 'ORDER BY "alert_routes"."id" ASC FOR NO KEY UPDATE' in query["sql"]
