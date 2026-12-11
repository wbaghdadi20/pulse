"""The daily task deletes outgoing mail records more than 30 days old, of every
organization and none. It runs in public, at 03:20 UTC, and can run twice."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from celery.schedules import crontab
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core import mail, tasks
from core.models import OutgoingMail
from orgs.models import Organization
from tests.conftest import as_the_worker

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

NOW = datetime(2026, 12, 1, 3, 20, tzinfo=UTC)
DAY = timedelta(days=1)


def record(at: datetime, organization: Organization | None = None) -> OutgoingMail:
    return OutgoingMail.objects.create(
        created_at=at,
        kind=OutgoingMail.Kind.ALERT,
        organization=organization,
        recipient_domain="globex.test",
        result=OutgoingMail.Result.SENT,
    )


def test_only_records_more_than_30_days_old_go(acme, globex):
    gone = {
        record(NOW - 31 * DAY, acme),
        record(NOW - 400 * DAY, globex),
        record(NOW - 31 * DAY),
    }
    kept = {record(NOW - 30 * DAY, acme), record(NOW - 29 * DAY, globex), record(NOW)}

    assert mail.delete_old(now=NOW) == len(gone)

    assert set(OutgoingMail.objects.all()) == kept


def test_it_can_run_twice():
    record(NOW - 31 * DAY)
    assert mail.delete_old(now=NOW) == 1

    assert mail.delete_old(now=NOW) == 0


def test_it_is_one_statement():
    for _ in range(3):
        record(NOW - 31 * DAY)

    with CaptureQueriesContext(connection) as queries:
        mail.delete_old(now=NOW)

    (statement,) = [q["sql"] for q in queries]
    assert statement.startswith('DELETE FROM "outgoing_mail"'), statement


def test_the_task_runs_in_public_and_logs_the_count(caplog):
    record(timezone.now() - 31 * DAY)
    record(timezone.now())
    caplog.set_level(logging.INFO, logger="core.mail")

    as_the_worker(tasks.delete_old_outgoing_mail, "public")

    assert OutgoingMail.objects.count() == 1
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "INFO"
    assert line.getMessage() == "deleted 1 outgoing mail records"


def test_beat_runs_it_every_day_after_the_api_keys_cleanup():
    entry = settings.CELERY_BEAT_SCHEDULE["delete-old-outgoing-mail"]

    assert entry["task"] == "core.tasks.delete_old_outgoing_mail"
    assert entry["schedule"] == crontab(hour="3", minute="20")
