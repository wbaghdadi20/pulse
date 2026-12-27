"""An opening that reached nobody goes to its fallback destinations, once
(docs/adr/0070): at once when every delivery has ended unsent, else five minutes after
the first try, by a worker after its attempt or by the sweep. Times are the database's
clock, pinned (`clock`)."""

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from redis.exceptions import RedisError

from core import mail
from monitors import alerting, incident_rules, routes
from monitors.models import (
    Alert,
    AlertMode,
    AlertRoute,
    Incident,
    IncidentClosedReason,
    Monitor,
    MonitorTag,
    RouteTag,
    Tag,
)
from notifications import deliveries, fallback, purge, resend, services, sweep, tasks
from notifications.models import (
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    NoFallback,
    Notification,
    Reason,
    Scope,
)
from notifications.router import Backups
from orgs.limits import Limits
from orgs.policy import Actor, SecondFactor
from orgs.tenancy import current_schema
from tests.conftest import (
    as_the_worker,
    create_monitor,
    create_route,
    create_team,
    default_owner,
    membership_of,
)
from tests.notifications.conftest import START, due, notify, webhook
from tests.notifications.test_channels import email_destination, slack_destination

pytestmark = pytest.mark.django_db

GENERAL, BACKUP = "general.example", "backup.example"
GONE, BUSY = httpx.Response(410), httpx.Response(503)
SENT, FAILED, PENDING = "sent", "failed", "pending"


@pytest.fixture
def general(acme) -> Destination:
    """Where every alert goes."""
    return webhook("general", GENERAL)


@pytest.fixture
def backup(acme) -> Destination:
    """Named by a fallback route only."""
    destination = webhook("backup", BACKUP, routed=False)
    create_route(destination, is_fallback=True)
    return destination


@pytest.fixture
def outage(monitor, clock, published) -> Callable[..., Incident]:
    """An incident opened now, its first messages taken away: the test runs them."""

    def begin(of: Monitor = monitor) -> Incident:
        incident = incident_rules.open_incident_for(of, "timeout", opened_at=clock())
        published.clear()
        return incident

    return begin


def opening(incident: Incident) -> Notification:
    return Notification.objects.get(
        ordering_key=f"incident:{incident.pk}", closes=False
    )


def to(destination: Destination, *, ending: bool = False) -> Delivery:
    return Delivery.objects.get(destination=destination, notification__closes=ending)


def told(incident: Incident) -> dict[str, bool]:
    """The destinations of its opening, and whether each is a fallback."""
    rows = opening(incident).deliveries.values_list("destination__name", "fallback")
    return dict(rows)


# --- when -------------------------------------------------------------------------


def test_refused_for_good_the_fallback_gets_it_at_once_and_once(
    general, backup, outage, receiver, send, published, clock
):
    receiver.answer(GENERAL, GONE)
    incident = outage()

    send(to(general))

    assert told(incident) == {"general": False, "backup": True}
    assert opening(incident).fallback_at == clock()
    assert [m.args for m in published] == [(to(backup).pk,)]
    send(to(backup))
    tasks.send_delivery(to(general).pk)
    clock.advance(minutes=6)
    fallback.sweep()
    assert Delivery.objects.count() == 2
    assert len(receiver.to(BACKUP)) == 1


def test_refused_for_now_the_fallback_gets_it_after_five_minutes_and_retries_go_on(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    send(to(general))

    clock.to(START + timedelta(minutes=4, seconds=59))
    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}
    clock.to(START + timedelta(minutes=5))
    assert fallback.sweep() == 1

    assert told(incident) == {"general": False, "backup": True}
    primary = to(general)
    while primary.status == PENDING:
        due(primary, clock)
        send(primary)
    assert clock() == START + timedelta(minutes=30)
    assert primary.reason == Reason.RETRY_WINDOW_ENDED
    assert told(incident) == {"general": False, "backup": True}


def test_a_failed_attempt_after_the_five_minutes_waits_for_no_sweep(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    primary = to(general)

    send(primary)
    while clock() < START + fallback.FALLBACK_AFTER:
        assert told(incident) == {"general": False}
        due(primary, clock)
        send(primary)

    assert told(incident) == {"general": False, "backup": True}


def test_the_five_minutes_start_at_the_first_attempt_not_at_the_incident(
    general, backup, outage, receiver, send, clock
):
    """The queue was twenty minutes late."""
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    clock.advance(minutes=20)
    assert fallback.sweep() == 0
    send(to(general))

    clock.advance(minutes=4, seconds=59)
    assert fallback.sweep() == 0
    clock.advance(seconds=1)
    assert fallback.sweep() == 1
    assert told(incident)["backup"] is True


def test_the_five_minutes_count_across_a_manual_retry(
    general, backup, outage, receiver, send, clock
):
    """The first try of any of its deliveries counts, also of one sent again since."""
    other = webhook("other", "other.example")
    receiver.answer(GENERAL, GONE)
    receiver.answer("other.example", BUSY)
    incident = outage()
    send(to(general))
    clock.advance(minutes=3)
    send(to(other))
    resend.retry_delivery(admin(), to(general).pk)

    clock.to(START + fallback.FALLBACK_AFTER)

    assert fallback.sweep() == 1
    assert told(incident)["backup"] is True


def test_a_success_at_minute_three_leaves_nothing_to_fall_back_for(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY, httpx.Response(200))
    incident = outage()
    send(to(general))
    clock.advance(minutes=3)
    send(to(general))

    clock.advance(minutes=3)

    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}
    assert opening(incident).fallback_at is None


def test_a_success_at_minute_seven_leaves_both_told_and_changes_nothing(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY, httpx.Response(200))
    incident = outage()
    send(to(general))
    clock.advance(minutes=5)
    fallback.sweep()
    decided = opening(incident).fallback_at
    send(to(backup))
    clock.advance(minutes=2)

    send(to(general))

    assert (to(general).status, to(backup).status) == (SENT, SENT)
    assert opening(incident).fallback_at == decided
    assert Delivery.objects.count() == 2


