"""The monitor API shows the same state as the public status page."""

from collections.abc import Collection
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from monitors.models import Incident, Monitor
from tests.conftest import MONITOR_PAYLOAD, create_monitor

pytestmark = pytest.mark.django_db

AVAILABILITY = Incident.Kind.AVAILABILITY
LATENCY = Incident.Kind.LATENCY
FRESH = timedelta(seconds=10)
OLD = timedelta(minutes=4)

# (last result this long ago, or never; open incident kinds; in a window) -> shown
CASES = {
    "checked": ((FRESH, set(), False), ("up", False)),
    "not checked recently": ((OLD, set(), False), ("unknown", False)),
    "never checked": ((None, set(), False), ("unknown", False)),
    "in a window, not checked": (
        (timedelta(hours=1), set(), True),
        ("maintenance", False),
    ),
    "down, checked": ((FRESH, {AVAILABILITY}, False), ("down", False)),
    "down, not checked": ((OLD, {AVAILABILITY}, False), ("down", True)),
    "degraded, checked": ((FRESH, {LATENCY}, False), ("degraded", False)),
    "degraded, not checked": ((OLD, {LATENCY}, False), ("degraded", True)),
    "both kinds, not checked": ((OLD, {AVAILABILITY, LATENCY}, False), ("down", True)),
}


def make(
    name: str, ago: timedelta | None, kinds: Collection[str], in_a_window: bool
) -> Monitor:
    now = timezone.now()
    monitor = create_monitor(
        name=name,
        is_public=True,
        last_checked_at=None if ago is None else now - ago,
        maintenance_until=now + timedelta(hours=1) if in_a_window else None,
    )
    for kind in kinds:
        Incident.objects.create(monitor=monitor, kind=kind)
    return monitor


def shown(entry: dict[str, Any]) -> tuple[str, bool]:
    return entry["state"], entry["stale"]


@pytest.mark.parametrize("case", CASES)
def test_the_api_and_the_status_page_show_the_same_state(api, case):
    given, expected = CASES[case]
    monitor = make("shop", *given)

    (on_the_page,) = api.get("/status").json()["monitors"]
    (in_the_list,) = api.get("/monitors/").json()["results"]
    alone = api.get(f"/monitors/{monitor.pk}/").json()

    assert shown(on_the_page) == shown(in_the_list) == shown(alone) == expected


def test_a_monitor_just_created_is_unknown(api):
    body = api.post("/monitors/", MONITOR_PAYLOAD, format="json").json()

    assert shown(body) == ("unknown", False)


def test_a_patch_answers_with_the_state(api, monitor):
    Incident.objects.create(monitor=monitor)

    body = api.patch(f"/monitors/{monitor.pk}/", {"timeout_s": 9}, format="json")

    assert shown(body.json()) == ("down", True)


def count_queries_listing(api, django_assert_max_num_queries) -> int:
    with django_assert_max_num_queries(100) as queries:
        response = api.get("/monitors/?limit=100")
    assert response.status_code == 200
    return len(queries)


def test_the_list_takes_as_many_queries_for_fifty_monitors_as_for_one(
    api, django_assert_max_num_queries
):
    for n in range(50):
        make(f"m{n}", OLD, {AVAILABILITY, LATENCY}, n % 2 == 0)
        if n == 0:
            one = count_queries_listing(api, django_assert_max_num_queries)

    assert count_queries_listing(api, django_assert_max_num_queries) == one == 4
