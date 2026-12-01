"""The daily task deletes account events more than 90 days old, of every person and
every action. It runs in public, at 03:05 UTC, and can run twice."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from celery.schedules import crontab
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import services, tasks
from accounts.models import AccountEvent, User
from tests.conftest import as_the_worker

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

NOW = datetime(2026, 12, 1, 3, 5, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice@example.com")


def event(user: User, at: datetime, action: str = "login") -> AccountEvent:
    return AccountEvent.objects.create(
        user=user, action=action, address="203.0.113.9", at=at
    )


def test_only_events_more_than_90_days_old_go(alice):
    bob = User.objects.create_user("bob@example.com")
    gone = {
        event(alice, NOW - 91 * DAY),
        event(alice, NOW - 400 * DAY, action="login_failed"),
        event(bob, NOW - 91 * DAY, action="refresh_reused"),
    }
    kept = {
        event(alice, NOW - 90 * DAY),
        event(alice, NOW - 89 * DAY, action="login_failed"),
        event(bob, NOW),
    }

    assert services.delete_old_account_events(now=NOW) == len(gone)

    assert set(AccountEvent.objects.all()) == kept


def test_it_can_run_twice(alice):
    event(alice, NOW - 91 * DAY)
    assert services.delete_old_account_events(now=NOW) == 1

    assert services.delete_old_account_events(now=NOW) == 0


def test_it_is_one_statement(alice):
    for _ in range(3):
        event(alice, NOW - 91 * DAY)

    with CaptureQueriesContext(connection) as queries:
        services.delete_old_account_events(now=NOW)

    (statement,) = [q["sql"] for q in queries]
    assert statement.startswith('DELETE FROM "account_events"'), statement


def test_the_task_runs_in_public_and_logs_the_count(alice, caplog):
    event(alice, timezone.now() - 91 * DAY)
    event(alice, timezone.now())
    caplog.set_level(logging.INFO, logger="accounts.services")

    as_the_worker(tasks.delete_old_account_events, "public")

    assert AccountEvent.objects.count() == 1
    (line,) = [r for r in caplog.records if r.name == "accounts.services"]
    assert line.levelname == "INFO"
    assert line.getMessage() == "deleted 1 account events"


def test_beat_runs_it_every_day_after_the_sessions_cleanup():
    entry = settings.CELERY_BEAT_SCHEDULE["delete-old-account-events"]

    assert entry["task"] == "accounts.tasks.delete_old_account_events"
    assert entry["schedule"] == crontab(hour="3", minute="5")