def test_one_destination_told_is_enough(general, backup, outage, receiver, send, clock):
    other = webhook("other", "other.example")
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    send(to(other))

    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert "backup" not in told(incident)


def test_while_another_destination_is_still_tried_a_final_refusal_waits(
    general, backup, outage, receiver, send, clock
):
    other = webhook("other", "other.example")
    receiver.answer(GENERAL, GONE)
    receiver.answer("other.example", BUSY, GONE)
    incident = outage()
    send(to(other))
    send(to(general))
    assert "backup" not in told(incident)

    clock.advance(minutes=1)
    send(to(other))

    assert told(incident)["backup"] is True


def test_a_delivery_that_expired_or_was_skipped_reached_nobody_either(
    general, backup, outage, send, clock, settings
):
    """Switched off meanwhile: skipped by its claim, never tried."""
    incident = outage()
    Destination.objects.filter(pk=general.pk).update(status=DestinationStatus.INACTIVE)

    send(to(general))

    assert to(general).reason == Reason.DESTINATION_INACTIVE
    assert told(incident)["backup"] is True


def test_an_opening_too_old_to_send_is_too_old_for_the_fallback_too(
    general, backup, outage, receiver, send, clock, settings
):
    """Decided all the same: nothing asks again."""
    incident = outage()
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS)

    send(to(general))

    assert to(general).status == "expired"
    assert told(incident) == {"general": False}
    assert opening(incident).fallback_at == clock()
    assert fallback.sweep() == 0


def test_an_opening_a_moment_short_of_too_old_still_falls_back(
    general, backup, outage, receiver, send, clock, settings
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS, seconds=-1)

    send(to(general))
    send(to(backup))

    assert told(incident)["backup"] is True
    assert to(backup).status == SENT


def test_a_destination_switched_off_by_an_admin_is_found_by_the_sweep(
    general, backup, outage, receiver, send, clock
):
    """No attempt runs after it: nothing else asks."""
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    send(to(general))
    services.change_destination(
        admin(), general.pk, {"status": "inactive"}, recent_password=True
    )

    assert fallback.sweep() == 1
    assert told(incident)["backup"] is True


# --- when not ---------------------------------------------------------------------


def test_an_incident_that_recovered_at_minute_three_falls_back_to_nobody(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    send(to(general))
    clock.advance(minutes=3)
    incident_rules.resolve_incident(incident, now=clock())

    clock.advance(minutes=3)
    send(to(general))

    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}


def test_an_ending_never_falls_back(general, backup, outage, receiver, send, clock):
    receiver.answer(GENERAL, httpx.Response(200), GONE)
    incident = outage()
    send(to(general))
    incident_rules.resolve_incident(incident, now=clock())

    send(to(general, ending=True))
    clock.advance(minutes=6)

    assert to(general, ending=True).status == FAILED
    assert fallback.sweep() == 0
    assert not Delivery.objects.filter(destination=backup).exists()


@pytest.mark.parametrize("at_the_deletion", ["waiting", "in flight", "ended"])
def test_what_a_restored_organization_did_not_send_does_not_fall_back(
    general, backup, outage, clock, at_the_deletion
):
    """Nothing made before its deletion is current after it (docs/adr/0061), whether
    a delivery was left to skip or not."""
    incident = outage()
    its = Delivery.objects.filter(destination=general)
    if at_the_deletion == "in flight":
        its.update(
            status=DeliveryStatus.SENDING,
            lease_token=uuid.uuid4(),
            lease_expires_at=clock() + timedelta(days=1),
        )
    if at_the_deletion == "ended":
        its.update(status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED)

    deliveries.skip_left_by_deletion()
    its.filter(status=DeliveryStatus.SENDING).update(
        status=DeliveryStatus.FAILED,
        reason=Reason.RECEIVER_REFUSED,
        lease_token=None,
        lease_expires_at=None,
    )
    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}
    assert fallback.came_to(opening(incident)) is None


def test_an_incident_opened_after_the_restore_falls_back(
    general, backup, outage, receiver, send
):
    deliveries.skip_left_by_deletion()
    receiver.answer(GENERAL, GONE)
    incident = outage()

    send(to(general))

    assert told(incident) == {"general": False, "backup": True}


def test_an_opening_routed_to_nobody_is_not_a_failed_one(backup, outage, clock):
    incident = outage()

    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert told(incident) == {}
    assert opening(incident).fallback_at is None


def test_a_notification_that_is_no_incidents_opening_never_falls_back(
    general, backup, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    (delivery,) = notify([general]).deliveries.all()

    send(delivery)

    assert delivery.status == FAILED
    assert Delivery.objects.count() == 1


# --- to whom ----------------------------------------------------------------------


def test_without_a_fallback_route_it_is_decided_all_the_same(
    general, outage, receiver, send, clock
):
    """So a route made later does not send an old alert."""
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    assert opening(incident).fallback_at == clock()

    create_route(webhook("late", "late.example", routed=False), is_fallback=True)
    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}


def test_another_teams_fallback_route_is_told_nothing(
    general, outage, receiver, send, clock
):
    erp = webhook("erp", "erp.example", routed=False)
    create_route(erp, is_fallback=True, team=create_team("ERP"))
    receiver.answer(GENERAL, GONE)
    incident = outage(create_monitor(name="shop", team=create_team("Web")))

    send(to(general))

    assert told(incident) == {"general": False}
    assert opening(incident).fallback_at is not None


def test_a_monitor_moved_since_falls_back_to_the_team_it_had_when_it_opened(
    general, outage, receiver, send, clock
):
    web, erp = create_team("Web"), create_team("ERP")
    for team in (web, erp):
        host = f"{team.name.lower()}.example"
        create_route(
            webhook(team.name, host, routed=False), is_fallback=True, team=team
        )
    receiver.answer(GENERAL, GONE)
    monitor = create_monitor(name="shop", team=web)
    incident = outage(monitor)
    Monitor.objects.filter(pk=monitor.pk).update(team=erp)

    send(to(general))

    assert told(incident) == {"general": False, "Web": True}


