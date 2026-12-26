"""Restoring a deleted monitor, and the list of those that can still be restored
(docs/adr/0048). Who may: whoever may delete it. Each route per role:
tests/orgs/test_route_actions.py."""

from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from core.db import database_clock
from monitors import rollup, services
from monitors.models import Alert, Check, CheckHour, Incident, Monitor
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from teams.models import Team, TeamRole
from tests.conftest import (
    another_checked_lately,
    client_for,
    contact_problems,
    create_monitor,
    create_team,
    default_owner,
    membership_of,
)

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}


def person(email: str, role: Membership.Role = Membership.Role.MEMBER) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def as_(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)


def delete(monitor: Monitor) -> Monitor:
    """Deleted by the owner, as the API does it; the row as it is now."""
    services.delete_monitor(
        Actor.of(membership_of(default_owner()), SecondFactor.PROVEN), monitor
    )
    return Monitor.all_objects.get(pk=monitor.pk)


def restore(client: APIClient, monitor: Monitor) -> Any:
    return client.post(f"/monitors/{monitor.pk}/restore/")


@pytest.fixture
def erp(db) -> Team:
    return create_team("ERP")


@pytest.fixture
def lead(erp) -> Membership:
    lead = person("lead@example.com")
    erp.members.create(membership=lead, role=TeamRole.LEAD)
    return lead


@pytest.fixture
def gone(api, erp) -> Monitor:
    """An ERP monitor with a check, an hour and an ended incident, then deleted."""
    monitor = create_monitor(name="erp-login", team=erp)
    Check.objects.create(
        monitor=monitor, checked_at=timezone.now(), outcome="up", latency_ms=10
    )
    CheckHour.objects.create(
        monitor=monitor,
        hour=timezone.now().replace(minute=0, second=0, microsecond=0),
        checks=1,
        failures=0,
        latency_buckets={"16": 1},
    )
    Incident.objects.create(monitor=monitor, cause="down")
    return delete(monitor)


# --- restore --------------------------------------------------------------------


@pytest.mark.parametrize("role", ["owner", "admin", "lead"])
def test_whoever_may_delete_it_restores_it_with_its_history(api, gone, lead, role):
    caller = {
        "owner": api,
        "admin": as_(person("admin@example.com", Membership.Role.ADMIN)),
        "lead": as_(lead),
    }[role]
    before = database_clock()

    response = restore(caller, gone)

    assert response.status_code == 200
    assert response.json()["name"] == "erp-login"
    monitor = Monitor.objects.get(pk=gone.pk)
    assert (monitor.deleted_at, monitor.purge_after) == (None, None)
    assert before <= monitor.next_check_at <= database_clock()
    counts = (
        Check.objects.filter(monitor=monitor).count(),
        CheckHour.objects.filter(monitor=monitor).count(),
        Incident.objects.filter(monitor=monitor).count(),
    )
    assert counts == (1, 1, 1)
    assert api.get(f"/monitors/{gone.pk}/").status_code == 200
    assert contact_problems() == []


def test_a_restored_monitor_is_claimed_at_the_next_tick(api, gone):
    restore(api, gone)

    assert services.claim_due_monitors(now=database_clock()) == [
        (gone.pk, gone.interval_s)
    ]


def test_the_incident_closed_by_the_deletion_stays_closed(api, gone):
    restore(api, gone)

    (incident,) = Incident.objects.filter(monitor=gone)
    assert incident.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert incident.resolved_at == gone.deleted_at


@pytest.mark.parametrize("who", ["team member", "in no team", "lead elsewhere"])
def test_anyone_else_is_refused(gone, erp, who):
    caller = person("someone@example.com")
    if who == "team member":
        erp.members.create(membership=caller, role=TeamRole.MEMBER)
    elif who == "lead elsewhere":
        create_team("Shop").members.create(membership=caller, role=TeamRole.LEAD)

    response = restore(as_(caller), gone)

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert Monitor.all_objects.get(pk=gone.pk).deleted_at is not None


def test_a_lead_may_not_restore_a_monitor_in_no_team(api, lead):
    monitor = delete(create_monitor(name="no-team"))

    assert restore(as_(lead), monitor).status_code == 403


def test_a_live_or_unknown_monitor_is_a_404(api, monitor):
    assert restore(api, monitor).status_code == 404
    assert api.post("/monitors/999999/restore/").status_code == 404


