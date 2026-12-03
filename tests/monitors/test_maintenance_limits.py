"""How far ahead maintenance may be set (docs/adr/0035): a team member's window ends
at most 24 hours after it began, renewing included; a lead, an admin or the owner
may go further; nobody more than 92 days from the request. Each route per role:
tests/orgs/test_route_actions.py."""

from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import User
from monitors.models import Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import client_for, create_monitor, create_team, membership_of

pytestmark = pytest.mark.django_db

REFUSED = {"detail": "Your role does not allow this.", "code": "role_not_allowed"}
TOO_FAR = {"maintenance_until": ["Maintenance can end at most 92 days from now."]}


@pytest.fixture
def people(membership):
    """acme's owner is the default account; Dan is a member of ERP, Erin its lead."""
    dan, erin = (
        membership_of(User.objects.create_user(f"{name}@example.com"))
        for name in ("dan", "erin")
    )
    erp = create_team("ERP", {dan: TeamRole.MEMBER, erin: TeamRole.LEAD})
    return dan, erin, create_monitor(name="erp-login", team=erp)


def as_(membership: Membership):
    assert membership.user is not None
    return client_for(membership.user)


def ahead(**delta: float) -> str:
    return (timezone.now() + timedelta(**delta)).isoformat()


def set_end(client, monitor: Monitor, end: str | None):
    return client.patch(
        f"/monitors/{monitor.pk}/", {"maintenance_until": end}, format="json"
    )


def window_started(monitor: Monitor, hours_ago: float, ends_in_hours: float) -> None:
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_started_at=now - timedelta(hours=hours_ago),
        maintenance_until=now + timedelta(hours=ends_in_hours),
    )


def test_a_team_member_sets_a_window_of_up_to_24_hours(people):
    dan, _, monitor = people

    assert set_end(as_(dan), monitor, ahead(hours=23)).status_code == 200
    stored = Monitor.objects.get()
    assert stored.maintenance_started_at is not None


def test_a_team_member_cannot_set_one_beyond_24_hours(people):
    dan, _, monitor = people

    response = set_end(as_(dan), monitor, ahead(hours=30))

    assert (response.status_code, response.json()) == (403, REFUSED)
    assert Monitor.objects.get().maintenance_until is None


def test_a_lead_sets_three_days(people):
    _, erin, monitor = people

    assert set_end(as_(erin), monitor, ahead(days=3)).status_code == 200


@pytest.mark.parametrize("who", ["dan", "erin", "owner"])
def test_nobody_sets_one_more_than_92_days_ahead(people, membership, who):
    dan, erin, monitor = people
    caller = {"dan": dan, "erin": erin, "owner": membership}[who]

    response = set_end(as_(caller), monitor, ahead(days=100))

    assert (response.status_code, response.json()) == (400, TOO_FAR)


def test_a_lead_sets_an_end_up_to_92_days_ahead_and_not_a_minute_more(people):
    _, erin, monitor = people

    assert set_end(as_(erin), monitor, ahead(days=92, minutes=-1)).status_code == 200
    assert set_end(as_(erin), monitor, ahead(days=92, minutes=1)).json() == TOO_FAR


def test_a_new_windows_limit_is_24_hours_from_now(people):
    dan, _, monitor = people

    assert set_end(as_(dan), monitor, ahead(hours=24, minutes=1)).status_code == 403
    assert set_end(as_(dan), monitor, ahead(hours=23, minutes=59)).status_code == 200


def test_an_open_windows_limit_is_exactly_24_hours_after_its_stored_start(people):
    dan, _, monitor = people
    window_started(monitor, hours_ago=2, ends_in_hours=1)
    start = Monitor.objects.get().maintenance_started_at
    assert start is not None
    limit = start + timedelta(hours=24)

    late = set_end(as_(dan), monitor, (limit + timedelta(microseconds=1)).isoformat())
    on_time = set_end(as_(dan), monitor, limit.isoformat())

    assert (late.status_code, on_time.status_code) == (403, 200)
    assert Monitor.objects.get().maintenance_until == limit


def test_renewing_a_window_counts_from_its_start(people):
    """Opened two hours ago: 21 hours from now is 23 hours after its start, 23 hours
    from now is 25."""
    dan, _, monitor = people
    window_started(monitor, hours_ago=2, ends_in_hours=1)

    assert set_end(as_(dan), monitor, ahead(hours=21)).status_code == 200
    assert set_end(as_(dan), monitor, ahead(hours=23)).status_code == 403
    stored = Monitor.objects.get()
    assert stored.maintenance_until is not None
    assert stored.maintenance_until < timezone.now() + timedelta(hours=22)


def test_a_team_member_shortens_or_ends_a_leads_long_window(people):
    dan, _, monitor = people
    window_started(monitor, hours_ago=1, ends_in_hours=71)

    assert set_end(as_(dan), monitor, ahead(hours=29)).status_code == 200
    assert set_end(as_(dan), monitor, None).status_code == 200
    assert Monitor.objects.get().maintenance_until is None


def test_sending_back_the_stored_end_needs_nothing_more(people):
    dan, _, monitor = people
    window_started(monitor, hours_ago=1, ends_in_hours=71)
    stored = Monitor.objects.get().maintenance_until
    assert stored is not None

    response = set_end(as_(dan), monitor, stored.isoformat())

    assert response.status_code == 200


def test_a_window_that_ended_starts_again_from_now(people):
    dan, _, monitor = people
    window_started(monitor, hours_ago=48, ends_in_hours=-1)

    assert set_end(as_(dan), monitor, ahead(hours=23)).status_code == 200
    started = Monitor.objects.get().maintenance_started_at
    assert started is not None and started > timezone.now() - timedelta(minutes=1)


def test_a_team_member_creates_a_monitor_in_maintenance_for_24_hours_at_most(people):
    dan, _, monitor = people
    body = {
        "name": "new",
        "url": "http://target:8000/",
        "timeout_s": 5,
        "interval_s": 30,
        "team_id": monitor.team_id,
    }
    client = as_(dan)

    short = client.post(
        "/monitors/",
        {**body, "maintenance_until": ahead(hours=23, minutes=59)},
        format="json",
    )
    long = client.post(
        "/monitors/",
        {**body, "name": "newer", "maintenance_until": ahead(hours=24, minutes=1)},
        format="json",
    )

    assert short.status_code == 201
    assert (long.status_code, long.json()) == (403, REFUSED)


def test_answers_show_when_the_window_began(people):
    _, erin, monitor = people

    answer = set_end(as_(erin), monitor, ahead(hours=2)).json()

    stored = Monitor.objects.get().maintenance_started_at
    assert stored is not None
    assert answer["maintenance_started_at"] == stored.isoformat().replace("+00:00", "Z")


def test_a_window_open_with_no_start_stored_counts_from_the_request(people):
    """Opened before its start was recorded: it starts with this change."""
    dan, _, monitor = people
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_until=timezone.now() + timedelta(hours=1)
    )

    assert set_end(as_(dan), monitor, ahead(hours=30)).status_code == 403
    assert set_end(as_(dan), monitor, ahead(hours=23)).status_code == 200
    assert Monitor.objects.get().maintenance_started_at is not None
