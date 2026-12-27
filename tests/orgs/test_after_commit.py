"""Work after a commit runs in the schema it was registered in (docs/adr/0026), and
orgs.tenancy.on_commit is the only way to register it: ruff bans the other."""

import functools
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import redis
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.utils import timezone

from monitors import alerting, status_page, tasks
from monitors.models import Incident, Monitor
from notifications.models import Delivery
from notifications.tasks import send_delivery
from orgs import tenancy
from orgs.tenancy import current_schema
from tests import after_commit_guard
from tests.conftest import create_destination, create_monitor, schema_of

pytestmark = pytest.mark.django_db

ROOT = Path(__file__).resolve().parent.parent.parent


def test_the_work_runs_once_the_transaction_commits_and_not_before(
    django_capture_on_commit_callbacks,
):
    ran: list[str] = []

    with django_capture_on_commit_callbacks() as callbacks:
        tenancy.on_commit(lambda: ran.append(current_schema()))
        assert ran == []

    for callback in callbacks:
        callback()

    assert ran == [schema_of("acme")]


def test_the_work_runs_in_the_schema_it_was_registered_in(
    globex, django_capture_on_commit_callbacks
):
    """At commit the connection may be elsewhere: here, back in acme."""
    ran: list[str] = []
    with django_capture_on_commit_callbacks() as callbacks, globex:
        tenancy.on_commit(lambda: ran.append(current_schema()))
    assert current_schema() == schema_of("acme")

    for callback in callbacks:
        callback()

    assert ran == [schema_of("globex")]
    assert current_schema() == schema_of("acme"), "and the connection comes back"


