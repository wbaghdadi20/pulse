"""Restoring Acme: Alice the owner deleted it, and brings it back as it was within its
grace period. Bob is an admin, Carol a member. Anyone else, and any slug that is
not Alice's to restore, gets one 404 (docs/adr/0061)."""

import logging
import uuid
from datetime import datetime, timedelta

import pytest
from django.db.models import Model, Q
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from apikeys.models import ApiKey
from core.db import database_clock
from monitors import folding, incident_rules, retention, uptime
from monitors.models import (
    Check,
    FoldedHour,
    Incident,
    Monitor,
    MonitorIntervalPeriod,
)
from monitors.services import claim_due_monitors
from notifications import fallback
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    Reason,
)
from orgs.models import Membership, Organization
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    Factor,
    client_with_key,
    create_api_key,
    create_monitor,
    create_route,
    create_team,
    membership_of,
    token_for,
)
from tests.monitors.test_daily_figures import alive_from, interval_changed_at
from tests.notifications.conftest import notify, webhook
from tests.orgs.conftest import logged_in

pytestmark = pytest.mark.django_db

NOT_FOUND = {"detail": "Not found."}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
MFA_REQUIRED = {"detail": "Confirm with a code: POST /reauth.", "code": "mfa_required"}


def restore(
    caller: Membership,
    slug: str = "acme",
    *,
    minutes_since_login: int = 0,
    factor: Factor = "proven",
):
    assert caller.user is not None
    login = timezone.now() - timedelta(minutes=minutes_since_login)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token_for(caller.user, login, factor=factor)}"
    )
    return client.post(f"/me/organizations/{slug}/restore")


def deleted_by(alice: Membership) -> Organization:
    """Acme as Alice's deletion leaves it, through the API."""
    assert logged_in(alice).delete("/").status_code == 202
    org: Organization = Organization.objects.get(slug="acme")
    assert org.deleted_at is not None
    return org


def state_of(org: Organization) -> tuple[object, ...]:
    org.refresh_from_db()
    return org.deleted_at, org.purge_after, org.deleted_by_id, org.delete_reason


def waiting_delivery(name: str) -> Delivery:
    destination = webhook(name, f"{name.lower()}.example.com")
    notify([destination], dedup_key=f"report:{name}")
    return Delivery.objects.get(destination=destination)


def sending(delivery: Delivery, lease_expires_at) -> Delivery:
    """As a worker leaves it while it sends: leased, its attempt open."""
    Delivery.objects.filter(pk=delivery.pk).update(
        status=DeliveryStatus.SENDING,
        lease_token=uuid.uuid4(),
        lease_expires_at=lease_expires_at,
        attempts=1,
    )
    DeliveryAttempt.objects.create(
        delivery=delivery, number=1, started_at=database_clock()
    )
    delivery.refresh_from_db()
    return delivery


def test_the_owner_restores_it_within_its_grace_period(acme, alice):
    org = deleted_by(alice)

    response = restore(alice)

    assert response.status_code == 200
    assert response.json() == {
        "organization_id": str(org.public_id),
        "slug": "acme",
        "name": org.name,
        "role": "owner",
    }
    assert state_of(org) == (None, None, None, None)


def test_once_restored_its_members_use_it_as_before(acme, alice, bob, carol):
    monitor = create_monitor(alice)
    deleted_by(alice)

    restore(alice)

    for who in (alice, bob, carol):
        assert logged_in(who).get(f"/monitors/{monitor.pk}/").status_code == 200, who
    assert set(
        Membership.objects.filter(organization=acme).values_list("pk", "role")
    ) == {
        (alice.pk, Membership.Role.OWNER),
        (bob.pk, Membership.Role.ADMIN),
        (carol.pk, Membership.Role.MEMBER),
    }


KEPT: tuple[type[Model], ...] = (Team, TeamMember, Monitor, Check, Incident, ApiKey)


def everything_in(org: Organization) -> dict[str, list[dict[str, object]]]:
    with org:
        return {
            model.__name__: list(model._default_manager.order_by("pk").values())
            for model in KEPT
        }


def test_its_teams_history_incidents_and_keys_come_back_as_they_were(acme, alice, bob):
    team = create_team("ERP", {bob: TeamRole.LEAD})
    monitor = create_monitor(alice, team=team)
    Check.objects.create(monitor=monitor, outcome="down", status_code=503, latency_ms=9)
    Incident.objects.create(monitor=monitor, kind=Incident.Kind.AVAILABILITY)
    _, secret = create_api_key()
    kept = everything_in(acme)
    deleted_by(alice)
    assert client_with_key(secret).get("/monitors/").status_code == 404

    assert restore(alice).status_code == 200

    assert everything_in(acme) == kept
    assert Incident.objects.get().resolved_at is None
    listed = client_with_key(secret).get("/monitors/")
    assert listed.status_code == 200
    assert [m["id"] for m in listed.json()["results"]] == [monitor.pk]


