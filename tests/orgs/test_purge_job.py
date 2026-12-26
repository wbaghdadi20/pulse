"""The purge's run (orgs/purge.py, docs/adr/0059): every step in every
organization, a failure named at the end, the switch, the dry run, the commands.
Each starts in public, as the worker and manage.py do."""

import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.db import database_clock
from monitors.models import Monitor, PurgedMonitor
from notifications.models import Destination
from orgs import purge, tasks
from tests.conftest import create_destination, create_monitor
from tests.monitors.test_purge import (
    days_stored,
    deleted,
    everything_of,
    notification_about,
    with_history,
)
from tests.notifications.test_purge_destinations import delivery_to

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

SAME_ID = 900_001


@pytest.fixture
def due_in_both(acme, globex) -> tuple[Monitor, Monitor]:
    """A monitor past its purge_after in each organization, with the same id."""
    with globex:
        days_stored()
        theirs = deleted(with_history(create_monitor(None, id=SAME_ID)))
    with acme:
        days_stored()
        ours = deleted(with_history(create_monitor(id=SAME_ID)))
    return ours, theirs


def test_each_organization_purges_its_own(due_in_both, acme, globex, caplog):
    caplog.set_level(logging.INFO)

    summary = purge.run()

    assert (summary.purged["monitor"], summary.failed) == (2, [])
    for org in (acme, globex):
        with org:
            assert not Monitor.all_objects.filter(pk=SAME_ID).exists()
            assert PurgedMonitor.objects.filter(pk=SAME_ID).exists()
    assert "purge: purged monitor 2; waiting 0; failed 0;" in caplog.text


def test_a_failure_leaves_that_monitor_whole_and_names_it(
    due_in_both, acme, monkeypatch
):
    ours, _ = due_in_both
    with acme:
        before = everything_of(ours)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("monitors.purge.audit.record", fail)
        with pytest.raises(RuntimeError) as failed:
            tasks.purge_deleted()

    assert str(failed.value) == (
        f"purge failed for monitor {SAME_ID} in {acme}; monitor {SAME_ID} in "
        f"{type(acme).objects.get(slug='globex')}"
    )
    with acme:
        assert everything_of(ours) == before
        assert not PurgedMonitor.objects.filter(pk=SAME_ID).exists()

    assert purge.run().purged["monitor"] == 2


def test_one_failing_monitor_does_not_stop_the_next(acme, monkeypatch):
    with acme:
        days_stored()
        first, second = (deleted(create_monitor(name=n)) for n in ("first", "second"))
    real = purge.steps()[0].purge

    def failing_first(pk: int) -> purge.Outcome:
        if pk == first.pk:
            raise RuntimeError("disk full")
        return real(pk)

    step = purge.Step("monitor", purge.steps()[0].due, failing_first, lambda pk: None)
    monkeypatch.setattr(purge, "steps", lambda: [step])

    summary = purge.run()

    assert summary.failed == [f"monitor {first.pk} in {acme}"]
    with acme:
        assert Monitor.all_objects.filter(pk=first.pk).exists()
        assert not Monitor.all_objects.filter(pk=second.pk).exists()


def test_waiting_is_counted_and_logged_with_its_reason(acme, caplog):
    caplog.set_level(logging.INFO)
    with acme:
        days_stored()
        monitor = deleted(create_monitor())
        notification_about(monitor, "sending")

    summary = purge.run()

    assert (summary.waiting, summary.purged["monitor"]) == (1, 0)
    assert (
        f"purge of monitor {monitor.pk} in {acme} waits: deliveries in flight"
        in caplog.text
    )


# --- the switch -----------------------------------------------------------------------


def test_switched_off_it_changes_nothing_and_says_what_it_leaves(
    due_in_both, acme, settings, caplog
):
    settings.PULSE_PURGE_ENABLED = False
    caplog.set_level(logging.INFO)
    ours, _ = due_in_both
    with acme:
        before = everything_of(ours)

    with CaptureQueriesContext(connection) as queries:
        summary = purge.run()

    with acme:
        assert everything_of(ours) == before
    assert not [q for q in queries if q["sql"].startswith(("DELETE", "INSERT"))]
    assert f"purge off: monitor {SAME_ID} in {acme} left as it is" in caplog.text
    assert summary.line().startswith("purge: purge off; waiting 0; failed 0;")


