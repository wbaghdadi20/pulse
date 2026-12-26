"""apply_retention: the one daily job that deletes audit entries, account events and
operator events past PULSE_AUDIT_RETENTION_DAYS, in each organization and in public
(docs/adr/0044)."""

import logging
from datetime import datetime, timedelta

import pytest
from celery.schedules import crontab
from django.conf import settings as django_settings
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

import accounts.tasks
from accounts.models import AccountEvent, User
from audit.models import AuditEvent
from core import retention, tasks
from core.db import database_clock
from orgs.models import OperatorEvent, Organization
from tests.conftest import as_the_worker

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def kept_100_days(settings) -> None:
    settings.PULSE_AUDIT_RETENTION_DAYS = 100


@pytest.fixture
def now() -> datetime:
    return database_clock()


def entry(org: Organization, at: datetime) -> int:
    with org:
        return AuditEvent.objects.create(
            actor_email="system",
            actor_role="system",
            action="monitor.purged",
            target_type="monitor",
            changes={},
            at=at,
        ).pk


def entries(org: Organization) -> set[int]:
    with org:
        return set(AuditEvent.objects.values_list("pk", flat=True))


def account_event(user: User, at: datetime, action: str = "login") -> AccountEvent:
    return AccountEvent.objects.create(user=user, action=action, at=at)


def operator_event(at: datetime) -> OperatorEvent:
    return OperatorEvent.objects.create(
        actor="Ops Carol", action="sessions.ended", changes={}, at=at
    )


def made_by_carol() -> list[OperatorEvent]:
    """Not those a new test database's organizations left."""
    return list(OperatorEvent.objects.filter(actor="Ops Carol"))


def test_what_is_past_the_period_goes_in_every_organization_and_in_public(
    acme, globex, now
):
    alice = User.objects.create_user("alice@example.com")
    for org in (acme, globex):
        entry(org, now - 101 * DAY)
    kept = {org.slug: entry(org, now - 99 * DAY) for org in (acme, globex)}
    account_event(alice, now - 101 * DAY)
    account_event(alice, now - 500 * DAY, action="mfa_enrolled")
    kept_account = account_event(alice, now - 99 * DAY)
    operator_event(now - 101 * DAY)
    kept_operator = operator_event(now - 99 * DAY)

    as_the_worker(tasks.apply_retention, "public")

    assert entries(acme) == {kept["acme"]}
    assert entries(globex) == {kept["globex"]}
    assert list(AccountEvent.objects.all()) == [kept_account]
    assert made_by_carol() == [kept_operator]


def test_a_second_run_deletes_nothing(acme, now):
    entry(acme, now - 101 * DAY)

    assert retention.run()["audit_events"] == 1
    assert retention.run()["audit_events"] == 0


def test_it_deletes_in_batches_oldest_first(acme, now, monkeypatch):
    monkeypatch.setattr(retention, "BATCH", 2)
    for days in range(105, 100, -1):
        entry(acme, now - days * DAY)

    with CaptureQueriesContext(connection) as queries:
        deleted = retention.run()["audit_events"]

    deletes = [q["sql"] for q in queries if "audit_events" in q["sql"]]
    assert deleted == 5
    # acme's five rows two at a time, then globex's none.
    assert len(deletes) == 4
    assert all("LIMIT 2" in sql for sql in deletes)


def test_one_organization_failing_stops_neither_the_others_nor_public(
    acme, globex, now, monkeypatch, caplog
):
    entry(acme, now - 101 * DAY)
    entry(globex, now - 101 * DAY)
    operator_event(now - 101 * DAY)
    real = retention.delete_old
    broken = acme.schema_name

    def failing_in_acme(kind: retention.Kind, at: datetime) -> int:
        if connection.schema_name == broken:  # type: ignore[attr-defined]
            raise DatabaseError("no")
        return real(kind, at)

    monkeypatch.setattr(retention, "delete_old", failing_in_acme)

    result = as_the_worker(tasks.apply_retention, "public")

    assert "apply_retention failed in" in str(result.retval.exception)
    assert len(entries(acme)) == 1
    assert entries(globex) == set()
    assert made_by_carol() == []


def test_it_logs_how_many_of_each_kind(acme, globex, now, caplog):
    entry(acme, now - 101 * DAY)
    entry(globex, now - 101 * DAY)
    operator_event(now - 101 * DAY)
    caplog.set_level(logging.INFO, logger="core.retention")

    as_the_worker(tasks.apply_retention, "public")

    (line,) = [r for r in caplog.records if r.name == "core.retention"]
    assert line.getMessage() == (
        "retention deleted 2 audit_events, 0 account_events, 1 operator_events"
    )


def test_beat_runs_it_every_day():
    entry = django_settings.CELERY_BEAT_SCHEDULE["apply-retention"]

    assert entry["task"] == "core.tasks.apply_retention"
    assert entry["schedule"] == crontab(hour="3", minute="5")


def test_a_message_the_previous_release_queued_still_deletes_old_account_events(now):
    """ADR 0041: its beat sends the old task's name until it is replaced."""
    alice = User.objects.create_user("alice@example.com")
    account_event(alice, now - 101 * DAY)
    kept = account_event(alice, now - 99 * DAY)

    as_the_worker(accounts.tasks.delete_old_account_events, "public")

    assert list(AccountEvent.objects.all()) == [kept]
