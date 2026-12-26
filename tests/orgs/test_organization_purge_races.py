"""The purge of an organization racing what else touches it, on two real connections:
a restore, migrate_all, a request or a task in its schema, and sign-ups for its
released slug (ticket 48, docs/adr/0059 Part 4). No test transaction here: the
fixture deletes what it made."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from io import StringIO
from typing import Any

import pytest
from celery import shared_task
from django.core.management import call_command
from django.db import connection, transaction
from psycopg import sql
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services import signup
from core.db import database_clock
from monitors import status_page
from monitors.models import Monitor
from orgs import middleware, purge, services
from orgs.errors import (
    OrganizationGone,
    OrganizationsBusy,
    RestoreRefused,
    SlugTaken,
)
from orgs.models import Membership, OperatorEvent, Organization
from orgs.policy import SecondFactor
from orgs.tenancy import in_public
from tests.conftest import (
    TenantClient,
    create_monitor,
    mark_deleted,
    mark_past_grace,
    mark_purged,
    mark_restored,
)
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us
from tests.teams.test_team_delete_race import while_the_first_holds

PASSWORD = "correct horse battery"
EMAILS = ["doomed-owner@example.com", "first@example.com", "second@example.com"]
NOT_FOUND = {"detail": "Not found."}


def has_schema(name: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace(%s) IS NOT NULL", [name])
        found: bool = cursor.fetchone()[0]
    return found


def clean_up(made: set[int]) -> None:
    """Also after a run cut short: a schema may already be gone."""
    made |= set(
        Organization.objects.filter(slug="initech").values_list("pk", flat=True)
    )
    for org in Organization.objects.filter(pk__in=made):
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE")
                .format(sql.Identifier(org.schema_name))
                .as_string()
            )
            cursor.execute(
                "DELETE FROM public.schema_releases WHERE schema_name = %s",
                [org.schema_name],
            )
    Membership.objects.filter(organization_id__in=made).delete()
    OperatorEvent.objects.filter(organization_id__in=made).delete()
    Organization.objects.filter(pk__in=made)._raw_delete(connection.alias)
    User.objects.filter(email__in=EMAILS).delete()
    middleware.forget_for_tests(keep={"acme", "globex"})


@pytest.fixture
def doomed(committed: Organization) -> Iterator[Organization]:
    """Initech, committed, with an owner and a monitor: deleted, past its
    purge_after."""
    made: set[int] = set()
    clean_up(made)
    try:
        org = services.create_organization("Initech", "initech", by="test")
        made.add(org.pk)
        owner = User.objects.create_user(EMAILS[0], PASSWORD)
        Membership.objects.create(
            organization=org, user=owner, role=Membership.Role.OWNER
        )
        with org:
            create_monitor(None)
        yield mark_past_grace(org)
    finally:
        clean_up(made)


def purged(org: Organization) -> bool:
    found: bool = Organization.objects.filter(
        pk=org.pk, purged_at__isnull=False
    ).exists()
    return found


def in_a_thread[T](work: Callable[[], T]) -> tuple[threading.Thread, list[Any]]:
    """`work` started on a connection of its own; what it returned or raised."""
    answers: list[Any] = []

    def run() -> None:
        try:
            answers.append(work())
        except Exception as exc:
            answers.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, answers


# --- a restore -------------------------------------------------------------------------


def test_a_restore_attempt_holding_the_row_leaves_it_for_the_next_run(doomed, caplog):
    """A stranger's restore locks the row for as long as it takes to find it is not
    theirs: the purge skips it, without failing the run, and counts it as waiting."""
    caplog.set_level(logging.INFO, logger="orgs.purge")

    def lock_as_a_restore_does() -> None:
        Organization.objects.select_for_update().filter(pk=doomed.pk).first()

    summary = while_the_first_holds(
        lock_as_a_restore_does, purge.run, second_waits=False
    )

    assert (summary.purged["organization"], summary.waiting, summary.failed) == (
        0,
        1,
        [],
    )
    assert has_schema(doomed.schema_name)
    assert "waits: its row is locked by another transaction" in caplog.text
    assert purge.run().purged["organization"] == 1
    assert not has_schema(doomed.schema_name)


def restoring(org: Organization) -> Callable[[], str]:
    owner = User.objects.get(email=EMAILS[0])

    def restore() -> str:
        try:
            with in_public():  # as the API calls it
                services.restore_organization(
                    owner, "initech", factor=SecondFactor.PROVEN, recent_password=True
                )
        except OrganizationGone:
            return "not found"
        return "restored"

    return restore


def test_a_restore_while_it_is_purged_finds_nothing_to_restore(doomed):
    answer = while_the_first_holds(
        lambda: purge.purge_organization(doomed.pk),
        restoring(doomed),
        second_waits=False,
    )

    assert answer == "not found"
    assert purged(doomed)
    assert not has_schema(doomed.schema_name)


def test_a_purge_while_it_is_restored_leaves_it_with_its_schema(doomed):
    """The restore locks the row while its grace period runs; by the time the purge
    looks, purge_after has passed, but the row is the restore's."""
    mark_deleted(doomed)
    soon = database_clock() + timedelta(seconds=0.5)
    Organization.objects.filter(pk=doomed.pk).update(purge_after=soon)

    def restore_then_outlive_the_grace() -> None:
        assert restoring(doomed)() == "restored"
        time.sleep(0.6)

    summary = while_the_first_holds(
        restore_then_outlive_the_grace, purge.run, second_waits=False
    )

    assert (summary.purged["organization"], summary.failed) == (0, [])
    doomed.refresh_from_db()
    assert (doomed.deleted_at, doomed.purged_at) == (None, None)
    assert has_schema(doomed.schema_name)