def test_an_alert_queued_in_globex_is_sent_in_globex(
    globex, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks() as callbacks, globex:
        create_destination()
        incident = Incident.objects.create(monitor=create_monitor(None))
        alert = alerting.queue_alert(incident, "opened")
        assert alert is not None
        (delivery_id,) = Delivery.objects.values_list("pk", flat=True)
    assert current_schema() == schema_of("acme")

    for callback in callbacks:
        callback()

    assert [(m.task, m.args, m.schema) for m in published] == [
        (send_delivery.name, (delivery_id,), globex.schema_name)
    ]


def test_celerys_own_after_commit_methods_queue_from_the_schema_they_were_called_in(
    globex, published, django_capture_on_commit_callbacks
):
    """Celery's Django task class has them, and they call Django's on_commit."""
    delivery: Any = send_delivery  # typed as a plain Celery task
    run_check: Any = tasks.run_check
    with django_capture_on_commit_callbacks() as callbacks, globex:
        delivery.delay_on_commit(7)
        run_check.apply_async_on_commit(args=(5,))
    assert published == []

    for callback in callbacks:
        callback()

    assert [(m.task, m.args, m.schema) for m in published] == [
        (send_delivery.name, (7,), globex.schema_name),
        (tasks.run_check.name, (5,), globex.schema_name),
    ]


def test_a_change_in_globex_drops_globexs_page_and_not_acmes(
    globex, django_capture_on_commit_callbacks
):
    cache.set(status_page.cache_key(), "acme's page")
    with globex:
        cache.set(status_page.cache_key(), "globex's page")
    with django_capture_on_commit_callbacks() as callbacks, globex:
        status_page.invalidate()

    for callback in callbacks:
        callback()

    assert cache.get(status_page.cache_key()) == "acme's page"
    with globex:
        assert cache.get(status_page.cache_key()) is None


# A failure after the commit


class Boom(Exception):
    pass


def boom() -> None:
    raise Boom


def failures(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("after_commit_failed")
    ]


@pytest.mark.after_commit_may_fail
def test_work_that_raises_is_logged_and_the_work_registered_after_it_runs(
    caplog, django_capture_on_commit_callbacks
):
    ran: list[str] = []

    with django_capture_on_commit_callbacks(execute=True):
        tenancy.on_commit(boom)
        tenancy.on_commit(lambda: ran.append(current_schema()))

    assert ran == [schema_of("acme")]
    assert failures(caplog) == [f"after_commit_failed: {__name__}.boom Boom"]


@pytest.mark.after_commit_may_fail
def test_a_callable_without_a_name_is_logged_by_pulse_and_seen_by_the_guard(
    caplog, django_capture_on_commit_callbacks
):
    """Its type's name, not its repr: a partial's shows its arguments."""
    with (
        after_commit_guard.failures_logged() as seen,
        django_capture_on_commit_callbacks(execute=True),
    ):
        tenancy.on_commit(functools.partial(boom))

    assert seen == failures(caplog) == ["after_commit_failed: functools.partial Boom"]


def test_the_guard_watches_the_logger_and_prefix_of_the_real_line():
    assert after_commit_guard.LOGGER == tenancy.log.name
    assert after_commit_guard.PREFIX == tenancy.AFTER_COMMIT_FAILED


@pytest.mark.after_commit_may_fail
def test_a_task_queued_on_commit_that_fails_is_named_by_the_task(
    caplog, monkeypatch, django_capture_on_commit_callbacks
):
    delivery: Any = send_delivery

    def broker_down(*args, **kwargs):
        raise Boom

    monkeypatch.setattr(send_delivery, "apply_async", broker_down)
    with django_capture_on_commit_callbacks(execute=True):
        delivery.delay_on_commit(7)
        delivery.apply_async_on_commit(args=(7,))

    assert failures(caplog) == [
        f"after_commit_failed: {send_delivery.name}.delay Boom",
        f"after_commit_failed: {send_delivery.name}.apply_async Boom",
    ]


@pytest.mark.after_commit_may_fail
def test_an_incident_opened_answers_and_alerts_while_the_status_page_cache_is_down(
    api,
    monitor,
    published,
    caplog,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    Monitor.objects.filter(pk=monitor.pk).update(
        is_public=True, public_since=timezone.now()
    )
    create_destination()

    def cache_down(self, keys, version=None):
        raise redis.exceptions.ConnectionError("Error 111 connecting to redis:6379")

    monkeypatch.setattr(LocMemCache, "delete_many", cache_down)

    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(f"/monitors/{monitor.pk}/incidents/", {}, format="json")

    assert response.status_code == 201
    assert Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).exists()
    (delivery_id,) = Delivery.objects.values_list("pk", flat=True)
    assert [(m.task, m.args) for m in published] == [
        (send_delivery.name, (delivery_id,))
    ]
    (line,) = failures(caplog)
    assert line.endswith(" ConnectionError")
    assert line.startswith("after_commit_failed: monitors.status_page.")


# The ban


def ruff(source: str, path: str) -> str:
    """ruff's findings for `source` as if it were the file at `path`, with the
    project's configuration."""
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--stdin-filename"]
        + [path, "-"],
        input=source,
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    return result.stdout + result.stderr


@pytest.mark.parametrize(
    "source",
    [
        "from django.db import transaction\n\ntransaction.on_commit(print)\n",
        "from django.db.transaction import on_commit\n\non_commit(print)\n",
        "import django.db.transaction\n\ndjango.db.transaction.on_commit(print)\n",
        "from django.db import connection\n\nconnection.on_commit(print)\n",
        "from django.db.transaction import on_commit as later\n\nlater(print)\n",
    ],
    ids=["attribute", "imported-name", "module-path", "connection", "aliased"],
)
def test_ruff_fails_on_a_module_that_calls_transaction_on_commit(source):
    assert "TID251" in ruff(source, "monitors/anywhere.py")


def test_ruff_lets_a_module_call_a_tasks_delay_on_commit():
    source = (
        "from notifications.tasks import send_delivery\n\n"
        "send_delivery.delay_on_commit(7)\n"
        "send_delivery.apply_async_on_commit(args=(7,))\n"
    )

    assert "All checks passed!" in ruff(source, "monitors/anywhere.py")


def test_the_helper_itself_may_call_it():
    source = (ROOT / "orgs" / "tenancy.py").read_text()

    assert "transaction.on_commit" in source
    assert "All checks passed!" in ruff(source, "orgs/tenancy.py")
