"""The migrations of alert routes while the previous release serves (docs/adr/0070).
Each step locks one table that release uses, so none can wait for a transaction that
waits for it. The transactions are that release's statements, which its columns
allow: this release's models read columns the schema does not have yet."""

import threading
import time
from collections.abc import Callable, Iterator, Sequence

import pytest
from django.core.management import call_command
from django.db import connection, transaction

from orgs.template import _compose
from tests.conftest import empty_tenant_tables, organization
from tests.monitors.test_route_migration import BEFORE, execute
from tests.orgs.test_migrate_lock_timeout import autocommit  # noqa: F401

# Each step, in order, with the one table it may lock.
STEPS = [
    (("notifications", "0010_destination_needs_route"), "destinations"),
    (("monitors", "0046_alert_routes"), "incidents"),
    (("monitors", "0047_alert_routes_teams"), "teams"),
    (("monitors", "0048_alert_routes_monitors"), "monitors"),
    (("monitors", "0049_alert_routes_destinations"), "destinations"),
    (("monitors", "0050_alert_backups"), "alerts"),
    (("notifications", "0011_notification_fallback"), "notifications"),
    (("notifications", "0012_delivery_fallback"), "deliveries"),
]

TABLES = """
SELECT relname FROM pg_class
WHERE relnamespace = %(schema)s::regnamespace AND relkind = 'r'
  AND relname <> 'django_migrations'
"""
LOCKED = """
SELECT DISTINCT relname FROM pg_locks JOIN pg_class c ON c.oid = relation
WHERE relnamespace = %(schema)s::regnamespace AND relkind = 'r'
  AND pid = pg_backend_pid() AND locktype = 'relation' AND granted
"""

ROWS = """
INSERT INTO {}.teams (id, name, created_at) VALUES (1, 'erp', now());
INSERT INTO {}.monitors (id, name, url, is_public, method, timeout_s, interval_s,
    created_at, next_check_at, team_id, deleted_at, purge_after)
VALUES (1, 'live', 'http://target:8000/', false, 'GET', 5, 60, now(), now(), NULL,
        NULL, NULL),
       (2, 'deleted', 'http://target:8000/', false, 'GET', 5, 60, now(), now(), 1,
        now(), now());
INSERT INTO {}.incidents (id, monitor_id, kind, opened_at, cause)
VALUES (99, 2, 'availability', now(), '');
INSERT INTO {}.destinations (id, scope, name, type, config, status)
VALUES (1, 'organization', 'on-call', 'email', '[]', 'active')
"""
A_TEAM_DELETED = [
    "SELECT id FROM {}.teams WHERE id = 1 FOR UPDATE",
    "SELECT id FROM {}.monitors WHERE team_id = 1 FOR NO KEY UPDATE",
    "UPDATE {}.monitors SET team_id = NULL WHERE team_id = 1",
    "DELETE FROM {}.teams WHERE id = 1",
]
AN_OPENING = [
    "SELECT id FROM {}.monitors WHERE id = 1 FOR NO KEY UPDATE",
    "INSERT INTO {}.incidents (monitor_id, kind, opened_at, cause)"
    " VALUES (1, 'latency', now(), '')",
    "SELECT id FROM {}.destinations WHERE status = 'active' FOR KEY SHARE",
]
AN_ALERT_READ_WITH_ITS_MONITOR = [
    "SELECT id FROM {}.incidents WHERE id = 99",
    "SELECT id FROM {}.monitors WHERE id = 2",
]
A_MONITOR_PURGED = [
    "SELECT id FROM {}.monitors WHERE id = 2 FOR UPDATE",
    "DELETE FROM {}.incidents WHERE monitor_id = 2",
    "DELETE FROM {}.monitors WHERE id = 2",
]
A_DESTINATION_PURGED = [
    "SELECT id FROM {}.destinations WHERE id = 1 FOR UPDATE",
    "DELETE FROM {}.destinations WHERE id = 1",
]
A_NOTIFICATION_MADE = [
    "INSERT INTO {}.notifications (public_id, kind, payload, dedup_key, ordering_key,"
    " sequence, closes, group_key, occurred_at)"
    " VALUES (gen_random_uuid(), 'k', '[]', 'd', 'o', 1, false, '', now())",
    "INSERT INTO {}.deliveries (public_id, notification_id, destination_id,"
    " ordering_key, sequence, next_attempt_at, age_from)"
    " SELECT gen_random_uuid(), id, 1, 'o', 1, now(), now() FROM {}.notifications",
]
AN_ALERT_RECORDED = [
    "INSERT INTO {}.alerts (incident_id, kind, created_at)"
    " VALUES (99, 'opened', now())",
    "INSERT INTO {}.notifications (public_id, kind, payload, dedup_key, ordering_key,"
    " sequence, closes, group_key, occurred_at)"
    " VALUES (gen_random_uuid(), 'k', '[]', 'a', 'o', 1, false, '', now())",
    "UPDATE {}.alerts SET notification_id = (SELECT max(id) FROM {}.notifications)",
]
A_DELIVERY_CLAIMED = [
    "SELECT id FROM {}.destinations WHERE id = 1 FOR SHARE",
    "SELECT id FROM {}.deliveries FOR NO KEY UPDATE",
    "SELECT id FROM {}.notifications",
]
A_DUMP = [
    f"LOCK TABLE {{}}.{table} IN ACCESS SHARE MODE"
    for table in (
        "alerts",
        "deliveries",
        "notifications",
        "destinations",
        "incidents",
        "teams",
        "monitors",
    )
]
PATHS = {
    "a team deleted": A_TEAM_DELETED,
    "an opening": AN_OPENING,
    "an alert read with its monitor": AN_ALERT_READ_WITH_ITS_MONITOR,
    "a monitor purged": A_MONITOR_PURGED,
    "a destination purged": A_DESTINATION_PURGED,
    "a notification made": A_NOTIFICATION_MADE,
    "an alert recorded": AN_ALERT_RECORDED,
    "a delivery claimed": A_DELIVERY_CLAIMED,
    "a dump": A_DUMP,
}


