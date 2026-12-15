"""orgs.tenancy.on_commit against real commits, rollbacks and savepoints: no test
transaction around these tests (the `committed` fixture), so Django runs the work
itself, as in production."""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from django.db import transaction

from core import logs
from core.logs import ContextFilter
from monitors import tasks
from notifications.tasks import send_delivery
from orgs import tenancy
from orgs.tenancy import PUBLIC_SCHEMA, current_schema, in_schema
from tests.conftest import organization, schema_of


class Boom(Exception):
    pass


def recorder() -> tuple[list[tuple[str, str]], Callable[[str], Callable[[], None]]]:
    """A list of (label, schema the work ran in), and work that appends to it."""
    ran: list[tuple[str, str]] = []

    def work(label: str) -> Callable[[], None]:
        return lambda: ran.append((label, current_schema()))

    return ran, work


def boom() -> None:
    raise Boom


SOMEONE_ELSE = logs.ServedOrganization(
    public_id="not-an-organization", slug="x", schema_name="nowhere"
)


@contextmanager
def logged_as_someone_else() -> Iterator[None]:
    """An organization the helper never sets, so going back to it is seen."""
    token = logs.organization.set(SOMEONE_ELSE)
    try:
        yield
    finally:
        logs.organization.reset(token)


@pytest.mark.parametrize("at_commit", ["globex", PUBLIC_SCHEMA])
def test_work_registered_in_acme_runs_in_acme_whatever_the_schema_at_commit(
    committed, at_commit
):
    schema_at_commit = (
        PUBLIC_SCHEMA if at_commit == PUBLIC_SCHEMA else schema_of("globex")
    )
    ran, work = recorder()

    with in_schema(schema_at_commit):
        with transaction.atomic():
            with in_schema(schema_of("acme")):
                tenancy.on_commit(work("acme's"))
            assert ran == []
        # The commit happened here, with the connection in schema_at_commit.
        assert ran == [("acme's", schema_of("acme"))]
        assert current_schema() == schema_at_commit, "and the connection comes back"


def test_two_organizations_in_one_transaction_each_run_in_their_own(committed):
    ran, work = recorder()
    globex = organization("globex")

    with transaction.atomic():
        tenancy.on_commit(work("acme's"))
        with globex:
            tenancy.on_commit(work("globex's"))
        tenancy.on_commit(work("acme's again"))

    assert ran == [
        ("acme's", schema_of("acme")),
        ("globex's", schema_of("globex")),
        ("acme's again", schema_of("acme")),
    ]
    assert current_schema() == schema_of("acme")


def test_a_rolled_back_transaction_runs_nothing_and_queues_nothing(
    committed, published
):
    ran, work = recorder()
    delivery: Any = send_delivery  # typed as a plain Celery task

    with pytest.raises(Boom), transaction.atomic():
        tenancy.on_commit(work("rolled back"))
        delivery.delay_on_commit(7)
        raise Boom
    with transaction.atomic():
        pass  # a later commit does not pick them up either

    assert ran == []
    assert published == []


def test_a_task_queued_on_commit_in_globex_and_committed_from_acme_names_globex(
    committed, published
):
    delivery: Any = send_delivery
    run_check: Any = tasks.run_check
    globex = organization("globex")

    with transaction.atomic():
        with globex:
            delivery.delay_on_commit(7)
            run_check.apply_async_on_commit(args=(5,))
        assert published == []

    assert [(m.task, m.args, m.schema) for m in published] == [
        (send_delivery.name, (7,), schema_of("globex")),
        (tasks.run_check.name, (5,), schema_of("globex")),
    ]


def test_work_waits_for_the_outermost_commit_and_a_rolled_back_savepoint_drops_its_own(
    committed,
):
    ran, work = recorder()

    with transaction.atomic():
        with transaction.atomic():  # a savepoint
            tenancy.on_commit(work("kept"))
        assert ran == [], "releasing a savepoint is not the commit"
        with pytest.raises(Boom), transaction.atomic():
            tenancy.on_commit(work("in the rolled-back savepoint"))
            raise Boom
        assert ran == []

    assert ran == [("kept", schema_of("acme"))]


def test_with_no_transaction_open_the_work_runs_at_once_in_the_current_schema(
    committed,
):
    ran, work = recorder()
    globex = organization("globex")

    tenancy.on_commit(work("in acme"))
    assert ran == [("in acme", schema_of("acme"))]
    with globex:
        tenancy.on_commit(work("in globex"))
        assert ran == [
            ("in acme", schema_of("acme")),
            ("in globex", schema_of("globex")),
        ]
        assert current_schema() == schema_of("globex")


def failures(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.getMessage().startswith("after_commit_failed")
    ]


@pytest.mark.after_commit_may_fail
def test_work_that_raises_at_commit_is_logged_and_the_work_after_it_still_runs(
    committed, caplog
):
    caplog.handler.addFilter(ContextFilter())
    ran, work = recorder()
    globex = organization("globex")

    with transaction.atomic():
        tenancy.on_commit(work("acme's"))
        with globex, tenancy.logged_as(tenancy.identity_of(globex)):
            tenancy.on_commit(boom)
        tenancy.on_commit(work("acme's again"))

    assert ran == [("acme's", schema_of("acme")), ("acme's again", schema_of("acme"))]
    (line,) = failures(caplog)
    assert line.levelno == logging.ERROR
    assert line.getMessage() == f"after_commit_failed: {__name__}.boom Boom"
    assert line.exc_info is not None and line.exc_info[0] is Boom
    assert getattr(line, "organization", None) == "globex"


@pytest.mark.after_commit_may_fail
def test_work_that_raises_at_commit_leaves_the_schema_and_log_organization_as_they_were(
    committed, caplog
):
    with in_schema(schema_of("globex")), logged_as_someone_else():
        with transaction.atomic():
            with in_schema(schema_of("acme")):
                tenancy.on_commit(boom)
        assert current_schema() == schema_of("globex")
        assert logs.organization.get() == SOMEONE_ELSE
    assert len(failures(caplog)) == 1


@pytest.mark.after_commit_may_fail
def test_work_that_raises_with_no_transaction_is_logged_not_raised(committed, caplog):
    """It runs at once, where it was registered."""
    with logged_as_someone_else():
        tenancy.on_commit(boom)
        assert logs.organization.get() == SOMEONE_ELSE
    assert len(failures(caplog)) == 1
