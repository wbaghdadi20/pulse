"""A task runs in the schema its message names, and only if that schema is an
organization's (docs/adr/0026). The messages are run as the worker runs them."""

import uuid
from datetime import datetime
from typing import Any

import httpx
import pytest
from celery import Task
from celery.app.trace import build_tracer

from config.celery import app
from monitors import clients, tasks
from monitors.models import Alert, Incident, Monitor
from orgs.errors import NoSuchOrganization
from orgs.models import Organization
from orgs.services import TEMPLATE_SCHEMA
from orgs.tenancy import current_schema
from orgs.worker import OrganizationTask
from tests.conftest import create_monitor

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


def as_the_worker(task: Task[Any, Any], schema: str, *args: Any) -> Any:
    """Run one message the way the worker does, not in place: with Redis the
    message's headers arrive merged into the task's request."""
    run = build_tracer(task.name, task, eager=False, app=app)
    task_id = str(uuid.uuid4())
    request = {"id": task_id, "_schema_name": schema, "delivery_info": {}}
    return run(task_id, list(args), {}, request)


def due_everywhere(*orgs: Organization) -> dict[str, list[datetime]]:
    """When each organization's monitors are next due, by schema."""
    found = {}
    for org in orgs:
        with org:
            found[org.schema_name] = list(
                Monitor.objects.order_by("pk").values_list("next_check_at", flat=True)
            )
    return found


@pytest.fixture
def receiver_down(monkeypatch) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(503)

    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(transport=httpx.MockTransport(answer)),
    )
    return sent


def alert_in(org: Organization) -> Alert:
    with org:
        incident = Incident.objects.create(monitor=create_monitor(None, name="m"))
        return Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)


# A retry


def test_a_retried_alert_is_queued_again_in_its_organization(
    globex, published, receiver_down
):
    alert = alert_in(globex)

    as_the_worker(tasks.send_alert, globex.schema_name, alert.pk)

    assert len(receiver_down) == 1
    assert [(m.task, m.args, m.schema) for m in published] == [
        (tasks.send_alert.name, (alert.pk,), globex.schema_name)
    ]
    assert current_schema() == "public", "the worker's connection comes back"


# A schema no organization has


@pytest.mark.parametrize("schema", ["org_nosuch", TEMPLATE_SCHEMA])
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


@pytest.mark.parametrize("schema", ["org_nosuch", TEMPLATE_SCHEMA])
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
            assert (alert.status, alert.attempts) == (Alert.Status.PENDING, 0)


def test_a_task_beat_queued_from_public_still_runs(acme, published):
    with acme:
        monitor = create_monitor(name="a")

    result = as_the_worker(tasks.enqueue_due_checks, "public")

    assert result.retval == 1
    assert [(m.args, m.schema) for m in published] == [((monitor.pk,), "org_acme")]


def test_every_task_is_checked():
    """Every task of Pulse's is made from the class that refuses an unknown schema."""
    ours = [task for name, task in app.tasks.items() if name.startswith("monitors.")]

    assert len(ours) == 4
    assert all(isinstance(task, OrganizationTask) for task in ours)