def test_another_organizations_monitor_is_a_404(api, globex):
    now = timezone.now()
    with globex:
        theirs = create_monitor(contact=None, name="theirs")
        Monitor.objects.filter(pk=theirs.pk).update(
            deleted_at=now, purge_after=now + timedelta(days=7)
        )

    assert restore(api, theirs).status_code == 404
    with globex:
        assert Monitor.all_objects.get(pk=theirs.pk).deleted_at is not None


def test_once_purge_after_is_reached_it_is_a_404(api, gone, monkeypatch):
    assert gone.purge_after is not None
    monkeypatch.setattr(services, "database_clock", lambda: gone.purge_after)

    assert restore(api, gone).status_code == 404


@pytest.mark.parametrize("days_now", [1, 30])
def test_a_deletion_keeps_the_deadline_it_was_given_when_the_setting_changes(
    api, erp, settings, monkeypatch, days_now
):
    settings.PULSE_GRACE_DAYS = 7
    gone = delete(create_monitor(name="erp-login", team=erp))
    assert gone.deleted_at is not None
    deadline = gone.deleted_at + timedelta(days=7)
    assert gone.purge_after == deadline

    settings.PULSE_GRACE_DAYS = days_now

    monkeypatch.setattr(services, "database_clock", lambda: deadline)
    assert restore(api, gone).status_code == 404
    last_moment = deadline - timedelta(seconds=1)
    monkeypatch.setattr(services, "database_clock", lambda: last_moment)
    assert restore(api, gone).status_code == 200


def test_restored_after_its_raw_checks_went_it_has_their_hourly_sums(
    api, erp, settings
):
    """Deleted 20 days ago: longer than raw checks are kept, within the grace period."""
    settings.PULSE_RAW_CHECK_DAYS, settings.PULSE_GRACE_DAYS = 7, 30
    deleted_at = timezone.now() - timedelta(days=20)
    monitor = create_monitor(
        name="erp-login", team=erp, created_at=deleted_at - timedelta(days=1)
    )
    for minutes, outcome in ((10, "up"), (20, "down")):
        Check.objects.create(
            monitor=monitor,
            checked_at=deleted_at - timedelta(minutes=minutes),
            outcome=outcome,
            latency_ms=10,
        )
    delete(monitor)
    Monitor.all_objects.filter(pk=monitor.pk).update(
        deleted_at=deleted_at, purge_after=deleted_at + timedelta(days=30)
    )
    another_checked_lately()

    rollup.hourly()
    response = restore(api, monitor)

    assert response.status_code == 200
    assert response.json()["latest_check"] is None
    assert not Check.objects.filter(monitor=monitor).exists()
    uptime = api.get(f"/monitors/{monitor.pk}/uptime/", {"days": 30}).json()
    assert uptime["checks"] == 2


def test_a_taken_name_is_a_409(api, gone):
    create_monitor(name="erp-login")

    response = restore(api, gone)

    assert response.status_code == 409
    assert response.json()["detail"] == 'A monitor named "erp-login" already exists.'
    assert Monitor.all_objects.get(pk=gone.pk).deleted_at is not None


def test_the_role_is_refused_before_the_name(gone, erp):
    create_monitor(name="erp-login")
    caller = person("member@example.com")

    assert restore(as_(caller), gone).status_code == 403


def test_two_deleted_with_one_name_restore_one_then_409(api, erp):
    first = delete(create_monitor(name="shop", team=erp))
    second = delete(create_monitor(name="shop", team=erp))

    assert restore(api, first).status_code == 200
    assert restore(api, second).status_code == 409


def test_restoring_twice_is_a_404_the_second_time(api, gone):
    assert restore(api, gone).status_code == 200
    assert restore(api, gone).status_code == 404


def test_a_body_is_ignored(api, gone):
    response = api.post(
        f"/monitors/{gone.pk}/restore/", {"name": "other"}, format="json"
    )

    assert response.status_code == 200
    assert Monitor.objects.get(pk=gone.pk).name == "erp-login"


def test_a_monitor_whose_team_was_deleted_is_restored_at_organization_level(
    api, gone, erp, lead
):
    assert api.delete(f"/teams/{erp.pk}/").status_code == 204

    assert restore(as_(lead), gone).status_code == 403
    response = restore(api, gone)

    assert (response.status_code, response.json()["team"]) == (200, None)


def test_a_public_monitor_comes_back_on_the_status_page(
    api, erp, django_capture_on_commit_callbacks
):
    shown = delete(create_monitor(name="shop", team=erp, is_public=True))
    assert api.get("/status").json()["monitors"] == []

    with django_capture_on_commit_callbacks(execute=True):
        assert restore(api, shown).status_code == 200

    assert [m["name"] for m in api.get("/status").json()["monitors"]] == ["shop"]
    assert Monitor.objects.get(pk=shown.pk).public_since == shown.public_since