def test_a_destination_told_already_is_not_told_again(
    general, backup, outage, receiver, send
):
    create_route(general, is_fallback=True)
    receiver.answer(GENERAL, GONE)
    incident = outage()

    send(to(general))

    assert told(incident) == {"general": False, "backup": True}


def test_a_fallback_that_fails_too_is_the_end_of_it(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    receiver.answer(BACKUP, GONE)
    incident = outage()
    send(to(general))
    create_route(webhook("next", "next.example", routed=False), is_fallback=True)

    send(to(backup))
    clock.advance(minutes=6)
    fallback.sweep()

    assert (to(general).status, to(backup).status) == (FAILED, FAILED)
    assert "next" not in told(incident)


def test_a_message_refused_after_the_five_minutes_waits_for_no_sweep(
    general, backup, outage, receiver, send, clock
):
    """Its retry is not due yet: no attempt is made, and it is asked for all the
    same."""
    receiver.answer(GENERAL, BUSY)
    incident = outage()
    send(to(general))
    clock.advance(minutes=5)
    Delivery.objects.update(next_attempt_at=clock() + timedelta(minutes=1))

    send(to(general))

    assert to(general).attempts == 1
    assert told(incident) == {"general": False, "backup": True}


# --- whom the opening chose -----------------------------------------------------------


def test_a_move_during_an_incident_adds_nobody_and_takes_nobody_away(
    api, outage, receiver, send, clock
):
    """Each team has a destination and a fallback of its own. The old team's hear this
    incident to its end, the new team's the next one."""
    web, erp = create_team("Web"), create_team("ERP")
    for team in (web, erp):
        host = f"{team.name.lower()}.example"
        create_route(webhook(team.name, host, routed=False), team=team)
        reserve = webhook(f"{team.name} backup", f"backup.{host}", routed=False)
        create_route(reserve, is_fallback=True, team=team)
    receiver.answer("web.example", GONE)
    monitor = create_monitor(name="shop", team=web)
    incident = outage(monitor)

    moved = api.put(f"/monitors/{monitor.pk}/team/", {"team_id": erp.pk}, format="json")
    assert moved.status_code == 200
    send(Delivery.objects.get())
    incident_rules.resolve_incident(incident, now=clock())

    assert told(incident) == {"Web": False, "Web backup": True}
    endings = Delivery.objects.filter(notification__closes=True)
    assert set(endings.values_list("destination__name", flat=True)) == {
        "Web",
        "Web backup",
    }
    assert told(outage(monitor)) == {"ERP": False}


@pytest.fixture
def tagged(monitor, receiver) -> dict[str, Tag]:
    """Two tags, each with a destination and a backup of its own. The monitor has web,
    whose destination refuses everything."""
    tags = {name: Tag.objects.create(name=name) for name in ("web", "erp")}
    for name, tag in tags.items():
        host = f"{name}.example"
        first = create_route(webhook(name, host, routed=False))
        reserve = webhook(f"{name} backup", f"backup.{host}", routed=False)
        for route in (first, create_route(reserve, is_fallback=True)):
            RouteTag.objects.create(route=route, tag=tag)
    MonitorTag.objects.create(monitor=monitor, tag=tags["web"])
    receiver.answer("web.example", GONE)
    return tags


def the_monitor_changes_tag(api, monitor: Monitor, tags: dict[str, Tag]) -> None:
    put = api.put(f"/monitors/{monitor.pk}/tags/{tags['erp'].pk}/")
    taken = api.delete(f"/monitors/{monitor.pk}/tags/{tags['web'].pk}/")
    assert (put.status_code, taken.status_code) == (204, 204)


def the_backup_routes_change_tags(api, monitor: Monitor, tags: dict[str, Tag]) -> None:
    """The one that stands by no longer matches; the other one matches everything."""
    for name, tag_ids in (("web backup", [tags["erp"].pk]), ("erp backup", [])):
        route = AlertRoute.objects.get(destination__name=name)
        changed = api.patch(f"/routes/{route.pk}/", {"tag_ids": tag_ids}, format="json")
        assert changed.status_code == 200


@pytest.mark.parametrize(
    ("change", "next_told"),
    [
        (the_monitor_changes_tag, {"erp": False}),
        (the_backup_routes_change_tags, {"web": False, "erp backup": True}),
    ],
)
def test_tags_changed_during_an_incident_add_nobody_and_take_nobody_away(
    api, monitor, tagged, outage, send, clock, change, next_told
):
    incident = outage()

    change(api, monitor, tagged)
    send(Delivery.objects.get())
    incident_rules.resolve_incident(incident, now=clock())

    assert told(incident) == {"web": False, "web backup": True}
    endings = Delivery.objects.filter(notification__closes=True)
    assert set(endings.values_list("destination__name", flat=True)) == {
        "web",
        "web backup",
    }
    following = outage()
    send(opening(following).deliveries.get())
    assert told(following) == next_told


def test_a_tag_put_on_after_an_opening_nobody_was_told_tells_nobody(
    api, monitor, tagged, outage, clock
):
    MonitorTag.objects.all().delete()
    incident = outage()

    the_monitor_changes_tag(api, monitor, tagged)
    clock.advance(minutes=6)
    fallback.sweep()
    incident_rules.resolve_incident(incident, now=clock())

    assert not Delivery.objects.exists()


def fails_after(general, outage, send, receiver, change: Callable[[], Any]) -> Any:
    """An opening, then a change, then its only destination refuses it."""
    receiver.answer(GENERAL, GONE)
    incident = outage()
    change()
    send(to(general))
    return incident


def test_a_backup_route_made_since_is_for_the_next_incident(
    general, backup, outage, send, receiver
):
    late = webhook("late", "late.example", routed=False)

    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: create_route(late, is_fallback=True),
    )

    assert told(incident) == {"general": False, "backup": True}


def test_a_backup_route_widened_since_is_for_the_next_incident(
    general, outage, send, receiver
):
    route = create_route(
        webhook("critical", "critical.example", routed=False),
        is_fallback=True,
        incident_kind="latency",
    )

    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: AlertRoute.objects.filter(pk=route.pk).update(incident_kind=""),
    )

    assert told(incident) == {"general": False}
    assert opening(incident).fallback_reason == NoFallback.NO_MATCHING_ROUTE


