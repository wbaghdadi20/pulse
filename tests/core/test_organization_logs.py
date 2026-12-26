"""Every line logged for an organization, in a request, a task or one pass of a loop
over organizations, says which: `organization_id`, its public id, and `organization`,
its slug, next to `request_id`. Never its schema or its integer id (docs/adr/0033)."""

import json
import logging

import pytest

from core import logs
from monitors import alerting, services, tasks
from monitors.models import Alert, Incident
from notifications import tasks as delivery_tasks
from notifications.models import Delivery
from orgs import services as orgs
from orgs import tenancy
from orgs.models import Organization
from orgs.tenancy import current_schema
from tests.conftest import as_the_worker, create_destination, create_monitor
from tests.notifications import conftest as deliveries

pytestmark = pytest.mark.django_db

log = logging.getLogger("tests")


def organizations(lines):
    """Each line's message and organization's slug, None where it has none; and
    checks that a line naming an organization names it as it should."""
    found = []
    for line in lines:
        slug = line.get("organization")
        if slug is not None:
            names_it_rightly(line, Organization.objects.get(slug=slug))
        else:
            assert "organization_id" not in line, line
        found.append((line["message"], slug))
    return found


def names_it_rightly(line, org: Organization) -> None:
    assert line["organization_id"] == str(org.public_id), line
    assert "schema_name" not in line, line
    assert org.schema_name not in json.dumps(line), line


# Requests


def test_every_line_of_a_request_to_an_organization_carries_it(api, logged):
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


def test_a_request_by_public_id_carries_the_same_organization(acme, anon, logged):
    assert anon.get(f"/s/{acme.public_id}/status").status_code == 200

    assert organizations(logged()) == [("request finished", "acme")]


def test_a_request_outside_any_organization_has_none(anon, logged):
    anon.get("/health")

    ((message, organization),) = organizations(logged())
    assert (message, organization) == ("request finished", None)


def test_the_organization_is_cleared_with_the_request_id(api):
    api.get("/monitors/")

    assert logs.organization.get() is None
    assert logs.request_id.get() is None


# Tasks


receiver = deliveries.receiver


def delivery_in(org: Organization | None = None) -> Delivery:
    """An "opened" alert's delivery to the organization's webhook, the connection's
    organization by default."""

    def make() -> Delivery:
        create_destination()
        incident = Incident.objects.create(monitor=create_monitor(None))
        alert = alerting.queue_alert(incident, Alert.Kind.OPENED)
        assert alert is not None
        return Delivery.objects.get(notification=alert.notification)

    if org is None:
        return make()
    with org:
        return make()


def sent_line(delivery: Delivery) -> str:
    return f"delivery_attempt: {delivery.pk} attempt 1 sent"


@pytest.mark.starts_in_public
def test_every_line_of_a_task_in_globex_carries_globex(globex, receiver, logged):
    """Read from globex's row when the task starts."""
    delivery = delivery_in(globex)

    as_the_worker(delivery_tasks.send_delivery, globex.schema_name, delivery.pk)
    log.info("after the task")

    lines = organizations(logged())
    assert (sent_line(delivery), "globex") in lines
    assert [message for message, organization in lines if organization is None] == [
        "after the task"
    ], "Celery's own line about the task carries it too"


@pytest.mark.starts_in_public
def test_a_slug_with_a_hyphen_is_in_the_logs_as_it_is(receiver, logged):
    org = orgs.create_organization("Acme EU", "acme-eu", by="test")
    delivery = delivery_in(org)

    as_the_worker(delivery_tasks.send_delivery, org.schema_name, delivery.pk)

    assert (sent_line(delivery), "acme-eu") in organizations(logged())


@pytest.mark.starts_in_public
def test_a_task_for_a_schema_no_organization_has_logs_none(logged):
    as_the_worker(tasks.send_alert, "org_nosuch", 1)

    lines = [line for line in logged() if line["logger"] == "orgs.worker"]
    assert [line.get("organization") for line in lines] == [None]
    assert "org_nosuch" in lines[0]["message"], "the schema is all there is to say"


def test_a_task_run_in_place_gives_its_caller_back_its_organization(
    acme, globex, logged
):
    caller = tenancy.identity_of(acme)  # as in a request to /t/acme/
    token = logs.organization.set(caller)
    try:
        tasks.roll_up_checks.apply(headers={"_schema_name": globex.schema_name})
        after = logs.organization.get()
    finally:
        logs.organization.reset(token)

    assert after == caller


def test_a_task_called_as_a_function_in_an_organization_carries_it(
    acme, receiver, logged
):
    delivery = delivery_in()

    delivery_tasks.send_delivery(delivery.pk)

    assert (sent_line(delivery), "acme") in organizations(logged())


# Loops over organizations


@pytest.mark.starts_in_public
def test_each_pass_of_the_tick_carries_its_organizations_slug(
    acme, globex, published, monkeypatch, logged
):
    with acme:
        create_monitor(name="a")
    real = services.claim_due_monitors

    def claim():
        log.info("claiming")
        if current_schema() == globex.schema_name:
            raise RuntimeError("globex's claim broke")
        return real()

    monkeypatch.setattr(services, "claim_due_monitors", claim)

    as_the_worker(tasks.enqueue_due_checks, "public")

    lines = organizations(logged())
    assert ("claiming", "acme") in lines
    assert ("claiming", "globex") in lines
    assert (f"enqueue_due_checks failed in {globex}", "globex") in lines
    task_lines = [m for m, org in lines if org is None]
    assert task_lines and not any("claiming" in m for m in task_lines)
    assert logs.organization.get() is None


# Work after a commit


def test_work_after_a_commit_logs_as_the_organization_it_was_registered_in(
    acme, globex, logged, django_capture_on_commit_callbacks
):
    with (
        django_capture_on_commit_callbacks() as callbacks,
        globex,
        tenancy.logged_as(tenancy.identity_of(globex)),
    ):
        tenancy.on_commit(lambda: log.info("after the commit"))
    serving_acme = tenancy.identity_of(acme)  # committed while serving acme
    token = logs.organization.set(serving_acme)
    try:
        for callback in callbacks:
            callback()
        after = logs.organization.get()
    finally:
        logs.organization.reset(token)

    assert ("after the commit", "globex") in organizations(logged())
    assert after == serving_acme
