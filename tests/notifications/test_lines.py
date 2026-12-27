"""The run that wakes the lines (notifications/lines.py): which organizations it visits,
for how long, and what a run that is killed, lost or doubled costs. Who is woken in one
organization: test_hourly_limit.py."""

import pytest

from notifications import deliveries, lines, marks, tasks
from notifications.models import Delivery
from orgs.models import Organization
from orgs.tenancy import current_schema
from tests.conftest import as_the_worker
from tests.notifications.conftest import START, notify, webhook

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


@pytest.fixture
def visited(acme, globex, clock, monkeypatch) -> list[str]:
    """The schemas visited, in order."""
    seen: list[str] = []
    real = lines.wake

    def wake() -> int:
        seen.append(current_schema())
        return real()

    monkeypatch.setattr(lines, "wake", wake)
    return seen


def one_joins(org: Organization) -> Delivery:
    with org:
        delivery = notify([webhook("general", "general.example")]).deliveries.get()
        deliveries._join_the_line(delivery, START)
    assert isinstance(delivery, Delivery)
    return delivery


def test_an_organization_without_a_line_is_looked_at_once(acme, globex, visited):
    lines.wake_all()
    lines.wake_all()

    assert visited == [acme.schema_name, globex.schema_name]


def test_one_that_joins_is_woken_by_the_next_run(
    acme, globex, visited, published, django_capture_on_commit_callbacks
):
    lines.wake_all()
    visited.clear()
    with django_capture_on_commit_callbacks(execute=True):
        delivery = one_joins(globex)
    published.clear()

    with django_capture_on_commit_callbacks(execute=True):
        assert as_the_worker(tasks.wake_the_lines, "public").retval == 1

    assert visited == [globex.schema_name]
    assert [(m.schema, m.args) for m in published] == [
        (globex.schema_name, (delivery.pk,))
    ]


def test_marks_that_redis_lost_are_made_again(acme, globex, visited, published):
    one_joins(globex)
    marks.store.clear()

    assert lines.wake_all() == 1
    assert visited == [acme.schema_name, globex.schema_name]


def test_one_that_joins_while_the_line_is_read_is_not_missed(
    acme, globex, visited, monkeypatch
):
    real = deliveries.without_room

    def read_before_it_joined(now):
        nobody = real(now).none()
        marks.joined()
        return nobody

    monkeypatch.setattr(deliveries, "without_room", read_before_it_joined)
    lines.wake_all()
    visited.clear()

    lines.wake_all()

    assert visited == [acme.schema_name, globex.schema_name]


def test_one_behind_its_opening_keeps_the_organization_visited(acme, globex, visited):
    """It is in line again when the opening ends, though that message may be lost."""
    ending = one_joins(acme)
    with acme:
        opening = notify([ending.destination], dedup_key="report:opening")
        Delivery.objects.filter(notification=opening).update(
            ordering_key=ending.ordering_key, sequence=ending.sequence - 1
        )
    lines.wake_all()
    visited.clear()

    lines.wake_all()

    assert visited == [acme.schema_name]


def test_a_run_stops_in_time_and_the_next_goes_on(
    acme, globex, visited, monkeypatch, caplog
):
    monkeypatch.setattr(lines, "RUN_FOR_S", 0)
    one_joins(acme)
    one_joins(globex)

    for _ in range(3):
        lines.wake_all()

    assert visited == [acme.schema_name, globex.schema_name, acme.schema_name]
    assert "lines_left: 1 of 2" in [r.getMessage() for r in caplog.records]


def test_a_killed_run_goes_on_with_the_others(acme, globex, monkeypatch):
    class Killed(BaseException):
        pass

    visits: list[str] = []

    def killed_in_acme() -> int:
        visits.append(current_schema())
        if current_schema() == acme.schema_name:
            raise Killed
        return 0

    monkeypatch.setattr(lines, "wake", killed_in_acme)
    for _ in range(2):
        with pytest.raises(Killed):
            lines.wake_all()

    assert visits == [acme.schema_name, globex.schema_name, acme.schema_name]


def test_two_runs_never_overlap(acme, globex, visited):
    with marks.one_run(lines.ALONE_FOR_S) as alone:
        assert alone
        assert lines.wake_all() == 0
    assert visited == []

    lines.wake_all()

    assert visited == [acme.schema_name, globex.schema_name]


def test_beat_wakes_the_lines_every_minute_on_the_schedulers_queue(settings):
    """A killed run has given up its place, and a late message is gone, before the next."""
    from config.celery import app

    entry = settings.CELERY_BEAT_SCHEDULE["wake-the-lines"]

    assert (entry["task"], entry["schedule"]) == (tasks.wake_the_lines.name, 60.0)
    assert entry["options"]["expires"] < 60
    assert (
        tasks.wake_the_lines.time_limit == lines.TIME_LIMIT_S < lines.ALONE_FOR_S < 60
    )
    route = app.amqp.router.route({}, tasks.wake_the_lines.name)
    assert route["queue"].name == "scheduler"