def test_a_filter_changed_since_takes_no_backup_away(
    general, backup, outage, send, receiver
):
    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: AlertRoute.objects.filter(destination=backup).update(
            incident_kind="latency"
        ),
    )

    assert told(incident) == {"general": False, "backup": True}


@pytest.mark.parametrize(
    "changed",
    [{"severity": 10}, {"contact": None}, {"alert_mode": "override"}],
    ids=["severity", "contact", "alert mode"],
)
def test_a_monitor_changed_since_keeps_its_backups(
    general, outage, send, receiver, monitor, changed
):
    create_route(
        webhook("backup", BACKUP, routed=False),
        is_fallback=True,
        min_severity=30,
        contact_id=monitor.contact_id,
    )

    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: Monitor.objects.filter(pk=monitor.pk).update(**changed),
    )

    assert told(incident) == {"general": False, "backup": True}


def elsewhere() -> int:
    return webhook("elsewhere", "elsewhere.example", routed=False).pk


@pytest.mark.parametrize(
    ("change", "says"),
    [
        pytest.param(
            lambda its, backup: its.update(enabled=False),
            NoFallback.NO_MATCHING_ROUTE,
            id="disabled",
        ),
        pytest.param(
            lambda its, backup: its.delete(), NoFallback.NO_MATCHING_ROUTE, id="deleted"
        ),
        pytest.param(
            lambda its, backup: its.update(is_fallback=False),
            NoFallback.NO_MATCHING_ROUTE,
            id="no longer a fallback",
        ),
        pytest.param(
            lambda its, backup: its.update(destination_id=elsewhere()),
            NoFallback.NO_MATCHING_ROUTE,
            id="pointed elsewhere",
        ),
        pytest.param(
            lambda its, backup: services.change_destination(
                admin(), backup.pk, {"status": "inactive"}, recent_password=True
            ),
            NoFallback.DESTINATION_NOT_USABLE,
            id="switched off",
        ),
        pytest.param(
            lambda its, backup: services.delete_destination(
                admin(), backup.pk, confirm=True
            ),
            NoFallback.DESTINATION_NOT_USABLE,
            id="destination deleted",
        ),
    ],
)
def test_a_backup_taken_back_before_the_failure_is_not_told(
    general, backup, outage, send, receiver, change, says
):
    its = AlertRoute.objects.filter(destination=backup)

    incident = fails_after(general, outage, send, receiver, lambda: change(its, backup))

    assert told(incident) == {"general": False}
    assert opening(incident).fallback_reason == says


def test_of_two_routes_to_one_backup_disabling_one_leaves_the_other(
    general, backup, outage, send, receiver
):
    second = create_route(backup, is_fallback=True)

    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: AlertRoute.objects.filter(pk=second.pk).update(enabled=False),
    )

    assert told(incident) == {"general": False, "backup": True}


def test_a_backup_switched_on_before_the_failure_is_told(
    general, backup, outage, send, receiver
):
    its = Destination.objects.filter(pk=backup.pk)
    its.update(status=DestinationStatus.INACTIVE)

    incident = fails_after(
        general,
        outage,
        send,
        receiver,
        lambda: its.update(status=DestinationStatus.ACTIVE),
    )

    assert told(incident) == {"general": False, "backup": True}


def test_an_opening_of_an_earlier_release_falls_back_to_nobody(
    general, backup, outage, send, receiver
):
    """It chose no backup, and none is guessed."""
    incident = fails_after(
        general, outage, send, receiver, lambda: Alert.objects.update(backups=None)
    )

    assert told(incident) == {"general": False}
    assert opening(incident).fallback_at is not None


def test_an_opening_notified_again_keeps_what_it_chose(
    general, backup, outage, clock, published
):
    alert = Alert.objects.get(incident=outage())
    chosen = [
        {
            "route": AlertRoute.objects.get(destination=backup).pk,
            "destination": backup.pk,
        }
    ]
    assert alert.backups == chosen
    create_route(webhook("late", "late.example", routed=False), is_fallback=True)
    Destination.objects.filter(pk=general.pk).update(status=DestinationStatus.INACTIVE)

    alerting.notify_alert(alert)

    for kept in (alert, Alert.objects.get(pk=alert.pk)):
        assert (kept.routing_reason, kept.backups) == (None, chosen)
    assert Notification.objects.count() == 1


# --- a primary off already ---------------------------------------------------------------


def switched_off(destination: Destination) -> None:
    Destination.objects.filter(pk=destination.pk).update(
        status=DestinationStatus.INACTIVE
    )


def deleted(destination: Destination) -> None:
    services.delete_destination(admin(), destination.pk, confirm=True)


def purged(destination: Destination) -> None:
    deleted(destination)
    Destination.objects.filter(pk=destination.pk).update(
        purge_after=START - timedelta(days=9000)
    )
    purge.purge(destination.pk)
    assert Destination.objects.get(pk=destination.pk).purged_at is not None


@pytest.mark.parametrize("gone", [switched_off, deleted, purged])
def test_a_primary_off_already_leaves_the_opening_to_the_backup_once(
    general, backup, outage, receiver, send, clock, gone
):
    receiver.answer(BACKUP, GONE)
    gone(general)

    incident = outage()

    assert told(incident) == {"backup": True}
    assert opening(incident).fallback_at == START
    assert Alert.objects.get(incident=incident).routing_reason == (
        "destination_not_usable"
    )
    send(to(backup))
    clock.advance(minutes=6)
    assert fallback.sweep() == 0
    assert told(incident) == {"backup": True}


def test_while_one_primary_is_usable_no_backup_is_told(general, backup, outage):
    switched_off(webhook("other", "other.example"))

    incident = outage()

    assert told(incident) == {"general": False}
    assert opening(incident).fallback_at is None


