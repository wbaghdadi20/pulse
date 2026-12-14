"""Which release last migrated each schema, and the newest that ever did
(public.schema_releases): written by migrate_all, checked by every clone, listed by
`manage.py schema_releases` (docs/adr/0041)."""

import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader

from orgs import releases, services, template
from orgs.errors import TemplateNotReady
from orgs.management.commands import migrate_all
from orgs.management.commands.migrate_all import MIGRATE_ALL_LOCK
from orgs.preflight import PlannedStop
from orgs.releases import PREVIOUS_RELEASE, RELEASE, Recorded
from orgs.template import TEMPLATE_SCHEMA
from tests.conftest import organization_row
from tests.orgs.test_migrate_all import last_monitors_migration

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


UNKNOWN = Recorded("", "", "", "")


def record(
    schema: str, release: str, newest: str, base: str, state: str = "ready"
) -> None:
    """Gone with the test's transaction."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO public.schema_releases"
            " (schema_name, release, newest_release, base_release, state)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (schema_name) DO UPDATE SET release = EXCLUDED.release,"
            " newest_release = EXCLUDED.newest_release,"
            " base_release = EXCLUDED.base_release, state = EXCLUDED.state",
            [schema, release, newest, base, state],
        )


def run_as(monkeypatch: pytest.MonkeyPatch, release: str, *schemas: str) -> None:
    """What a successful run of that release's migrate_all records."""
    monkeypatch.setattr(releases, "RELEASE", release)
    for schema in schemas:
        releases.started(schema)
        releases.finished(schema)


@contextmanager
def other_connection() -> Iterator[object]:
    other = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        yield other
    finally:
        other.close()


def run_lock_is_free() -> bool:
    with other_connection() as other, other.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [MIGRATE_ALL_LOCK])
        (granted,) = cursor.fetchone()
    return bool(granted)


def forget(schema: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM public.schema_releases WHERE schema_name = %s", [schema]
        )


# --- written by migrate_all --------------------------------------------------------


def test_migrate_all_records_every_schema_ready_at_this_release(acme, globex):
    record(acme.schema_name, PREVIOUS_RELEASE, PREVIOUS_RELEASE, "", state="migrating")

    call_command("migrate_all", "--no-input", verbosity=0)

    assert releases.recorded(acme.schema_name) == Recorded(
        RELEASE, RELEASE, PREVIOUS_RELEASE, "ready"
    )
    for schema in ("public", TEMPLATE_SCHEMA, globex.schema_name):
        recorded = releases.recorded(schema)
        assert recorded is not None
        assert (recorded.release, recorded.state) == (RELEASE, "ready"), schema


def test_a_release_run_again_keeps_the_release_before_it(acme):
    record(acme.schema_name, PREVIOUS_RELEASE, PREVIOUS_RELEASE, "", state="ready")

    call_command("migrate_all", "--no-input", verbosity=0)
    call_command("migrate_all", "--no-input", verbosity=0)

    assert releases.recorded(acme.schema_name) == Recorded(
        RELEASE, RELEASE, PREVIOUS_RELEASE, "ready"
    )


def test_a_rollback_keeps_the_newest_release_and_the_one_it_was_proven_against(
    monkeypatch,
):
    run_as(monkeypatch, "0.2.0", "s")
    run_as(monkeypatch, "0.3.0", "s")
    run_as(monkeypatch, "0.2.0", "s")

    assert releases.recorded("s") == Recorded("0.2.0", "0.3.0", "0.2.0", "ready")


def test_the_release_after_a_rollback_is_proven_against_the_one_that_ran(
    monkeypatch,
):
    """0.3.0 withdrawn: 0.4.0's CI compares it with 0.2.0, the release that runs."""
    run_as(monkeypatch, "0.2.0", "s")
    run_as(monkeypatch, "0.3.0", "s")
    run_as(monkeypatch, "0.2.0", "s")
    run_as(monkeypatch, "0.4.0", "s")

    assert releases.recorded("s") == Recorded("0.4.0", "0.4.0", "0.2.0", "ready")


def test_a_schema_that_fails_stays_migrating_and_is_logged(acme, caplog):
    broken = organization_row("Broken", "broken")  # its schema does not exist

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(CommandError, match="failed"),
    ):
        call_command("migrate_all", "--no-input", verbosity=0)

    recorded = releases.recorded(broken.schema_name)
    assert recorded is not None and recorded.state == "migrating"
    (line,) = [r for r in caplog.records if r.getMessage() == "schema not migrated"]
    assert line.levelname == "ERROR"
    assert (line.__dict__["organization"], line.__dict__["organization_id"]) == (
        "broken",
        str(broken.public_id),
    )
    assert broken.schema_name not in str(line.__dict__.values())


