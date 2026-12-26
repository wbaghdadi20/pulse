"""A monitor's timeout_s is less than its interval_s, and its slow-response threshold
less than its timeout, whichever of them is sent."""

import threading
import time

import pytest
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.urls import reverse

from monitors.models import Monitor
from orgs.models import Membership
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    default_owner,
    delete_with_events,
)

MIGRATION = "0013_monitor_timeout_below_interval"


def refusal(interval_s: int) -> dict[str, list[str]]:
    return {"timeout_s": [f"Must be less than interval_s ({interval_s} s)."]}


def stored_pair(monitor: Monitor) -> tuple[int, int]:
    return Monitor.objects.values_list("timeout_s", "interval_s").get(pk=monitor.pk)


# --- create --------------------------------------------------------------------


@pytest.mark.django_db
def test_create_accepts_a_timeout_below_the_interval(api):
    payload = {**MONITOR_PAYLOAD, "timeout_s": 9, "interval_s": 10}

    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 201
    assert stored_pair(Monitor.objects.get()) == (9, 10)


@pytest.mark.django_db
@pytest.mark.parametrize("timeout_s", [10, 11])
def test_create_refuses_a_timeout_at_or_above_the_interval(api, timeout_s):
    payload = {**MONITOR_PAYLOAD, "timeout_s": timeout_s, "interval_s": 10}

    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 400
    assert response.json() == refusal(10)
    assert not Monitor.objects.exists()


# --- patch ---------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("changes", "interval_s"),
    [
        ({"timeout_s": 25}, 25),  # the stored interval
        ({"interval_s": 20}, 20),  # the one sent
        ({"timeout_s": 10, "interval_s": 10}, 10),
    ],
)
def test_a_patch_that_would_break_the_rule_changes_nothing(api, changes, interval_s):
    monitor = create_monitor(timeout_s=20, interval_s=25)

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {**changes, "name": "renamed"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == refusal(interval_s)
    assert stored_pair(monitor) == (20, 25)
    assert Monitor.objects.get().name == monitor.name


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("changes", "after"),
    [
        ({"timeout_s": 24}, (24, 25)),
        ({"interval_s": 21}, (20, 21)),
        ({"timeout_s": 30, "interval_s": 60}, (30, 60)),
        ({"name": "renamed"}, (20, 25)),
    ],
)
def test_a_patch_that_keeps_the_rule_is_stored(api, changes, after):
    monitor = create_monitor(timeout_s=20, interval_s=25)

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]), changes, format="json"
    )

    assert response.status_code == 200
    assert stored_pair(monitor) == after


@pytest.mark.django_db
def test_a_monitor_deleted_before_the_re_read_is_not_found(api, monkeypatch):
    """Refused, and the monitor is gone by the time its interval is read again."""
    monitor = create_monitor(timeout_s=20, interval_s=25)
    re_read = Monitor.refresh_from_db

    def deleted_first(self, *args, **kwargs):
        Monitor.objects.filter(pk=self.pk).delete()
        re_read(self, *args, **kwargs)

    monkeypatch.setattr(Monitor, "refresh_from_db", deleted_first)

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]), {"timeout_s": 25}, format="json"
    )

    assert response.status_code == 404
    assert response.json() == {"detail": f"Monitor {monitor.pk} not found."}


# --- two patches at once -------------------------------------------------------


def wait_until_someone_waits_for_us() -> None:
    """Until another connection waits for a lock this one holds."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted"
                " AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
            if cursor.fetchone() == (True,):
                return
        time.sleep(0.01)
    raise AssertionError("nothing waited")


@pytest.mark.parametrize(
    ("first", "second", "after"),
    [
        ({"timeout_s": 20}, {"interval_s": 15}, (20, 30)),
        ({"interval_s": 15}, {"timeout_s": 20}, (5, 15)),
    ],
)
def test_the_second_of_two_patches_is_judged_by_what_the_first_stored(
    committed, first, second, after
):
    """Each is fine next to the stored 5 and 30; together they are 20 and 15."""
    user = default_owner()  # and its membership in acme, both removed below
    try:
        monitor = create_monitor()
        one, other = client_for(user), client_for(user)
        url = reverse("monitor-detail", args=[monitor.pk])
        answers = []

        def patch_on_another_connection() -> None:
            try:
                answers.append(other.patch(url, second, format="json"))
            finally:
                connection.close()

        thread = threading.Thread(target=patch_on_another_connection)
        with transaction.atomic():
            assert one.patch(url, first, format="json").status_code == 200
            thread.start()
            wait_until_someone_waits_for_us()  # it has read the monitor: at its UPDATE
        thread.join(timeout=5)

        (answer,) = answers
        assert answer.status_code == 400
        assert answer.json() == refusal(15)
        assert stored_pair(monitor) == after
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"timeout_s": 3}, {"degraded_latency_ms": 4000}),
        ({"degraded_latency_ms": 4000}, {"timeout_s": 3}),
    ],
)
def test_two_patches_cannot_leave_a_threshold_at_or_above_the_timeout(
    committed, first, second
):
    """Each is fine next to the stored timeout of 5 s; together they are 3 s and
    4000 ms."""
    user = default_owner()  # and its membership in acme, both removed below
    try:
        monitor = create_monitor()
        one, other = client_for(user), client_for(user)
        url = reverse("monitor-detail", args=[monitor.pk])
        answers = []

        def patch_on_another_connection() -> None:
            try:
                answers.append(other.patch(url, second, format="json"))
            finally:
                connection.close()

        thread = threading.Thread(target=patch_on_another_connection)
        with transaction.atomic():
            assert one.patch(url, first, format="json").status_code == 200
            thread.start()
            wait_until_someone_waits_for_us()
        thread.join(timeout=5)

        (answer,) = answers
        assert answer.status_code == 400
        assert answer.json() == {
            "degraded_latency_ms": ["Must be below timeout_s × 1000 (3000)."]
        }
    finally:
        Membership.objects.filter(user=user).delete()
        delete_with_events(user)


# --- the monitors that were there before ---------------------------------------


@pytest.mark.django_db
def test_the_migration_raises_the_interval_of_monitors_that_break_the_rule(
    user, capsys
):
    loader = MigrationLoader(connection)
    migration = loader.get_migration("monitors", MIGRATION)
    before = loader.project_state(("monitors", "0012_check_hours"))
    with connection.schema_editor() as editor:
        migration.unapply(before.clone(), editor)
    pairs = [(10, 10), (15, 10), (30, 30), (9, 10), (5, 30)]
    monitors = [
        create_monitor(
            name=f"{timeout_s}/{interval_s}", timeout_s=timeout_s, interval_s=interval_s
        )
        for timeout_s, interval_s in pairs
    ]
    with connection.cursor() as cursor:
        # ALTER TABLE refuses while a foreign key is still to be checked.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    with connection.schema_editor() as editor:
        migration.apply(before.clone(), editor)

    assert [stored_pair(monitor) for monitor in monitors] == [
        (10, 11),
        (15, 16),
        (30, 31),
        (9, 10),
        (5, 30),
    ]
    out = capsys.readouterr().out
    assert out.startswith("\n"), "on a line of its own, not after migrate's text"
    lines = out.removeprefix("\n").splitlines()
    assert all(line.startswith("monitor ") for line in lines)
    line = "monitor {}: interval_s {} -> {}, as timeout_s {} was not below it"
    assert lines == [
        line.format(monitors[0].pk, 10, 11, 10),
        line.format(monitors[1].pk, 10, 16, 15),
        line.format(monitors[2].pk, 30, 31, 30),
    ]