def operator_restoring(org: Organization) -> Callable[[], str]:
    """The operator's restore, of the deletion the row shows now."""
    org.refresh_from_db()
    assert org.deleted_at is not None
    deleted_at = org.deleted_at

    def restore() -> str:
        try:
            services.restore_by_operator(
                org.public_id,
                deleted_at=deleted_at,
                reason="support request 4711",
                operator="Ops Dan",
                ran_by="dan",
            )
        except RestoreRefused as exc:
            return str(exc.outcome)
        except OrganizationsBusy:
            return "busy"
        return "restored"

    return restore


def operator_outcomes(org: Organization) -> list[str]:
    """What the operator log keeps of each confirmed restore."""
    return [
        event.changes.get("outcome", "restored")
        for event in OperatorEvent.objects.filter(
            organization_id=org.pk, action__startswith="organization.restore"
        ).order_by("id")
    ]


def test_an_operators_restore_that_waited_for_the_purge_finds_it_purged(doomed):
    answer = while_the_first_holds(
        lambda: purge.purge_organization(doomed.pk), operator_restoring(doomed)
    )

    assert answer == "purged"
    assert operator_outcomes(doomed) == ["purged"]
    assert not has_schema(doomed.schema_name)


def test_an_operator_who_waits_too_long_for_the_purge_is_told_so(doomed, settings):
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 200

    answer = while_the_first_holds(
        lambda: purge.purge_organization(doomed.pk),
        operator_restoring(doomed),
        second_waits=False,
    )

    assert answer == "busy"
    assert operator_outcomes(doomed) == ["busy"]


def test_a_purge_while_an_operator_restores_it_leaves_it_with_its_schema(doomed):
    mark_deleted(doomed)
    soon = database_clock() + timedelta(seconds=0.5)
    Organization.objects.filter(pk=doomed.pk).update(purge_after=soon)

    def restore_then_outlive_the_grace() -> None:
        assert operator_restoring(doomed)() == "restored"
        time.sleep(0.6)

    summary = while_the_first_holds(
        restore_then_outlive_the_grace, purge.run, second_waits=False
    )

    assert (summary.purged["organization"], summary.failed) == (0, [])
    doomed.refresh_from_db()
    assert (doomed.deleted_at, doomed.purged_at) == (None, None)
    assert has_schema(doomed.schema_name)


def test_an_operators_restore_during_a_migration_of_its_tables_changes_nothing(
    doomed, settings
):
    """Its row is free, its tables are not: the restore began, and all of it goes."""
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 200
    mark_deleted(doomed)

    def alter_a_table() -> None:
        with doomed, connection.cursor() as cursor:
            cursor.execute("LOCK TABLE deliveries IN ACCESS EXCLUSIVE MODE")

    answer = while_the_first_holds(
        alter_a_table, operator_restoring(doomed), second_waits=False
    )

    assert answer == "busy"
    doomed.refresh_from_db()
    assert doomed.deleted_at is not None
    assert operator_outcomes(doomed) == ["busy"]