@pytest.mark.parametrize(
    ("backed_up", "says"),
    [
        (True, NoFallback.DESTINATION_NOT_USABLE),
        (False, NoFallback.NO_MATCHING_ROUTE),
    ],
)
def test_with_the_primary_and_every_backup_off_it_is_decided_and_stays_so(
    general, outage, clock, backed_up, says
):
    switched_off(general)
    if backed_up:
        backup = webhook("backup", BACKUP, routed=False)
        create_route(backup, is_fallback=True)
        switched_off(backup)

    incident = outage()

    assert told(incident) == {}
    decided = opening(incident)
    assert (decided.fallback_at, decided.fallback_reason) == (START, says)
    Destination.objects.update(status=DestinationStatus.ACTIVE)
    clock.advance(minutes=6)
    assert fallback.sweep() == 0
    assert told(incident) == {}


# --- somebody's own destination --------------------------------------------------------


@pytest.fixture
def own_copy(monitor) -> Destination:
    """The contact's: told beside the team's."""
    destination = Destination.objects.create(
        scope=Scope.PERSONAL,
        membership_id=monitor.contact_id,
        name="alice private",
        type="email",
        config={"to": "alice@private.test"},
    )
    create_route(destination, "personal")
    return destination


@dataclass(frozen=True)
class State:
    status: str
    reason: str = ""
    minutes_since_first_try: int | None = None


STATES = {
    "waiting, never tried": State("pending"),
    "waiting, tried lately": State("pending", minutes_since_first_try=1),
    "waiting, tried long ago": State("pending", minutes_since_first_try=6),
    "first being sent": State("sending", minutes_since_first_try=0),
    "being sent, tried long ago": State("sending", minutes_since_first_try=6),
    "sent": State("sent", minutes_since_first_try=1),
    "failed": State("failed", "receiver_refused", 1),
    "expired": State("expired", "not_sent_in_time"),
    "skipped": State("skipped", "destination_inactive"),
    "left by a deleted organization": State("skipped", "organization_was_deleted"),
}


def put(delivery: Delivery, state: State) -> None:
    now = START
    leased = state.status == DeliveryStatus.SENDING
    Delivery.objects.filter(pk=delivery.pk).update(
        status=state.status,
        reason=state.reason,
        sent_at=now if state.status == DeliveryStatus.SENT else None,
        lease_token=uuid.uuid4() if leased else None,
        lease_expires_at=now if leased else None,
    )
    if state.minutes_since_first_try is not None:
        DeliveryAttempt.objects.create(
            delivery=delivery,
            number=1,
            started_at=now - timedelta(minutes=state.minutes_since_first_try),
        )


@pytest.mark.parametrize("own", STATES)
@pytest.mark.parametrize("shared", STATES)
def test_whether_the_team_was_reached_depends_on_its_own_destinations(
    general, own_copy, clock, shared, own
):
    """A restore ends every delivery of an opening, whoever it was for."""
    beside = notify([general, own_copy], closes=False, ordering_key="incident:1")
    alone = notify(
        [general], closes=False, ordering_key="incident:2", dedup_key="report:8"
    )
    put(beside.deliveries.get(destination=general), STATES[shared])
    put(beside.deliveries.get(destination=own_copy), STATES[own])
    put(alone.deliveries.get(), STATES[shared])

    found = set(fallback.reached_nobody(START))

    restored = STATES[own].reason == Reason.ORGANIZATION_WAS_DELETED
    assert (beside in found) == (alone in found and not restored)


def own_is(own_copy: Destination, state: str) -> None:
    put(to(own_copy), STATES[state])


