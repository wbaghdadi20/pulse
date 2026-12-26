"""core.db.other_sessions: who else is connected to this database right now."""

import threading
from datetime import timedelta

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone

from core.db import delete_in_parts, other_sessions
from monitors.models import Monitor
from tests.conftest import create_monitor


@pytest.mark.django_db
def test_other_sessions_names_a_second_connection():
    ready, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET application_name = 'second'")
                ready.set()
                done.wait(10)
        finally:
            connections["default"].close()

    second = threading.Thread(target=hold)
    second.start()
    try:
        assert ready.wait(10)
        assert any(session.startswith("second from ") for session in other_sessions())
    finally:
        done.set()
        second.join()


@pytest.mark.django_db
def test_other_sessions_leaves_out_its_own():
    with connection.cursor() as cursor:
        cursor.execute("SET application_name = 'this one'")

    assert not any(s.startswith("this one ") for s in other_sessions())


@pytest.mark.django_db
def test_rows_deleted_in_parts_go_a_few_at_a_time_until_none_is_left(
    django_assert_num_queries,
):
    kept = create_monitor(None, name="kept", interval_s=60)
    for n in range(5):
        create_monitor(None, name=f"old {n}", interval_s=30)

    with django_assert_num_queries(3) as deletes:
        assert delete_in_parts(Monitor.objects.filter(interval_s=30), size=2) == 5

    assert all("LIMIT 2" in query["sql"] for query in deletes.captured_queries)
    assert list(Monitor.objects.all()) == [kept]


def test_a_row_made_young_again_while_its_deletion_waits_is_kept(committed):
    now = timezone.now()
    old = [
        create_monitor(None, name=f"old {n}", next_check_at=now - timedelta(days=2))
        for n in range(3)
    ]
    renewed = Monitor.objects.filter(pk=old[0].pk)
    deleted: list[int] = []

    def delete() -> None:
        try:
            with committed:
                a_day_old = Monitor.objects.filter(
                    next_check_at__lt=now - timedelta(days=1)
                )
                deleted.append(delete_in_parts(a_day_old))
        finally:
            connection.close()

    other = threading.Thread(target=delete)
    with transaction.atomic():
        renewed.update(next_check_at=now)
        other.start()
        other.join(timeout=0.5)
        assert other.is_alive(), "waits for the row"
    other.join()

    assert deleted == [2]
    assert list(Monitor.objects.all()) == [old[0]]
