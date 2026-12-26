"""When each monitor was monitored, and at which interval, whatever code changes it:
the API, the previous release, a hand-written UPDATE (docs/adr/0065, part 1)."""

from collections.abc import Iterable
from datetime import timedelta
from itertools import pairwise
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from hypothesis import example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from core.db import database_clock, violated_constraint
from monitors.models import Monitor, MonitorIntervalPeriod
from orgs import services as orgs
from tests.conftest import MONITOR_PAYLOAD, create_monitor

pytestmark = pytest.mark.django_db


def history(monitor_id: int) -> list[MonitorIntervalPeriod]:
    return list(
        MonitorIntervalPeriod.objects.filter(monitor_id=monitor_id).order_by(
            "since", "pk"
        )
    )


def shown(periods: Iterable[MonitorIntervalPeriod]) -> list[tuple[int, bool]]:
    """(interval, still open) of each period."""
    return [(p.interval_s, p.until is None) for p in periods]


def by_hand(statement: str, *params: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


def set_interval(monitor: Monitor, seconds: int) -> None:
    by_hand("UPDATE monitors SET interval_s = %s WHERE id = %s", seconds, monitor.pk)


def test_a_monitor_made_through_the_api_opens_a_period_at_its_interval(api):
    before = database_clock()

    created = api.post(
        "/monitors/",
        {**MONITOR_PAYLOAD, "interval_s": 60},
        format="json",
    )

    assert created.status_code == 201, created.content
    (period,) = history(created.json()["id"])
    assert (period.interval_s, period.until) == (60, None)
    assert before <= period.since <= database_clock()


def test_changing_the_interval_closes_the_period_and_opens_the_next_at_that_moment(api):
    monitor = create_monitor(interval_s=60)

    for seconds in (3600, 30):
        changed = api.patch(
            f"/monitors/{monitor.pk}/", {"interval_s": seconds}, format="json"
        )
        assert changed.status_code == 200, changed.content

    first, second, third = history(monitor.pk)
    assert shown([first, second, third]) == [(60, False), (3600, False), (30, True)]
    assert (first.until, second.until) == (second.since, third.since)


def test_two_changes_in_one_transaction_leave_two_contiguous_changes():
    monitor = create_monitor(interval_s=60)

    with transaction.atomic():
        set_interval(monitor, 3600)
        set_interval(monitor, 30)

    first, second, third = history(monitor.pk)
    assert shown([first, second, third]) == [(60, False), (3600, False), (30, True)]
    assert (first.until, second.until) == (second.since, third.since)


def test_other_changes_and_the_same_interval_write_no_period(api):
    monitor = create_monitor(interval_s=60)

    changed = api.patch(
        f"/monitors/{monitor.pk}/", {"interval_s": 60, "name": "Till"}, format="json"
    )
    monitor.refresh_from_db()
    monitor.save()  # every column in its SET, as the previous release saves one

    assert changed.status_code == 200, changed.content
    assert shown(history(monitor.pk)) == [(60, True)]


def test_a_deletion_closes_the_period_at_the_moment_the_monitor_was_deleted(api):
    monitor = create_monitor(interval_s=60)

    assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204

    (period,) = history(monitor.pk)
    assert period.until == Monitor.all_objects.get(pk=monitor.pk).deleted_at


def test_a_restored_monitor_opens_a_new_period_and_the_gap_stays(api):
    monitor = create_monitor(interval_s=60)
    api.delete(f"/monitors/{monitor.pk}/")
    deleted_at = Monitor.all_objects.get(pk=monitor.pk).deleted_at
    before = database_clock()

    restored = api.post(f"/monitors/{monitor.pk}/restore/")

    assert restored.status_code == 200, restored.content
    first, second = history(monitor.pk)
    assert shown([first, second]) == [(60, False), (60, True)]
    assert first.until == deleted_at
    assert before <= second.since <= database_clock()


def test_an_interval_changed_while_deleted_opens_nothing_until_the_restore(api):
    monitor = create_monitor(interval_s=60)
    api.delete(f"/monitors/{monitor.pk}/")

    set_interval(monitor, 30)

    assert shown(history(monitor.pk)) == [(60, False)]
    api.post(f"/monitors/{monitor.pk}/restore/")
    assert shown(history(monitor.pk)) == [(60, False), (30, True)]


def test_a_row_removed_as_v0_2_0_deletes_one_closes_its_period():
    monitor = create_monitor(interval_s=60)
    before = database_clock()

    by_hand("DELETE FROM monitors WHERE id = %s", monitor.pk)

    (period,) = history(monitor.pk)
    assert period.until is not None
    assert before <= period.until <= database_clock()


def test_a_clock_that_stepped_back_refuses_no_change_and_leaves_no_gap(api):
    monitor = create_monitor(interval_s=60)
    ahead = database_clock() + timedelta(hours=1)
    MonitorIntervalPeriod.objects.filter(monitor_id=monitor.pk).update(since=ahead)

    changed = api.patch(f"/monitors/{monitor.pk}/", {"interval_s": 30}, format="json")

    assert changed.status_code == 200, changed.content
    first, second = history(monitor.pk)
    assert shown([first, second]) == [(60, False), (30, True)]
    assert first.since == first.until == second.since == ahead


def test_a_deletion_dated_before_the_period_closes_it_where_it_began():
    monitor = create_monitor(interval_s=60)
    now = database_clock()

    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now - timedelta(days=9), purge_after=now
    )

    (period,) = history(monitor.pk)
    assert period.until == period.since