@pytest.mark.parametrize("own", ["sent", "waiting, never tried", "failed"])
def test_a_persons_copy_stops_no_backup(
    general, backup, own_copy, outage, receiver, send, own
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    own_is(own_copy, own)

    send(to(general))

    assert told(incident) == {"general": False, "alice private": False, "backup": True}


def test_a_persons_copy_does_not_start_the_teams_five_minutes(
    general, backup, own_copy, outage, clock
):
    """The team's destination was not tried yet: its queue is late."""
    incident = outage()
    own_is(own_copy, "waiting, tried long ago")

    assert fallback.sweep() == 0
    assert "backup" not in told(incident)


def test_a_persons_copy_alone_never_falls_back(own_copy, backup, outage, clock):
    incident = outage()
    assert told(incident) == {"alice private": False}
    own_is(own_copy, "failed")

    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert opening(incident).fallback_at is None


def test_beside_a_persons_copy_the_backup_takes_the_place_of_a_primary_off(
    general, backup, own_copy, outage
):
    switched_off(general)

    assert told(outage()) == {"alice private": False, "backup": True}


# --- an override --------------------------------------------------------------------


@pytest.fixture
def override(monitor: Monitor) -> Monitor:
    Monitor.objects.filter(pk=monitor.pk).update(alert_mode=AlertMode.OVERRIDE)
    return monitor


def test_an_override_without_a_destination_of_its_own_falls_back_at_the_opening(
    general, backup, override, outage, receiver, send, clock
):
    receiver.answer(BACKUP, GONE)
    incident = outage()
    assert told(incident) == {"backup": True}
    assert opening(incident).fallback_at == START

    create_route(webhook("next", "next.example", routed=False), is_fallback=True)
    send(to(backup))
    clock.advance(minutes=6)

    assert fallback.sweep() == 0
    assert told(incident) == {"backup": True}


def test_an_overrides_own_destination_failing_falls_back_and_widens_to_nobody_else(
    general, backup, override, outage, receiver, send
):
    own = webhook("own", "own.example", routed=False)
    Destination.objects.filter(pk=own.pk).update(scope=Scope.RESOURCE)
    create_route(own, "monitor", monitor=override)
    receiver.answer("own.example", GONE)
    incident = outage()
    assert told(incident) == {"own": False}

    send(to(own))

    assert told(incident) == {"own": False, "backup": True}


# --- its ending, and being sent again -------------------------------------------------


def test_whoever_was_told_by_fallback_is_told_the_ending(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    send(to(backup))

    incident_rules.resolve_incident(incident, now=clock())

    endings = Delivery.objects.filter(notification__closes=True)
    assert dict(endings.values_list("destination__name", "fallback")) == {
        "general": False,
        "backup": True,
    }


def test_whoever_was_told_in_place_of_a_primary_is_told_the_ending(
    general, backup, own_copy, outage, clock
):
    """One switched off meanwhile gets a skipped one; the contact gets their own."""
    second = webhook("second", "second.example", routed=False)
    create_route(second, is_fallback=True)
    switched_off(general)
    incident = outage()
    assert told(incident) == {"backup": True, "second": True, "alice private": False}
    switched_off(second)

    incident_rules.resolve_incident(incident, now=clock())

    endings = Delivery.objects.filter(notification__closes=True)
    assert set(endings.values_list("destination__name", "fallback", "status")) == {
        ("backup", True, PENDING),
        ("second", True, "skipped"),
        ("alice private", False, PENDING),
    }


def test_a_route_deleted_since_changes_nothing_of_what_was_decided(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))

    AlertRoute.objects.filter(destination=backup).delete()
    send(to(backup))
    incident_rules.resolve_incident(incident, now=clock())

    assert to(backup).status == SENT
    assert to(backup, ending=True).fallback is True


def test_a_fallback_still_waiting_when_the_incident_ends_says_so_then_ends(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    clock.advance(minutes=4)
    incident_rules.resolve_incident(incident, now=clock())
    ending = to(backup, ending=True)
    send(ending)
    assert ending.status == PENDING  # behind the opening

    send(to(backup))
    send(ending)

    bodies = [json.loads(r.content) for r in receiver.to(BACKUP)]
    assert [(b["event"], b["incident_state"], b["fallback"]) for b in bodies] == [
        ("incident.opened", "resolved", True),
        ("incident.resolved", "resolved", True),
    ]


def test_an_opening_sent_again_by_hand_does_not_fall_back_again(
    general, backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    send(to(backup))

    resend.retry_delivery(admin(), to(general).pk)
    send(to(general))
    clock.advance(minutes=6)
    fallback.sweep()

    assert to(general).attempts == 2
    assert told(incident) == {"general": False, "backup": True}


def test_an_ending_made_by_a_manual_retry_of_a_fallback_says_it_is_one(
    general, backup, outage, receiver, send, clock
):
    """The fallback was skipped untried, so it was owed no ending."""
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))
    clock.advance(hours=48)
    send(to(backup))
    assert to(backup).status == "expired"
    incident_rules.resolve_incident(incident, now=clock())
    assert not Delivery.objects.filter(
        destination=backup, notification__closes=True
    ).exists()

    resend.retry_delivery(admin(), to(backup).pk)

    assert to(backup, ending=True).fallback is True


# --- what it says -----------------------------------------------------------------


def said_to(receiver, host: str) -> dict[str, Any]:
    (request,) = receiver.to(host)
    body: dict[str, Any] = json.loads(request.content)
    return body


def test_a_webhook_is_told_whether_it_is_a_fallback(
    general, backup, outage, receiver, send
):
    receiver.answer(GENERAL, GONE)
    outage()
    send(to(general))
    send(to(backup))

    assert said_to(receiver, GENERAL)["fallback"] is False
    assert said_to(receiver, BACKUP)["fallback"] is True


@pytest.fixture
def slack_backup(acme) -> Destination:
    destination = slack_destination("backup")
    # The trigger gave it a route that takes everything.
    AlertRoute.objects.filter(destination=destination).update(is_fallback=True)
    return destination


def line_to_slack(receiver) -> str:
    (request,) = receiver.to("hooks.slack.com")
    line: str = json.loads(request.content)["text"]
    return line


def test_its_words_name_what_failed_and_the_code_never_the_url(
    general, slack_backup, outage, receiver, send
):
    receiver.answer(GENERAL, GONE)
    outage()
    send(to(general))
    send(to(slack_backup))

    line = line_to_slack(receiver)
    assert line.endswith(" Fallback: general failed (receiver_refused).")
    assert "hook/t0ken" not in line and GENERAL not in line


def test_while_the_first_is_still_tried_the_code_is_its_last_errors(
    general, slack_backup, outage, receiver, send, clock
):
    receiver.answer(GENERAL, BUSY)
    outage()
    send(to(general))
    clock.advance(minutes=5)
    fallback.sweep()
    send(to(slack_backup))

    assert "Fallback: general failed (503)." in line_to_slack(receiver)


def test_a_mail_relays_words_never_reach_another_receiver(
    slack_backup, outage, receiver, send, mail_on, monkeypatch
):
    """They can name the mailbox; the reason stands for them."""

    def refused(*args: Any, **kwargs: Any) -> None:
        raise mail.MailRefused(
            550, "Recipient oncall not found by SMTP address lookup", permanent=True
        )

    monkeypatch.setattr(mail, "send", refused)
    mailbox = email_destination("oncall@acme.test")
    outage()
    send(to(mailbox))
    send(to(slack_backup))

    assert to(mailbox).last_error.startswith("550 Recipient oncall")
    line = line_to_slack(receiver)
    assert line.endswith(" Fallback: Ops mail failed (email_rejected).")
    assert "oncall" not in line and "550" not in line


def test_several_that_failed_are_counted_not_listed(
    general, slack_backup, outage, receiver, send
):
    receiver.answer(GENERAL, GONE)
    receiver.answer("other.example", GONE)
    other = webhook("other", "other.example")
    webhook("third", "third.example")
    third = Destination.objects.get(name="third")
    receiver.answer("third.example", GONE)
    outage()
    for destination in (general, other, third):
        send(to(destination))
    send(to(slack_backup))

    line = line_to_slack(receiver)
    assert "Fallback: general failed (receiver_refused), and 2 more." in line


def test_when_nothing_failed_it_only_says_it_is_a_fallback(
    slack_backup, override, outage, receiver, send
):
    """An override with no destination of its own."""
    outage()
    send(to(slack_backup))

    assert line_to_slack(receiver).endswith(" Sent to a fallback destination.")


@pytest.mark.parametrize("own_first", [True, False])
def test_a_persons_copy_that_failed_is_never_named_nor_counted(
    slack_backup, own_copy, outage, receiver, send, caplog, own_first
):
    caplog.set_level(logging.INFO)
    general = webhook("general", GENERAL)
    receiver.answer(GENERAL, GONE)
    outage()
    if own_first:
        own_is(own_copy, "failed")
    send(to(general))
    if not own_first:
        own_is(own_copy, "failed")
    send(to(slack_backup))

    assert line_to_slack(receiver).endswith(
        " Fallback: general failed (receiver_refused)."
    )
    assert "alice" not in caplog.text


# --- the hourly limit -------------------------------------------------------------------


def test_a_backup_waits_for_a_slot_of_the_hour_and_is_sent_then(
    general, backup, outage, receiver, send, clock, monkeypatch
):
    monkeypatch.setattr(
        deliveries, "limits_of", lambda org: Limits(deliveries_per_hour=1)
    )
    receiver.answer(GENERAL, GONE)
    incident = outage()
    send(to(general))

    send(to(backup))
    assert (to(backup).status, to(backup).last_error) == (PENDING, "rate_limited")
    assert fallback.came_to(opening(incident)) == "pending"
    assert receiver.to(BACKUP) == []

    due(to(backup), clock)
    send(to(backup))

    assert clock() == START + timedelta(hours=1)
    assert to(backup).status == SENT
    assert fallback.came_to(opening(incident)) == "sent"


# --- the sweep ----------------------------------------------------------------------


def failed_openings(count: int, outage, general) -> list[Incident]:
    """Each refused for good by a worker killed before it decided."""
    incidents = [outage(create_monitor(name=f"m{n}")) for n in range(count)]
    Delivery.objects.filter(destination=general).update(
        status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
    )
    return incidents


def test_a_sweep_decides_so_many_the_oldest_first_and_the_next_one_the_rest(
    general, backup, outage, clock, monkeypatch
):
    monkeypatch.setattr(fallback, "BATCH", 2)
    first, second, third = failed_openings(3, outage, general)

    assert fallback.sweep() == 2
    assert ["backup" in told(i) for i in (first, second, third)] == [True, True, False]
    assert fallback.sweep() == 1
    assert "backup" in told(third)
    assert fallback.sweep() == 0


def test_incidents_that_ended_undecided_take_no_place_in_a_sweep(
    general, backup, outage, clock, monkeypatch
):
    """They would be the oldest it finds, for ever."""
    monkeypatch.setattr(fallback, "BATCH", 1)
    ended = outage()
    incident_rules.resolve_incident(ended)
    still_open = outage(create_monitor(None, name="shop"))
    Delivery.objects.filter(notification__closes=False).update(
        status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
    )

    assert fallback.sweep() == 1

    assert told(still_open) == {"general": False, "backup": True}
    assert told(ended) == {"general": False}


def test_openings_that_were_sent_take_no_place_in_a_sweep(
    general, backup, outage, receiver, send, clock, monkeypatch
):
    monkeypatch.setattr(fallback, "BATCH", 1)
    outage(create_monitor(name="told"))
    send(to(general))
    failed = outage(create_monitor(name="untold"))
    opening(failed).deliveries.update(
        status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
    )

    assert fallback.sweep() == 1
    assert "backup" in told(failed)


def test_one_that_cannot_be_decided_is_logged_and_the_others_are(
    general, backup, outage, clock, monkeypatch, caplog
):
    broken, fine = failed_openings(2, outage, general)
    real = routes.fallback_for

    def fallback_for(notification_id: int) -> Backups | None:
        if notification_id == opening(broken).pk:
            raise RuntimeError("boom")
        return real(notification_id)

    monkeypatch.setattr(routes, "fallback_for", fallback_for)

    assert fallback.sweep() == 1

    assert told(fine)["backup"] is True
    assert opening(broken).fallback_at is None
    (line,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert line.getMessage() == (
        f"fallback_not_decided: notification {opening(broken).pk}"
    )


def test_a_sweep_with_nothing_to_decide_reads_twice_and_writes_nothing(
    general, backup, outage, receiver, send, clock
):
    outage()
    send(to(general))

    with CaptureQueriesContext(connection) as queries:
        assert fallback.sweep() == 0

    assert len(queries) == 1  # and the database's clock, pinned here
    assert queries[0]["sql"].startswith("SELECT")


@pytest.mark.starts_in_public
def test_the_task_queues_lost_messages_everywhere_before_it_decides_a_fallback(
    acme, globex, clock, published, monkeypatch
):
    did: list[tuple[str, str]] = []

    def note(what: str) -> Callable[[], int]:
        def work() -> int:
            did.append((what, current_schema()))
            if (what, current_schema()) == ("queue", acme.schema_name):
                raise RuntimeError("acme's sweep fails")
            return 0

        return work

    monkeypatch.setattr(sweep, "sweep", note("queue"))
    monkeypatch.setattr(fallback, "sweep", note("decide"))

    result = as_the_worker(tasks.sweep_deliveries, "public")

    assert "sweep_deliveries failed in acme" in str(result.retval.exception)
    names = (acme.schema_name, globex.schema_name)
    assert did == [
        *(("queue", name) for name in names),
        *(("decide", name) for name in names),
    ]


def undecided(org, count: int) -> None:
    """In org: openings refused for good, that no worker decided."""
    with org:
        webhook("general", GENERAL)
        create_route(webhook("backup", BACKUP, routed=False), is_fallback=True)
        for n in range(count):
            monitor = create_monitor(None, name=f"m{n}")
            incident_rules.open_incident_for(monitor, "timeout")
        Delivery.objects.update(
            status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
        )


def decided(org) -> int:
    with org:
        return Notification.objects.filter(fallback_at__isnull=False).count()


@pytest.fixture
def no_time(monkeypatch) -> None:
    """A sweep's time is used up by the first organization it decides for."""
    monkeypatch.setattr(fallback, "BATCH", 1)
    monkeypatch.setattr(fallback, "DECIDE_FOR_S", 0)


@pytest.mark.starts_in_public
def test_when_one_organization_uses_up_the_time_the_next_sweep_starts_after_it(
    acme, globex, clock, published, no_time
):
    undecided(acme, 3)
    undecided(globex, 1)

    after_each = []
    for _ in range(4):
        as_the_worker(tasks.sweep_deliveries, "public")
        after_each.append((decided(acme), decided(globex)))

    assert after_each == [(1, 0), (1, 1), (2, 1), (2, 1)]


@pytest.mark.starts_in_public
def test_a_sweep_killed_in_a_turn_leaves_the_next_one_to_those_after_it(
    acme, globex, clock, published, monkeypatch
):
    undecided(acme, 1)
    undecided(globex, 1)
    real = fallback.sweep

    class Killed(BaseException):
        """The hard limit: nothing of the task runs after it."""

    def hangs_in_acme() -> int:
        if current_schema() == acme.schema_name:
            raise Killed
        return real()

    monkeypatch.setattr(fallback, "sweep", hangs_in_acme)

    for expected in (0, 1):
        with pytest.raises(Killed):
            fallback.sweep_everywhere(time.perf_counter())
        assert decided(globex) == expected


@pytest.mark.starts_in_public
def test_an_organization_that_fails_has_had_its_turn(
    acme, globex, clock, published, no_time, monkeypatch
):
    undecided(globex, 1)
    real = fallback.sweep

    def sweep_here() -> int:
        if current_schema() == acme.schema_name:
            raise RuntimeError("acme's database is unwell")
        return real()

    monkeypatch.setattr(fallback, "sweep", sweep_here)

    as_the_worker(tasks.sweep_deliveries, "public")
    assert decided(globex) == 0
    as_the_worker(tasks.sweep_deliveries, "public")

    assert decided(globex) == 1


@pytest.mark.starts_in_public
def test_when_queueing_took_all_the_time_one_organization_still_gets_its_turn(
    acme, globex, clock, published, monkeypatch
):
    undecided(acme, 1)
    undecided(globex, 1)
    monkeypatch.setattr(fallback, "BATCH", 1)

    long_ago = time.perf_counter() - fallback.DECIDE_FOR_S
    for expected in ((1, 0), (1, 1)):
        fallback.sweep_everywhere(long_ago)
        assert (decided(acme), decided(globex)) == expected


@pytest.mark.starts_in_public
def test_without_redis_the_sweep_decides_and_starts_with_the_oldest(
    acme, globex, clock, published, no_time, monkeypatch
):
    undecided(acme, 2)

    class Unreachable:
        def get(self, *args: Any) -> None:
            raise RedisError("unreachable")

        set = get

    monkeypatch.setattr(fallback, "cache", Unreachable())

    fallback.sweep_everywhere(time.perf_counter())
    fallback.sweep_everywhere(time.perf_counter())

    assert decided(acme) == 2


@pytest.mark.starts_in_public
def test_a_pass_says_how_long_it_took_and_what_it_left(
    acme, globex, clock, published, no_time, caplog
):
    caplog.set_level(logging.INFO, logger="notifications.fallback")
    undecided(acme, 1)

    fallback.sweep_everywhere(time.perf_counter())

    (line,) = [r for r in caplog.records if "fallbacks_swept" in r.getMessage()]
    assert line.getMessage() == "fallbacks_swept: 1 decided, 1 organizations left"
    assert (line.decided, line.left) == (1, 1)
    assert line.duration_ms >= 0


@pytest.mark.starts_in_public
def test_a_pass_with_nothing_to_decide_and_nothing_left_says_nothing(
    acme, globex, clock, caplog
):
    caplog.set_level(logging.INFO, logger="notifications.fallback")

    fallback.sweep_everywhere(time.perf_counter())

    assert "fallbacks_swept" not in caplog.text


@pytest.mark.starts_in_public
def test_a_fallback_is_decided_in_its_own_organization_only(
    acme, globex, clock, published, django_capture_on_commit_callbacks
):
    for org in (acme, globex):
        with org:
            webhook("general", GENERAL)
            create_route(webhook("backup", BACKUP, routed=False), is_fallback=True)
    with globex:
        monitor = create_monitor(None, name="shop")
        incident_rules.open_incident_for(monitor, "timeout")
        Delivery.objects.update(
            status=DeliveryStatus.FAILED, reason=Reason.RECEIVER_REFUSED
        )
    published.clear()

    with django_capture_on_commit_callbacks(execute=True):
        as_the_worker(tasks.sweep_deliveries, "public")

    with acme:
        assert Delivery.objects.count() == 0
    with globex:
        made = Delivery.objects.get(fallback=True)
    assert [(m.schema, m.args) for m in published] == [(globex.schema_name, (made.pk,))]


@pytest.mark.starts_in_public
def test_deciding_in_one_organization_leaves_anothers_opening_alone(
    acme, globex, clock, published
):
    """Both chose a backup, by ids counted in each."""
    undecided(acme, 1)
    undecided(globex, 1)

    with globex:
        assert fallback.sweep() == 1

    assert (decided(acme), decided(globex)) == (0, 1)
    with acme:
        assert not Delivery.objects.filter(fallback=True).exists()


# --- what is kept of it ----------------------------------------------------------------


def test_a_decision_is_logged_by_ids_only(
    general, backup, outage, receiver, send, caplog
):
    caplog.set_level(logging.INFO, logger="notifications.fallback")
    receiver.answer(GENERAL, GONE)
    incident = outage()

    send(to(general))

    (line,) = [r for r in caplog.records if r.name == "notifications.fallback"]
    notification = opening(incident).pk
    assert line.getMessage() == (
        f"fallback_decided: notification {notification}, 1 deliveries"
    )
    assert (line.notification, line.deliveries) == (notification, [to(backup).pk])


def test_the_incident_of_a_deleted_monitor_falls_back_to_nobody(
    general, backup, outage, monitor, clock
):
    incident = outage()
    Delivery.objects.update(status=DeliveryStatus.FAILED, reason=Reason.SEND_FAILED)
    Incident.objects.filter(pk=incident.pk).update(
        resolved_at=clock(), closed_reason=IncidentClosedReason.MONITOR_DELETED
    )

    assert fallback.sweep() == 0
    assert told(incident) == {"general": False}


def admin() -> Actor:
    return Actor.of(membership_of(default_owner()), SecondFactor.PROVEN)