def test_a_shared_schema_that_fails_is_logged_by_its_name(monkeypatch, caplog):
    def fails(*args, **kwargs):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(template, "call_command", fails)

    with caplog.at_level(logging.ERROR), pytest.raises(CommandError):
        call_command("migrate_all", "--no-input", verbosity=0)

    (line,) = [r for r in caplog.records if r.getMessage() == "schema not migrated"]
    assert line.__dict__["schema"] == TEMPLATE_SCHEMA


# --- releases in turn --------------------------------------------------------------


def as_release(monkeypatch: pytest.MonkeyPatch, release: str, previous: str) -> None:
    """Code at `release`, which CI proved against `previous`."""
    monkeypatch.setattr(releases, "RELEASE", release)
    monkeypatch.setattr(releases, "PREVIOUS_RELEASE", previous)


@pytest.mark.parametrize("preflight", [False, True])
def test_a_release_that_skips_one_is_refused_and_names_it(monkeypatch, preflight):
    """The database ran RELEASE; this code was proven against the release after it."""
    as_release(monkeypatch, "8.0.0", "7.0.0")
    before = releases.recorded("public")

    with pytest.raises(CommandError) as refused:
        call_command(
            "migrate_all",
            "--no-input",
            *(["--preflight"] if preflight else []),
            verbosity=0,
        )

    assert str(refused.value) == (
        f"A schema of this database holds release {RELEASE}'s migrations at most, and"
        " 8.0.0 was proven against 7.0.0 only: install 7.0.0 first, or run it again"
        " if it stopped partway (README, Releases, Running one). migrate_all changed"
        " nothing."
    )
    assert releases.recorded("public") == before


def test_a_planned_stop_release_that_skips_one_is_refused_too(monkeypatch):
    monkeypatch.setattr(
        migrate_all, "PLANNED_STOPS", (PlannedStop(("monitors", "9999_x"), "why"),)
    )
    as_release(monkeypatch, "8.0.0", "7.0.0")

    with pytest.raises(CommandError, match="install 7.0.0 first"):
        call_command("migrate_all", "--no-input", "--preflight", verbosity=0)


def test_the_release_after_the_one_that_ran_is_applied(acme, monkeypatch):
    as_release(monkeypatch, "8.0.0", RELEASE)

    call_command("migrate_all", "--no-input", verbosity=0)

    assert releases.recorded(acme.schema_name) == Recorded(
        "8.0.0", "8.0.0", RELEASE, "ready"
    )


def test_a_release_after_a_half_finished_run_is_refused(acme, monkeypatch):
    """RELEASE's run stopped in acme, which still holds 0.1.5 at most."""
    record(acme.schema_name, "0.1.5", "0.1.5", "", state="migrating")
    as_release(monkeypatch, "8.0.0", RELEASE)

    with pytest.raises(CommandError, match=r"holds release 0\.1\.5's .* install"):
        call_command("migrate_all", "--no-input", "--preflight", verbosity=0)

    record(acme.schema_name, RELEASE, RELEASE, "0.1.5")
    call_command("migrate_all", "--no-input", "--preflight", verbosity=0)


def test_a_release_withdrawn_in_between_does_not_count_as_skipped(monkeypatch):
    """7.0.0 ran and was rolled back; 8.0.0 was proven against RELEASE, which runs."""
    record(TEMPLATE_SCHEMA, RELEASE, "7.0.0", RELEASE)
    as_release(monkeypatch, "8.0.0", RELEASE)

    call_command("migrate_all", "--no-input", verbosity=0)


def test_a_rollback_is_not_a_skip_but_two_still_refuse_the_template():
    """9.0.0 ran, proven against 8.0.0; this code is older than both."""
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE public.schema_releases"
            " SET newest_release = '9.0.0', base_release = '8.0.0'"
        )

    call_command("migrate_all", "--no-input", verbosity=0)

    with pytest.raises(TemplateNotReady):
        template.check_template()


def test_a_database_with_no_release_recorded_is_migrated(monkeypatch):
    """A new database, or one from before schema_releases."""
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM public.schema_releases")
    as_release(monkeypatch, "8.0.0", "7.0.0")

    call_command("migrate_all", "--no-input", "--preflight", verbosity=0)


# --- one run at a time -------------------------------------------------------------


def test_a_second_run_stops_before_the_template_while_one_runs(caplog):
    """The first run is migrating the template: the second must not mark it ready."""
    record(TEMPLATE_SCHEMA, RELEASE, RELEASE, "", state="migrating")

    with other_connection() as first, first.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute("SELECT pg_advisory_lock(%s)", [MIGRATE_ALL_LOCK])
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(CommandError, match="Another migrate_all is running"),
        ):
            call_command("migrate_all", "--no-input", verbosity=0)

    assert [r for r in caplog.records if r.getMessage() == "schema not migrated"] == []

    assert releases.recorded(TEMPLATE_SCHEMA) == Recorded(
        RELEASE, RELEASE, "", "migrating"
    )


