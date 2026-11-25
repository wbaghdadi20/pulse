"""The daily task deletes sessions that ended more than 30 days ago, with their refresh
tokens, and nothing else. It runs in public, at 03:00 UTC, and can run twice."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from celery.schedules import crontab
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import services, tasks
from accounts.models import AccountEvent, RefreshToken, Session, User
from tests.conftest import as_the_worker, session_id_of

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

NOW = datetime(2026, 11, 25, 3, 0, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def walid() -> User:
    return User.objects.create_user("walid@example.com")


def opened(user: User, at: datetime, revoked: datetime | None = None) -> Session:
    """A session opened at `at` (it ends 30 days later), revoked at `revoked`, with
    one refresh token used and the next one."""
    login = services.start_session(user, now=at)
    services.refresh(login.refresh_token, now=at + timedelta(minutes=15))
    session = Session.objects.get(pk=session_id_of(login.access_token))
    if revoked is not None:
        Session.objects.filter(pk=session.pk).update(revoked_at=revoked)
    return session


def left(user: User) -> set[Session]:
    return set(Session.objects.filter(user=user))


def test_only_sessions_ended_more_than_30_days_ago_go(walid):
    still_open = opened(walid, NOW - 5 * DAY)
    revoked_31_days_ago = opened(walid, NOW - 40 * DAY, revoked=NOW - 31 * DAY)
    revoked_29_days_ago = opened(walid, NOW - 40 * DAY, revoked=NOW - 29 * DAY)
    revoked_30_days_ago = opened(walid, NOW - 40 * DAY, revoked=NOW - 30 * DAY)
    expired_31_days_ago = opened(walid, NOW - 61 * DAY)
    expired_29_days_ago = opened(walid, NOW - 59 * DAY)
    expired_30_days_ago = opened(walid, NOW - 60 * DAY)
    revoked_lately_expired_long_ago = opened(walid, NOW - 61 * DAY, revoked=NOW - DAY)

    assert services.delete_ended_sessions(now=NOW) == 3

    assert left(walid) == {
        still_open,
        revoked_29_days_ago,
        revoked_30_days_ago,
        expired_29_days_ago,
        expired_30_days_ago,
    }
    assert revoked_31_days_ago not in left(walid)
    assert expired_31_days_ago not in left(walid)
    assert revoked_lately_expired_long_ago not in left(walid), "ended when it expired"


def test_their_refresh_tokens_go_with_them_and_the_events_stay(walid):
    kept = opened(walid, NOW - 5 * DAY)
    opened(walid, NOW - 40 * DAY, revoked=NOW - 31 * DAY)
    events = AccountEvent.objects.filter(user=walid).count()

    services.delete_ended_sessions(now=NOW)

    tokens = RefreshToken.objects.filter(session__user=walid)
    assert set(tokens.values_list("session_id", flat=True)) == {kept.pk}
    assert tokens.count() == 2
    assert AccountEvent.objects.filter(user=walid).count() == events


def test_it_can_run_twice(walid):
    opened(walid, NOW - 40 * DAY, revoked=NOW - 31 * DAY)
    opened(walid, NOW - 5 * DAY)
    assert services.delete_ended_sessions(now=NOW) == 1

    assert services.delete_ended_sessions(now=NOW) == 0

    assert len(left(walid)) == 1


def test_it_is_one_statement(walid):
    """The refresh tokens go in the database (ON DELETE CASCADE), not row by row."""
    for _ in range(3):
        opened(walid, NOW - 40 * DAY, revoked=NOW - 31 * DAY)

    with CaptureQueriesContext(connection) as queries:
        services.delete_ended_sessions(now=NOW)

    deletes = [q["sql"] for q in queries if q["sql"].startswith("DELETE")]
    assert len(deletes) == 1, deletes
    assert deletes[0].startswith('DELETE FROM "sessions"'), deletes


def test_the_task_runs_in_public_and_logs_the_count(walid, caplog):
    opened(walid, timezone.now() - 40 * DAY, revoked=timezone.now() - 31 * DAY)
    opened(walid, timezone.now() - 5 * DAY)
    caplog.set_level(logging.INFO, logger="accounts.services")

    as_the_worker(tasks.delete_ended_sessions, "public")

    assert len(left(walid)) == 1
    (line,) = [r for r in caplog.records if r.name == "accounts.services"]
    assert line.levelname == "INFO"
    assert line.getMessage() == "deleted 1 ended sessions"


def test_beat_runs_it_every_day_at_three_utc():
    entry = settings.CELERY_BEAT_SCHEDULE["delete-ended-sessions"]

    assert entry["task"] == "accounts.tasks.delete_ended_sessions"
    assert entry["schedule"] == crontab(hour="3", minute="0")
    assert settings.CELERY_TIMEZONE == "UTC"
