"""Two changes of one thing at once, on two connections: each entry's "before" is what
the other one left, and a change that turns out to change nothing writes nothing.
The rows are committed for the other connection to see them, so there is no test
transaction: the fixture cleans up."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from apikeys import services as keys
from monitors import services as monitors
from orgs import members
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from teams import services as teams
from tests.conftest import (
    client_for,
    create_api_key,
    create_monitor,
    create_team,
    delete_with_events,
    membership_of,
)
from tests.teams.test_team_delete_race import while_the_first_holds

from .conftest import entries

EMAILS = {
    Membership.Role.OWNER: "audit-race-owner@example.com",
    Membership.Role.ADMIN: "audit-race-admin@example.com",
}


@dataclass(frozen=True)
class Racers:
    owner: Membership
    admin: Membership
    client: APIClient  # the owner's other session


@pytest.fixture
def at_once(committed) -> Iterator[Racers]:
    users = {role: User.objects.create_user(email) for role, email in EMAILS.items()}
    try:
        people = {role: membership_of(user, role=role) for role, user in users.items()}
        yield Racers(
            people[Membership.Role.OWNER],
            people[Membership.Role.ADMIN],
            client_for(users[Membership.Role.OWNER]),
        )
    finally:
        Membership.objects.filter(user__in=users.values()).delete()
        for user in users.values():
            delete_with_events(user)


def iso(value):
    return DjangoJSONEncoder().default(value)


def test_the_second_window_change_records_the_first_as_before(at_once):
    monitor = create_monitor(contact=None)
    first_end = timezone.now() + timedelta(hours=2)
    second_end = first_end + timedelta(hours=1)

    answer = while_the_first_holds(
        lambda: monitors.update_monitor(
            Actor.of(at_once.owner, SecondFactor.PROVEN),
            monitor,
            {"maintenance_until": first_end},
        ),
        lambda: at_once.client.patch(
            f"/monitors/{monitor.pk}/",
            {"maintenance_until": second_end.isoformat()},
            format="json",
        ),
    )

    assert answer.status_code == 200
    first, second = entries()
    assert first["changes"]["maintenance_until"] == {
        "before": None,
        "after": iso(first_end),
    }
    assert second["changes"]["maintenance_until"] == {
        "before": iso(first_end),
        "after": iso(second_end),
    }
    assert "maintenance_started_at" not in second["changes"], "the window is open"


def test_the_second_team_rename_records_the_first_as_before(at_once):
    team = create_team("ERP")

    answer = while_the_first_holds(
        lambda: teams.change_team(
            Actor.of(at_once.owner, SecondFactor.PROVEN), team, {"name": "Billing"}
        ),
        lambda: at_once.client.patch(
            f"/teams/{team.pk}/", {"name": "Payments"}, format="json"
        ),
    )

    assert answer.status_code == 200
    assert [e["changes"] for e in entries()] == [
        {"name": {"before": "ERP", "after": "Billing"}},
        {"name": {"before": "Billing", "after": "Payments"}},
    ]


def test_one_demotion_records_once(at_once):
    admin = at_once.admin

    answer = while_the_first_holds(
        lambda: members.change_role(
            at_once.owner, admin.pk, Membership.Role.MEMBER, factor=SecondFactor.PROVEN
        ),
        lambda: at_once.client.patch(
            f"/members/{admin.pk}/", {"role": "member"}, format="json"
        ),
    )

    assert answer.status_code == 200
    assert [e["action"] for e in entries()] == ["member.demoted"]


def test_one_revocation_records_once(at_once):
    key, _ = create_api_key("member", created_by=at_once.owner)

    answer = while_the_first_holds(
        lambda: keys.revoke_key(at_once.owner, key.pk, factor=SecondFactor.PROVEN),
        lambda: at_once.client.delete(f"/api-keys/{key.pk}/"),
    )

    assert answer.status_code == 204
    assert [e["action"] for e in entries()] == ["api_key.revoked"]
