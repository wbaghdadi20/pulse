"""A page of the largest monitors is no large answer: it never waits for a place
(core/large_answers.py)."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from core.large_answers import LARGE_ANSWER_BYTES
from core.pagination import DefaultPagination
from monitors.models import Check, Monitor
from monitors.serializers import MAX_ASSERTIONS_BYTES, MonitorCreateSerializer
from orgs.models import Membership
from teams.models import Team
from tests.conftest import client_for, membership_of

pytestmark = pytest.mark.django_db

# Three bytes that an answer writes as six, "\\u2028": the most a character can take.
WIDEST = "\u2028"


def test_a_page_of_the_largest_monitors_needs_no_place():
    longest_email = f"{'a' * 64}@{'b' * 63}.{'c' * 63}.{'d' * 57}.com"
    owner = User.objects.create_user(longest_email)
    contact = membership_of(owner, role=Membership.Role.OWNER)
    url_start = "https://example.com/"
    largest = {
        "name": f"a{WIDEST * 98}a",
        "url": url_start + WIDEST * (2047 - len(url_start)) + "a",
        "method": "GET",
        "expected_status": {"classes": ["2xx"], "codes": list(range(400, 420))},
        "timeout_s": 29,
        "interval_s": 86_400,
        "degraded_latency_ms": 28_999,
        "availability_target": "99.999",
        "assertions": {"k": "a" * (MAX_ASSERTIONS_BYTES - len('{"k":""}'))},
        "is_public": True,
        "maintenance_until": timezone.now() + timedelta(days=1),
        "team_id": Team.objects.create(name=f"a{WIDEST * 98}a").pk,
        "contact_id": contact.pk,
    }
    fields = MonitorCreateSerializer().fields
    assert set(largest) == {name for name, f in fields.items() if not f.read_only}
    client = client_for(owner)

    created = client.post(reverse("monitor-list"), largest, format="json")
    assert created.status_code == 201, created.json()
    monitor = Monitor.objects.get()
    Check.objects.create(
        monitor=monitor,
        outcome="down",
        status_code=500,
        latency_ms=30_000,
        error_type=Check.ErrorType.CONNECTION_REFUSED,
    )
    page = client.get(reverse("monitor-list"), {"limit": DefaultPagination.max_limit})

    a_page = len(page.content) * DefaultPagination.max_limit
    assert 1_000_000 < a_page <= LARGE_ANSWER_BYTES