# --- migrate_all -----------------------------------------------------------------------


def lock_as_migrate_all_does(org: Organization) -> Callable[[], None]:
    def lock() -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                [purge.ORGANIZATION_LOCK, org.pk],
            )

    return lock


def test_an_organization_being_migrated_is_left_for_the_next_run(doomed, caplog):
    caplog.set_level(logging.INFO, logger="orgs.purge")

    summary = while_the_first_holds(
        lock_as_migrate_all_does(doomed), purge.run, second_waits=False
    )

    assert (summary.purged["organization"], summary.waiting, summary.failed) == (
        0,
        1,
        [],
    )
    assert has_schema(doomed.schema_name)
    assert "waits: being migrated" in caplog.text
    assert purge.run().purged["organization"] == 1


def migrating() -> Callable[[], str]:
    out = StringIO()

    def migrate() -> str:
        call_command("migrate_all", "--no-input", verbosity=1, stdout=out)
        return out.getvalue()

    return migrate


def test_migrate_all_waits_for_the_purge_s_lock_on_an_organization(doomed):
    """Held as the purge holds it before it drops anything."""
    mark_restored(doomed)

    said = while_the_first_holds(lock_as_migrate_all_does(doomed), migrating())

    assert f"{doomed.schema_name}: initech ({doomed.public_id})" in said
    assert "not migrated" not in said


def test_migrate_all_waits_for_a_purge_then_skips_what_it_dropped(doomed):
    said = while_the_first_holds(
        lambda: purge.purge_organization(doomed.pk), migrating()
    )

    assert f"{doomed.schema_name}: initech ({doomed.public_id}) not migrated" in said
    assert not has_schema(doomed.schema_name)


def test_migrate_all_names_a_purged_organization_by_its_public_id_once_released(
    doomed,
):
    purge.purge_organization(doomed.pk)
    Organization.objects.filter(pk=doomed.pk).update(
        slug_held_until=database_clock() - timedelta(seconds=1)
    )
    assert purge.release_slugs() == [doomed.public_id]

    thread, answers = in_a_thread(migrating())  # migrate_all leaves us in public
    thread.join(timeout=60)
    (said,) = answers

    assert (
        f"{doomed.schema_name}: {doomed.public_id} (slug released) not migrated" in said
    )
    assert "None" not in said


# --- the dry run -----------------------------------------------------------------------


def test_the_dry_run_counts_nothing_in_a_schema_dropped_while_it_reads(doomed):
    """The purge commits between the dry run's look for the schema and its count."""
    dropped: list[bool] = []

    def purge_before_the_count(execute, sql, params, many, context):
        if "count(*)" in sql and not dropped:
            dropped.append(True)
            purge_meanwhile(doomed)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(purge_before_the_count):
        preview = purge.dry_run()

    assert dropped
    assert not has_schema(doomed.schema_name)
    assert f"organization {doomed.public_id} (initech)" in preview.lines[0]
    assert preview.lines[0].endswith("monitors 0, checks 0")


# --- a request -------------------------------------------------------------------------


def purge_meanwhile(org: Organization) -> None:
    """On a connection of its own, as the job would: its grace period is over by
    then, and the purge commits."""
    thread, answers = in_a_thread(
        lambda: (mark_past_grace(org), purge.purge_organization(org.pk))
    )
    thread.join(timeout=30)
    assert answers and not isinstance(answers[0], Exception), answers


