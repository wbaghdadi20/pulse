"""public holds no table of a tenant app (ticket 48, docs/adr/0059). Postgres skips a
schema of search_path that does not exist, so a statement run in a dropped
organization's schema would use public's table of that name; with none there, it
fails instead. The API, the worker and beat refuse to start when one is there."""

import logging

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connection

from core.startup import check_database_at_start
from orgs import checks

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


def create_in_public(statement: str) -> None:
    """Undone with the test's transaction."""
    with connection.cursor() as cursor:
        cursor.execute(statement)


def test_public_holds_no_tenant_table():
    assert checks.tenant_tables_in_public() == []
    assert checks.check_public_tables(databases=["default"]) == []


def test_every_tenant_app_s_table_is_looked_for():
    tables = checks.tenant_tables()

    assert {
        "monitors",
        "checks",
        "teams",
        "api_keys",
        "audit_events",
        "notifications",
        "destinations",
    } <= set(tables)
    assert not {"organizations", "users", "memberships"} & set(tables)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE public.monitors (id integer)",
        "CREATE VIEW public.monitors AS SELECT 1 AS id",
    ],
    ids=["table", "view"],
)
def test_a_tenant_table_in_public_is_an_error_naming_it(statement):
    create_in_public(statement)

    (error,) = checks.check_public_tables(databases=["default"])

    assert error.id == "pulse.E042"
    assert error.msg == (
        "public.monitors has the name of a tenant app's table: a statement in a "
        "dropped organization's schema would use it."
    )


def test_it_stops_the_start_naming_each_table():
    create_in_public("CREATE TABLE public.deliveries (id integer)")
    create_in_public("CREATE TABLE public.teams (id integer)")

    with pytest.raises(ImproperlyConfigured) as raised:
        check_database_at_start()

    message = str(raised.value)
    assert "(pulse.E042) public.deliveries has the name" in message
    assert "(pulse.E042) public.teams has the name" in message


def test_it_runs_only_where_a_database_is_named():
    """`manage.py check` and deploy-check name none: they run without Postgres."""
    create_in_public("CREATE TABLE public.monitors (id integer)")

    assert checks.check_public_tables(databases=None) == []


def test_a_start_with_public_as_it_should_be_says_so(caplog):
    with caplog.at_level(logging.INFO, logger="core.startup"):
        check_database_at_start()

    assert [r.getMessage() for r in caplog.records] == ["database checked at start"]


def test_an_unreachable_database_is_a_warning_and_the_start_goes_on(
    monkeypatch, caplog
):
    """The settings checks need no Postgres, and a database restart must not stop
    the API; the real processes are started without one in test_start_checks."""

    def unreachable() -> list[str]:
        raise OperationalError("connection refused")

    monkeypatch.setattr(checks, "tenant_tables_in_public", unreachable)

    with caplog.at_level(logging.INFO, logger="core.startup"):
        check_database_at_start()

    levels = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert (
        "WARNING",
        "?: (pulse.W005) public was not checked for tenant tables: the database "
        "did not answer.",
    ) in levels
    assert ("INFO", "database checked at start") in levels