# --- the commands ---------------------------------------------------------------------


def test_the_dry_run_prints_each_object_and_takes_no_lock(due_in_both, acme):
    ours, _ = due_in_both
    with acme:
        before = everything_of(ours)
    out = StringIO()

    with CaptureQueriesContext(connection) as queries:
        call_command("purge_dry_run", stdout=out)

    lines = out.getvalue().splitlines()
    assert lines[0] == (
        f"monitor {SAME_ID} in {acme}: purge_after {ours.purge_after.isoformat()}, "
        "purge; alerts 1, incidents 1, checks 2, hours 1, notifications_stripped 1, "
        "deliveries_stripped 1, attempts_stripped 1, deliveries_ended 0, "
        "deliveries_failed 0, deliveries_expired 0"
    )
    assert lines[-1] == "2 objects past their purge_after, 0 slugs past their hold"
    with acme:
        assert everything_of(ours) == before
    sql = [q["sql"] for q in queries]
    assert not [s for s in sql if "FOR UPDATE" in s or "FOR NO KEY" in s]
    assert not [s for s in sql if s.startswith(("DELETE", "INSERT", "UPDATE"))]


def test_the_dry_run_says_why_one_waits(acme):
    with acme:
        monitor = deleted(create_monitor())
    out = StringIO()

    call_command("purge_dry_run", stdout=out)

    assert "wait: daily figures not stored yet; alerts 0" in out.getvalue()
    with acme:
        assert Monitor.all_objects.filter(pk=monitor.pk).exists()


def test_the_purge_command_purges_and_prints_the_summary(due_in_both, acme):
    out = StringIO()

    call_command("purge", stdout=out)

    assert out.getvalue().startswith("purge: purged monitor 2; waiting 0; failed 0;")
    with acme:
        assert not Monitor.all_objects.filter(pk=SAME_ID).exists()


def test_the_purge_command_fails_naming_what_failed(due_in_both, monkeypatch):
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr("monitors.purge.audit.record", fail)

    with pytest.raises(CommandError, match=f"monitor {SAME_ID} in acme"):
        call_command("purge", stdout=StringIO())


def test_the_dry_run_counts_what_it_would_strip_end_and_keep_as_failed(acme):
    with acme:
        days_stored()
        monitor = deleted(create_monitor())
        notification_about(monitor, "pending")
        notification_about(monitor, "failed")
    out = StringIO()

    call_command("purge_dry_run", stdout=out)

    assert (
        "purge; alerts 0, incidents 0, checks 0, hours 0, notifications_stripped 2, "
        "deliveries_stripped 2, attempts_stripped 2, deliveries_ended 1, "
        "deliveries_failed 1, deliveries_expired 0"
    ) in out.getvalue()


def test_the_dry_run_says_a_delivery_in_flight_holds_it(acme):
    with acme:
        days_stored()
        monitor = deleted(create_monitor())
        notification_about(monitor, "sending")
    out = StringIO()

    call_command("purge_dry_run", stdout=out)

    assert f"monitor {monitor.pk} in {acme}" in out.getvalue()
    assert "wait: deliveries in flight;" in out.getvalue()


def test_each_organization_purges_its_own_destination(acme, globex):
    for org in (acme, globex):
        with org:
            destination = create_destination(deleted=True, routed=False)
            Destination.objects.filter(pk=destination.pk).update(
                id=SAME_ID, purge_after=database_clock() - timedelta(minutes=1)
            )
    with acme:
        delivery_to(Destination.objects.get(pk=SAME_ID))

    summary = purge.run()

    assert summary.purged["destination"] == 2
    with acme:
        assert Destination.objects.get(pk=SAME_ID).purged_at is not None
    with globex:
        assert not Destination.objects.filter(pk=SAME_ID).exists()
