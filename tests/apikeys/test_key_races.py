"""Keys made, revoked and used while something else happens on another connection.
The rows are committed for the other connection to see them, so there is no test
transaction: the fixture cleans up."""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.db import connection

from accounts.models import User
from apikeys.models import ApiKey
from orgs.models import Membership
from teams.models import Team
from tests.conftest import (
    client_for,
    client_with_key,
    create_api_key,
    create_team,
    delete_with_events,
    membership_of,
)
from tests.teams.test_team_delete_race import while_the_first_holds

LIMIT_REACHED = {
    "detail": "This organization has reached its limit of 50 for max_api_keys.",
    "code": "limit_reached",
    "limit": "max_api_keys",
    "value": 50,
}
UNKNOWN_TEAM = {"team_id": ["No team of this organization has this id."]}
HAS_ONE = {"detail": "This team has 1 API key in use. Revoke it first."}


@dataclass(frozen=True)
class TwoSessions:
    one: Any
    other: Any
    team: Team


@pytest.fixture
def at_once(committed) -> Iterator[TwoSessions]:
    owner = User.objects.create_user("race-owner@example.com")
    try:
        membership_of(owner, role=Membership.Role.OWNER)
        yield TwoSessions(client_for(owner), client_for(owner), create_team("ERP"))
    finally:
        ApiKey.objects.all().delete()
        Team.objects.all().delete()
        Membership.objects.filter(user=owner).delete()
        delete_with_events(owner)


def make(client: Any, team: Team | None = None) -> Any:
    return client.post(
        "/api-keys/",
        {
            "name": "deploy",
            "team_id": team.pk if team else None,
            "role": "member",
            "expires_in_days": None,
        },
        format="json",
    )


def test_two_keys_made_at_once_with_one_left_make_one(at_once):
    for _ in range(49):
        create_api_key(created_by=None)

    def first() -> None:
        assert make(at_once.one).status_code == 201

    answer = while_the_first_holds(first, lambda: make(at_once.other))

    assert (answer.status_code, answer.json()) == (409, LIMIT_REACHED)
    assert ApiKey.objects.count() == 50


def test_a_team_key_made_while_its_team_is_deleted_is_a_400(at_once):
    def delete() -> None:
        assert at_once.one.delete(f"/teams/{at_once.team.pk}/").status_code == 204

    answer = while_the_first_holds(delete, lambda: make(at_once.other, at_once.team))

    assert (answer.status_code, answer.json()) == (400, UNKNOWN_TEAM)
    assert not ApiKey.objects.exists()


def test_a_team_deleted_while_a_key_is_made_for_it_is_a_409(at_once):
    def create() -> None:
        assert make(at_once.one, at_once.team).status_code == 201

    answer = while_the_first_holds(
        create, lambda: at_once.other.delete(f"/teams/{at_once.team.pk}/")
    )

    assert (answer.status_code, answer.json()) == (409, HAS_ONE)
    assert ApiKey.objects.get().team == at_once.team


def test_two_revokes_of_one_key_take_turns_and_the_second_changes_nothing(
    at_once, caplog
):
    key, _ = create_api_key(created_by=None)

    revoked_at = []

    def revoke() -> None:
        assert at_once.one.delete(f"/api-keys/{key.pk}/").status_code == 204
        revoked_at.append(ApiKey.objects.get().revoked_at)

    with caplog.at_level("INFO", logger="orgs.members"):
        answer = while_the_first_holds(
            revoke, lambda: at_once.other.delete(f"/api-keys/{key.pk}/")
        )

    assert answer.status_code == 204
    assert revoked_at == [ApiKey.objects.get().revoked_at]
    logged = [r for r in caplog.records if r.getMessage().startswith("api_key_revoked")]
    assert len(logged) == 1


def test_a_key_revoked_on_another_connection_fails_its_next_request(at_once):
    key, secret = create_api_key(created_by=None)
    client = client_with_key(secret)
    assert client.get("/monitors/").status_code == 200

    def revoke() -> None:
        try:
            assert at_once.other.delete(f"/api-keys/{key.pk}/").status_code == 204
        finally:
            connection.close()

    thread = threading.Thread(target=revoke)
    thread.start()
    thread.join(timeout=10)

    assert client.get("/monitors/").status_code == 401
