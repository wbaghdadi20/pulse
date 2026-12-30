"""A shortened interval is checked at once; a longer one keeps the monitor's slots."""

from datetime import datetime, timedelta
from typing import Any

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from audit.models import AuditEvent
from monitors import claims, services
from monitors.models import Monitor
from tests.conftest import create_monitor

pytestmark = pytest.mark.django_db


def stored(monitor: Monitor, **fields: Any) -> Monitor:
    Monitor.objects.filter(pk=monitor.pk).update(**fields)
    monitor.refresh_from_db()
    return monitor


def at(value: str) -> datetime:
    parsed = parse_datetime(value)
    assert parsed is not None
    return parsed


def patch_interval(api, monitor: Monitor, interval_s: int) -> dict[str, Any]:
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"interval_s": interval_s}, format="json"
    )
    assert response.status_code == 200, response.json()
    body: dict[str, Any] = response.json()
    return body


def test_a_shorter_interval_is_checked_at_the_next_tick(api, fake_check):
    now = timezone.now()
    shop = stored(
        create_monitor(interval_s=3_600, timeout_s=5),
        last_checked_at=now - timedelta(minutes=30),
        next_check_at=now + timedelta(minutes=30),
    )

    body = patch_interval(api, shop, 60)

    assert body["state"] == "unknown"
    assert at(body["next_check_at"]) <= timezone.now()
    assert [slot.monitor_id for slot in claims.claim_due().slots] == [shop.pk]
    fake_check(ok=True)
    services.check_monitor(Monitor.objects.get(pk=shop.pk))
    assert api.get(f"/monitors/{shop.pk}/").json()["state"] == "up"


def test_a_longer_interval_keeps_the_next_slot(api):
    now = timezone.now()
    shop = stored(
        create_monitor(interval_s=60),
        last_checked_at=now - timedelta(minutes=10),
        next_check_at=now + timedelta(seconds=20),
    )

    body = patch_interval(api, shop, 3_600)

    assert body["state"] == "up"
    assert at(body["next_check_at"]) == shop.next_check_at
    assert at(body["last_checked_at"]) == shop.last_checked_at


def test_the_same_interval_sent_again_leaves_the_next_slot(api):
    now = timezone.now()
    shop = stored(
        create_monitor(interval_s=3_600),
        last_checked_at=now - timedelta(hours=2),
        next_check_at=now + timedelta(hours=1),
    )

    body = patch_interval(api, shop, 3_600)

    assert at(body["next_check_at"]) == shop.next_check_at


def test_a_monitor_never_checked_and_already_due_stays_due(api):
    shop = stored(
        create_monitor(interval_s=3_600),
        next_check_at=timezone.now() - timedelta(minutes=5),
    )

    body = patch_interval(api, shop, 60)

    assert at(body["next_check_at"]) == shop.next_check_at


def test_a_monitor_never_checked_and_due_later_is_due_now(api):
    before = timezone.now()
    shop = stored(
        create_monitor(interval_s=3_600), next_check_at=before + timedelta(hours=1)
    )

    body = patch_interval(api, shop, 60)

    assert before <= at(body["next_check_at"]) <= timezone.now()


def test_the_audit_entry_keeps_the_interval_not_the_next_slot(api):
    shop = stored(
        create_monitor(interval_s=3_600),
        last_checked_at=timezone.now() - timedelta(minutes=30),
    )

    patch_interval(api, shop, 60)

    entry = AuditEvent.objects.order_by("-id")[0]
    assert entry.changes == {"interval_s": {"before": 3_600, "after": 60}}