def test_a_request_whose_schema_is_dropped_between_two_statements_gets_404(
    doomed, monkeypatch, caplog
):
    mark_restored(doomed)
    real_build = status_page.build_status_page

    def build_while_purged(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert Monitor.objects.count() == 1  # in its schema, before the drop
        purge_meanwhile(doomed)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(status_page, "build_status_page", build_while_purged)
    caplog.set_level(logging.WARNING)

    response = TenantClient("initech").get("/status")

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert purged(doomed)
    assert (
        f"request_stopped_organization_gone: {doomed.public_id} was deleted or "
        "purged while the request ran"
    ) in caplog.text
    assert "initech" not in middleware._known


def test_a_table_missing_from_a_live_schema_is_still_a_500(committed, monkeypatch):
    def build_from_a_missing_table(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM no_such_table")
        raise AssertionError("the table exists")

    monkeypatch.setattr(status_page, "build_status_page", build_from_a_missing_table)
    client = TenantClient("acme", raise_request_exception=False)

    response = client.get("/status")

    assert response.status_code == 500


def test_a_request_holding_a_lock_in_its_schema_holds_the_drop_back(doomed):
    with doomed:
        (monitor_id,) = Monitor.objects.values_list("pk", flat=True)
    with transaction.atomic(), doomed:
        Monitor.objects.select_for_update().get(pk=monitor_id)
        thread, answers = in_a_thread(lambda: purge.purge_organization(doomed.pk))
        wait_until_someone_waits_for_us()
        assert list(Monitor.objects.values_list("pk", flat=True)) == [monitor_id]
    thread.join(timeout=30)

    assert answers and isinstance(answers[0], purge.Purged), answers
    assert not has_schema(doomed.schema_name)


# --- a task ----------------------------------------------------------------------------


@shared_task
def count_monitors_twice() -> int:
    """Test task: one statement in its schema, the purge commits, then another."""
    assert Monitor.objects.count() == 1
    org = Organization.objects.get(slug="initech")
    purge_meanwhile(org)
    return Monitor.objects.count()


def test_a_task_whose_schema_is_dropped_under_it_stops_without_a_retry(doomed, caplog):
    mark_restored(doomed)
    caplog.set_level(logging.WARNING)

    with doomed:
        result: object = count_monitors_twice()  # what the worker gets back

    assert result is None
    assert purged(doomed)
    assert (
        f"task_stopped_organization_gone: {doomed.public_id} was deleted or purged "
        "while tests.orgs.test_organization_purge_races.count_monitors_twice ran"
    ) in caplog.text


# --- sign-ups for its slug -------------------------------------------------------------


def due_for_release(org: Organization) -> Organization:
    mark_purged(org)
    Organization.objects.filter(pk=org.pk).update(
        slug_held_until=database_clock() - timedelta(seconds=1)
    )
    return org


def signing_up(email: str) -> Callable[[], str]:
    def sign_up() -> str:
        try:
            signup(email, PASSWORD, "New Initech", "initech")
        except SlugTaken:
            return "taken"
        except OrganizationsBusy:
            return "busy"
        return "created"

    return sign_up


def test_a_sign_up_racing_an_uncommitted_release_gets_the_slug_once_it_commits(
    doomed, open_signup
):
    due_for_release(doomed)

    answer = while_the_first_holds(purge.release_slugs, signing_up(EMAILS[1]))

    assert answer == "created"
    new = Organization.objects.get(slug="initech")
    assert new.pk != doomed.pk


def test_a_sign_up_that_waits_too_long_for_the_release_is_told_to_try_again(
    doomed, open_signup, settings
):
    due_for_release(doomed)
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 200

    def release_and_hold() -> None:
        purge.release_slugs()

    answer = while_the_first_holds(
        release_and_hold, signing_up(EMAILS[1]), second_waits=False
    )

    assert answer == "busy"
    assert not Organization.objects.filter(slug="initech").exists()


def test_two_sign_ups_for_a_released_slug_give_it_once(doomed, open_signup):
    due_for_release(doomed)
    purge.release_slugs()
    barrier = threading.Barrier(2)
    answers: list[str] = []

    def run(email: str) -> None:
        barrier.wait()
        try:
            answers.append(signing_up(email)())
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(e,)) for e in EMAILS[1:]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(answers) == ["created", "taken"]
    assert Organization.objects.filter(slug="initech").count() == 1


def test_an_anonymous_client_sees_the_same_404_as_for_an_unknown_slug(doomed):
    purge.run()

    answers = [
        APIClient().get(f"/t/{slug}/status") for slug in ("initech", "no-such-org")
    ]

    assert [(a.status_code, a.json()) for a in answers] == [(404, NOT_FOUND)] * 2
    purged_headers, unknown_headers = (
        {k: v for k, v in a.headers.items() if k != "X-Request-ID"} for a in answers
    )
    assert purged_headers == unknown_headers
    assert "Allow" not in purged_headers
