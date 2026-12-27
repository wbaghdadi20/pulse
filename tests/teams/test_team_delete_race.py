"""A team deleted while a monitor is created in it or moved into it on another
connection: one of the two is refused, the delete with a 409 or the monitor with a
400 on `team_id`, never with a 500, and no monitor is ever left in a team that is
gone. Then the other things a delete can meet on another connection. The rows are
committed for the other connection to see them, so there is no test transaction:
the fixtures clean up."""

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.db import connection, transaction
from rest_framework.test import APIClient

from accounts.models import User
from core import mail
from core.models import MailKind, OutgoingMail
from monitors import purge as monitor_purge
from monitors.models import Monitor
from orgs import members
from orgs.models import Membership, Organization
from teams.models import Team
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    create_monitor,
    create_team,
    membership_of,
)
from tests.core.test_mail_limits import mail_rows  # noqa: F401
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us

EMAILS = {
    Membership.Role.OWNER: "race-owner@example.com",
    Membership.Role.MEMBER: "race-reader@example.com",
}
UNKNOWN_TEAM = {"team_id": ["No team of this organization has this id."]}
HAS_ONE = {
    "detail": "This team has 1 monitor. Move it to another team or to organization "
    "level first."
}


@dataclass(frozen=True)
class TwoSessions:
    """Two clients of the owner, each with a session of its own, one of a member in
    no team, and a team."""

    one: APIClient
    other: APIClient
    reader: APIClient
    team: Team


@pytest.fixture
def at_once(committed) -> Iterator[TwoSessions]:
    users = {role: User.objects.create_user(email) for role, email in EMAILS.items()}
    try:
        for role, user in users.items():
            membership_of(user, role=role)
        owner = users[Membership.Role.OWNER]
        yield TwoSessions(
            client_for(owner),
            client_for(owner),
            client_for(users[Membership.Role.MEMBER]),
            create_team("ERP"),
        )
    finally:
        Membership.objects.filter(user__in=users.values()).delete()
        for user in users.values():
            user.delete()


def while_the_first_holds(
    first: Callable[[], Any], second: Callable[[], Any], second_waits: bool = True
) -> Any:
    """`first` in a transaction that commits only once `second`, on another
    connection, waits for one of its locks, or, if `second` must not wait, once it
    has ended. What `second` answered; a 500 fails here, raised by the test
    client."""
    answers: list[Any] = []

    def run() -> None:
        try:
            answers.append(second())
        except Exception as exc:
            answers.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    with transaction.atomic():
        first()
        thread.start()
        if second_waits:
            wait_until_someone_waits_for_us()
        else:
            thread.join(timeout=10)
            assert answers, "the second request waited"
    thread.join(timeout=10)
    assert not thread.is_alive(), "the second request never ended"
    (answer,) = answers
    assert not isinstance(answer, Exception), repr(answer)
    return answer


def mail_goes_out_while_a_change_waits(
    hold: Callable[[], Any], change: Callable[[], Any]
) -> Any:
    """`hold` in an open transaction, and `change` waiting on a second connection for
    a lock of it: on a third, a mail of each organization takes its place in the
    limits before that transaction ends. What `change` answered after it."""
    answers: list[Any] = []

    def run() -> None:
        try:
            answers.append(change())
        finally:
            connection.close()

    waiting = threading.Thread(target=run)

    def hold_and_be_waited_for() -> None:
        hold()
        waiting.start()
        wait_until_someone_waits_for_us()

    def mail_of_each() -> int:
        for org in Organization.objects.filter(slug__in=["acme", "globex"]):
            mail.reserve(MailKind.ALERT, org, "example.com")
        return OutgoingMail.objects.count()

    assert (
        while_the_first_holds(hold_and_be_waited_for, mail_of_each, second_waits=False)
        == 2
    )
    waiting.join(timeout=10)
    (answer,) = answers
    return answer


def create_in(client: APIClient, team: Team) -> Any:
    return client.post(
        "/monitors/", {**MONITOR_PAYLOAD, "team_id": team.pk}, format="json"
    )