def test_checks_of_an_overdue_monitor_resume_at_the_next_tick(acme, alice):
    monitor = create_monitor(alice)
    deleted_by(alice)
    long_overdue = timezone.now() - timedelta(hours=3)
    type(monitor).objects.filter(pk=monitor.pk).update(next_check_at=long_overdue)

    restore(alice)

    assert [pk for pk, _ in claim_due_monitors()] == [monitor.pk]


@pytest.mark.parametrize("who", ["bob", "carol", "another_organizations_member"])
def test_no_one_but_its_owner_learns_it_can_be_restored(
    acme, alice, globex, who, request
):
    org = deleted_by(alice)
    caller = (
        membership_of(User.objects.create_user("gina@example.com"), globex)
        if who == "another_organizations_member"
        else request.getfixturevalue(who)
    )
    kept = state_of(org)

    response = restore(caller)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert state_of(org) == kept


@pytest.mark.parametrize("slug", ["nosuch", "globex", "A!", "public"])
def test_a_slug_that_is_not_a_deleted_organization_answers_the_same(
    acme, alice, globex, slug
):
    response = restore(alice, slug)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)


def test_an_active_organization_answers_the_same(acme, alice):
    response = restore(alice)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)


@pytest.mark.parametrize(
    ("offset", "restored"),
    [(timedelta(seconds=-1), False), (timedelta(seconds=30), True)],
    ids=["just past", "just before"],
)
def test_the_database_clock_decides_whether_the_grace_period_is_over(
    acme, alice, offset, restored
):
    org = deleted_by(alice)
    Organization.objects.filter(pk=org.pk).update(purge_after=database_clock() + offset)

    response = restore(alice)

    assert response.status_code == (200 if restored else 404)
    assert (state_of(org)[0] is None) == restored


def test_the_owner_confirms_their_password_first(acme, alice):
    org = deleted_by(alice)
    kept = state_of(org)

    response = restore(alice, minutes_since_login=6)

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)
    assert state_of(org) == kept


def test_the_owner_proves_their_second_factor_first(acme, alice):
    org = deleted_by(alice)
    kept = state_of(org)

    response = restore(alice, factor="enrolled")

    assert (response.status_code, response.json()) == (403, MFA_REQUIRED)
    assert state_of(org) == kept


def test_nothing_still_waiting_is_sent_after_it(acme, alice):
    before = waiting_delivery("Before")
    expired = sending(
        waiting_delivery("Expired"), database_clock() - timedelta(seconds=1)
    )
    leased = sending(
        waiting_delivery("Leased"), database_clock() + timedelta(minutes=5)
    )
    deleted_by(alice)
    during = waiting_delivery("During")

    restore(alice)

    for delivery in (before, expired, during):
        delivery.refresh_from_db()
        assert (delivery.status, delivery.reason) == (
            DeliveryStatus.SKIPPED,
            Reason.ORGANIZATION_WAS_DELETED,
        ), delivery
        assert (delivery.lease_token, delivery.lease_expires_at) == (None, None)
    assert (
        DeliveryAttempt.objects.get(delivery=expired).outcome
        == AttemptOutcome.LEASE_LOST
    )
    leased.refresh_from_db()
    assert leased.status == DeliveryStatus.SENDING
    assert DeliveryAttempt.objects.get(delivery=leased).finished_at is None


def test_an_alert_nobody_got_before_it_goes_to_no_fallback_after_it(acme, alice):
    """Its only destination was switched off, and no sweep ran before the deletion."""
    general = webhook("General", "general.example.com")
    backup = webhook("Backup", "backup.example.com", routed=False)
    create_route(backup, is_fallback=True)
    incident_rules.open_incident_for(create_monitor(None))
    Delivery.objects.filter(destination=general).update(
        status=DeliveryStatus.SKIPPED, reason=Reason.DESTINATION_INACTIVE
    )
    deleted_by(alice)

    restore(alice)

    assert fallback.sweep() == 0
    assert not Delivery.objects.filter(destination=backup).exists()


def test_its_destinations_are_kept_as_they_were(acme, alice):
    waiting_delivery("General")
    kept = list(Destination.objects.values_list("pk", "name", "status"))
    deleted_by(alice)

    restore(alice)

    assert list(Destination.objects.values_list("pk", "name", "status")) == kept


