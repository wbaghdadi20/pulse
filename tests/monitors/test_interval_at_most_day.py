"""A monitor's interval_s is at most 86,400 s, a day, from the API and from any writer."""

from datetime import timedelta
from typing import Any

import pytest
from django.core.management import call_command
from django.db import IntegrityError, connection, migrations, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.urls import reverse
from django.utils import timezone

from core.db import violated_constraint
from monitors.models import Monitor
from orgs import services, template
from orgs.models import Organization
from tests.conftest import MONITOR_PAYLOAD

CONSTRAINT = "ck_monitor_interval_at_most_day"
TOO_LONG = {"interval_s": ["Ensure this value is less than or equal to 86400."]}
BEFORE = "0014_monitor_assignee"
MIGRATION = "0015_monitor_interval_at_most_day"


def stored_interval(monitor: Monitor) -> int:
    return Monitor.objects.values_list("interval_s", flat=True).get(pk=monitor.pk)


# --- the API -------------------------------------------------------------------


@pytest.mark.django_db
def test_create_accepts_a_day(api):
    payload = {**MONITOR_PAYLOAD, "interval_s": 86_400}

    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 201
    assert Monitor.objects.get().interval_s == 86_400


@pytest.mark.django_db
def test_create_refuses_more_than_a_day(api):
    payload = {**MONITOR_PAYLOAD, "interval_s": 86_401}

    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 400
    assert response.json() == TOO_LONG
    assert not Monitor.objects.exists()


@pytest.mark.django_db
def test_a_patch_to_more_than_a_day_changes_nothing(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"interval_s": 86_401, "name": "renamed"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == TOO_LONG
    assert Monitor.objects.values_list("name", "interval_s").get() == (
        monitor.name,
        monitor.interval_s,
    )


@pytest.mark.django_db
def test_a_patch_to_a_day_is_stored(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"interval_s": 86_400},
        format="json",
    )

    assert response.status_code == 200
    assert stored_interval(monitor) == 86_400


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("timeout_s", "errors"),
    [
        (
            99,
            {
                **TOO_LONG,
                "timeout_s": ["Ensure this value is less than or equal to 30."],
            },
        ),
        (5, TOO_LONG),
    ],
)
def test_field_errors_come_together(api, timeout_s, errors):
    payload = {**MONITOR_PAYLOAD, "interval_s": 100_000, "timeout_s": timeout_s}

    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 400
    assert response.json() == errors


# --- writers that skip the serializer ------------------------------------------


@pytest.mark.django_db
def test_postgres_refuses_more_than_a_day_from_any_writer(monitor):
    with pytest.raises(IntegrityError) as caught, transaction.atomic():
        Monitor.objects.filter(pk=monitor.pk).update(interval_s=86_401)

    assert violated_constraint(caught.value) == CONSTRAINT
    assert stored_interval(monitor) == monitor.interval_s


def constraints_named(schema: str, name: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_constraint con"
            " JOIN pg_namespace ns ON ns.oid = con.connamespace"
            " WHERE ns.nspname = %s AND con.conname = %s",
            [schema, name],
        )
        (count,) = cursor.fetchone()
    return int(count)


@pytest.mark.django_db
def test_an_organization_created_later_has_the_constraint_by_its_name():
    org = services.create_organization("Later", "later", by="test")

    assert constraints_named(template.TEMPLATE_SCHEMA, CONSTRAINT) == 1
    assert constraints_named(org.schema_name, CONSTRAINT) == 1


# --- the monitors that were there before ---------------------------------------


def test_the_migration_locks_the_table_then_repairs_then_adds_the_constraint():
    """The lock's effect needs two connections at the right moment; its place does not."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    operations = loader.get_migration("monitors", MIGRATION).operations

    lock, repair, *_, constraint = operations
    assert isinstance(lock, migrations.RunSQL)
    assert lock.sql == "LOCK TABLE monitors IN ACCESS EXCLUSIVE MODE"
    assert isinstance(repair, migrations.RunPython)
    assert isinstance(constraint, migrations.AddConstraint)
    assert constraint.constraint.name == CONSTRAINT


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", "monitors", BEFORE, schema_name=schema, verbosity=0)


def monitor_before(**fields) -> Any:
    """A monitor saved with the model as it was at BEFORE, in a schema migrated back
    to it: no team, its contact still called assignee."""
    state = MigrationExecutor(connection).loader.project_state(("monitors", BEFORE))
    old_model = state.apps.get_model("monitors", "Monitor")
    payload = {k: v for k, v in MONITOR_PAYLOAD.items() if k != "team_id"}
    return old_model.objects.create(**{**payload, **fields})


@pytest.mark.django_db
@pytest.mark.starts_in_public
def test_the_migration_lowers_longer_intervals_in_every_organization(
    acme, globex, capsys
):
    orgs = [acme, globex]
    for org in orgs:
        migrate_back(org.schema_name)
    assert all(constraints_named(org.schema_name, CONSTRAINT) == 0 for org in orgs)
    now = timezone.now()
    later = now + timedelta(days=30)
    # (interval_s, next_check_at): the first is in range, the second due before
    # a day has passed, the third not for weeks.
    rows = [(86_400, later), (86_401, now), (600_000, later)]
    monitors: dict[Organization, list[Any]] = {}
    for org in orgs:
        with org:
            monitors[org] = [
                monitor_before(
                    name=f"every {interval_s} s",
                    timeout_s=30,
                    interval_s=interval_s,
                    next_check_at=next_check_at,
                )
                for interval_s, next_check_at in rows
            ]
    capsys.readouterr()

    started = timezone.now()
    call_command("migrate_all", "--no-input", verbosity=0)
    finished = timezone.now()

    out = capsys.readouterr().out
    line = "{}: monitor {}: interval_s {} -> 86400, above the maximum of 86400"
    expected = ""
    for org in orgs:
        in_range, due_soon, far = monitors[org]
        with org:
            stored = {
                pk: (interval_s, timeout_s, next_check_at)
                for pk, interval_s, timeout_s, next_check_at in Monitor.objects.values_list(
                    "pk", "interval_s", "timeout_s", "next_check_at"
                )
            }
        assert stored[in_range.pk] == (86_400, 30, later), "untouched"
        assert stored[due_soon.pk] == (86_400, 30, now), "already within a day"
        interval_s, timeout_s, next_check_at = stored[far.pk]
        assert (interval_s, timeout_s) == (86_400, 30)
        day = timedelta(seconds=86_400)
        assert started + day <= next_check_at <= finished + day
        # On a line of its own, not after migrate's "Applying ..." text.
        expected += "\n" + "".join(
            line.format(org.schema_name, m.pk, m.interval_s) + "\n"
            for m in (due_soon, far)
        )
    assert out == expected
    for org in orgs:
        assert constraints_named(org.schema_name, CONSTRAINT) == 1

    for org in orgs:
        migrate_back(org.schema_name)

    for org in orgs:
        assert constraints_named(org.schema_name, CONSTRAINT) == 0
        with org:
            assert set(Monitor.all_objects.values_list("interval_s", flat=True)) == {
                86_400
            }, "the old values are not put back"


@pytest.mark.django_db
@pytest.mark.starts_in_public
def test_a_schema_with_no_longer_interval_prints_nothing(acme, capsys):
    migrate_back(acme.schema_name)
    with acme:
        monitor_before(interval_s=86_400)
    capsys.readouterr()

    call_command("migrate_all", "--no-input", verbosity=0)

    assert capsys.readouterr().out == ""
    with acme:
        assert Monitor.objects.get().interval_s == 86_400