def test_a_run_holds_its_lock_until_every_schema_is_marked(acme, monkeypatch):
    marked: list[tuple[str, bool]] = []
    real = releases.finished

    def finished(schema: str) -> None:
        marked.append((schema, run_lock_is_free()))
        real(schema)

    monkeypatch.setattr(releases, "finished", finished)

    call_command("migrate_all", "--no-input", verbosity=0)

    # public's orgs.0006 refuses while another connection is open: the lock's
    # comes after it.
    assert marked[0] == ("public", True)
    assert (TEMPLATE_SCHEMA, False) in marked
    assert [schema for schema, free in marked[1:] if free] == []
    assert run_lock_is_free()


def holder_of_the_run_lock() -> int:
    with other_connection() as other, other.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND classid = 0"
            " AND objid = %s AND objsubid = 1 AND granted"
            " AND database = (SELECT oid FROM pg_database"
            " WHERE datname = current_database())",
            [MIGRATE_ALL_LOCK],
        )
        (pid,) = cursor.fetchone()
        cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
    return int(pid)


def test_a_run_whose_lock_is_ended_marks_nothing_ready_after(acme, monkeypatch):
    """Someone ends the run's lock session while it migrates the template: a second
    run could now start, so this one must not mark the template or acme ready."""
    record(acme.schema_name, RELEASE, RELEASE, "", state="migrating")
    real = releases.started
    ended: list[int] = []

    def started(schema: str) -> None:
        if schema == TEMPLATE_SCHEMA and not ended:
            ended.append(holder_of_the_run_lock())
        real(schema)

    monkeypatch.setattr(releases, "started", started)

    with pytest.raises(CommandError, match="lock was lost"):
        call_command("migrate_all", "--no-input", verbosity=0)

    template_row = releases.recorded(TEMPLATE_SCHEMA)
    assert template_row is not None and template_row.state == "migrating"
    assert releases.recorded(acme.schema_name) == Recorded(
        RELEASE, RELEASE, "", "migrating"
    )
    assert run_lock_is_free()


def test_a_lock_lost_after_the_last_mark_blames_no_schema(acme, monkeypatch, caplog):
    """Every schema is ready, but another run may have started since: said as such."""
    last = services.active_tenants()[-1].schema_name
    real = releases.finished

    def finished(schema: str) -> None:
        real(schema)
        if schema == last:
            holder_of_the_run_lock()

    monkeypatch.setattr(releases, "finished", finished)

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(CommandError, match="after every schema was migrated"),
    ):
        call_command("migrate_all", "--no-input", verbosity=0)

    assert [r for r in caplog.records if r.getMessage() == "schema not migrated"] == []
    for schema, _, recorded in releases.every_schema():
        assert recorded is not None and recorded.ready, schema


def test_a_rerun_after_a_schema_failed_partway_completes(acme, globex, monkeypatch):
    """globex from before the contact (0014 to 0016): the run fails in it after 0014
    and 0015; the next run applies what is left, and every schema ends ready."""
    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    call_command(
        "migrate_schemas",
        "monitors",
        "0013_monitor_timeout_below_interval",
        schema_name=globex.schema_name,
        verbosity=0,
    )
    real = MigrationExecutor.apply_migration
    failures: list[str] = []

    def fails_once_in_globex(self, state, migration, *args, **kwargs):
        if (
            not failures
            and getattr(connection, "schema_name", None) == globex.schema_name
            and migration.name == "0016_monitor_team_and_contact"
        ):
            failures.append(migration.name)
            raise RuntimeError("the database went away")
        return real(self, state, migration, *args, **kwargs)

    monkeypatch.setattr(MigrationExecutor, "apply_migration", fails_once_in_globex)

    with pytest.raises(CommandError, match="the database went away"):
        call_command("migrate_all", "--no-input", verbosity=0)

    assert (
        last_monitors_migration(globex.schema_name)
        == "0015_monitor_interval_at_most_day"
    )
    assert (releases.recorded(globex.schema_name) or UNKNOWN).state == "migrating"

    call_command("migrate_all", "--no-input", verbosity=0)

    assert last_monitors_migration(globex.schema_name) == newest[1]
    for schema in ("public", TEMPLATE_SCHEMA, acme.schema_name, globex.schema_name):
        assert releases.recorded(schema) is not None
        assert releases.recorded(schema).ready, schema  # type: ignore[union-attr]
    call_command("schema_releases", stdout=io.StringIO())