def test_its_status_page_is_back_from_the_commit_on(
    acme, alice, anon, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        deleted_by(alice)
    assert anon.get("/status").status_code == 404

    with django_capture_on_commit_callbacks(execute=True):
        restore(alice)

    assert anon.get("/status").status_code == 200


def test_one_line_says_who_restored_which_organization(acme, alice, caplog):
    deleted_by(alice)

    with caplog.at_level(logging.INFO, logger="orgs.members"):
        restore(alice)

    [line] = [
        r for r in caplog.records if r.getMessage().startswith("organization_restored")
    ]
    assert line.actor_id == alice.user_id
    assert line.organization_id == str(acme.public_id)
    assert line.organization == "acme"


def monitored_since(monitor: Monitor, moment: datetime) -> None:
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(since=moment)


def interval_periods(monitor: Monitor) -> list[tuple[int, datetime, datetime | None]]:
    return list(
        MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk)
        .order_by("since", "pk")
        .values_list("interval_s", "since", "until")
    )


def test_the_days_it_was_deleted_are_left_out_of_what_its_monitors_were_due(
    acme, alice, globex
):
    """Nothing checks a deleted organization's monitors: once restored, those days
    are a gap in each history, not days without checks (docs/adr/0065)."""
    now = database_clock()
    started, stopped = now - timedelta(days=60), now - timedelta(days=20)
    shop = create_monitor(alice, name="Shop", interval_s=60)
    erp = create_monitor(alice, name="ERP", interval_s=3600)
    for monitor in (shop, erp):
        monitored_since(monitor, started)
    with globex:
        theirs = create_monitor(None)
        untouched = interval_periods(theirs)
    org = deleted_by(alice)
    Organization.objects.filter(pk=org.pk).update(deleted_at=stopped)

    assert restore(alice).status_code == 200

    resumed = database_clock()
    for monitor, seconds in ((shop, 60), (erp, 3600)):
        before, after = interval_periods(monitor)
        assert before == (seconds, started, stopped)
        assert (after[0], after[2]) == (seconds, None)
        assert now <= after[1] <= resumed
    with globex:
        assert interval_periods(theirs) == untouched


def test_a_monitor_deleted_before_its_organization_stays_unmonitored(acme, alice):
    now = database_clock()
    started, stopped = now - timedelta(days=60), now - timedelta(days=20)
    monitor = create_monitor(alice, interval_s=60)
    monitored_since(monitor, started)
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=stopped, purge_after=now + timedelta(days=1)
    )
    deleted_by(alice)

    assert restore(alice).status_code == 200

    assert interval_periods(monitor) == [(60, started, stopped)]


def test_a_history_begun_while_it_was_deleted_gains_no_time_before_it(acme, alice):
    """As the migration leaves a deleted organization's monitors."""
    monitor = create_monitor(alice, interval_s=60)
    ((_, began, _),) = interval_periods(monitor)
    org = deleted_by(alice)
    Organization.objects.filter(pk=org.pk).update(deleted_at=began - timedelta(days=20))

    assert restore(alice).status_code == 200

    before, after = interval_periods(monitor)
    assert before == (60, began, began)
    assert after[1] > began
    assert after[2] is None


def test_a_refused_restore_leaves_the_interval_history_as_it_was(acme, alice, bob):
    monitor = create_monitor(alice, interval_s=60)
    kept = interval_periods(monitor)
    deleted_by(alice)

    assert restore(bob).status_code == 404
    assert restore(alice, minutes_since_login=6).status_code == 403

    assert interval_periods(monitor) == kept


def test_the_time_of_folded_hours_survives_a_deletion_and_its_restore(acme, alice):
    """docs/adr/0065, part 2: an hour whose interval changes became one row."""
    hour = database_clock().replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=5
    )
    monitor = alive_from(
        create_monitor(alice, name="Shop", interval_s=60), hour - timedelta(days=1)
    )
    for minutes, interval_s in ((10, 30), (20, 60)):
        interval_changed_at(monitor, interval_s, hour + timedelta(minutes=minutes))
    now = hour + timedelta(hours=3)
    for minutes in range(-60, 180):
        monitor.checks.create(
            checked_at=hour + timedelta(minutes=minutes), outcome="up", latency_ms=10
        )
    retention.roll_up(now)
    assert folding.fold() == 1
    before = uptime.time_per_day(Q(), 7, now)
    org = deleted_by(alice)
    Organization.objects.filter(pk=org.pk).update(deleted_at=now)

    assert restore(alice).status_code == 200

    assert FoldedHour.objects.get().hour == hour
    assert uptime.time_per_day(Q(), 7, now) == before
    folding.fold()
    assert uptime.time_per_day(Q(), 7, now) == before
