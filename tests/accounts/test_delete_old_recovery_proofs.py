"""The daily task deletes recovery proofs whose end is more than 30 days past, of
every person and in every state. It runs in public, at 03:10 UTC, and can run twice."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from celery.schedules import crontab
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts import recovery, tasks
from accounts.models import RecoveryProof, User
from tests.conftest import as_the_worker

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

NOW = datetime(2026, 12, 1, 3, 10, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def alice() -> User:
    return User.objects.create_user("alice@acme.example", "alice's own passphrase")


def proof(user: User, expires_at: datetime, state: str = "") -> RecoveryProof:
    return RecoveryProof.objects.create(
        user=user,
        proof_hash=f"{RecoveryProof.objects.count():064x}",
        issued_by="Ops Carol",
        created_at=expires_at - timedelta(minutes=15),
        expires_at=expires_at,
        used_at=expires_at - timedelta(minutes=1) if state == "used" else None,
        ended_at=expires_at - timedelta(minutes=1) if state == "ended" else None,
    )


def test_only_proofs_more_than_30_days_past_their_end_go(alice):
    bob = User.objects.create_user("bob@acme.example", "bob's own passphrase")
    gone = {
        proof(alice, NOW - 31 * DAY, "used"),
        proof(alice, NOW - 400 * DAY, "ended"),
        proof(bob, NOW - 31 * DAY, "ended"),
    }
    kept = {
        proof(alice, NOW - 30 * DAY, "used"),
        proof(alice, NOW - 29 * DAY, "ended"),
        proof(bob, NOW + timedelta(minutes=10)),
    }

    assert recovery.delete_old(now=NOW) == len(gone)

    assert set(RecoveryProof.objects.all()) == kept


def test_it_can_run_twice(alice):
    proof(alice, NOW - 31 * DAY, "used")
    assert recovery.delete_old(now=NOW) == 1

    assert recovery.delete_old(now=NOW) == 0


def test_it_is_one_statement(alice):
    for state in ("used", "ended", ""):
        proof(alice, NOW - 31 * DAY, state)

    with CaptureQueriesContext(connection) as queries:
        recovery.delete_old(now=NOW)

    (statement,) = [q["sql"] for q in queries]
    assert statement.startswith('DELETE FROM "recovery_proofs"'), statement


def test_the_task_runs_in_public_and_logs_the_count(alice, caplog):
    proof(alice, timezone.now() - 31 * DAY, "used")
    proof(alice, timezone.now() + timedelta(minutes=5))
    caplog.set_level(logging.INFO, logger="accounts.recovery")

    as_the_worker(tasks.delete_old_recovery_proofs, "public")

    assert RecoveryProof.objects.count() == 1
    (line,) = [r for r in caplog.records if r.name == "accounts.recovery"]
    assert line.levelname == "INFO"
    assert line.getMessage() == "deleted 1 recovery proofs"


def test_beat_runs_it_every_day_after_the_other_deletions():
    entry = settings.CELERY_BEAT_SCHEDULE["delete-old-recovery-proofs"]

    assert entry["task"] == "accounts.tasks.delete_old_recovery_proofs"
    assert entry["schedule"] == crontab(hour="3", minute="10")