# --- the deleted list -----------------------------------------------------------


def test_every_member_lists_the_deleted_monitors_newest_deletion_first(
    api, erp, monkeypatch
):
    older = delete(create_monitor(name="older", team=erp))
    newer = delete(create_monitor(name="newer"))
    create_monitor(name="live")
    reader = as_(person("reader@example.com"))

    response = reader.get("/monitors/deleted/")

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 2
    assert [m["id"] for m in body["results"]] == [newer.pk, older.pk]
    first = body["results"][0]
    assert first["next_check_at"] is None
    assert first["deleted_at"] is not None
    assert first["purge_after"] is not None


def test_past_purge_after_is_left_out(api, gone, monkeypatch):
    assert gone.purge_after is not None
    monkeypatch.setattr(services, "database_clock", lambda: gone.purge_after)

    assert api.get("/monitors/deleted/").json()["count"] == 0


def test_none_deleted_is_an_empty_page(api, monitor):
    assert api.get("/monitors/deleted/").json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }


def test_the_list_pages_with_limit_and_offset(api):
    for n in range(3):
        delete(create_monitor(name=f"m{n}"))

    body = api.get("/monitors/deleted/?limit=2&offset=2").json()

    assert body["count"] == 3
    assert len(body["results"]) == 1


def queries_of(api: APIClient) -> int:
    with CaptureQueriesContext(connection) as queries:
        assert api.get("/monitors/deleted/").status_code == 200
    return len(queries)


def test_the_list_takes_as_many_queries_for_one_as_for_twenty(api):
    delete(create_monitor(name="m0"))
    one = queries_of(api)
    for n in range(1, 20):
        delete(create_monitor(name=f"m{n}"))

    assert queries_of(api) == one


# --- after the restore ----------------------------------------------------------


def fresh(monitor: Monitor) -> Monitor:
    return Monitor.objects.get(pk=monitor.pk)


def test_three_down_checks_after_a_restore_open_a_new_incident_and_alert(
    api, monitor, fake_check, settings
):
    settings.PULSE_FAIL_THRESHOLD = 3
    fake_check(ok=False)
    for _ in range(3):
        services.check_monitor(monitor)
    (closed,) = Incident.objects.filter(monitor=monitor)
    api.delete(f"/monitors/{monitor.pk}/")
    restore(api, monitor)
    alerts_of_closed = set(Alert.objects.filter(incident=closed).values_list("pk"))

    for _ in range(3):
        services.check_monitor(fresh(monitor))

    closed.refresh_from_db()
    assert closed.closed_reason == Incident.ClosedReason.MONITOR_DELETED
    assert set(Alert.objects.filter(incident=closed).values_list("pk")) == (
        alerts_of_closed
    )
    (opened,) = Incident.objects.filter(monitor=monitor, resolved_at__isnull=True)
    assert opened.pk != closed.pk
    (alert,) = Alert.objects.filter(incident=opened)
    assert alert.kind == Alert.Kind.OPENED
    assert alert.notification is not None
    assert alert.notification.kind == "incident.opened"


def test_failures_before_the_deletion_do_not_count_after_a_restore(
    api, monitor, fake_check, settings
):
    settings.PULSE_FAIL_THRESHOLD = 3
    fake_check(ok=False)
    for _ in range(2):
        services.check_monitor(monitor)
    api.delete(f"/monitors/{monitor.pk}/")
    restore(api, monitor)

    services.check_monitor(fresh(monitor))
    assert not Incident.objects.filter(monitor=monitor).exists()
    services.check_monitor(fresh(monitor))
    assert not Incident.objects.filter(monitor=monitor).exists()

    services.check_monitor(fresh(monitor))
    assert (
        Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).count() == 1
    )


def test_a_check_in_flight_across_a_delete_and_a_restore_opens_nothing(
    api, monitor, fake_check, settings, monkeypatch
):
    settings.PULSE_FAIL_THRESHOLD = 3
    fake_check(ok=False)
    for _ in range(2):
        services.check_monitor(monitor)
    in_flight = fresh(monitor)
    probe = fake_check.probe

    def deleted_and_restored_meanwhile(checked: Monitor) -> Any:
        api.delete(f"/monitors/{monitor.pk}/")
        restore(api, monitor)
        return probe(checked)

    monkeypatch.setattr(services, "probe", deleted_and_restored_meanwhile)

    services.check_monitor(in_flight)

    assert not Incident.objects.filter(monitor=monitor).exists()