def test_a_monitor_created_in_a_team_being_deleted_is_a_400(at_once):
    def delete() -> None:
        assert at_once.one.delete(f"/teams/{at_once.team.pk}/").status_code == 204

    answer = while_the_first_holds(
        delete, lambda: create_in(at_once.other, at_once.team)
    )

    assert (answer.status_code, answer.json()) == (400, UNKNOWN_TEAM)
    assert not Team.objects.exists()
    assert not Monitor.objects.exists()


def test_a_team_deleted_while_a_monitor_is_created_in_it_is_a_409(at_once):
    def create() -> None:
        assert create_in(at_once.one, at_once.team).status_code == 201

    answer = while_the_first_holds(
        create, lambda: at_once.other.delete(f"/teams/{at_once.team.pk}/")
    )

    assert (answer.status_code, answer.json()) == (409, HAS_ONE)
    assert Monitor.objects.get().team == at_once.team


def move_into(client: APIClient, monitor: Monitor, team: Team) -> Any:
    return client.put(
        f"/monitors/{monitor.pk}/team/", {"team_id": team.pk}, format="json"
    )


def test_a_monitor_moved_into_a_team_being_deleted_is_a_400(at_once):
    monitor = create_monitor(None)

    def delete() -> None:
        assert at_once.one.delete(f"/teams/{at_once.team.pk}/").status_code == 204

    answer = while_the_first_holds(
        delete, lambda: move_into(at_once.other, monitor, at_once.team)
    )

    assert (answer.status_code, answer.json()) == (400, UNKNOWN_TEAM)
    assert not Team.objects.exists()
    assert Monitor.objects.get(pk=monitor.pk).team is None


def test_a_team_deleted_while_a_monitor_is_moved_into_it_is_a_409(at_once):
    monitor = create_monitor(None)

    def move() -> None:
        assert move_into(at_once.one, monitor, at_once.team).status_code == 200

    answer = while_the_first_holds(
        move, lambda: at_once.other.delete(f"/teams/{at_once.team.pk}/")
    )

    assert (answer.status_code, answer.json()) == (409, HAS_ONE)
    assert Monitor.objects.get(pk=monitor.pk).team == at_once.team


def delete(client: APIClient, team: Team) -> Any:
    return client.delete(f"/teams/{team.pk}/")


def test_two_deletes_of_one_team_take_turns_and_the_second_is_a_404(at_once):
    answer = while_the_first_holds(
        lambda: delete(at_once.one, at_once.team),
        lambda: delete(at_once.other, at_once.team),
    )

    assert (answer.status_code, answer.json()) == (
        404,
        {"detail": f"Team {at_once.team.pk} not found."},
    )


def test_a_monitor_moved_out_meanwhile_still_counts_until_its_move_commits(at_once):
    """The delete does not wait for the move: its foreign key check reads the row
    the move has not committed yet. A 409, and the same delete afterwards: 204."""
    monitor = create_monitor(None, team=at_once.team)

    def move_out() -> None:
        response = at_once.one.put(
            f"/monitors/{monitor.pk}/team/", {"team_id": None}, format="json"
        )
        assert response.status_code == 200

    answer = while_the_first_holds(
        move_out, lambda: delete(at_once.other, at_once.team), second_waits=False
    )

    assert (answer.status_code, answer.json()) == (409, HAS_ONE)
    assert delete(at_once.other, at_once.team).status_code == 204
    assert Monitor.objects.get(pk=monitor.pk).team is None


def test_a_caller_who_may_not_delete_never_waits_for_the_organizations_lock(at_once):
    def hold_the_lock() -> None:
        members.lock_organization(Organization.objects.get(slug="acme").pk)

    answer = while_the_first_holds(
        hold_the_lock, lambda: delete(at_once.reader, at_once.team), second_waits=False
    )

    assert answer.status_code == 403


def test_a_deletion_that_waits_for_a_purge_holds_up_no_mail(at_once, mail_rows):  # noqa: F811
    """It holds the organization's row meanwhile. A mail's row names that row, and is
    written under a lock that every organization's mail shares."""
    days_stored()
    monitor = deleted(create_monitor(None, team=at_once.team))

    answer = mail_goes_out_while_a_change_waits(
        lambda: monitor_purge.purge(monitor.pk),
        lambda: delete(at_once.other, at_once.team),
    )

    assert answer.status_code == 204