def to(*step: str, schema: str) -> None:
    call_command("migrate_schemas", *step, schema_name=schema, verbosity=0)


@pytest.fixture
def schema(autocommit) -> Iterator[str]:  # noqa: F811
    """Globex as the previous release left it, committed, with rows; emptied and
    brought back afterwards."""
    org = organization("globex")
    name = org.schema_name
    for before in BEFORE:
        to(*before, schema=name)
    try:
        execute(_compose(ROWS, *[name] * 4))
        yield name
    finally:
        for step, _ in STEPS:
            to(*step, schema=name)
        with org:
            empty_tenant_tables()


def test_each_step_locks_one_table_of_the_previous_release(schema):
    served = {name for (name,) in execute(TABLES, {"schema": schema})}

    locked = []
    for step, _ in STEPS:
        with transaction.atomic():
            to(*step, schema=schema)
            names = {name for (name,) in execute(LOCKED, {"schema": schema})}
        locked.append((step, names & served))

    assert locked == [(step, {table}) for step, table in STEPS]


@pytest.mark.parametrize(
    ("statements", "paused_after"),
    [
        pytest.param(statements, done, id=f"{name}, paused after {done}")
        for name, statements in PATHS.items()
        for done in range(1, len(statements))
    ],
)
def test_a_transaction_of_the_previous_release_and_the_steps_both_end(
    schema, statements: Sequence[str], paused_after: int
):
    """The steps start while it holds what its first statements locked, and go as far
    as they can; then it goes on."""
    failed: list[Exception] = []

    def migrate() -> None:
        try:
            for step, _ in STEPS:
                to(*step, schema=schema)
        except Exception as exc:
            failed.append(exc)
        finally:
            connection.close()

    steps = threading.Thread(target=migrate)
    with transaction.atomic():
        for statement in statements[:paused_after]:
            execute(_compose(statement, *[schema] * statement.count("{}")))
        steps.start()
        wait_until(lambda: not steps.is_alive() or someone_waits_for_us())
        for statement in statements[paused_after:]:
            execute(_compose(statement, *[schema] * statement.count("{}")))
    steps.join(timeout=30)

    assert not steps.is_alive(), "the steps never ended"
    assert failed == []


def test_what_an_opening_decided_is_added_beside_rows_and_goes_without_them(schema):
    """The previous release goes on inserting without naming the new columns."""

    def recorded() -> None:
        with transaction.atomic():
            execute(_compose("DELETE FROM {}.alerts", schema))
            for statement in (*A_NOTIFICATION_MADE, *AN_ALERT_RECORDED):
                execute(_compose(statement, *[schema] * statement.count("{}")))

    def rows(columns: str) -> list[tuple[object, ...]]:
        return execute(
            _compose(
                f"SELECT {columns} FROM {{}}.alerts a"
                " JOIN {}.notifications n ON n.id = a.notification_id",
                schema,
                schema,
            )
        )

    recorded()
    decided = "routing_reason, backups, fallback_at, fallback_reason"
    for step, _ in STEPS:
        to(*step, schema=schema)
    assert rows(decided) == [(None, None, None, "")]

    execute(_compose("DELETE FROM {}.deliveries", schema))
    execute(_compose("DELETE FROM {}.alerts", schema))
    execute(_compose("DELETE FROM {}.notifications", schema))
    recorded()
    assert rows(decided) == [(None, None, None, "")]

    to("notifications", "0010_destination_needs_route", schema=schema)
    to("monitors", "0049_alert_routes_destinations", schema=schema)
    assert rows("a.kind, n.kind") == [("opened", "k")]
    assert execute(_compose("SELECT count(*) FROM {}.deliveries", schema)) == [(1,)]


def someone_waits_for_us() -> bool:
    return execute(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted"
        " AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    ) == [(True,)]


def wait_until(happened: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if happened():
            return
        time.sleep(0.01)
    raise AssertionError("neither waited nor ended")
