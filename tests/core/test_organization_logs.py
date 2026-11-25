"""Every line logged for an organization, in a request, a task or one pass of a loop
over organizations, says which: `organization`, the slug, next to `request_id`."""

import logging

import httpx
import pytest

from core import logs
from monitors import clients, services, tasks
from monitors.models import Alert, Incident
from orgs import services as orgs
from orgs import tenancy
from orgs.tenancy import current_schema
from tests.conftest import as_the_worker, create_monitor

pytestmark = pytest.mark.django_db

log = logging.getLogger("tests")


def organizations(lines):
    """Each line's message and organization, None where it has none."""
    return [(line["message"], line.get("organization")) for line in lines]


# Requests


def test_every_line_of_a_request_to_an_organization_carries_its_slug(api, logged):
    """Django's own 404 line comes after the middleware has answered: it too."""
    response = api.get("/monitors/999999/")
    log.info("after the request")

    assert response.status_code == 404
    lines = logged()
    assert organizations(lines) == [
        ("request finished", "acme"),
        ("Not Found: /t/acme/monitors/999999/", "acme"),
        ("after the request", None),
    ]
    assert all("request_id" in line for line in lines[:2])


def test_a_request_outside_any_organization_has_none(anon, logged):
    anon.get("/health")

    ((message, organization),) = organizations(logged())
    assert (message, organization) == ("request finished", None)


def test_the_organization_is_cleared_with_the_request_id(api):
    api.get("/monitors/")

    assert logs.organization.get() is None
    assert logs.request_id.get() is None


# Tasks


@pytest.fixture
def receiver(monkeypatch) -> None:
    monkeypatch.setattr(
        clients,
        "webhook_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200))
        ),
    )


@pytest.mark.starts_in_public
def test_every_line_of_a_task_in_globex_carries_globex(globex, receiver, logged):
    with globex:
        incident = Incident.objects.create(monitor=create_monitor(None))
        alert = Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)

    as_the_worker(tasks.send_alert, globex.schema_name, alert.pk)
    log.info("after the task")

    lines = organizations(logged())
    assert (f"alert {alert.pk} sent: opened", "globex") in lines
    assert [message for message, organization in lines if organization is None] == [
        "after the task"
    ], "Celery's own line about the task carries it too"


@pytest.mark.starts_in_public
def test_a_slug_with_a_hyphen_is_in_the_logs_as_it_is(receiver, logged):
    org = orgs.create_organization("Acme EU", "acme-eu")
    with org:
        incident = Incident.objects.create(monitor=create_monitor(None))
        alert = Alert.objects.create(incident=incident, kind=Alert.Kind.OPENED)

    as_the_worker(tasks.send_alert, "org_acme_eu", alert.pk)

    assert (f"alert {alert.pk} sent: opened", "acme-eu") in organizations(logged())


@pytest.mark.starts_in_public
def test_a_task_for_a_schema_no_organization_has_logs_none(logged):
    as_the_worker(tasks.send_alert, "org_nosuch", 1)

    lines = [line for line in logged() if line["logger"] == "orgs.worker"]
    assert [line.get("organization") for line in lines] == [None]


def test_a_task_run_in_place_gives_its_caller_back_its_organization(globex, logged):
    token = logs.organization.set("acme")  # as in a request to /t/acme/
    try:
        tasks.roll_up_checks.apply(headers={"_schema_name": globex.schema_name})
        after = logs.organization.get()
    finally:
        logs.organization.reset(token)

    assert after == "acme"


# Loops over organizations


@pytest.mark.starts_in_public
def test_each_pass_of_the_tick_carries_its_organizations_slug(
    acme, globex, published, monkeypatch, logged
):
    with acme:
        create_monitor(name="a")
    real = services.claim_due_monitors

    def claim():
        log.info("claiming in %s", current_schema())
        if current_schema() == globex.schema_name:
            raise RuntimeError("globex's claim broke")
        return real()

    monkeypatch.setattr(services, "claim_due_monitors", claim)

    as_the_worker(tasks.enqueue_due_checks, "public")

    lines = organizations(logged())
    assert ("claiming in org_acme", "acme") in lines
    assert ("claiming in org_globex", "globex") in lines
    assert ("enqueue_due_checks failed in globex", "globex") in lines
    task_lines = [m for m, org in lines if org is None]
    assert task_lines and not any("claiming" in m for m in task_lines)
    assert logs.organization.get() is None


# Work after a commit


def test_work_after_a_commit_logs_as_the_organization_it_was_registered_in(
    globex, logged, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks() as callbacks, globex:
        tenancy.on_commit(lambda: log.info("after the commit"))
    token = logs.organization.set("acme")  # committed while serving acme
    try:
        for callback in callbacks:
            callback()
        after = logs.organization.get()
    finally:
        logs.organization.reset(token)

    assert ("after the commit", "globex") in organizations(logged())
    assert after == "acme"
