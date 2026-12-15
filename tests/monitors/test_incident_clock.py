"""An incident's ends and a maintenance window's start are dated on the database's
clock, as a team move is (docs/adr/0055): a worker or API host whose clock is
behind the database's changes none of their order."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from monitors import incident_rules, services, verdict
from monitors.models import Monitor
from tests.monitors.test_api import patch_maintenance

pytestmark = pytest.mark.django_db


@pytest.fixture
def clocks_behind(monkeypatch):
    """Every Python clock the incident rules and the services read, a minute behind."""
    behind = SimpleNamespace(now=lambda: timezone.now() - timedelta(minutes=1))
    monkeypatch.setattr(incident_rules, "timezone", behind)
    monkeypatch.setattr(services, "timezone", behind)


def test_an_incident_never_ends_before_it_opened(monitor, clocks_behind):
    opened = incident_rules.open_incident_for(monitor, kind="availability")

    resolved = incident_rules.resolve_incident(opened)

    assert resolved.resolved_at is not None
    assert resolved.resolved_at >= opened.opened_at


def test_a_window_started_after_an_outage_opened_still_leaves_it_out(
    api, monitor, clocks_behind
):
    """The outage, opened first, keeps counting in uptime through the window."""
    outage = incident_rules.open_incident_for(monitor, kind="availability")

    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=1))

    assert verdict.opened_before_window(outage, Monitor.objects.get(pk=monitor.pk))
