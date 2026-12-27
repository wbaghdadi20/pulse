"""A task runs in the schema its message names, and only if that schema is an
organization's (docs/adr/0026). The messages are run as the worker runs them."""

import logging
from datetime import datetime

import httpx
import pytest

import apikeys.tasks  # noqa: F401  (registers its task with the app)
import orgs.tasks  # noqa: F401
from config.celery import app
from monitors import alerting, tasks
from monitors.models import Alert, Incident, Monitor
from notifications import tasks as delivery_tasks
from notifications.models import Delivery
from orgs.errors import NoSuchOrganization
from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA
from orgs.tenancy import current_schema
from orgs.worker import OrganizationTask
from tests.conftest import (
    as_the_worker,
    create_destination,
    create_monitor,
    mark_deleted,
    mark_restored,
)
from tests.notifications import conftest as deliveries

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


def due_everywhere(*orgs: Organization) -> dict[str, list[datetime]]:
    """When each organization's monitors are next due, by schema."""
    found = {}
    for org in orgs:
        with org:
            found[org.schema_name] = list(
                Monitor.objects.order_by("pk").values_list("next_check_at", flat=True)
            )
    return found


receiver = deliveries.receiver


@pytest.fixture
def receiver_down(receiver: deliveries.Receiver) -> list[httpx.Request]:
    receiver.answer("hooks.example.com", httpx.Response(503))
    return receiver.requests


def alert_in(org: Organization) -> Alert:
    """An "opened" whose notification is not made yet, as an earlier release left it."""
    with org:
        incident = Incident.objects.create(monitor=create_monitor(None, name="m"))
        return Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)


# A retry


def test_a_retried_delivery_is_queued_again_in_its_organization(
    globex, published, receiver_down, django_capture_on_commit_callbacks
):
    with globex:
        create_destination()
        alert = alert_in(globex)
        alerting.notify_alert(alert)
        delivery = Delivery.objects.get()

    with django_capture_on_commit_callbacks(execute=True):
        as_the_worker(delivery_tasks.send_delivery, globex.schema_name, delivery.pk)

    assert len(receiver_down) == 1
    assert [(m.task, m.args, m.schema) for m in published] == [
        (delivery_tasks.send_delivery.name, (delivery.pk,), globex.schema_name)
    ]
    assert current_schema() == "public", "the worker's connection comes back"


# A schema no organization has. org_acme was acme's before schemas were named after
# ids (orgs/migrations/0006): a message queued then names it.
NO_ORGANIZATIONS = ["org_nosuch", "org_acme", TEMPLATE_SCHEMA]


@pytest.mark.parametrize("schema", NO_ORGANIZATIONS)
def test_a_tick_for_a_schema_no_organization_has_fails_and_claims_nothing(
    schema, acme, globex, published, caplog
):
    """Before, the library logged the failed lookup and ran the task in public:
    there, the tick claims every organization's monitors."""
    with acme:
        create_monitor(name="a")
    with globex:
        create_monitor(None, name="g")
    before = due_everywhere(acme, globex)

    result = as_the_worker(tasks.enqueue_due_checks, schema)

    assert isinstance(result.retval.exception, NoSuchOrganization)
    assert published == []
    assert due_everywhere(acme, globex) == before
    (line,) = [r for r in caplog.records if r.name == "orgs.worker"]
    assert line.levelname == "ERROR"
    assert tasks.enqueue_due_checks.name in line.message
    assert schema in line.message


@pytest.mark.parametrize("schema", NO_ORGANIZATIONS)
def test_an_alert_for_a_schema_no_organization_has_fails_and_sends_nothing(
    schema, acme, globex, published, receiver_down
):
    mine, theirs = alert_in(acme), alert_in(globex)

    result = as_the_worker(tasks.send_alert, schema, mine.pk)

    assert isinstance(result.retval.exception, NoSuchOrganization)
    assert receiver_down == [] and published == []
    for org, alert in ((acme, mine), (globex, theirs)):
        with org:
            alert.refresh_from_db()
            assert alert.notification_id is None


def test_a_task_beat_queued_from_public_still_runs(acme, published):
    with acme:
        monitor = create_monitor(name="a")

    result = as_the_worker(tasks.enqueue_due_checks, "public")

    assert result.retval == 1
    assert [(m.args, m.schema) for m in published] == [
        ((monitor.pk,), acme.schema_name)
    ]