# --- checked by every clone --------------------------------------------------------


@pytest.mark.parametrize(
    ("release", "newest", "base"),
    [
        (RELEASE, RELEASE, ""),
        ("99.0.0", "99.0.0", RELEASE),
        (RELEASE, "99.0.0", RELEASE),
    ],
    ids=[
        "this release",
        "the next one, straight after this one",
        "rolled back from the next one",
    ],
)
def test_a_template_at_this_release_or_the_next_is_cloned(release, newest, base):
    record(TEMPLATE_SCHEMA, release, newest, base)

    org = services.create_organization("Initech", "initech", by="test")

    assert releases.recorded(org.schema_name) == Recorded(
        release, newest, base, "ready"
    )


def test_a_template_migrated_twice_past_this_release_is_refused(caplog):
    record(TEMPLATE_SCHEMA, "99.1.0", "99.1.0", "99.0.0")

    with pytest.raises(TemplateNotReady):
        services.create_organization("Initech", "initech", by="test")

    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        f"organization not created: {TEMPLATE_SCHEMA} holds the migrations of 99.1.0, "
        f"proven against 99.0.0 only, not this code's {RELEASE}: run 99.1.0"
    ]


def test_after_two_rollbacks_the_template_is_refused(monkeypatch):
    """0.2.0, 0.3.0, 0.4.0, then back to 0.3.0 and to 0.2.0: the template holds
    0.4.0's migrations, which 0.2.0 was never proven to run on."""
    for release in ("0.2.0", "0.3.0", "0.4.0", "0.3.0"):
        run_as(monkeypatch, release, TEMPLATE_SCHEMA)
    services.create_organization("Initech", "initech", by="test")

    run_as(monkeypatch, "0.2.0", TEMPLATE_SCHEMA)

    assert releases.recorded(TEMPLATE_SCHEMA) == Recorded(
        "0.2.0", "0.4.0", "0.3.0", "ready"
    )
    with pytest.raises(TemplateNotReady):
        services.create_organization("Globex Two", "globex-two", by="test")


def test_a_template_being_migrated_or_left_half_migrated_is_refused(caplog):
    record(TEMPLATE_SCHEMA, RELEASE, RELEASE, "", state="migrating")

    with pytest.raises(TemplateNotReady):
        services.create_organization("Initech", "initech", by="test")

    assert any(
        "last migration did not finish" in r.getMessage()
        for r in caplog.records
        if r.levelname == "ERROR"
    )


def test_a_template_never_recorded_is_refused():
    forget(TEMPLATE_SCHEMA)

    with pytest.raises(TemplateNotReady):
        services.create_organization("Initech", "initech", by="test")


def test_a_failed_template_migration_leaves_it_refused(monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(template, "call_command", fails)

    with pytest.raises(RuntimeError):
        template.migrate_template()

    assert (releases.recorded(TEMPLATE_SCHEMA) or UNKNOWN).state == "migrating"
    with pytest.raises(TemplateNotReady):
        services.create_organization("Initech", "initech", by="test")


# --- listed ------------------------------------------------------------------------


def test_the_listing_names_each_schema_and_passes_when_all_are_current(acme, globex):
    call_command("migrate_all", "--no-input", verbosity=0)
    out = io.StringIO()

    call_command("schema_releases", stdout=out)

    assert out.getvalue().splitlines() == [
        f"public (public): {RELEASE}, ready",
        f"{TEMPLATE_SCHEMA} (template): {RELEASE}, ready",
        f"{acme.schema_name} (acme): {RELEASE}, ready",
        f"{globex.schema_name} (globex): {RELEASE}, ready",
    ]


def test_the_listing_names_a_newer_release_that_migrated_a_schema(acme, globex):
    call_command("migrate_all", "--no-input", verbosity=0)
    record(acme.schema_name, RELEASE, "99.0.0", RELEASE)
    out = io.StringIO()

    call_command("schema_releases", stdout=out)

    assert out.getvalue().splitlines()[2] == (
        f"{acme.schema_name} (acme): {RELEASE}, ready, newest 99.0.0"
    )


def test_the_listing_fails_naming_each_schema_not_current(acme, globex):
    call_command("migrate_all", "--no-input", verbosity=0)
    record(acme.schema_name, "0.0.1", "0.0.1", "", state="migrating")
    record(globex.schema_name, "0.0.1", "0.0.1", "")
    out = io.StringIO()

    with pytest.raises(CommandError, match="2 of them not at"):
        call_command("schema_releases", stdout=out)

    assert out.getvalue().splitlines()[2:] == [
        f"{acme.schema_name} (acme): 0.0.1, migrating: its last migration did not finish",
        f"{globex.schema_name} (globex): 0.0.1, ready: not at {RELEASE}",
    ]
