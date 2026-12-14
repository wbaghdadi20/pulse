"""Mass assignment: a body can carry fields its sender has no business setting.

Nothing here needed a fix: a serializer only reads the fields it lists as writable.
`contact` and `team` are in answers only, and `team_id` and `contact_id` are read when
a monitor is created, never on a change (`contact_id` with its own role check:
tests/monitors/test_monitor_contact.py). These tests fail if that list ever grows by
mistake.
"""

import pytest
from django.urls import reverse

from accounts.models import User
from monitors.models import Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def victim() -> Membership:
    """Another member of acme."""
    return membership_of(User.objects.create_user("victim@example.com"))


FIELDS = [
    "contact",
    "contact_id",
    "assignee",
    "assignee_id",
    "owner",
    "owner_id",
    "user",
    "user_id",
]


@pytest.mark.parametrize("field", [f for f in FIELDS if f != "contact_id"])
def test_the_contact_of_a_new_monitor_is_its_creator_whatever_the_body_says(
    api, membership, victim, field
):
    body = {**MONITOR_PAYLOAD, field: victim.pk}

    response = api.post(reverse("monitor-list"), body, format="json")

    assert response.status_code == 201
    assert Monitor.objects.get().contact == membership
    assert not victim.monitors.exists()


@pytest.mark.parametrize("field", FIELDS)
def test_a_monitor_cannot_be_given_away_or_taken_by_editing_it(
    api, membership, victim, monitor, field
):
    theirs = create_monitor(victim, name="theirs")
    assert victim.user

    api.patch(
        reverse("monitor-detail", args=[monitor.pk]), {field: victim.pk}, format="json"
    )
    client_for(victim.user).patch(
        reverse("monitor-detail", args=[theirs.pk]),
        {field: membership.pk},
        format="json",
    )

    monitor.refresh_from_db()
    theirs.refresh_from_db()
    assert (monitor.contact, theirs.contact) == (membership, victim)


def test_a_change_that_sends_team_id_does_not_move_the_monitor(api, monitor, team):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"team_id": team.pk, "name": "renamed"},
        format="json",
    )

    assert response.status_code == 200
    assert (response.json()["name"], response.json()["team"]) == ("renamed", None)
    stored = Monitor.objects.get()
    assert (stored.name, stored.team) == ("renamed", None)


def test_team_in_a_body_is_not_read(api, team):
    sent = {"id": team.pk, "name": team.name}

    created = api.post(
        reverse("monitor-list"), {**MONITOR_PAYLOAD, "team": sent}, format="json"
    )
    changed = api.patch(
        reverse("monitor-detail", args=[created.json()["id"]]),
        {"team": sent},
        format="json",
    )

    assert (created.status_code, created.json()["team"]) == (201, None)
    assert (changed.status_code, changed.json()["team"]) == (200, None)
    assert Monitor.objects.get().team is None


def test_fields_the_server_sets_cannot_be_set_from_the_body(api):
    body = {
        **MONITOR_PAYLOAD,
        "id": 4242,
        "created_at": "2001-01-01T00:00:00Z",
        "last_checked_at": "2001-01-01T00:00:00Z",
        "next_check_at": "2099-01-01T00:00:00Z",
        "latest_check": {"outcome": "up", "ok": True},
    }

    created = api.post(reverse("monitor-list"), body, format="json").json()

    assert created["id"] != 4242
    assert created["created_at"] > "2026"
    assert created["last_checked_at"] is None
    assert created["next_check_at"] < "2099"
    assert created["latest_check"] is None


FORGED_ID = "0b9c6f2e-5d1a-4c7e-9f3b-2a6d8e4c1f07"


@pytest.mark.usefixtures("open_signup")
def test_signup_only_reads_what_it_asks_for(anon):
    body = {
        "email": "alice@example.com",
        "password": "correct horse battery",
        "organization_name": "Initech",
        "slug": "initech",
        "role": "admin",
        "schema_name": "public",
        "id": 4242,
        "created_at": "2001-01-01T00:00:00Z",
        "password_hash": "argon2$forged",
        "is_staff": True,
        "is_superuser": True,
        "public_id": FORGED_ID,
        "organization_id": FORGED_ID,
    }

    assert anon.post("/signup", body, format="json").status_code == 201

    user = User.objects.get()
    assert user.pk != 4242
    assert user.created_at.year >= 2026
    assert user.check_password("correct horse battery")
    assert not hasattr(user, "is_staff")
    membership = Membership.objects.select_related("organization").get(user=user)
    assert membership.role == "owner"
    assert membership.organization.schema_name == f"org_{membership.organization_id}"
    assert str(membership.organization.public_id) != FORGED_ID


def test_a_team_member_cannot_move_date_or_reassign_by_editing(victim, membership):
    """Moving, publishing's date and the contact are no team member's to change:
    PATCH does not read them, whatever role sends them."""
    erp = create_team("ERP", {victim: TeamRole.MEMBER})
    payroll = create_team("Payroll")
    monitor = create_monitor(name="erp-login", team=erp)
    assert victim.user is not None

    response = client_for(victim.user).patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {
            "team_id": payroll.pk,
            "team": {"id": payroll.pk, "name": "Payroll"},
            "public_since": "2000-01-01T00:00:00Z",
            "contact": victim.pk,
            "interval_s": 60,
        },
        format="json",
    )

    assert response.status_code == 200
    stored = Monitor.objects.get()
    assert (stored.team, stored.public_since, stored.contact, stored.interval_s) == (
        erp,
        None,
        membership,
        60,
    )