def test_a_restore_after_the_clock_stepped_back_opens_where_the_last_period_ended(api):
    """Deleted at 12:00, then the clock goes back to 11:00 and it is restored."""
    monitor = create_monitor(interval_s=60)
    ahead = database_clock() + timedelta(hours=1)
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=ahead, purge_after=ahead + timedelta(days=30)
    )

    restored = api.post(f"/monitors/{monitor.pk}/restore/")

    assert restored.status_code == 200, restored.content
    first, second = history(monitor.pk)
    assert shown([first, second]) == [(60, False), (60, True)]
    assert first.until == second.since == ahead


def test_each_period_says_from_when_its_run_of_monitoring_counts(api):
    """One grace after a creation or a restore, whatever the interval became since."""
    monitor = create_monitor(interval_s=10)
    set_interval(monitor, 3600)
    api.delete(f"/monitors/{monitor.pk}/")
    api.post(f"/monitors/{monitor.pk}/restore/")
    set_interval(monitor, 10)

    first, second, third, fourth = history(monitor.pk)

    created = min(monitor.created_at, first.since)
    assert first.counts_from == second.counts_from == created + timedelta(seconds=5)
    assert third.counts_from == third.since + timedelta(seconds=10)
    assert fourth.counts_from == third.counts_from


hours = st.integers(min_value=-72, max_value=72)
writes = st.lists(
    st.one_of(
        st.tuples(st.just("interval"), st.sampled_from([30, 60, 300])),
        st.tuples(st.just("delete"), hours),
        st.tuples(st.just("restore"), st.just(0)),
    ),
    max_size=8,
)


@hypothesis_settings(deadline=None)
@given(writes=writes)
@example(writes=[("restore", 0), ("delete", 46), ("delete", 46), ("restore", 0)])
def test_whatever_the_dates_no_write_is_refused_and_no_period_overlaps(writes):
    """A deletion's date stands for the clock at that moment, hours off either way."""
    with transaction.atomic():
        monitor = create_monitor(None)
        now = database_clock()
        for kind, value in writes:
            row = Monitor.all_objects.filter(pk=monitor.pk)
            if kind == "interval":
                row.update(interval_s=value)
            elif kind == "delete":
                at = now + timedelta(hours=value)
                row.update(deleted_at=at, purge_after=at + timedelta(days=30))
            else:
                row.update(deleted_at=None, purge_after=None)

        periods = history(monitor.pk)
        for one, following in pairwise(periods):
            assert one.until is not None
            assert one.until <= following.since
        row_now = Monitor.all_objects.get(pk=monitor.pk)
        still_open = [p.interval_s for p in periods if p.until is None]
        assert still_open == ([row_now.interval_s] if not row_now.deleted_at else [])
        transaction.set_rollback(True)


def test_one_organizations_changes_write_nothing_in_another(acme, globex):
    monitor = create_monitor(interval_s=60)
    set_interval(monitor, 30)

    with globex:
        assert not MonitorIntervalPeriod.objects.exists()
        theirs = create_monitor(None, interval_s=300)
        set_interval(theirs, 600)
        assert shown(history(theirs.pk)) == [(300, False), (600, True)]
    assert MonitorIntervalPeriod.objects.count() == 2


def test_a_new_organization_records_from_its_first_monitor():
    """Its schema is cloned from the template: the triggers come with it."""
    org = orgs.create_organization("Initech", "initech", by="test")

    with org:
        monitor = create_monitor(None, interval_s=60)
        set_interval(monitor, 30)
        by_hand("DELETE FROM monitors WHERE id = %s", monitor.pk)

        assert shown(history(monitor.pk)) == [(60, False), (30, False)]


@pytest.mark.parametrize("until", [None, timedelta(days=1)], ids=["open", "ended"])
def test_a_period_that_overlaps_another_is_refused_by_name(until):
    monitor = create_monitor()
    now = database_clock()

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        MonitorIntervalPeriod.objects.create(
            monitor_id=monitor.pk,
            interval_s=60,
            since=now,
            until=until and now + until,
            counts_from=now,
        )

    assert violated_constraint(refused.value) == "ex_monitor_interval_overlap"


def test_a_period_cannot_end_before_it_starts():
    now = timezone.now()

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        MonitorIntervalPeriod.objects.create(
            monitor_id=1,
            interval_s=60,
            since=now,
            until=now - timedelta(seconds=1),
            counts_from=now,
        )

    assert violated_constraint(refused.value) == "ck_monitor_interval_period"