def test_a_schema_whose_organization_is_gone_since_the_library_read_it_runs_nothing(
    acme, published, caplog
):
    """tenant-schemas-celery keeps a tenant it looked up for a minute; the task reads
    the organization afresh."""
    as_the_worker(tasks.enqueue_due_checks, acme.schema_name)
    Organization.objects.filter(pk=acme.pk).delete()

    result = as_the_worker(tasks.enqueue_due_checks, acme.schema_name)

    assert isinstance(result.retval.exception, NoSuchOrganization)
    assert [r.levelname for r in caplog.records if r.name == "orgs.worker"] == ["ERROR"]


# A deleted organization (docs/adr/0061): its tasks stop where they start, queued
# before the deletion or after.

OURS = ("monitors.", "apikeys.", "notifications.", "orgs.")


def our_tasks() -> list[str]:
    return sorted(name for name in app.tasks if name.startswith(OURS))


def stopped_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.getMessage().startswith("task_not_run_organization_deleted")
    ]


@pytest.mark.parametrize("name", our_tasks())
def test_no_task_of_a_deleted_organization_does_its_work(
    name, acme, monkeypatch, caplog
):
    task = app.tasks[name]
    ran: list[object] = []
    monkeypatch.setattr(task, "run", lambda *args, **kwargs: ran.append(args))
    mark_deleted(acme)
    caplog.set_level(logging.INFO, logger="orgs.worker")

    result = as_the_worker(task, acme.schema_name, 1, 1)

    assert ran == []
    assert result.retval is None
    (line,) = stopped_lines(caplog)
    assert line.levelname == "INFO"
    assert line.getMessage() == f"task_not_run_organization_deleted: {name}"
    assert (line.__dict__["organization"], line.__dict__["organization_id"]) == (
        "acme",
        str(acme.public_id),
    )


def notified(org: Organization, alert: Alert) -> bool:
    with org:
        alert.refresh_from_db()
    return alert.notification_id is not None


def test_a_deleted_organizations_alert_makes_no_notification(acme, published):
    with acme:
        create_destination()
    alert = alert_in(acme)
    mark_deleted(acme)

    as_the_worker(tasks.send_alert, acme.schema_name, alert.pk)

    assert published == []
    assert not notified(acme, alert)


def test_a_tick_queued_before_the_deletion_claims_nothing(acme, globex, published):
    with acme:
        create_monitor(name="a")
    before = due_everywhere(acme)
    mark_deleted(acme)

    as_the_worker(tasks.enqueue_due_checks, acme.schema_name)

    assert published == []
    assert due_everywhere(acme) == before


def test_beats_tick_skips_a_deleted_organization_and_serves_the_other(
    acme, globex, published
):
    with acme:
        create_monitor(name="a")
    with globex:
        theirs = create_monitor(None, name="g")
    mark_deleted(acme)

    result = as_the_worker(tasks.enqueue_due_checks, "public")

    assert result.retval == 1
    assert [(m.args, m.schema) for m in published] == [
        ((theirs.pk,), globex.schema_name)
    ]


@pytest.mark.parametrize("how", ["directly", "eagerly"])
def test_a_task_run_in_place_stops_too(how, acme, published, caplog):
    alert = alert_in(acme)
    mark_deleted(acme)
    caplog.set_level(logging.INFO, logger="orgs.worker")

    with acme:
        if how == "directly":
            tasks.send_alert(alert.pk)
        else:
            tasks.send_alert.apply(args=(alert.pk,))

    assert not notified(acme, alert)
    assert len(stopped_lines(caplog)) == 1


def test_a_restored_organizations_task_runs_again(acme, published):
    alert = alert_in(acme)
    mark_restored(mark_deleted(acme))

    as_the_worker(tasks.send_alert, acme.schema_name, alert.pk)

    assert notified(acme, alert)


def test_every_task_is_checked():
    """Every task of Pulse's is made from the class that refuses an unknown schema."""
    ours = {name: task for name, task in app.tasks.items() if name.startswith(OURS)}

    assert sorted(ours) == [
        "apikeys.tasks.delete_ended_keys",
        "monitors.tasks.enqueue_due_checks",
        "monitors.tasks.roll_up_checks",
        "monitors.tasks.run_check",
        "monitors.tasks.send_alert",
        "notifications.tasks.ping_destination",
        "notifications.tasks.send_delivery",
        "notifications.tasks.sweep_deliveries",
        "notifications.tasks.wake_the_lines",
        "orgs.tasks.purge_deleted",
        "orgs.tasks.send_invite_mail",
    ]
    assert all(isinstance(task, OrganizationTask) for task in ours.values())
